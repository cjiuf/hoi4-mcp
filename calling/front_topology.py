# -*- coding: utf-8 -*-
"""纯只读战区态势拓扑与战机雷达（P0.3，0 注入）。

在单次 `enter_read_scope(g)` 内综合输出：
  1. `theatres[]`：按 `(enemy_tag, 陆地连通域)` 切分各独立战区（绝不跨大陆混算），
     含前沿省数、精确兵力比、红/黄/绿/init 战斗泡泡汇总、危急红泡告警及基于 14 天
     环形控制省快照的 7 日战线进展（`progress_7d`）；
  2. `supply_bottlenecks[]`：按州归并断补危机，精确定位原因（`hub_cut` /
     `no_nearby_hub` / `low_rail_level` / `overstacked`）、铁路最低等级与可执行建议；
  3. `air_theatre_summary`：基于 `map/strategicregions/*.txt` 静态空域映射 + 活进程
     机场与联队，汇总活跃战区空域掩护、机场容量占用及后方闲置待命联队；
  4. `opportunities`：包围切口雷达（调用 `doctrine.find_cuts`，硬闸 <=120ms）与交战
     敌国空防沿海港口列表（`undefended_ports`）；
  5. `format_brief_section()`：战时期嵌入 `hoi4_turn_brief` 的紧凑 Markdown 摘录
     （硬控 <= 150 tokens；和平期 0 行 0 tokens）。
"""
from __future__ import annotations

from collections import Counter, deque
import os
import re
import struct
import time

import session_state as _SS

# ------------------------------------------------------------------ 进程内缓存与会话状态
_STATIC_CACHE = {}

# 14 天环形控制省快照：key=(pid, me_tag) -> [{"day": int, "date_raw": int, "our": frozenset, "by_enemy": {tag: frozenset}}]
_CTRL_SNAPSHOT_RING = {}
_SS.register_cache("front_topology._CTRL_SNAPSHOT_RING", container=_CTRL_SNAPSHOT_RING)

MAX_SNAPSHOT_DAYS = 14
BRIEF_FRONT_MAX_TOKENS = 150

_TERRAIN_PENALTY_RANK = {
    "mountain": 5,
    "marsh": 4,
    "urban": 3,
    "jungle": 3,
    "hills": 2,
    "forest": 1,
    "desert": 0,
    "plains": 0,
}

_FIGHTER_KEYS = ("fighter", "heavy_fighter", "cv_fighter", "jet_fighter")
_CAS_KEYS = ("cas", "cv_cas", "tac_bomber")
_TRANSPORT_KEYS = ("transport", "transport_plane")


def _game_dir(game_dir=None):
    if game_dir:
        return game_dir
    try:
        import config
        return config.game_dir(required=False)
    except Exception:
        return os.environ.get("HOI4_PATH")


def _estimate_tokens(text):
    """与 turnengine._estimate_tokens 同口径估算 BPE token 数。"""
    if not text:
        return 0
    ascii_n = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_n = len(text) - ascii_n
    return max(1, int(round(ascii_n / 4.0 + non_ascii_n * 0.7)))


def _state_name(sid):
    if sid is None:
        return "?"
    try:
        import statemeta
        meta = statemeta.state_meta(int(sid)) or {}
        nm = meta.get("name")
        if nm:
            return str(nm)
    except Exception:
        pass
    return "STATE_%s" % sid


# ------------------------------------------------------------------ 静态解析：战略空域与港口
def _strip_comments(text):
    return re.sub(r"#[^\n]*", "", text)


def _iter_named_blocks(text, key):
    pat = re.compile(r"\b%s\s*=\s*\{" % re.escape(key))
    n = len(text)
    for m in pat.finditer(text):
        i = m.end()
        start = i
        depth = 1
        while i < n and depth:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        if depth == 0:
            yield text[start:i - 1]


def load_strategic_regions(game_dir=None, force=False):
    """静态解析 `map/strategicregions/*.txt` -> `{"prov_to_region": {pid: rid}, "regions": {rid: {...}}}`。

    结果带进程内缓存与 `safe_cache` JSON 持久化（存 `%LOCALAPPDATA%\\SiliconOKW`，绝不落盘 `.pkl`）。
    """
    gd = _game_dir(game_dir)
    cache_key = ("strat_regions", gd or "")
    if not force and cache_key in _STATIC_CACHE:
        return _STATIC_CACHE[cache_key]

    disk_path = _SS.state_path("strat_regions_map.json")
    if not force and not game_dir:
        try:
            import safe_cache
            if safe_cache.exists(disk_path):
                cached = safe_cache.load(disk_path)
                if (
                    isinstance(cached, dict)
                    and cached.get("schema") == 1
                    and cached.get("game_dir") == (gd or "")
                    and isinstance(cached.get("regions"), dict)
                ):
                    p2r = {int(k): int(v) for k, v in (cached.get("prov_to_region") or {}).items()}
                    regs = {}
                    for k, v in cached["regions"].items():
                        rid = int(k)
                        rec = dict(v)
                        rec["id"] = rid
                        rec["provinces"] = [int(x) for x in (rec.get("provinces") or ())]
                        regs[rid] = rec
                    out = {"prov_to_region": p2r, "regions": regs}
                    _STATIC_CACHE[cache_key] = out
                    return out
        except Exception:
            pass

    prov_to_region = {}
    regions = {}
    if gd:
        sr_dir = os.path.join(gd, "map", "strategicregions")
        names = {}
        try:
            import navalregions as _nr
            names = _nr._parse_names(gd) or {}
        except Exception:
            names = {}
        if os.path.isdir(sr_dir):
            for fn in sorted(os.listdir(sr_dir)):
                if not fn.lower().endswith(".txt"):
                    continue
                try:
                    with open(os.path.join(sr_dir, fn), encoding="utf-8", errors="replace") as _fh:
                        raw = _fh.read()
                except OSError:
                    continue
                text = _strip_comments(raw)
                for body in _iter_named_blocks(text, "strategic_region"):
                    m_id = re.search(r"\bid\s*=\s*(\d+)", body)
                    if not m_id:
                        continue
                    rid = int(m_id.group(1))
                    m_nm = re.search(r'\bname\s*=\s*"([^"]+)"', body)
                    m_nt = re.search(r"\bnaval_terrain\s*=\s*([A-Za-z_]+)", body)
                    m_pr = re.search(r"\bprovinces\s*=\s*\{([^}]*)\}", body, re.S)
                    provs = [int(x) for x in re.findall(r"\d+", m_pr.group(1))] if m_pr else []
                    nkey = m_nm.group(1) if m_nm else ("STRATEGICREGION_%d" % rid)
                    disp = names.get(nkey) or fn[:-4].split("-", 1)[-1].strip() or nkey
                    regions[rid] = {
                        "id": rid,
                        "name_key": nkey,
                        "name": disp,
                        "is_naval": bool(m_nt),
                        "naval_terrain": m_nt.group(1) if m_nt else None,
                        "provinces": provs,
                    }
                    for pid in provs:
                        prov_to_region[pid] = rid

    out = {"prov_to_region": prov_to_region, "regions": regions}
    _STATIC_CACHE[cache_key] = out
    if not game_dir and regions:
        try:
            import safe_cache
            _SS.ensure_parent(disk_path)
            safe_cache.save(
                disk_path,
                {
                    "schema": 1,
                    "game_dir": gd or "",
                    "prov_to_region": {str(k): v for k, v in prov_to_region.items()},
                    "regions": {str(k): v for k, v in regions.items()},
                },
                fmt="json",
            )
        except Exception:
            pass
    return out


