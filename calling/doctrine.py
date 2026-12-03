"""Tactical doctrine: HOI4's micro rules, taken from the GAME'S OWN NUMBERS.

Every coefficient here comes out of the shipped files, not a wiki:
  common/terrain/00_terrain.txt   terrain attack penalties and combat widths
  common/defines/00_defines.lua   stacking, rivers, forts, dig-in, encirclement, supply

The questions the engine answers, in order:
  1. Which enemy units are ALREADY pocketed (cut off from supply)?
  2. Which tiles, if taken, would close a new pocket? (a graph cut)
  3. How many divisions should go at a target? (stacking penalty + combat width)
  4. Is this attack actually winnable? (terrain + river + dig-in + encirclement)
  5. If this division leaves, does a hole open in my line?

None of it is a judgement call; every answer is a number.
"""
from itertools import combinations
import struct
import time

import mapdata
import offsets as O
import session_state as _SS

# ---------------------------------------------------------------- game constants
# common/terrain/00_terrain.txt (1.19.2), attack: penalty applied to the attacker,
# width: base combat width on that terrain, support_width: how much each EXTRA
# attack direction widens the battle.
TERRAIN = {
    "plains":   {"attack":  0.00, "width": 70, "support_width": 35, "move": 1.00},
    "desert":   {"attack":  0.00, "width": 70, "support_width": 35, "move": 1.05},
    "forest":   {"attack": -0.15, "width": 60, "support_width": 30, "move": 1.50},
    "hills":    {"attack": -0.25, "width": 70, "support_width": 35, "move": 1.50},
    "urban":    {"attack": -0.30, "width": 80, "support_width": 40, "move": 1.20},
    "jungle":   {"attack": -0.30, "width": 60, "support_width": 30, "move": 1.50},
    "marsh":    {"attack": -0.40, "width": 50, "support_width": 25, "move": 2.00},
    "mountain": {"attack": -0.50, "width": 50, "support_width": 25, "move": 2.00},
}
DEFAULT_TERRAIN = TERRAIN["plains"]

# common/defines/00_defines.lua
STACK_START     = 5       # COMBAT_STACKING_START. Penalty starts past this count
STACK_EXTRA     = 3       # COMBAT_STACKING_EXTRA. Extra divisions per attack direction
STACK_PENALTY   = -0.02   # COMBAT_STACKING_PENALTY. For every division over the line
RIVER_PENALTY   = {"small": -0.30, "large": -0.60}   # RIVER_CROSSING_PENALTY(_LARGE)
FORT_PENALTY    = -0.15   # BASE_FORT_PENALTY, per fort level
DIG_IN_FACTOR   = 0.02    # DIG_IN_FACTOR, per entrenchment level (to the DEFENDER)
ENCIRCLED_PEN   = -0.30   # ENCIRCLED_PENALTY
SUPPLY_GRACE_H  = 72      # SUPPLY_GRACE, units carry three days of supply

# PE 1.19.5.0 偏移全部收敛至 offsets_win.py 单一真源（严禁本地硬编码 Linux 旧值）
A_STR = O.COMBAT_A_STR
A_ORG = O.COMBAT_A_ORG
A_OOS = O.COMBAT_A_OOS
A_TMPL = O.COMBAT_A_TMPL
A_DIGIN = O.COMBAT_A_DIGIN
A_SUPPLY_RATIO = O.COMBAT_A_SUPPLY_RATIO  # i64 / 1e5，0~100 百分制
TMPL_COMBAT_BNS = O.TMPL_LINE_BNS         # CPdxArray<CSubUnitDefinition*>，战斗营数组
SUB_WIDTH = O.SUB_COMBAT_WIDTH            # CSubUnitDefinition -> combat_width (i64 / 1e5)
CO_ARMIES = O.CO_ARMIES
CO_CAPITAL_STATE = O.CO_CAPITAL_STATE     # 实时首都州 ID (PE 0x1018，非 Linux 0xFF0)
CARMY_PROVINCE = O.ORDER_CARMY_PROVINCE
PROV_ID = O.PROV_ID

# find_cut 规模与时间预算硬闸（防止苏德等超长战线卡顿简报）
FIND_CUT_MAX_CANDIDATES = 18
FIND_CUT_MAX_TILES = 3
FIND_CUT_TIME_BUDGET_MS = 120


def _fx(p, a):
    return p.i64(a) / 1e5


