"""P3 全机制封顶离线单测（严禁 import mcp.tools.*，100% 离线零进程依赖）。

覆盖范围：
  1. P3.1 两栖登陆原生双命令布局、0 注入沿海/重复预检、回滚逻辑；
  2. P3.1 海狮联合突击状态机（两栖 + 可选空降协同、角色锁定、turnloop 强制停表）；
  3. P3.2 情报机构纯只读（0x10 步长升级/特工/行动管理器）与全部原生写命令；
  4. P3.3 实验设施与特别工程纯只读（设施-科学家反查/0x1C0 项目池）与 6 大写命令；
  5. P3.3 19 项通用多态外交动作壳子与 CanExecute 门禁；
  6. Plan DSL 17 项 P3 新动作参数校验 + intelligence / special_projects 只读主题。
"""
from __future__ import annotations

import os
import shutil
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CALLING = os.path.join(ROOT, "calling")
if CALLING not in sys.path:
    sys.path.insert(0, CALLING)

import armyops
import armyops_win
import cmdwin
import intel_win
import offsets_win as OW
import paradrop_sm
import projects_win
import turnengine
from domains.diplomacy_war import DiplomacyWarMixin


class _FakeMem:
    def __init__(self, base: int = 0x7FF700000000):
        self.base = base
        self.pid = 88888
        self._blocks: dict[int, bytearray] = {}
        self._next_alloc = 0x5000000

    def alloc(self, addr: int, size: int) -> int:
        self._blocks[addr] = bytearray(size)
        return addr

    def alloc_heap(self, size: int) -> int:
        a = self._next_alloc
        self._next_alloc += (size + 0xFF) & ~0xFF
        self._blocks[a] = bytearray(size)
        return a

    def write(self, addr: int, data: bytes) -> None:
        for start, buf in self._blocks.items():
            if start <= addr and addr + len(data) <= start + len(buf):
                off = addr - start
                buf[off:off + len(data)] = data
                return
        self._blocks[addr] = bytearray(data)

    def write_stdstring(self, addr: int, text: str, heap_addr: int = 0) -> None:
        raw = text.encode("utf-8")
        if len(raw) <= 15:
            self.write(addr, raw.ljust(16, b"\x00"))
            self.write(addr + 0x10, struct.pack("<QQ", len(raw), 15))
        else:
            ha = heap_addr or self.alloc_heap(len(raw) + 1)
            self.write(ha, raw + b"\x00")
            self.write(addr, struct.pack("<QQQQ", ha, 0, len(raw), len(raw)))

    def write_pdx_array(self, obj: int, off: int, data_addr: int, size: int, cap: int = 0) -> None:
        cap = max(cap, size)
        self.write(obj + off, struct.pack("<QiiQ", data_addr, cap, size, self.base + OW.G_DEFAULT_ALLOC))

    def read(self, addr: int, size: int) -> bytes:
        for start, buf in self._blocks.items():
            if start <= addr and addr + size <= start + len(buf):
                off = addr - start
                return bytes(buf[off:off + size])
        raise OSError("unmapped %#x+%d" % (addr, size))

    def u8(self, addr: int) -> int:
        return self.read(addr, 1)[0]

    def i32(self, addr: int) -> int:
        return struct.unpack("<i", self.read(addr, 4))[0]

    def u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read(addr, 4))[0]

    def u64(self, addr: int) -> int:
        return struct.unpack("<Q", self.read(addr, 8))[0]

    def i64(self, addr: int) -> int:
        return struct.unpack("<q", self.read(addr, 8))[0]


class _FakeCmdGame(DiplomacyWarMixin):
    """支持 cmdwin.alloc / build_by_vt / can_exec / post_drained 模拟的轻量游戏替身。"""

    def __init__(self, mem: _FakeMem, co_ptr: int = 0x100000):
        self.p = mem
        self._inj = object()
        self._co_ptr = co_ptr
        self.calls: list[tuple[int, tuple]] = []
        self.can_exec_result = True
        self.posted_cmds: list[int] = []
        self._countries = {
            "GER": SimpleNamespace(ptr=co_ptr, tag="GER", tag_id=1),
            "ENG": SimpleNamespace(ptr=co_ptr + 0x2000, tag="ENG", tag_id=2),
            "SOV": SimpleNamespace(ptr=co_ptr + 0x4000, tag="SOV", tag_id=3),
            "ITA": SimpleNamespace(ptr=co_ptr + 0x6000, tag="ITA", tag_id=16),
        }

    def attach(self):
        self._inj = object()

    def detach(self):
        pass

    def player(self):
        return self._countries["GER"]

    def player_tag(self):
        return "GER"

    def player_tag_id(self):
        return 1

    def country(self, tag):
        return self._countries[str(tag).upper()]

    def _c(self, tag=None):
        return self.country(tag) if tag else self.player()

    def call(self, fn, args=(), absolute=True, force=True):
        self.calls.append((int(fn), tuple(args)))
        return 1 if self.can_exec_result else 0