def load_static_ports(game_dir=None, force=False):
    """静态解析 `history/states/*.txt` 中的沿海港口省 -> `{prov_id: {"province", "state_id", "naval_base"}}`。"""
    gd = _game_dir(game_dir)
    cache_key = ("static_ports", gd or "")
    if not force and cache_key in _STATIC_CACHE:
        return _STATIC_CACHE[cache_key]

    disk_path = _SS.state_path("static_ports_map.json")
    if not force and not game_dir:
        try:
            import safe_cache
            if safe_cache.exists(disk_path):
                cached = safe_cache.load(disk_path)
                if (
                    isinstance(cached, dict)
                    and cached.get("schema") == 1
                    and cached.get("game_dir") == (gd or "")
                    and isinstance(cached.get("ports"), dict)
                ):
                    out = {int(k): dict(v) for k, v in cached["ports"].items()}
                    _STATIC_CACHE[cache_key] = out
                    return out
        except Exception:
            pass

    ports = {}
    if gd:
        st_dir = os.path.join(gd, "history", "states")
        if os.path.isdir(st_dir):
            prov_port_re = re.compile(r"\b(\d+)\s*=\s*\{([^{}]*)\}", re.S)
            nb_re = re.compile(r"\bnaval_base\s*=\s*(\d+)")
            for fn in sorted(os.listdir(st_dir)):
                if not fn.endswith(".txt"):
                    continue
                try:
                    with open(os.path.join(st_dir, fn), encoding="utf-8", errors="replace") as _fh:
                        raw = _fh.read()
                except OSError:
                    continue
                text = _strip_comments(raw)
                m_sid = re.search(r"\bid\s*=\s*(\d+)", text)
                if not m_sid:
                    continue
                sid = int(m_sid.group(1))
                for m_pb in prov_port_re.finditer(text):
                    m_nb = nb_re.search(m_pb.group(2))
                    if not m_nb:
                        continue
                    pid = int(m_pb.group(1))
                    lvl = int(m_nb.group(1))
                    if lvl <= 0:
                        continue
                    prev = ports.get(pid)
                    if prev is None or lvl > prev["naval_base"]:
                        ports[pid] = {
                            "province": pid,
                            "state_id": sid,
                            "naval_base": lvl,
                        }

    _STATIC_CACHE[cache_key] = ports
    if not game_dir and ports:
        try:
            import safe_cache
            _SS.ensure_parent(disk_path)
            safe_cache.save(
                disk_path,
                {
                    "schema": 1,
                    "game_dir": gd or "",
                    "ports": {str(k): v for k, v in ports.items()},
                },
                fmt="json",
            )
        except Exception:
            pass
    return ports


# ------------------------------------------------------------------ 14 天环形控制省快照
def record_control_snapshot(pid, me_tag, date_raw, ctrl_map, enemy_tags, *, store=None):
    """记录当日控制省快照（最多保留最近 14 个游戏日），返回更新后的环列表。"""
    ring_store = _CTRL_SNAPSHOT_RING if store is None else store
    key = (pid, str(me_tag or "").upper())
    me_u = str(me_tag or "").upper()
    enemies_set = {str(e).upper() for e in (enemy_tags or ()) if e}

    our_provs = frozenset(q for q, t in (ctrl_map or {}).items() if t == me_u)
    by_enemy = {}
    for e in enemies_set:
        by_enemy[e] = frozenset(q for q, t in (ctrl_map or {}).items() if t == e)

    if date_raw is None:
        return list(ring_store.get(key) or ())

    day_idx = int(date_raw) // 24
    snap = {
        "day": day_idx,
        "date_raw": int(date_raw),
        "our": our_provs,
        "by_enemy": by_enemy,
    }
    ring = list(ring_store.get(key) or ())
    if ring:
        last_day = int(ring[-1]["day"])
        if day_idx < last_day:
            ring = [snap]
        elif day_idx == last_day:
            ring[-1] = snap
        else:
            ring.append(snap)
            ring = [s for s in ring if (day_idx - int(s["day"])) <= MAX_SNAPSHOT_DAYS][-MAX_SNAPSHOT_DAYS:]
    else:
        ring = [snap]
    ring_store[key] = ring
    return ring


def compute_progress_7d(ring, enemy_tag, scope_provs):
    """基于 14 天控制省快照环计算指定战区近 7 日得失省数与停滞天数。"""
    if not ring or len(ring) < 2:
        return {"window_days": 0, "gained": 0, "lost": 0, "net": 0, "stalled_days": 0}
    cur = ring[-1]
    cur_day = int(cur["day"])
    # 选取最接近 7 天前的基准（若满 7 天取 <= cur_day - 7 中最新的一条，否则取最早一条）
    base = ring[0]
    for s in ring[:-1]:
        if cur_day - int(s["day"]) >= 7:
            base = s
    win_days = max(0, cur_day - int(base["day"]))
    scope = set(scope_provs) if scope_provs else None

    def _in_scope(s):
        return (s & scope) if scope is not None else s

    e = str(enemy_tag).upper()
    base_our = _in_scope(base.get("our") or frozenset())
    base_en = _in_scope((base.get("by_enemy") or {}).get(e) or frozenset())
    cur_our = _in_scope(cur.get("our") or frozenset())
    cur_en = _in_scope((cur.get("by_enemy") or {}).get(e) or frozenset())

    gained = len(base_en & cur_our)
    lost = len(base_our & cur_en)

    # 统计从最近一天起连续无领土变化的停滞天数
    stalled = 0
    for idx in range(len(ring) - 1, 0, -1):
        s_now = ring[idx]
        s_prev = ring[idx - 1]
        p_our = _in_scope(s_prev.get("our") or frozenset())
        p_en = _in_scope((s_prev.get("by_enemy") or {}).get(e) or frozenset())
        n_our = _in_scope(s_now.get("our") or frozenset())
        n_en = _in_scope((s_now.get("by_enemy") or {}).get(e) or frozenset())
        if (p_en & n_our) or (p_our & n_en):
            break
        stalled += max(0, int(s_now["day"]) - int(s_prev["day"]))

    return {
        "window_days": win_days,
        "gained": gained,
        "lost": lost,
        "net": gained - lost,
        "stalled_days": stalled,
    }


# ------------------------------------------------------------------ 战区切分与兵力归属
def _read_faction_allies(g, me_tag, enemies=None):
    """纯只读获取同阵营盟友 tag 集合（不含自己和交战敌国）。"""
    me_u = str(me_tag or "").upper()
    en_set = {str(e).upper() for e in (enemies or ()) if e}
    allies = set()
    try:
        fac = g.faction(me_u) if hasattr(g, "faction") else None
        if isinstance(fac, dict):
            for t in (fac.get("members") or ()):
                tu = str(t or "").upper()
                if tu and tu != me_u and tu not in en_set:
                    allies.add(tu)
    except Exception:
        pass
    return allies


def _read_major_tags(g):
    """纯只读读取当前全局 Major 国家 tag 集合（CGameState+GS_MAJORS）。"""
    majors = set()
    try:
        p = getattr(g, "p", None)
        gs = getattr(g, "gamestate", None)
        if p is not None and gs and hasattr(p, "u64"):
            import offsets as _O
            from domains._shared import _arr
            maj_ptrs = set(_arr(p, gs, _O.GS_MAJORS) or ())
            if maj_ptrs and hasattr(g, "countries"):
                for cobj in (g.countries() or ()):
                    if getattr(cobj, "ptr", None) in maj_ptrs:
                        t = str(getattr(cobj, "tag", "") or "").upper()
                        if t:
                            majors.add(t)
    except Exception:
        pass
    return majors


def _capital_homeland_anchors(g, me_tag, ctrl_map, adj, ptype, st2p, static_ports=None):
    """获取玩家首都所在本土陆地连通域的沿海省锚点集合（纯只读）。

    隔海交战且无陆地前线时，避免用全球海外殖民地（如荷属东印度）充当距离锚点，
    优先锁定本土海岸港口/临海省。
    """
    import doctrine

    me_u = str(me_tag or "").upper()
    my_land = {q for q, t in (ctrl_map or {}).items() if t == me_u and ptype.get(q) == "land"}
    if not my_land:
        return set()

    # 1) 读取玩家首都州，定位首都所在本土连通域
    cap_sid = None
    try:
        c = g._c(me_u) if hasattr(g, "_c") else None
        p = getattr(g, "p", None)
        if c is not None and p is not None and hasattr(p, "u64"):
            import offsets as _O
            cap_ptr = p.u64(c.ptr + _O.CO_CAPITAL_STATE)
            if cap_ptr and cap_ptr > 0x10000:
                cap_sid = int(p.i32(cap_ptr + _O.ST_ID))
        if cap_sid is None and c is not None:
            cs = getattr(c, "capital_state", None)
            if isinstance(cs, int) and cs > 0:
                cap_sid = cs
    except Exception:
        cap_sid = None

    homeland = set()
    if cap_sid is not None and st2p:
        seeds = [q for q in (st2p.get(cap_sid) or ()) if q in my_land]
        if seeds:
            seen = set(seeds)
            dq = deque(seeds)
            while dq:
                cur = dq.popleft()
                for nb in adj.get(cur, ()):
                    if nb in my_land and nb not in seen:
                        seen.add(nb)
                        dq.append(nb)
            homeland = seen

    # 兜底（离线桩未设首都或首都暂失）：取我方最大陆地连通域
    if not homeland:
        comps = doctrine.components(my_land, adj)
        if comps:
            comps.sort(key=lambda cset: (-len(cset), min(cset)))
            homeland = set(comps[0])
        else:
            homeland = set(my_land)

    # 2) 在本土连通域内优先取沿海省（港口或邻接海域省）
    ports_map = static_ports if static_ports is not None else load_static_ports()
    coastal = set()
    for q in homeland:
        if q in ports_map:
            coastal.add(q)
            continue
        for nb in adj.get(q, ()):
            if ptype.get(nb) == "sea":
                coastal.add(q)
                break
    return coastal if coastal else homeland