def _clamp_supply_ratio(raw_pct):
    """将引擎百分制补给率（0~100+）夹紧防脏值，返回 (normalized_0_1, pct_0_100)。"""
    if raw_pct is None:
        return 1.0, 100.0
    try:
        val = float(raw_pct)
    except (TypeError, ValueError):
        return 1.0, 100.0
    if not (0.0 <= val <= 200.0):
        return 1.0, 100.0
    clamped = max(0.0, min(150.0, val))
    return round(clamped / 100.0, 4), round(clamped, 1)


_width_cache = {}
_SS.register_cache("doctrine._width_cache", container=_width_cache)


def division_width(g, d):
    """计算单个师的战斗宽度：遍历其模板战斗营数组求和（按 (pid, tmpl) 缓存）。

    PE 1.19.5.0 实证：`TMPL_LINE_BNS=0x68`、`SUB_COMBAT_WIDTH=0x58`（fixed 1e5），
    例如 9步3炮=27.0w、9摩步=18.0w、装甲=12.0w、4骑=8.0w。
    """
    p = g.p
    try:
        tmpl = int(p.u64(d + A_TMPL))
    except Exception:
        return 20.0
    if not tmpl:
        return 20.0
    pid = getattr(p, "pid", None)
    key = (pid, tmpl)
    if key in _width_cache:
        return _width_cache[key]
    w = 0.0
    try:
        from game import _arr
        for su in _arr(p, tmpl, TMPL_COMBAT_BNS):
            if not su:
                continue
            bw = _fx(p, su + SUB_WIDTH)
            if 0.0 < bw <= 20.0:
                w += bw
    except Exception:
        w = 0.0
    if w <= 0.0:
        w = 20.0
    w = round(w, 2)
    _width_cache[key] = w
    return w


def stack_limit(directions):
    """How many divisions can hit one tile WITHOUT a stacking penalty.

    Five from a single direction, +3 for each extra direction. Every division
    past that costs the WHOLE attack 2%, so throwing ten divisions in from one
    side makes the attack 10% weaker. "more is better" is simply wrong here.
    """
    return STACK_START + STACK_EXTRA * max(0, directions - 1)


def width_limit(terrain_name, directions):
    t = TERRAIN.get(terrain_name, DEFAULT_TERRAIN)
    return t["width"] + t["support_width"] * max(0, directions - 1)


