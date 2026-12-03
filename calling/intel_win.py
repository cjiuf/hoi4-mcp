"""P3.2 情报机构（La Résistance）Windows PE 1.19.5.0 只读与原生命令层。

全部结构体偏移与命令虚表均经 PE 1.19.5.0 反汇编与 1940 GER 活档（Abwehr + 16 升级 + 4 特工）
零注入双重实证，统一收口于 `calling/offsets_win.py`：
  - `CCountry + CO_INTELLIGENCE_AGENCY (0xFC0)` -> `CIntelligenceAgency*`
    * `+0x60`: `CPdxArray<{CAgencyUpgrade*, i32 level}>` (stride `0x10`)
    * `+0x80`: `std::string` 机构名（如 `'Abwehr'`）
    * `+0xA0`: `std::string` Logo 键
    * `+0xC0`/`+0xC1`: `u8 is_created` / `u8 is_creating`
    * `+0xC8`: `i32` 当前升级进度固定点
    * `+0xD0`: `CAgencyUpgrade*` 当前研发中升级
    * `+0xF0`: `CPdxArray<COperativeLeader*>` 在役特工列表
    * `+0x120`: `CPdxArray` 排队升级
  - `CCountry + CO_OPERATIONS_REAL (0x15A8)` -> `CCountryOperationManager*`

所有写命令均严格遵守三态核验流程（`dry_run=True` 保持 0 注入预检；真实执行经
`cmdwin.build_by_vt` -> `CanExecute` -> `attach_fake_vtable` -> `post_drained` -> 回读验真）。
"""
from __future__ import annotations

import os
import re
import struct
from typing import Any, Dict, List, Optional, Tuple

import offsets_win as _OW

# 结构体偏移与虚表常量（全部源自 offsets_win 单一真源）
CO_INTELLIGENCE_AGENCY = _OW.CO_INTELLIGENCE_AGENCY
CO_OPERATIONS_REAL = _OW.CO_OPERATIONS_REAL
G_DEFAULT_ALLOC = _OW.G_DEFAULT_ALLOC

VT_AGENCY = _OW.INTEL_VT_AGENCY
VT_UPGRADE = _OW.INTEL_VT_UPGRADE
VT_OPERATIVE = _OW.INTEL_VT_OPERATIVE
VT_OP_MGR = _OW.INTEL_VT_OP_MGR

AG_COUNTRY = _OW.INTEL_AG_COUNTRY
AG_UPGRADES = _OW.INTEL_AG_UPGRADES
AG_UPGRADE_STRIDE = _OW.INTEL_AG_UPGRADE_STRIDE
AG_NAME = _OW.INTEL_AG_NAME
AG_LOGO = _OW.INTEL_AG_LOGO
AG_CREATED = _OW.INTEL_AG_CREATED
AG_CREATING = _OW.INTEL_AG_CREATING
AG_UPGRADE_PROGRESS = _OW.INTEL_AG_UPGRADE_PROGRESS
AG_CUR_UPGRADE = _OW.INTEL_AG_CUR_UPGRADE
AG_OPERATIVES = _OW.INTEL_AG_OPERATIVES
AG_QUEUE = _OW.INTEL_AG_QUEUE
AG_CRYPTO = _OW.INTEL_AG_CRYPTO

UPG_ID = _OW.INTEL_UPG_ID
UPG_VALID = _OW.INTEL_UPG_VALID
UPG_KEY = _OW.INTEL_UPG_KEY

OP_HANDLE = _OW.INTEL_OP_HANDLE
OP_KEY = _OW.INTEL_OP_KEY
OP_NAME = _OW.INTEL_OP_NAME
OP_OWNER_TAG = _OW.INTEL_OP_OWNER_TAG

# 命令虚表 / 尺寸 / CanExecute
VT_CREATE = _OW.INTEL_VT_CREATE
SIZE_CREATE = _OW.INTEL_SIZE_CREATE
CANEXEC_CREATE = _OW.INTEL_CANEXEC_CREATE

VT_CANCEL_CREATE = _OW.INTEL_VT_CANCEL_CREATE
SIZE_CANCEL_CREATE = _OW.INTEL_SIZE_CANCEL_CREATE
CANEXEC_CANCEL_CREATE = _OW.INTEL_CANEXEC_CANCEL_CREATE

VT_UPGRADE_CMD = _OW.INTEL_VT_UPGRADE_CMD
SIZE_UPGRADE_CMD = _OW.INTEL_SIZE_UPGRADE_CMD
CANEXEC_UPGRADE_CMD = _OW.INTEL_CANEXEC_UPGRADE_CMD

