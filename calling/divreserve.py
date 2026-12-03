"""Paratrooper & army-role exemption for every automatic land-war dispatcher.

Measured 2026-11-10 (run 13, 1936 France drop) & upgraded 2026-12-03 (P2.1):
every automatic land-war path must respect BOTH paratrooper exemptions AND
explicit army role isolation:

  * ``movemicro._front_state``  -> _plug_state / _org_cycle / _free_pool /
    _stage_reserves / _width_attack / _forward_rear_divisions / _fill_reserve_hubs
    (driven by the single-thread ``frontd`` worker);
  * ``game.plan_front`` / ``game.activate_army_battleplans``;
  * ``game.housekeep_divisions`` -> merge unassigned / auto-plan free armies;
  * ``movemicro.deploy_to_border`` -> mass border deployment.

Army roles (persisted in ``session_state.state_path("army_roles.json")``):
  * ``line_holder`` (default): managed by normal front / battleplan / filling laws;
  * ``spearhead``: isolated from normal line fillers, exclusively driven by the
    single-thread ``spearhead_tactical_step`` (doctrine encirclement / width /
    stacking math inside ``frontd``);
  * ``manual``: completely untouched by all automatic dispatchers (only moved when
    explicitly targeted by the caller).

The module deliberately has no import of game/armyops at module level: game.py
and movemicro.py both import it, and armyops imports game.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

# CDivision / COrderInstance layout (PE 1.19.5.0 verified)
CDIV_ORDER = 0x20          # COrderInstance* currently executed
CDIV_TEMPLATE = 0x3B8      # CDivisionTemplate*
ORDER_TYPE = 0x30          # 4 == paradrop
DT_NAME = 0x20
CO_ARMIES = 0x290
ORDER_PARADROP = 4

PARA_NAME_KEYS = ("paratroop", "parachut", "fallschirm", "伞", "空降")
ARMY_ROLES = ("line_holder", "spearhead", "manual")
PROTECTED_ROLES = frozenset(("spearhead", "manual"))
SPEARHEAD_MODES = ("encircle", "breakthrough")

import session_state as _SS

ARMY_ROLES_PATH = _SS.state_path("army_roles.json")

_TMPL_CACHE = {}           # (pid, template_ptr) -> bool
_TMPL_NAME = {}            # (pid, template_ptr) -> str
_SS.register_cache("divreserve._TMPL_CACHE", container=_TMPL_CACHE)
_SS.register_cache("divreserve._TMPL_NAME", container=_TMPL_NAME)


def _pid(g):
    try:
        return g.p.pid
    except Exception:
        return 0


def _tag_of(g, tag=None) -> str:
    if tag:
        return str(tag).upper()
    if g is not None:
        try:
            t = g.player_tag()
            if t:
                return str(t).upper()
        except Exception:
            pass
    return "PLAYER"


def _norm_ptr_hex(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, int):
        return hex(val) if val > 0 else None
    s = str(val).strip()
    if not s:
        return None
    try:
        iv = int(s, 16) if s.lower().startswith("0x") else int(s)
        return hex(iv) if iv > 0 else None
    except ValueError:
        return None


# ------------------------------------------------------------------ 持久化角色表
def _roles_path(path: Optional[str] = None) -> str:
    return path or ARMY_ROLES_PATH


def _load_roles_state(path: Optional[str] = None) -> Dict[str, Any]:
    p = _roles_path(path)
    try:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("roles", {})
                data.setdefault("spearhead_tasks", {})
                return data
    except Exception:
        pass
    return {"roles": {}, "spearhead_tasks": {}}


def _save_roles_state(state: Dict[str, Any], path: Optional[str] = None) -> None:
    p = _roles_path(path)
    _SS.ensure_parent(p)
    tmp = p + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def _group_identity(g, orders_group: Any, tag: Optional[str] = None) -> Dict[str, Any]:
    """将指针 / hex / handle / 名称解析为稳定集团军标识（兼容真机与离线 mock）。"""
    want_ptr = _norm_ptr_hex(orders_group)
    want_handle = None
    want_name = None
    if isinstance(orders_group, (list, tuple)) and len(orders_group) == 2:
        try:
            want_handle = [int(orders_group[0]), int(orders_group[1])]
        except Exception:
            want_handle = None
    elif isinstance(orders_group, str) and want_ptr is None:
        s = orders_group.strip()
        if s.startswith("h:") and s.count(":") == 2:
            parts = s.split(":")
            try:
                want_handle = [int(parts[1]), int(parts[2])]
            except Exception:
                want_name = s
        else:
            want_name = s

    groups: List[Dict[str, Any]] = []
    if g is not None and hasattr(g, "order_groups"):
        try:
            res = g.order_groups(tag)
            groups = list((res or {}).get("groups") or ())
        except Exception:
            groups = []

    matched = None
    for grp in groups:
        if grp.get("is_army_group"):
            continue
        gp = _norm_ptr_hex(grp.get("ptr"))
        gh = grp.get("handle")
        gname = str(grp.get("name") or "")
        if want_ptr and gp and gp.lower() == want_ptr.lower():
            matched = grp
            break
        if want_handle and isinstance(gh, (list, tuple)) and len(gh) == 2:
            if [int(gh[0]), int(gh[1])] == want_handle:
                matched = grp
                break
        if want_name and gname and gname.lower() == want_name.lower():
            matched = grp
            break

    if matched is not None:
        gp = _norm_ptr_hex(matched.get("ptr"))
        gh = matched.get("handle")
        key = (
            "h:%d:%d" % (int(gh[0]), int(gh[1]))
            if isinstance(gh, (list, tuple)) and len(gh) == 2
            else (gp or str(matched.get("name") or orders_group))
        )
        return {
            "key": key,
            "ptr": gp,
            "ptr_int": int(gp, 16) if gp else None,
            "handle": [int(gh[0]), int(gh[1])] if isinstance(gh, (list, tuple)) and len(gh) == 2 else None,
            "name": str(matched.get("name") or ""),
            "divisions": int(matched.get("divisions") or 0),
            "resolved": True,
        }

    # 离线桩或显式指针兜底
    if want_handle:
        key = "h:%d:%d" % (want_handle[0], want_handle[1])
    elif want_ptr:
        key = want_ptr
    else:
        key = str(orders_group or "").strip()
    return {
        "key": key,
        "ptr": want_ptr,
        "ptr_int": int(want_ptr, 16) if want_ptr else None,
        "handle": want_handle,
        "name": want_name or "",
        "divisions": None,
        "resolved": False,
    }


def _match_role_entry(entries: Dict[str, Dict[str, Any]], ident: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if not entries:
        return None, None
    key = ident.get("key")
    if key and key in entries:
        return key, entries[key]
    ptr_l = (ident.get("ptr") or "").lower()
    hdl = ident.get("handle")
    nm_l = (ident.get("name") or "").lower()
    for k, rec in entries.items():
        if not isinstance(rec, dict):
            continue
        if hdl and rec.get("handle") == hdl:
            return k, rec
        if ptr_l and (str(rec.get("ptr") or "").lower() == ptr_l or k.lower() == ptr_l):
            return k, rec
        if nm_l and rec.get("name") and str(rec.get("name")).lower() == nm_l:
            return k, rec
    return None, None


def set_army_role(
    g,
    orders_group: Any,
    role: str,
    tag: Optional[str] = None,
    *,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """为指定集团军设置角色标签（line_holder / spearhead / manual）并原子持久化。"""
    role_norm = str(role or "").strip().lower()
    if role_norm not in ARMY_ROLES:
        return {
            "ok": False,
            "error": "role must be one of %s, got %r" % (ARMY_ROLES, role),
        }
    me = _tag_of(g, tag)
    ident = _group_identity(g, orders_group, tag=me)
    if not ident["key"]:
        return {"ok": False, "error": "orders_group is required"}

    st = _load_roles_state(state_path)
    tag_roles = st["roles"].setdefault(me, {})
    old_k, old_rec = _match_role_entry(tag_roles, ident)
    if old_k and old_k != ident["key"]:
        tag_roles.pop(old_k, None)

    prev_role = (old_rec or {}).get("role", "line_holder")
    rec = {
        "key": ident["key"],
        "role": role_norm,
        "ptr": ident["ptr"],
        "handle": ident["handle"],
        "name": ident["name"],
        "updated_at": round(time.time(), 2),
    }
    tag_roles[ident["key"]] = rec

    # 若从 spearhead 降回 line_holder 或改为 manual，自动停用对应的矛头任务
    cleared_task = False
    if role_norm != "spearhead":
        tag_tasks = st["spearhead_tasks"].setdefault(me, {})
        tk, _ = _match_role_entry(tag_tasks, ident)
        if tk and tk in tag_tasks:
            tag_tasks[tk]["active"] = False
            tag_tasks[tk]["updated_at"] = round(time.time(), 2)
            cleared_task = True

    _save_roles_state(st, state_path)
    return {
        "ok": True,
        "tag": me,
        "army_key": ident["key"],
        "orders_group": ident["ptr"] or ident["key"],
        "name": ident["name"],
        "handle": ident["handle"],
        "previous_role": prev_role,
        "role": role_norm,
        "protected_from_line_fill": role_norm in PROTECTED_ROLES,
        "spearhead_task_deactivated": cleared_task,
        "stored_at": _roles_path(state_path),
    }


def get_army_roles(
    g=None,
    tag: Optional[str] = None,
    *,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """纯只读查询指定国家的全部集团军角色标签与矛头任务。"""
    me = _tag_of(g, tag)
    st = _load_roles_state(state_path)
    roles_map = dict((st.get("roles") or {}).get(me) or {})
    tasks_map = dict((st.get("spearhead_tasks") or {}).get(me) or {})
    active_tasks = [t for t in tasks_map.values() if isinstance(t, dict) and t.get("active", True)]
    return {
        "ok": True,
        "tag": me,
        "roles": roles_map,
        "spearhead_tasks": active_tasks,
        "stored_at": _roles_path(state_path),
    }


def army_role_of(
    g,
    og_ptr: Any,
    tag: Optional[str] = None,
    *,
    state_path: Optional[str] = None,
) -> str:
    """查询单个集团军当前角色（未登记一律返回 'line_holder'）。"""
    me = _tag_of(g, tag)
    st = _load_roles_state(state_path)
    tag_roles = (st.get("roles") or {}).get(me) or {}
    if not tag_roles:
        return "line_holder"
    ident = _group_identity(g, og_ptr, tag=me)
    _, rec = _match_role_entry(tag_roles, ident)
    if rec and rec.get("role") in ARMY_ROLES:
        return str(rec["role"])
    return "line_holder"


def set_spearhead_task(
    g,
    orders_group: Any,
    target_enemy: str,
    target_provinces: Optional[Iterable[int]] = None,
    *,
    mode: str = "encircle",
    max_tiles: int = 3,
    tag: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """为指定集团军配置矛头突破/割包任务，并自动锁定为 ``spearhead`` 角色防填线干扰。"""
    enemy_u = str(target_enemy or "").strip().upper()
    if not enemy_u:
        return {"ok": False, "error": "target_enemy is required"}
    mode_norm = str(mode or "encircle").strip().lower()
    if mode_norm not in SPEARHEAD_MODES:
        return {"ok": False, "error": "mode must be one of %s, got %r" % (SPEARHEAD_MODES, mode)}
    max_t = max(1, min(4, int(max_tiles or 3)))
    provs: List[int] = []
    for p_id in (target_provinces or ()):
        try:
            iv = int(p_id)
            if iv > 0 and iv not in provs:
                provs.append(iv)
        except Exception:
            continue

    me = _tag_of(g, tag)
    role_res = set_army_role(g, orders_group, "spearhead", tag=me, state_path=state_path)
    if not role_res.get("ok"):
        return role_res

    st = _load_roles_state(state_path)
    tag_tasks = st["spearhead_tasks"].setdefault(me, {})
    ident = _group_identity(g, orders_group, tag=me)
    old_k, _ = _match_role_entry(tag_tasks, ident)
    if old_k and old_k != ident["key"]:
        tag_tasks.pop(old_k, None)

    task = {
        "key": ident["key"],
        "ptr": ident["ptr"],
        "handle": ident["handle"],
        "name": ident["name"],
        "target_enemy": enemy_u,
        "target_provinces": provs,
        "mode": mode_norm,
        "max_tiles": max_t,
        "active": True,
        "updated_at": round(time.time(), 2),
    }
    tag_tasks[ident["key"]] = task
    _save_roles_state(st, state_path)
    return {
        "ok": True,
        "tag": me,
        "role": "spearhead",
        "task": task,
        "stored_at": _roles_path(state_path),
    }


def clear_spearhead_task(
    g=None,
    orders_group: Any = None,
    *,
    reset_role: bool = False,
    tag: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """清除指定集团军（或该国全部）矛头任务；可选同步恢复角色为 ``line_holder``。"""
    me = _tag_of(g, tag)
    st = _load_roles_state(state_path)
    tag_tasks = st["spearhead_tasks"].setdefault(me, {})
    tag_roles = st["roles"].setdefault(me, {})
    cleared: List[str] = []

    if orders_group is None:
        for k in list(tag_tasks.keys()):
            cleared.append(k)
            tag_tasks.pop(k, None)
            if reset_role and k in tag_roles and tag_roles[k].get("role") == "spearhead":
                tag_roles[k]["role"] = "line_holder"
                tag_roles[k]["updated_at"] = round(time.time(), 2)
    else:
        ident = _group_identity(g, orders_group, tag=me)
        tk, _ = _match_role_entry(tag_tasks, ident)
        if tk and tk in tag_tasks:
            cleared.append(tk)
            tag_tasks.pop(tk, None)
        if reset_role:
            rk, rrec = _match_role_entry(tag_roles, ident)
            if rk and rrec and rrec.get("role") == "spearhead":
                rrec["role"] = "line_holder"
                rrec["updated_at"] = round(time.time(), 2)

    _save_roles_state(st, state_path)
    return {
        "ok": True,
        "tag": me,
        "cleared": cleared,
        "reset_role": bool(reset_role),
        "remaining_tasks": len([t for t in tag_tasks.values() if isinstance(t, dict) and t.get("active", True)]),
    }


def get_spearhead_tasks(
    g=None,
    tag: Optional[str] = None,
    *,
    active_only: bool = True,
    target_enemy: Optional[str] = None,
    state_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """纯只读返回指定国家的矛头任务列表。"""
    me = _tag_of(g, tag)
    st = _load_roles_state(state_path)
    tag_tasks = (st.get("spearhead_tasks") or {}).get(me) or {}
    ef = str(target_enemy).upper() if target_enemy else None
    out: List[Dict[str, Any]] = []
    for rec in tag_tasks.values():
        if not isinstance(rec, dict):
            continue
        if active_only and not rec.get("active", True):
            continue
        if ef and str(rec.get("target_enemy") or "").upper() != ef:
            continue
        out.append(dict(rec))
    return out


# ------------------------------------------------------------------ 伞兵 & 角色保护判定
def template_name(g, tmpl_ptr):
    """Name of a CDivisionTemplate*, cached per (pid, pointer)."""
    if not tmpl_ptr:
        return ""
    key = (_pid(g), int(tmpl_ptr))
    if key in _TMPL_NAME:
        return _TMPL_NAME[key]
    try:
        from game import item_name
        name = item_name(g.p, int(tmpl_ptr) + DT_NAME) or ""
    except Exception:
        name = ""
    _TMPL_NAME[key] = name
    return name


def is_para_template(g, tmpl_ptr):
    """True when the template is a paratrooper template (cached)."""
    if not tmpl_ptr:
        return False
    key = (_pid(g), int(tmpl_ptr))
    if key in _TMPL_CACHE:
        return _TMPL_CACHE[key]
    name = template_name(g, tmpl_ptr).lower()
    val = any(k in name for k in PARA_NAME_KEYS)
    _TMPL_CACHE[key] = val
    return val


def order_type(g, div_ptr):
    """Type of the order the division is currently executing (None if idle)."""
    try:
        o = g.p.u64(div_ptr + CDIV_ORDER)
        if not o:
            return None
        return g.p.i32(o + ORDER_TYPE)
    except Exception:
        return None


_UNSET = object()


def is_paradrop_division(g, div_ptr, *, tmpl=None, order_type_val=_UNSET):
    """(reserved, reason) for one division pointer.

    可选关键字参数 `tmpl` 与 `order_type_val` 供批量扫描热路径复用已读快照，
    省略时退回原有内存读取行为，保持 100% 向后兼容。
    """
    if tmpl is None:
        try:
            tmpl = g.p.u64(div_ptr + CDIV_TEMPLATE)
        except Exception:
            tmpl = 0
    if is_para_template(g, tmpl):
        return True, "template:%s" % template_name(g, tmpl)
    ot = order_type(g, div_ptr) if order_type_val is _UNSET else order_type_val
    if ot == ORDER_PARADROP:
        return True, "order:paradrop"
    return False, None


def army_is_paradrop(g, og):
    """(reserved, reason) for a whole COrdersGroup.

    An army is reserved when it owns a paradrop order or when every one of its
    divisions is a paratrooper.  The first test is the important one: a mixed
    army executing a drop must not be given a front line either.
    """
    import armyops
    try:
        for o in armyops.orders_of(g, og):
            if int(o.get("type") or 0) == ORDER_PARADROP:
                return True, "order:%s" % o.get("id")
    except Exception:
        pass
    try:
        divs = armyops.group_divisions(g, og) or []
    except Exception:
        divs = []
    if divs and all(is_paradrop_division(g, d)[0] for d in divs):
        return True, "all-paratroopers"
    return False, None


def is_protected_army(
    g,
    og,
    tag: Optional[str] = None,
    *,
    state_path: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """判断整支集团军是否受自动填线/编组保护（spearhead / manual / 伞兵军）。"""
    role = army_role_of(g, og, tag=tag, state_path=state_path)
    if role in PROTECTED_ROLES:
        return True, "role:%s" % role
    try:
        is_p, why = army_is_paradrop(g, og)
        if is_p:
            return True, why
    except Exception:
        pass
    return False, None


def protected_division_ptrs(
    g,
    tag: Optional[str] = None,
    *,
    roles: Iterable[str] = ("spearhead", "manual"),
    state_path: Optional[str] = None,
) -> Dict[int, Dict[str, Any]]:
    """纯只读返回属于受保护角色（spearhead/manual）集团军的全部师指针元数据映射。

    返回 `{div_ptr_int: {"role": "spearhead", "reason": "role:spearhead", "army_ptr": og_int, "army_key": key}}`。
    """
    want_roles = {str(r).lower() for r in (roles or ())}
    if not want_roles:
        return {}
    me = _tag_of(g, tag)
    st = _load_roles_state(state_path)
    tag_roles = (st.get("roles") or {}).get(me) or {}
    if not tag_roles:
        return {}
    has_protected = any(
        isinstance(rec, dict) and str(rec.get("role") or "").lower() in want_roles
        for rec in tag_roles.values()
    )
    if not has_protected:
        return {}

    groups: List[Dict[str, Any]] = []
    if g is not None and hasattr(g, "order_groups"):
        try:
            groups = list((g.order_groups(me) or {}).get("groups") or ())
        except Exception:
            groups = []

    out: Dict[int, Dict[str, Any]] = {}
    import armyops
    for grp in groups:
        if grp.get("is_army_group"):
            continue
        gp = _norm_ptr_hex(grp.get("ptr"))
        if not gp:
            continue
        og_int = int(gp, 16)
        ident = {
            "key": (
                "h:%d:%d" % (int(grp["handle"][0]), int(grp["handle"][1]))
                if isinstance(grp.get("handle"), (list, tuple)) and len(grp["handle"]) == 2
                else gp
            ),
            "ptr": gp,
            "ptr_int": og_int,
            "handle": list(grp["handle"]) if isinstance(grp.get("handle"), (list, tuple)) and len(grp["handle"]) == 2 else None,
            "name": str(grp.get("name") or ""),
        }
        rk, rrec = _match_role_entry(tag_roles, ident)
        if not rrec:
            continue
        role_val = str(rrec.get("role") or "line_holder").lower()
        if role_val not in want_roles:
            continue
        divs = []
        if isinstance(grp.get("division_ptrs"), (list, tuple)):
            divs = [int(x, 16) if isinstance(x, str) else int(x) for x in grp["division_ptrs"]]
        else:
            try:
                divs = list(armyops.group_divisions(g, og_int) or ())
            except Exception:
                divs = []
        for d in divs:
            out[int(d)] = {
                "role": role_val,
                "reason": "role:%s" % role_val,
                "army_ptr": og_int,
                "army_key": rk or ident["key"],
            }
    return out


def scan(g, tag=None):
    """Every division of `tag` (default: player) with its reservation flag."""
    from game import _arr
    p = g.p
    c = g._c(tag)
    out = []
    role_map = protected_division_ptrs(g, tag=c.tag)
    try:
        arr = _arr(p, c.ptr, CO_ARMIES)
    except Exception:
        return out
    for d in arr:
        try:
            reserved, why = is_paradrop_division(g, d)
            army_role = "line_holder"
            if int(d) in role_map:
                rm = role_map[int(d)]
                army_role = rm["role"]
                if not reserved:
                    reserved, why = True, rm["reason"]
            out.append({
                "division": hex(d),
                "province": _province(g, d),
                "template": template_name(g, p.u64(d + CDIV_TEMPLATE)),
                "order_type": order_type(g, d),
                "army_role": army_role,
                "reserved": reserved,
                "reason": why,
            })
        except Exception:
            continue
    return out


def _province(g, d):
    try:
        import unitorders
        return unitorders.province_of(g, d)
    except Exception:
        return None


def reserved(g, tag=None):
    rows = [r for r in scan(g, tag) if r["reserved"]]
    return {"count": len(rows), "divisions": rows}


def filter_out(g, divs, explicit=None, *, tag=None, include_army_roles=True):
    """Split `divs` into (kept, skipped). `explicit` is a set of reserved ptrs."""
    explicit_set = set(int(x) for x in (explicit or ()))
    role_map = protected_division_ptrs(g, tag=tag) if include_army_roles else {}
    kept, skipped = [], []
    for d in divs:
        try:
            di = int(d)
            if di in explicit_set:
                skipped.append({"division": hex(di), "reason": "explicit"})
                continue
            if di in role_map:
                skipped.append({"division": hex(di), "reason": role_map[di]["reason"]})
                continue
            reserved_flag, why = is_paradrop_division(g, di)
        except Exception:
            reserved_flag, why = False, None
        if reserved_flag:
            skipped.append({"division": hex(int(d)), "reason": why})
        else:
            kept.append(d)
    return kept, skipped