# ---------------------------------------------------------------- map state
class Theatre:
    """战区拓扑与师级态只读快照。全程纯只读（0 注入），优先走 fastmem + read_scope。"""

    def __init__(
        self,
        g,
        enemies,
        *,
        controllers=None,
        adj=None,
        ptype=None,
        terrain=None,
        rivers=None,
        st2p=None,
    ):
        from api import enter_read_scope
        from game import _arr
        import fastmem as _fm

        self.g, self.p = g, g.p
        self.enemies = {str(t).upper() for t in (enemies or ()) if t}
        self.me = g.player_tag()

        with enter_read_scope(g):
            # 战时必须使用实时控制权图（controller_map），法理归属（owner_map）占领后不变会算错前线与包围
            ctrl = (
                dict(controllers)
                if controllers is not None
                else (mapdata.province_controller_map(g) or {})
            )
            self.controllers = ctrl
            # 保留 owners 属性名指向实时控制图，向后兼容既有调用方
            self.owners = ctrl
            self.adj = adj if adj is not None else mapdata.build_adjacency()
            if ptype is not None:
                self.ptype = ptype
            else:
                _, self.ptype = mapdata.load_definitions()
            self.terrain = terrain if terrain is not None else mapdata.load_terrain()
            self.rivers = rivers if rivers is not None else mapdata.build_rivers()

            p = self.p
            self.my_divs, self.enemy_divs = {}, {}
            self.div_prov = {}
            self.oos, self.supply, self.supply_pct = {}, {}, {}  # 敌师断补天数、归一补给率(0..1.5)、百分制补给率

            # 1) 批量读取我方师所在省（Rust fastmem 优先，自动纯 Python 等价回落）
            my_ptrs = []
            try:
                my_ptrs = list(_arr(p, g.player().ptr, CO_ARMIES) or ())
            except Exception:
                my_ptrs = []
            for d, pid, _oos in self._read_divs_batch(_fm, my_ptrs, with_oos=False):
                if pid is not None:
                    self.my_divs.setdefault(pid, []).append(d)
                    self.div_prov[d] = pid

            # 2) 批量读取敌方师所在省、断补天数与补给率
            all_enemy_ptrs = []
            for t in sorted(self.enemies):
                try:
                    c = g.country(t)
                except Exception:
                    continue
                try:
                    all_enemy_ptrs.extend(_arr(p, c.ptr, CO_ARMIES) or ())
                except Exception:
                    continue

            enemy_rows = self._read_divs_batch(_fm, all_enemy_ptrs, with_oos=True)
            valid_enemy_ptrs = []
            for d, pid, oos_val in enemy_rows:
                if pid is not None:
                    self.enemy_divs.setdefault(pid, []).append(d)
                    self.div_prov[d] = pid
                    self.oos[d] = max(0, int(oos_val)) if (0 <= int(oos_val) <= 3650) else 0
                    valid_enemy_ptrs.append(d)

            self._fill_enemy_supply(_fm, valid_enemy_ptrs)

            self.enemy_land = {
                q for q, o in self.controllers.items()
                if o in self.enemies and self.ptype.get(q) == "land"
            }

            # 敌方本土锚点：从实时首都州 ID（PE CCountry+0x1018）展开到其当前仍控制的陆地省
            if st2p is None:
                st2p, _ = mapdata.load_state_provinces()
            self.capitals = set()
            for t in sorted(self.enemies):
                try:
                    cap_state = int(p.i32(g.country(t).ptr + CO_CAPITAL_STATE))
                except Exception:
                    continue
                if not (0 < cap_state < 100000):
                    continue
                self.capitals |= {q for q in st2p.get(cap_state, ()) if q in self.enemy_land}
            if not self.capitals and self.enemy_land:
                # 敌首都全部沦陷时，以最大敌控陆地连通域作为补给本土兜底
                comps = components(self.enemy_land, self.adj)
                if comps:
                    self.capitals |= max(comps, key=len)

    def _read_divs_batch(self, fm, div_ptrs, *, with_oos=False):
        """优先调用 fastmem.read_divisions_batch，不可用或极简桩缺失 vtable 时自动回落纯 Python。"""
        if not div_ptrs:
            return []
        p = self.p
        rows = None
        try:
            rows = fm.read_divisions_batch(
                p,
                div_ptrs,
                off_prov_ptr=CARMY_PROVINCE,
                off_prov_id=PROV_ID,
                off_oos=A_OOS if with_oos else -1,
            )
        except Exception:
            rows = None
        if rows is not None and any(r is not None for r in rows):
            out = []
            for r in rows:
                if r is None:
                    continue
                out.append((r["ptr"], r.get("prov"), r.get("oos", 0)))
            return out
        # 纯 Python 等价回落
        out = []
        for d in div_ptrs:
            pid = self._prov_of(d)
            oos_val = 0
            if with_oos and pid is not None:
                try:
                    oos_val = p.i32(d + A_OOS)
                except Exception:
                    oos_val = 0
            out.append((d, pid, oos_val))
        return out

    def _fill_enemy_supply(self, fm, enemy_ptrs):
        """批量读取敌师补给率（A_SUPPLY_RATIO，0~100 百分制）并夹紧归一化，带纯 Python 回落。"""
        if not enemy_ptrs:
            return
        p = self.p
        raw_batch = None
        try:
            raw_batch = fm.read_batch(p, [(int(d) + A_SUPPLY_RATIO, 8) for d in enemy_ptrs])
        except Exception:
            raw_batch = None
        if raw_batch is not None and len(raw_batch) == len(enemy_ptrs):
            for d, raw in zip(enemy_ptrs, raw_batch):
                raw_pct = None
                if raw and len(raw) >= 8:
                    raw_pct = struct.unpack("<q", raw[:8])[0] / 1e5
                norm, pct = _clamp_supply_ratio(raw_pct)
                self.supply[d] = norm
                self.supply_pct[d] = pct
            return
        for d in enemy_ptrs:
            try:
                raw_pct = _fx(p, d + A_SUPPLY_RATIO)
            except Exception:
                raw_pct = None
            norm, pct = _clamp_supply_ratio(raw_pct)
            self.supply[d] = norm
            self.supply_pct[d] = pct

    def _prov_of(self, d):
        try:
            pr = self.p.u64(d + CARMY_PROVINCE)
            return self.p.i32(pr + PROV_ID) if pr else None
        except Exception:
            return None

    def terrain_of(self, pid):
        return self.terrain.get(pid, "plains")

    def river(self, a, b):
        return mapdata.river_between(self.rivers, a, b)


