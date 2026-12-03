"""P3.3 实验设施与特别工程（Special Projects）Windows PE 1.19.5.0 只读与原生命令层。

全部结构体偏移与命令虚表均经 PE 1.19.5.0 反汇编与 1940 GER 活档（2 座 land_facility +
科学家池 + 49 特别工程槽位）零注入双重实证，统一收口于 `calling/offsets_win.py`：
  - `CCountry + CO_PROGRAM_STATUS (0xFA8)` -> `NProject::CProgramStatus*`
    * `+0x18`: `NProject::CProjectPool*`（`+0x10` 为 stride `0x1C0` 内嵌工程实例数组，句柄 `{86, id}`）
    * `+0x20`: `CPdxArray<CFacility*>`（句柄 `{83, id}`，`+0x1C` 省 ID，`+0x20` 类型键，`+0x58` 挂靠科学家句柄 `{73, id}`）
    * `+0x68`: 已完成特别工程 token 列表
  - `CCountry + CO_SCIENTIST_POOL (0xFF0)` -> `CCharacterManager*`
    * `+0x10`: `CPdxArray<{CCharacter*, u64}>` (stride `0x10`)
    * `CCharacter + 0xC0 -> CScientist*` (`vt == PROJECT_VT_SCIENTIST = 0x29FB128`)

说明：4 类实验设施建筑（`land_facility` / `air_facility` / `naval_facility` / `nuclear_facility`）
均已在 `blddb_win.json` 中就绪，可直接通过现有 `add_construction` 建造。
"""
from __future__ import annotations

import struct
from typing import Any, Dict, List, Optional, Tuple

import offsets_win as _OW

# 结构体与虚表常量（全部来自 offsets_win 单一真源）
CO_PROGRAM_STATUS = _OW.CO_PROGRAM_STATUS
CO_SCIENTIST_POOL = _OW.CO_SCIENTIST_POOL
LEADER_CH_NAME = _OW.LEADER_CH_NAME
LEADER_CH_KEY = _OW.LEADER_CH_KEY

VT_PROGRAM_STATUS = _OW.PROJECT_VT_PROGRAM_STATUS
VT_FACILITY = _OW.PROJECT_VT_FACILITY
VT_POOL = _OW.PROJECT_VT_POOL
VT_INSTANCE = _OW.PROJECT_VT_INSTANCE
VT_SCIENTIST = _OW.PROJECT_VT_SCIENTIST

PS_TAG = _OW.PROJECT_PS_TAG
PS_POOL = _OW.PROJECT_PS_POOL
PS_FACILITIES = _OW.PROJECT_PS_FACILITIES
PS_COMPLETED_TOKENS = _OW.PROJECT_PS_COMPLETED_TOKENS

FAC_HANDLE = _OW.PROJECT_FAC_HANDLE
FAC_OWNER_TAG = _OW.PROJECT_FAC_OWNER_TAG
FAC_PROVINCE = _OW.PROJECT_FAC_PROVINCE
FAC_TYPE_KEY = _OW.PROJECT_FAC_TYPE_KEY
FAC_SCIENTIST_HANDLE = _OW.PROJECT_FAC_SCIENTIST_HANDLE

POOL_ITEMS = _OW.PROJECT_POOL_ITEMS
ITEM_STRIDE = _OW.PROJECT_ITEM_STRIDE
ITEM_HANDLE = _OW.PROJECT_ITEM_HANDLE
ITEM_TAG = _OW.PROJECT_ITEM_TAG
ITEM_TOKEN = _OW.PROJECT_ITEM_TOKEN

CHAR_LIST = _OW.PROJECT_CHAR_LIST
CHAR_STRIDE = _OW.PROJECT_CHAR_STRIDE
CHAR_HANDLE = _OW.PROJECT_CHAR_HANDLE
CHAR_SCIENTIST_PTR = _OW.PROJECT_CHAR_SCIENTIST_PTR

# 六大特别工程原生命令
VT_RECRUIT_SCI = _OW.PROJECT_VT_RECRUIT_SCI
SIZE_RECRUIT_SCI = _OW.PROJECT_SIZE_RECRUIT_SCI
CANEXEC_RECRUIT_SCI = _OW.PROJECT_CANEXEC_RECRUIT_SCI

VT_ATTACH_SCI = _OW.PROJECT_VT_ATTACH_SCI
SIZE_ATTACH_SCI = _OW.PROJECT_SIZE_ATTACH_SCI
CANEXEC_ATTACH_SCI = _OW.PROJECT_CANEXEC_ATTACH_SCI