def build_theatres(
    me_tag,
    enemies,
    ctrl_map,
    adj,
    ptype,
    p2st,
    my_divs_by_prov,
    enemy_divs_by_prov,
    combats_list,
    snapshot_ring,
    *,
    ally_tags=None,
    enemy_filter=None,
    max_theatres=6,
):
    """按 `(enemy_tag, 陆地连通域)` 聚合活跃地面战区，精确统计我军归属、可见敌军、泡泡与 7 日进展。"""
    import doctrine

    me_u = str(me_tag).upper()
    en_list = sorted({str(t).upper() for t in (enemies or ()) if t})
    if enemy_filter:
        ef = str(enemy_filter).upper()
        en_list = [e for e in en_list if e == ef]
    en_set = {str(t).upper() for t in (enemies or ()) if t}

    my_land = {q for q, t in ctrl_map.items() if t == me_u and ptype.get(q) == "land"}
    ally_set = {
        str(t).upper()
        for t in (ally_tags or ())
        if t and str(t).upper() != me_u and str(t).upper() not in en_set
    }
    ally_land = {q for q, t in ctrl_map.items() if t in ally_set and ptype.get(q) == "land"}
    friendly_land = my_land | ally_land

    # 计算与我方直控领土陆地连通的盟友省（例如德国-斯洛伐克借道前线），排除跨洲无关盟友战线
    connected_friendly = set(my_land)
    if ally_land and my_land:
        dq_cf = deque(sorted(my_land))
        while dq_cf:
            cur = dq_cf.popleft()
            for nb in adj.get(cur, ()):
                if nb in ally_land and nb not in connected_friendly:
                    connected_friendly.add(nb)
                    dq_cf.append(nb)
    my_div_provs = {
        pid
        for pid, dv in (my_divs_by_prov or {}).items()
        if (len(dv) if isinstance(dv, (list, tuple, set)) else int(dv or 0)) > 0
    }

    # 1) 为每个交战敌国切分与我方（或可借道同阵营盟友）有陆地接触的连通域
    raw_theatres = []
    for e in en_list:
        e_land = {q for q, t in ctrl_map.items() if t == e and ptype.get(q) == "land"}
        if not e_land:
            continue
        comps = doctrine.components(e_land, adj)
        # 按面积降序固定编号，避免集合遍历顺序导致 theatre_id 抖动
        comps.sort(key=lambda c: (-len(c), min(c)))
        comp_idx = 0
        for comp in comps:
            enemy_front = set()
            our_front = set()
            direct_front = set()
            ally_front = set()
            for q in comp:
                for n in adj.get(q, ()):
                    if n in friendly_land:
                        enemy_front.add(q)
                        our_front.add(n)
                        if n in my_land:
                            direct_front.add(n)
                        else:
                            ally_front.add(n)
            if not our_front:
                continue
            # 纯盟友借道前线：要求与我方领土陆地连通，或我方在前沿 2 跳内有远征师，避免远洋盟友战线污染
            if not direct_front:
                linked = bool(ally_front & connected_friendly)
                if not linked and my_div_provs:
                    seen_2 = set(ally_front)
                    dq_2 = deque((p0, 0) for p0 in ally_front)
                    while dq_2:
                        p0, d0 = dq_2.popleft()
                        if p0 in my_div_provs:
                            linked = True
                            break
                        if d0 >= 2:
                            continue
                        for nb in adj.get(p0, ()):
                            if nb in friendly_land and nb not in seen_2:
                                seen_2.add(nb)
                                dq_2.append((nb, d0 + 1))
                if not linked:
                    continue
            comp_idx += 1
            raw_theatres.append({
                "theatre_id": "%s#%d" % (e, comp_idx),
                "enemy": e,
                "enemy_comp": comp,
                "enemy_front": enemy_front,
                "our_front": our_front,
                "direct_front": direct_front,
                "ally_front": ally_front,
            })

    if not raw_theatres:
        return []

    # 2) 我方师战区归属：多源 BFS（在 friendly_land 内最多 2 跳），每个我方师唯一归属到最近战区
    # 若某前沿省同时邻接多个敌国战区，按该省直接接触敌省数最多者优先，确保零重复计数
    prov_owner_tid = {}
    prov_dist = {}
    # 预先按 (前沿省数, theatre_id) 稳定排序，先处理直接前沿（距离 0）
    for pid in friendly_land:
        touching = []
        for rt in raw_theatres:
            if pid in rt["our_front"]:
                adj_cnt = sum(1 for n in adj.get(pid, ()) if n in rt["enemy_comp"])
                touching.append((adj_cnt, len(rt["our_front"]), rt["theatre_id"]))
        if touching:
            touching.sort(key=lambda x: (-x[0], -x[1], x[2]))
            prov_owner_tid[pid] = touching[0][2]
            prov_dist[pid] = 0

    # 距离 1..2 跳友方纵深省归属到最近的前沿战区
    q_bfs = deque(sorted(prov_owner_tid.keys()))
    while q_bfs:
        cur = q_bfs.popleft()
        d_cur = prov_dist[cur]
        if d_cur >= 2:
            continue
        tid = prov_owner_tid[cur]
        for nb in adj.get(cur, ()):
            if nb not in friendly_land:
                continue
            if nb not in prov_dist:
                prov_dist[nb] = d_cur + 1
                prov_owner_tid[nb] = tid
                q_bfs.append(nb)

    our_divs_total = {rt["theatre_id"]: 0 for rt in raw_theatres}
    our_divs_front = {rt["theatre_id"]: 0 for rt in raw_theatres}
    for pid, divs in (my_divs_by_prov or {}).items():
        cnt = len(divs) if isinstance(divs, (list, tuple, set)) else int(divs or 0)
        if cnt <= 0:
            continue
        tid = prov_owner_tid.get(pid)
        if tid:
            our_divs_total[tid] += cnt
            if prov_dist.get(pid) == 0:
                our_divs_front[tid] += cnt

    # 3) 组装每个战区的完整指标（兵力比、州名提示、泡泡统计、红泡告警、7 日进展）
    out = []
    for rt in raw_theatres:
        tid = rt["theatre_id"]
        e = rt["enemy"]
        comp = rt["enemy_comp"]
        our_front = rt["our_front"]
        enemy_front = rt["enemy_front"]

        # 敌方可见师数：落在该敌方连通域内的全部交战敌国师（含同盟远征军）
        enemy_vis = 0
        enemy_front_cnt = 0
        for q in comp:
            dv = enemy_divs_by_prov.get(q)
            if dv:
                n_q = len(dv) if isinstance(dv, (list, tuple, set)) else int(dv or 0)
                enemy_vis += n_q
                if q in enemy_front:
                    enemy_front_cnt += n_q

        # 区域州名提示（取前沿关联频次最高的 1~2 个州名）
        st_counter = Counter()
        for q in enemy_front | our_front:
            sid = p2st.get(q)
            if sid is not None:
                st_counter[sid] += 1
        top_sids = [sid for sid, _ in st_counter.most_common(2)]
        region_hint = [_state_name(sid) for sid in top_sids]

        # 战斗泡泡聚合（战斗省属于该敌方连通域或该战区我方前沿省）
        bubbles = {"green": 0, "yellow": 0, "red": 0, "init": 0}
        red_rows = []
        battle_scope = comp | our_front
        for cb in (combats_list or ()):
            cprov = cb.get("province")
            if cprov not in battle_scope:
                continue
            # 若敌方标签明确且不属于本战区或任何交战敌国，仍仅当省落在本战区时归入
            b = str(cb.get("bubble") or "init").lower()
            if b not in bubbles:
                b = "init"
            bubbles[b] += 1
            if b == "red":
                tr = cb.get("trend") or {}
                us_blk = cb.get("us") or cb.get("side_a") or {}
                th_blk = cb.get("them") or cb.get("side_b") or {}
                red_rows.append({
                    "province": cprov,
                    "state_name": _state_name(p2st.get(cprov)) if p2st.get(cprov) is not None else None,
                    "terrain": cb.get("terrain"),
                    "we_attack": cb.get("we_attack"),
                    "stop_attack_hint": bool(cb.get("stop_attack_hint")),
                    "org_edge": tr.get("org_edge") if tr.get("org_edge") is not None else cb.get("org_edge"),
                    "est_days_we_break": tr.get("est_days_we_break"),
                    "our_front": us_blk.get("front"),
                    "their_front": th_blk.get("front"),
                })
        red_rows.sort(
            key=lambda r: (
                0 if r.get("stop_attack_hint") else 1,
                float(r["org_edge"]) if r.get("org_edge") is not None else 99.0,
                float(r["est_days_we_break"]) if r.get("est_days_we_break") is not None else 999.0,
            )
        )

        # 7 日战线推进（限定在本战区邻域内，避免同敌国多连通域互串）
        scope_provs = set(comp) | set(our_front)
        for q in our_front:
            for nb in adj.get(q, ()):
                if nb in my_land:
                    scope_provs.add(nb)
        prog_7d = compute_progress_7d(snapshot_ring, e, scope_provs)

        our_n = our_divs_total[tid]
        if enemy_vis > 0:
            ratio = round(our_n / float(enemy_vis), 2)
        else:
            ratio = None if our_n == 0 else float(our_n)

        ally_front = rt.get("ally_front") or set()
        direct_front = rt.get("direct_front") or set()
        out.append({
            "theatre_id": tid,
            "enemy": e,
            "region_hint": region_hint,
            "front_provinces": len(our_front),
            "via_ally": bool(ally_front and not direct_front),
            "via_ally_provinces": len(ally_front),
            "our_divs": our_n,
            "our_front_divs": our_divs_front[tid],
            "enemy_divs_visible": enemy_vis,
            "enemy_front_divs": enemy_front_cnt,
            "force_ratio": ratio,
            "bubbles": bubbles,
            "active_combats": sum(bubbles.values()),
            "red_alerts": red_rows[:3],
            "progress_7d": prog_7d,
            "_our_front_provs": our_front,
            "_enemy_comp": comp,
            "_enemy_front_provs": enemy_front,
            "_enemies_all": en_set,
        })

    # 优先级排序：活跃战斗数 > 双方投入总师数 > 前线省数
    out.sort(
        key=lambda r: (
            -int(r["active_combats"]),
            -(int(r["our_divs"]) + int(r["enemy_divs_visible"])),
            -int(r["front_provinces"]),
            r["theatre_id"],
        )
    )
    limit = max(1, int(max_theatres or 6))
    return out[:limit]


