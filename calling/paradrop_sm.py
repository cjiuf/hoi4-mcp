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


# ==============================================================================
# P3.1 海狮联合突击状态机（两栖登陆 + 可选空降协同 -> 同帧触发 -> 强制停表）
# ==============================================================================
COASTAL_SM_PATH = _SS.state_path("coastal_assault.json")
DEFAULT_MIN_NAVAL_SUPREMACY = 0.50


def _coastal_path(state_path: Optional[str] = None) -> str:
    return state_path or COASTAL_SM_PATH


def has_armed_coastal_task(tag: Optional[str] = None, *, state_path: Optional[str] = None) -> bool:
    """O(1) 快速纯本地检查是否存在 ARMED 待命海狮联合突击任务（0 内存读）。"""
    p = _coastal_path(state_path)
    if not os.path.exists(p):
        return False
    st = _load_state(p)
    tasks = st.get("tasks") or {}
    if tag:
        t = tasks.get(str(tag).upper())
        return bool(isinstance(t, dict) and t.get("status") == "ARMED")
    return any(isinstance(t, dict) and t.get("status") == "ARMED" for t in tasks.values())


def _estimate_naval_supremacy(
    g: Any,
    me_tag: str,
    sea_regions: Iterable[int],
) -> Dict[str, Any]:
    """纯只读评估目标海域的制海权比例（0.0 ~ 1.0）。"""
    regs = [int(r) for r in (sea_regions or ()) if int(r) > 0]
    if not regs:
        return {"min_ratio": 1.0, "by_region": {}, "source": "no_sea_regions_specified", "ok_hint": True}

    by_reg: Dict[int, Optional[float]] = {}
    if hasattr(g, "naval_supremacy_in_region"):
        for rid in regs:
            try:
                v = g.naval_supremacy_in_region(rid, me_tag)
                if isinstance(v, (int, float)):
                    by_reg[rid] = round(float(v), 3)
                elif isinstance(v, dict) and v.get("ratio") is not None:
                    by_reg[rid] = round(float(v["ratio"]), 3)
            except Exception:
                pass
        if len(by_reg) == len(regs):
            vals = [v for v in by_reg.values() if v is not None]
            return {
                "min_ratio": min(vals) if vals else None,
                "by_region": by_reg,
                "source": "direct",
            }

    # 回落：读取本国舰队在各目标海域的在岗任务特混舰队/舰艇数（0 注入纯只读）
    covered_ships: Dict[int, int] = {rid: 0 for rid in regs}
    try:
        fleets_res = g.fleets(me_tag) if hasattr(g, "fleets") else {}
        fleets = fleets_res.get("fleets") if isinstance(fleets_res, dict) else (fleets_res or ())
        for fl in (fleets or ()):
            fl_regs = {int(x) for x in (fl.get("regions") or ()) if isinstance(x, (int, float)) or str(x).isdigit()}
            tfs = fl.get("task_forces") or ()
            active_ships = 0
            for tf in tfs:
                # 只要任务非空（巡逻/打击/护航/登陆支援等）即计入在岗战力
                mtype = tf.get("mission_type")
                ships = int(tf.get("ships") or tf.get("ship_count") or 0)
                if ships > 0 and (mtype not in (None, 0, "none", "hold")):
                    active_ships += ships
            for rid in regs:
                if rid in fl_regs and active_ships > 0:
                    covered_ships[rid] += active_ships
    except Exception:
        pass

    for rid in regs:
        if rid not in by_reg:
            by_reg[rid] = 1.0 if covered_ships.get(rid, 0) > 0 else 0.0
    vals = [v for v in by_reg.values() if v is not None]
    return {
        "min_ratio": min(vals) if vals else 0.0,
        "by_region": by_reg,
        "active_ships_by_region": covered_ships,
        "source": "fleet_mission_regions",
    }


def _check_troops_at_port(g: Any, orders_group: Any, port_province: int, tag: str) -> Dict[str, Any]:
    """纯只读确认登陆集团军至少有 1 支师已集结在起航港口省。"""
    port_p = int(port_province)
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
            in_port = sum(1 for d in rows if d.get("province") == port_p)
            return {"in_port": in_port, "total": len(rows), "ok": in_port > 0}
        except Exception:
            pass

    if not divs:
        return {"in_port": 0, "total": 0, "ok": False}

    in_port = 0
    try:
        import unitorders
        for d in divs:
            pr = unitorders.province_of(g, d)
            if pr is not None and int(pr) == port_p:
                in_port += 1
    except Exception:
        pass
    return {"in_port": in_port, "total": len(divs), "ok": in_port > 0}