VT_UNATTACH_SCI = _OW.PROJECT_VT_UNATTACH_SCI
SIZE_UNATTACH_SCI = _OW.PROJECT_SIZE_UNATTACH_SCI
CANEXEC_UNATTACH_SCI = _OW.PROJECT_CANEXEC_UNATTACH_SCI

VT_START = _OW.PROJECT_VT_START
SIZE_START = _OW.PROJECT_SIZE_START
CANEXEC_START = _OW.PROJECT_CANEXEC_START

VT_STOP = _OW.PROJECT_VT_STOP
SIZE_STOP = _OW.PROJECT_SIZE_STOP
CANEXEC_STOP = _OW.PROJECT_CANEXEC_STOP

VT_REWARD_OPT = _OW.PROJECT_VT_REWARD_OPT
SIZE_REWARD_OPT = _OW.PROJECT_SIZE_REWARD_OPT
CANEXEC_REWARD_OPT = _OW.PROJECT_CANEXEC_REWARD_OPT

FACILITY_BUILDING_KEYS = (
    "land_facility",
    "air_facility",
    "naval_facility",
    "nuclear_facility",
)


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


def _scan_country_scientists(p: Any, co_ptr: int) -> List[Dict[str, Any]]:
    """0 注入枚举本国 CCharacterManager+0x10 中携带 CScientist* (ch+0xC0) 的科学家。"""
    out: List[Dict[str, Any]] = []
    base = int(getattr(p, "base", 0) or 0)
    want_vt = (base + VT_SCIENTIST) if base > 0 else None
    try:
        cm = int(p.u64(co_ptr + CO_SCIENTIST_POOL) or 0)
        if not _heap_ptr(cm):
            return out
        c_data = int(p.u64(cm + CHAR_LIST) or 0)
        c_cap = int(p.i32(cm + CHAR_LIST + 8))
        c_cnt = int(p.i32(cm + CHAR_LIST + 0x0C))
        if not _heap_ptr(c_data) or not (0 < c_cnt <= max(c_cap, c_cnt) <= 2048):
            return out
        raw = p.read(c_data, c_cnt * CHAR_STRIDE)
        if len(raw) != c_cnt * CHAR_STRIDE:
            return out
        for i in range(c_cnt):
            ch = struct.unpack_from("<Q", raw, i * CHAR_STRIDE)[0]
            if not _heap_ptr(ch):
                continue
            sci_ptr = int(p.u64(ch + CHAR_SCIENTIST_PTR) or 0)
            if not _heap_ptr(sci_ptr):
                continue
            if want_vt is not None:
                try:
                    if int(p.u64(sci_ptr) or 0) != want_vt:
                        continue
                except Exception:
                    continue
            h_raw = int(p.u64(ch + CHAR_HANDLE) or 0)
            ckey = _read_msvc_str(p, ch + LEADER_CH_KEY)
            cname = _read_msvc_str(p, ch + LEADER_CH_NAME)
            out.append({
                "character_ptr": hex(int(ch)),
                "scientist_ptr": hex(int(sci_ptr)),
                "handle": _unpack_handle(h_raw),
                "packed_handle": h_raw,
                "handle_hex": hex(h_raw),
                "key": ckey or None,
                "name": cname or ckey or None,
                "attached_facility": None,
            })
    except Exception:
        pass
    return out