# ------------------------------------------------------------------ 补给瓶颈诊断
def _fast_our_supply_load(g, tag, my_div_ptrs=None):
    """快速纯只读收集我方每省师数、断补天数与补给率。

    优先走 `fastmem.read_divisions_batch` + `fastmem.read_batch(A_SUPPLY_RATIO)`（毫秒级）；
    离线测试桩或缺少真实 `g.p` 时无缝回落 `staff_supply.load(g, tag)`。
    """
    import staff_supply as _ss

    # 若测试对 staff_supply.load 做了 monkeypatch，或没有真实内存对象，直接调用 staff_supply.load
    if getattr(_ss.load, "__module__", "") != "staff_supply":
        return _ss.load(g, tag)

    p = getattr(g, "p", None)
    if p is None or not hasattr(p, "u64"):
        return _ss.load(g, tag)

    try:
        import doctrine as _doc
        import fastmem as _fm
        from game import CO_ARMIES, _arr

        if my_div_ptrs is None:
            c = g._c(tag) if hasattr(g, "_c") else g.player()
            my_div_ptrs = list(_arr(p, c.ptr, CO_ARMIES) or ())
        if not my_div_ptrs:
            return {}

        rows = _fm.read_divisions_batch(
            p,
            my_div_ptrs,
            off_prov_ptr=_doc.CARMY_PROVINCE,
            off_prov_id=_doc.PROV_ID,
            off_oos=_doc.A_OOS,
        )
        if rows is None or not any(r is not None for r in rows):
            return _ss.load(g, tag)

        valid = [(r["ptr"], r["prov"], int(r.get("oos") or 0)) for r in rows if r and r.get("prov") is not None]
        if not valid:
            return {}

        sup_raws = _fm.read_batch(p, [(int(d) + _doc.A_SUPPLY_RATIO, 8) for d, _, _ in valid])
        by = {}
        for idx, (d, prov, oos_v) in enumerate(valid):
            oos_clean = max(0, oos_v) if (0 <= oos_v <= 3650) else 0
            raw_pct = None
            if sup_raws is not None and idx < len(sup_raws) and sup_raws[idx] and len(sup_raws[idx]) >= 8:
                raw_pct = struct.unpack("<q", sup_raws[idx][:8])[0] / 1e5
            else:
                try:
                    raw_pct = p.i64(int(d) + _doc.A_SUPPLY_RATIO) / 1e5
                except Exception:
                    raw_pct = None
            norm, _pct = _doc._clamp_supply_ratio(raw_pct)
            rec = by.setdefault(prov, {"prov": prov, "n": 0, "pcts": [], "oos": [], "oos_divs": 0})
            rec["n"] += 1
            rec["pcts"].append(norm)
            rec["oos"].append(oos_clean)
            if oos_clean > 0 or norm < 0.50:
                rec["oos_divs"] += 1

        for rec in by.values():
            pcts = rec.pop("pcts")
            oos_list = rec.pop("oos")
            rec["pct"] = round(sum(pcts) / len(pcts), 3) if pcts else None
            rec["pct_min"] = round(min(pcts), 3) if pcts else None
            rec["oos_days"] = round(sum(oos_list) / len(oos_list), 1) if oos_list else 0.0
            rec["max_oos_days"] = max(oos_list) if oos_list else 0
        return by
    except Exception:
        try:
            return _ss.load(g, tag)
        except Exception:
            return {}