class TestP3NavalInvasion(unittest.TestCase):
    def _make_og_and_div(self, mem: _FakeMem):
        og = mem.alloc(0x200000, 0x200)
        mem.write(og, struct.pack("<Q", mem.base + OW.ORDER_OG_VT))
        mem.write(og + OW.ORDER_OG_HANDLE, struct.pack("<II", 53, 77))
        d0 = mem.alloc(0x210000, 0x200)
        mem.write(d0, struct.pack("<Q", mem.base + OW.ORDER_CARMY_VT))
        mem.write(d0 + OW.ORDER_CARMY_HANDLE, struct.pack("<II", 51, 301))
        d_arr = mem.alloc(0x220000, 0x20)
        mem.write(d_arr, struct.pack("<Q", d0))
        mem.write_pdx_array(og, OW.ORDER_OG_DIVISIONS, d_arr, 1)
        return og, d0

    def test_invasion_source_and_target_cmd_binary_layout(self):
        mem = _FakeMem()
        og, d0 = self._make_og_and_div(mem)
        g = _FakeCmdGame(mem)

        with mock.patch.object(cmdwin, "alloc", side_effect=lambda _g, sz: mem.alloc_heap(sz)), \
                mock.patch.object(cmdwin, "attach_fake_vtable"):
            c_src = armyops_win._build_invasion_source_cmd(g, og, 6389, order_id=0, valid_divs=[d0])
            c_add = armyops_win._build_invasion_add_target_cmd(g, og, 42, 3501)
            c_rem = armyops_win._build_invasion_remove_target_cmd(g, og, 42, 3501)

        # 验证 COrderSetInvasionSourceCommand 0x60 字段布局
        self.assertEqual(mem.u64(c_src), mem.base + OW.INVASION_VT_SET_SOURCE)
        self.assertEqual(mem.u64(c_src + 0x28), mem.u64(og + OW.ORDER_OG_HANDLE))
        self.assertEqual(mem.i32(c_src + 0x30), 0)
        self.assertEqual(mem.i32(c_src + 0x38), 6389)
        arr_data = mem.u64(c_src + 0x40)
        self.assertGreater(arr_data, 0)
        self.assertEqual(mem.i32(c_src + 0x4C), 1)
        self.assertEqual(mem.u64(arr_data), mem.u64(d0 + OW.ORDER_CARMY_HANDLE))
        self.assertEqual(mem.u8(c_src + 0x58), 0)

        # 验证 CAddNavalInvasionTargetCommand / Remove 0x38 字段布局
        self.assertEqual(mem.u64(c_add), mem.base + OW.INVASION_VT_ADD_TARGET)
        self.assertEqual(mem.i32(c_add + 0x30), 42)
        self.assertEqual(mem.i32(c_add + 0x34), 3501)
        self.assertEqual(mem.u64(c_rem), mem.base + OW.INVASION_VT_REMOVE_TARGET)
        self.assertEqual(mem.i32(c_rem + 0x34), 3501)

    def test_naval_invasion_preflight_blocks_and_dry_run_zero_injection(self):
        mem = _FakeMem()
        og, d0 = self._make_og_and_div(mem)
        g = _FakeCmdGame(mem)
        fake_ptype = {100: "land", 200: "land", 300: "land", 999: "sea"}
        fake_adj = {100: {999}, 200: {999}, 300: {100}}  # 300 是内陆省

        with mock.patch("mapdata.load_definitions", return_value=({}, fake_ptype)), \
                mock.patch("mapdata.build_adjacency", return_value=fake_adj), \
                mock.patch("mapdata.province_distance_km", return_value=185.0):
            # 1) 同省拦截
            ok1, _e1, info1 = armyops.naval_invasion(g, og, 100, 100, divisions=[d0], dry_run=True)
            self.assertFalse(ok1)
            self.assertEqual(info1.get("blocked_by"), "same_province")
            # 2) 内陆起航省拦截
            ok2, _e2, info2 = armyops.naval_invasion(g, og, 300, 200, divisions=[d0], dry_run=True)
            self.assertFalse(ok2)
            self.assertEqual(info2.get("blocked_by"), "non_coastal_source")
            # 3) 内陆目标省拦截
            ok3, _e3, info3 = armyops.naval_invasion(g, og, 100, 300, divisions=[d0], dry_run=True)
            self.assertFalse(ok3)
            self.assertEqual(info3.get("blocked_by"), "non_coastal_target")
            # 4) 合法沿海起航 -> 沿海滩头 dry_run=True 0 注入放行
            ok4, err4, info4 = armyops.naval_invasion(g, og, 100, 200, divisions=[d0], dry_run=True)
            self.assertTrue(ok4, err4)
            self.assertEqual(info4["order_type"], 3)
            self.assertEqual(info4["divisions_to_assign"], 1)
            self.assertEqual(len(g.calls), 0)

    def test_naval_invasion_step2_refusal_triggers_rollback(self):
        mem = _FakeMem()
        og, d0 = self._make_og_and_div(mem)
        g = _FakeCmdGame(mem)
        # 模拟 Step 1 后引擎挂出一条 type-3 登陆单（order_id=88）
        ord_ptr = mem.alloc(0x250000, 0x300)
        mem.write(ord_ptr + 0x30, struct.pack("<i", 3))
        mem.write(ord_ptr + 0x244, struct.pack("<i", 88))
        fake_orders_seq = [[], [], [{"ptr": hex(ord_ptr), "id": 88, "type": 3, "assigned_divisions": 1}]]

        def _fake_call(fn, args=(), absolute=True, force=True):
            g.calls.append((fn, args))
            if fn == mem.base + OW.INVASION_CANEXEC_SET_SOURCE:
                return 1
            if fn == mem.base + OW.INVASION_CANEXEC_ADD_TARGET:
                return 0  # 目标被拒触发回滚
            return 1

        g.call = _fake_call
        fake_ptype = {100: "land", 200: "land", 999: "sea"}
        fake_adj = {100: {999}, 200: {999}}
        rolled_back = []

        with mock.patch("mapdata.load_definitions", return_value=({}, fake_ptype)), \
                mock.patch("mapdata.build_adjacency", return_value=fake_adj), \
                mock.patch("mapdata.province_distance_km", return_value=120.0), \
                mock.patch.object(cmdwin, "alloc", side_effect=lambda _g, sz: mem.alloc_heap(sz)), \
                mock.patch.object(cmdwin, "attach_fake_vtable"), \
                mock.patch.object(cmdwin, "post_drained", return_value={"posted": True, "drained": True}), \
                mock.patch.object(armyops_win, "orders", side_effect=lambda _g, _og: fake_orders_seq.pop(0) if len(fake_orders_seq) > 1 else fake_orders_seq[0]), \
                mock.patch.object(armyops_win, "delete_order", side_effect=lambda _g, _og, oid: rolled_back.append(oid) or {"ok": True}):
            ok, err, info = armyops_win.naval_invasion(g, og, 100, 200, divisions=[d0], dry_run=False)

        self.assertFalse(ok)
        self.assertIn("CanExecute refused", err)
        self.assertEqual(rolled_back, [88])
        self.assertEqual(info["order_id"], 88)


