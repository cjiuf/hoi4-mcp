# -*- coding: utf-8 -*-
"""P0 纯只读战区态势“睁眼”专项离线单测（16 项用例，0 Win32 / 0 注入依赖）。

覆盖范围（P0 战区态势专项验收项）：
  - P0.1: doctrine.py PE 1.19.5.0 偏移单一真源、division_width 实证公式、controller_map 修复、
          supply 百分制夹紧、find_cut 规模与时间硬闸、fastmem/纯 Python 等价回落；
  - P0.2: combat.py 跨帧红/黄/绿/init 泡泡差分、暂停幂等、读档倒退重置、session_state 联动；
  - P0.3: front_topology.py 多连通域切分与兵力归属、14 天控制省快照环 7 日推进与停滞天数、
          4 类补给瓶颈精确归因、战略空域静态解析与后方闲置联队筛选、包围切口与空防港口雷达；
  - P0.4: milestones.py 三大战前窗口触发/不误报边界、去重、最多 3 条与 <= 70 tokens 硬截断；
  - 集成: turnengine.inspect_topics(topic="front_topology")、turn_brief 和平 0 行 / 战时 <= 220 tokens。
"""
import os
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CALLING = os.path.join(ROOT, "calling")
MCP_DIR = os.path.join(ROOT, "mcp")
for _p in (CALLING, MCP_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import combat  # noqa: E402
import doctrine  # noqa: E402
import front_topology as FT  # noqa: E402
import mapdata  # noqa: E402
import milestones as MS  # noqa: E402
import offsets as O  # noqa: E402
import session_state as SS  # noqa: E402
import turnengine as TE  # noqa: E402


class _FakeMemProc:
    """极简字节级内存桩，用于离线验证偏移读写与 fastmem 纯 Python 回落。"""

    def __init__(self, pid=42001, base=0x140000000):
        self.pid = pid
        self.base = base
        self.mem = {}

    def put_bytes(self, addr, data: bytes):
        for idx, b in enumerate(data):
            self.mem[addr + idx] = b

    def put_u64(self, addr, val):
        self.put_bytes(addr, struct.pack("<Q", int(val) & 0xFFFFFFFFFFFFFFFF))

    def put_i64(self, addr, val):
        self.put_bytes(addr, struct.pack("<q", int(val)))

    def put_i32(self, addr, val):
        self.put_bytes(addr, struct.pack("<i", int(val)))

    def put_pdx_array(self, obj, off, data_ptr, ptrs):
        self.put_u64(obj + off + O.PDXARRAY_DATA, data_ptr)
        self.put_i32(obj + off + O.PDXARRAY_CAP, len(ptrs))
        self.put_i32(obj + off + O.PDXARRAY_SIZE, len(ptrs))
        for i, ptr in enumerate(ptrs):
            self.put_u64(data_ptr + 8 * i, ptr)

    def read(self, addr, size):
        out = bytearray(size)
        for i in range(size):
            if (addr + i) not in self.mem:
                raise OSError("unmapped %#x" % (addr + i))
            out[i] = self.mem[addr + i]
        return bytes(out)

    def u64(self, addr):
        return struct.unpack("<Q", self.read(addr, 8))[0]

    def i64(self, addr):
        return struct.unpack("<q", self.read(addr, 8))[0]

    def i32(self, addr):
        return struct.unpack("<i", self.read(addr, 4))[0]


def _make_fake_doctrine_game(pid=42001):
    """构建带完整 CCountry / CArmy / CDivisionTemplate / CSubUnitDefinition 内存布局的离线 Game 桩。"""
    p = _FakeMemProc(pid=pid)
    # 国家对象：GER (0x100000), POL (0x200000)
    ger_c, pol_c = 0x100000, 0x200000
    # 实时首都州 ID：GER=64, POL=10（写入 PE 0x1018；在旧 Linux 0xFF0 故意写入垃圾值验证不被误读）
    p.put_i32(ger_c + O.CO_CAPITAL_STATE, 64)
    p.put_i32(pol_c + O.CO_CAPITAL_STATE, 10)
    p.put_i32(pol_c + 0xFF0, -1872392800)

    # 省份对象
    provs = {1: 0x300100, 2: 0x300200, 3: 0x300300, 4: 0x300400}
    for prov_id, pptr in provs.items():
        p.put_i32(pptr + O.PROV_ID, prov_id)

    # 兵种定义：infantry 宽 2.0 (0x58)，artillery 宽 3.0 (0x58)，旧 +0x50 故意放 1.0 验证不会被错读
    su_inf, su_art, su_cav = 0x400100, 0x400200, 0x400300
    for su, w_real in ((su_inf, 2.0), (su_art, 3.0), (su_cav, 2.0)):
        p.put_i64(su + 0x50, int(1.0 * 1e5))
        p.put_i64(su + O.SUB_COMBAT_WIDTH, int(w_real * 1e5))

    # 模板 1: 9 步 3 炮 = 27.0w；模板 2: 4 骑 = 8.0w
    tmpl_9_3, tmpl_4_cav = 0x500100, 0x500200
    p.put_pdx_array(tmpl_9_3, O.TMPL_LINE_BNS, 0x510000, [su_inf] * 9 + [su_art] * 3)
    p.put_pdx_array(tmpl_4_cav, O.TMPL_LINE_BNS, 0x520000, [su_cav] * 4)

    # 我方 2 师（在省 1）+ 敌方 2 师（d_e1 在省 2 正常补给 69.6%，d_e2 在省 4 断补 4 天 15.0% 堑壕 5.0）
    d_m1, d_m2 = 0x600100, 0x600200
    d_e1, d_e2 = 0x610100, 0x610200
    for d, pptr, tmpl, oos, sup_pct, dig in (
        (d_m1, provs[1], tmpl_9_3, 0, 100.0, 0.0),
        (d_m2, provs[1], tmpl_4_cav, 0, 100.0, 0.0),
        (d_e1, provs[2], tmpl_9_3, 0, 69.6, 2.5),
        (d_e2, provs[4], tmpl_4_cav, 4, 15.0, 5.0),
    ):
        p.put_u64(d, 0x1429D6D98)  # CArmy vtable
        p.put_u64(d + O.ORDER_CARMY_PROVINCE, pptr)
        p.put_u64(d + O.COMBAT_A_TMPL, tmpl)
        p.put_i32(d + O.COMBAT_A_OOS, oos)
        p.put_i64(d + O.COMBAT_A_SUPPLY_RATIO, int(sup_pct * 1e5))
        p.put_i64(d + O.COMBAT_A_DIGIN, int(dig * 1e5))

    p.put_pdx_array(ger_c, O.CO_ARMIES, 0x700100, [d_m1, d_m2])
    p.put_pdx_array(pol_c, O.CO_ARMIES, 0x700200, [d_e1, d_e2])

    countries = {
        "GER": SimpleNamespace(ptr=ger_c, tag="GER"),
        "POL": SimpleNamespace(ptr=pol_c, tag="POL"),
    }
    g = SimpleNamespace(
        p=p,
        player_tag=lambda: "GER",
        player=lambda: countries["GER"],
        country=lambda t: countries[str(t).upper()],
    )
    return g, (d_m1, d_m2, d_e1, d_e2)


class TestP0DoctrineAndCombatTrend(unittest.TestCase):
    def setUp(self):
        SS.invalidate("test_setup")

    def test_01_doctrine_offsets_single_source_and_division_width(self):
        self.assertEqual(doctrine.CO_CAPITAL_STATE, 0x1018)
        self.assertEqual(doctrine.A_DIGIN, 0x458)
        self.assertEqual(doctrine.A_SUPPLY_RATIO, 0x610)
        self.assertEqual(doctrine.TMPL_COMBAT_BNS, 0x68)
        self.assertEqual(doctrine.SUB_WIDTH, 0x58)

        g, (d_m1, d_m2, _d_e1, _d_e2) = _make_fake_doctrine_game(pid=50001)
        self.assertEqual(doctrine.division_width(g, d_m1), 27.0)
        self.assertEqual(doctrine.division_width(g, d_m2), 8.0)
        self.assertIn((50001, 0x500100), doctrine._width_cache)

        # 换进程/会话重置时缓存必须被 session_state 清零
        SS.invalidate("pid_change_sim")
        self.assertEqual(doctrine._width_cache, {})

    def test_02_doctrine_theatre_uses_controller_map_and_english_logs(self):
        g, (_d_m1, _d_m2, d_e1, d_e2) = _make_fake_doctrine_game(pid=50002)
        # 实时控制图：省 1 归 GER，省 2/3/4 归 POL（3 为首都省、4 与 2 断开形成孤袋）
        ctrl = {1: "GER", 2: "POL", 3: "POL", 4: "POL"}
        adj = {1: {2}, 2: {1, 3}, 3: {2}, 4: set()}
        ptype = {1: "land", 2: "land", 3: "land", 4: "land"}
        terrain = {1: "plains", 2: "forest", 3: "urban", 4: "hills"}
        st2p = {64: {1}, 10: {3}}

        with mock.patch.object(mapdata, "province_controller_map", return_value=ctrl) as m_ctrl, \
             mock.patch.object(mapdata, "province_owner_map", side_effect=AssertionError("不得调用 owner_map")):
            th = doctrine.Theatre(
                g, ["POL"], adj=adj, ptype=ptype, terrain=terrain, rivers={}, st2p=st2p
            )
            m_ctrl.assert_called_once()

        self.assertEqual(th.capitals, {3})
        self.assertAlmostEqual(th.supply[d_e1], 0.696, places=3)
        self.assertAlmostEqual(th.supply[d_e2], 0.15, places=3)
        pockets = doctrine.find_pockets(th)
        self.assertEqual(len(pockets), 1)
        self.assertEqual(pockets[0]["provinces"], {4})
        self.assertEqual(pockets[0]["ripe"], 1)

        # 校验土耳其语日志已彻底改为英文
        _m_atk, atk_parts = doctrine.attack_modifier(th, 2, [1], n_divisions=8)
        self.assertTrue(any("stacking" in x for x in atk_parts))
        self.assertFalse(any("yigilma" in x for x in atk_parts))

        _m_def, def_parts = doctrine.defender_modifier(th, 4, {d_e2})
        self.assertTrue(any("out_of_supply" in x for x in def_parts))
        self.assertFalse(any("ikmalsiz" in x for x in def_parts))

    def test_03_doctrine_find_cut_time_and_size_budget_gate(self):
        # 构造一条易切开的主线：GER 在省 0，POL 控制省 1..40 呈长链且首都为 40，
        # 敌师驻在 1, 2；切省 3（位于 depth=3 内且无守军）即可截断 1, 2 上 3 个敌师。
        adj = {}
        for i in range(41):
            adj[i] = set()
            if i > 0:
                adj[i].add(i - 1)
            if i < 40:
                adj[i].add(i + 1)
        # 在 1 处连多条支路制造 > 25 个候选省，验证 max_candidates 强夹 <= 18
        for extra in range(100, 125):
            adj[extra] = {1}
            adj[1].add(extra)
        ctrl = {0: "GER"}
        for q in adj:
            if q != 0:
                ctrl[q] = "POL"
        th = SimpleNamespace(
            controllers=ctrl,
            owners=ctrl,
            adj=adj,
            ptype={q: "land" for q in adj},
            terrain={q: "plains" for q in adj},
            enemy_land={q for q, t in ctrl.items() if t == "POL"},
            my_divs={0: [1001]},
            enemy_divs={1: [2001, 2002], 2: [2003]},
            capitals={40},
            oos={},
            supply={},
            terrain_of=lambda pid: "plains",
        )
        # 传入超限参数（max_candidates=50, max_tiles=5），应自动夹紧并快速返回 1 省切口 {3}
        plan = doctrine.find_cut(th, set(), max_tiles=5, max_candidates=50, depth=3, time_budget_ms=100)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["tiles"], {3})
        self.assertLessEqual(plan["size"], 3)
        self.assertEqual(plan["trapped"], 3)

        # 极紧时间闸（1ms）不会抛错也不会卡死
        cuts = doctrine.find_cuts(th, set(), max_results=3, min_trapped=2, time_budget_ms=1)
        self.assertIsInstance(cuts, list)

    def test_04_doctrine_fastmem_fallback_equivalence(self):
        g, _ = _make_fake_doctrine_game(pid=50004)
        ctrl = {1: "GER", 2: "POL", 3: "POL", 4: "POL"}
        adj = {1: {2}, 2: {1, 3}, 3: {2}, 4: set()}
        ptype = {1: "land", 2: "land", 3: "land", 4: "land"}
        st2p = {64: {1}, 10: {3}}

        with mock.patch.dict(os.environ, {"HOI4_NO_FASTMEM": "1"}):
            th_py = doctrine.Theatre(g, ["POL"], controllers=ctrl, adj=adj, ptype=ptype, terrain={}, rivers={}, st2p=st2p)
        with mock.patch.dict(os.environ, {"HOI4_NO_FASTMEM": "0"}):
            th_fm = doctrine.Theatre(g, ["POL"], controllers=ctrl, adj=adj, ptype=ptype, terrain={}, rivers={}, st2p=st2p)

        self.assertEqual(th_py.my_divs, th_fm.my_divs)
        self.assertEqual(th_py.enemy_divs, th_fm.enemy_divs)
        self.assertEqual(th_py.oos, th_fm.oos)
        self.assertEqual(th_py.supply, th_fm.supply)
        self.assertEqual(th_py.capitals, th_fm.capitals)

    def test_05_combat_trend_init_and_paused_idempotent(self):
        store = {}
        sig = (("GER",), ("POL",))
        s0 = {"date_raw": 1000, "our_org": 100.0, "their_org": 100.0, "our_hp": 200.0, "their_hp": 200.0, "our_killed": 0, "their_killed": 0}
        r1 = combat.record_combat_trend(1, 3547, sig, s0, is_we_attack=True, store=store)
        self.assertEqual(r1["bubble"], "init")
        self.assertFalse(r1["stop_attack_hint"])

        # 游戏暂停同小时重复调用仍为 init
        r2 = combat.record_combat_trend(1, 3547, sig, s0, is_we_attack=True, store=store)
        self.assertEqual(r2["bubble"], "init")
        self.assertEqual(len(store[(1, 3547, sig)]), 1)

        # 时钟推进 6 小时后算出绿泡，再在同小时暂停重查不得冲掉已有绿泡
        s1 = {"date_raw": 1006, "our_org": 95.0, "their_org": 70.0, "our_hp": 198.0, "their_hp": 180.0, "our_killed": 20, "their_killed": 120}
        r3 = combat.record_combat_trend(1, 3547, sig, s1, is_we_attack=True, store=store)
        self.assertEqual(r3["bubble"], "green")
        self.assertGreaterEqual(r3["org_edge"], 1.25)

        r4 = combat.record_combat_trend(1, 3547, sig, s1, is_we_attack=True, store=store)
        self.assertEqual(r4["bubble"], "green")
        self.assertEqual(r4["dt_hours"], 6)

    def test_06_combat_trend_green_yellow_red_and_stop_attack_hint(self):
        sig = (("GER",), ("FRA",))
        # 1) 黄泡：双方掉 org 速度相近（org_edge ≈ 1.0）
        st_y = {}
        combat.record_combat_trend(2, 100, sig, {"date_raw": 2000, "our_org": 100.0, "their_org": 100.0, "our_hp": 100.0, "their_hp": 100.0, "our_killed": 0, "their_killed": 0}, is_we_attack=True, store=st_y)
        ry = combat.record_combat_trend(2, 100, sig, {"date_raw": 2012, "our_org": 80.0, "their_org": 80.0, "our_hp": 95.0, "their_hp": 95.0, "our_killed": 50, "their_killed": 50}, is_we_attack=True, store=st_y)
        self.assertEqual(ry["bubble"], "yellow")
        self.assertFalse(ry["stop_attack_hint"])

        # 2) 红泡 + 我方进攻 -> stop_attack_hint=True
        st_r = {}
        combat.record_combat_trend(2, 101, sig, {"date_raw": 2000, "our_org": 100.0, "their_org": 100.0, "our_hp": 100.0, "their_hp": 100.0, "our_killed": 0, "their_killed": 0}, is_we_attack=True, store=st_r)
        rr_atk = combat.record_combat_trend(2, 101, sig, {"date_raw": 2012, "our_org": 60.0, "their_org": 92.0, "our_hp": 85.0, "their_hp": 98.0, "our_killed": 180, "their_killed": 25}, is_we_attack=True, store=st_r)
        self.assertEqual(rr_atk["bubble"], "red")
        self.assertLessEqual(rr_atk["org_edge"], 0.80)
        self.assertTrue(rr_atk["stop_attack_hint"])

        # 3) 红泡 + 我方防守 -> stop_attack_hint=False
        rr_def = combat.evaluate_combat_trend(st_r[(2, 101, sig)], is_we_attack=False)
        self.assertEqual(rr_def["bubble"], "red")
        self.assertFalse(rr_def["stop_attack_hint"])

    def test_07_combat_trend_backjump_reset_and_session_invalidate(self):
        sig = (("GER",), ("POL",))
        combat.record_combat_trend(99, 555, sig, {"date_raw": 5000, "our_org": 100.0, "their_org": 100.0, "our_hp": 100.0, "their_hp": 100.0, "our_killed": 0, "their_killed": 0}, is_we_attack=True)
        combat.record_combat_trend(99, 555, sig, {"date_raw": 5008, "our_org": 90.0, "their_org": 60.0, "our_hp": 98.0, "their_hp": 80.0, "our_killed": 10, "their_killed": 90}, is_we_attack=True)
        # 时钟倒退（读旧档）必须重置历史回到 init
        r_back = combat.record_combat_trend(99, 555, sig, {"date_raw": 4900, "our_org": 100.0, "their_org": 100.0, "our_hp": 100.0, "their_hp": 100.0, "our_killed": 0, "their_killed": 0}, is_we_attack=True)
        self.assertEqual(r_back["bubble"], "init")
        self.assertEqual(len(combat._COMBAT_TREND_HIST[(99, 555, sig)]), 1)

        SS.invalidate("reload_save")
        self.assertEqual(combat._COMBAT_TREND_HIST, {})