VT_QUEUE_UPGRADE = _OW.INTEL_VT_QUEUE_UPGRADE
SIZE_QUEUE_UPGRADE = _OW.INTEL_SIZE_QUEUE_UPGRADE
CANEXEC_QUEUE_UPGRADE = _OW.INTEL_CANEXEC_QUEUE_UPGRADE

VT_RECRUIT_OP = _OW.INTEL_VT_RECRUIT_OP
SIZE_RECRUIT_OP = _OW.INTEL_SIZE_RECRUIT_OP
CANEXEC_RECRUIT_OP = _OW.INTEL_CANEXEC_RECRUIT_OP

VT_SPYMASTER = _OW.INTEL_VT_SPYMASTER
SIZE_SPYMASTER = _OW.INTEL_SIZE_SPYMASTER
CANEXEC_SPYMASTER = _OW.INTEL_CANEXEC_SPYMASTER

VT_INTEL_SET_MISSION = _OW.INTEL_VT_SET_MISSION
SIZE_INTEL_SET_MISSION = _OW.INTEL_SIZE_SET_MISSION
CANEXEC_INTEL_SET_MISSION = _OW.INTEL_CANEXEC_SET_MISSION

VT_CREATE_OPERATION = _OW.INTEL_VT_CREATE_OPERATION
SIZE_CREATE_OPERATION = _OW.INTEL_SIZE_CREATE_OPERATION
CANEXEC_CREATE_OPERATION = _OW.INTEL_CANEXEC_CREATE_OPERATION

VT_LAUNCH_OPERATION = _OW.INTEL_VT_LAUNCH_OPERATION
SIZE_LAUNCH_OPERATION = _OW.INTEL_SIZE_LAUNCH_OPERATION
CANEXEC_LAUNCH_OPERATION = _OW.INTEL_CANEXEC_LAUNCH_OPERATION

# 特工任务类型编码（PE 1.19.5.0 CSetOperativeMissionCommand::CanExecute 0x1ABE5DF switch 0..9）
OPERATIVE_MISSION_TYPES: Dict[str, int] = {
    "no_mission": 0,
    "build_intel_network": 1,
    "quiet_intel_network": 2,
    "counter_intelligence": 3,
    "root_out_resistance": 4,
    "boost_ideology": 5,
    "propaganda": 6,
    "control_trade": 7,
    "diplomatic_pressure": 8,
    "rescue_operative": 9,
}

# 高价值秘密行动摘要（配合 common/operations/*.txt 动态补充）
KNOWN_OPERATIONS: Dict[str, Dict[str, Any]] = {
    "operation_collaboration_government": {
        "name": "Prepare Collaboration Government",
        "operatives": 2,
        "notes": "战前对 FRA/SOV/POL 等关键敌国建立合作政府，显著降低投降门槛并提高战后顺从度",
    },
    "operation_infiltrate_civilian": {"name": "Infiltrate Civilian Administration", "operatives": 2},
    "operation_infiltrate_army": {"name": "Infiltrate Army", "operatives": 2},
    "operation_infiltrate_navy": {"name": "Infiltrate Navy", "operatives": 2},
    "operation_infiltrate_airforce": {"name": "Infiltrate Airforce", "operatives": 2},
    "operation_steal_tech_civilian": {"name": "Steal Industrial Blueprints", "operatives": 2},
    "operation_steal_tech_army": {"name": "Steal Army Blueprints", "operatives": 2},
    "operation_capture_cipher": {"name": "Capture Cipher", "operatives": 2},
    "operation_boost_resistance": {"name": "Boost Resistance", "operatives": 2},
    "operation_coordinated_strike": {"name": "Coordinated Strike", "operatives": 2},
}


def _heap_ptr(addr: int) -> bool:
    return 0x10000 < int(addr or 0) < 0x7F0000000000


def _read_msvc_str(p: Any, addr: int) -> str:
    try:
        n = int(p.u64(addr + 0x10))
        cap = int(p.u64(addr + 0x18))
        if not (0 < n <= cap < 256 and cap >= 15):
            return ""
        raw = p.read(addr, n) if cap <= 15 else p.read(int(p.u64(addr)), n)
        return raw.decode("utf-8", "replace")
    except Exception:
        return ""


