# -*- coding: utf-8 -*-
"""轻量战前窗口提醒模块（P0.4，纯只读 0 注入，不造第三套硬编码剧本）。

设计原则：
  1. 直接复用 `autopilot.eval_predicate()` 显式谓词求值与当前游戏状态，仅提示不锁死路径；
  2. 产出最多 3 条去重后的 `advisories[]`，渲染到 `hoi4_turn_brief` 硬控 <= 70 tokens；
  3. 覆盖三大高价值战前/备战窗口：
     - `PREWAR_CHECKLIST`：正在造宣称且 `days_left <= 60` 或已持有效未宣战 CB；
     - `SEABORNE_RESOURCE_RISK`：橡胶/石油高度依赖海运进口且处于备战或交战期；
     - `FOCUS_MANPOWER_GATE`：临近在野人力门槛国策（缺口 <= 30% 且尚未完成）。
"""
from __future__ import annotations

import session_state as _SS

MAX_ADVISORIES = 3
ADVISORY_MAX_TOKENS = 70

# 仅扫常见石油/橡胶主要出口国（~13 国），毫秒级判海运进口依赖，避免扫全图 440 国拖慢简报
_SEABORNE_CHECK_RESOURCES = ("rubber", "oil")
_KEY_EXPORTERS = (
    "INS", "MAL", "SIA", "BRA", "ENG", "FRA",
    "ROM", "SOV", "VEN", "USA", "IRQ", "PER", "MEX",
)
# 欧洲陆权国家常见跨海供应国快速集（当无法做全图陆地可达性检查时的保守回落）
_OVERSEAS_TAGS_FOR_EUR = frozenset({"INS", "MAL", "SIA", "BRA", "VEN", "USA", "MEX", "ENG", "AST", "CAN", "NZL", "JAP"})
_EUR_TAGS = frozenset({"GER", "ITA", "FRA", "POL", "HUN", "ROM", "CZE", "YUG", "BUL", "SWE", "BEL", "HOL", "SOV", "SPR"})

# 同进程同游戏日轻量缓存海运进口快照，避免短时间重复扫贸易账本
_TRADE_DEP_CACHE = {}
_SS.register_cache("milestones._TRADE_DEP_CACHE", container=_TRADE_DEP_CACHE)

# 谓词声明（复用 autopilot.eval_predicate）
_PRED_NOT_AT_WAR = {"not": {"at_war": True}}
_PRED_WAR_OR_PREP = {"any": [{"at_war": True}, {"date_ge": [1938, 1, 1]}]}


def _estimate_tokens(text):
    if not text:
        return 0
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_n = len(text) - ascii_n
    return max(1, int(round(ascii_n / 4.0 + non_ascii_n * 0.7)))


def _build_eval_ctx(g, tag, brief_ctx=None):
    """组装供 `autopilot.eval_predicate` 求值的纯只读上下文字典。"""
    bc = dict(brief_ctx or {})
    date_ymd = bc.get("date_ymd")
    if not date_ymd:
        try:
            d = g.date() or {}
            date_ymd = (
                int(d.get("year") or 1936),
                int(d.get("month") or 1),
                int(d.get("day") or 1),
            )
        except Exception:
            date_ymd = (1936, 1, 1)

    enemies = set(str(e).upper() for e in (bc.get("enemies") or ()))
    at_war = bc.get("at_war")
    if at_war is None:
        if enemies:
            at_war = True
        else:
            try:
                import combat as _cb
                enemies = {str(x).upper() for x in (_cb.enemy_tags(g, tag) or ())}
                at_war = bool(enemies)
            except Exception:
                at_war = False

    divisions = bc.get("divisions")
    if divisions is None:
        try:
            dv = g.divisions(tag, limit=1) or {}
            divisions = int(dv.get("count") or 0)
        except Exception:
            divisions = 0

    completed = bc.get("completed_focuses")
    if completed is None:
        try:
            completed = set(g.completed_focuses(tag) or ())
        except Exception:
            completed = set()
    else:
        completed = set(completed)

    return {
        "tag": str(tag or "").upper(),
        "date_ymd": tuple(date_ymd),
        "at_war": bool(at_war),
        "enemies": enemies,
        "divisions": int(divisions or 0),
        "completed_focuses": completed,
        "fuel": bc.get("fuel"),
    }