class TestP0FrontTopologyAndMilestones(unittest.TestCase):
    def setUp(self):
        SS.invalidate("test_setup")

    def test_08_build_theatres_multi_components_and_exact_force_ratio(self):
        # 模拟：
        # - 东线 POL#1：GER 省 10,11 接 POL 省 20,21（我 6 师 vs 敌 4 师 -> 1.5x）
        # - 西线 FRA#1：GER 省 30 接 FRA 省 40,41（我 3 师 vs 敌 6 师 -> 0.5x）
        # - ENG 两块不连通大陆：ENG#1 (50,51 接我省 60，我 2 师 vs 敌 2 师) 与 ENG#2 (70 接我省 80，我 1 师 vs 敌 3 师)
        # - 后方柏林省 99（距任意前线 > 2 格）：我 10 师不计入任何前线战区
        ctrl = {
            10: "GER", 11: "GER", 12: "GER",
            20: "POL", 21: "POL",
            30: "GER", 40: "FRA", 41: "FRA",
            60: "GER", 50: "ENG", 51: "ENG",
            80: "GER", 70: "ENG",
            99: "GER",
        }
        adj = {
            10: {11, 12, 20}, 11: {10, 21}, 12: {10},
            20: {10, 21}, 21: {11, 20},
            30: {40}, 40: {30, 41}, 41: {40},
            60: {50}, 50: {60, 51}, 51: {50},
            80: {70}, 70: {80},
            99: set(),
        }
        ptype = {q: "land" for q in ctrl}
        p2st = {q: q for q in ctrl}
        my_divs = {10: [1, 2, 3], 11: [4, 5], 12: [6], 30: [7, 8, 9], 60: [10, 11], 80: [12], 99: list(range(100, 110))}
        enemy_divs = {20: [21, 22], 21: [23, 24], 40: [41, 42, 43], 41: [44, 45, 46], 50: [51, 52], 70: [71, 72, 73]}
        combats_list = [
            {"province": 40, "terrain": "forest", "bubble": "red", "we_attack": True, "stop_attack_hint": True, "org_edge": 0.45, "us": {"front": 2}, "them": {"front": 4}, "trend": {"org_edge": 0.45, "est_days_we_break": 1.2}},
            {"province": 20, "terrain": "plains", "bubble": "green", "we_attack": True, "stop_attack_hint": False, "org_edge": 2.4, "us": {"front": 4}, "them": {"front": 2}, "trend": {"org_edge": 2.4, "est_days_we_break": 12.0}},
        ]

        theatres = FT.build_theatres(
            "GER", ["POL", "FRA", "ENG"], ctrl, adj, ptype, p2st,
            my_divs, enemy_divs, combats_list, [], max_theatres=6
        )
        by_id = {t["theatre_id"]: t for t in theatres}
        self.assertEqual(set(by_id.keys()), {"POL#1", "FRA#1", "ENG#1", "ENG#2"})

        self.assertEqual(by_id["POL#1"]["our_divs"], 6)
        self.assertEqual(by_id["POL#1"]["enemy_divs_visible"], 4)
        self.assertEqual(by_id["POL#1"]["force_ratio"], 1.5)
        self.assertEqual(by_id["POL#1"]["bubbles"]["green"], 1)

        self.assertEqual(by_id["FRA#1"]["our_divs"], 3)
        self.assertEqual(by_id["FRA#1"]["enemy_divs_visible"], 6)
        self.assertEqual(by_id["FRA#1"]["force_ratio"], 0.5)
        self.assertEqual(by_id["FRA#1"]["bubbles"]["red"], 1)
        self.assertEqual(len(by_id["FRA#1"]["red_alerts"]), 1)
        self.assertTrue(by_id["FRA#1"]["red_alerts"][0]["stop_attack_hint"])

        # ENG 两块大陆独立切分互不混算
        self.assertEqual(by_id["ENG#1"]["our_divs"], 2)
        self.assertEqual(by_id["ENG#1"]["enemy_divs_visible"], 2)
        self.assertEqual(by_id["ENG#2"]["our_divs"], 1)
        self.assertEqual(by_id["ENG#2"]["enemy_divs_visible"], 3)

    def test_09_control_snapshot_ring_progress_7d_and_stalled_days(self):
        ring_store = {}
        # 第 1 天：GER 控 {1,2}, POL 控 {3,4,5}
        FT.record_control_snapshot(7, "GER", 24 * 1, {1: "GER", 2: "GER", 3: "POL", 4: "POL", 5: "POL"}, ["POL"], store=ring_store)
        # 第 3 天：GER 拿下 3,4
        FT.record_control_snapshot(7, "GER", 24 * 3, {1: "GER", 2: "GER", 3: "GER", 4: "GER", 5: "POL"}, ["POL"], store=ring_store)
        # 第 6 天、第 8 天：无变化（连续停滞 5 天）
        FT.record_control_snapshot(7, "GER", 24 * 6, {1: "GER", 2: "GER", 3: "GER", 4: "GER", 5: "POL"}, ["POL"], store=ring_store)
        ring = FT.record_control_snapshot(7, "GER", 24 * 8, {1: "GER", 2: "GER", 3: "GER", 4: "GER", 5: "POL"}, ["POL"], store=ring_store)

        prog = FT.compute_progress_7d(ring, "POL", {1, 2, 3, 4, 5})
        self.assertEqual(prog["window_days"], 7)
        self.assertEqual(prog["gained"], 2)
        self.assertEqual(prog["lost"], 0)
        self.assertEqual(prog["net"], 2)
        self.assertEqual(prog["stalled_days"], 5)

        # 推送超过 14 天后环形缓存自动裁剪不超过 MAX_SNAPSHOT_DAYS
        for day in range(9, 28):
            ring = FT.record_control_snapshot(7, "GER", 24 * day, {1: "GER", 2: "GER", 3: "GER", 4: "GER", 5: "POL"}, ["POL"], store=ring_store)
        self.assertLessEqual(len(ring), FT.MAX_SNAPSHOT_DAYS)

    def test_10_supply_bottlenecks_four_causes_and_actions(self):
        ctrl = {1: "GER", 2: "GER", 3: "GER", 4: "GER", 5: "GER"}
        p2st = {1: 101, 2: 102, 3: 103, 4: 104, 5: 105}
        load = {
            1: {"prov": 1, "n": 6, "oos_divs": 6, "max_oos_days": 8, "pct": 0.10, "pct_min": 0.10},
            2: {"prov": 2, "n": 5, "oos_divs": 4, "max_oos_days": 5, "pct": 0.30, "pct_min": 0.25},
            3: {"prov": 3, "n": 4, "oos_divs": 3, "max_oos_days": 3, "pct": 0.40, "pct_min": 0.35},
            4: {"prov": 4, "n": 10, "oos_divs": 2, "max_oos_days": 2, "pct": 0.45, "pct_min": 0.40},
            5: {"prov": 5, "n": 2, "oos_divs": 0, "max_oos_days": 0, "pct": 0.95, "pct_min": 0.95},
        }
        bots = FT.diagnose_supply_bottlenecks(
            None,
            "GER",
            ctrl,
            p2st,
            {},
            load_by_prov=load,
            hubs_set={4},
            rails_map={1: 2, 2: 2, 3: 1, 4: 3, 5: 3},
            hdist_map={1: 1, 2: 5, 3: 1, 4: 0, 5: 0},
            reachable_provs={2, 3, 4, 5},  # 省 1 孤立断补
            limit=5,
        )
        by_st = {b["state_id"]: b for b in bots}
        self.assertEqual(len(bots), 4)
        self.assertEqual(by_st[101]["cause"], "hub_cut")
        self.assertEqual(by_st[102]["cause"], "no_nearby_hub")
        self.assertEqual(by_st[103]["cause"], "low_rail_level")
        self.assertNotIn("rail_way", by_st[103]["suggested_action"])
        self.assertIn("supply_node", by_st[103]["suggested_action"])
        self.assertEqual(by_st[104]["cause"], "overstacked")
        self.assertIn("105", by_st[104]["suggested_action"])  # 指向健康安全州 105

    def test_11_air_theatre_summary_strategic_regions_and_idle_rear(self):
        with tempfile.TemporaryDirectory() as td:
            sr_dir = os.path.join(td, "map", "strategicregions")
            os.makedirs(sr_dir, exist_ok=True)
            with open(os.path.join(sr_dir, "5-Western Germany.txt"), "w", encoding="utf-8") as fh:
                fh.write('strategic_region={\n id=5\n name="STRATEGICREGION_5"\n provinces={ 10 11 12 }\n}\n')
            with open(os.path.join(sr_dir, "7-Western Poland.txt"), "w", encoding="utf-8") as fh:
                fh.write('strategic_region={\n id=7\n name="STRATEGICREGION_7"\n provinces={ 20 21 }\n}\n')
            with open(os.path.join(sr_dir, "16-North Sea.txt"), "w", encoding="utf-8") as fh:
                fh.write('strategic_region={\n id=16\n name="STRATEGICREGION_16"\n naval_terrain=water_shallow_sea\n provinces={ 999 }\n}\n')
            regions_data = FT.load_strategic_regions(game_dir=td, force=True)

        self.assertEqual(regions_data["prov_to_region"][20], 7)
        self.assertTrue(regions_data["regions"][16]["is_naval"])

        theatres = [{
            "theatre_id": "POL#1",
            "enemy": "POL",
            "_our_front_provs": {20},
            "_enemy_front_provs": {21},
        }]
        airbases = [
            {"state_id": 64, "state_name": "Brandenburg", "province": 10, "level": 4, "capacity": 800, "current_planes": 200},
            {"state_id": 85, "state_name": "Danzig", "province": 20, "level": 2, "capacity": 400, "current_planes": 100},
        ]
        wings = [
            {"type": "fighter", "planes": 100, "mission": 1, "air_base_state": 85, "air_base_province": 20},
            {"type": "cas", "planes": 80, "mission": 0, "air_base_state": 64, "air_base_province": 10},
            {"type": "fighter", "planes": 100, "mission": 0, "air_base_state": 64, "air_base_province": 10},
            # 运输机停在后方不得误计入闲置作战空军
            {"type": "transport_plane", "planes": 50, "mission": 0, "air_base_state": 64, "air_base_province": 10},
        ]
        summary = FT.summarize_air_theatres(None, "GER", theatres, regions_data=regions_data, airbases=airbases, wings=wings)
        self.assertEqual(len(summary["front_regions"]), 1)
        fr = summary["front_regions"][0]
        self.assertEqual(fr["region_id"], 7)
        self.assertEqual(fr["our_fighters"], 100)
        self.assertFalse(fr["no_cover_alert"])

        idle = summary["idle_rear_wings"]
        self.assertEqual(idle["count"], 2)
        self.assertEqual(idle["total_planes"], 180)
        self.assertEqual(idle["suggested_target_state"], 85)

    def test_12_opportunities_cuts_and_undefended_ports(self):
        # 包围切口测试：省 2 被拿下后截断省 3 的 3 个敌师
        ctrl = {1: "GER", 2: "POL", 3: "POL", 4: "POL"}
        adj = {1: {2}, 2: {1, 3, 4}, 3: {2}, 4: {2}}
        th = SimpleNamespace(
            controllers=ctrl,
            owners=ctrl,
            adj=adj,
            ptype={q: "land" for q in ctrl},
            terrain={1: "plains", 2: "forest", 3: "plains", 4: "urban"},
            enemy_land={2, 3, 4},
            my_divs={1: [1]},
            enemy_divs={2: [11], 3: [12, 13, 14]},
            capitals={4},
            oos={},
            supply={},
            terrain_of=lambda pid: {1: "plains", 2: "forest", 3: "plains", 4: "urban"}.get(pid, "plains"),
        )
        cuts = FT.find_encirclement_opportunities(th, [{"enemy": "POL"}], {2: 85, 3: 86, 4: 10}, min_trapped=2)
        self.assertEqual(len(cuts), 1)
        self.assertEqual(cuts[0]["tiles"], [2])
        self.assertEqual(cuts[0]["traps_enemy_divs"], 3)
        self.assertEqual(cuts[0]["defenders_on_cut"], 1)
        self.assertEqual(cuts[0]["worst_terrain"], "forest")

        # 空防敌港筛选：港口 200 (Lv5, 0 师)、港口 201 (Lv3, 0 师)、港口 202 (Lv8, 有 1 师应过滤)
        static_ports = {
            200: {"province": 200, "state_id": 126, "naval_base": 5},
            201: {"province": 201, "state_id": 127, "naval_base": 3},
            202: {"province": 202, "state_id": 128, "naval_base": 8},
        }
        ports = FT.find_undefended_ports(
            ["ENG"],
            {200: "ENG", 201: "ENG", 202: "ENG"},
            {202: [999]},
            {1},
            static_ports=static_ports,
            centroids={"width": 5632, "centroids": {}},
            limit=3,
        )
        self.assertEqual([p["province"] for p in ports], [200, 201])
        self.assertEqual(ports[0]["naval_base_level"], 5)

    def test_13_milestones_all_three_windows_and_no_false_positives(self):
        fake_g = SimpleNamespace(p=SimpleNamespace(pid=70001), player_tag=lambda: "GER")

        # 1) 普通 1936 和平开局（30 师，离 54 师差 44% > 30%，无 CB/宣称，无海运）-> 0 提醒
        adv_clean = MS.evaluate_milestones(
            fake_g,
            tag="GER",
            brief_ctx={"tag": "GER", "date_ymd": (1936, 3, 1), "at_war": False, "enemies": [], "divisions": 30, "completed_focuses": set()},
            wargoals=[],
            justifying=[{"target": "POL", "days_left": 90}],
            imports_override=[{"resource": "oil", "from": "ROM", "amount": 16}],  # 陆路不算海运
        )
        self.assertEqual(adv_clean, [])

        # 2) 同时命中三大窗口：造宣称剩 25 天 + 海运橡胶 24 + 临近 GER_anschluss (46/54 缺口 14.8%)
        adv_all = MS.evaluate_milestones(
            fake_g,
            tag="GER",
            brief_ctx={"tag": "GER", "date_ymd": (1938, 2, 1), "at_war": False, "enemies": [], "divisions": 46, "completed_focuses": set()},
            wargoals=[],
            justifying=[{"target": "CZE", "days_left": 25}],
            imports_override=[{"resource": "rubber", "from": "INS", "amount": 24}],
        )
        codes = [a["code"] for a in adv_all]
        self.assertEqual(codes, ["PREWAR_CHECKLIST", "SEABORNE_RESOURCE_RISK", "FOCUS_MANPOWER_GATE"])

    def test_14_milestones_dedup_max3_and_token_budget(self):
        raw = [
            {"code": "PREWAR_CHECKLIST", "text": "POL宣称剩20天: 核查前沿机场容量/油料储备/主战区补给上限与保独联军"},
            {"code": "PREWAR_CHECKLIST", "text": "重复条目必须去重"},
            {"code": "SEABORNE_RESOURCE_RISK", "text": "海运依赖(rubber24/oil16): 战时易断航,建议提前建合成炼油厂或切陆路贸易"},
            {"code": "FOCUS_MANPOWER_GATE", "text": "国策门槛`GER_danzig_or_war`差12师(88/100): 可合理排兵或换编跨越门槛"},
            {"code": "EXTRA_4", "text": "第 4 条不得输出"},
        ]
        lines = MS.format_advisories_markdown(raw, max_tokens=70)
        self.assertEqual(len(lines), 1)
        self.assertNotIn("重复条目", lines[0])
        self.assertNotIn("第 4 条", lines[0])
        self.assertLessEqual(MS._estimate_tokens(lines[0]), 70)
        self.assertEqual(MS.format_advisories_markdown([]), [])

    def test_15_turn_brief_token_budget_peace_zero_and_war_under_220(self):
        base_data = {
            "meta": {"date": "1940.01.22", "tag": "GER", "paused": True, "window": {}, "date_source": "clock"},
            "country": {"name": "German Reich", "political_power": 120, "stability": 0.8, "war_support": 0.6, "manpower": 500000, "fuel": 80000, "experience": {"army": 40, "navy": 10, "air": 20}},
            "factories": {"civ_total": 70, "construction_queue_len": 4, "mil_total": 60, "mil_free": 0, "dock_total": 15},
            "states_count": 35,
            "army": {"total_divisions": 114, "unassigned_divisions": 0},
            "focus": {"current": "GER_around_maginot", "name": "Around Maginot"},
            "research": [{"slot": 1, "slot_busy": True, "researching": "artillery2", "percent": 50}],
            "construction": [],
            "production": [],
            "decisions_mine": [],
            "events": [],
            "alerts": [],
            "wargoals": [],
            "justifying": [],
            "war": {"at_war": False, "enemies": [], "combats": []},
            "front_summary": None,
            "advisories": [],
        }

        # 1) 和平期：不携带 front_summary 与 advisories -> 对比裸基线增幅严格为 0 行
        md_peace_base = TE._render_brief_markdown(base_data)
        peace_with_ignored_front = dict(base_data, front_summary={"theatres": [{"theatre_id": "POL#1"}]})
        md_peace_after = TE._render_brief_markdown(peace_with_ignored_front)
        self.assertEqual(md_peace_after.splitlines(), md_peace_base.splitlines())

        # 2) 战时期：满载 4 战区 + 补给瓶颈 + 闲置空军 + 包围切口 + 3 条窗口提醒 -> 总增幅 <= 220 tokens
        war_base = dict(base_data, war={"at_war": True, "enemies": ["POL", "FRA", "BEL", "LUX"], "combats": []})
        md_war_before = TE._render_brief_markdown(war_base)
        front_full = {
            "theatres": [
                {"theatre_id": "POL#1", "region_hint": ["Masovia"], "front_provinces": 18, "our_divs": 50, "enemy_divs_visible": 35, "force_ratio": 1.43, "bubbles": {"green": 3, "yellow": 1, "red": 0, "init": 0}, "red_alerts": [], "progress_7d": {"window_days": 7, "net": 6}},
                {"theatre_id": "FRA#1", "region_hint": ["Alsace-Lorraine"], "front_provinces": 7, "our_divs": 24, "enemy_divs_visible": 42, "force_ratio": 0.57, "bubbles": {"green": 0, "yellow": 1, "red": 2, "init": 0}, "red_alerts": [{"province": 9503, "stop_attack_hint": True}], "progress_7d": {"window_days": 7, "net": -1}},
                {"theatre_id": "BEL#1", "region_hint": ["Wallonie"], "front_provinces": 4, "our_divs": 12, "enemy_divs_visible": 10, "force_ratio": 1.2, "bubbles": {"green": 0, "yellow": 0, "red": 0, "init": 1}, "red_alerts": [], "progress_7d": {"window_days": 0, "net": 0}},
                {"theatre_id": "LUX#1", "region_hint": ["Luxembourg"], "front_provinces": 2, "our_divs": 4, "enemy_divs_visible": 1, "force_ratio": 4.0, "bubbles": {"green": 0, "yellow": 0, "red": 0, "init": 0}, "red_alerts": [], "progress_7d": {"window_days": 7, "net": 0}},
            ],
            "top_supply_bottleneck": {"state_id": 85, "state_name": "Danzig", "oos_divs": 6, "max_oos_days": 4, "cause": "low_rail_level", "rail_min_level": 1},
            "idle_rear_wings": {"count": 5, "total_planes": 500, "suggested_target_state": 64},
            "top_encirclement_cut": {"enemy": "POL", "tiles": [3547, 3295], "traps_enemy_divs": 5, "defenders_on_cut": 1, "worst_terrain": "plains"},
        }
        adv_full = [
            {"code": "PREWAR_CHECKLIST", "text": "HOL宣称剩20天: 核查前沿机场/油料/补给与保独"},
            {"code": "SEABORNE_RESOURCE_RISK", "text": "海运依赖(rubber24): 提前建炼油厂或切陆路"},
            {"code": "FOCUS_MANPOWER_GATE", "text": "国策门槛`GER_danzig_or_war`差10师(90/100)"},
        ]
        front_lines = FT.format_brief_section(front_full)
        adv_lines = MS.format_advisories_markdown(adv_full)
        self.assertLessEqual(TE._estimate_tokens("\n".join(front_lines)), 150)
        self.assertLessEqual(TE._estimate_tokens("\n".join(adv_lines)), 70)

        war_after = dict(war_base, front_summary=front_full, advisories=adv_full)
        md_war_after = TE._render_brief_markdown(war_after)
        delta_tokens = TE._estimate_tokens(md_war_after) - TE._estimate_tokens(md_war_before)
        self.assertGreater(delta_tokens, 0)
        self.assertLessEqual(delta_tokens, 220)

    def test_16_inspect_topic_front_topology_and_compact_mcp_contract(self):
        self.assertIn("front_topology", TE.ALLOWED_INSPECT_TOPICS)
        # 严格遵守测试导入红线：按 server + tools.compact 导入，绝不使用 mcp.tools.*
        import server as MCP  # noqa: E402
        tmap = {t["name"]: t for t in MCP.TOOLS}
        insp_tool = tmap["hoi4_inspect"]
        self.assertIn("front_topology", insp_tool["description"])
        q_props = insp_tool["inputSchema"]["properties"]["queries"]["items"]["properties"]
        for k in ("enemy_tag", "include_cuts", "include_ports", "max_theatres"):
            self.assertIn(k, q_props)

        # 端到端通过 turnengine.inspect_topics 调用 front_topology
        fake_resp = {"ok": True, "at_war": True, "theatres": [{"theatre_id": "POL#1"}]}
        with mock.patch.object(FT, "inspect_front_topology", return_value=fake_resp) as m_insp:
            res = TE.inspect_topics(
                SimpleNamespace(),
                [{"topic": "front_topology", "enemy_tag": "POL", "include_cuts": False, "max_theatres": 3}],
                tag="GER",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["results"][0]["topic"], "front_topology")
        self.assertEqual(res["results"][0]["data"], fake_resp)
        m_insp.assert_called_once_with(
            mock.ANY,
            tag="GER",
            enemy_tag="POL",
            include_cuts=False,
            include_ports=True,
            max_theatres=3,
        )

    def test_17_maritime_war_capital_homeland_anchors_major_ports_and_air(self):
        # 场景：GER 首都位于欧洲省 1（本土 1-2，2 为沿海港口）；另有一处远离本土的海外殖民地省 90
        # 敌国：ENG(Major) 港口省 10 (距本土 200km, Lv5)、INS(Minor) 港口省 91 (距殖民地 50km, 距本土 10000km, Lv6)
        ctrl = {1: "GER", 2: "GER", 90: "GER", 10: "ENG", 11: "ENG", 91: "INS"}
        adj = {
            1: {2}, 2: {1, 50}, 50: {2, 10}, 10: {50, 11}, 11: {10},
            90: {51}, 51: {90, 91}, 91: {51},
        }
        ptype = {1: "land", 2: "land", 90: "land", 10: "land", 11: "land", 91: "land", 50: "sea", 51: "sea"}
        st2p = {64: [1, 2], 335: [90], 126: [10, 11], 672: [91]}
        static_ports = {
            2: {"province": 2, "state_id": 64, "naval_base": 5},
            10: {"province": 10, "state_id": 126, "naval_base": 5},
            91: {"province": 91, "state_id": 672, "naval_base": 6},
        }
        cents = {
            "width": 5632,
            "centroids": {
                1: [100.0, 500.0], 2: [110.0, 500.0],
                10: [130.0, 500.0], 11: [135.0, 500.0],
                90: [2500.0, 1200.0], 91: [2505.0, 1200.0],
            },
        }
        fake_g = SimpleNamespace(_c=lambda tag=None: SimpleNamespace(capital_state=64))
        anchors = FT._capital_homeland_anchors(fake_g, "GER", ctrl, adj, ptype, st2p, static_ports=static_ports)
        self.assertEqual(anchors, {2})

        ports = FT.find_undefended_ports(
            ["ENG", "INS"],
            ctrl,
            {},
            anchors,
            major_enemies={"ENG"},
            static_ports=static_ports,
            centroids=cents,
            limit=3,
        )
        self.assertGreaterEqual(len(ports), 2)
        self.assertEqual(ports[0]["enemy"], "ENG")
        self.assertTrue(ports[0]["is_major"])
        self.assertEqual(ports[0]["province"], 10)

        regions_data = {
            "prov_to_region": {1: 7, 2: 6, 10: 1, 11: 1, 90: 158, 91: 158},
            "regions": {
                1: {"name": "Southern England", "is_naval": False},
                6: {"name": "North-West Germany", "is_naval": False},
                7: {"name": "Western Germany", "is_naval": False},
                158: {"name": "Sunda Islands", "is_naval": False},
            },
        }
        airbases = [
            {"state_id": 64, "state_name": "North Coast", "province": 2, "level": 5, "capacity": 1000, "current_planes": 200},
            {"state_id": 335, "state_name": "Java", "province": 90, "level": 5, "capacity": 1000, "current_planes": 0},
        ]
        wings = [
            {"type": "fighter", "planes": 100, "mission": 0, "air_base_state": 50, "air_base_province": 1, "target_region": None},
        ]
        air_sum = FT.summarize_air_theatres(
            None,
            "GER",
            [],
            regions_data=regions_data,
            airbases=airbases,
            wings=wings,
            ctrl_map=ctrl,
            enemies=["ENG", "INS"],
            major_enemies={"ENG"},
            homeland_anchors=anchors,
            centroids=cents,
        )
        fr_ids = [r["region_id"] for r in air_sum["front_regions"]]
        self.assertIn(1, fr_ids)
        self.assertEqual(air_sum["idle_rear_wings"]["suggested_target_state"], 64)

    def test_18_air_summary_uses_target_region_not_base_region(self):
        theatres = [{
            "theatre_id": "FRA#1",
            "_our_front_provs": {100},
            "_enemy_front_provs": {200},
        }]
        regions_data = {
            "prov_to_region": {100: 19, 200: 19, 300: 7},
            "regions": {
                19: {"name": "Northern France", "is_naval": False},
                7: {"name": "Western Germany", "is_naval": False},
            },
        }
        airbases = [
            {"state_id": 50, "state_name": "Rhineland", "province": 300, "level": 4, "capacity": 800, "current_planes": 200},
        ]
        wings = [
            {
                "type": "fighter",
                "planes": 200,
                "mission": 1,
                "air_base_state": 50,
                "air_base_province": 300,
                "target_region": 19,
            },
        ]
        air_sum = FT.summarize_air_theatres(
            None, "GER", theatres, regions_data=regions_data, airbases=airbases, wings=wings
        )
        self.assertEqual(len(air_sum["front_regions"]), 1)
        r19 = air_sum["front_regions"][0]
        self.assertEqual(r19["region_id"], 19)
        self.assertEqual(r19["our_fighters"], 200)
        self.assertEqual(r19["active_wings"], 1)
        self.assertFalse(r19["no_cover_alert"])

    def test_19_build_theatres_includes_connected_ally_front_and_ignores_distant_ally(self):
        ctrl = {1: "GER", 2: "SLO", 3: "POL", 90: "ITA", 91: "ENG"}
        adj = {1: {2}, 2: {1, 3}, 3: {2}, 90: {91}, 91: {90}}
        ptype = {q: "land" for q in ctrl}
        p2st = {1: 64, 2: 70, 3: 88, 90: 271, 91: 550}
        res = FT.build_theatres(
            "GER",
            ["POL", "ENG"],
            ctrl,
            adj,
            ptype,
            p2st,
            my_divs_by_prov={2: [101, 102]},
            enemy_divs_by_prov={3: [201], 91: [301]},
            combats_list=[],
            snapshot_ring=[],
            ally_tags={"SLO", "ITA"},
        )
        enemies_found = [t["enemy"] for t in res]
        self.assertEqual(enemies_found, ["POL"])
        self.assertTrue(res[0]["via_ally"])
        self.assertEqual(res[0]["via_ally_provinces"], 1)
        self.assertEqual(res[0]["our_divs"], 2)


if __name__ == "__main__":
    unittest.main()