def special_projects_status(g: Any, tag: Optional[str] = None,
                            project_limit: int = 64) -> Dict[str, Any]:
    """100% 纯只读 0 注入：读取实验设施、本国科学家与特别工程槽位总览。"""
    p = getattr(g, "p", None)
    co = g._c(tag)
    my_tag = str(co.tag or "").upper()
    tag_id = int(co.tag_id)
    if p is None:
        return {"ok": False, "tag": my_tag, "error": "no process handle"}

    scientists = _scan_country_scientists(p, co.ptr)
    sci_by_handle = {int(s["packed_handle"]): s for s in scientists if s.get("packed_handle")}

    try:
        ps = int(p.u64(co.ptr + CO_PROGRAM_STATUS) or 0)
    except Exception as exc:
        return {"ok": False, "tag": my_tag, "error": "cannot read CProgramStatus*: %s" % exc}

    if not _heap_ptr(ps):
        return {
            "ok": True,
            "tag": my_tag,
            "tag_id": tag_id,
            "program_status_ptr": None,
            "facilities": [],
            "facility_count": 0,
            "scientists": scientists,
            "scientist_count": len(scientists),
            "projects": [],
            "project_count": 0,
            "completed_project_tokens": [],
            "buildable_facility_keys": list(FACILITY_BUILDING_KEYS),
        }

    # 1. 实验设施列表（CProgramStatus + 0x20 -> CPdxArray<CFacility*>）
    facilities: List[Dict[str, Any]] = []
    try:
        f_data = int(p.u64(ps + PS_FACILITIES) or 0)
        f_cap = int(p.i32(ps + PS_FACILITIES + 8))
        f_cnt = int(p.i32(ps + PS_FACILITIES + 0x0C))
        if _heap_ptr(f_data) and 0 < f_cnt <= max(f_cap, f_cnt) <= 128:
            f_ptrs = struct.unpack("<%dQ" % f_cnt, p.read(f_data, f_cnt * 8))
            for fp in f_ptrs:
                if not _heap_ptr(fp):
                    continue
                fh = int(p.u64(fp + FAC_HANDLE) or 0)
                ftag = int(p.i32(fp + FAC_OWNER_TAG))
                fprov = int(p.i32(fp + FAC_PROVINCE))
                ftype = _read_msvc_str(p, fp + FAC_TYPE_KEY)
                sh = int(p.u64(fp + FAC_SCIENTIST_HANDLE) or 0)
                sci_rec = sci_by_handle.get(sh) if sh else None
                if sci_rec is not None:
                    sci_rec["attached_facility"] = _unpack_handle(fh)
                facilities.append({
                    "ptr": hex(int(fp)),
                    "handle": _unpack_handle(fh),
                    "packed_handle": fh,
                    "handle_hex": hex(fh),
                    "type": ftype or None,
                    "province": fprov,
                    "owner_tag_id": ftag,
                    "scientist_handle": _unpack_handle(sh) if sh else None,
                    "scientist_key": sci_rec.get("key") if sci_rec else None,
                    "scientist_name": sci_rec.get("name") if sci_rec else None,
                })
    except Exception:
        pass

    # 2. 特别工程实例池（CProgramStatus + 0x18 -> CProjectPool + 0x10 inline stride 0x1C0）
    projects: List[Dict[str, Any]] = []
    total_projects = 0
    try:
        pool = int(p.u64(ps + PS_POOL) or 0)
        if _heap_ptr(pool):
            p_data = int(p.u64(pool + POOL_ITEMS) or 0)
            p_cap = int(p.i32(pool + POOL_ITEMS + 8))
            p_cnt = int(p.i32(pool + POOL_ITEMS + 0x0C))
            if _heap_ptr(p_data) and 0 < p_cnt <= max(p_cap, p_cnt) <= 512:
                total_projects = p_cnt
                lim = min(p_cnt, max(1, int(project_limit or 64)))
                for i in range(lim):
                    ip = p_data + i * ITEM_STRIDE
                    ph = int(p.u64(ip + ITEM_HANDLE) or 0)
                    ptag = int(p.i32(ip + ITEM_TAG))
                    ptok = int(p.i32(ip + ITEM_TOKEN))
                    projects.append({
                        "index": i,
                        "ptr": hex(ip),
                        "handle": _unpack_handle(ph),
                        "packed_handle": ph,
                        "handle_hex": hex(ph),
                        "owner_tag_id": ptag,
                        "token_id": ptok,
                    })
    except Exception:
        pass

    # 3. 已完成特别工程 token（CProgramStatus + 0x68）
    completed_tokens: List[int] = []
    try:
        c_data = int(p.u64(ps + PS_COMPLETED_TOKENS) or 0)
        c_cap = int(p.i32(ps + PS_COMPLETED_TOKENS + 8))
        c_cnt = int(p.i32(ps + PS_COMPLETED_TOKENS + 0x0C))
        if _heap_ptr(c_data) and 0 < c_cnt <= max(c_cap, c_cnt) <= 256:
            for i in range(c_cnt):
                tok = int(p.i32(c_data + i * 8))
                if tok > 0:
                    completed_tokens.append(tok)
    except Exception:
        pass

    return {
        "ok": True,
        "tag": my_tag,
        "tag_id": tag_id,
        "program_status_ptr": hex(ps),
        "facilities": facilities,
        "facility_count": len(facilities),
        "scientists": scientists,
        "scientist_count": len(scientists),
        "projects": projects,
        "project_count": total_projects,
        "completed_project_tokens": completed_tokens,
        "completed_project_count": len(completed_tokens),
        "buildable_facility_keys": list(FACILITY_BUILDING_KEYS),
    }