def _pack_handle(h: Any) -> Optional[int]:
    """将 `[type, id]` / 64 位整数 / 十六进制串规范化为 64 位打包句柄。"""
    if h is None:
        return None
    if isinstance(h, (list, tuple)) and len(h) == 2:
        ht, hi = int(h[0]), int(h[1])
        if ht <= 0 or hi < 0:
            return None
        return ((hi & 0xFFFFFFFF) << 32) | (ht & 0xFFFFFFFF)
    if isinstance(h, str):
        s = h.strip()
        if not s:
            return None
        try:
            val = int(s, 16) if s.lower().startswith("0x") else int(s)
        except ValueError:
            return None
        return val if val > 0 else None
    if isinstance(h, int):
        return h if h > 0 else None
    return None


def _unpack_handle(packed: int) -> List[int]:
    v = int(packed or 0)
    return [v & 0xFFFFFFFF, (v >> 32) & 0xFFFFFFFF]


def _read_upgrade_info(p: Any, up_ptr: int) -> Optional[Dict[str, Any]]:
    if not _heap_ptr(up_ptr):
        return None
    try:
        key = _read_msvc_str(p, up_ptr + UPG_KEY)
        uid = int(p.i32(up_ptr + UPG_ID))
        valid = bool(p.u8(up_ptr + UPG_VALID))
        if not key:
            return None
        return {
            "key": key,
            "id": uid,
            "valid": valid,
            "ptr": hex(int(up_ptr)),
        }
    except Exception:
        return None


def agency_status(g: Any, tag: Optional[str] = None) -> Dict[str, Any]:
    """100% 纯只读 0 注入：读取指定国家情报机构、已完成/研发中升级、在役特工与行动管理器状态。"""
    p = getattr(g, "p", None)
    co = g._c(tag)
    my_tag = str(co.tag or "").upper()
    tag_id = int(co.tag_id)
    if p is None:
        return {"ok": False, "tag": my_tag, "error": "no process handle"}

    try:
        ag = int(p.u64(co.ptr + CO_INTELLIGENCE_AGENCY) or 0)
    except Exception as exc:
        return {"ok": False, "tag": my_tag, "error": "cannot read CIntelligenceAgency*: %s" % exc}

    if not _heap_ptr(ag):
        return {
            "ok": True,
            "tag": my_tag,
            "tag_id": tag_id,
            "agency_ptr": None,
            "created": False,
            "creating": False,
            "name": None,
            "logo": None,
            "completed_upgrades": [],
            "completed_upgrade_count": 0,
            "current_upgrade": None,
            "upgrade_progress_raw": 0,
            "queued_upgrades_count": 0,
            "operatives": [],
            "operative_count": 0,
            "operation_manager_ptr": None,
            "active_operations_count": 0,
        }

    created = bool(p.u8(ag + AG_CREATED))
    creating = bool(p.u8(ag + AG_CREATING))
    name = _read_msvc_str(p, ag + AG_NAME) or None
    logo = _read_msvc_str(p, ag + AG_LOGO) or None
    prog_raw = 0
    try:
        prog_raw = int(p.i32(ag + AG_UPGRADE_PROGRESS))
    except Exception:
        prog_raw = 0

    # 当前正在研发的升级
    cur_upg = None
    try:
        cur_ptr = int(p.u64(ag + AG_CUR_UPGRADE) or 0)
        if _heap_ptr(cur_ptr):
            cur_upg = _read_upgrade_info(p, cur_ptr)
    except Exception:
        cur_upg = None

    # 已完成升级列表（CPdxArray<{CAgencyUpgrade*, i32 level}>，stride = 0x10）
    completed: List[Dict[str, Any]] = []
    try:
        u_data = int(p.u64(ag + AG_UPGRADES) or 0)
        u_cap = int(p.i32(ag + AG_UPGRADES + 8))
        u_cnt = int(p.i32(ag + AG_UPGRADES + 0x0C))
        if _heap_ptr(u_data) and 0 < u_cnt <= max(u_cap, u_cnt) <= 256:
            raw_u = p.read(u_data, u_cnt * AG_UPGRADE_STRIDE)
            if len(raw_u) == u_cnt * AG_UPGRADE_STRIDE:
                for i in range(u_cnt):
                    up_ptr, lv = struct.unpack_from("<Qi", raw_u, i * AG_UPGRADE_STRIDE)
                    info = _read_upgrade_info(p, up_ptr)
                    if info:
                        info["level"] = int(lv)
                        completed.append(info)
    except Exception:
        pass

    # 排队升级数量
    q_cnt = 0
    try:
        q_c = int(p.i32(ag + AG_QUEUE + 0x0C))
        if 0 <= q_c <= 64:
            q_cnt = q_c
    except Exception:
        q_cnt = 0

    # 在役特工列表（CPdxArray<COperativeLeader*>）
    operatives: List[Dict[str, Any]] = []
    try:
        o_data = int(p.u64(ag + AG_OPERATIVES) or 0)
        o_cap = int(p.i32(ag + AG_OPERATIVES + 8))
        o_cnt = int(p.i32(ag + AG_OPERATIVES + 0x0C))
        if _heap_ptr(o_data) and 0 < o_cnt <= max(o_cap, o_cnt) <= 64:
            op_ptrs = struct.unpack("<%dQ" % o_cnt, p.read(o_data, o_cnt * 8))
            for op in op_ptrs:
                if not _heap_ptr(op):
                    continue
                h_raw = int(p.u64(op + OP_HANDLE) or 0)
                okey = _read_msvc_str(p, op + OP_KEY)
                oname = _read_msvc_str(p, op + OP_NAME)
                try:
                    owner_tid = int(p.i32(op + OP_OWNER_TAG))
                except Exception:
                    owner_tid = tag_id
                operatives.append({
                    "ptr": hex(int(op)),
                    "handle": _unpack_handle(h_raw),
                    "packed_handle": h_raw,
                    "handle_hex": hex(h_raw),
                    "key": okey or None,
                    "name": oname or okey or None,
                    "owner_tag_id": owner_tid,
                })
    except Exception:
        pass

    # 秘密行动管理器（CCountry + 0x15A8 -> CCountryOperationManager*）
    op_mgr_ptr = 0
    active_ops_cnt = 0
    try:
        om = int(p.u64(co.ptr + CO_OPERATIONS_REAL) or 0)
        if _heap_ptr(om):
            op_mgr_ptr = om
            oc = int(p.i32(om + 0x1C))
            if 0 <= oc <= 128:
                active_ops_cnt = oc
    except Exception:
        pass

    return {
        "ok": True,
        "tag": my_tag,
        "tag_id": tag_id,
        "agency_ptr": hex(ag),
        "created": created,
        "creating": creating,
        "name": name,
        "logo": logo,
        "completed_upgrades": completed,
        "completed_upgrade_count": len(completed),
        "current_upgrade": cur_upg,
        "upgrade_progress_raw": prog_raw,
        "queued_upgrades_count": q_cnt,
        "operatives": operatives,
        "operative_count": len(operatives),
        "operation_manager_ptr": hex(op_mgr_ptr) if op_mgr_ptr else None,
        "active_operations_count": active_ops_cnt,
    }