# ---------------------------------------------------------------- graph helpers
def components(nodes, adj, exclude=()):
    """Connected components within `nodes`, with `exclude` removed."""
    seen, out = set(exclude), []
    for start in nodes:
        if start in seen:
            continue
        comp, stack = set(), [start]
        seen.add(start)
        while stack:
            cur = stack.pop()
            comp.add(cur)
            for n in adj.get(cur, ()):
                if n in nodes and n not in seen:
                    seen.add(n)
                    stack.append(n)
        out.append(comp)
    return out


def find_pockets(th, exclude=()):
    """Enemy components CUT OFF FROM SUPPLY.

    A component that cannot reach any enemy capital is pocketed: no supply, no
    organisation recovery, and ENCIRCLED_PENALTY (-30%).
    """
    comps = components(th.enemy_land, th.adj, exclude)
    if not comps:
        return []
    # 若 exclude 恰好覆盖了敌国全部首都省（模拟夺取首都），HOI4 会迁都到剩余最大连通域，
    # 不得把敌国整个剩余本土误判成“全图包围袋”。
    has_cap = any(comp & th.capitals for comp in comps)
    eff_caps = th.capitals if has_cap else max(comps, key=len)
    out = []
    for comp in comps:
        if comp & eff_caps:
            continue                      # connected to the mainland, not a pocket
        divs = [d for q in comp for d in th.enemy_divs.get(q, ())]
        if not divs:
            continue
        # NOTE: "cut off from the capital" does NOT by itself mean starving.
        # Supply also flows through ports; one measured "pocket" was sitting at
        # 108% supply. The game's own out_of_supply_days counter is the truth.
        starving = [d for d in divs if th.oos.get(d, 0) > 0]
        ripe = [d for d in divs if th.oos.get(d, 0) >= SUPPLY_GRACE_H // 24]
        out.append({
            "provinces": comp,
            "divisions": divs,
            "count": len(divs),
            "starving": len(starving),
            "ripe": len(ripe),
            "max_oos_days": max((th.oos.get(d, 0) for d in divs), default=0),
            "min_supply": round(min((th.supply.get(d, 1.0) for d in divs), default=1.0), 2),
        })
    return out


def cut_gain(th, tile, already_pocketed):
    """How many enemy divisions would be NEWLY pocketed if we took `tile`.

    This is the whole of the encirclement logic: if taking one province splits
    the enemy line, that province is a chokepoint. Looking at "is there an enemy
    next door" can never see this; a graph cut can.
    """
    if tile not in th.enemy_land:
        return 0, set()
    trapped, provs = 0, set()
    for pk in find_pockets(th, exclude={tile}):
        new = [d for d in pk["divisions"] if d not in already_pocketed]
        if new:
            trapped += len(new)
            provs |= pk["provinces"]
    return trapped, provs


# ---------------------------------------------------------------- attack maths
def attack_modifier(th, tile, from_provinces, n_divisions, fort_level=0):
    """The attack's STRENGTH MULTIPLIER: terrain, river, fort, stacking.

    All additive. 1.0 means no penalty, 0.5 means half strength.
    """
    t = TERRAIN.get(th.terrain_of(tile), DEFAULT_TERRAIN)
    mult = 1.0 + t["attack"]
    parts = ["terrain %s %+.0f%%" % (th.terrain_of(tile), t["attack"] * 100)]

    # Rivers: if every attack direction crosses one the penalty is unavoidable. If
    # even one direction is clear, weight the attack there, so take the lightest.
    worst = None
    for src in from_provinces:
        r = th.river(src, tile)
        pen = RIVER_PENALTY.get(r, 0.0)
        if worst is None or pen > worst[1]:
            worst = (r, pen)
    if worst and worst[1] < 0:
        mult += worst[1]
        parts.append("river(%s) %+.0f%%" % (worst[0], worst[1] * 100))

    if fort_level:
        mult += FORT_PENALTY * fort_level
        parts.append("fort x%d %+.0f%%" % (fort_level, FORT_PENALTY * fort_level * 100))

    lim = stack_limit(len(from_provinces))
    if n_divisions > lim:
        over = n_divisions - lim
        mult += STACK_PENALTY * over
        parts.append("stacking %d>%d %+.0f%%" % (n_divisions, lim, STACK_PENALTY * over * 100))

    return max(mult, 0.05), parts


def defender_modifier(th, tile, pocketed_divs):
    """The defender's multiplier: up for entrenchment, down if encircled."""
    p = th.p
    defs_ = th.enemy_divs.get(tile, ())
    mult, parts = 1.0, []
    if defs_:
        dig = max((_fx(p, d + A_DIGIN) for d in defs_), default=0.0)
        if dig > 0:
            mult += DIG_IN_FACTOR * dig
            parts.append("entrenchment %.1f %+.0f%%" % (dig, DIG_IN_FACTOR * dig * 100))
    # The encirclement penalty only applies if the unit is REALLY out of supply.
    # Being cut off on the graph is not enough; a "pocket" fed by a port fights at
    # full strength.
    cut = [d for d in defs_ if d in pocketed_divs and th.oos.get(d, 0) > 0]
    if cut:
        days = max(th.oos.get(d, 0) for d in cut)
        mult += ENCIRCLED_PEN
        parts.append("out_of_supply %dd %+.0f%%" % (days, ENCIRCLED_PEN * 100))
    return max(mult, 0.05), parts


def commit(th, tile, candidates, power_of):
    """Pick the divisions to commit. More is NOT better.

    In order:
      1. Take ONE division from each attack direction first. More directions
         raises both the stacking limit (+3 each) and the combat width
         (+support_width each), so the same divisions do more work.
      2. Then fill the remaining slots with the strongest divisions.
      3. Never exceed either the stacking limit or the combat width.
    """
    by_dir = {}
    for d in candidates:
        by_dir.setdefault(th.div_prov.get(d), []).append(d)
    for v in by_dir.values():
        v.sort(key=power_of, reverse=True)

    dirs = [k for k in by_dir if k is not None]
    chosen, used_w = [], 0.0
    # pass 1: one from each direction
    order = sorted(dirs, key=lambda k: power_of(by_dir[k][0]), reverse=True)
    for k in order:
        d = by_dir[k][0]
        w = division_width(th.g, d)
        nd = len(chosen) + 1
        ndirs = len({th.div_prov[x] for x in chosen} | {k})
        if nd > stack_limit(ndirs) or used_w + w > width_limit(th.terrain_of(tile), ndirs):
            continue
        chosen.append(d)
        used_w += w
    # pass 2: fill what is left
    rest = [d for k in by_dir for d in by_dir[k][1:]]
    rest.sort(key=power_of, reverse=True)
    ndirs = len({th.div_prov[x] for x in chosen}) or 1
    for d in rest:
        w = division_width(th.g, d)
        if len(chosen) + 1 > stack_limit(ndirs):
            break
        if used_w + w > width_limit(th.terrain_of(tile), ndirs):
            break
        chosen.append(d)
        used_w += w
    return chosen, used_w, len({th.div_prov[x] for x in chosen})


def cut_gain_set(th, tiles, already_pocketed):
    """How many enemy divisions get pocketed if we take ALL of `tiles`."""
    tiles = set(tiles)
    if not tiles <= th.enemy_land:
        return 0, set()
    trapped, provs = 0, set()
    for pk in find_pockets(th, exclude=tiles):
        new = [d for d in pk["divisions"] if d not in already_pocketed]
        if new:
            trapped += len(new)
            provs |= pk["provinces"]
    return trapped, provs


def _cut_candidates(th, max_candidates, depth):
    """从与我方师接壤的敌省向外扩 `depth` 环，按前线优先与守军最少排序并截断。"""
    front = set()
    for q in th.my_divs:
        for n in th.adj.get(q, ()):
            if n in th.enemy_land:
                front.add(n)
    ring, frontier = set(), set(front)
    for _ in range(max(0, int(depth) - 1)):
        nxt = set()
        for q in frontier:
            for n in th.adj.get(q, ()):
                if n in th.enemy_land and n not in front and n not in ring:
                    nxt.add(n)
        ring |= nxt
        frontier = nxt
        if not frontier:
            break

    def rank(q):
        return (0 if q in front else 1, len(th.enemy_divs.get(q, ())), q)

    return sorted(front | ring, key=rank)[:max_candidates]


def find_cut(
    th,
    already_pocketed,
    max_tiles=FIND_CUT_MAX_TILES,
    max_candidates=FIND_CUT_MAX_CANDIDATES,
    depth=3,
    time_budget_ms=FIND_CUT_TIME_BUDGET_MS,
):
    """ENCIRCLEMENT PLAN: which SET of provinces, if taken, severs the enemy line.

    A single province almost never cuts a wide front. Real encirclements are a
    two- or three-province SPEARHEAD that closes an arm, so combinations of one,
    then two, then three are searched and the plan that traps the most divisions
    with the FEWEST provinces wins (fewer provinces = less risk, faster closure).

    带时间与规模硬闸：max_candidates <= 18、max_tiles <= 3、默认 time_budget_ms = 120。
    """
    eff_cands = max(1, min(int(max_candidates), FIND_CUT_MAX_CANDIDATES))
    eff_tiles = max(1, min(int(max_tiles), FIND_CUT_MAX_TILES))
    budget_s = max(0.001, float(time_budget_ms) / 1000.0)
    deadline = time.perf_counter() + budget_s

    cands = _cut_candidates(th, eff_cands, depth)
    if not cands:
        return None
    already = set(already_pocketed or ())
    for k in range(1, eff_tiles + 1):
        best = None
        for combo in combinations(cands, k):
            if time.perf_counter() >= deadline:
                break
            n, provs = cut_gain_set(th, combo, already)
            if n <= 0:
                continue
            # equal gain: prefer fewer defenders and friendlier terrain
            cost = sum(len(th.enemy_divs.get(q, ())) for q in combo)
            terr = sum(-TERRAIN.get(th.terrain_of(q), DEFAULT_TERRAIN)["attack"] for q in combo)
            key = (n, -cost, -terr)
            if best is None or key > best["key"]:
                best = {
                    "key": key,
                    "tiles": set(combo),
                    "trapped": n,
                    "pocket": provs,
                    "cost": cost,
                }
        if best:
            best.pop("key")
            best["size"] = k
            return best
        if time.perf_counter() >= deadline:
            break
    return None


def find_cuts(
    th,
    already_pocketed,
    *,
    max_results=3,
    min_trapped=1,
    max_tiles=FIND_CUT_MAX_TILES,
    max_candidates=FIND_CUT_MAX_CANDIDATES,
    depth=3,
    time_budget_ms=FIND_CUT_TIME_BUDGET_MS,
):
    """在统一时间与规模硬闸内搜索最多 `max_results` 条非冗余包围切口，供态势雷达消费。"""
    eff_cands = max(1, min(int(max_candidates), FIND_CUT_MAX_CANDIDATES))
    eff_tiles = max(1, min(int(max_tiles), FIND_CUT_MAX_TILES))
    budget_s = max(0.001, float(time_budget_ms) / 1000.0)
    deadline = time.perf_counter() + budget_s

    cands = _cut_candidates(th, eff_cands, depth)
    if not cands:
        return []
    already = set(already_pocketed or ())
    found = []
    seen_small = []  # (tiles_set, trapped) 用于剪除无增益的超集组合

    for k in range(1, eff_tiles + 1):
        for combo in combinations(cands, k):
            if time.perf_counter() >= deadline:
                break
            cset = set(combo)
            # 若已有更小切口被包含且能围住同样或更多敌师，直接跳过超集
            if any(prev_t <= cset for prev_t, _ in seen_small):
                n, provs = cut_gain_set(th, combo, already)
                if n < min_trapped:
                    continue
                if any(prev_t <= cset and n <= prev_n for prev_t, prev_n in seen_small):
                    continue
            else:
                n, provs = cut_gain_set(th, combo, already)
                if n < min_trapped:
                    continue
            cost = sum(len(th.enemy_divs.get(q, ())) for q in combo)
            terr = sum(-TERRAIN.get(th.terrain_of(q), DEFAULT_TERRAIN)["attack"] for q in combo)
            seen_small.append((cset, n))
            found.append({
                "key": (n, -k, -cost, -terr),
                "tiles": cset,
                "trapped": n,
                "pocket": provs,
                "cost": cost,
                "size": k,
            })
        if time.perf_counter() >= deadline:
            break

    found.sort(key=lambda r: r["key"], reverse=True)
    out = []
    used_pockets = []
    for item in found:
        if len(out) >= int(max_results):
            break
        # 避免把同一包围袋的不同相邻格组合重复刷屏
        if any(item["pocket"] == up for up in used_pockets):
            continue
        used_pockets.append(item["pocket"])
        item.pop("key", None)
        out.append(item)
    return out
