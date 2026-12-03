"""P2.2 空降突袭状态机（arm_paradrop_assault -> turnloop 轻扫 -> 同帧触发 -> 强制停表）。

设计定位
--------
在 HOI4 中，空降斩首的核心难点不是单次命令，而是**跨多回合时序对齐**：
  1. 战前筹备：将伞兵集团军隔离（防止填线抽走）、在起飞机场备齐运输机并授权目标省；
  2. 跑钟巡检：`turnloop.TurnLoop.wait()` 每轮轻量纯只读检查（无 ARMED 任务时 O(1) 零读内存短路）；
  3. 窗口触发：当且仅当同时满足【已对目标敌国开战 + 起飞机场可用运输机达标 + 目标战略空域制空权达标
     + 伞兵师在位】时，同帧调用原生 `g.paradrop(..., confirm=True)`；
  4. 强制停表：无论触发成功（`TRIGGERED`）或异常被拒（`FAILED`），立刻通知 `turnloop`
     执行 Kernel Floor 级 `_force_pause_safe(g)` 停表交还模型，绝不让伞兵落地后无人接管！
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional

import session_state as _SS

PARADROP_SM_PATH = _SS.state_path("paradrop_assault.json")
DEFAULT_MIN_AIR_SUPERIORITY = 0.70
DEFAULT_MIN_TRANSPORT_PLANES = 50
_FIGHTER_KEYS = ("fighter", "heavy_fighter", "interceptor", "cv_fighter")


def _path(state_path: Optional[str] = None) -> str:
    return state_path or PARADROP_SM_PATH


def _tag_of(g: Any, tag: Optional[str] = None) -> str:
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


def _load_state(state_path: Optional[str] = None) -> Dict[str, Any]:
    p = _path(state_path)
    try:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("tasks", {})
                return data
    except Exception:
        pass
    return {"tasks": {}}


def _save_state(state: Dict[str, Any], state_path: Optional[str] = None) -> None:
    p = _path(state_path)
    _SS.ensure_parent(p)
    tmp = "%s.tmp.%d" % (p, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def has_armed_task(tag: Optional[str] = None, *, state_path: Optional[str] = None) -> bool:
    """O(1) 快速纯本地检查是否存在 ARMED 待命空降任务（0 内存读）。"""
    p = _path(state_path)
    if not os.path.exists(p):
        return False
    st = _load_state(p)
    tasks = st.get("tasks") or {}
    if tag:
        t = tasks.get(str(tag).upper())
        return bool(isinstance(t, dict) and t.get("status") == "ARMED")
    return any(isinstance(t, dict) and t.get("status") == "ARMED" for t in tasks.values())


def _infer_region_for_province(prov_id: int) -> Optional[int]:
    try:
        import front_topology as _ft
        sr = _ft.load_strategic_regions()
        rid = (sr.get("prov_to_region") or {}).get(int(prov_id))
        return int(rid) if rid is not None else None
    except Exception:
        return None


def _pick_source_province(g: Any, tag: str, target_province: int) -> Tuple_Or_None:
    """纯只读从可用空降起飞机场中挑选最接近目标省且满足航程的起飞省。"""
    sources = []
    try:
        if hasattr(g, "paradrop_sources"):
            res = g.paradrop_sources(tag)
            sources = list((res or {}).get("sources") or (res or {}).get("airbases") or ())
    except Exception:
        sources = []
    if not sources:
        try:
            import airops_win as _aw
            abw = _aw.airbase_wings(g, tag) or {}
            sources = list(abw.get("airbases") or ())
        except Exception:
            sources = []
    best = None
    for ab in sources:
        prov = ab.get("province")
        if prov is None and ab.get("provinces"):
            prov = ab["provinces"][0]
        if prov is None:
            continue
        avail = int(ab.get("available_paradrop_planes") or ab.get("transport_planes") or 0)
        rng = ab.get("max_transport_range_km")
        dist = None
        try:
            import mapdata
            dist = mapdata.province_distance_km(int(prov), int(target_province))
        except Exception:
            dist = None
        in_range = (dist is None or rng is None or float(dist) <= float(rng))
        score = (0 if avail >= DEFAULT_MIN_TRANSPORT_PLANES else 1, 0 if in_range else 1, -avail, dist if dist is not None else 99999.0)
        if best is None or score < best[0]:
            best = (score, int(prov), ab.get("state_id"), avail, dist, rng)
    if best is None:
        return None
    return {
        "source_province": best[1],
        "source_state_id": best[2],
        "available_transport_planes": best[3],
        "distance_km": round(best[4], 1) if isinstance(best[4], (int, float)) else None,
        "max_range_km": best[5],
    }


Tuple_Or_None = Optional[Dict[str, Any]]


def _count_transport_planes_at(g: Any, tag: str, source_province: int) -> Dict[str, Any]:
    """纯只读查询指定起飞机场省当前的可用运输机数量与航程。"""
    src_p = int(source_province)
    try:
        if hasattr(g, "paradrop_sources"):
            res = g.paradrop_sources(tag)
            rows = (res or {}).get("sources") or (res or {}).get("airbases") or ()
            for ab in rows:
                provs = set(ab.get("provinces") or ())
                if ab.get("province") is not None:
                    provs.add(int(ab["province"]))
                if src_p in provs:
                    return {
                        "transport_planes": int(ab.get("available_paradrop_planes") or ab.get("transport_planes") or 0),
                        "state_id": ab.get("state_id"),
                        "max_range_km": ab.get("max_transport_range_km"),
                    }
    except Exception:
        pass
    try:
        import airops_win as _aw
        abw = _aw.airbase_wings(g, tag) or {}
        for ab in (abw.get("airbases") or ()):
            provs = set(ab.get("provinces") or ())
            if ab.get("province") is not None:
                provs.add(int(ab["province"]))
            if src_p in provs:
                return {
                    "transport_planes": int(ab.get("available_paradrop_planes") or ab.get("transport_planes") or 0),
                    "state_id": ab.get("state_id"),
                    "max_range_km": ab.get("max_transport_range_km"),
                }
    except Exception:
        pass
    return {"transport_planes": 0, "state_id": None, "max_range_km": None}


def _estimate_air_superiority(g: Any, me_tag: str, enemy_tag: str, air_region: Optional[int]) -> Dict[str, Any]:
    """纯只读评估目标战略空域的制空权比例（0.0 ~ 1.0）。"""
    if air_region is None:
        return {"ratio": None, "our_fighters": 0, "enemy_fighters": 0, "source": "no_region"}
    rid = int(air_region)

    # 优先使用游戏对象（或测试桩）直接提供的精确空优接口
    if hasattr(g, "air_superiority_in_region"):
        try:
            v = g.air_superiority_in_region(rid, me_tag)
            if isinstance(v, (int, float)):
                return {"ratio": round(float(v), 3), "our_fighters": None, "enemy_fighters": None, "source": "direct"}
            if isinstance(v, dict) and v.get("ratio") is not None:
                return {
                    "ratio": round(float(v["ratio"]), 3),
                    "our_fighters": v.get("our_fighters"),
                    "enemy_fighters": v.get("enemy_fighters"),
                    "source": "direct",
                }
        except Exception:
            pass

    def _fighters_in_region(tag_x: str) -> int:
        total = 0
        try:
            res = g.air_wings(tag_x) if hasattr(g, "air_wings") else {}
            wings = (res or {}).get("wings") or ()
        except Exception:
            wings = ()
        for w in wings:
            wt = str(w.get("type") or "").lower()
            if not any(k in wt for k in _FIGHTER_KEYS):
                continue
            planes = int(w.get("planes") or 0)
            if planes <= 0:
                continue
            mission = int(w.get("mission") or 0)
            # 1=air_superiority, 4=interception
            if not (mission & (1 | 4)):
                continue
            tr = w.get("target_region")
            if tr is not None and int(tr) == rid:
                total += planes
        return total

    our_f = _fighters_in_region(me_tag)
    en_f = _fighters_in_region(enemy_tag)
    if our_f <= 0:
        ratio = 0.0
    else:
        ratio = round(our_f / float(our_f + en_f), 3)
    return {
        "ratio": ratio,
        "our_fighters": our_f,
        "enemy_fighters": en_f,
        "source": "wing_target_region",
    }


def _check_paratroopers_at_source(g: Any, orders_group: Any, source_province: int, tag: str) -> Dict[str, Any]:
    """纯只读确认该集团军内至少有一支伞兵师位于起飞省。"""
    src_p = int(source_province)
    try:
        og_int = int(orders_group, 16) if isinstance(orders_group, str) else int(orders_group)
    except Exception:
        og_int = None

    divs = []
    if og_int is not None:
        try:
            import armyops
            divs = list(armyops.group_divisions(g, og_int) or ())
        except Exception:
            divs = []

    if not divs and hasattr(g, "divisions"):
        try:
            res = g.divisions(tag) or {}
            rows = res.get("divisions") or ()
            in_src = 0
            total_para = 0
            for d in rows:
                nm = str(d.get("template") or "").lower()
                if any(k in nm for k in ("paratroop", "parachut", "fallschirm", "伞", "空降")):
                    total_para += 1
                    if d.get("province") == src_p:
                        in_src += 1
            if total_para > 0:
                return {"in_source": in_src, "total": total_para, "ok": in_src > 0}
        except Exception:
            pass

    if not divs:
        return {"in_source": 0, "total": 0, "ok": False}

    in_src = 0
    try:
        import unitorders
        for d in divs:
            pr = unitorders.province_of(g, d)
            if pr is not None and int(pr) == src_p:
                in_src += 1
    except Exception:
        pass
    return {"in_source": in_src, "total": len(divs), "ok": in_src > 0}


def evaluate_readiness(
    g: Any,
    task: Dict[str, Any],
    *,
    cur_enemies: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """100% 纯只读评估空降突袭任务当前是否满足全部触发条件。"""
    me = str(task.get("tag") or _tag_of(g)).upper()
    enemy = str(task.get("target_enemy") or "").upper()
    src_p = int(task.get("source_province") or 0)
    air_reg = task.get("air_region")
    min_sup = float(task.get("min_air_superiority") or DEFAULT_MIN_AIR_SUPERIORITY)
    min_tr = int(task.get("min_transport_planes") or DEFAULT_MIN_TRANSPORT_PLANES)

    # 1) 开战状态
    if cur_enemies is not None:
        enemies_set = {str(e).upper() for e in cur_enemies if e}
    else:
        try:
            import combat
            enemies_set = {str(e).upper() for e in (combat.enemy_tags(g, me) or ()) if e}
        except Exception:
            enemies_set = set()
    at_war = enemy in enemies_set

    # 2) 起飞机场运输机
    tr_info = _count_transport_planes_at(g, me, src_p) if src_p > 0 else {"transport_planes": 0}
    tr_ok = int(tr_info.get("transport_planes") or 0) >= min_tr

    # 3) 目标空域制空权
    air_info = _estimate_air_superiority(g, me, enemy, air_reg)
    ratio = air_info.get("ratio")
    air_ok = (ratio is not None) and (float(ratio) >= min_sup)

    # 4) 伞兵师在位
    para_info = _check_paratroopers_at_source(g, task.get("orders_group"), src_p, me)
    para_ok = bool(para_info.get("ok"))

    missing: List[str] = []
    if not at_war:
        missing.append("not_at_war_with_%s" % enemy)
    if not tr_ok:
        missing.append("transport_planes(%d<%d)" % (int(tr_info.get("transport_planes") or 0), min_tr))
    if not air_ok:
        missing.append(
            "air_superiority(%s<%.0f%%)"
            % ("%.0f%%" % (ratio * 100.0) if ratio is not None else "N/A", min_sup * 100.0)
        )
    if not para_ok:
        missing.append("paratroopers_not_at_source(%d)" % src_p)

    return {
        "ready": bool(at_war and tr_ok and air_ok and para_ok),
        "missing": missing,
        "checks": {
            "at_war": at_war,
            "transport_ok": tr_ok,
            "transport_planes": int(tr_info.get("transport_planes") or 0),
            "min_transport_planes": min_tr,
            "air_superiority_ok": air_ok,
            "air_superiority": ratio,
            "min_air_superiority": min_sup,
            "our_fighters": air_info.get("our_fighters"),
            "enemy_fighters": air_info.get("enemy_fighters"),
            "air_region": air_reg,
            "paratroopers_ok": para_ok,
            "paratroopers_in_source": para_info.get("in_source", 0),
        },
    }


def arm_paradrop_assault(
    g: Any,
    orders_group: Any,
    target_province: int,
    target_enemy: str,
    *,
    source_province: Optional[int] = None,
    air_region: Optional[int] = None,
    min_air_superiority: float = DEFAULT_MIN_AIR_SUPERIORITY,
    min_transport_planes: int = DEFAULT_MIN_TRANSPORT_PLANES,
    auto_transfer_transport: bool = False,
    tag: Optional[str] = None,
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """授权筹备空降突袭任务，进入 `ARMED` 状态等待 `turnloop` 窗触发。"""
    me = _tag_of(g, tag)
    enemy_u = str(target_enemy or "").strip().upper()
    if not enemy_u:
        return {"ok": False, "error": "target_enemy is required"}
    try:
        tgt_p = int(target_province)
    except Exception:
        return {"ok": False, "error": "invalid target_province: %r" % (target_province,)}
    if tgt_p <= 0:
        return {"ok": False, "error": "target_province must be > 0"}

    # 解析集团军标识
    og_str = hex(orders_group) if isinstance(orders_group, int) else str(orders_group or "").strip()
    if not og_str:
        return {"ok": False, "error": "orders_group is required"}

    # 确定起飞机场省
    picked_src = None
    if source_province is None:
        picked_src = _pick_source_province(g, me, tgt_p)
        src_p = picked_src["source_province"] if picked_src else 0
    else:
        src_p = int(source_province)
    if src_p <= 0:
        return {
            "ok": False,
            "blocked_by": "no_source_airbase",
            "error": "未指定 source_province 且未能从可用机场中解析到起飞省",
        }
    if src_p == tgt_p:
        return {"ok": False, "blocked_by": "same_province", "error": "起飞省与目标省不能相同"}

    # 确定目标战略空域
    reg_id = int(air_region) if air_region is not None else _infer_region_for_province(tgt_p)

    task = {
        "tag": me,
        "orders_group": og_str,
        "source_province": src_p,
        "target_province": tgt_p,
        "target_enemy": enemy_u,
        "air_region": reg_id,
        "min_air_superiority": max(0.50, min(1.0, float(min_air_superiority))),
        "min_transport_planes": max(1, int(min_transport_planes)),
        "auto_transfer_transport": bool(auto_transfer_transport),
        "status": "ARMED",
        "armed_at": round(time.time(), 2),
        "last_checked_at": None,
        "triggered_at": None,
        "trigger_result": None,
    }

    readiness = evaluate_readiness(g, task)
    out: Dict[str, Any] = {
        "ok": True,
        "status": "DRY_RUN" if dry_run else "ARMED",
        "dry_run": bool(dry_run),
        "task": task,
        "readiness": readiness,
        "picked_source": picked_src,
        "stored_at": _path(state_path),
    }
    if dry_run:
        return out

    # 隔离伞兵集团军，避免填线与自动编组误动
    try:
        import divreserve as _dr
        out["army_role_lock"] = _dr.set_army_role(g, og_str, "manual", tag=me)
    except Exception:
        pass

    # 可选：若启用 auto_transfer_transport 且起飞机场运输机不足，尝试将空闲运输机转场至起飞州
    if auto_transfer_transport and not readiness["checks"]["transport_ok"]:
        try:
            tr_info = _count_transport_planes_at(g, me, src_p)
            tgt_sid = tr_info.get("state_id")
            if tgt_sid is None:
                import mapdata
                _, p2st = mapdata.load_state_provinces()
                tgt_sid = p2st.get(src_p)
            if tgt_sid is not None and hasattr(g, "air_transfer"):
                out["transport_transfer"] = g.air_transfer(
                    target_state=int(tgt_sid), wing_type="transport_plane", tag=me
                )
        except Exception as exc:
            out["transport_transfer"] = {"ok": False, "error": str(exc)}

    st = _load_state(state_path)
    st["tasks"][me] = task
    _save_state(st, state_path)
    return out


def disarm_paradrop_assault(
    g: Any = None,
    *,
    tag: Optional[str] = None,
    reason: str = "manual_disarm",
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """取消待命空降突袭任务。"""
    me = _tag_of(g, tag)
    st = _load_state(state_path)
    prev = st["tasks"].get(me)
    if not prev:
        return {"ok": True, "tag": me, "status": "IDLE", "note": "no paradrop assault task"}
    prev["status"] = "DISARMED"
    prev["disarm_reason"] = str(reason or "manual_disarm")
    prev["disarmed_at"] = round(time.time(), 2)
    _save_state(st, state_path)
    return {"ok": True, "tag": me, "status": "DISARMED", "task": prev}


def paradrop_assault_status(
    g: Any = None,
    *,
    tag: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """纯只读查询空降突袭状态机当前任务与实时就绪度。"""
    me = _tag_of(g, tag)
    st = _load_state(state_path)
    task = st["tasks"].get(me)
    if not task:
        return {"ok": True, "tag": me, "status": "IDLE", "task": None, "readiness": None}
    readiness = evaluate_readiness(g, task) if (g is not None and task.get("status") == "ARMED") else None
    return {
        "ok": True,
        "tag": me,
        "status": task.get("status", "IDLE"),
        "task": dict(task),
        "readiness": readiness,
        "stored_at": _path(state_path),
    }


def poll_paradrop_assault(
    g: Any,
    *,
    tag: Optional[str] = None,
    cur_enemies: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """供 `turnloop.TurnLoop.wait()` 每轮调用的轻扫入口。

    - 无 ARMED 任务时 O(1) 返回 `should_wake=False`（0 内存读）；
    - 条件未齐时只更新检查时间戳与缺口，不打断跑表；
    - 条件全部满足时同帧调用 `g.paradrop(..., confirm=True)`，随后立刻返回
      `should_wake=True, force_pause=True`，强制停表交还模型接管落地战局！
    """
    p = _path(state_path)
    if not os.path.exists(p):
        return {"active": False, "should_wake": False, "force_pause": False}
    me = _tag_of(g, tag)
    st = _load_state(p)
    task = st["tasks"].get(me)
    if not isinstance(task, dict) or task.get("status") != "ARMED":
        return {"active": False, "should_wake": False, "force_pause": False}

    readiness = evaluate_readiness(g, task, cur_enemies=cur_enemies)
    now_ts = round(time.time(), 2)
    task["last_checked_at"] = now_ts
    task["last_missing"] = list(readiness.get("missing") or ())

    if not readiness.get("ready"):
        _save_state(st, p)
        return {
            "active": True,
            "status": "ARMED",
            "ready": False,
            "triggered": False,
            "should_wake": False,
            "force_pause": False,
            "missing": readiness["missing"],
            "checks": readiness["checks"],
        }

    # 全部触发条件就绪！
    if dry_run:
        return {
            "active": True,
            "status": "READY_DRY_RUN",
            "ready": True,
            "triggered": False,
            "should_wake": True,
            "force_pause": True,
            "dry_run": True,
            "wake_reason": (
                "paradrop_assault_ready (dry_run): %s %s -> prov %s (air_sup=%s)"
                % (
                    me,
                    task["orders_group"],
                    task["target_province"],
                    readiness["checks"].get("air_superiority"),
                )
            ),
            "checks": readiness["checks"],
        }

    # 同帧触发原生空降命令
    try:
        drop_res = g.paradrop(
            task["orders_group"],
            source_province=task["source_province"],
            target_province=task["target_province"],
            confirm=True,
            dry_run=False,
            tag=me,
        )
    except Exception as exc:
        drop_res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

    ok = bool(isinstance(drop_res, dict) and drop_res.get("ok"))
    task["status"] = "TRIGGERED" if ok else "FAILED"
    task["triggered_at"] = now_ts
    task["trigger_result"] = drop_res
    _save_state(st, p)

    if ok:
        wake_reason = (
            "paradrop_assault_triggered: %s dropped %s (%s -> prov %s vs %s); paused for model takeover"
            % (me, task["orders_group"], task["source_province"], task["target_province"], task["target_enemy"])
        )
    else:
        wake_reason = (
            "paradrop_assault_failed: %s %s (%s -> prov %s vs %s): %s; paused for model review"
            % (
                me,
                task["orders_group"],
                task["source_province"],
                task["target_province"],
                task["target_enemy"],
                (drop_res.get("error") if isinstance(drop_res, dict) else drop_res),
            )
        )

    return {
        "active": True,
        "status": task["status"],
        "ready": True,
        "triggered": ok,
        "should_wake": True,
        "force_pause": True,
        "wake_reason": wake_reason,
        "result": drop_res,
        "checks": readiness["checks"],
        "task": dict(task),
    }