def _find_game_dir() -> Optional[str]:
    """定位 HOI4 安装目录（统一复用 config.game_dir，兜底 HOI4_PATH）。"""
    try:
        import config
        gd = config.game_dir(required=False)
        if gd and os.path.isdir(gd):
            return gd
    except Exception:
        pass
    env_gd = os.environ.get("HOI4_PATH")
    if env_gd and os.path.isdir(env_gd):
        return env_gd
    return None


def agency_upgrade_catalog(g: Any = None, tag: Optional[str] = None) -> Dict[str, Any]:
    """纯只读枚举情报机构升级目录（静态解析游戏脚本 + 叠加本国活档已完成等级）。"""
    completed_levels: Dict[str, int] = {}
    if g is not None:
        try:
            st = agency_status(g, tag=tag)
            for row in (st.get("completed_upgrades") or ()):
                if row.get("key"):
                    completed_levels[str(row["key"])] = int(row.get("level") or 1)
        except Exception:
            pass

    items: List[Dict[str, Any]] = []
    seen = set()
    gd = _find_game_dir()
    if gd:
        upg_dir = os.path.join(gd, "common", "intelligence_agency_upgrades")
        if os.path.isdir(upg_dir):
            pat = re.compile(r"^\s*(upgrade_[a-zA-Z0-9_]+)\s*=\s*\{")
            for fn in sorted(os.listdir(upg_dir)):
                if not fn.endswith(".txt"):
                    continue
                fp = os.path.join(upg_dir, fn)
                try:
                    with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            m = pat.match(line)
                            if m:
                                k = m.group(1)
                                if k not in seen:
                                    seen.add(k)
                                    items.append({
                                        "key": k,
                                        "level": completed_levels.get(k, 0),
                                        "completed": k in completed_levels,
                                    })
                except Exception:
                    continue

    # 补充任何活档里存在但目录未扫描到的升级键
    for k, lv in sorted(completed_levels.items()):
        if k not in seen:
            items.append({"key": k, "level": lv, "completed": True})

    return {
        "ok": True,
        "count": len(items),
        "completed_count": len(completed_levels),
        "upgrades": items,
    }


