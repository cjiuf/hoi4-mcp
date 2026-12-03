# -*- coding: utf-8 -*-
"""Windows PE 1.19.5.0 装备设计器引擎（纯只读查询 + 四大变体命令构造与投递）。

设计原则与安全红线：
1. 所有偏移与 RVA 严格取自 ``offsets_win`` 单一真源，绝不私自硬编码或照抄漂移表。
2. 纯只读函数（``load_live_equipment_catalog`` / ``read_country_xp`` / ``equipment_variants`` /
   ``unlocked_modules`` / ``inspect_equipment_designer``）全程 0 注入，支持 ``fastmem`` 批量读
   与 ``HOI4_NO_FASTMEM=1`` 纯 Python 等价回落，缓存注册于 ``session_state`` 并按 ``(pid, base)`` 隔离。
3. 写侧命令（``CCreateEquipmentVariantCommand`` / ``CUpdateEquipmentVariantCommand`` /
   ``CSetObsoleteEquipmentVariantCommand`` / ``CRenameEquipmentVariantCommand``）统一走
   ``WinCommandPipeline`` + ``attach_fake_vtable``（防跨 CRT 堆释放崩溃）：
   - 发令前强制执行 0 注入静态规则预检（底盘解锁、必选槽位、模块解锁、数量上限、推重比、XP 充足）；
   - ``dry_run=True`` 默认 0 注入预览；传入 ``probe_can_execute=True`` 时调用真实引擎 ``CanExecute``
     只读探针（不投递队列、不修改存档）；
   - ``dry_run=False`` 经 ``post_drained`` 投递后，强制回读 ``PS_VARIANTS_ACTIVE`` 与对应军种 XP
     完成三态核验（``verified`` / ``rejected`` / ``unverified``）。
"""
from __future__ import annotations

import struct
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import designmeta as _DM
import offsets as O
import offsets_win as _OW
import session_state as _SS
from commands import BASE_INIT
from domains._shared import _arr, enter_read_scope

# 进程级活内存装备数据库缓存：key = (pid, base) -> catalog dict
_CATALOG_CACHE: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
_SS.register_cache("variant_win._CATALOG_CACHE", container=_CATALOG_CACHE)

# 每个 CEquipmentType 的槽位表缓存：key = (pid, eq_type_ptr) -> list[dict]
_SLOTS_CACHE: Dict[Tuple[Any, int], List[Dict[str, Any]]] = {}
_SS.register_cache("variant_win._SLOTS_CACHE", container=_SLOTS_CACHE)

_HANDLE_TYPE_VARIANT = 70
_OPTIONAL_EMPTY_TAG = 170  # MSVC std::optional 空哨兵字节 (0xAA)


# ---------------------------------------------------------------------------
# 低层内存辅助（全部纯只读，自动兼容 fastmem 与 HOI4_NO_FASTMEM=1）
# ---------------------------------------------------------------------------

def _proc_key(p: Any) -> Tuple[Any, Any]:
    return (getattr(p, "pid", None), getattr(p, "base", None))


def _fastmem_module():
    try:
        import fastmem as _fm
        if _fm.is_enabled():
            return _fm
    except Exception:
        pass
    return None


def _batch_read_blocks(p: Any, addrs: Sequence[int], size: int) -> Dict[int, bytes]:
    """批量读取定长内存块；自动优先 fastmem，禁用时透明回落逐块 p.try_read。"""
    if not addrs or size <= 0:
        return {}
    fm = _fastmem_module()
    if fm is not None:
        try:
            reqs = [(int(a), int(size)) for a in addrs if a]
            got = fm.read_batch(p, reqs)
            if isinstance(got, list) and len(got) == len(reqs):
                return {
                    reqs[i][0]: got[i]
                    for i in range(len(reqs))
                    if got[i] and len(got[i]) >= size
                }
        except Exception:
            pass
    out: Dict[int, bytes] = {}
    for a in addrs:
        if not a:
            continue
        raw = p.try_read(int(a), int(size))
        if raw and len(raw) >= size:
            out[int(a)] = raw
    return out


def _read_std_string_from_block(p: Any, buf: bytes, off: int) -> str:
    """从已预读缓冲区解码 MSVC std::string（短串 0 syscall，长串仅 1 次远程读）。"""
    if off + O.STDSTRING_SZ > len(buf):
        return ""
    sz, cap = struct.unpack_from("<QQ", buf, off + 16)
    if sz == 0:
        return ""
    if sz > 256 or cap < 15 or cap > 4096:
        return ""
    if cap < 16:
        raw = buf[off:off + sz]
    else:
        ptr = struct.unpack_from("<Q", buf, off)[0]
        if not ptr:
            return ""
        raw = p.try_read(ptr, int(sz)) or b""
    return raw.decode("utf-8", "replace")


def _read_std_string(p: Any, addr: int) -> str:
    raw = p.try_read(int(addr), O.STDSTRING_SZ)
    if not raw or len(raw) < O.STDSTRING_SZ:
        return ""
    return _read_std_string_from_block(p, raw, 0)