def diagnose_supply_bottlenecks(
    g,
    me_tag,
    ctrl_map,
    p2st,
    adj,
    *,
    load_by_prov=None,
    hubs_set=None,
    rails_map=None,
    hdist_map=None,
    reachable_provs=None,
    limit=5,
):
    """按州归并断补危机（Top 5），给出精确归因与具体可执行修复建议。"""
    import staff_supply as _ss

    if load_by_prov is None:
        load_by_prov = _fast_our_supply_load(g, me_tag)
    if not load_by_prov:
        return []

    hubs_ = hubs_set if hubs_set is not None else _ss.hubs()
    rails = rails_map if rails_map is not None else _ss.rail_levels()
    if hdist_map is not None:
        hdist = hdist_map
    else:
        try:
            hdist = _ss.hub_distance()
        except Exception:
            hdist = {}
    if reachable_provs is None:
        try:
            reachable_provs = _ss.land_reachable(g, me_tag, ctrl=ctrl_map)
        except Exception:
            reachable_provs = None

    me_u = str(me_tag).upper()
    by_state = {}
    healthy_states = []  # (divs_now, state_id) 用于推荐安全撤师州

    for prov, row in load_by_prov.items():
        n = int(row.get("n") or 0)
        if n <= 0:
            continue
        sid = p2st.get(prov)
        if sid is None:
            continue
        max_oos = int(row.get("max_oos_days") if row.get("max_oos_days") is not None else round(float(row.get("oos_days") or 0.0)))
        pct = row.get("pct")
        pct_min = row.get("pct_min") if row.get("pct_min") is not None else pct
        if "oos_divs" in row:
            oos_n = int(row["oos_divs"])
        else:
            is_bad = (max_oos > 0) or (pct_min is not None and float(pct_min) < 0.50)
            oos_n = n if is_bad else 0

        st = by_state.setdefault(sid, {
            "state_id": sid,
            "provs": [],
            "total_divs": 0,
            "oos_divs": 0,
            "max_oos_days": 0,
            "min_pct": 9.0,
            "any_reachable": False,
            "min_hub_dist": 99,
            "rail_levels": [],
            "has_hub": False,
        })
        st["provs"].append(prov)
        st["total_divs"] += n
        st["oos_divs"] += oos_n
        if max_oos > st["max_oos_days"]:
            st["max_oos_days"] = max_oos
        if pct_min is not None and float(pct_min) < st["min_pct"]:
            st["min_pct"] = float(pct_min)
        if reachable_provs is None or prov in reachable_provs:
            st["any_reachable"] = True
        d_h = int(hdist.get(prov, 99))
        if d_h < st["min_hub_dist"]:
            st["min_hub_dist"] = d_h
        if prov in hubs_:
            st["has_hub"] = True
        st["rail_levels"].append(int(rails.get(prov, 0)))

    # 寻找未断补且在本土连通的可用安全撤师后方州
    our_states_all = Counter()
    for q, t in (ctrl_map or {}).items():
        if t == me_u and (reachable_provs is None or q in reachable_provs):
            sid = p2st.get(q)
            if sid is not None:
                our_states_all[sid] += 1

    for sid in our_states_all:
        st_rec = by_state.get(sid)
        if st_rec is None:
            healthy_states.append((0, sid))
        elif st_rec["oos_divs"] == 0 and st_rec["total_divs"] <= 12:
            healthy_states.append((st_rec["total_divs"], sid))
    healthy_states.sort()
    safe_sid = healthy_states[0][1] if healthy_states else None
    safe_name = _state_name(safe_sid) if safe_sid is not None else None

    bottlenecks = []
    for sid, st in by_state.items():
        # 仅保留真正存在断补/低补给风险的州
        if st["oos_divs"] <= 0 and st["max_oos_days"] <= 0 and st["min_pct"] >= 0.50:
            continue
        rail_vals = st["rail_levels"]
        rail_nz = [v for v in rail_vals if v > 0]
        rail_min = min(rail_nz) if rail_nz else 0
        rail_max = max(rail_vals) if rail_vals else 0
        # 归因逻辑（按 HOI4 NSupply 因果链优先级判定）
        if reachable_provs is not None and not st["any_reachable"]:
            cause = "hub_cut"
            suggested = (
                "州%d(%s) 与本土补给网断开，需打通陆路走廊或确保制海权与运输船护航"
                % (sid, _state_name(sid))
            )
        elif (not st["has_hub"]) and st["min_hub_dist"] >= 4:
            cause = "no_nearby_hub"
            if safe_sid and safe_sid != sid:
                suggested = (
                    "距补给枢纽 %d 格：减少该州驻军至州%d(%s)，或 add_construction(state=%d, building='supply_node')"
                    % (st["min_hub_dist"], safe_sid, safe_name, sid)
                )
            else:
                suggested = "距补给枢纽 %d 格：建议 add_construction(state=%d, building='supply_node') 或抽走多余师" % (
                    st["min_hub_dist"], sid
                )
        elif rail_max <= 1:
            cause = "low_rail_level"
            if safe_sid and safe_sid != sid:
                suggested = (
                    "该州铁路最高仅 Lv%d（工具链暂不支持自动建铁路）：建议优先改走相邻 Lv2+ 铁路走廊、"
                    "使用 add_construction(state=%d, building='supply_node')，或将多余师暂撤至安全州%d(%s)"
                    % (rail_max, sid, safe_sid, safe_name)
                )
            else:
                suggested = (
                    "该州铁路最高仅 Lv%d（工具链暂不支持自动建铁路）：建议改走相邻 Lv2+ 铁路走廊、"
                    "建 supply_node 或抽调多余驻军" % rail_max
                )
        else:
            cause = "overstacked"
            if safe_sid and safe_sid != sid:
                suggested = (
                    "州内堆师过多(%d 师)：建议将多余师撤往安全州%d(%s) 作预备队"
                    % (st["total_divs"], safe_sid, safe_name)
                )
            else:
                suggested = "州内堆师过多(%d 师)：建议抽调多余师回后方预备队" % st["total_divs"]

        bottlenecks.append({
            "state_id": sid,
            "state_name": _state_name(sid),
            "oos_divs": st["oos_divs"],
            "total_divs": st["total_divs"],
            "max_oos_days": st["max_oos_days"],
            "min_supply_pct": round(st["min_pct"], 2) if st["min_pct"] <= 2.0 else None,
            "cause": cause,
            "rail_min_level": rail_min,
            "rail_max_level": rail_max,
            "min_hub_dist": st["min_hub_dist"] if st["min_hub_dist"] < 99 else None,
            "suggested_action": suggested,
        })

    bottlenecks.sort(
        key=lambda r: (
            -int(r["oos_divs"]),
            -int(r["max_oos_days"]),
            float(r["min_supply_pct"]) if r.get("min_supply_pct") is not None else 1.0,
            r["state_id"],
        )
    )
    return bottlenecks[:max(1, int(limit or 5))]


# ------------------------------------------------------------------ 空军战区摘要
def _classify_plane_role(wtype):
    wt = str(wtype or "").lower()
    if any(k in wt for k in _TRANSPORT_KEYS):
        return "transport"
    if any(k in wt for k in _FIGHTER_KEYS):
        return "fighter"
    if any(k in wt for k in _CAS_KEYS):
        return "cas"
    return "other"