def _resolve_scientist_handle(g: Any, spec: Any, tag: Optional[str] = None) -> Optional[int]:
    """支持直接传句柄或传科学家 key/姓名解析为打包句柄。"""
    packed = _pack_handle(spec)
    if packed:
        return packed
    if isinstance(spec, str):
        want = spec.strip().lower()
        st = special_projects_status(g, tag=tag, project_limit=1)
        for s in (st.get("scientists") or ()):
            if str(s.get("key") or "").lower() == want or str(s.get("name") or "").lower() == want:
                return int(s["packed_handle"])
    return None


def _exec_project_cmd(
    g: Any,
    vt_rva: int,
    size: int,
    canexec_rva: int,
    fields: List[Tuple[int, str, Any]],
    *,
    cmd_name: str,
    wait: float = 5.0,
) -> Dict[str, Any]:
    """统一的 P3.3 特别工程命令发送管道（CanExecute -> fake_vtable -> post_drained）。"""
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
        posted = cmdwin.post_drained(g, cmd, seconds=min(2.5, float(wait or 5.0)))
        res["posted"] = posted
        res["ok"] = bool(posted.get("posted") if isinstance(posted, dict) else posted)
        if not res["ok"]:
            res["error"] = "%s Post refused" % cmd_name
        return res
    finally:
        if own:
            g.detach()


def recruit_scientist(g: Any, character_handle: Any, tag: Optional[str] = None,
                      dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """招募科学家（CRecruitScientistCommand，vt=0x2B07BC8, size=0x38）。"""
    co = g._c(tag)
    packed = _resolve_scientist_handle(g, character_handle, tag=co.tag)
    if not packed:
        return {"ok": False, "blocked_by": "invalid_character_handle",
                "error": "无效的科学家/角色句柄: %r" % (character_handle,)}
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "character_handle": _unpack_handle(packed),
            "dry_run": True,
            "command": "CRecruitScientistCommand",
        }
    res = _exec_project_cmd(
        g, VT_RECRUIT_SCI, SIZE_RECRUIT_SCI, CANEXEC_RECRUIT_SCI,
        [(0x28, "<Q", int(packed)), (0x30, "<i", int(co.tag_id))],
        cmd_name="CRecruitScientistCommand", wait=wait,
    )
    res["tag"] = co.tag
    return res


def attach_scientist(g: Any, facility_handle: Any, scientist_handle: Any,
                     flag: int = 0, tag: Optional[str] = None,
                     dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """派驻科学家至实验设施（CAttachScientistCommand，vt=0x2B07C88, size=0x40）。"""
    co = g._c(tag)
    fac_h = _pack_handle(facility_handle)
    sci_h = _resolve_scientist_handle(g, scientist_handle, tag=co.tag)
    if not fac_h:
        return {"ok": False, "blocked_by": "invalid_facility_handle",
                "error": "无效的 facility_handle: %r" % (facility_handle,)}
    if not sci_h:
        return {"ok": False, "blocked_by": "invalid_scientist_handle",
                "error": "无效的 scientist_handle/key: %r" % (scientist_handle,)}
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "facility_handle": _unpack_handle(fac_h),
            "scientist_handle": _unpack_handle(sci_h),
            "flag": int(flag),
            "dry_run": True,
            "command": "CAttachScientistCommand",
        }
    res = _exec_project_cmd(
        g, VT_ATTACH_SCI, SIZE_ATTACH_SCI, CANEXEC_ATTACH_SCI,
        [(0x28, "<Q", int(fac_h)), (0x30, "<B", 1 if flag else 0), (0x34, "<Q", int(sci_h))],
        cmd_name="CAttachScientistCommand", wait=wait,
    )
    res["tag"] = co.tag
    res["status_after"] = special_projects_status(g, tag=co.tag, project_limit=10)
    return res