def _read_pdx_i32_array(p: Any, base_ptr: int, off: int) -> List[int]:
    data = p.u64(base_ptr + off + O.PDXARRAY_DATA)
    sz = p.i32(base_ptr + off + O.PDXARRAY_SIZE)
    if not data or sz <= 0 or sz > 4096:
        return []
    raw = p.try_read(data, sz * 4) or b""
    n = min(sz, len(raw) // 4)
    return list(struct.unpack_from(f"<{n}i", raw, 0))


def _pack_handle(h_type: int, h_id: int) -> int:
    return ((int(h_id) & 0xFFFFFFFF) << 32) | (int(h_type) & 0xFFFFFFFF)


def _unpack_handle(packed: int) -> Tuple[int, int]:
    return (int(packed) & 0xFFFFFFFF, (int(packed) >> 32) & 0xFFFFFFFF)


# ---------------------------------------------------------------------------
# 关 1：纯只读层（0 注入）
# ---------------------------------------------------------------------------

def load_live_equipment_catalog(g: Any, *, force_reload: bool = False) -> Dict[str, Any]:
    """纯只读加载活内存 ``CEquipmentDatabase`` 的模块/升级/装备类型指针字典（< 20ms，0 注入）。

    主路径直接读取全局单例 ``G_EQUIPMENT_DB (0x33DD300)``，若不可用则回落到
    ``fastmem.scan_vptrs_flat(DESIGN_VT_MODULE)`` 扫描（保留纯 Python 回落）。
    """
    p = g.p
    key = _proc_key(p)
    if not force_reload and key in _CATALOG_CACHE:
        return _CATALOG_CACHE[key]

    modules_by_key: Dict[str, Dict[str, Any]] = {}
    modules_by_ptr: Dict[int, str] = {}
    upgrades_by_key: Dict[str, Dict[str, Any]] = {}
    upgrades_by_ptr: Dict[int, str] = {}
    eq_types_by_key: Dict[str, Dict[str, Any]] = {}
    eq_types_by_id: Dict[int, Dict[str, Any]] = {}

    db_ptr = 0
    try:
        cand = p.u64(p.base + _OW.G_EQUIPMENT_DB)
        if cand and p.u64(cand) == p.base + _OW.DESIGN_VT_EQ_DB:
            db_ptr = cand
    except Exception:
        db_ptr = 0

    mod_ptrs: List[int] = []
    upg_ptrs: List[int] = []
    et_ptrs: List[int] = []

    if db_ptr:
        mod_ptrs = _arr(p, db_ptr, _OW.DESIGN_DB_MODULES)
        upg_ptrs = _arr(p, db_ptr, _OW.DESIGN_DB_UPGRADES)
        et_ptrs = _arr(p, db_ptr, _OW.DESIGN_DB_EQ_TYPES)
    else:
        # 回落路径：仅当 G_EQUIPMENT_DB 异常时启用堆虚表扫描
        fm = _fastmem_module()
        if fm is not None:
            try:
                mod_ptrs = list(fm.scan_vptrs_flat(p, p.base + _OW.DESIGN_VT_MODULE) or ())
                upg_ptrs = list(fm.scan_vptrs_flat(p, p.base + _OW.DESIGN_VT_UPGRADE) or ())
            except Exception:
                mod_ptrs, upg_ptrs = [], []
        if not mod_ptrs and hasattr(g, "win_scan_class"):
            try:
                mod_ptrs = list(g.win_scan_class("CEquipmentModule") or ())
            except Exception:
                mod_ptrs = []

    mod_vt_abs = p.base + _OW.DESIGN_VT_MODULE
    mod_blocks = _batch_read_blocks(p, mod_ptrs, _OW.DESIGN_MOD_CAT_ID + 4)
    for mp in mod_ptrs:
        buf = mod_blocks.get(mp)
        if not buf:
            continue
        if struct.unpack_from("<Q", buf, 0)[0] != mod_vt_abs:
            continue
        valid = buf[_OW.DESIGN_MOD_VALID]
        if not valid:
            continue
        mid = struct.unpack_from("<i", buf, _OW.DESIGN_MOD_ID)[0]
        mcat = struct.unpack_from("<i", buf, _OW.DESIGN_MOD_CAT_ID)[0]
        mkey = _read_std_string_from_block(p, buf, _OW.DESIGN_MOD_KEY)
        if mkey:
            modules_by_key[mkey] = {"ptr": int(mp), "id": int(mid), "cat_id": int(mcat), "key": mkey}
            modules_by_ptr[int(mp)] = mkey

    upg_vt_abs = p.base + _OW.DESIGN_VT_UPGRADE
    upg_blocks = _batch_read_blocks(p, upg_ptrs, _OW.DESIGN_UPG_KEY + O.STDSTRING_SZ)
    for up in upg_ptrs:
        buf = upg_blocks.get(up)
        if not buf:
            continue
        if struct.unpack_from("<Q", buf, 0)[0] != upg_vt_abs:
            continue
        uid = struct.unpack_from("<i", buf, _OW.DESIGN_UPG_ID)[0]
        ukey = _read_std_string_from_block(p, buf, _OW.DESIGN_UPG_KEY)
        if ukey:
            upgrades_by_key[ukey] = {"ptr": int(up), "id": int(uid), "key": ukey}
            upgrades_by_ptr[int(up)] = ukey

    et_blocks = _batch_read_blocks(p, et_ptrs, O.ET_NAME + O.STDSTRING_SZ)
    for etp in et_ptrs:
        buf = et_blocks.get(etp)
        if not buf:
            continue
        eid = struct.unpack_from("<i", buf, O.ET_ID)[0]
        ekey = _read_std_string_from_block(p, buf, O.ET_NAME)
        if ekey:
            rec = {"ptr": int(etp), "id": int(eid), "key": ekey}
            eq_types_by_key[ekey] = rec
            eq_types_by_id[int(eid)] = rec

    cat = {
        "db_ptr": int(db_ptr),
        "modules_by_key": modules_by_key,
        "modules_by_ptr": modules_by_ptr,
        "upgrades_by_key": upgrades_by_key,
        "upgrades_by_ptr": upgrades_by_ptr,
        "eq_types_by_key": eq_types_by_key,
        "eq_types_by_id": eq_types_by_id,
    }
    if modules_by_key:
        _CATALOG_CACHE[key] = cat
    return cat


def read_country_xp(g: Any, tag: Optional[str] = None) -> Dict[str, float]:
    """纯只读查询国家实时陆/海/空军经验值（CCountryExperienceStatus Q15 固定点）。"""
    p = g.p
    c = g._c(tag)
    exp = p.u64(c.ptr + O.CO_EXPERIENCE_STATUS)
    if not exp:
        return {"army": 0.0, "navy": 0.0, "air": 0.0}
    scale = float(_OW.DESIGN_XP_Q15_SCALE)
    return {
        "army": round(p.i64(exp + _OW.DESIGN_XP_ARMY_Q15) / scale, 2),
        "navy": round(p.i64(exp + _OW.DESIGN_XP_NAVY_Q15) / scale, 2),
        "air": round(p.i64(exp + _OW.DESIGN_XP_AIR_Q15) / scale, 2),
    }


def read_eq_type_slots(g: Any, eq_type_ptr: int) -> List[Dict[str, Any]]:
    """纯只读解析活内存 ``CEquipmentType`` 的模块槽位列表（保持引擎原始槽位顺序）。"""
    p = g.p
    ckey = (getattr(p, "pid", None), int(eq_type_ptr))
    if ckey in _SLOTS_CACHE:
        return _SLOTS_CACHE[ckey]
    if not eq_type_ptr:
        return []
    data = p.u64(eq_type_ptr + _OW.DESIGN_ET_SLOTS + O.PDXARRAY_DATA)
    cnt = p.i32(eq_type_ptr + _OW.DESIGN_ET_SLOTS + O.PDXARRAY_SIZE)
    if not data or cnt <= 0 or cnt > 64:
        return []
    stride = _OW.DESIGN_SLOT_STRIDE
    raw = p.try_read(data, cnt * stride) or b""
    actual = min(cnt, len(raw) // stride)
    slots: List[Dict[str, Any]] = []
    for i in range(actual):
        base_off = i * stride
        slot_id = struct.unpack_from("<i", raw, base_off + _OW.DESIGN_SLOT_ID)[0]
        slot_key = _read_std_string_from_block(p, raw, base_off + _OW.DESIGN_SLOT_KEY)
        cats = _read_pdx_i32_array(p, data + base_off, _OW.DESIGN_SLOT_CATS)
        slots.append({
            "index": i,
            "slot_id": int(slot_id),
            "slot_key": slot_key or f"slot_{slot_id}",
            "allowed_cat_ids": cats,
        })
    if slots:
        _SLOTS_CACHE[ckey] = slots
    return slots


def _match_category(domain: str, chassis: str, category: Optional[str]) -> bool:
    if not category:
        return True
    want = str(category).strip().lower()
    if want in ("all", "*"):
        return True
    aliases = {
        "tank": "land",
        "armor": "land",
        "army": "land",
        "plane": "air",
        "aircraft": "air",
        "ship": "naval",
        "navy": "naval",
    }
    norm = aliases.get(want, want)
    if norm in ("land", "air", "naval", "other"):
        return domain == norm
    return norm in (chassis or "").lower()


def read_variant_detail(
    g: Any,
    var_ptr: int,
    *,
    catalog: Optional[Dict[str, Any]] = None,
    active_ptrs: Optional[Iterable[int]] = None,
    db: Optional[Dict[str, Any]] = None,
    estimate_stats: bool = True,
) -> Dict[str, Any]:
    """纯只读解析单个 ``CEquipmentVariant`` 对象（底盘、命名、模块映射、升级、过时状态）。"""
    p = g.p
    cat = catalog or load_live_equipment_catalog(g)
    active_set = set(active_ptrs or ())

    h_type = p.i32(var_ptr + _OW.VARIANT_HANDLE)
    h_id = p.i32(var_ptr + _OW.VARIANT_HANDLE + 4)
    ev_type_id = p.i32(var_ptr + O.EV_TYPE_ID)
    owner_tag = p.i32(var_ptr + _OW.VARIANT_OWNER_TAG)
    version = p.i32(var_ptr + _OW.VARIANT_VERSION)
    name = _read_std_string(p, var_ptr + _OW.VARIANT_NAME)
    eq_type_ptr = p.u64(var_ptr + _OW.VARIANT_EQ_TYPE)
    parent_ptr = p.u64(var_ptr + _OW.VARIANT_PARENT)
    is_obsolete = bool(p.u8(var_ptr + _OW.VARIANT_OBSOLETE))
    icon = p.i32(var_ptr + _OW.VARIANT_ICON)
    mio_handle = p.u64(var_ptr + _OW.VARIANT_MIO_HANDLE)

    chassis_key = ""
    if eq_type_ptr:
        chassis_key = _read_std_string(p, eq_type_ptr + O.ET_NAME)
    if not chassis_key:
        et_rec = (cat.get("eq_types_by_id") or {}).get(ev_type_id)
        chassis_key = et_rec["key"] if et_rec else f"eq_{ev_type_id}"

    # 读取槽位定义以把 slot_id 翻译回可读 slot_key
    slots = read_eq_type_slots(g, eq_type_ptr) if eq_type_ptr else []
    slot_id_to_key = {s["slot_id"]: s["slot_key"] for s in slots}

    # 读取已安装模块列表 (+0xB8, stride 0x10)
    mods_map: Dict[str, str] = {}
    mods_raw_list: List[Dict[str, Any]] = []
    md_data = p.u64(var_ptr + _OW.VARIANT_MODULES + O.PDXARRAY_DATA)
    md_cnt = p.i32(var_ptr + _OW.VARIANT_MODULES + O.PDXARRAY_SIZE)
    if md_data and 0 < md_cnt <= 64:
        raw_m = p.try_read(md_data, md_cnt * 16) or b""
        n_m = min(md_cnt, len(raw_m) // 16)
        m_by_ptr = cat.get("modules_by_ptr") or {}
        for i in range(n_m):
            sid, _, mp = struct.unpack_from("<IIQ", raw_m, i * 16)
            sk = slot_id_to_key.get(sid, f"slot_{sid}")
            mk = m_by_ptr.get(int(mp))
            if not mk and mp:
                mk = _read_std_string(p, int(mp) + _OW.DESIGN_MOD_KEY)
            if mk:
                mods_map[sk] = mk
                mods_raw_list.append({"slot_id": int(sid), "slot": sk, "module": mk, "module_ptr": hex(mp)})

    # 读取升级等级 (+0x70, stride 0x10: {CEquipmentUpgrade*, u8 level})
    upgrades_map: Dict[str, int] = {}
    up_data = p.u64(var_ptr + _OW.VARIANT_UP_LEVELS + O.PDXARRAY_DATA)
    up_cnt = p.i32(var_ptr + _OW.VARIANT_UP_LEVELS + O.PDXARRAY_SIZE)
    if up_data and 0 < up_cnt <= 32:
        raw_u = p.try_read(up_data, up_cnt * 16) or b""
        n_u = min(up_cnt, len(raw_u) // 16)
        u_by_ptr = cat.get("upgrades_by_ptr") or {}
        for i in range(n_u):
            up_ptr = struct.unpack_from("<Q", raw_u, i * 16)[0]
            lv = raw_u[i * 16 + 8]
            uk = u_by_ptr.get(int(up_ptr))
            if not uk and up_ptr:
                uk = _read_std_string(p, int(up_ptr) + _OW.DESIGN_UPG_KEY)
            if uk:
                upgrades_map[uk] = int(lv)

    parent_handle = None
    if parent_ptr:
        try:
            parent_handle = [
                int(p.i32(parent_ptr + _OW.VARIANT_HANDLE)),
                int(p.i32(parent_ptr + _OW.VARIANT_HANDLE + 4)),
            ]
        except Exception:
            parent_handle = None

    cdef = (db.get("chassis") or {}).get(chassis_key) if db else None
    domain = cdef["domain"] if cdef else _DM._infer_domain(chassis_key)
    is_designable = bool(slots)
    is_blank = (not name) and (parent_ptr == 0)

    out: Dict[str, Any] = {
        "ptr": hex(int(var_ptr)),
        "ptr_int": int(var_ptr),
        "handle": [int(h_type), int(h_id)],
        "packed_handle": _pack_handle(h_type, h_id),
        "chassis": chassis_key,
        "eq_type_ptr": hex(int(eq_type_ptr)) if eq_type_ptr else None,
        "eq_type_ptr_int": int(eq_type_ptr),
        "ev_type_id": int(ev_type_id),
        "owner_tag_id": int(owner_tag),
        "version": int(version),
        "name": name,
        "domain": domain,
        "is_designable": is_designable,
        "is_active": int(var_ptr) in active_set,
        "is_obsolete": is_obsolete,
        "is_blank_chassis": is_blank,
        "parent_ptr": hex(int(parent_ptr)) if parent_ptr else None,
        "parent_handle": parent_handle,
        "icon": int(icon),
        "mio_handle": int(mio_handle),
        "slot_count": len(slots),
        "modules": mods_map,
        "upgrades": upgrades_map,
    }
    if estimate_stats and is_designable and db and chassis_key in (db.get("chassis") or {}):
        est_stats, est_res = _DM.estimate_design_stats(chassis_key, mods_map, upgrades_map, db=db)
        out["estimated_stats"] = est_stats
        out["estimated_resources"] = est_res
    return out


def equipment_variants(
    g: Any,
    tag: Optional[str] = None,
    category: Optional[str] = None,
    *,
    include_obsolete: bool = False,
    include_blank_chassis: bool = True,
    designable_only: bool = True,
) -> Dict[str, Any]:
    """纯只读列出指定国家活内存中的装备变体（``PS_VARIANTS_ALL`` / ``PS_VARIANTS_ACTIVE``）。"""
    with enter_read_scope(g):
        p = g.p
        c = g._c(tag)
        ps = p.u64(c.ptr + O.CO_PRODUCTION_STATUS)
        cat = load_live_equipment_catalog(g)
        try:
            db = _DM.load_design_db()
        except Exception:
            db = None

        active_ptrs = _arr(p, ps, O.PS_VARIANTS_ACTIVE)
        all_ptrs = _arr(p, ps, O.PS_VARIANTS_ALL)
        active_set = set(active_ptrs)

        # 读取现有产线正在使用的变体指针，便于标注 in_production
        in_prod_ptrs = set()
        for ln in _arr(p, ps, O.PS_MIL_LINES):
            vp = p.u64(ln + O.ML_VARIANT)
            if vp:
                in_prod_ptrs.add(int(vp))

        rows: List[Dict[str, Any]] = []
        unlocked_chassis: Dict[str, List[str]] = {"land": [], "air": [], "naval": [], "other": []}
        seen_chassis = set()

        for vp in all_ptrs:
            if not vp:
                continue
            rec = read_variant_detail(g, vp, catalog=cat, active_ptrs=active_set, db=db)
            if rec["is_designable"] and rec["chassis"] not in seen_chassis:
                seen_chassis.add(rec["chassis"])
                unlocked_chassis.setdefault(rec["domain"], []).append(rec["chassis"])
            if designable_only and not rec["is_designable"]:
                continue
            if not include_obsolete and rec["is_obsolete"]:
                continue
            if not include_blank_chassis and rec["is_blank_chassis"]:
                continue
            if not _match_category(rec["domain"], rec["chassis"], category):
                continue
            rec["in_production"] = int(vp) in in_prod_ptrs
            # 对外输出去除内部整数字段以保持 JSON 整洁
            clean_rec = {k: v for k, v in rec.items() if not k.endswith("_int")}
            rows.append(clean_rec)

        return {
            "ok": True,
            "tag": c.tag,
            "category": category or "all",
            "xp": read_country_xp(g, c.tag),
            "total_active_variants": len(active_ptrs),
            "total_all_variants": len(all_ptrs),
            "unlocked_chassis": {k: sorted(v) for k, v in unlocked_chassis.items() if v},
            "count": len(rows),
            "variants": rows,
        }


def unlocked_modules(
    g: Any,
    tag: Optional[str] = None,
    archetype: Optional[str] = None,
    chassis: Optional[str] = None,
) -> Dict[str, Any]:
    """纯只读查询国家针对指定底盘/原型在每个槽位当前已解锁的合法模块清单。"""
    with enter_read_scope(g):
        c = g._c(tag)
        db = _DM.load_design_db()
        techs = set(g.researched(c.tag) or ())
        vinfo = equipment_variants(
            g, c.tag, include_obsolete=True, include_blank_chassis=True, designable_only=True
        )
        known_mods = set()
        owned_chassis: List[str] = []
        for v in vinfo.get("variants") or ():
            owned_chassis.append(v["chassis"])
            for mk in (v.get("modules") or {}).values():
                known_mods.add(mk)

        target_chassis = chassis
        if not target_chassis and archetype:
            ch_db = db.get("chassis") or {}
            if archetype in ch_db and not ch_db[archetype].get("is_archetype"):
                target_chassis = archetype
            else:
                # 优先在国家已拥有底盘里找该原型最高年代型号
                cands = [
                    ck for ck in set(owned_chassis)
                    if ck in ch_db and (
                        ch_db[ck].get("archetype") == archetype
                        or ck.startswith(str(archetype))
                    )
                ]
                if not cands:
                    cands = [
                        ck for ck, cd in ch_db.items()
                        if not cd.get("is_archetype")
                        and (cd.get("archetype") == archetype or ck.startswith(str(archetype)))
                    ]
                if cands:
                    cands.sort(key=lambda k: (int(ch_db[k].get("year") or 0), k), reverse=True)
                    target_chassis = cands[0]

        if not target_chassis:
            return {
                "ok": False,
                "tag": c.tag,
                "error": "请指定 chassis 或 archetype（例如 medium_tank_chassis_1 / small_plane_airframe / ship_hull_light）",
                "unlocked_chassis": vinfo.get("unlocked_chassis"),
            }

        res = _DM.unlocked_modules_for_chassis(
            target_chassis, techs, db=db, known_active_modules=known_mods
        )
        res["tag"] = c.tag
        res["chassis_unlocked"] = target_chassis in set(owned_chassis)
        return res


def inspect_equipment_designer(
    g: Any,
    tag: Optional[str] = None,
    *,
    category: Optional[str] = None,
    chassis: Optional[str] = None,
    include_obsolete: bool = False,
    include_modules: bool = False,
) -> Dict[str, Any]:
    """``hoi4_inspect(topic='equipment_designer')`` 的纯只读聚合视图（0 注入）。"""
    with enter_read_scope(g):
        c = g._c(tag)
        db = _DM.load_design_db()
        techs = set(g.researched(c.tag) or ())
        xp = read_country_xp(g, c.tag)
        v_all = equipment_variants(
            g, c.tag, category=category,
            include_obsolete=include_obsolete,
            include_blank_chassis=False,
            designable_only=True,
        )
        # 为预设推演采集全部已拥有底盘与空白父底盘模块
        v_full = equipment_variants(
            g, c.tag, include_obsolete=True, include_blank_chassis=True, designable_only=True
        )
        avail_chassis = set()
        parent_mods: Dict[str, Dict[str, str]] = {}
        parent_ups: Dict[str, Dict[str, int]] = {}
        known_mods = set()
        for row in v_full.get("variants") or ():
            ck = row["chassis"]
            avail_chassis.add(ck)
            for mk in (row.get("modules") or {}).values():
                known_mods.add(mk)
            if row.get("is_blank_chassis") or ck not in parent_mods:
                parent_mods[ck] = dict(row.get("modules") or {})
                parent_ups[ck] = dict(row.get("upgrades") or {})

        # 精简现役变体列表，节省大模型 Token
        compact_variants = []
        for row in v_all.get("variants") or ():
            st = row.get("estimated_stats") or {}
            compact_variants.append({
                "name": row["name"],
                "chassis": row["chassis"],
                "domain": row["domain"],
                "handle": row["handle"],
                "in_production": row.get("in_production", False),
                "obsolete": row["is_obsolete"],
                "modules": row["modules"],
                "upgrades": {k: v for k, v in (row.get("upgrades") or {}).items() if v > 0},
                "ic": st.get("build_cost_ic"),
                "key_stats": {
                    k: st[k] for k in (
                        "soft_attack", "hard_attack", "breakthrough", "armor_value",
                        "maximum_speed", "reliability",
                        "air_attack", "air_defence", "air_agility", "air_ground_attack", "air_range",
                        "lg_attack", "torpedo_attack", "sub_attack", "naval_speed",
                    ) if k in st
                },
            })

        # 9 套预设的自适应推演摘要
        presets_preview = []
        for pname, spec in sorted(_DM.PRESETS.items()):
            if category and not _match_category(spec["domain"], pname, category):
                continue
            pr = _DM.resolve_preset(
                pname,
                techs,
                available_chassis=avail_chassis,
                parent_modules_by_chassis=parent_mods,
                parent_upgrades_by_chassis=parent_ups,
                db=db,
                known_active_modules=known_mods,
            )
            xp_branch = pr.get("xp_branch") or _DM._domain_to_xp_branch(spec["domain"])
            need_xp = float(pr.get("xp_cost") or 0.0)
            have_xp = float(xp.get(xp_branch, 0.0))
            st = pr.get("preview_stats") or {}
            presets_preview.append({
                "preset": pname,
                "title": spec["title"],
                "domain": spec["domain"],
                "ok": bool(pr.get("ok")),
                "chassis": pr.get("chassis"),
                "xp_branch": xp_branch,
                "xp_cost": need_xp,
                "can_afford": bool(pr.get("ok")) and have_xp >= need_xp,
                "ic": st.get("build_cost_ic"),
                "adaptations": len(pr.get("adaptations") or ()),
                "error": pr.get("error") or ("; ".join(pr.get("errors") or ()) or None),
            })

        out: Dict[str, Any] = {
            "ok": True,
            "tag": c.tag,
            "xp": xp,
            "unlocked_chassis": v_full.get("unlocked_chassis") or {},
            "named_variants_count": len(compact_variants),
            "named_variants": compact_variants,
            "presets_preview": presets_preview,
        }
        if chassis or include_modules:
            target_ch = chassis
            if not target_ch:
                # 未指定底盘时默认展开当前首选陆军或空军最新底盘
                uch = out["unlocked_chassis"]
                for dom in ("land", "air", "naval"):
                    if uch.get(dom):
                        target_ch = uch[dom][-1]
                        break
            if target_ch:
                out["unlocked_modules"] = unlocked_modules(g, c.tag, chassis=target_ch)
        return out


# ---------------------------------------------------------------------------
# 关 2 & 关 3：底层命令构造与 WinCommandPipeline 发令引擎
# ---------------------------------------------------------------------------

def _write_base_init(p: Any, cmd: int) -> None:
    """按 CCommand 通用基类初始化表写入 +0x08..+0x24 字段。"""
    for off, fmt, val in BASE_INIT:
        p.write(cmd + off, struct.pack(fmt, val))


def _write_msvc_string(g: Any, addr: int, text: str) -> None:
    """在命令对象内部偏移 ``addr`` 处写入 MSVC std::string（<=15B SSO，>15B 走 game.alloc）。"""
    import cmdwin
    p = g.p
    raw = str(text or "").encode("utf-8")
    n = len(raw)
    if n <= 15:
        buf = bytearray(O.STDSTRING_SZ)
        buf[0:n] = raw
        struct.pack_into("<QQ", buf, 16, n, 15)
        p.write(addr, bytes(buf))
    else:
        heap = cmdwin.alloc(g, n + 1)
        p.write(heap, raw + b"\x00")
        p.write(addr, struct.pack("<QQQQ", int(heap), 0, n, n))


def _write_pdx_array(g: Any, addr: int, raw_bytes: bytes, elem_count: int) -> int:
    """在 ``addr`` 处写入 24 字节 CPdxArray 头并把元素缓冲分配在游戏堆中。"""
    import cmdwin
    p = g.p
    alloc_ptr = p.base + O.G_DEFAULT_ALLOC
    if elem_count <= 0 or not raw_bytes:
        p.write(addr, struct.pack("<QiiQ", 0, 0, 0, alloc_ptr))
        return 0
    buf = cmdwin.alloc(g, len(raw_bytes))
    p.write(buf, raw_bytes)
    p.write(addr, struct.pack("<QiiQ", int(buf), int(elem_count), int(elem_count), alloc_ptr))
    return int(buf)


def _copy_parent_upgrades_to_cmd(
    g: Any,
    cmd_upgrades_addr: int,
    parent_var_ptr: int,
    override_upgrades: Optional[Dict[str, int]],
    catalog: Dict[str, Any],
) -> None:
    """从父变体深拷贝 CEquipmentUpgradesInstance(0x50B) 到命令对象，并按需覆写等级字节。"""
    p = g.p
    p.write(cmd_upgrades_addr, struct.pack("<Q", p.base + _OW.VARIANT_UPGRADES_VT))

    # 1. up1 (+0x08): CPdxArray<pair<CEquipmentUpgrade*, u8 level>> (stride 0x10)
    up1_bytes = bytearray()
    up1_cnt = 0
    if parent_var_ptr:
        d1 = p.u64(parent_var_ptr + _OW.VARIANT_UP_LEVELS + O.PDXARRAY_DATA)
        n1 = p.i32(parent_var_ptr + _OW.VARIANT_UP_LEVELS + O.PDXARRAY_SIZE)
        if d1 and 0 < n1 <= 32:
            raw1 = p.try_read(d1, n1 * 16) or b""
            n1 = min(n1, len(raw1) // 16)
            u_by_ptr = catalog.get("upgrades_by_ptr") or {}
            ov = {str(k): int(v) for k, v in (override_upgrades or {}).items()}
            for i in range(n1):
                up_ptr = struct.unpack_from("<Q", raw1, i * 16)[0]
                lv = raw1[i * 16 + 8]
                uk = u_by_ptr.get(int(up_ptr))
                if uk and uk in ov:
                    lv = max(0, min(255, int(ov[uk])))
                up1_bytes += struct.pack("<QB7x", int(up_ptr), int(lv))
                up1_cnt += 1
    _write_pdx_array(g, cmd_upgrades_addr + 0x08, bytes(up1_bytes), up1_cnt)

    # 2. up2 (+0x20) & up3 (+0x38): CPdxArray<CEquipmentUpgrade*> (stride 0x08)
    for dst_off, src_off in ((0x20, _OW.VARIANT_UP_LOCKED), (0x38, _OW.VARIANT_UP_ENABLED)):
        raw_ptrs = b""
        cnt = 0
        if parent_var_ptr:
            dn = p.u64(parent_var_ptr + src_off + O.PDXARRAY_DATA)
            nn = p.i32(parent_var_ptr + src_off + O.PDXARRAY_SIZE)
            if dn and 0 < nn <= 32:
                raw_ptrs = p.try_read(dn, nn * 8) or b""
                cnt = min(nn, len(raw_ptrs) // 8)
                raw_ptrs = raw_ptrs[:cnt * 8]
        _write_pdx_array(g, cmd_upgrades_addr + dst_off, raw_ptrs, cnt)


def build_create_variant_cmd(
    g: Any,
    *,
    tag_id: int,
    eq_type_ptr: int,
    parent_var_ptr: int,
    parent_packed_handle: Optional[int],
    name: str,
    slot_module_pairs: Sequence[Tuple[int, int]],
    upgrades: Optional[Dict[str, int]] = None,
    xp_cost: float = 0.0,
    icon: int = 0,
    mio_handle: int = 0,
    auto_upgrade_lines: bool = False,
    catalog: Optional[Dict[str, Any]] = None,
) -> int:
    """在游戏堆分配并按 PE 1.19.5.0 精确布局填充 ``CCreateEquipmentVariantCommand`` (size 0x190)。"""
    import cmdwin
    p = g.p
    cat = catalog or load_live_equipment_catalog(g)
    sz = _OW.DESIGN_SIZE_CREATE
    cmd = cmdwin.alloc(g, sz)
    p.write(cmd, b"\x00" * sz)
    _write_base_init(p, cmd)
    p.write(cmd, struct.pack("<Q", p.base + _OW.DESIGN_VT_CREATE))

    # +0x28 eq_type_ptr, +0x30 tag_id
    p.write(cmd + 0x28, struct.pack("<Qi", int(eq_type_ptr), int(tag_id)))

    # +0x34..+0x3C std::optional<CEquipmentVariantHandle>
    if parent_packed_handle:
        p.write(cmd + 0x34, struct.pack("<QB", int(parent_packed_handle), 1))
    else:
        p.write(cmd + 0x34, struct.pack("<QB", _OPTIONAL_EMPTY_TAG, 0))

    # +0x40..+0x5F std::string name
    _write_msvc_string(g, cmd + 0x40, name)

    # +0x60..+0xAF CEquipmentUpgradesInstance
    _copy_parent_upgrades_to_cmd(g, cmd + 0x60, parent_var_ptr, upgrades, cat)

    # +0xB0..+0xC7 CPdxArray<pair<i32 slot_id, CEquipmentModule*>> (stride 0x10)
    mod_buf = bytearray()
    for slot_id, mod_ptr in slot_module_pairs:
        mod_buf += struct.pack("<IIQ", int(slot_id), 0, int(mod_ptr))
    _write_pdx_array(g, cmd + 0xB0, bytes(mod_buf), len(slot_module_pairs))

    # +0xC8 icon
    p.write(cmd + 0xC8, struct.pack("<i", int(icon)))

    # +0xD0..+0x148 optional (空)
    p.write(cmd + 0xD0, bytes([_OPTIONAL_EMPTY_TAG]))
    p.write(cmd + 0x148, bytes([0]))

    # +0x150 i64 xp_cost (FIXED = 100000)
    xp_fixed = max(0, int(round(float(xp_cost) * O.FIXED)))
    p.write(cmd + 0x150, struct.pack("<q", xp_fixed))

    # +0x158..+0x15A flags (0, 0, 0), +0x15C u64 mio_handle
    p.write(cmd + 0x158, struct.pack("<BBB", 0, 0, 0))
    p.write(cmd + 0x15C, struct.pack("<Q", int(mio_handle)))

    # +0x168..+0x18C 尾部嵌套对象
    p.write(cmd + 0x168, struct.pack("<Q", p.base + _OW.DESIGN_VT_CREATE_TAIL))
    _write_pdx_array(g, cmd + 0x170, b"", 0)
    p.write(cmd + 0x188, struct.pack("<iB", 0, 1 if auto_upgrade_lines else 0))
    return int(cmd)


def build_update_variant_cmd(
    g: Any,
    *,
    target_packed_handle: int,
    eq_type_ptr: int,
    target_var_ptr: int,
    name: str,
    slot_module_pairs: Sequence[Tuple[int, int]],
    upgrades: Optional[Dict[str, int]] = None,
    xp_cost: float = 0.0,
    mio_handle: int = 0,
    catalog: Optional[Dict[str, Any]] = None,
) -> int:
    """构建 ``CUpdateEquipmentVariantCommand`` (size 0x180)。"""
    import cmdwin
    p = g.p
    cat = catalog or load_live_equipment_catalog(g)
    sz = _OW.DESIGN_SIZE_UPDATE
    cmd = cmdwin.alloc(g, sz)
    p.write(cmd, b"\x00" * sz)
    _write_base_init(p, cmd)
    p.write(cmd, struct.pack("<Q", p.base + _OW.DESIGN_VT_UPDATE))
    p.write(cmd + 0x28, struct.pack("<QQ", int(target_packed_handle), int(eq_type_ptr)))
    _write_msvc_string(g, cmd + 0x38, name)
    _copy_parent_upgrades_to_cmd(g, cmd + 0x58, target_var_ptr, upgrades, cat)
    mod_buf = bytearray()
    for slot_id, mod_ptr in slot_module_pairs:
        mod_buf += struct.pack("<IIQ", int(slot_id), 0, int(mod_ptr))
    _write_pdx_array(g, cmd + 0xA8, bytes(mod_buf), len(slot_module_pairs))
    p.write(cmd + 0xC0, bytes([_OPTIONAL_EMPTY_TAG]))
    p.write(cmd + 0x138, bytes([0]))
    xp_fixed = max(0, int(round(float(xp_cost) * O.FIXED)))
    p.write(cmd + 0x140, struct.pack("<q", xp_fixed))
    p.write(cmd + 0x148, struct.pack("<BBB", 0, 0, 0))
    p.write(cmd + 0x14C, struct.pack("<Q", int(mio_handle)))
    p.write(cmd + 0x158, struct.pack("<Q", p.base + _OW.DESIGN_VT_CREATE_TAIL))
    _write_pdx_array(g, cmd + 0x160, b"", 0)
    p.write(cmd + 0x178, struct.pack("<i", 0))
    return int(cmd)


def build_set_obsolete_cmd(g: Any, packed_variant_handle: int, obsolete: bool = True) -> int:
    """构建 ``CSetObsoleteEquipmentVariantCommand`` (size 0x38)。"""
    import cmdwin
    p = g.p
    sz = _OW.DESIGN_SIZE_SET_OBSOLETE
    cmd = cmdwin.alloc(g, sz)
    p.write(cmd, b"\x00" * sz)
    _write_base_init(p, cmd)
    p.write(cmd, struct.pack("<Q", p.base + _OW.DESIGN_VT_SET_OBSOLETE))
    p.write(cmd + 0x28, struct.pack("<QB", int(packed_variant_handle), 1 if obsolete else 0))
    return int(cmd)


def build_rename_variant_cmd(g: Any, packed_variant_handle: int, new_name: str) -> int:
    """构建 ``CRenameEquipmentVariantCommand`` (size 0x50)。"""
    import cmdwin
    p = g.p
    sz = _OW.DESIGN_SIZE_RENAME
    cmd = cmdwin.alloc(g, sz)
    p.write(cmd, b"\x00" * sz)
    _write_base_init(p, cmd)
    p.write(cmd, struct.pack("<Q", p.base + _OW.DESIGN_VT_RENAME))
    p.write(cmd + 0x28, struct.pack("<Q", int(packed_variant_handle)))
    _write_msvc_string(g, cmd + 0x30, new_name)
    return int(cmd)


def _find_parent_variant_for_chassis(
    g: Any,
    tag: str,
    chassis: str,
    *,
    catalog: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """在国家 ``PS_VARIANTS_ALL`` 中寻找指定底盘最适合作为父模板的变体（优先空白底盘）。"""
    p = g.p
    c = g._c(tag)
    ps = p.u64(c.ptr + O.CO_PRODUCTION_STATUS)
    all_ptrs = _arr(p, ps, O.PS_VARIANTS_ALL)
    active_set = set(_arr(p, ps, O.PS_VARIANTS_ACTIVE))
    best = None
    for vp in all_ptrs:
        if not vp:
            continue
        rec = read_variant_detail(
            g, vp, catalog=catalog, active_ptrs=active_set, db=None, estimate_stats=False
        )
        if rec["chassis"] != chassis:
            continue
        if rec["is_blank_chassis"]:
            return rec
        if best is None or (rec["is_active"] and not best["is_active"]):
            best = rec
    return best


def _resolve_variant_handle_in_country(
    g: Any,
    tag: str,
    variant: Any,
    *,
    catalog: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """按句柄 ``[70, id]`` / 打包 u64 / 变体指针 / 自定义名解析本国 ``CEquipmentVariant``。"""
    p = g.p
    c = g._c(tag)
    ps = p.u64(c.ptr + O.CO_PRODUCTION_STATUS)
    cat = catalog or load_live_equipment_catalog(g)
    all_ptrs = _arr(p, ps, O.PS_VARIANTS_ALL)
    active_set = set(_arr(p, ps, O.PS_VARIANTS_ACTIVE))

    want_handle: Optional[Tuple[int, int]] = None
    want_ptr: Optional[int] = None
    want_name: Optional[str] = None

    if isinstance(variant, (list, tuple)) and len(variant) == 2:
        want_handle = (int(variant[0]), int(variant[1]))
    elif isinstance(variant, int):
        if variant > 0x10000000000:
            want_ptr = int(variant)
        else:
            want_handle = _unpack_handle(int(variant))
    elif isinstance(variant, str):
        s = variant.strip()
        if s.lower().startswith("0x"):
            try:
                want_ptr = int(s, 16)
            except ValueError:
                want_name = s
        else:
            want_name = s

    matches = []
    for vp in all_ptrs:
        if not vp:
            continue
        rec = read_variant_detail(
            g, vp, catalog=cat, active_ptrs=active_set, db=None, estimate_stats=False
        )
        if want_ptr is not None and rec["ptr_int"] == want_ptr:
            return rec
        if want_handle is not None and tuple(rec["handle"]) == want_handle:
            return rec
        if want_name is not None and rec["name"] and rec["name"].lower() == want_name.lower():
            matches.append(rec)
    if matches:
        # 同名时优先未过时且最新创建的变体
        matches.sort(key=lambda r: (not r["is_obsolete"], r["handle"][1]), reverse=True)
        return matches[0]
    return None


def set_variant_obsolete(
    g: Any,
    variant: Any,
    obsolete: bool = True,
    *,
    tag: Optional[str] = None,
    dry_run: bool = False,
    probe_can_execute: bool = False,
) -> Dict[str, Any]:
    """将指定变体标记为过时（或恢复启用），经 ``WinCommandPipeline`` + 回读 ``+0x424`` 验真。"""
    import win_pipeline as _wp
    c = g._c(tag)
    rec = _resolve_variant_handle_in_country(g, c.tag, variant)
    if not rec:
        return {
            "ok": False,
            "status": "rejected",
            "blocked_by": "variant_not_found",
            "error": f"未在 {c.tag} 中找到变体: {variant!r}",
        }
    before_obs = bool(rec["is_obsolete"])
    want_obs = bool(obsolete)
    out: Dict[str, Any] = {
        "tag": c.tag,
        "variant_name": rec["name"],
        "chassis": rec["chassis"],
        "variant_handle": rec["handle"],
        "before_obsolete": before_obs,
        "target_obsolete": want_obs,
        "dry_run": bool(dry_run),
    }
    if before_obs == want_obs:
        out.update(ok=True, status="verified", after_obsolete=before_obs, note="already in target obsolete state")
        return out
    if dry_run and not probe_can_execute:
        out.update(ok=True, status="dry_run", after_obsolete=before_obs)
        return out

    pipe = _wp.WinCommandPipeline(g, require_exact_version=True, only_if_live=True)
    vp = rec["ptr_int"]
    packed = rec["packed_handle"]

    def _done():
        try:
            return bool(g.p.u8(vp + _OW.VARIANT_OBSOLETE)) == want_obs
        except Exception:
            return False

    def _readback(_g, _cmd, _post):
        after_obs = bool(_g.p.u8(vp + _OW.VARIANT_OBSOLETE))
        ok_rb = (after_obs == want_obs)
        return {
            "ok": ok_rb,
            "status": "verified" if ok_rb else "unverified",
            "after_obsolete": after_obs,
            "error": "" if ok_rb else f"obsolete remained {after_obs}",
        }

    res = pipe.run(
        build_fn=lambda _g: build_set_obsolete_cmd(_g, packed, want_obs),
        vt_rva=_OW.DESIGN_VT_SET_OBSOLETE,
        can_exec_rva=_OW.DESIGN_CANEXEC_SET_OBSOLETE,
        drain=True,
        seconds=2.0,
        done_fn=_done,
        dry_run=bool(dry_run),
        readback_fn=_readback,
    )
    d = res.to_dict()
    out.update(d)
    if dry_run:
        out["status"] = "can_execute_ok" if d.get("can_execute") else "rejected"
    elif d.get("blocked_by") == "can_execute_refused":
        out["status"] = "rejected"
    return out


def rename_equipment_variant(
    g: Any,
    variant: Any,
    new_name: str,
    *,
    tag: Optional[str] = None,
    dry_run: bool = False,
    probe_can_execute: bool = False,
) -> Dict[str, Any]:
    """重命名已有装备变体，经 ``WinCommandPipeline`` + 回读 ``+0x28`` 验真。"""
    import win_pipeline as _wp
    c = g._c(tag)
    clean_name = str(new_name or "").strip()
    if not clean_name:
        return {
            "ok": False,
            "status": "rejected",
            "blocked_by": "empty_name",
            "error": "新变体名不能为空",
        }
    rec = _resolve_variant_handle_in_country(g, c.tag, variant)
    if not rec:
        return {
            "ok": False,
            "status": "rejected",
            "blocked_by": "variant_not_found",
            "error": f"未在 {c.tag} 中找到变体: {variant!r}",
        }
    out: Dict[str, Any] = {
        "tag": c.tag,
        "chassis": rec["chassis"],
        "variant_handle": rec["handle"],
        "before_name": rec["name"],
        "target_name": clean_name,
        "dry_run": bool(dry_run),
    }
    if dry_run and not probe_can_execute:
        out.update(ok=True, status="dry_run", after_name=rec["name"])
        return out

    pipe = _wp.WinCommandPipeline(g, require_exact_version=True, only_if_live=True)
    vp = rec["ptr_int"]
    packed = rec["packed_handle"]

    def _done():
        try:
            return _read_std_string(g.p, vp + _OW.VARIANT_NAME) == clean_name
        except Exception:
            return False

    def _readback(_g, _cmd, _post):
        after_nm = _read_std_string(_g.p, vp + _OW.VARIANT_NAME)
        ok_rb = (after_nm == clean_name)
        return {
            "ok": ok_rb,
            "status": "verified" if ok_rb else "unverified",
            "after_name": after_nm,
            "error": "" if ok_rb else f"name remained {after_nm!r}",
        }

    res = pipe.run(
        build_fn=lambda _g: build_rename_variant_cmd(_g, packed, clean_name),
        vt_rva=_OW.DESIGN_VT_RENAME,
        can_exec_rva=_OW.DESIGN_CANEXEC_RENAME,
        drain=True,
        seconds=2.0,
        done_fn=_done,
        dry_run=bool(dry_run),
        readback_fn=_readback,
    )
    d = res.to_dict()
    out.update(d)
    if dry_run:
        out["status"] = "can_execute_ok" if d.get("can_execute") else "rejected"
    elif d.get("blocked_by") == "can_execute_refused":
        out["status"] = "rejected"
    return out


def design_equipment(
    g: Any,
    chassis: str,
    name: str,
    modules: Dict[str, str],
    *,
    upgrades: Optional[Dict[str, int]] = None,
    mark_old_obsolete: bool = False,
    auto_produce: bool = False,
    dry_run: bool = True,
    probe_can_execute: bool = False,
    tag: Optional[str] = None,
    db: Optional[Dict[str, Any]] = None,
    skip_static_validation: bool = False,
    _v_full_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """自由定制并创建装备变体（完整三层门禁 + 回读三态核验）。

    参数说明：
    - ``dry_run=True``（默认）：0 注入返回静态校验、XP 预算与属性预览；
      若同时传入 ``probe_can_execute=True``，则进一步构造命令调用真实引擎
      ``CCreateEquipmentVariantCommand::CanExecute (0x1A3B020)`` 探针，绝不修改存档。
    - ``dry_run=False``：全检通过后经 ``WinCommandPipeline.post_drained`` 投递，
      强制回读 ``PS_VARIANTS_ACTIVE`` 与对应军种 XP，返回 ``status='verified'/'rejected'/'unverified'``。
    """
    import win_pipeline as _wp

    clean_name = str(name or "").strip()
    if not clean_name:
        return {
            "ok": False,
            "status": "rejected",
            "blocked_by": "empty_name",
            "error": "变体名称不能为空",
        }

    c = g._c(tag)
    db = db or _DM.load_design_db()
    cat = load_live_equipment_catalog(g)
    xp_before = read_country_xp(g, c.tag)
    techs = set(g.researched(c.tag) or ())

    # 查找本国该底盘的父变体（确认底盘已解锁，且获取 eq_type_ptr 与默认槽位/升级基线）
    parent = _find_parent_variant_for_chassis(g, c.tag, chassis, catalog=cat)
    if not parent:
        return {
            "ok": False,
            "status": "rejected",
            "blocked_by": "chassis_not_unlocked",
            "chassis": chassis,
            "tag": c.tag,
            "error": f"{c.tag} 尚未解锁可设计底盘 {chassis!r}",
        }

    # 采集本国变体里所有已经出现过的模块（兼容特殊历史开局赠送模块）；复用调用方预扫结果避免重复扫描
    v_full = (
        _v_full_cache
        if isinstance(_v_full_cache, dict) and "variants" in _v_full_cache
        else equipment_variants(
            g, c.tag, include_obsolete=True, include_blank_chassis=True, designable_only=True
        )
    )
    known_mods = {
        mk for row in (v_full.get("variants") or ())
        for mk in (row.get("modules") or {}).values()
    }

    # 层 1：0 注入静态规则预检
    val = _DM.validate_design(
        chassis,
        modules,
        upgrades=upgrades,
        researched_techs=techs,
        parent_modules=parent.get("modules"),
        parent_upgrades=parent.get("upgrades"),
        db=db,
        known_active_modules=known_mods,
        check_techs=not skip_static_validation,
    )
    xp_branch = val.get("xp_branch") or _DM._domain_to_xp_branch(parent.get("domain", "land"))
    xp_cost = float(val.get("xp_cost") or 0.0)
    have_xp = float(xp_before.get(xp_branch, 0.0))

    out: Dict[str, Any] = {
        "tag": c.tag,
        "chassis": chassis,
        "name": clean_name,
        "domain": val.get("domain") or parent.get("domain"),
        "parent_handle": parent["handle"],
        "xp_branch": xp_branch,
        "xp_cost": xp_cost,
        "xp_before": have_xp,
        "modules": val.get("modules") or {},
        "upgrades": val.get("upgrades") or {},
        "preview_stats": val.get("preview_stats") or {},
        "resources": val.get("resources") or {},
        "warnings": val.get("warnings") or [],
        "dry_run": bool(dry_run),
    }

    if not skip_static_validation and not val.get("ok"):
        out.update(
            ok=False,
            status="rejected",
            blocked_by="invalid_design",
            errors=val.get("errors") or [],
            error="; ".join(val.get("errors") or ["设计未通过静态校验"]),
        )
        return out

    if not skip_static_validation and have_xp < xp_cost:
        out.update(
            ok=False,
            status="rejected",
            blocked_by="insufficient_xp",
            error=f"{xp_branch} XP 不足：需要 {xp_cost:.1f}，当前仅有 {have_xp:.1f}",
        )
        return out

    # 将 slot_key / module_key 翻译为活内存真实 (slot_id, CEquipmentModule*)，按引擎槽位顺序排列
    eq_type_ptr = parent["eq_type_ptr_int"]
    live_slots = read_eq_type_slots(g, eq_type_ptr)
    slot_key_to_live = {s["slot_key"]: s for s in live_slots}
    mods_by_key = cat.get("modules_by_key") or {}

    slot_module_pairs: List[Tuple[int, int]] = []
    # 先按引擎原始 slot 顺序添加，再追加未命中的自定义（仅用于非法探针测试）
    clean_mods = dict(out["modules"])
    ordered_keys = [s["slot_key"] for s in live_slots if s["slot_key"] in clean_mods]
    for sk in clean_mods:
        if sk not in ordered_keys:
            ordered_keys.append(sk)

    for sk in ordered_keys:
        mk = clean_mods[sk]
        s_info = slot_key_to_live.get(sk)
        m_info = mods_by_key.get(mk)
        if not s_info or not m_info:
            if not skip_static_validation:
                out.update(
                    ok=False,
                    status="rejected",
                    blocked_by="live_symbol_unresolved",
                    error=f"无法在活内存数据库解析槽位或模块：slot={sk!r}({bool(s_info)}) module={mk!r}({bool(m_info)})",
                )
                return out
            slot_module_pairs.append((int(s_info["slot_id"]) if s_info else -1, int(m_info["ptr"]) if m_info else 0))
            continue
        slot_module_pairs.append((int(s_info["slot_id"]), int(m_info["ptr"])))

    if dry_run and not probe_can_execute:
        out.update(ok=True, status="dry_run")
        return out

    # 层 2 & 层 3：通过 WinCommandPipeline 构造 + fake_vtable + CanExecute (+ post_drained)
    p = g.p
    ps = p.u64(c.ptr + O.CO_PRODUCTION_STATUS)
    before_active = set(_arr(p, ps, O.PS_VARIANTS_ACTIVE))
    before_all = set(_arr(p, ps, O.PS_VARIANTS_ALL))

    # 收集同底盘旧的非过时命名设计（绝不把空白父底盘标为过时，以免影响后续继续作为父模板）
    old_same_chassis = []
    if mark_old_obsolete:
        for row in v_full.get("variants") or ():
            if (
                row["chassis"] == chassis
                and not row["is_obsolete"]
                and not row.get("is_blank_chassis")
            ):
                old_same_chassis.append(row["handle"])

    pipe = _wp.WinCommandPipeline(g, require_exact_version=True, only_if_live=True)

    def _build(_g):
        return build_create_variant_cmd(
            _g,
            tag_id=int(c.tag_id),
            eq_type_ptr=eq_type_ptr,
            parent_var_ptr=parent["ptr_int"],
            parent_packed_handle=parent["packed_handle"],
            name=clean_name,
            slot_module_pairs=slot_module_pairs,
            upgrades=out["upgrades"],
            xp_cost=xp_cost,
            icon=int(parent.get("icon") or 0),
            mio_handle=0,
            auto_upgrade_lines=False,
            catalog=cat,
        )

    def _done():
        try:
            cur_act = set(_arr(p, p.u64(g._c(c.tag).ptr + O.CO_PRODUCTION_STATUS), O.PS_VARIANTS_ACTIVE))
            return bool(cur_act - before_active)
        except Exception:
            return False

    def _readback(_g, _cmd, _post):
        ps_now = _g.p.u64(_g._c(c.tag).ptr + O.CO_PRODUCTION_STATUS)
        after_active = _arr(_g.p, ps_now, O.PS_VARIANTS_ACTIVE)
        after_all = _arr(_g.p, ps_now, O.PS_VARIANTS_ALL)
        new_ptrs = [vp for vp in after_active if vp not in before_active]
        if not new_ptrs:
            new_ptrs = [vp for vp in after_all if vp not in before_all]
        xp_after_map = read_country_xp(_g, c.tag)
        xp_after = float(xp_after_map.get(xp_branch, 0.0))
        xp_spent = round(have_xp - xp_after, 2)
        if not new_ptrs:
            return {
                "ok": False,
                "status": "unverified",
                "xp_after": xp_after,
                "xp_spent": xp_spent,
                "error": "命令已投递但 PS_VARIANTS_ACTIVE 未出现新变体",
            }
        # 取匹配名称的新变体，默认取最后一个新增项
        chosen_vp = new_ptrs[-1]
        for vp in new_ptrs:
            if _read_std_string(_g.p, vp + _OW.VARIANT_NAME) == clean_name:
                chosen_vp = vp
                break
        detail = read_variant_detail(_g, chosen_vp, catalog=cat, active_ptrs=after_active, db=db)
        name_ok = (detail["name"] == clean_name)
        chassis_ok = (detail["chassis"] == chassis)
        xp_ok = (xp_cost <= 0.01) or (abs(xp_spent - xp_cost) <= 0.5)
        verified = bool(name_ok and chassis_ok and detail["is_active"])
        return {
            "ok": verified,
            "status": "verified" if verified else "unverified",
            "xp_after": xp_after,
            "xp_spent": xp_spent,
            "xp_match": xp_ok,
            "variant_ptr": detail["ptr"],
            "variant_handle": detail["handle"],
            "created_variant": {k: v for k, v in detail.items() if not k.endswith("_int")},
            "error": "" if verified else f"新变体回读校验不一致 (name={detail['name']!r}, chassis={detail['chassis']!r})",
        }

    res = pipe.run(
        build_fn=_build,
        vt_rva=_OW.DESIGN_VT_CREATE,
        can_exec_rva=_OW.DESIGN_CANEXEC_CREATE,
        drain=True,
        seconds=2.5,
        done_fn=_done,
        dry_run=bool(dry_run),
        readback_fn=_readback,
    )
    d = res.to_dict()
    out.update(d)

    if dry_run:
        out["status"] = "can_execute_ok" if d.get("can_execute") else "rejected"
        return out

    if d.get("blocked_by") == "can_execute_refused":
        out["status"] = "rejected"
        return out

    # 新建验证通过后，按需把旧变体标过时并自动新建产线
    if out.get("status") == "verified":
        if mark_old_obsolete and old_same_chassis:
            obs_results = []
            for oh in old_same_chassis:
                obs_results.append(
                    set_variant_obsolete(g, oh, obsolete=True, tag=c.tag, dry_run=False)
                )
            out["obsoleted_old"] = obs_results
        if auto_produce and out.get("variant_handle"):
            try:
                prod_res = g.create_production_line(
                    chassis,
                    tag=c.tag,
                    dry_run=False,
                    variant_handle=out["variant_handle"],
                )
            except TypeError:
                prod_res = g.create_production_line(chassis, tag=c.tag, dry_run=False)
            out["production_line"] = prod_res
    return out


def design_equipment_preset(
    g: Any,
    preset: str,
    *,
    name: Optional[str] = None,
    auto_produce: bool = False,
    mark_old_obsolete: bool = False,
    dry_run: bool = True,
    probe_can_execute: bool = False,
    tag: Optional[str] = None,
    db: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一键老手蓝图预设（含科技自适应降级裁剪 + XP/属性预览 + 实机三态闭环）。"""
    from api import enter_read_scope

    with enter_read_scope(g):
        c = g._c(tag)
        db = db or _DM.load_design_db()
        techs = set(g.researched(c.tag) or ())
        v_full = equipment_variants(
            g, c.tag, include_obsolete=True, include_blank_chassis=True, designable_only=True
        )

        avail_chassis = set()
        parent_mods: Dict[str, Dict[str, str]] = {}
        parent_ups: Dict[str, Dict[str, int]] = {}
        known_mods = set()
        for row in v_full.get("variants") or ():
            ck = row["chassis"]
            avail_chassis.add(ck)
            for mk in (row.get("modules") or {}).values():
                known_mods.add(mk)
            if row.get("is_blank_chassis") or ck not in parent_mods:
                parent_mods[ck] = dict(row.get("modules") or {})
                parent_ups[ck] = dict(row.get("upgrades") or {})

        resolved = _DM.resolve_preset(
            preset,
            techs,
            available_chassis=avail_chassis,
            parent_modules_by_chassis=parent_mods,
            parent_upgrades_by_chassis=parent_ups,
            custom_name=name,
            db=db,
            known_active_modules=known_mods,
        )
        if not resolved.get("ok"):
            return {
                "ok": False,
                "status": "rejected",
                "blocked_by": "preset_unavailable",
                "preset": preset,
                "tag": c.tag,
                "chassis": resolved.get("chassis"),
                "adaptations": resolved.get("adaptations") or [],
                "errors": resolved.get("errors") or [],
                "error": resolved.get("error") or "; ".join(resolved.get("errors") or ["预设不可用"]),
            }

        res = design_equipment(
            g,
            chassis=resolved["chassis"],
            name=resolved["name"],
            modules=resolved["modules"],
            upgrades=resolved.get("upgrades"),
            mark_old_obsolete=mark_old_obsolete,
            auto_produce=auto_produce,
            dry_run=dry_run,
            probe_can_execute=probe_can_execute,
            tag=c.tag,
            db=db,
            _v_full_cache=v_full,
        )
        res["preset"] = preset
        res["preset_title"] = resolved.get("title")
        res["adaptations"] = resolved.get("adaptations") or []
        return res
