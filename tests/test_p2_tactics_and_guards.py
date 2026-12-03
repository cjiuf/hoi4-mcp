"""P2 综合离线单元测试：单线程矛头隔离、空降突袭状态机、产线平滑换线护栏、静态装甲预警与 Plan DSL。

严格遵守红线：
  - 100% 离线零进程依赖（无需 hoi4.exe，0 注入）；
  - 绝不导入 `mcp.tools.*`（如需校验契约仅用 `server`）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CALLING = os.path.join(ROOT, "calling")
MCP_DIR = os.path.join(ROOT, "mcp")
for _d in (CALLING, MCP_DIR, ROOT):
    if _d not in sys.path:
        sys.path.insert(0, _d)

import divreserve as DR  # noqa: E402
import macros as MC  # noqa: E402
import paradrop_sm as PSM  # noqa: E402
import ragemicro as RM  # noqa: E402
import turnengine as TE  # noqa: E402
import turnloop as TL  # noqa: E402
from micro import tactics as MT  # noqa: E402


class _FakeArmyGame:
    """最小集团军/师桩，用于验证 divreserve 角色持久化、过滤与矛头调度。"""

    def __init__(self, groups=None, tag="GER"):
        self._tag = tag
        self._groups = groups or []
        self.p = SimpleNamespace(pid=42424)

    def player_tag(self):
        return self._tag

    def order_groups(self, tag=None):
        return {"groups": list(self._groups)}


class TestP2TacticsAndGuards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.roles_path = os.path.join(self._tmp.name, "army_roles.json")
        self.para_path = os.path.join(self._tmp.name, "paradrop_assault.json")
        self._orig_roles_path = DR.ARMY_ROLES_PATH
        self._orig_para_path = PSM.PARADROP_SM_PATH
        DR.ARMY_ROLES_PATH = self.roles_path
        PSM.PARADROP_SM_PATH = self.para_path

    def tearDown(self):
        DR.ARMY_ROLES_PATH = self._orig_roles_path
        PSM.PARADROP_SM_PATH = self._orig_para_path
        self._tmp.cleanup()

    # ============================================================== P2.1 单线程填线与矛头隔离
    def test_01_army_role_persistence_and_validation(self):
        g = _FakeArmyGame([
            {"ptr": "0x1000", "handle": [53, 1], "name": "1. Panzerarmee", "divisions": 6, "division_ptrs": ["0xA1", "0xA2"]},
            {"ptr": "0x2000", "handle": [53, 2], "name": "2. Armee", "divisions": 24, "division_ptrs": ["0xB1"]},
            {"ptr": "0x3000", "handle": [53, 3], "name": "Guard Army", "divisions": 4, "division_ptrs": ["0xC1"]},
        ])
        bad = DR.set_army_role(g, "0x1000", "invalid_role")
        self.assertFalse(bad["ok"])

        r1 = DR.set_army_role(g, "0x1000", "spearhead")
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["protected_from_line_fill"])
        self.assertEqual(r1["army_key"], "h:53:1")

        r3 = DR.set_army_role(g, "0x3000", "manual")
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["protected_from_line_fill"])

        self.assertEqual(DR.army_role_of(g, 0x1000), "spearhead")
        self.assertEqual(DR.army_role_of(g, 0x2000), "line_holder")
        self.assertEqual(DR.army_role_of(g, 0x3000), "manual")

        self.assertEqual(DR.is_protected_army(g, 0x1000), (True, "role:spearhead"))
        self.assertEqual(DR.is_protected_army(g, 0x3000), (True, "role:manual"))

    def test_02_filter_out_isolates_spearhead_and_manual_divisions(self):
        g = _FakeArmyGame([
            {"ptr": "0x1000", "handle": [53, 1], "name": "Panzer", "divisions": 2, "division_ptrs": [0xA1, 0xA2]},
            {"ptr": "0x2000", "handle": [53, 2], "name": "Line", "divisions": 2, "division_ptrs": [0xB1, 0xB2]},
            {"ptr": "0x3000", "handle": [53, 3], "name": "Manual", "divisions": 1, "division_ptrs": [0xC1]},
        ])
        DR.set_army_role(g, "0x1000", "spearhead")
        DR.set_army_role(g, "0x3000", "manual")

        with mock.patch.object(DR, "is_paradrop_division", return_value=(False, None)):
            kept, skipped = DR.filter_out(g, [0xA1, 0xA2, 0xB1, 0xB2, 0xC1], tag="GER")
        self.assertEqual(kept, [0xB1, 0xB2])
        reasons = {s["division"]: s["reason"] for s in skipped}
        self.assertEqual(reasons[hex(0xA1)], "role:spearhead")
        self.assertEqual(reasons[hex(0xC1)], "role:manual")

    def test_03_ragemicro_independent_thread_is_disabled(self):
        rm = RM.RageMicro(SimpleNamespace())
        self.assertFalse(rm.start())
        self.assertFalse(rm.running())
        self.assertIn("deprecated", rm.stats.get("last_reason", ""))

    def test_04_spearhead_task_lifecycle_and_tactical_step_uses_doctrine_cut(self):
        g = _FakeArmyGame([
            {"ptr": "0x1000", "handle": [53, 1], "name": "Panzer", "divisions": 2, "division_ptrs": [0xA1, 0xA2]},
        ])
        t_res = DR.set_spearhead_task(g, "0x1000", "POL", mode="encircle", max_tiles=2)
        self.assertTrue(t_res["ok"])
        self.assertEqual(DR.army_role_of(g, 0x1000), "spearhead")

        # 构造单格割包拓扑：省 1 (我方矛头2师) -> 切口省 2 (敌1弱师) -> 截断省 3 (敌3师)，首都省 4 接在省 2 另一侧
        ctrl = {1: "GER", 2: "POL", 3: "POL", 4: "POL"}
        adj = {1: {2}, 2: {1, 3, 4}, 3: {2}, 4: {2}}
        ptype = {q: "land" for q in ctrl}
        terrain = {q: "plains" for q in ctrl}
        sp_rows = [
            {"ptr": 0xA1, "prov": 1, "moving": False, "org_pct": 0.95, "str_pct": 0.98, "str": 220.0, "oos": 0, "army_role": "spearhead", "army_ptr": 0x1000, "army_key": "h:53:1"},
            {"ptr": 0xA2, "prov": 1, "moving": False, "org_pct": 0.90, "str_pct": 0.95, "str": 210.0, "oos": 0, "army_role": "spearhead", "army_ptr": 0x1000, "army_key": "h:53:1"},
        ]
        st = {
            "target_tag": "POL",
            "owners": ctrl,
            "adj": adj,
            "ptype": ptype,
            "terrain": terrain,
            "own_tags": {"GER"},
            "enemy_provs": {2, 3, 4},
            "ours": [],  # 普通填线军为空，验证矛头完全不依赖 st["ours"]
            "spearhead_rows": sp_rows,
            "theirs_by": {2: [{"org_pct": 0.4, "str": 80.0}], 3: [{"org_pct": 0.8, "str": 100.0}] * 3},
        }
        fake_th = SimpleNamespace(
            g=g,
            p=SimpleNamespace(i64=lambda _a: 0, i32=lambda _a: 0),
            controllers=ctrl,
            owners=ctrl,
            adj=adj,
            ptype=ptype,
            terrain=terrain,
            rivers=set(),
            enemy_land={2, 3, 4},
            my_divs={1: [0xA1, 0xA2]},
            enemy_divs={2: [0xE1], 3: [0xE2, 0xE3, 0xE4]},
            div_prov={0xA1: 1, 0xA2: 1},
            capitals={4},
            oos={},
            supply={},
            digin={},
            width_of=lambda _d: 20.0,
            terrain_of=lambda _q: "plains",
            river=lambda _a, _b: None,
        )
        import doctrine
        with mock.patch.object(doctrine, "Theatre", return_value=fake_th), \
             mock.patch.object(doctrine, "division_width", return_value=20.0):
            res = MT.spearhead_tactical_step(g, st, dry_run=True)

        self.assertTrue(res["ok"])
        self.assertEqual(res["orders"], 2)
        self.assertEqual(res["tasks"][0]["target_tiles"], [2])
        self.assertEqual(res["tasks"][0]["cut_trapped"], 3)
        self.assertTrue(all(m["to"] == 2 and m["kind"] == "spearhead_attack" for m in res["tasks"][0]["moves"]))

        # 清除矛头任务并重置角色
        clr = DR.clear_spearhead_task(g, "0x1000", reset_role=True)
        self.assertTrue(clr["ok"])
        self.assertEqual(DR.army_role_of(g, 0x1000), "line_holder")
        self.assertEqual(DR.get_spearhead_tasks(g), [])

    # ============================================================== P2.2 空降突袭状态机 + 强制停表
    def test_05_paradrop_sm_arm_readiness_and_trigger(self):
        paradrop_calls = []

        class _FakeParaGame:
            def __init__(self):
                self.at_war = False
                self.transport_planes = 30
                self.our_fighters = 50
                self.enemy_fighters = 100
                self.para_at_src = False

            def player_tag(self):
                return "GER"

            def paradrop_sources(self, tag=None):
                return {"sources": [{"province": 500, "state_id": 51, "available_paradrop_planes": self.transport_planes}]}

            def air_wings(self, tag=None):
                if tag == "GER":
                    return {"wings": [{"type": "fighter", "planes": self.our_fighters, "mission": 1, "target_region": 19}]}
                return {"wings": [{"type": "fighter", "planes": self.enemy_fighters, "mission": 1, "target_region": 19}]}

            def divisions(self, tag=None):
                return {"divisions": [{"template": "Fallschirmjager", "province": 500 if self.para_at_src else 600}]}

            def paradrop(self, og, source_province=None, target_province=0, confirm=False, dry_run=False, tag=None):
                paradrop_calls.append((og, source_province, target_province, confirm))
                return {"ok": True, "order_id": 42}

        g = _FakeParaGame()
        arm = PSM.arm_paradrop_assault(
            g, "0x8888", 11506, "FRA", source_province=500, air_region=19, min_air_superiority=0.70, dry_run=False
        )
        self.assertTrue(arm["ok"])
        self.assertEqual(arm["status"], "ARMED")
        self.assertTrue(PSM.has_armed_task("GER"))
        self.assertFalse(arm["readiness"]["ready"])
        self.assertEqual(len(arm["readiness"]["missing"]), 4)

        # 条件未齐：poll 不触发也不唤醒
        p1 = PSM.poll_paradrop_assault(g, cur_enemies=set())
        self.assertTrue(p1["active"])
        self.assertFalse(p1["ready"])
        self.assertFalse(p1["should_wake"])
        self.assertEqual(paradrop_calls, [])

        # 全部条件达成：开战 + 100 运输机 + 300v50 战机 (85.7% >= 70%) + 伞兵在位
        g.transport_planes = 100
        g.our_fighters = 300
        g.enemy_fighters = 50
        g.para_at_src = True

        # dry_run 模式仅回报 ready，不调用 g.paradrop
        p_dry = PSM.poll_paradrop_assault(g, cur_enemies={"FRA"}, dry_run=True)
        self.assertTrue(p_dry["ready"])
        self.assertTrue(p_dry["should_wake"])
        self.assertTrue(p_dry["force_pause"])
        self.assertEqual(paradrop_calls, [])

        # 正式触发：同帧调 g.paradrop(..., confirm=True) 并状态转 TRIGGERED
        p2 = PSM.poll_paradrop_assault(g, cur_enemies={"FRA"}, dry_run=False)
        self.assertTrue(p2["triggered"])
        self.assertEqual(p2["status"], "TRIGGERED")
        self.assertTrue(p2["should_wake"])
        self.assertTrue(p2["force_pause"])
        self.assertEqual(paradrop_calls, [("0x8888", 500, 11506, True)])
        self.assertFalse(PSM.has_armed_task("GER"))

    def test_06_paradrop_sm_disarm_and_o1_short_circuit(self):
        g = SimpleNamespace(player_tag=lambda: "GER")
        # 无任务文件时 O(1) 零开销短路
        res0 = PSM.poll_paradrop_assault(g)
        self.assertFalse(res0["active"])
        self.assertFalse(res0["should_wake"])

        PSM.arm_paradrop_assault(g, "0x8888", 11506, "FRA", source_province=500, air_region=19)
        self.assertTrue(PSM.has_armed_task("GER"))
        dis = PSM.disarm_paradrop_assault(g, reason="plan_changed")
        self.assertTrue(dis["ok"])
        self.assertEqual(dis["status"], "DISARMED")
        self.assertFalse(PSM.has_armed_task("GER"))

    def test_07_turnloop_force_pauses_on_paradrop_assault_trigger(self):
        paused_calls = [0]

        class _FakeLoopGame:
            p = SimpleNamespace(pid=777)

            def player_tag(self):
                return "GER"

            def date(self):
                return {"text": "1940.05.10.02", "raw": 10002}

            def game_speed(self):
                return {"speed": 2, "ui_speed": 3}

        fake_g = _FakeLoopGame()
        loop = TL.TurnLoop(fake_g, poll=0.01, pause_on_wake=False)

        snap_seq = [
            {"tag": "GER", "date_raw": 10000, "enemies": frozenset(["FRA"]), "peace_open": False},
            {"tag": "GER", "date_raw": 10002, "enemies": frozenset(["FRA"]), "peace_open": False},
        ]
        idx = [0]

        def _fake_snap(_g, _sigs):
            i = min(idx[0], len(snap_seq) - 1)
            idx[0] += 1
            return dict(snap_seq[i])

        fake_p_event = {
            "active": True,
            "status": "TRIGGERED",
            "triggered": True,
            "should_wake": True,
            "force_pause": True,
            "wake_reason": "paradrop_assault_triggered: GER dropped 0x8888",
        }

        with mock.patch.object(TL, "snapshot", side_effect=_fake_snap), \
             mock.patch.object(PSM, "poll_paradrop_assault", return_value=fake_p_event), \
             mock.patch.object(TL.TurnLoop, "_force_pause_safe", side_effect=lambda _g: (paused_calls.__setitem__(0, paused_calls[0] + 1), True)[1]):
            ret = loop.wait(
                max_days=5,
                signals=("war",),
                poll=0.01,
                timeout_seconds=5,
                pause_on_wake=False,   # 即使调用方设了不暂停，空降触发仍必须无条件强制停表！
                respect_red_dots=False,
                autopilot=False,
            )

        self.assertEqual(ret["wake_kind"], "paradrop_assault")
        self.assertTrue(ret["paused"])
        self.assertEqual(paused_calls[0], 1)
        self.assertIn("paradrop_assault", ret)
        self.assertTrue(any("paradrop_assault_triggered" in r for r in ret["woke_because"]))

    # ============================================================== P2.3 产线效率平滑换线护栏
    def test_08_upgrade_production_same_chassis_in_place_vs_cross_chassis_smooth(self):
        class _FakeProdGame:
            def __init__(self, lines, idle=2):
                self._lines = lines
                self._idle = idle
                self.swapped = []
                self.created = []
                self.resized = []

            def player_tag(self):
                return "GER"

            def production_lines(self, tag=None, include_obsolete=False):
                return list(self._lines)

            def factory_allocation(self, tag=None):
                return {"military_idle": self._idle, "military_available": 30}

            def set_production_line_equipment(self, line_index, equipment, tag=None, dry_run=False):
                self.swapped.append((line_index, equipment, dry_run))
                return {"ok": True, "line": line_index, "after": equipment, "dry_run": dry_run}

            def create_production_line(self, equipment, tag=None, dry_run=False):
                self.created.append((equipment, dry_run))
                return {"ok": True, "equipment": equipment, "line_index": len(self._lines)}

            def set_production_amount(self, line_index, amount, tag=None, auto_reclaim=False):
                self.resized.append((line_index, amount))
                return {"ok": True, "line": line_index, "after": amount}

        # 情形 1：同族小步换代 (infantry_equipment_1 -> infantry_equipment_2)，即便效率 85% 也应原地升级保效率
        g1 = _FakeProdGame([
            {"index": 0, "equipment": "infantry_equipment_1", "factories": 15, "efficiency": 0.85, "class": "CMilitaryProductionLine"},
        ])
        r1 = MC.upgrade_production_line(g1, 0, "infantry_equipment_2", smooth_transition=True, dry_run=False)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["strategy"], "in_place_upgrade")
        self.assertEqual(len(g1.swapped), 1)
        self.assertEqual(len(g1.created), 0)

        # 情形 2：跨底盘换代 (light_tank_chassis_1 -> medium_tank_chassis_1) 且老线高效率 82% / 12 厂 + smooth_transition=True
        # 应走 smooth_new_line_ramp：保留老线、新开线爬坡，绝不原地一刀切清零效率！
        g2 = _FakeProdGame([
            {"index": 0, "equipment": "light_tank_chassis_1", "factories": 12, "efficiency": 0.82, "class": "CMilitaryProductionLine"},
        ], idle=1)
        r2 = MC.upgrade_production_line(g2, 0, "medium_tank_chassis_1", smooth_transition=True, dry_run=False)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["strategy"], "smooth_new_line_ramp")
        self.assertEqual(len(g2.swapped), 0)
        self.assertEqual(g2.created, [("medium_tank_chassis_1", False)])
        self.assertEqual(r2["new_line_ramp_factories"], 4)  # 12 // 3 = 4
        self.assertEqual(r2["from_idle_factories"], 1)
        self.assertEqual(r2["from_old_line_factories"], 3)
        self.assertEqual(r2["old_line_factories_after"], 9)

        # 情形 3：显式关闭 smooth_transition=False -> 原地强换并给出效率折损警告
        g3 = _FakeProdGame([
            {"index": 0, "equipment": "light_tank_chassis_1", "factories": 12, "efficiency": 0.82, "class": "CMilitaryProductionLine"},
        ])
        r3 = MC.upgrade_production_line(g3, 0, "medium_tank_chassis_1", smooth_transition=False, dry_run=True)
        self.assertEqual(r3["strategy"], "in_place_upgrade")
        self.assertIn("efficiency_loss_warning", r3)

    def test_09_rebalance_production_efficiency_guard_protects_high_eff_line(self):
        class _FakeRebGame:
            def player_tag(self):
                return "GER"

            def production_lines(self, tag=None, include_obsolete=False):
                return [
                    # 非超储、88% 高效率火炮线当前 20 厂；目标比例给得很低（0.05），未加护栏会被砍到 2 厂
                    {"index": 0, "equipment": "artillery_equipment_2", "factories": 20, "efficiency": 0.88, "class": "CMilitaryProductionLine"},
                    {"index": 1, "equipment": "medium_tank_chassis_1", "factories": 10, "efficiency": 0.25, "class": "CMilitaryProductionLine"},
                    {"index": 2, "equipment": "small_plane_airframe_1", "factories": 10, "efficiency": 0.30, "class": "CMilitaryProductionLine"},
                ]

            def factory_allocation(self, tag=None):
                return {"military_available": 40, "military_idle": 0}

            def equipment_stockpile(self, tag=None):
                return {"totals_by_equipment": {"artillery_equipment_2": 500, "medium_tank_chassis_1": 100}}

            def divisions(self, tag=None, limit=1):
                return {"count": 40}

        g = _FakeRebGame()
        ratios = {"art": 0.05, "armor": 0.45, "air": 0.50}
        res_smooth = MC.rebalance_production(g, "GER", dry_run=True, target_ratios=ratios, smooth_transition=True)
        res_raw = MC.rebalance_production(g, "GER", dry_run=True, target_ratios=ratios, smooth_transition=False)

        art_smooth = next(c["target"] for c in res_smooth["plan"] if c["line"] == 0)
        art_raw = next(c["target"] for c in res_raw["plan"] if c["line"] == 0)
        # 护栏应保住至少 ceil(20*0.60)=12 厂，远高于无护栏腰斩值，且总厂数守恒 == 40
        self.assertGreaterEqual(art_smooth, 12)
        self.assertLess(art_raw, art_smooth)
        self.assertTrue(res_smooth["efficiency_guards"])
        tot_after = sum(
            next((c["target"] for c in res_smooth["plan"] if c["line"] == ln["index"]), ln["factories"])
            for ln in g.production_lines()
        )
        self.assertEqual(tot_after, 40)

    # ============================================================== P2.4 静态装甲预警
    def test_10_strategic_health_board_enemy_armor_threat_alert_and_silence(self):
        class _FakeHealthGame:
            def __init__(self, our_support, enemy_armor_line):
                self._our_support = our_support
                self._enemy_line = enemy_armor_line

            def player_tag(self):
                return "GER"

            def date(self):
                return {"year": 1940}

            def divisions(self, tag=None, limit=1):
                return {"count": 100}

            def country(self, tag=None):
                return SimpleNamespace(experience={"army": 50.0})

            def division_templates(self, tag=None):
                return [{"name": "Infanterie-Division"}]

            def template_composition(self, tag=None, only=None):
                if tag == "GER":
                    return [{"name": "Infanterie-Division", "line": {"infantry": 9, "artillery_brigade": 3}, "support": dict(self._our_support)}]
                if tag == "SOV":
                    return [{"name": "Tankovaya Diviziya", "line": dict(self._enemy_line), "support": {}}]
                return []

            def equipment_stockpile(self, tag=None):
                return {"totals_by_equipment": {"infantry_equipment_2": 5000, "artillery_equipment_2": 1000}}

            def production_lines(self, tag=None, include_obsolete=False):
                return []

        import combat as _cb
        import staff_supply as _ss

        # (a) 敌方 6 中坦 4 摩步（估算装甲 ~29.0），我方步兵无防空/反坦（穿甲 ~4.0）-> 触发 ENEMY_ARMOR_THREAT 且推荐 inf_9_3_aa
        g_vuln = _FakeHealthGame(
            our_support={"engineer": 1, "artillery": 1},
            enemy_armor_line={"medium_armor": 6, "motorized": 4},
        )
        with mock.patch.object(_cb, "enemy_tags", return_value=["SOV"]), \
             mock.patch.object(_ss, "load", return_value={}):
            hb1 = MC.strategic_health_board(g_vuln, "GER")
        armor_alerts = [a for a in hb1["alerts"] if a["code"] == "ENEMY_ARMOR_THREAT"]
        self.assertEqual(len(armor_alerts), 1)
        self.assertEqual(armor_alerts[0]["severity"], "high")
        self.assertIn("inf_9_3_aa", armor_alerts[0]["action"])
        self.assertIn("hoi4_upgrade_template_preset", armor_alerts[0]["action"])

        # (b) 我方已加挂支援反坦连（穿甲 ~48.0 >= 敌方 29.0）-> 静默不误报
        g_safe = _FakeHealthGame(
            our_support={"engineer": 1, "artillery": 1, "anti_air": 1, "anti_tank": 1},
            enemy_armor_line={"medium_armor": 6, "motorized": 4},
        )
        with mock.patch.object(_cb, "enemy_tags", return_value=["SOV"]), \
             mock.patch.object(_ss, "load", return_value={}):
            hb2 = MC.strategic_health_board(g_safe, "GER")
        self.assertFalse(any(a["code"] == "ENEMY_ARMOR_THREAT" for a in hb2["alerts"]))

    # ============================================================== Plan DSL 与红线校验
    def test_11_plan_dsl_new_p2_actions_validation_and_safety(self):
        for op in (
            "set_army_role",
            "set_spearhead_task",
            "clear_spearhead_task",
            "arm_paradrop_assault",
            "disarm_paradrop_assault",
        ):
            self.assertIn(op, TE.ALLOWED_ACTIONS)
            self.assertIn(op, TE.ACTION_SPECS)

        ok, errs = TE.validate_plan({
            "actions": [
                {"op": "set_army_role", "args": {"orders_group": "0x1000", "role": "spearhead"}},
                {"op": "set_spearhead_task", "args": {"orders_group": "0x1000", "target_enemy": "POL", "target_provinces": [3547], "mode": "encircle", "max_tiles": 2}},
                {"op": "clear_spearhead_task", "args": {"orders_group": "0x1000", "reset_role": True}},
                {"op": "arm_paradrop_assault", "args": {"orders_group": "0x2000", "target_province": 11506, "target_enemy": "FRA", "min_air_superiority": 0.70, "dry_run": True}},
                {"op": "disarm_paradrop_assault", "args": {"reason": "test"}},
                {"op": "upgrade_production", "args": {"line": 0, "equipment": "medium_tank_chassis_1", "smooth_transition": True, "dry_run": True}},
                {"op": "rebalance_production", "args": {"smooth_transition": True, "dry_run": True}},
            ]
        })
        self.assertTrue(ok, errs)

        # 非法角色枚举必须拦截
        ok_bad_role, _ = TE.validate_plan({
            "actions": [{"op": "set_army_role", "args": {"orders_group": "0x1000", "role": "berserker"}}]
        })
        self.assertFalse(ok_bad_role)

        # 红线守门：skip_static_validation 绝不对外暴露给 Plan DSL
        self.assertNotIn("skip_static_validation", TE.ACTION_SPECS["design_equipment"]["optional"])
        self.assertNotIn("skip_static_validation", TE.ACTION_SPECS["design_equipment"]["types"])

    def test_12_plan_dsl_dispatch_p2_actions(self):
        g = _FakeArmyGame([
            {"ptr": "0x1000", "handle": [53, 1], "name": "Panzer", "divisions": 6},
        ])
        r1 = TE._dispatch_action(g, "set_army_role", {"orders_group": "0x1000", "role": "manual"}, "GER")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["role"], "manual")

        r2 = TE._dispatch_action(
            g, "set_spearhead_task",
            {"orders_group": "0x1000", "target_enemy": "POL", "mode": "encircle", "max_tiles": 2},
            "GER",
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["role"], "spearhead")

        r3 = TE._dispatch_action(
            g, "clear_spearhead_task", {"orders_group": "0x1000", "reset_role": True}, "GER"
        )
        self.assertTrue(r3["ok"])

        r4 = TE._dispatch_action(
            g, "arm_paradrop_assault",
            {"orders_group": "0x2000", "target_province": 11506, "target_enemy": "FRA", "source_province": 500, "air_region": 19, "dry_run": True},
            "GER",
        )
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["status"], "DRY_RUN")

        r5 = TE._dispatch_action(g, "disarm_paradrop_assault", {"reason": "done"}, "GER")
        self.assertTrue(r5["ok"])


if __name__ == "__main__":
    unittest.main()