def _resolve_upgrade_ptr(g: Any, upgrade_key: str, tag: Optional[str] = None) -> Tuple[int, Optional[Dict[str, Any]]]:
    """0 注入查找指定 upgrade_key 对应的活内存 CAgencyUpgrade* 指针。"""
    want = str(upgrade_key or "").strip()
    if not want:
        return 0, None
    # 支持直接传十六进制指针
    if want.lower().startswith("0x"):
        try:
            ptr_i = int(want, 16)
            if _heap_ptr(ptr_i):
                info = _read_upgrade_info(g.p, ptr_i)
                return ptr_i, info or {"key": want, "ptr": hex(ptr_i)}
        except Exception:
            pass

    # 1. 先从本国机构已有升级/研发中升级 O(1) 查找
    st = agency_status(g, tag=tag)
    for row in (st.get("completed_upgrades") or ()):
        if row.get("key") == want and row.get("ptr"):
            return int(row["ptr"], 16), row
    cur = st.get("current_upgrade")
    if isinstance(cur, dict) and cur.get("key") == want and cur.get("ptr"):
        return int(cur["ptr"], 16), cur

    # 2. 兜底使用单类虚表扫描定位全部 CAgencyUpgrade*
    if hasattr(g, "win_scan_class"):
        try:
            for ptr in (g.win_scan_class("CAgencyUpgrade") or ()):
                info = _read_upgrade_info(g.p, int(ptr))
                if info and info.get("key") == want:
                    return int(ptr), info
        except Exception:
            pass
    return 0, None


# ------------------------------------------------------------------ 写命令构造与发送
def _exec_intel_cmd(
    g: Any,
    vt_rva: int,
    size: int,
    canexec_rva: int,
    fields: List[Tuple[int, str, Any]],
    *,
    cmd_name: str,
    wait: float = 5.0,
    done_fn=None,
) -> Dict[str, Any]:
    """统一的 P3.2 情报命令发送管道（CanExecute -> fake_vtable -> post_drained）。"""
    import cmdwin
    own = g._inj is None
    if own:
        g.attach()
    try:
        cmd = cmdwin.build_by_vt(g, vt_rva, size, fields)
        can_ok = bool(cmdwin.can_exec(g, cmd, canexec_rva))
        res: Dict[str, Any] = {
            "command": cmd_name,
            "cmd_ptr": hex(cmd),
            "can_execute": can_ok,
        }
        if not can_ok:
            res["ok"] = False
            res["error"] = "%s::CanExecute refused" % cmd_name
            return res
        try:
            posted = cmdwin.post_drained(g, cmd, seconds=min(2.5, float(wait or 5.0)), done_fn=done_fn)
        except TypeError:
            posted = cmdwin.post_drained(g, cmd, seconds=min(2.5, float(wait or 5.0)))
        res["posted"] = posted
        res["ok"] = bool(posted.get("posted") if isinstance(posted, dict) else posted)
        if not res["ok"]:
            res["error"] = "%s Post refused" % cmd_name
        return res
    finally:
        if own:
            g.detach()


def _build_handle_array_fields(g: Any, off: int, handles: List[int]) -> List[Tuple[int, str, Any]]:
    import cmdwin
    p = g.p
    hs = [int(h) & 0xFFFFFFFFFFFFFFFF for h in handles if h]
    n = len(hs)
    if n:
        data = cmdwin.alloc(g, 8 * n)
        p.write(data, b"".join(struct.pack("<Q", h) for h in hs))
    else:
        data = 0
    return [
        (off, "<Q", data),
        (off + 8, "<i", n),
        (off + 0x0C, "<i", n),
        (off + 0x10, "<Q", p.base + G_DEFAULT_ALLOC),
    ]