def unattach_scientist(g: Any, scientist_handle: Any, facility_handle: Any,
                       tag: Optional[str] = None, dry_run: bool = False,
                       wait: float = 5.0) -> Dict[str, Any]:
    """将科学家从实验设施撤离（CUnattachScientistCommand，vt=0x2B07D48, size=0x38）。"""
    co = g._c(tag)
    sci_h = _resolve_scientist_handle(g, scientist_handle, tag=co.tag)
    fac_h = _pack_handle(facility_handle)
    if not sci_h or not fac_h:
        return {"ok": False, "blocked_by": "invalid_handle",
                "error": "scientist_handle 与 facility_handle 均须有效"}
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "scientist_handle": _unpack_handle(sci_h),
            "facility_handle": _unpack_handle(fac_h),
            "dry_run": True,
            "command": "CUnattachScientistCommand",
        }
    res = _exec_project_cmd(
        g, VT_UNATTACH_SCI, SIZE_UNATTACH_SCI, CANEXEC_UNATTACH_SCI,
        [(0x28, "<Q", int(sci_h)), (0x30, "<Q", int(fac_h))],
        cmd_name="CUnattachScientistCommand", wait=wait,
    )
    res["tag"] = co.tag
    return res


def start_special_project(g: Any, facility_handle: Any, project_handle: Any,
                          tag: Optional[str] = None, dry_run: bool = False,
                          wait: float = 5.0) -> Dict[str, Any]:
    """在指定实验设施启动特别工程（CStartProjectCommand，vt=0x2B07E08, size=0x38）。"""
    co = g._c(tag)
    fac_h = _pack_handle(facility_handle)
    proj_h = _pack_handle(project_handle)
    if not fac_h or not proj_h:
        return {"ok": False, "blocked_by": "invalid_handle",
                "error": "facility_handle 与 project_handle 均须有效"}
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "facility_handle": _unpack_handle(fac_h),
            "project_handle": _unpack_handle(proj_h),
            "dry_run": True,
            "command": "CStartProjectCommand",
        }
    res = _exec_project_cmd(
        g, VT_START, SIZE_START, CANEXEC_START,
        [(0x28, "<Q", int(fac_h)), (0x30, "<Q", int(proj_h))],
        cmd_name="CStartProjectCommand", wait=wait,
    )
    res["tag"] = co.tag
    return res


def stop_special_project(g: Any, project_instance_handle: Any,
                         tag: Optional[str] = None, dry_run: bool = False,
                         wait: float = 5.0) -> Dict[str, Any]:
    """中止进行中的特别工程（CStopProjectCommand，vt=0x2B07EC8, size=0x30）。"""
    co = g._c(tag)
    proj_h = _pack_handle(project_instance_handle)
    if not proj_h:
        return {"ok": False, "blocked_by": "invalid_project_handle",
                "error": "无效的 project_instance_handle: %r" % (project_instance_handle,)}
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "project_instance_handle": _unpack_handle(proj_h),
            "dry_run": True,
            "command": "CStopProjectCommand",
        }
    res = _exec_project_cmd(
        g, VT_STOP, SIZE_STOP, CANEXEC_STOP,
        [(0x28, "<Q", int(proj_h))],
        cmd_name="CStopProjectCommand", wait=wait,
    )
    res["tag"] = co.tag
    return res


def select_prototype_reward(g: Any, project_instance_handle: Any, reward_id: int,
                            option_index: int = 0, tag: Optional[str] = None,
                            dry_run: bool = False, wait: float = 5.0) -> Dict[str, Any]:
    """选择特别工程原型迭代奖励选项（CPrototypeRewardOptionCommand，vt=0x2B07F88, size=0x38）。"""
    co = g._c(tag)
    proj_h = _pack_handle(project_instance_handle)
    if not proj_h:
        return {"ok": False, "blocked_by": "invalid_project_handle",
                "error": "无效的 project_instance_handle: %r" % (project_instance_handle,)}
    rid = int(reward_id)
    oidx = int(option_index)
    if dry_run:
        return {
            "ok": True,
            "tag": co.tag,
            "project_instance_handle": _unpack_handle(proj_h),
            "reward_id": rid,
            "option_index": oidx,
            "dry_run": True,
            "command": "CPrototypeRewardOptionCommand",
        }
    res = _exec_project_cmd(
        g, VT_REWARD_OPT, SIZE_REWARD_OPT, CANEXEC_REWARD_OPT,
        [(0x28, "<Q", int(proj_h)), (0x30, "<i", rid), (0x34, "<i", oidx)],
        cmd_name="CPrototypeRewardOptionCommand", wait=wait,
    )
    res["tag"] = co.tag
    return res