def summarize_air_theatres(
    g,
    me_tag,
    theatres,
    *,
    regions_data=None,
    airbases=None,
    wings=None,
    p2st=None,
    ctrl_map=None,
    enemies=None,
    major_enemies=None,
    homeland_anchors=None,
    centroids=None,
):
    """汇总各活跃战区对应战略空域的掩护/机场容量与后方闲置联队。

    P2 升级：
    1. 联队归属优先读取其任务目标空域 `target_region`（CAirWing+0xC0 -> CStrategicRegion+0x58），
       仅未指派空域时才回落驻地机场所在空域，消除跨空域起飞误报 `no_cover_alert`；
    2. 隔海交战无陆地前线时，基于本土海岸锚点向近海主要敌国空域（≤1200km）及活跃海空战区生成
       `front_regions`，并推荐近海本土空闲容量最大的可转场前线机场州。
    """
    sr = regions_data if regions_data is not None else load_strategic_regions()
    prov_to_reg = sr.get("prov_to_region") or {}
    reg_meta = sr.get("regions") or {}

    # 1) 零注入快速读取空军基地与联队（优先走 O(states) 指针链 airbase_wings，避免全堆扫 RTTI）
    if wings is None or airbases is None:
        try:
            import airops_win as _aw
            if wings is None:
                abw = _aw.airbase_wings(g, me_tag) or {}
                w_list = []
                for ab in (abw.get("airbases") or ()):
                    w_list.extend(ab.get("wings") or ())
                if not w_list:
                    cw = _aw.country_wings(g, me_tag) or {}
                    w_list = list(cw.get("wings") or ())
                wings = w_list
            if airbases is None:
                airbases = list(_aw.all_airbases(g, me_tag, only_controlled=True) or ())
        except Exception:
            wings = wings or []
            airbases = airbases or []

    # 2) 建立每个活跃战区对应的主要陆地战略空域（每战区取前沿省命中最多前 2 个空域）
    active_region_theatres = {}  # rid -> set(theatre_id)
    for th in (theatres or ()):
        reg_cnt = Counter()
        for q in (th.get("_enemy_front_provs") or set()) | (th.get("_our_front_provs") or set()):
            rid = prov_to_reg.get(q)
            if rid is not None:
                rm = reg_meta.get(rid) or {}
                if not rm.get("is_naval"):
                    reg_cnt[rid] += 1
        for rid, _ in reg_cnt.most_common(2):
            active_region_theatres.setdefault(rid, set()).add(th["theatre_id"])

    # 2b) 隔海交战模式（无陆地接壤前线，但存在交战敌国）：基于近海主要敌国空域 + 我方已投入作战的海空域
    maritime_mode = False
    maritime_target_provs = []
    en_set = {str(e).upper() for e in (enemies or ()) if e}
    maj_set = {str(e).upper() for e in (major_enemies or ()) if e}
    if not active_region_theatres and en_set:
        maritime_mode = True
        focus_enemies = (en_set & maj_set) or en_set
        try:
            import mapdata
            cd = centroids if centroids is not None else mapdata.province_centroids()
            cents = (cd or {}).get("centroids") or {}
        except Exception:
            cd = None
            cents = {}

        # 采样本土海岸锚点用于近海测距
        sample_anchors = []
        if homeland_anchors and cents:
            axy = []
            for q in homeland_anchors:
                xy = cents.get(q) or cents.get(str(q))
                if xy:
                    axy.append((int(q), float(xy[0])))
            if axy:
                axy.sort(key=lambda it: it[1])
                step = max(1, len(axy) // 12)
                sample_anchors = [q for q, _ in axy[::step]]

        reg_scores = {}  # rid -> [is_major_hit, prov_hits, min_dist_km, enemy_tag]
        if ctrl_map and sample_anchors and cd is not None:
            import mapdata
            for q, owner in ctrl_map.items():
                if owner not in focus_enemies:
                    continue
                rid = prov_to_reg.get(q)
                if rid is None:
                    continue
                rm = reg_meta.get(rid) or {}
                if rm.get("is_naval"):
                    continue
                dists = [
                    mapdata.province_distance_km(sp, q, centroids_data=cd)
                    for sp in sample_anchors
                ]
                dists = [d for d in dists if d is not None]
                if not dists:
                    continue
                md = min(dists)
                if md <= 1200.0:
                    maritime_target_provs.append(int(q))
                    rec = reg_scores.get(rid)
                    is_m = 1 if owner in maj_set else 0
                    if rec is None:
                        reg_scores[rid] = [is_m, 1, md, owner]
                    else:
                        rec[0] = max(rec[0], is_m)
                        rec[1] += 1
                        if md < rec[2]:
                            rec[2] = md
                            rec[3] = owner

        ranked_m = sorted(
            reg_scores.items(),
            key=lambda kv: (-kv[1][0], kv[1][2] > 700.0, -kv[1][1], kv[1][2], kv[0]),
        )
        for rid, info in ranked_m[:2]:
            active_region_theatres.setdefault(rid, set()).add("MARITIME:%s" % info[3])

        # 同步纳入我方当前正执行作战任务（非空闲）的目标空域（如英吉利海峡/比荷卢防空）
        for w in (wings or ()):
            if int(w.get("mission") or 0) == 0 or int(w.get("planes") or 0) <= 0:
                continue
            trid = w.get("target_region")
            if isinstance(trid, int) and trid > 0 and trid in reg_meta and trid not in active_region_theatres:
                if len(active_region_theatres) < 4:
                    active_region_theatres.setdefault(trid, set()).add("MARITIME:ACTIVE")

    # 3) 将己方机场映射到战略空域
    ab_by_state = {}
    ab_region = {}
    for ab in (airbases or ()):
        sid = ab.get("state_id")
        if sid is None:
            continue
        ab_by_state[int(sid)] = ab
        prov = ab.get("province")
        if prov is None and ab.get("provinces"):
            prov = ab["provinces"][0]
        rid = prov_to_reg.get(int(prov)) if prov is not None else None
        if rid is None and p2st:
            # 兜底：从该州任意一省反查空域
            for q, st_q in p2st.items():
                if st_q == int(sid) and q in prov_to_reg:
                    rid = prov_to_reg[q]
                    break
        if rid is not None:
            ab_region[int(sid)] = rid

    # 4) 统计每个战略空域的联队与机场容量
    region_stats = {}
    for rid, tids in active_region_theatres.items():
        rm = reg_meta.get(rid) or {}
        region_stats[rid] = {
            "region_id": rid,
            "region_name": rm.get("name") or ("STRATEGICREGION_%d" % rid),
            "theatres": sorted(tids),
            "our_fighters": 0,
            "our_cas": 0,
            "our_other_planes": 0,
            "active_wings": 0,
            "total_wings": 0,
            "airbase_planes": 0,
            "airbase_capacity": 0,
            "airbase_states": [],
        }

    # 机场容量归属到对应活跃空域
    front_airbases = []
    for sid, ab in ab_by_state.items():
        rid = ab_region.get(sid)
        if rid in region_stats:
            rs = region_stats[rid]
            cap = int(ab.get("capacity") or (int(ab.get("level") or 0) * 200))
            cur_p = int(ab.get("current_planes") or 0)
            rs["airbase_planes"] += cur_p
            rs["airbase_capacity"] += cap
            rs["airbase_states"].append(sid)
            front_airbases.append((max(0, cap - cur_p), cap, sid, ab.get("state_name") or _state_name(sid)))

    # 联队归属（优先任务目标空域 target_region，未指派空域才回落驻地机场空域）
    idle_rear_by_state = {}
    idle_rear_wings_count = 0
    idle_rear_planes = 0

    for w in (wings or ()):
        planes = int(w.get("planes") or 0)
        if planes <= 0:
            continue
        role = _classify_plane_role(w.get("type"))
        mission = int(w.get("mission") or 0)
        sid = w.get("air_base_state")
        prov = w.get("air_base_province")
        base_rid = prov_to_reg.get(int(prov)) if prov is not None else None
        if base_rid is None and sid is not None:
            base_rid = ab_region.get(int(sid))
        target_rid = w.get("target_region")
        eff_rid = int(target_rid) if isinstance(target_rid, int) and target_rid > 0 else base_rid

        if eff_rid in region_stats:
            rs = region_stats[eff_rid]
            rs["total_wings"] += 1
            if mission != 0:
                rs["active_wings"] += 1
            if role == "fighter":
                rs["our_fighters"] += planes
            elif role == "cas":
                rs["our_cas"] += planes
            else:
                rs["our_other_planes"] += planes
        else:
            # 停在非交战后方且未挂任务（mission == 0）的作战联队（跳过纯运输机以免误建议转场作战）
            if mission == 0 and role != "transport":
                idle_rear_wings_count += 1
                idle_rear_planes += planes
                st_key = int(sid) if sid is not None else -1
                entry = idle_rear_by_state.setdefault(st_key, {
                    "state_id": sid,
                    "state_name": _state_name(sid) if sid is not None else "?",
                    "wing_count": 0,
                    "planes": 0,
                    "types": Counter(),
                })
                entry["wing_count"] += 1
                entry["planes"] += planes
                entry["types"][str(w.get("type") or role)] += 1

    front_regions = []
    for rid, rs in sorted(region_stats.items(), key=lambda kv: (kv[1]["our_fighters"], kv[0])):
        cap = rs["airbase_capacity"]
        util = round(100.0 * rs["airbase_planes"] / cap, 1) if cap > 0 else None
        no_cover = (rs["our_fighters"] == 0) or (rs["active_wings"] == 0)
        front_regions.append({
            "region_id": rs["region_id"],
            "region_name": rs["region_name"],
            "theatres": rs["theatres"],
            "our_fighters": rs["our_fighters"],
            "our_cas": rs["our_cas"],
            "active_wings": rs["active_wings"],
            "total_wings": rs["total_wings"],
            "airbase_planes": rs["airbase_planes"],
            "airbase_capacity": cap,
            "airbase_utilization_pct": util,
            "no_cover_alert": no_cover,
        })

    # 推荐空余容量最多的前线机场州，直接供 air_transfer 使用；
    # 隔海交战且活跃空域（如南英格兰/海峡）内无己方机场时，从我方近海前沿机场选距目标最近且有余量者
    front_airbases.sort(key=lambda x: (-x[0], -x[1], x[2]))
    if not front_airbases and maritime_mode and ab_by_state:
        cand_coastal_ab = []
        ref_provs = maritime_target_provs[:12]
        try:
            import mapdata
            cd_m = centroids if centroids is not None else mapdata.province_centroids()
        except Exception:
            cd_m = None
        for sid, ab in ab_by_state.items():
            cap = int(ab.get("capacity") or (int(ab.get("level") or 0) * 200))
            cur_p = int(ab.get("current_planes") or 0)
            free_c = max(0, cap - cur_p)
            if free_c <= 0 or cap <= 0:
                continue
            ab_prov = ab.get("province")
            if ab_prov is None and ab.get("provinces"):
                ab_prov = ab["provinces"][0]
            min_d = 9999.0
            if ab_prov is not None and ref_provs and cd_m is not None:
                try:
                    import mapdata
                    ds = [mapdata.province_distance_km(int(ab_prov), rp, centroids_data=cd_m) for rp in ref_provs]
                    ds = [d for d in ds if d is not None]
                    if ds:
                        min_d = min(ds)
                except Exception:
                    pass
            elif homeland_anchors and ab_prov in homeland_anchors:
                min_d = 500.0
            # 仅选本土附近（≤1000km）的前沿机场，避免把飞机推荐转到海外殖民地
            if min_d <= 1000.0:
                cand_coastal_ab.append((min_d > 500.0, -free_c, min_d, sid, ab.get("state_name") or _state_name(sid)))
        if cand_coastal_ab:
            cand_coastal_ab.sort()
            front_airbases.append((0, 0, cand_coastal_ab[0][3], cand_coastal_ab[0][4]))

    suggested_sid = front_airbases[0][2] if front_airbases else None
    suggested_sname = front_airbases[0][3] if front_airbases else None

    idle_states = []
    for item in sorted(idle_rear_by_state.values(), key=lambda x: (-x["planes"], x["state_id"] or 0))[:5]:
        idle_states.append({
            "state_id": item["state_id"],
            "state_name": item["state_name"],
            "wing_count": item["wing_count"],
            "planes": item["planes"],
            "types": dict(item["types"]),
        })

    return {
        "front_regions": front_regions,
        "idle_rear_wings": {
            "count": idle_rear_wings_count,
            "total_planes": idle_rear_planes,
            "by_state": idle_states,
            "suggested_target_state": suggested_sid,
            "suggested_target_state_name": suggested_sname,
        },
    }


# ------------------------------------------------------------------ 战机雷达：包围切口 + 无防港口
def find_undefended_ports(
    enemies,
    ctrl_map,
    enemy_divs_by_prov,
    our_front_provs,
    *,
    major_enemies=None,
    static_ports=None,
    centroids=None,
    limit=3,
):
    """枚举交战敌国当前 0 师驻防的沿海港口（按近海分桶 -> Major 敌国优先 -> 港口等级降序 -> 距离升序）。"""
    ports = static_ports if static_ports is not None else load_static_ports()
    if not ports or not enemies:
        return []
    en_set = {str(e).upper() for e in enemies if e}
    maj_set = {str(e).upper() for e in (major_enemies or ()) if e}

    dist_fn = None
    if our_front_provs:
        try:
            import mapdata
            cd = centroids if centroids is not None else mapdata.province_centroids()
            cents = (cd or {}).get("centroids") or {}
            if cents:
                # 按经度均匀采样最多 16 个我方前沿/本土海岸锚点，避免单点抽样产生跨洲距离偏差
                anchors_xy = []
                for q in our_front_provs:
                    xy = cents.get(q) or cents.get(str(q))
                    if xy:
                        anchors_xy.append((q, float(xy[0])))
                if anchors_xy:
                    anchors_xy.sort(key=lambda it: it[1])
                    step = max(1, len(anchors_xy) // 16)
                    sample_provs = [q for q, _ in anchors_xy[::step]]
                    if anchors_xy[-1][0] not in sample_provs:
                        sample_provs.append(anchors_xy[-1][0])

                    def _min_dist(q):
                        vals = [
                            mapdata.province_distance_km(sp, q, centroids_data=cd)
                            for sp in sample_provs
                        ]
                        vals = [v for v in vals if v is not None]
                        return min(vals) if vals else None

                    dist_fn = _min_dist
        except Exception:
            dist_fn = None

    cands = []
    for pid, pinfo in ports.items():
        owner = ctrl_map.get(pid)
        if owner not in en_set:
            continue
        divs = enemy_divs_by_prov.get(pid)
        div_cnt = len(divs) if isinstance(divs, (list, tuple, set)) else int(divs or 0)
        if div_cnt > 0:
            continue
        dist_km = dist_fn(pid) if dist_fn else None
        sid = pinfo.get("state_id")
        cands.append({
            "enemy": owner,
            "is_major": bool(owner in maj_set),
            "province": int(pid),
            "state_id": sid,
            "state_name": _state_name(sid) if sid is not None else None,
            "naval_base_level": int(pinfo.get("naval_base") or 1),
            "distance_km": dist_km,
        })

    def _port_rank(r):
        d = r.get("distance_km")
        if d is None:
            bucket, d_val = 1, 99999.0
        else:
            d_val = float(d)
            bucket = 0 if d_val <= 1200.0 else (1 if d_val <= 2800.0 else 2)
        maj_prio = 0 if r.get("is_major") else 1
        # 近海/中海优先大港；超远洋(>2800km)优先距离较近者，避免太平洋港口压过地中海/红海港口
        if bucket >= 2:
            return (bucket, maj_prio, d_val, -int(r["naval_base_level"]), r["province"])
        return (bucket, maj_prio, -int(r["naval_base_level"]), d_val, r["province"])

    cands.sort(key=_port_rank)
    return cands[:max(1, int(limit or 3))]


def _worst_terrain(tiles, terrain_map):
    best_t = "plains"
    best_rank = -1
    for q in tiles:
        tn = terrain_map.get(q, "plains")
        rk = _TERRAIN_PENALTY_RANK.get(tn, 0)
        if rk > best_rank:
            best_rank = rk
            best_t = tn
    return best_t


def find_encirclement_opportunities(
    theatre_obj,
    theatres_meta,
    p2st,
    *,
    min_trapped=2,
    max_results=3,
    time_budget_ms=120,
):
    """调用修好偏移的 `doctrine.find_cuts()` 搜索最多 3 条高价值包围切口（受总时间闸硬控）。"""
    import doctrine

    if theatre_obj is None or not getattr(theatre_obj, "enemy_land", None):
        return []
    already_pocketed = {
        d for pk in doctrine.find_pockets(theatre_obj) for d in pk.get("divisions", ())
    }
    raw_cuts = doctrine.find_cuts(
        theatre_obj,
        already_pocketed,
        max_results=max_results,
        min_trapped=min_trapped,
        max_tiles=doctrine.FIND_CUT_MAX_TILES,
        max_candidates=doctrine.FIND_CUT_MAX_CANDIDATES,
        depth=3,
        time_budget_ms=time_budget_ms,
    )
    out = []
    for item in raw_cuts:
        tiles = sorted(int(q) for q in item["tiles"])
        if not tiles:
            continue
        # 归属敌国（按切口省控制器投票）
        en_cnt = Counter(theatre_obj.controllers.get(q) for q in tiles if theatre_obj.controllers.get(q))
        enemy = en_cnt.most_common(1)[0][0] if en_cnt else (
            theatres_meta[0]["enemy"] if theatres_meta else "?"
        )
        st_names = []
        seen_st = set()
        for q in tiles:
            sid = p2st.get(q)
            if sid is not None and sid not in seen_st:
                seen_st.add(sid)
                st_names.append(_state_name(sid))
        out.append({
            "enemy": enemy,
            "tiles": tiles,
            "state_names": st_names,
            "traps_enemy_divs": int(item["trapped"]),
            "defenders_on_cut": int(item["cost"]),
            "worst_terrain": _worst_terrain(tiles, theatre_obj.terrain),
        })
    return out[:max_results]


# ------------------------------------------------------------------ 统一对外纯只读入口
def inspect_front_topology(
    g,
    *,
    tag=None,
    enemy_tag=None,
    include_cuts=True,
    include_ports=True,
    max_theatres=6,
    cut_time_budget_ms=120,
):
    """纯只读全量战区态势详查（供 `hoi4_inspect(topic="front_topology")` 调用）。"""
    from api import enter_read_scope
    import combat
    import doctrine
    import mapdata

    t0 = time.perf_counter()
    timings = {}

    with enter_read_scope(g):
        me = str(tag or g.player_tag()).upper()
        enemies = [str(e).upper() for e in (combat.enemy_tags(g, me) or ()) if e]
        if enemy_tag:
            ef = str(enemy_tag).upper()
            target_enemies = [e for e in enemies if e == ef]
        else:
            target_enemies = list(enemies)

        d_raw = combat._current_date_raw(g)
        pid = getattr(getattr(g, "p", None), "pid", None)

        if not target_enemies:
            return {
                "ok": True,
                "tag": me,
                "at_war": bool(enemies),
                "enemies": enemies,
                "theatres": [],
                "supply_bottlenecks": [],
                "air_theatre_summary": {
                    "front_regions": [],
                    "idle_rear_wings": {
                        "count": 0,
                        "total_planes": 0,
                        "by_state": [],
                        "suggested_target_state": None,
                        "suggested_target_state_name": None,
                    },
                },
                "opportunities": {"encirclement_cuts": [], "undefended_ports": []},
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }

        # 1) 单次读取静态地图、控制图与敌我师分布
        _t = time.perf_counter()
        ctrl_map = mapdata.province_controller_map(g) or {}
        adj = mapdata.build_adjacency()
        _, ptype = mapdata.load_definitions()
        terrain = mapdata.load_terrain()
        rivers = mapdata.build_rivers()
        st2p, p2st = mapdata.load_state_provinces()
        timings["map_ctrl"] = round((time.perf_counter() - _t) * 1000.0, 2)

        _t = time.perf_counter()
        th_obj = doctrine.Theatre(
            g,
            target_enemies,
            controllers=ctrl_map,
            adj=adj,
            ptype=ptype,
            terrain=terrain,
            rivers=rivers,
            st2p=st2p,
        )
        timings["theatre_read"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 2) 记录 14 天控制省快照环
        ring = record_control_snapshot(pid, me, d_raw, ctrl_map, target_enemies)

        # 3) 活跃战斗与跨帧泡泡趋势
        _t = time.perf_counter()
        try:
            combats_list = combat.combats(g, only_mine=True, me=me) or []
        except Exception:
            combats_list = []
        timings["combats"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 4) 切分多连通域战区（纳入可借道同阵营盟友前沿）
        _t = time.perf_counter()
        ally_tags = _read_faction_allies(g, me, enemies=enemies)
        major_tags = _read_major_tags(g)
        major_enemies = {e for e in target_enemies if e in major_tags}
        theatres_raw = build_theatres(
            me,
            target_enemies,
            ctrl_map,
            adj,
            ptype,
            p2st,
            th_obj.my_divs,
            th_obj.enemy_divs,
            combats_list,
            ring,
            ally_tags=ally_tags,
            enemy_filter=enemy_tag,
            max_theatres=max_theatres,
        )
        timings["build_theatres"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 5) 补给瓶颈诊断（复用我方已读师指针列表，毫秒级）
        _t = time.perf_counter()
        my_ptrs_flat = [d for lst in th_obj.my_divs.values() for d in lst]
        our_load = _fast_our_supply_load(g, me, my_div_ptrs=my_ptrs_flat)
        bottlenecks = diagnose_supply_bottlenecks(
            g,
            me,
            ctrl_map,
            p2st,
            adj,
            load_by_prov=our_load,
            limit=5,
        )
        timings["supply"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 预计算无陆地前线时的本土海岸锚点（同时供空军隔海摘要与空防港口测距复用）
        all_our_front = set()
        for rt in theatres_raw:
            all_our_front |= rt.get("_our_front_provs") or set()
        homeland_anchors = (
            _capital_homeland_anchors(g, me, ctrl_map, adj, ptype, st2p)
            if not all_our_front
            else set()
        )

        # 6) 战区空军摘要
        _t = time.perf_counter()
        air_summary = summarize_air_theatres(
            g,
            me,
            theatres_raw,
            p2st=p2st,
            ctrl_map=ctrl_map,
            enemies=target_enemies,
            major_enemies=major_enemies,
            homeland_anchors=homeland_anchors,
        )
        timings["air"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 7) 战机雷达：包围切口 + 空防港口
        _t = time.perf_counter()
        cuts = (
            find_encirclement_opportunities(
                th_obj,
                theatres_raw,
                p2st,
                min_trapped=2,
                max_results=3,
                time_budget_ms=cut_time_budget_ms,
            )
            if include_cuts
            else []
        )
        timings["cuts"] = round((time.perf_counter() - _t) * 1000.0, 2)

        _t = time.perf_counter()
        port_anchors = all_our_front or homeland_anchors or set(th_obj.my_divs.keys())
        ports = (
            find_undefended_ports(
                target_enemies,
                ctrl_map,
                th_obj.enemy_divs,
                port_anchors,
                major_enemies=major_enemies,
                limit=3,
            )
            if include_ports
            else []
        )
        timings["ports"] = round((time.perf_counter() - _t) * 1000.0, 2)

        # 剥离内部临时集合键，保持 JSON 输出整洁
        clean_theatres = [
            {k: v for k, v in rt.items() if not k.startswith("_")}
            for rt in theatres_raw
        ]

        return {
            "ok": True,
            "tag": me,
            "at_war": True,
            "enemies": target_enemies,
            "theatres": clean_theatres,
            "supply_bottlenecks": bottlenecks,
            "air_theatre_summary": air_summary,
            "opportunities": {
                "encirclement_cuts": cuts,
                "undefended_ports": ports,
            },
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "timings_ms": timings,
        }


def build_brief_front_summary(g, *, tag=None, enemies=None):
    """为 `hoi4_turn_brief` 构造战时紧凑战区摘要（和平期返回 None，0 成本 0 token）。"""
    if enemies is not None and not enemies:
        return None
    topo = inspect_front_topology(
        g,
        tag=tag,
        include_cuts=True,
        include_ports=False,
        max_theatres=4,
        cut_time_budget_ms=80,
    )
    if not topo.get("at_war"):
        return None

    top_cut = None
    for c in (topo.get("opportunities") or {}).get("encirclement_cuts") or ():
        if int(c.get("traps_enemy_divs") or 0) >= 3:
            top_cut = c
            break

    top_bot = (topo.get("supply_bottlenecks") or [None])[0]
    idle_air = (topo.get("air_theatre_summary") or {}).get("idle_rear_wings") or {}
    if int(idle_air.get("count") or 0) <= 0:
        idle_air = None

    return {
        "theatres": topo.get("theatres") or [],
        "top_supply_bottleneck": top_bot,
        "idle_rear_wings": idle_air,
        "top_encirclement_cut": top_cut,
    }


def format_brief_section(front_summary, *, max_tokens=BRIEF_FRONT_MAX_TOKENS):
    """将战时 `front_summary` 渲染为紧凑 Markdown 行列表，硬控 <= 150 tokens。"""
    if not isinstance(front_summary, dict):
        return []
    theatres = front_summary.get("theatres") or []
    top_bot = front_summary.get("top_supply_bottleneck")
    idle_air = front_summary.get("idle_rear_wings")
    top_cut = front_summary.get("top_encirclement_cut")
    if not theatres and not top_bot and not idle_air and not top_cut:
        return []

    header = "## 战区态势 (Front)"
    footer = "- 详查: `hoi4_inspect(topic='front_topology')`"

    # 逐战区 1 行
    th_lines = []
    for th in theatres[:4]:
        hint = "/".join((th.get("region_hint") or [])[:1])
        hint_s = ("(%s)" % hint) if hint else ""
        ratio = th.get("force_ratio")
        ratio_s = ("%.2fx" % ratio) if isinstance(ratio, (int, float)) else "-"
        bb = th.get("bubbles") or {}
        bb_s = "G%d/Y%d/R%d" % (bb.get("green", 0), bb.get("yellow", 0), bb.get("red", 0))
        if bb.get("init"):
            bb_s += "/I%d" % bb["init"]
        p7 = th.get("progress_7d") or {}
        net = int(p7.get("net") or 0)
        p7_s = "7d:%+d" % net if p7.get("window_days") else "7d:init"
        line = "- %s%s: %d省 我%dv敌%d(%s) 泡%s %s" % (
            th.get("theatre_id"),
            hint_s,
            int(th.get("front_provinces") or 0),
            int(th.get("our_divs") or 0),
            int(th.get("enemy_divs_visible") or 0),
            ratio_s,
            bb_s,
            p7_s,
        )
        if th.get("red_alerts"):
            r0 = th["red_alerts"][0]
            if r0.get("stop_attack_hint"):
                line += " [红泡停攻:省%s]" % r0.get("province")
        th_lines.append(line)

    extra_lines = []
    if isinstance(top_bot, dict):
        extra_lines.append(
            "- 补给瓶颈: 州%s(%s) 断补%d师(%dd,%s,铁Lv%s)"
            % (
                top_bot.get("state_id"),
                top_bot.get("state_name") or "?",
                int(top_bot.get("oos_divs") or 0),
                int(top_bot.get("max_oos_days") or 0),
                top_bot.get("cause") or "?",
                top_bot.get("rail_min_level"),
            )
        )
    if isinstance(idle_air, dict) and int(idle_air.get("count") or 0) > 0:
        tgt_s = (
            "->州%s" % idle_air["suggested_target_state"]
            if idle_air.get("suggested_target_state") is not None
            else ""
        )
        extra_lines.append(
            "- 闲置空军: 后方%d队(%d架)%s"
            % (int(idle_air["count"]), int(idle_air.get("total_planes") or 0), tgt_s)
        )
    if isinstance(top_cut, dict) and int(top_cut.get("traps_enemy_divs") or 0) >= 3:
        tiles_s = ",".join(str(x) for x in (top_cut.get("tiles") or [])[:3])
        extra_lines.append(
            "- 包围切口: %s 省[%s] 围%d师(守%d,%s)"
            % (
                top_cut.get("enemy") or "?",
                tiles_s,
                int(top_cut.get("traps_enemy_divs") or 0),
                int(top_cut.get("defenders_on_cut") or 0),
                top_cut.get("worst_terrain") or "?",
            )
        )

    # 按预算组装，确保严格 <= max_tokens（150 tokens）
    out = [header]
    body_cands = th_lines + extra_lines
    base_cost = _estimate_tokens(header + "\n" + footer)
    cur_cost = base_cost
    for ln in body_cands:
        add_cost = _estimate_tokens("\n" + ln)
        if cur_cost + add_cost <= max_tokens:
            out.append(ln)
            cur_cost += add_cost
    out.append(footer)

    # 最终二次校验：如极端情况下超标，按末尾优先裁剪直至严格满足预算
    while len(out) > 2 and _estimate_tokens("\n".join(out)) > max_tokens:
        out.pop(-2)
    return out