def create_intelligence_agency(g: Any, tag: Optional[str] = None,
                               dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """创建情报机构（CIntelligenceAgencyCreationCommand，vt=0x2AA6DA0, size=0x30）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if st.get("created") or st.get("creating"):
        return {
            "ok": False,
            "blocked_by": "agency_already_exists",
            "tag": st["tag"],
            "name": st.get("name"),
            "created": st.get("created"),
            "creating": st.get("creating"),
            "error": "该国情报机构已建成或正在创建中（name=%r）" % (st.get("name"),),
        }
    info = {
        "ok": True,
        "tag": st["tag"],
        "tag_id": st["tag_id"],
        "dry_run": bool(dry_run),
        "command": "CIntelligenceAgencyCreationCommand",
    }
    if dry_run:
        info["note"] = "dry_run=True（0 注入）：预检通过，可创建情报机构。"
        return info

    def _done():
        cur = agency_status(g, tag=st["tag"])
        return bool(cur.get("created") or cur.get("creating"))

    res = _exec_intel_cmd(
        g, VT_CREATE, SIZE_CREATE, CANEXEC_CREATE,
        [(0x28, "<i", int(st["tag_id"]))],
        cmd_name="CIntelligenceAgencyCreationCommand",
        wait=wait, done_fn=_done,
    )
    res["tag"] = st["tag"]
    res["status_after"] = agency_status(g, tag=st["tag"])
    return res


def cancel_agency_creation(g: Any, tag: Optional[str] = None,
                           dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """取消正在创建中的情报机构（CIntelligenceAgencyCancelCreationCommand）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("creating"):
        return {
            "ok": False,
            "blocked_by": "agency_not_creating",
            "tag": st["tag"],
            "error": "当前未处于情报机构创建中状态",
        }
    if dry_run:
        return {"ok": True, "tag": st["tag"], "dry_run": True,
                "command": "CIntelligenceAgencyCancelCreationCommand"}
    res = _exec_intel_cmd(
        g, VT_CANCEL_CREATE, SIZE_CANCEL_CREATE, CANEXEC_CANCEL_CREATE,
        [(0x28, "<i", int(st["tag_id"]))],
        cmd_name="CIntelligenceAgencyCancelCreationCommand",
        wait=wait,
    )
    res["tag"] = st["tag"]
    return res


def upgrade_intelligence_agency(g: Any, upgrade_key: str, tag: Optional[str] = None,
                                queue: bool = False, queue_index: int = 0,
                                dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """启动或排队情报机构升级（CIntelligenceAgencyUpgradeCommand / QueueUpgradeCommand）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("created"):
        return {
            "ok": False,
            "blocked_by": "agency_not_created",
            "tag": st["tag"],
            "error": "情报机构尚未建成，请先调用 create_intelligence_agency",
        }
    up_ptr, up_info = _resolve_upgrade_ptr(g, upgrade_key, tag=st["tag"])
    if not up_ptr:
        return {
            "ok": False,
            "blocked_by": "upgrade_not_found",
            "tag": st["tag"],
            "upgrade_key": upgrade_key,
            "error": "未找到升级项 %r 对应的活内存 CAgencyUpgrade* 指针" % (upgrade_key,),
        }
    info = {
        "ok": True,
        "tag": st["tag"],
        "tag_id": st["tag_id"],
        "upgrade": up_info,
        "upgrade_ptr": hex(up_ptr),
        "queue": bool(queue),
        "dry_run": bool(dry_run),
        "command": "CIntelligenceAgencyQueueUpgradeCommand" if queue else "CIntelligenceAgencyUpgradeCommand",
    }
    if dry_run:
        info["note"] = "dry_run=True（0 注入）：已解析升级对象指针并通过前置校验。"
        return info

    if queue:
        fields = [
            (0x28, "<i", int(st["tag_id"])),
            (0x30, "<Q", int(up_ptr)),
            (0x38, "<i", int(queue_index)),
        ]
        res = _exec_intel_cmd(
            g, VT_QUEUE_UPGRADE, SIZE_QUEUE_UPGRADE, CANEXEC_QUEUE_UPGRADE,
            fields, cmd_name="CIntelligenceAgencyQueueUpgradeCommand", wait=wait,
        )
    else:
        fields = [
            (0x28, "<i", int(st["tag_id"])),
            (0x30, "<Q", int(up_ptr)),
        ]
        res = _exec_intel_cmd(
            g, VT_UPGRADE_CMD, SIZE_UPGRADE_CMD, CANEXEC_UPGRADE_CMD,
            fields, cmd_name="CIntelligenceAgencyUpgradeCommand", wait=wait,
        )
    res["tag"] = st["tag"]
    res["upgrade"] = up_info
    res["status_after"] = agency_status(g, tag=st["tag"])
    return res


def recruit_operative(g: Any, operative_handle: Any, tag: Optional[str] = None,
                      dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """招募一名候选特工（CRecruitOperativeCommand，vt=0x2AA7760, size=0x38）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("created"):
        return {"ok": False, "blocked_by": "agency_not_created", "tag": st["tag"],
                "error": "情报机构尚未建成"}
    packed = _pack_handle(operative_handle)
    if not packed:
        return {"ok": False, "blocked_by": "invalid_operative_handle",
                "error": "无效的 operative_handle: %r" % (operative_handle,)}
    if dry_run:
        return {
            "ok": True,
            "tag": st["tag"],
            "operative_handle": _unpack_handle(packed),
            "packed_handle": packed,
            "dry_run": True,
            "command": "CRecruitOperativeCommand",
        }
    res = _exec_intel_cmd(
        g, VT_RECRUIT_OP, SIZE_RECRUIT_OP, CANEXEC_RECRUIT_OP,
        [(0x28, "<i", int(st["tag_id"])), (0x2C, "<Q", int(packed))],
        cmd_name="CRecruitOperativeCommand", wait=wait,
    )
    res["tag"] = st["tag"]
    res["operative_handle"] = _unpack_handle(packed)
    res["status_after"] = agency_status(g, tag=st["tag"])
    return res


def become_spymaster(g: Any, tag: Optional[str] = None,
                     dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """成为阵营间谍头子（CBecomeSpyMasterCommand，vt=0x2AA73A0, size=0x30）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("created"):
        return {"ok": False, "blocked_by": "agency_not_created", "tag": st["tag"],
                "error": "情报机构尚未建成，无法成为阵营间谍头子"}
    if dry_run:
        return {"ok": True, "tag": st["tag"], "tag_id": st["tag_id"], "dry_run": True,
                "command": "CBecomeSpyMasterCommand"}
    res = _exec_intel_cmd(
        g, VT_SPYMASTER, SIZE_SPYMASTER, CANEXEC_SPYMASTER,
        [(0x28, "<i", int(st["tag_id"]))],
        cmd_name="CBecomeSpyMasterCommand", wait=wait,
    )
    res["tag"] = st["tag"]
    return res


def create_operation(
    g: Any,
    operation_id: Any,
    target_tag: str,
    *,
    operative_handles: Optional[List[Any]] = None,
    auto_commence: bool = False,
    auto_repeat: bool = False,
    tag: Optional[str] = None,
    dry_run: bool = False,
    wait: float = 5.0,
) -> Dict[str, Any]:
    """发起秘密行动（CCreateOperationCommand，vt=0x29F4D00, size=0x58）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("created"):
        return {"ok": False, "blocked_by": "agency_not_created", "tag": st["tag"],
                "error": "情报机构尚未建成"}
    tgt_u = str(target_tag or "").strip().upper()
    if not tgt_u:
        return {"ok": False, "error": "target_tag is required"}
    try:
        tgt_c = g.country(tgt_u)
        tgt_id = int(tgt_c.tag_id)
    except Exception as exc:
        return {"ok": False, "error": "无效目标国家 %r: %s" % (tgt_u, exc)}

    try:
        op_token = int(operation_id)
    except Exception:
        return {
            "ok": False,
            "blocked_by": "operation_id_required",
            "error": "请传入整型 operation_id（或先查询当前可执行行动 token）: %r" % (operation_id,),
            "known_operations": sorted(KNOWN_OPERATIONS),
        }

    packed_ops: List[int] = []
    for raw_h in (operative_handles or ()):
        ph = _pack_handle(raw_h)
        if ph:
            packed_ops.append(ph)

    info = {
        "ok": True,
        "tag": st["tag"],
        "target_tag": tgt_u,
        "target_tag_id": tgt_id,
        "operation_id": op_token,
        "operative_count": len(packed_ops),
        "auto_commence": bool(auto_commence),
        "auto_repeat": bool(auto_repeat),
        "dry_run": bool(dry_run),
        "command": "CCreateOperationCommand",
    }
    if dry_run:
        info["note"] = "dry_run=True（0 注入）：预检通过。"
        return info

    fields: List[Tuple[int, str, Any]] = [
        (0x28, "<B", 1 if auto_commence else 0),
        (0x29, "<B", 1 if auto_repeat else 0),
        (0x2C, "<i", op_token),
        (0x48, "<i", int(st["tag_id"])),
        (0x4C, "<i", tgt_id),
        (0x50, "<Q", 0),
    ]
    own = g._inj is None
    if own:
        g.attach()
    try:
        fields = fields + _build_handle_array_fields(g, 0x30, packed_ops)
        res = _exec_intel_cmd(
            g, VT_CREATE_OPERATION, SIZE_CREATE_OPERATION, CANEXEC_CREATE_OPERATION,
            fields, cmd_name="CCreateOperationCommand", wait=wait,
        )
        res["tag"] = st["tag"]
        res["target_tag"] = tgt_u
        return res
    finally:
        if own:
            g.detach()


def launch_operation(g: Any, operation_handle: Any, tag: Optional[str] = None,
                     dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """启动已就绪的秘密行动（CLaunchOperationCommand，vt=0x29F4E80, size=0x38）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    packed = _pack_handle(operation_handle)
    if not packed:
        return {"ok": False, "blocked_by": "invalid_operation_handle",
                "error": "无效的 operation_handle: %r" % (operation_handle,)}
    if dry_run:
        return {
            "ok": True,
            "tag": st["tag"],
            "operation_handle": _unpack_handle(packed),
            "dry_run": True,
            "command": "CLaunchOperationCommand",
        }
    res = _exec_intel_cmd(
        g, VT_LAUNCH_OPERATION, SIZE_LAUNCH_OPERATION, CANEXEC_LAUNCH_OPERATION,
        [(0x28, "<Q", int(packed)), (0x30, "<i", int(st["tag_id"]))],
        cmd_name="CLaunchOperationCommand", wait=wait,
    )
    res["tag"] = st["tag"]
    return res


def set_operative_mission(
    g: Any,
    operative_handles: List[Any],
    mission: Any,
    *,
    target_tag: Optional[str] = None,
    target_state: Optional[int] = None,
    tag: Optional[str] = None,
    dry_run: bool = False,
    wait: float = 5.0,
) -> Dict[str, Any]:
    """指派一名或多名特工执行任务（CSetOperativeMissionCommand，vt=0x2AA7460, size=0x68）。"""
    st = agency_status(g, tag=tag)
    if not st.get("ok"):
        return st
    if not st.get("created"):
        return {"ok": False, "blocked_by": "agency_not_created", "tag": st["tag"],
                "error": "情报机构尚未建成"}

    # 解析特工句柄（支持传句柄列表、或传特工 key 列表）
    by_key = {str(o.get("key") or "").lower(): int(o["packed_handle"]) for o in (st.get("operatives") or ()) if o.get("packed_handle")}
    packed_ops: List[int] = []
    for raw in (operative_handles or ()):
        if isinstance(raw, str) and raw.lower() in by_key:
            packed_ops.append(by_key[raw.lower()])
        else:
            ph = _pack_handle(raw)
            if ph:
                packed_ops.append(ph)
    if not packed_ops:
        return {
            "ok": False,
            "blocked_by": "no_valid_operatives",
            "error": "未提供有效的特工句柄或 key",
            "available_operatives": st.get("operatives") or [],
        }

    if isinstance(mission, int):
        mtype = int(mission)
        mname = next((k for k, v in OPERATIVE_MISSION_TYPES.items() if v == mtype), "mission_%d" % mtype)
    else:
        mname = str(mission or "").strip().lower()
        if mname not in OPERATIVE_MISSION_TYPES:
            return {
                "ok": False,
                "blocked_by": "unknown_mission",
                "error": "未知特工任务 %r，可选值: %s" % (mission, sorted(OPERATIVE_MISSION_TYPES)),
            }
        mtype = OPERATIVE_MISSION_TYPES[mname]

    tgt_id = 0
    if target_state is not None:
        tgt_id = int(target_state)
    elif target_tag:
        try:
            tgt_id = int(g.country(str(target_tag).upper()).tag_id)
        except Exception as exc:
            return {"ok": False, "error": "无效目标国家 %r: %s" % (target_tag, exc)}

    info = {
        "ok": True,
        "tag": st["tag"],
        "mission": mname,
        "mission_type": mtype,
        "operative_count": len(packed_ops),
        "target_tag": str(target_tag).upper() if target_tag else None,
        "target_state": int(target_state) if target_state is not None else None,
        "dry_run": bool(dry_run),
        "command": "CSetOperativeMissionCommand",
    }
    if dry_run:
        info["note"] = "dry_run=True（0 注入）：特工与任务参数预检通过。"
        return info

    own = g._inj is None
    if own:
        g.attach()
    try:
        fields = [
            (0x28, "<i", int(st["tag_id"])),
            (0x50, "<i", int(mtype)),
            (0x54, "<i", int(tgt_id)),
        ] + _build_handle_array_fields(g, 0x30, packed_ops)
        res = _exec_intel_cmd(
            g, VT_INTEL_SET_MISSION, SIZE_INTEL_SET_MISSION, CANEXEC_INTEL_SET_MISSION,
            fields, cmd_name="CSetOperativeMissionCommand", wait=wait,
        )
        res["tag"] = st["tag"]
        res["mission"] = mname
        return res
    finally:
        if own:
            g.detach()