class TestP3CoastalAssaultSM(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="hoi4_p3_coastal_")
        self.sm_path = os.path.join(self.tmpdir, "coastal_assault.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_o1_short_circuit_and_arm_readiness_and_joint_trigger(self):
        # 1) 无任务时 O(1) 短路
        res0 = paradrop_sm.poll_coastal_assault(SimpleNamespace(), state_path=self.sm_path)
        self.assertEqual(res0, {"active": False, "should_wake": False, "force_pause": False})

        launched = {"naval": None, "paradrop": None}

        class _CoastalGame:
            def __init__(self):
                self.at_war = False
                self.nav_sup = 0.25
                self.air_sup = 0.40
                self.tr_planes = 20

            def player_tag(self):
                return "GER"

            def naval_supremacy_in_region(self, rid, tag):
                return self.nav_sup

            def air_superiority_in_region(self, rid, tag):
                return self.air_sup

            def paradrop_sources(self, tag):
                return {"sources": [{"province": 575, "state_id": 29, "available_paradrop_planes": self.tr_planes}]}

            def divisions(self, tag):
                return {"divisions": [
                    {"province": 6389, "template": "Marine"},
                    {"province": 575, "template": "Fallschirmjager"},
                ]}

            def naval_invasion(self, og, **kw):
                launched["naval"] = (og, kw)
                return {"ok": True, "order_id": 91}

            def paradrop(self, og, **kw):
                launched["paradrop"] = (og, kw)
                return {"ok": True, "order_id": 92}

        cg = _CoastalGame()
        with mock.patch("divreserve.set_army_role", return_value={"ok": True}) as m_role:
            armed = paradrop_sm.arm_coastal_assault(
                cg,
                naval_orders_group="0x111",
                naval_source_province=6389,
                naval_target_province=3501,
                target_enemy="ENG",
                sea_regions=[18],
                min_naval_supremacy=0.50,
                paradrop_orders_group="0x222",
                paradrop_source_province=575,
                paradrop_target_province=9458,
                air_region=1,
                min_air_superiority=0.70,
                state_path=self.sm_path,
            )
        self.assertTrue(armed["ok"])
        self.assertEqual(armed["status"], "ARMED")
        self.assertEqual(m_role.call_count, 2)  # 同时隔离登陆军与伞兵军

        # 2) 未齐条件时不触发
        p1 = paradrop_sm.poll_coastal_assault(cg, cur_enemies=set(), state_path=self.sm_path)
        self.assertTrue(p1["active"])
        self.assertFalse(p1["ready"])
        self.assertFalse(p1["should_wake"])
        self.assertIn("not_at_war_with_ENG", p1["missing"])

        # 3) 全部条件齐备同帧触发两栖 + 空降并强制停表
        cg.nav_sup = 0.68
        cg.air_sup = 0.82
        cg.tr_planes = 80
        p2 = paradrop_sm.poll_coastal_assault(cg, cur_enemies={"ENG"}, state_path=self.sm_path)
        self.assertTrue(p2["triggered"])
        self.assertTrue(p2["should_wake"])
        self.assertTrue(p2["force_pause"])
        self.assertEqual(p2["status"], "TRIGGERED")
        self.assertIsNotNone(launched["naval"])
        self.assertTrue(launched["naval"][1]["confirm"])
        self.assertIsNotNone(launched["paradrop"])
        self.assertTrue(launched["paradrop"][1]["confirm"])

        # 4) 触发后状态不再 ARMED，后续轮询 O(1) 不重复触发
        p3 = paradrop_sm.poll_coastal_assault(cg, cur_enemies={"ENG"}, state_path=self.sm_path)
        self.assertFalse(p3["active"])

    def test_turnloop_coastal_assault_forces_pause_and_wake_kind(self):
        import turnloop

        paused_calls = []

        class _LoopGame:
            def date_raw(self):
                return 61708800

            def date(self):
                return {"text": "1940.05.10.01"}

            def game_speed(self):
                return {"speed": 2, "ui_speed": 3, "seconds_per_hour": 0.01}

            def player_tag(self):
                return "GER"

        tl = turnloop.TurnLoop(_LoopGame(), poll=0.01, pause_on_wake=False)
        tl._force_pause_safe = lambda _g: paused_calls.append(True) or True
        snap = {
            "tag": "GER",
            "date": "1940.05.10.01",
            "date_raw": 61708800,
            "enemies": frozenset({"ENG"}),
            "peace_open": False,
        }
        coastal_hit = {
            "active": True,
            "status": "TRIGGERED",
            "ready": True,
            "triggered": True,
            "should_wake": True,
            "force_pause": True,
            "wake_reason": "coastal_assault_triggered: test",
        }
        with mock.patch.object(turnloop, "snapshot", return_value=snap), \
                mock.patch.object(paradrop_sm, "poll_paradrop_assault", return_value={"active": False, "should_wake": False}), \
                mock.patch.object(paradrop_sm, "poll_coastal_assault", return_value=coastal_hit):
            ret = tl.wait(
                max_days=5,
                signals=("war",),
                pause_on_wake=False,
                respect_red_dots=False,
                autopilot=False,
                timeout_seconds=5,
            )
        self.assertEqual(ret["wake_kind"], "coastal_assault")
        self.assertTrue(ret["paused"])
        self.assertEqual(len(paused_calls), 1)
        self.assertEqual(ret["coastal_assault"]["status"], "TRIGGERED")


class TestP3IntelAgency(unittest.TestCase):
    def _build_live_like_agency(self, mem: _FakeMem):
        co = mem.alloc(0x100000, 0x1700)
        ag = mem.alloc(0x120000, 0x200)
        om = mem.alloc(0x130000, 0x100)
        mem.write(co + OW.CO_INTELLIGENCE_AGENCY, struct.pack("<Q", ag))
        mem.write(co + OW.CO_OPERATIONS_REAL, struct.pack("<Q", om))
        mem.write(om + 0x1C, struct.pack("<i", 1))

        mem.write_stdstring(ag + OW.INTEL_AG_NAME, "Abwehr")
        mem.write_stdstring(ag + OW.INTEL_AG_LOGO, "GFX_intelligence_agency_logo_ger")
        mem.write(ag + OW.INTEL_AG_CREATED, b"\x01")
        mem.write(ag + OW.INTEL_AG_CREATING, b"\x00")
        mem.write(ag + OW.INTEL_AG_UPGRADE_PROGRESS, struct.pack("<i", 900000))

        # 2 个已完成升级（stride = 0x10: CAgencyUpgrade*, i32 level）
        u0 = mem.alloc(0x140000, 0x60)
        u1 = mem.alloc(0x141000, 0x60)
        u_cur = mem.alloc(0x142000, 0x60)
        for ptr, uid, key in (
            (u0, 47175, "upgrade_passive_defense"),
            (u1, 47180, "upgrade_crypto_strength"),
            (u_cur, 47190, "upgrade_naval_department"),
        ):
            mem.write(ptr + OW.INTEL_UPG_ID, struct.pack("<i", uid))
            mem.write(ptr + OW.INTEL_UPG_VALID, b"\x01")
            mem.write_stdstring(ptr + OW.INTEL_UPG_KEY, key)

        u_arr = mem.alloc(0x145000, 0x40)
        mem.write(u_arr, struct.pack("<QiiQii", u0, 4, 0, u1, 2, 0))
        mem.write_pdx_array(ag, OW.INTEL_AG_UPGRADES, u_arr, 2)
        mem.write(ag + OW.INTEL_AG_CUR_UPGRADE, struct.pack("<Q", u_cur))

        # 1 名在役特工
        op0 = mem.alloc(0x150000, 0x140)
        mem.write(op0 + OW.INTEL_OP_HANDLE, struct.pack("<II", 4713, 1040))
        mem.write_stdstring(op0 + OW.INTEL_OP_KEY, "GER_nikolaus_ritter")
        mem.write_stdstring(op0 + OW.INTEL_OP_NAME, "Nikolaus Ritter")
        mem.write(op0 + OW.INTEL_OP_OWNER_TAG, struct.pack("<i", 1))
        op_arr = mem.alloc(0x155000, 0x20)
        mem.write(op_arr, struct.pack("<Q", op0))
        mem.write_pdx_array(ag, OW.INTEL_AG_OPERATIVES, op_arr, 1)
        return co, ag, u0, u_cur, op0

    def test_agency_status_reads_stride_0x10_upgrades_and_operatives(self):
        mem = _FakeMem()
        co, _ag, _u0, _uc, _op0 = self._build_live_like_agency(mem)
        g = _FakeCmdGame(mem, co)

        st = intel_win.agency_status(g, "GER")
        self.assertTrue(st["ok"])
        self.assertTrue(st["created"])
        self.assertEqual(st["name"], "Abwehr")
        self.assertEqual(st["completed_upgrade_count"], 2)
        self.assertEqual(st["completed_upgrades"][0]["key"], "upgrade_passive_defense")
        self.assertEqual(st["completed_upgrades"][0]["level"], 4)
        self.assertEqual(st["current_upgrade"]["key"], "upgrade_naval_department")
        self.assertEqual(st["operative_count"], 1)
        self.assertEqual(st["operatives"][0]["handle"], [4713, 1040])
        self.assertEqual(st["active_operations_count"], 1)

    def test_intel_commands_preflight_and_binary_layout(self):
        mem = _FakeMem()
        co, ag, u0, _uc, _op0 = self._build_live_like_agency(mem)
        g = _FakeCmdGame(mem, co)

        # 已有机构时 create_intelligence_agency 0 注入拦截
        r_dup = intel_win.create_intelligence_agency(g, "GER", dry_run=True)
        self.assertFalse(r_dup["ok"])
        self.assertEqual(r_dup["blocked_by"], "agency_already_exists")

        # 清除机构后 create_intelligence_agency 可 dry_run 与真实发送
        mem.write(ag + OW.INTEL_AG_CREATED, b"\x00")
        r_dry = intel_win.create_intelligence_agency(g, "GER", dry_run=True)
        self.assertTrue(r_dry["ok"])
        self.assertEqual(len(g.calls), 0)

        with mock.patch.object(cmdwin, "alloc", side_effect=lambda _g, sz: mem.alloc_heap(sz)), \
                mock.patch.object(cmdwin, "attach_fake_vtable"), \
                mock.patch.object(cmdwin, "post_drained", return_value={"posted": True, "drained": True}):
            r_cr = intel_win.create_intelligence_agency(g, "GER", dry_run=False)
            self.assertTrue(r_cr["ok"])
            cmd_cr = int(r_cr["cmd_ptr"], 16)
            self.assertEqual(mem.u64(cmd_cr), mem.base + OW.INTEL_VT_CREATE)
            self.assertEqual(mem.i32(cmd_cr + 0x28), 1)

            # 恢复建成状态测试 upgrade / recruit / spymaster / operation / mission
            mem.write(ag + OW.INTEL_AG_CREATED, b"\x01")
            r_up = intel_win.upgrade_intelligence_agency(g, "upgrade_passive_defense", "GER", dry_run=False)
            self.assertTrue(r_up["ok"])
            cmd_up = int(r_up["cmd_ptr"], 16)
            self.assertEqual(mem.u64(cmd_up), mem.base + OW.INTEL_VT_UPGRADE_CMD)
            self.assertEqual(mem.u64(cmd_up + 0x30), u0)

            r_spy = intel_win.become_spymaster(g, "GER", dry_run=False)
            self.assertTrue(r_spy["ok"])

            r_op = intel_win.create_operation(g, 123, "ENG", operative_handles=[[4713, 1040]],
                                              auto_commence=True, tag="GER", dry_run=False)
            self.assertTrue(r_op["ok"])
            cmd_op = int(r_op["cmd_ptr"], 16)
            self.assertEqual(mem.u8(cmd_op + 0x28), 1)
            self.assertEqual(mem.i32(cmd_op + 0x2C), 123)
            self.assertEqual(mem.i32(cmd_op + 0x48), 1)
            self.assertEqual(mem.i32(cmd_op + 0x4C), 2)

            r_bad_m = intel_win.set_operative_mission(g, ["GER_nikolaus_ritter"], "bogus_mission", tag="GER")
            self.assertFalse(r_bad_m["ok"])
            self.assertEqual(r_bad_m["blocked_by"], "unknown_mission")

            r_mis = intel_win.set_operative_mission(
                g, ["GER_nikolaus_ritter"], "build_intel_network", target_tag="ENG", tag="GER", dry_run=False
            )
            self.assertTrue(r_mis["ok"])
            cmd_mis = int(r_mis["cmd_ptr"], 16)
            self.assertEqual(mem.u64(cmd_mis), mem.base + OW.INTEL_VT_SET_MISSION)
            self.assertEqual(mem.i32(cmd_mis + 0x50), 1)
            self.assertEqual(mem.i32(cmd_mis + 0x54), 2)


class TestP3SpecialProjectsAndDiplo(unittest.TestCase):
    def test_special_projects_status_and_six_commands(self):
        mem = _FakeMem()
        co = mem.alloc(0x100000, 0x1700)
        ps = mem.alloc(0x120000, 0x100)
        cm = mem.alloc(0x130000, 0x100)
        pool = mem.alloc(0x140000, 0x100)
        mem.write(co + OW.CO_PROGRAM_STATUS, struct.pack("<Q", ps))
        mem.write(co + OW.CO_SCIENTIST_POOL, struct.pack("<Q", cm))
        mem.write(ps + OW.PROJECT_PS_POOL, struct.pack("<Q", pool))

        # 构造 2 个角色：1 名科学家 (ch+0xC0 -> CScientist vt)、1 名普通将领
        ch_sci = mem.alloc(0x150000, 0x100)
        sci_obj = mem.alloc(0x151000, 0x40)
        mem.write(sci_obj, struct.pack("<Q", mem.base + OW.PROJECT_VT_SCIENTIST))
        mem.write(ch_sci + OW.PROJECT_CHAR_HANDLE, struct.pack("<II", 73, 1924))
        mem.write_stdstring(ch_sci + OW.LEADER_CH_KEY, "GER_karl_becker")
        mem.write_stdstring(ch_sci + OW.LEADER_CH_NAME, "Karl Becker")
        mem.write(ch_sci + OW.PROJECT_CHAR_SCIENTIST_PTR, struct.pack("<Q", sci_obj))

        ch_gen = mem.alloc(0x152000, 0x100)
        mem.write(ch_gen + OW.PROJECT_CHAR_HANDLE, struct.pack("<II", 73, 1825))
        mem.write_stdstring(ch_gen + OW.LEADER_CH_KEY, "GER_guderian")
        c_arr = mem.alloc(0x155000, 0x40)
        mem.write(c_arr, struct.pack("<QQQQ", ch_sci, 0, ch_gen, 0))
        mem.write_pdx_array(cm, OW.PROJECT_CHAR_LIST, c_arr, 2)

        # 构造 1 座 land_facility 挂靠科学家 (73, 1924)
        fac = mem.alloc(0x160000, 0x100)
        mem.write(fac + OW.PROJECT_FAC_HANDLE, struct.pack("<II", 83, 2))
        mem.write(fac + OW.PROJECT_FAC_OWNER_TAG, struct.pack("<ii", 1, 3499))
        mem.write_stdstring(fac + OW.PROJECT_FAC_TYPE_KEY, "land_facility")
        mem.write(fac + OW.PROJECT_FAC_SCIENTIST_HANDLE, struct.pack("<II", 73, 1924))
        f_arr = mem.alloc(0x165000, 0x20)
        mem.write(f_arr, struct.pack("<Q", fac))
        mem.write_pdx_array(ps, OW.PROJECT_PS_FACILITIES, f_arr, 1)

        # 构造 2 个 inline 0x1C0 项目槽位 + 1 个已完成 token
        p_arr = mem.alloc(0x170000, OW.PROJECT_ITEM_STRIDE * 2)
        for i, tok in enumerate((22179, 22180)):
            ip = p_arr + i * OW.PROJECT_ITEM_STRIDE
            mem.write(ip + OW.PROJECT_ITEM_HANDLE, struct.pack("<II", 86, i + 1))
            mem.write(ip + OW.PROJECT_ITEM_TAG, struct.pack("<i", 1))
            mem.write(ip + OW.PROJECT_ITEM_TOKEN, struct.pack("<i", tok))
        mem.write_pdx_array(pool, OW.PROJECT_POOL_ITEMS, p_arr, 2)
        comp_arr = mem.alloc(0x175000, 0x20)
        mem.write(comp_arr, struct.pack("<Q", 22255))
        mem.write_pdx_array(ps, OW.PROJECT_PS_COMPLETED_TOKENS, comp_arr, 1)

        g = _FakeCmdGame(mem, co)
        st = projects_win.special_projects_status(g, "GER")
        self.assertTrue(st["ok"])
        self.assertEqual(st["facility_count"], 1)
        self.assertEqual(st["facilities"][0]["type"], "land_facility")
        self.assertEqual(st["facilities"][0]["scientist_key"], "GER_karl_becker")
        self.assertEqual(st["scientist_count"], 1)
        self.assertEqual(st["scientists"][0]["attached_facility"], [83, 2])
        self.assertEqual(st["project_count"], 2)
        self.assertEqual(st["completed_project_tokens"], [22255])

        # 验证 6 个写命令的 0 注入 dry_run 与二进制构造布局
        self.assertTrue(projects_win.attach_scientist(g, [83, 2], "GER_karl_becker", dry_run=True)["ok"])
        self.assertEqual(len(g.calls), 0)

        with mock.patch.object(cmdwin, "alloc", side_effect=lambda _g, sz: mem.alloc_heap(sz)), \
                mock.patch.object(cmdwin, "attach_fake_vtable"), \
                mock.patch.object(cmdwin, "post_drained", return_value={"posted": True, "drained": True}):
            r1 = projects_win.recruit_scientist(g, [73, 1924], "GER")
            r2 = projects_win.attach_scientist(g, [83, 2], "GER_karl_becker", flag=1, tag="GER")
            r3 = projects_win.unattach_scientist(g, [73, 1924], [83, 2], "GER")
            r4 = projects_win.start_special_project(g, [83, 2], [86, 1], "GER")
            r5 = projects_win.stop_special_project(g, [86, 1], "GER")
            r6 = projects_win.select_prototype_reward(g, [86, 1], 7, option_index=2, tag="GER")

        for r in (r1, r2, r3, r4, r5, r6):
            self.assertTrue(r["ok"], r)
        self.assertEqual(mem.u8(int(r2["cmd_ptr"], 16) + 0x30), 1)
        self.assertEqual(mem.i32(int(r6["cmd_ptr"], 16) + 0x30), 7)
        self.assertEqual(mem.i32(int(r6["cmd_ptr"], 16) + 0x34), 2)

    def test_polymorphic_diplomatic_actions_catalog_and_shell(self):
        cat = cmdwin.diplomatic_actions_catalog()
        self.assertEqual(len(cat), 19)
        for k in ("improve_relation", "non_aggression_pact", "military_access", "guarantee",
                  "docking_rights", "air_base_access", "call_ally", "embargo",
                  "send_attache", "reduce_autonomy", "request_puppet_forces",
                  "return_expeditionary_forces"):
            self.assertIn(k, cat)

        mem = _FakeMem()
        g = _FakeCmdGame(mem)
        # 未知动作与同国自指 0 注入拦截
        self.assertFalse(g.diplomatic_action("not_real_action", "ENG", dry_run=True)["ok"])
        self.assertFalse(g.diplomatic_action("improve_relation", "GER", dry_run=True)["ok"])
        # dry_run=True 默认 0 注入
        r_dry = g.diplomatic_action("improve_relation", "ITA", dry_run=True)
        self.assertTrue(r_dry["ok"])
        self.assertEqual(len(g.calls), 0)

        # 真实构造验证 default_ctor 单参调用、+0x14 四连写、+0x70=1 及 CDiplomaticActionCommand 壳子
        with mock.patch.object(cmdwin, "alloc", side_effect=lambda _g, sz: mem.alloc_heap(sz)), \
                mock.patch.object(cmdwin, "fake_vtable"), \
                mock.patch.object(cmdwin, "attach_fake_vtable"), \
                mock.patch.object(cmdwin, "post_drained", return_value={"posted": True, "drained": True}):
            for act_k in ("improve_relation", "call_ally", "reduce_autonomy"):
                r = g.diplomatic_action(act_k, "ITA", dry_run=False)
                self.assertTrue(r["ok"], r)
                act_addr = int(r["act"], 16)
                cmd_addr = int(r["cmd"], 16)
                self.assertEqual(struct.unpack("<iiii", mem.read(act_addr + 0x14, 16)), (1, 1, 16, 16))
                self.assertEqual(mem.u8(act_addr + OW.CMD_DECLARE_WAR_FLAG_OFF), 1)
                self.assertEqual(mem.i32(cmd_addr + 0x24), 1)
                self.assertEqual(mem.u64(cmd_addr + 0x28), act_addr)


class TestP3TurnEngineDSLAndInspect(unittest.TestCase):
    def test_validate_plan_accepts_all_17_p3_actions_and_rejects_bad_enum(self):
        actions = [
            {"op": "naval_invasion", "args": {"army": "0x10", "source": 100, "target": 200, "dry_run": True}},
            {"op": "arm_coastal_assault", "args": {
                "naval_orders_group": "0x10", "naval_source_province": 100,
                "naval_target_province": 200, "target_enemy": "ENG", "sea_regions": [18],
            }},
            {"op": "disarm_coastal_assault", "args": {"reason": "test"}},
            {"op": "create_intelligence_agency", "args": {"dry_run": True}},
            {"op": "upgrade_intelligence_agency", "args": {"key": "upgrade_passive_defense", "dry_run": True}},
            {"op": "recruit_operative", "args": {"handle": [4713, 1040], "dry_run": True}},
            {"op": "become_spymaster", "args": {"dry_run": True}},
            {"op": "create_operation", "args": {"operation_id": 5, "target": "ENG", "operatives": [[4713, 1040]]}},
            {"op": "launch_operation", "args": {"handle": [99, 1]}},
            {"op": "set_operative_mission", "args": {"operatives": ["GER_nikolaus_ritter"], "mission": "build_intel_network", "target": "ENG"}},
            {"op": "recruit_scientist", "args": {"scientist": [73, 1924]}},
            {"op": "attach_scientist", "args": {"facility": [83, 2], "scientist": "GER_karl_becker"}},
            {"op": "unattach_scientist", "args": {"scientist": [73, 1924], "facility": [83, 2]}},
            {"op": "start_special_project", "args": {"facility": [83, 2], "project": [86, 1]}},
            {"op": "stop_special_project", "args": {"project": [86, 1]}},
            {"op": "select_prototype_reward", "args": {"project": [86, 1], "reward_id": 3, "option": 1}},
            {"op": "diplomatic_action", "args": {"action": "improve_relation", "target": "ITA", "dry_run": True}},
        ]
        # 分两批验证（单批上限 MAX_ACTIONS_PER_TURN = 15）
        ok1, err1 = turnengine.validate_plan({"actions": actions[:12]})
        self.assertTrue(ok1, err1)
        ok2, err2 = turnengine.validate_plan({"actions": actions[12:]})
        self.assertTrue(ok2, err2)

        # 非法外交枚举被严厉拒绝
        ok_bad, err_bad = turnengine.validate_plan({
            "actions": [{"op": "diplomatic_action", "args": {"action": "annex_world", "target": "ENG"}}]
        })
        self.assertFalse(ok_bad)
        self.assertTrue(err_bad)

    def test_inspect_intelligence_and_special_projects_topics(self):
        self.assertIn("intelligence", turnengine.ALLOWED_INSPECT_TOPICS)
        self.assertIn("special_projects", turnengine.ALLOWED_INSPECT_TOPICS)
        g = SimpleNamespace(player_tag=lambda: "GER")
        with mock.patch.object(intel_win, "agency_status", return_value={"ok": True, "name": "Abwehr"}), \
                mock.patch.object(projects_win, "special_projects_status", return_value={"ok": True, "facility_count": 2}):
            res = turnengine.inspect_topics(
                g,
                [{"topic": "intelligence"}, {"topic": "special_projects"}],
                tag="GER",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["results"][0]["data"]["name"], "Abwehr")
        self.assertEqual(res["results"][1]["data"]["facility_count"], 2)

    def test_intel_find_game_dir_uses_config_and_scans_upgrades(self):
        with tempfile.TemporaryDirectory() as td:
            upg_dir = os.path.join(td, "common", "intelligence_agency_upgrades")
            os.makedirs(upg_dir, exist_ok=True)
            with open(os.path.join(upg_dir, "00_upgrades.txt"), "w", encoding="utf-8") as fh:
                fh.write("upgrade_passive_defense = {\n}\nupgrade_form_department = {\n}\n")
            import config as _cfg
            with mock.patch.object(_cfg, "game_dir", return_value=td):
                self.assertEqual(intel_win._find_game_dir(), td)
                cat = intel_win.agency_upgrade_catalog(g=None)
            self.assertTrue(cat["ok"])
            keys = {u["key"] for u in cat["upgrades"]}
            self.assertIn("upgrade_passive_defense", keys)
            self.assertIn("upgrade_form_department", keys)
            self.assertEqual(cat["completed_count"], 0)

    def test_inspect_diplomatic_actions_topic(self):
        self.assertIn("diplomatic_actions", turnengine.ALLOWED_INSPECT_TOPICS)
        g = SimpleNamespace(player_tag=lambda: "GER")
        res = turnengine.inspect_topics(g, [{"topic": "diplomatic_actions"}], tag="GER")
        self.assertTrue(res["ok"])
        data = res["results"][0]["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 19)
        self.assertIn("improve_relation", data["actions"])
        self.assertIn("call_ally", data["high_impact_actions"])

    def test_coastal_assault_reuses_preplanned_naval_order_id(self):
        with tempfile.TemporaryDirectory() as td:
            st_path = os.path.join(td, "coastal.json")
            calls = []

            def _fake_naval_inv(og, **kw):
                calls.append((og, dict(kw)))
                return {"ok": True, "order_id": kw.get("order_id", 0)}

            g = SimpleNamespace(
                player_tag=lambda: "GER",
                naval_invasion=_fake_naval_inv,
            )
            ok_v, err_v = turnengine.validate_plan({
                "actions": [{
                    "op": "arm_coastal_assault",
                    "args": {
                        "army": "0x10",
                        "source": 575,
                        "target": 3501,
                        "enemy": "ENG",
                        "order_id": 37,
                        "sea_regions": [18],
                    },
                }]
            })
            self.assertTrue(ok_v, err_v)

            with mock.patch.object(
                paradrop_sm,
                "evaluate_coastal_readiness",
                return_value={"ready": True, "missing": [], "checks": {"at_war_with_target": True}},
            ):
                armed = paradrop_sm.arm_coastal_assault(
                    g,
                    naval_orders_group="0x10",
                    naval_source_province=575,
                    naval_target_province=3501,
                    target_enemy="ENG",
                    naval_order_id=37,
                    sea_regions=[18],
                    state_path=st_path,
                )
                self.assertTrue(armed["ok"])
                self.assertEqual(armed["task"]["naval_order_id"], 37)

                polled = paradrop_sm.poll_coastal_assault(
                    g, tag="GER", cur_enemies=["ENG"], state_path=st_path
                )
            self.assertTrue(polled["triggered"])
            self.assertTrue(polled["force_pause"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1].get("order_id"), 37)
            self.assertTrue(calls[0][1].get("confirm"))


if __name__ == "__main__":
    unittest.main()