def _detect_seaborne_imports(g, tag, date_raw=None, *, imports_override=None):
    """检测本国橡胶/石油对海运进口的依赖量 -> `{resource: {"seaborne": float, "total": float, "partners": [tag]}}`。"""
    me = str(tag or "").upper()
    if imports_override is not None:
        rows = list(imports_override)
    else:
        pid = getattr(getattr(g, "p", None), "pid", None)
        day_key = (pid, me, int(date_raw) // 24 if date_raw is not None else None)
        if pid is not None and day_key in _TRADE_DEP_CACHE:
            return _TRADE_DEP_CACHE[day_key]
        rows = []
        try:
            import trade_win as _tw
            p = getattr(g, "p", None)
            if p is not None and hasattr(g, "_c"):
                me_id = g._c(me).tag_id
                for exp_tag in _KEY_EXPORTERS:
                    if exp_tag == me:
                        continue
                    try:
                        other = g._c(exp_tag)
                    except Exception:
                        continue
                    for ridx, partner, amt, _e in _tw._entries(p, other.ptr):
                        if partner != me_id or amt <= 0:
                            continue
                        rname = _tw.resource_name(ridx)
                        if rname in _SEABORNE_CHECK_RESOURCES:
                            rows.append({"resource": rname, "from": exp_tag, "amount": float(amt)})
        except Exception:
            rows = []

    if not rows:
        out = {}
    else:
        # 判定某出口国是否大概率走海运：优先基于陆路/跨海先验表（避免为 1 条提示触发全图控制图 BFS）
        out = {}
        for r in rows:
            res = str(r.get("resource") or "").lower()
            if res not in _SEABORNE_CHECK_RESOURCES:
                continue
            amt = float(r.get("amount") or 0.0)
            if amt <= 0:
                continue
            src = str(r.get("from") or "").upper()
            is_sea = r.get("seaborne")
            if is_sea is None:
                if me in _EUR_TAGS:
                    is_sea = src in _OVERSEAS_TAGS_FOR_EUR
                else:
                    # 非欧国家除显式同大陆邻国外，默认远洋主产地（INS/MAL/VEN/USA 等）记为海运
                    is_sea = src in ("INS", "MAL", "VEN", "BRA", "ENG", "USA")
            rec = out.setdefault(res, {"seaborne": 0.0, "total": 0.0, "partners": []})
            rec["total"] += amt
            if is_sea:
                rec["seaborne"] += amt
                if src and src not in rec["partners"]:
                    rec["partners"].append(src)

    if imports_override is None:
        pid = getattr(getattr(g, "p", None), "pid", None)
        day_key = (pid, me, int(date_raw) // 24 if date_raw is not None else None)
        if pid is not None:
            if len(_TRADE_DEP_CACHE) >= 16:
                _TRADE_DEP_CACHE.clear()
            _TRADE_DEP_CACHE[day_key] = out
    return out


def _find_near_manpower_gate(tag, ctx):
    """查找当前最迫近的在野人力门槛国策（缺口在 1%..30% 内、未完成、临近目标年份）。"""
    try:
        import playbooks as _pbk
        pb = _pbk.get_playbook(tag) or {}
    except Exception:
        return None
    seq = pb.get("focus_sequence") or ()
    if not seq:
        return None

    completed = ctx.get("completed_focuses") or set()
    divs = int(ctx.get("divisions") or 0)
    year = int((ctx.get("date_ymd") or (1936, 1, 1))[0])

    best = None
    for item in seq:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        fid, min_divs, min_year = item[0], int(item[1] or 0), int(item[2] or 1936)
        if min_divs <= 0 or fid in completed:
            continue
        # 仅在接近该国策时代窗口（不早于目标年前 1 年）且师数缺口在 (0, 30%] 时触发
        if year < min_year - 1:
            continue
        if divs >= min_divs:
            continue
        gap = min_divs - divs
        gap_ratio = gap / float(min_divs)
        if gap_ratio <= 0.30:
            cand = {
                "focus": str(fid),
                "current_divs": divs,
                "required_divs": min_divs,
                "gap_divs": gap,
                "gap_pct": round(gap_ratio * 100.0, 1),
            }
            if best is None or cand["required_divs"] < best["required_divs"]:
                best = cand
    return best


def evaluate_milestones(
    g,
    *,
    tag=None,
    brief_ctx=None,
    wargoals=None,
    justifying=None,
    imports_override=None,
):
    """纯只读评估当前战前/备战窗口提醒，返回最多 3 条去重 `advisories[]`。"""
    import autopilot as _ap

    me = str(tag or (brief_ctx or {}).get("tag") or (g.player_tag() if hasattr(g, "player_tag") else "GER")).upper()
    ctx = _build_eval_ctx(g, me, brief_ctx=brief_ctx)
    advisories = []
    seen_codes = set()

    def _add(code, priority, text, detail=None):
        if code in seen_codes:
            return
        seen_codes.add(code)
        advisories.append({
            "code": code,
            "priority": int(priority),
            "text": str(text).strip(),
            "detail": detail or {},
        })

    # 窗口 1：正在造宣称且 days_left <= 60，或已持有效未宣战 CB
    wgs = list(wargoals) if wargoals is not None else []
    justs = list(justifying) if justifying is not None else []
    if wargoals is None or justifying is None:
        try:
            import diplomacy as _dip
            enemies_set = ctx.get("enemies") or set()
            if wargoals is None:
                rows, ok = _dip.country_wargoals_fast(g, tag=me, valid_only=True)
                if ok:
                    wgs = [
                        {"target": str(r.get("target_tag") or "").upper(), "wargoal": r.get("wargoal")}
                        for r in (rows or ())
                        if str(r.get("target_tag") or "").upper() not in ("", me) | enemies_set
                    ]
            if justifying is None:
                justs = list(_dip.justifying_fast(g, tag=me) or ())
        except Exception:
            pass

    soon_just = [
        j for j in justs
        if j.get("days_left") is not None and 0 <= float(j["days_left"]) <= 60.0
    ]
    soon_just.sort(key=lambda j: float(j["days_left"]))

    if soon_just or wgs:
        if soon_just:
            j0 = soon_just[0]
            lead = "%s宣称剩%d天" % (str(j0.get("target") or "?").upper(), int(round(float(j0["days_left"]))))
            detail = {"target": j0.get("target"), "days_left": j0.get("days_left"), "wargoals": len(wgs)}
        else:
            targets = ",".join(str(x.get("target") or "?") for x in wgs[:2])
            lead = "持CB(%s)" % targets
            detail = {"wargoals": [x.get("target") for x in wgs[:3]]}
        _add(
            "PREWAR_CHECKLIST",
            100,
            "%s: 核查前沿机场容量/油料/主战区补给与保独联军" % lead,
            detail,
        )

    # 窗口 2：橡胶/石油高度依赖海运进口，且已进入备战期（1938+ / 有 CB / 造宣称）或已开战
    in_prep_or_war = bool(
        _ap.eval_predicate(_PRED_WAR_OR_PREP, ctx) or soon_just or wgs
    )
    if in_prep_or_war:
        d_raw = (brief_ctx or {}).get("date_raw")
        dep = _detect_seaborne_imports(g, me, date_raw=d_raw, imports_override=imports_override)
        risky = []
        for res_name in _SEABORNE_CHECK_RESOURCES:
            info = dep.get(res_name)
            if not info:
                continue
            sea = float(info.get("seaborne") or 0.0)
            tot = float(info.get("total") or 0.0)
            # 高度依赖海运：海运进口 >= 8 单位且占该资源进口 >= 50%
            if sea >= 8.0 and (tot <= 0 or sea / tot >= 0.50):
                risky.append((sea, res_name, info.get("partners") or []))
        if risky:
            risky.sort(reverse=True)
            desc = "/".join("%s%.0f" % (rn, amt) for amt, rn, _ in risky[:2])
            _add(
                "SEABORNE_RESOURCE_RISK",
                80,
                "海运依赖(%s): 战时易断航,提前建炼油厂或切陆路贸易" % desc,
                {"resources": {rn: {"seaborne": amt, "partners": pts} for amt, rn, pts in risky}},
            )

    # 窗口 3：临近在野人力门槛国策（缺口 <= 30%，和平备战期提示）
    if _ap.eval_predicate(_PRED_NOT_AT_WAR, ctx):
        gate = _find_near_manpower_gate(me, ctx)
        if gate is not None:
            _add(
                "FOCUS_MANPOWER_GATE",
                60,
                "国策门槛`%s`差%d师(%d/%d): 可排兵或换编达标"
                % (gate["focus"], gate["gap_divs"], gate["current_divs"], gate["required_divs"]),
                gate,
            )

    advisories.sort(key=lambda a: (-a["priority"], a["code"]))
    return advisories[:MAX_ADVISORIES]


def format_advisories_markdown(advisories, *, max_tokens=ADVISORY_MAX_TOKENS):
    """将窗口提醒渲染为紧凑单段 Markdown（硬控 <= 70 tokens；无提醒返回空列表 0 行）。"""
    if not advisories:
        return []
    seen = set()
    items = []
    for adv in advisories:
        if not isinstance(adv, dict):
            continue
        code = str(adv.get("code") or "")
        text = str(adv.get("text") or "").strip()
        if not text or (code and code in seen):
            continue
        if code:
            seen.add(code)
        items.append(text)
        if len(items) >= MAX_ADVISORIES:
            break
    if not items:
        return []

    prefix = "- **窗口提醒**: "
    picked = []
    for txt in items:
        cand = prefix + " | ".join(picked + [txt])
        if _estimate_tokens(cand) <= max_tokens:
            picked.append(txt)
        elif not picked:
            # 首条超长时做安全字符截断，硬保 <= max_tokens
            trimmed = txt
            while len(trimmed) > 8 and _estimate_tokens(prefix + trimmed + "…") > max_tokens:
                trimmed = trimmed[:-4]
            picked.append(trimmed.rstrip() + "…")
            break
        else:
            break
    return [prefix + " | ".join(picked)] if picked else []