def evaluate_coastal_readiness(
    g: Any,
    task: Dict[str, Any],
    *,
    cur_enemies: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """100% 纯只读评估海狮联合突击任务当前是否满足全部触发条件。"""
    me = str(task.get("tag") or _tag_of(g)).upper()
    enemy = str(task.get("target_enemy") or "").upper()
    port_p = int(task.get("naval_source_province") or 0)
    sea_regs = list(task.get("sea_regions") or ())
    min_nav = float(task.get("min_naval_supremacy") or DEFAULT_MIN_NAVAL_SUPREMACY)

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

    # 2) 登陆部队在港口就位
    troops_info = _check_troops_at_port(g, task.get("naval_orders_group"), port_p, me)
    troops_ok = bool(troops_info.get("ok"))

    # 3) 制海权检查
    nav_info = _estimate_naval_supremacy(g, me, sea_regs)
    nav_ratio = nav_info.get("min_ratio")
    naval_ok = (nav_ratio is not None) and (float(nav_ratio) >= min_nav)

    # 4) 可选空降协同检查
    has_para = bool(task.get("paradrop_orders_group") and task.get("paradrop_target_province"))
    para_eval = None
    para_ok = True
    if has_para:
        para_subtask = {
            "tag": me,
            "orders_group": task.get("paradrop_orders_group"),
            "source_province": task.get("paradrop_source_province"),
            "target_province": task.get("paradrop_target_province"),
            "target_enemy": enemy,
            "air_region": task.get("air_region"),
            "min_air_superiority": task.get("min_air_superiority", DEFAULT_MIN_AIR_SUPERIORITY),
            "min_transport_planes": task.get("min_transport_planes", DEFAULT_MIN_TRANSPORT_PLANES),
        }
        para_eval = evaluate_readiness(g, para_subtask, cur_enemies=enemies_set)
        para_ok = bool(para_eval.get("ready"))

    missing: List[str] = []
    if not at_war:
        missing.append("not_at_war_with_%s" % enemy)
    if not troops_ok:
        missing.append("invasion_troops_not_at_port(%d)" % port_p)
    if not naval_ok:
        missing.append(
            "naval_supremacy(%s<%.0f%%)"
            % ("%.0f%%" % (nav_ratio * 100.0) if nav_ratio is not None else "N/A", min_nav * 100.0)
        )
    if has_para and not para_ok and para_eval:
        for m in (para_eval.get("missing") or ()):
            if not str(m).startswith("not_at_war_"):
                missing.append("paradrop:" + str(m))

    return {
        "ready": bool(at_war and troops_ok and naval_ok and para_ok),
        "missing": missing,
        "joint_paradrop": has_para,
        "checks": {
            "at_war": at_war,
            "troops_ok": troops_ok,
            "troops_in_port": troops_info.get("in_port", 0),
            "naval_supremacy_ok": naval_ok,
            "naval_supremacy": nav_ratio,
            "min_naval_supremacy": min_nav,
            "sea_regions": sea_regs,
            "naval_by_region": nav_info.get("by_region"),
            "paradrop_ok": para_ok,
            "paradrop_checks": (para_eval or {}).get("checks") if has_para else None,
        },
    }


def arm_coastal_assault(
    g: Any,
    *,
    naval_orders_group: Any,
    naval_source_province: int,
    naval_target_province: int,
    target_enemy: str,
    naval_order_id: int = 0,
    sea_regions: Optional[Iterable[int]] = None,
    min_naval_supremacy: float = DEFAULT_MIN_NAVAL_SUPREMACY,
    paradrop_orders_group: Any = None,
    paradrop_source_province: Optional[int] = None,
    paradrop_target_province: Optional[int] = None,
    air_region: Optional[int] = None,
    min_air_superiority: float = DEFAULT_MIN_AIR_SUPERIORITY,
    min_transport_planes: int = DEFAULT_MIN_TRANSPORT_PLANES,
    tag: Optional[str] = None,
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """授权筹备海狮联合突击（两栖登陆 + 可选空降协同），进入 `ARMED` 等待 `turnloop` 窗触发。"""
    me = _tag_of(g, tag)
    enemy_u = str(target_enemy or "").strip().upper()
    if not enemy_u:
        return {"ok": False, "error": "target_enemy is required"}
    try:
        src_p = int(naval_source_province)
        tgt_p = int(naval_target_province)
    except Exception:
        return {"ok": False, "error": "naval_source_province and naval_target_province must be integers"}
    if src_p <= 0 or tgt_p <= 0 or src_p == tgt_p:
        return {"ok": False, "error": "invalid naval_source_province/naval_target_province (%d -> %d)" % (src_p, tgt_p)}

    nav_og_str = hex(naval_orders_group) if isinstance(naval_orders_group, int) else str(naval_orders_group or "").strip()
    if not nav_og_str:
        return {"ok": False, "error": "naval_orders_group is required"}

    para_og_str = None
    para_src_p = None
    para_tgt_p = None
    eff_air_reg = None
    if paradrop_orders_group and paradrop_target_province:
        para_og_str = hex(paradrop_orders_group) if isinstance(paradrop_orders_group, int) else str(paradrop_orders_group).strip()
        para_tgt_p = int(paradrop_target_province)
        if paradrop_source_province is not None:
            para_src_p = int(paradrop_source_province)
        else:
            picked = _pick_source_province(g, me, para_tgt_p)
            para_src_p = picked["source_province"] if picked else 0
        eff_air_reg = int(air_region) if air_region is not None else _infer_region_for_province(para_tgt_p)

    # 自动推断邻接目标滩头的海域 ID（当 sea_regions 未传时）
    regs = [int(r) for r in (sea_regions or ()) if int(r) > 0]
    if not regs:
        try:
            import mapdata
            import front_topology as _ft
            _, ptype = mapdata.load_definitions()
            adj = mapdata.build_adjacency()
            sr = (_ft.load_strategic_regions() or {}).get("prov_to_region") or {}
            sea_nbs = [int(nb) for nb in (adj.get(tgt_p) or ()) if ptype.get(int(nb)) == "sea"]
            regs = sorted({int(sr[s]) for s in sea_nbs if s in sr})
        except Exception:
            regs = []

    task = {
        "tag": me,
        "naval_orders_group": nav_og_str,
        "naval_source_province": src_p,
        "naval_target_province": tgt_p,
        "naval_order_id": max(0, int(naval_order_id or 0)),
        "target_enemy": enemy_u,
        "sea_regions": regs,
        "min_naval_supremacy": max(0.0, min(1.0, float(min_naval_supremacy))),
        "paradrop_orders_group": para_og_str,
        "paradrop_source_province": para_src_p,
        "paradrop_target_province": para_tgt_p,
        "air_region": eff_air_reg,
        "min_air_superiority": max(0.50, min(1.0, float(min_air_superiority))),
        "min_transport_planes": max(1, int(min_transport_planes)),
        "status": "ARMED",
        "armed_at": round(time.time(), 2),
        "last_checked_at": None,
        "triggered_at": None,
        "trigger_result": None,
    }

    readiness = evaluate_coastal_readiness(g, task)
    out: Dict[str, Any] = {
        "ok": True,
        "status": "DRY_RUN" if dry_run else "ARMED",
        "dry_run": bool(dry_run),
        "task": task,
        "readiness": readiness,
        "stored_at": _coastal_path(state_path),
    }
    if dry_run:
        return out

    # 隔离参与海狮突击的登陆军与伞兵军，防填线误抽
    locks = {}
    try:
        import divreserve as _dr
        locks["naval"] = _dr.set_army_role(g, nav_og_str, "manual", tag=me)
        if para_og_str:
            locks["paradrop"] = _dr.set_army_role(g, para_og_str, "manual", tag=me)
    except Exception:
        pass
    if locks:
        out["army_role_locks"] = locks

    p = _coastal_path(state_path)
    st = _load_state(p)
    st["tasks"][me] = task
    _save_state(st, p)
    return out


def disarm_coastal_assault(
    g: Any = None,
    *,
    tag: Optional[str] = None,
    reason: str = "manual_disarm",
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """取消待命海狮联合突击任务。"""
    me = _tag_of(g, tag)
    p = _coastal_path(state_path)
    st = _load_state(p)
    prev = st["tasks"].get(me)
    if not prev:
        return {"ok": True, "tag": me, "status": "IDLE", "note": "no coastal assault task"}
    prev["status"] = "DISARMED"
    prev["disarm_reason"] = str(reason or "manual_disarm")
    prev["disarmed_at"] = round(time.time(), 2)
    _save_state(st, p)
    return {"ok": True, "tag": me, "status": "DISARMED", "task": prev}


def coastal_assault_status(
    g: Any = None,
    *,
    tag: Optional[str] = None,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """纯只读查询海狮联合突击状态机当前任务与实时就绪度。"""
    me = _tag_of(g, tag)
    p = _coastal_path(state_path)
    st = _load_state(p)
    task = st["tasks"].get(me)
    if not task:
        return {"ok": True, "tag": me, "status": "IDLE", "task": None, "readiness": None}
    readiness = evaluate_coastal_readiness(g, task) if (g is not None and task.get("status") == "ARMED") else None
    return {
        "ok": True,
        "tag": me,
        "status": task.get("status", "IDLE"),
        "task": dict(task),
        "readiness": readiness,
        "stored_at": p,
    }


def poll_coastal_assault(
    g: Any,
    *,
    tag: Optional[str] = None,
    cur_enemies: Optional[Iterable[str]] = None,
    dry_run: bool = False,
    state_path: Optional[str] = None,
) -> Dict[str, Any]:
    """供 `turnloop.TurnLoop.wait()` 每轮调用的海狮联合突击轻扫入口。

    - 无 ARMED 任务时 O(1) 短路（0 内存读）；
    - 条件全齐时同帧触发 `g.naval_invasion(..., confirm=True)` + （若启用协同）`g.paradrop(..., confirm=True)`；
    - 随后无条件返回 `should_wake=True, force_pause=True`，强制停表交还模型接管登陆滩头！
    """
    p = _coastal_path(state_path)
    if not os.path.exists(p):
        return {"active": False, "should_wake": False, "force_pause": False}
    me = _tag_of(g, tag)
    st = _load_state(p)
    task = st["tasks"].get(me)
    if not isinstance(task, dict) or task.get("status") != "ARMED":
        return {"active": False, "should_wake": False, "force_pause": False}

    readiness = evaluate_coastal_readiness(g, task, cur_enemies=cur_enemies)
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
                "coastal_assault_ready (dry_run): %s naval %s (%s -> %s)%s"
                % (
                    me,
                    task["naval_orders_group"],
                    task["naval_source_province"],
                    task["naval_target_province"],
                    " + paradrop %s" % task["paradrop_target_province"] if task.get("paradrop_orders_group") else "",
                )
            ),
            "checks": readiness["checks"],
        }

    # 同帧触发两栖登陆（若提供了预先规划好的 naval_order_id 则直接复用激活，避免重建清零准备度） + 可选空降协同
    pre_order_id = max(0, int(task.get("naval_order_id") or 0))
    try:
        if pre_order_id > 0:
            try:
                nav_res = g.naval_invasion(
                    task["naval_orders_group"],
                    source_province=task["naval_source_province"],
                    target_province=task["naval_target_province"],
                    order_id=pre_order_id,
                    confirm=True,
                    dry_run=False,
                    tag=me,
                )
            except TypeError:
                nav_res = g.naval_invasion(
                    task["naval_orders_group"],
                    source_province=task["naval_source_province"],
                    target_province=task["naval_target_province"],
                    confirm=True,
                    dry_run=False,
                    tag=me,
                )
        else:
            nav_res = g.naval_invasion(
                task["naval_orders_group"],
                source_province=task["naval_source_province"],
                target_province=task["naval_target_province"],
                confirm=True,
                dry_run=False,
                tag=me,
            )
    except Exception as exc:
        nav_res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

    para_res = None
    if task.get("paradrop_orders_group") and task.get("paradrop_target_province"):
        try:
            para_res = g.paradrop(
                task["paradrop_orders_group"],
                source_province=task.get("paradrop_source_province"),
                target_province=task["paradrop_target_province"],
                confirm=True,
                dry_run=False,
                tag=me,
            )
        except Exception as exc:
            para_res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

    nav_ok = bool(isinstance(nav_res, dict) and nav_res.get("ok"))
    para_ok = True if para_res is None else bool(isinstance(para_res, dict) and para_res.get("ok"))
    ok = bool(nav_ok and para_ok)
    task["status"] = "TRIGGERED" if ok else "FAILED"
    task["triggered_at"] = now_ts
    task["trigger_result"] = {"naval": nav_res, "paradrop": para_res}
    _save_state(st, p)

    if ok:
        wake_reason = (
            "coastal_assault_triggered: %s launched naval invasion %s (%s -> %s vs %s)%s; paused for model takeover"
            % (
                me,
                task["naval_orders_group"],
                task["naval_source_province"],
                task["naval_target_province"],
                task["target_enemy"],
                " + joint paradrop -> %s" % task["paradrop_target_province"] if para_res is not None else "",
            )
        )
    else:
        wake_reason = (
            "coastal_assault_failed: %s naval_ok=%s para_ok=%s (%s -> %s vs %s); paused for model review"
            % (
                me,
                nav_ok,
                para_ok,
                task["naval_source_province"],
                task["naval_target_province"],
                task["target_enemy"],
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
        "result": task["trigger_result"],
        "checks": readiness["checks"],
        "task": dict(task),
    }
