# -*- coding: utf-8 -*-
"""2026-12-05 实战复盘工具层缺陷修复回归测试（T1-T10 + 装甲军防蹲坑隔离）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CALLING = os.path.join(ROOT, "calling")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if CALLING not in sys.path:
    sys.path.insert(0, CALLING)


class TestPostmortemFixes20261205(unittest.TestCase):
    # ------------------------------------------------------------------ T1
    def test_t1_railway_error_hint_and_topology_advice(self):
        import front_topology as FT
        from domains.economy_build import EconomyBuildMixin

        ctrl = {1: "GER", 2: "GER"}
        p2st = {1: 101, 2: 102}
        load = {
            1: {"prov": 1, "n": 4, "oos_divs": 3, "max_oos_days": 5, "pct": 0.25, "pct_min": 0.20},
            2: {"prov": 2, "n": 1, "oos_divs": 0, "max_oos_days": 0, "pct": 0.95, "pct_min": 0.95},
        }
        bots = FT.diagnose_supply_bottlenecks(
            None, "GER", ctrl, p2st, {},
            load_by_prov=load,
            hubs_set={1, 2},
            rails_map={1: 1, 2: 3},
            hdist_map={1: 0, 2: 0},
            reachable_provs={1, 2},
        )
        self.assertEqual(len(bots), 1)
        self.assertEqual(bots[0]["cause"], "low_rail_level")
        self.assertNotIn("rail_way", bots[0]["suggested_action"])
        self.assertIn("supply_node", bots[0]["suggested_action"])

        class _FakeEcon(EconomyBuildMixin):
            def _load_buildings(self):
                self._bld_by_key = {"supply_node": {"id": 99}}

            def _c(self, tag=None):
                return mock.MagicMock(tag="GER")

        with self.assertRaises(KeyError) as ctx:
            _FakeEcon().add_construction(64, "rail_way")
        self.assertIn("CRailwayProductionLine", str(ctx.exception))

    # ------------------------------------------------------------------ T4
    def test_t4_live_side_provinces_zero_ctrl_no_static_fallback(self):
        import armyops_win as AW
        import mapdata as MD

        class _FakeG:
            p = None

            def player_tag(self):
                return "GER"

        with mock.patch.object(AW, "owned_provinces", side_effect=lambda g, t: {1: [10, 11]} if t == "GER" else {2: [20, 21]}), \
             mock.patch.object(MD, "province_controller_map", return_value={10: "GER", 11: "GER", 20: "ITA", 21: "HUN"}):
            mine, theirs, _ = AW._live_side_provinces(_FakeG(), "GER", "ROM")
        self.assertEqual(mine, {10, 11})
        # ROM 实控 0 省，绝不回退静态 owned_provinces {20, 21}
        self.assertEqual(theirs, set())

    # ------------------------------------------------------------------ T5
    def test_t5_templedit_support_compact_replace_cap_and_country_pool(self):
        import templedit as TE

        arr_5 = {
            "data": 0x100000, "cap": 5, "size": 5, "dims": (1, 5),
            "ptrs": [0x11, 0x22, 0x33, 0x44, 0x55],
            "names": ["anti_air", "anti_tank", "logistics_company", "armored_maintenance", "field_hospital"],
        }
        country_pool = {
            "anti_air": 0x11,
            "anti_tank": 0x22,
            "logistics_company": 0x33,
            "armored_maintenance": 0x44,
            "field_hospital": 0x55,
            "armored_engineer": 0x99,
        }
        with mock.patch.object(TE, "country_subunit_pool", return_value=country_pool):
            # 1) 满 5 槽直接加第 6 个 -> 清晰拒绝
            slots_bad, err_bad = TE._pe_plan(mock.MagicMock(), arr_5, {"armored_engineer": 1}, "support", tag="GER")
            self.assertIsNone(slots_bad)
            self.assertIn("slots full (5/5", str(err_bad))

            # 2) 满 5 槽单步替换（anti_tank: 0, armored_engineer: 1）-> 先删后加成功，使用本国权威指针 0x99
            slots_ok, info_ok = TE._pe_plan(
                mock.MagicMock(), arr_5, {"anti_tank": 0, "armored_engineer": 1}, "support", tag="GER"
            )
            self.assertIsNotNone(slots_ok)
            self.assertEqual(len(slots_ok), 5)
            self.assertIn(0x99, slots_ok)
            self.assertNotIn(0x22, slots_ok)
            self.assertEqual(info_ok["pool_source"], "country_deployment_pool")
            self.assertIn("armored_engineer", info_ok["after"])
            self.assertNotIn("anti_tank", info_ok["after"])

            # 3) 未解锁兵种（不在本国权威池中）-> 精准报错
            slots_lock, err_lock = TE._pe_plan(
                mock.MagicMock(), arr_5, {"anti_tank": 0, "signal_company": 1}, "support", tag="GER"
            )
            self.assertIsNone(slots_lock)
            self.assertIn("not unlocked", str(err_lock))

        # 确认 PE_DATA_SPAN 覆盖 0xBF18E0 读写的 +0x244 且不越过 +0x270 句柄偏移
        self.assertGreaterEqual(TE.PE_DATA_SPAN, 0x248)
        self.assertLessEqual(TE.PE_DATA_OFF + TE.PE_DATA_SPAN, 0x270)

    # ------------------------------------------------------------------ T6
    def test_t6_housekeep_divisions_skips_non_border_enemy(self):
        from housekeep import HousekeepMixin
        import armyops_win as AW
        import divreserve as DR
        import movemicro

        class _FakeHK(HousekeepMixin):
            def __init__(self):
                self.called_bp = []

            def unassigned_divisions(self, tag=None):
                return []

            def order_groups(self, tag=None):
                return {"groups": [{"ptr": "0x100000", "is_army_group": False, "divisions": 12, "leader_ptr": "0x200000"}]}

            def available_generals(self, tag=None):
                return {"generals": []}

            def wartime_status(self):
                return {"enemies": ["AST", "CAN"]}

            def activate_army_battleplans(self, enemy, tag=None, armies=None):
                self.called_bp.append((enemy, armies))
                return {"ok": True, "enemy": enemy}

        g = _FakeHK()
        with mock.patch.object(movemicro, "_load_front_state", return_value={"directives": {}}), \
             mock.patch.object(DR, "is_protected_army", return_value=(False, None)), \
             mock.patch.object(AW, "orders", return_value=[]), \
             mock.patch.object(AW, "fronts_towards", return_value=[]):
            res = g.housekeep_divisions("GER")
        self.assertTrue(res["ok"])
        self.assertEqual(g.called_bp, [])
        self.assertEqual(res["battleplans"]["skipped"], "no_land_border_with_any_enemy")

        # 若列表中第 2 个敌国 SOV 有陆地前线而第 1 个 AST 无前线，应自动选 SOV
        g2 = _FakeHK()
        g2.wartime_status = lambda: {"enemies": ["AST", "SOV"]}
        with mock.patch.object(movemicro, "_load_front_state", return_value={"directives": {}}), \
             mock.patch.object(DR, "is_protected_army", return_value=(False, None)), \
             mock.patch.object(AW, "orders", return_value=[]), \
             mock.patch.object(AW, "fronts_towards", side_effect=lambda _g, e, _t=None: [{"border_provinces": [1, 2, 3]}] if e == "SOV" else []):
            res2 = g2.housekeep_divisions("GER")
        self.assertTrue(res2["ok"])
        self.assertEqual(len(g2.called_bp), 1)
        self.assertEqual(g2.called_bp[0][0], "SOV")

    # ------------------------------------------------------------------ T8
    def test_t8_clausewitz_serve_win32_inprocess_no_execv(self):
        import clausewitz as CW

        fake_srv = mock.MagicMock()
        args = mock.MagicMock(compact=True)
        with mock.patch.object(sys, "platform", "win32"), \
             mock.patch.dict(sys.modules, {"server": fake_srv}), \
             mock.patch.object(os, "execv", side_effect=AssertionError("must not call os.execv on win32")):
            old_argv = list(sys.argv)
            try:
                rc = CW.cmd_serve(args)
            finally:
                sys.argv = old_argv
        self.assertEqual(rc, 0)
        fake_srv.main.assert_called_once()

    # ------------------------------------------------------------------ 装甲防蹲坑 + T2
    def test_deploy_to_border_skips_armor_for_hubs_and_splits_t2_counts(self):
        from micro import pathing as P
        import divreserve as DR
        import mapdata as MD
        import unitorders as UO
        from micro import front_state as FS

        # 3 个师：0x1001 装甲师在后方(3)，0x1002 步兵师在后方(3)，0x1003 步兵师已在边境(1)
        divs_all = [0x1001, 0x1002, 0x1003]
        prov_map = {0x1001: 3, 0x1002: 3, 0x1003: 1}
        tmpl_map = {0x1001: "中型坦克师1940A型", 0x1002: "Infanterie-Division", 0x1003: "Infanterie-Division"}

        class _FakeP:
            def u64(self, addr):
                return addr - DR.CDIV_TEMPLATE

        class _FakeG:
            _inj = object()
            p = _FakeP()

            def player_tag(self):
                return "GER"

            def order_groups(self, tag=None):
                return {"groups": []}

        moved_log = []

        def _fake_move(_g, d, dst, _flags, _eb):
            moved_log.append((d, dst))
            return True, 0x999, [dst], None, False

        owners = {1: "GER", 2: "GER", 3: "GER", 9: "SOV"}
        adj = {1: [2, 9], 2: [1, 3], 3: [2], 9: [1]}
        ptype = {1: "land", 2: "land", 3: "land", 9: "land"}

        with mock.patch.object(P, "_resolve", return_value=list(divs_all)), \
             mock.patch.object(DR, "filter_out", return_value=(list(divs_all), [])), \
             mock.patch.object(DR, "template_name", side_effect=lambda _g, t: tmpl_map.get(t, "")), \
             mock.patch.object(P, "_border_provinces", return_value=[1]), \
             mock.patch.object(P, "_allowed_tags", return_value={"GER"}), \
             mock.patch.object(P, "_alloc_errbuf", return_value=0x1000), \
             mock.patch.object(P, "_run_move", side_effect=_fake_move), \
             mock.patch.object(FS, "_front_state", return_value={"reserve_hubs": [2]}), \
             mock.patch.object(MD, "province_owner_map", return_value=(owners, {})), \
             mock.patch.object(MD, "build_adjacency", return_value=adj), \
             mock.patch.object(MD, "load_definitions", return_value=({}, ptype)), \
             mock.patch.object(UO, "province_of", side_effect=lambda _g, d: prov_map[d]):
            res = P.deploy_to_border(_FakeG(), "SOV", include_unassigned=False, fill_reserve_hubs=True)

        self.assertTrue(res["ok"])
        # 装甲师 0x1001 绝不被拉去枢纽省 2 蹲坑，只去边境省 1；步兵师 0x1002 可去枢纽省 2
        self.assertIn((0x1002, 2), moved_log)
        self.assertIn((0x1001, 1), moved_log)
        self.assertNotIn((0x1001, 2), moved_log)
        # T2 语义拆分
        self.assertEqual(res["divisions_already_on_border"], 1)
        self.assertEqual(res["divisions_dispatched_to_hubs"], 1)
        self.assertEqual(res["divisions_dispatched_to_border"], 1)
        self.assertEqual(res["divisions_deployed"], 3)
        self.assertIn("in_transit_to_border=1", res["deployment_status_note"])

    # ------------------------------------------------------------------ autopilot 角色隔离
    def test_autopilot_tick_divisions_respects_divreserve_protected_army(self):
        import autopilot as AP
        import divreserve as DR

        merged_targets = []

        class _FakeG:
            def unassigned_divisions(self, tag=None):
                return [{"ptr": "0x5001", "template": "Infanterie-Division"}]

            def order_groups(self, tag=None):
                return {
                    "groups": [
                        {"ptr": "0x70000", "name": "第7集团军", "is_army_group": False, "divisions": 12, "leader_ptr": "0x1"},
                        {"ptr": "0x20000", "name": "第2集团军", "is_army_group": False, "divisions": 18, "leader_ptr": "0x2"},
                    ]
                }

            def add_divisions_to_army(self, og, divisions=None, tag=None):
                merged_targets.append(hex(og))
                return {"ok": True}

        st = {"army_roles": {}}
        st_cfg = {
            "divisions": {
                "enabled": True,
                "auto_deploy": False,
                "assign_strategy": {"strategy": "single_pool", "params": {"max_per_army": 24}},
                "general_strategy": {"strategy": "none", "params": {}},
            }
        }
        with mock.patch.object(
            DR, "is_protected_army",
            side_effect=lambda _g, og, _t=None: (True, "role:spearhead") if int(og) == 0x70000 else (False, None),
        ):
            AP._tick_divisions(_FakeG(), st, st_cfg, {"tag": "GER"}, dry_run=False)
        # 只能并入普通填线军 0x20000，严禁污染 spearhead 第7集团军 0x70000
        self.assertEqual(merged_targets, ["0x20000"])

    # ------------------------------------------------------------------ T3 + 锁定师扣除
    def test_t3_plan_front_allocation_wartime_not_suicidal_and_deducts_protected(self):
        import macros as MC
        import diplomacy as DIP
        import staff_supply as SS
        import divreserve as DR

        dep_calls = []

        class _FakeG:
            def player_tag(self):
                return "GER"

            def date(self):
                return {"text": "1942.02.27"}

            def divisions(self, tag=None, limit=1):
                if tag == "GER":
                    return {"count": 108}
                return {"count": 200}

            def deploy_to_border(self, tgt, **kw):
                dep_calls.append((tgt, kw))
                return {"ok": True, "divisions_deployed": 50}

        fake_diplo = {
            "total_enemy_divisions_est": 890,  # 27 国全球联军 -> force_ratio = 0.12 < 0.45
            "co_belligerents": ["SOV", "USA", "ENG"],
            "co_belligerent_borders": [],
            "guaranteed_by": [],
            "diplomatic_blockers": ["already at war with SOV"],
            "diplomatic_warnings": [],
        }
        with mock.patch.object(DIP, "war_escalation_forecast", return_value=fake_diplo), \
             mock.patch.object(DIP, "divisions_on_border", return_value={"border_provinces": 30, "divisions_on_border": 14}), \
             mock.patch.object(SS, "front_budget", return_value={"capacity": 79.0}), \
             mock.patch.object(DR, "protected_division_ptrs", return_value={i: {"role": "spearhead"} for i in range(18)}):
            res = MC.plan_front_allocation(_FakeG(), "SOV", execute=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["executed"])
            self.assertEqual(res["verdict"], "risky")
            self.assertEqual(res["protected_divisions"], 18)
            self.assertEqual(res["line_pool_divisions"], 90)
            self.assertEqual(len(dep_calls), 1)
            self.assertFalse(dep_calls[0][1].get("fill_reserve_hubs"))

            # 和平态下同等悬殊比值依然判 suicidal 并拒绝 execute
            peace_diplo = dict(fake_diplo, diplomatic_blockers=[])
            with mock.patch.object(DIP, "war_escalation_forecast", return_value=peace_diplo):
                res_p = MC.plan_front_allocation(_FakeG(), "SOV", execute=True)
            self.assertFalse(res_p["ok"])
            self.assertEqual(res_p["verdict"], "suicidal")
            self.assertEqual(res_p["blocked_by"], "suicidal_allocation")

    # ------------------------------------------------------------------ T7 + T10
    def test_t7_ack_budget_force_override_and_t10_front_collapse(self):
        import reddots as RD
        import autopilot as AP

        class _FakeG:
            p = mock.MagicMock(pid=99901)

            def player_tag(self):
                return "GER"

        g = _FakeG()
        RD.reset_state(g, persist=False)

        # 1) T7: 同日已用满 4 次配额 -> 普通 ack 被拦，force=True 破死锁且限 <=7 天
        fake_ev = {
            "ok": True, "tag": "GER", "date": "1941.11.23", "date_raw": 24 * 5000,
            "at_war": True, "has_blocking": True, "blocking_count": 1,
            "blocking": [{"code": "PP_CAP", "tier": 1, "signature": "PP_CAP:500", "detail": {}}],
            "acked": [], "advisory": [], "guard": {},
        }
        st = RD._get_state(g)
        st["daily_ack_log"]["5000"] = ["A", "B", "C", "D"]
        with mock.patch.object(RD, "evaluate", return_value=fake_ev):
            r_blk = RD.ack(g, "PP_CAP", "等下周换动员法需要留点", snooze_days=30, force=False, persist=False)
            self.assertFalse(r_blk["ok"])
            self.assertEqual(r_blk["blocked_by"], "ack_budget_exceeded")

            r_ok = RD.ack(g, "PP_CAP", "同日爆发和会事件导致冻结,强行解死锁", snooze_days=30, force=True, persist=False)
            self.assertTrue(r_ok["ok"])
            self.assertTrue(r_ok["budget_override"])
            self.assertLessEqual(r_ok["acked"]["snooze_days"], int(RD.CONFIG["strict_max_snooze_days"]))
            self.assertIn("max_acks_per_day", r_ok["rules_hint"])

        # 2) T10: 战线 7 日净丢 12 省 -> reddots & autopilot 均触发 FRONT_COLLAPSE
        ring = []
        with mock.patch.object(RD, "_read_controlled_land_count", side_effect=[300, 296, 288]):
            f1 = RD._check_territory_loss(g, "GER", 24 * 100, ring)
            self.assertFalse(f1["triggered"])
            f2 = RD._check_territory_loss(g, "GER", 24 * 103, ring)
            self.assertFalse(f2["triggered"])
            f3 = RD._check_territory_loss(g, "GER", 24 * 106, ring)
            self.assertTrue(f3["triggered"])
            self.assertEqual(f3["loss_7d"], 12)
            self.assertEqual(f3["step_loss"], 8)

        # 读档日期倒退 -> 自动重置环不误触发
        with mock.patch.object(RD, "_read_controlled_land_count", return_value=200):
            f_back = RD._check_territory_loss(g, "GER", 24 * 50, ring)
            self.assertFalse(f_back["triggered"])

        # autopilot check_kernel_floor 战时失地触发 war_or_peace 不可关闭熔断
        st_ap = {
            "active": True,
            "profile": {
                "tag": "GER",
                "kernel_floor": {"max_autopilot_days": 180, "heartbeat_days": 90, "no_progress_limit": 3},
                "phases": [{"profile": {"events": {"strategy": {"strategy": "auto_trivial"}}, "fuel": {}, "pp_policy": {}, "interrupts_extra": {"on_pp_near_cap": False}}}],
            },
            "current_phase_index": 0,
            "territory_ring": [[100, 24 * 100, 300]],
        }
        ctx = {"tag": "GER", "at_war": True, "date_raw": 24 * 105, "political_power": 100.0}
        with mock.patch.object(AP, "classify_pending_events", return_value=[]), \
             mock.patch.object(RD, "_read_controlled_land_count", return_value=285):
            trigs = AP.check_kernel_floor(g, st_ap, ctx=ctx)
        self.assertTrue(any(t["floor"] == "war_or_peace" and "FRONT_COLLAPSE" in t["detail"] for t in trigs))


if __name__ == "__main__":
    unittest.main()
