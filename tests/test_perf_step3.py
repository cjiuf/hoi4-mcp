"""P3.4 性能优化第 3 步：5 处高频只读循环 fastmem.read_batch vs 纯 Python 等价与回落单测。

覆盖目标：
  1. calling/airops_win.py::airbase_wings
  2. calling/domains/military_land.py::conveyors
  3. calling/domains/economy.py::production_lines
  4. calling/armyops_win.py::orders & orders_of
  5. calling/domains/economy_build.py::construction_queue
"""
from __future__ import annotations

import os
import struct
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CALLING = os.path.join(ROOT, "calling")
if CALLING not in sys.path:
    sys.path.insert(0, CALLING)

import airops_win
import armyops_win
import fastmem
import offsets_win as OW
from domains.economy import EconomyMixin
from domains.economy_build import EconomyBuildMixin
from domains.military_land import MilitaryLandMixin


class _BufMem:
    """带读计数统计的纯内存仿真进程。"""

    def __init__(self, base: int = 0x7FF700000000):
        self.base = base
        self.pid = 99999
        self._blocks: dict[int, bytearray] = {}
        self.scalar_reads = 0

    def alloc(self, addr: int, size: int) -> int:
        self._blocks[addr] = bytearray(size)
        return addr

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
            assert heap_addr > 0
            self.alloc(heap_addr, len(raw) + 1)
            self.write(heap_addr, raw + b"\x00")
            self.write(addr, struct.pack("<QQQQ", heap_addr, 0, len(raw), len(raw)))

    def write_pdx_array(self, obj: int, off: int, data_addr: int, size: int, cap: int = 0) -> None:
        cap = max(cap, size)
        self.write(obj + off, struct.pack("<QiiQ", data_addr, cap, size, self.base + OW.G_DEFAULT_ALLOC))

    def _raw_slice(self, addr: int, size: int) -> bytes:
        for start, buf in self._blocks.items():
            if start <= addr and addr + size <= start + len(buf):
                off = addr - start
                return bytes(buf[off:off + size])
        raise OSError("unmapped read %#x+%d" % (addr, size))

    def read(self, addr: int, size: int) -> bytes:
        self.scalar_reads += 1
        return self._raw_slice(addr, size)

    def try_read(self, addr: int, size: int):
        try:
            return self.read(addr, size)
        except OSError:
            return None

    def try_u64(self, addr: int):
        raw = self.try_read(addr, 8)
        return struct.unpack("<Q", raw)[0] if raw and len(raw) == 8 else None

    def u8(self, addr: int) -> int:
        return self.read(addr, 1)[0]

    def u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read(addr, 4))[0]

    def i32(self, addr: int) -> int:
        return struct.unpack("<i", self.read(addr, 4))[0]

    def u64(self, addr: int) -> int:
        return struct.unpack("<Q", self.read(addr, 8))[0]

    def i64(self, addr: int) -> int:
        return struct.unpack("<q", self.read(addr, 8))[0]

    def cstr(self, addr: int, max_len: int = 256) -> str:
        raw = self.read(addr, max_len)
        end = raw.find(b"\x00")
        return raw[:end if end >= 0 else max_len].decode("utf-8", "replace")

    def stdstring(self, addr: int) -> str:
        n = self.u64(addr + 0x10)
        cap = self.u64(addr + 0x18)
        if not (0 < n <= cap < 256):
            return ""
        b = self.read(addr, n) if cap <= 15 else self.read(self.u64(addr), n)
        return b.decode("utf-8", "replace")


def _make_batch_reader(mem: _BufMem, counter: list):
    def _batch(proc, reqs):
        counter[0] += 1
        out = []
        for a, s in reqs:
            try:
                out.append(mem._raw_slice(int(a), int(s)))
            except OSError:
                out.append(None)
        return out
    return _batch


class _FakeEcoGame(EconomyMixin, EconomyBuildMixin, MilitaryLandMixin):
    def __init__(self, mem: _BufMem, country_ptr: int):
        self.p = mem
        self._country_ptr = country_ptr
        self._eq_by_id = {15400: "infantry_equipment_1", 15401: "medium_tank_chassis_1", 20001: "submarine_2"}
        self._eq_by_name = {v: k for k, v in self._eq_by_id.items()}
        self._bld_by_id = {20002: "arms_factory", 20013: "industrial_complex"}
        self._bld_by_key = {v: {"id": k, "name": v, "ptr": 0, "province_level": False} for k, v in self._bld_by_id.items()}
        self.oi = SimpleNamespace(class_of=lambda _ptr: "CRailwayProductionLine")

    def _rs_tag_key(self, tag=None):
        return str(tag or "GER").upper()

    def _c(self, tag=None):
        return SimpleNamespace(ptr=self._country_ptr, tag="GER", tag_id=1, modifiers=lambda: {})

    def handle_of(self, ptr):
        ht, hi = struct.unpack("<ii", self.p.read(ptr + 0x08, 8))
        return {"type": ht, "id": hi} if ht else {}


class TestPerfStep3(unittest.TestCase):
    def test_orders_and_orders_of_batch_equivalence_and_fallback(self):
        mem = _BufMem()
        og = mem.alloc(0x100000, 0x200)
        arr = mem.alloc(0x110000, 0x40)
        optrs = []
        for idx in range(4):
            o = mem.alloc(0x200000 + idx * 0x400, 0x300)
            mem.write(o + 0x30, struct.pack("<i", 2 if idx < 2 else 1))
            mem.write(o + 0x21C, struct.pack("<i", 6 + idx))
            mem.write(o + 0x244, struct.pack("<i", 100 + idx))
            mem.write(o + 0x258, struct.pack("<ii", 66, 10 + idx))
            mem.write(o + 0x260, struct.pack("<i", idx + 1))
            mem.write(o + 0x268, struct.pack("<q", idx * 1000))
            mem.write(o + 0x270, struct.pack("<q", 100000))
            mem.write(o + 0x298, bytes([idx % 2]))
            optrs.append(o)
        mem.write(arr, struct.pack("<4Q", *optrs))
        mem.write_pdx_array(og, OW.ORDER_OG_ORDERS, arr, 4)
        g = SimpleNamespace(p=mem)

        batch_calls = [0]
        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", side_effect=_make_batch_reader(mem, batch_calls)):
            fast_orders = armyops_win.orders(g, og)
            fast_of = armyops_win.orders_of(g, og)
        reads_fast = mem.scalar_reads

        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", return_value=None):
            py_orders = armyops_win.orders(g, og)
            py_of = armyops_win.orders_of(g, og)
        reads_py = mem.scalar_reads

        self.assertEqual(fast_orders, py_orders)
        self.assertEqual(fast_of, py_of)
        self.assertGreaterEqual(batch_calls[0], 2)
        self.assertLess(reads_fast, reads_py)

        # 异常回落容错
        with mock.patch.object(fastmem, "read_batch", side_effect=RuntimeError("boom")):
            self.assertEqual(armyops_win.orders(g, og), py_orders)

    def test_airbase_wings_batch_equivalence_and_fallback(self):
        mem = _BufMem()
        gs = mem.alloc(0x100000, 0x800)
        mem.alloc(mem.base + OW.G_GAMESTATE, 8)
        mem.write(mem.base + OW.G_GAMESTATE, struct.pack("<Q", gs))
        sam = mem.alloc(0x101000, 0x100)
        sa_arr = mem.alloc(0x102000, 0x40)
        sa = mem.alloc(0x103000, 0x100)
        abm = mem.alloc(0x104000, 0x100)
        ab_arr = mem.alloc(0x105000, 0x40)
        ab = mem.alloc(0x106000, 0x100)
        c_arr = mem.alloc(0x107000, 0x40)
        abc = mem.alloc(0x108000, 0x100)
        p_arr = mem.alloc(0x109000, 0x40)
        pool = mem.alloc(0x10A000, 0x100)
        wdef = mem.alloc(0x10B000, 0x600)
        w_arr = mem.alloc(0x10C000, 0x40)
        sr = mem.alloc(0x10D000, 0x100)
        lp_arr = mem.alloc(0x10E000, 0x100)
        lp_provs = mem.alloc(0x10F000, 0x20)

        mem.write(gs + OW.AIR_GS_MGR, struct.pack("<Q", sam))
        mem.write(lp_provs, struct.pack("<i", 6521))
        mem.write(lp_arr + 2 * 0x18, struct.pack("<QiiQ", lp_provs, 1, 1, 0))
        mem.write_pdx_array(sam, OW.AIR_SAM_LAND_AIRBASE_PROVS, lp_arr, 3)

        mem.write(sa_arr + 8, struct.pack("<Q", sa))
        mem.write_pdx_array(sam, OW.AIR_SAM_STRAT_AIRS, sa_arr, 2)
        mem.write(sa + OW.AIR_SA_OWNER, struct.pack("<I", 1))
        mem.write(sa + OW.AIR_SA_AIRBASE_MGR, struct.pack("<Q", abm))

        mem.write(ab_arr + 2 * 8, struct.pack("<Q", ab))
        mem.write_pdx_array(abm, OW.AIR_ABM_AIRBASES, ab_arr, 3)
        mem.write(c_arr + 8, struct.pack("<Q", abc))
        mem.write_pdx_array(ab, OW.AIR_AB_COUNTRIES, c_arr, 2)
        mem.write(p_arr, struct.pack("<Q", pool))
        mem.write_pdx_array(abc, OW.AIR_ABC_POOLS, p_arr, 1)

        mem.write(pool + OW.AIR_AWP_DEF, struct.pack("<Q", wdef))
        mem.write_stdstring(wdef + 0x18, "transport_plane")
        mem.write(wdef + OW.AIR_AWDEF_MISSION_FLAGS, struct.pack("<Q", OW.AIR_AWDEF_PARADROP_BIT))
        mem.write(sr + OW.AIR_STRAT_REGION_ID, struct.pack("<i", 19))

        wptrs = []
        for idx in range(3):
            w = mem.alloc(0x300000 + idx * 0x600, 0x540)
            h_val = ((100 + idx) << 32) | 69
            mem.write(w + 0x18, struct.pack("<Q", h_val))
            mem.write(w + OW.AIR_WING_MIN_0x60, struct.pack("<i", 50))
            mem.write(w + OW.AIR_WING_CUR_0x64, struct.pack("<i", 100))
            mem.write(w + OW.AIR_WING_BUSY_0x79, b"\x00")
            mem.write(w + OW.AIR_WING_PLANES, struct.pack("<I", 100))
            mem.write(w + OW.AIR_WING_MISSION, struct.pack("<I", 0 if idx == 0 else 1))
            mem.write(w + OW.AIR_WING_MISSION_ON, struct.pack("<I", 0 if idx == 0 else 1))
            mem.write(w + OW.AIR_WING_TARGET_REGION_PTR, struct.pack("<Q", sr if idx > 0 else 0))
            mem.write(w + OW.AIR_WING_RANGE, struct.pack("<q", 100000000))
            wptrs.append(w)
        mem.write(w_arr, struct.pack("<3Q", *wptrs))
        mem.write_pdx_array(pool, OW.AIR_AWP_WINGS, w_arr, 3)

        g = SimpleNamespace(p=mem, gamestate=gs, _c=lambda _t=None: SimpleNamespace(tag="GER", tag_id=1))

        batch_calls = [0]
        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", side_effect=_make_batch_reader(mem, batch_calls)):
            fast_res = airops_win.airbase_wings(g, "GER")
        reads_fast = mem.scalar_reads

        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", return_value=None):
            py_res = airops_win.airbase_wings(g, "GER")
        reads_py = mem.scalar_reads

        self.assertEqual(fast_res, py_res)
        self.assertGreaterEqual(batch_calls[0], 2)
        self.assertLess(reads_fast, reads_py)
        self.assertEqual(fast_res["airbases"][0]["available_paradrop_planes"], 100)
        self.assertEqual(fast_res["airbases"][0]["wings"][1]["target_region"], 19)

    def test_production_lines_batch_equivalence_and_fallback(self):
        mem = _BufMem()
        co = mem.alloc(0x100000, 0x1000)
        ps = mem.alloc(0x102000, 0x100)
        l_arr = mem.alloc(0x103000, 0x40)
        mem.write(co + OW.CO_PRODUCTION_STATUS, struct.pack("<Q", ps))

        lptrs = []
        # 产线 0: 军工（短 SSO 变体名 + 实时效率数组）
        l0 = mem.alloc(0x200000, 0x120)
        v0 = mem.alloc(0x210000, 0x80)
        eff0 = mem.alloc(0x220000, 0x40)
        mem.write(v0 + OW.VARIANT_HANDLE, struct.pack("<ii", 70, 501))
        mem.write(v0 + OW.EV_TYPE_ID, struct.pack("<i", 15400))
        mem.write_stdstring(v0 + OW.VARIANT_NAME, "Kar98k")
        mem.write(eff0, struct.pack("<2q", int(80.0 * OW.ML_EFFICIENCY_Q15_SCALE), int(90.0 * OW.ML_EFFICIENCY_Q15_SCALE)))
        mem.write(l0 + 0x00, struct.pack("<Q", mem.base + OW.VT_MIL_LINE))
        mem.write(l0 + OW.ML_FACTORIES, struct.pack("<i", 2))
        mem.write(l0 + OW.ML_UNIT_COST, struct.pack("<q", 50000))
        mem.write(l0 + OW.ML_OUTPUT, struct.pack("<q", 1000000))
        mem.write(l0 + OW.ML_EFF_COST, struct.pack("<q", 12500))
        mem.write(l0 + OW.ML_VARIANT, struct.pack("<Q", v0))
        mem.write_pdx_array(l0, OW.ML_EFFICIENCY_ARR, eff0, 2, cap=150)
        mem.write(l0 + OW.ML_PRIORITY, struct.pack("<i", 1))
        lptrs.append(l0)

        # 产线 1: 军工（超长堆字符串变体名）
        l1 = mem.alloc(0x201000, 0x120)
        v1 = mem.alloc(0x211000, 0x80)
        eff1 = mem.alloc(0x221000, 0x40)
        mem.write(v1 + OW.VARIANT_HANDLE, struct.pack("<ii", 70, 502))
        mem.write(v1 + OW.EV_TYPE_ID, struct.pack("<i", 15401))
        mem.write_stdstring(v1 + OW.VARIANT_NAME, "Panzerkampfwagen_IV_Ausf_F2", heap_addr=0x231000)
        mem.write(eff1, struct.pack("<q", int(65.5 * OW.ML_EFFICIENCY_Q15_SCALE)))
        mem.write(l1 + 0x00, struct.pack("<Q", mem.base + OW.VT_MIL_LINE))
        mem.write(l1 + OW.ML_FACTORIES, struct.pack("<i", 1))
        mem.write(l1 + OW.ML_UNIT_COST, struct.pack("<q", 1200000))
        mem.write(l1 + OW.ML_OUTPUT, struct.pack("<q", 450000))
        mem.write(l1 + OW.ML_EFF_COST, struct.pack("<q", 300000))
        mem.write(l1 + OW.ML_VARIANT, struct.pack("<Q", v1))
        mem.write_pdx_array(l1, OW.ML_EFFICIENCY_ARR, eff1, 1, cap=150)
        mem.write(l1 + OW.ML_PRIORITY, struct.pack("<i", 2))
        lptrs.append(l1)

        # 产线 2: 船坞产线
        l2 = mem.alloc(0x202000, 0x120)
        v2 = mem.alloc(0x212000, 0x80)
        mem.write(v2 + OW.VARIANT_HANDLE, struct.pack("<ii", 70, 503))
        mem.write(v2 + OW.EV_TYPE_ID, struct.pack("<i", 20001))
        mem.write_stdstring(v2 + OW.VARIANT_NAME, "Type_VIIB")
        mem.write(l2 + 0x00, struct.pack("<Q", mem.base + OW.VT_NAV_LINE))
        mem.write(l2 + OW.ML_FACTORIES, struct.pack("<i", 5))
        mem.write(l2 + OW.ML_UNIT_COST, struct.pack("<q", 44000000))
        mem.write(l2 + OW.ML_OUTPUT, struct.pack("<q", 1500000))
        mem.write(l2 + OW.ML_EFF_COST, struct.pack("<q", 12000000))
        mem.write(l2 + OW.ML_VARIANT, struct.pack("<Q", v2))
        mem.write(l2 + OW.ML_MAX_EFFICIENCY, struct.pack("<i", 10))
        mem.write(l2 + OW.ML_PRIORITY, struct.pack("<i", 3))
        lptrs.append(l2)

        mem.write(l_arr, struct.pack("<3Q", *lptrs))
        mem.write_pdx_array(ps, OW.PS_LINES, l_arr, 3)

        g = _FakeEcoGame(mem, co)

        batch_calls = [0]
        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", side_effect=_make_batch_reader(mem, batch_calls)):
            fast_res = g.production_lines("GER", include_obsolete=False)
        reads_fast = mem.scalar_reads

        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", return_value=None):
            py_res = g.production_lines("GER", include_obsolete=False)
        reads_py = mem.scalar_reads

        self.assertEqual(fast_res, py_res)
        self.assertEqual(fast_res[0]["efficiency_pct"], 85.0)
        self.assertEqual(fast_res[1]["variant_name"], "Panzerkampfwagen_IV_Ausf_F2")
        self.assertEqual(fast_res[2]["max_dockyards"], 10)
        self.assertGreaterEqual(batch_calls[0], 2)
        self.assertLess(reads_fast, reads_py)

    def test_conveyors_batch_equivalence_and_fallback(self):
        mem = _BufMem()
        co = mem.alloc(0x100000, 0x1000)
        dep = mem.alloc(0x102000, 0x100)
        c_arr = mem.alloc(0x103000, 0x40)
        conv = mem.alloc(0x104000, 0x100)
        tpl = mem.alloc(0x105000, 0x80)
        ln_arr = mem.alloc(0x106000, 0x40)
        ln0 = mem.alloc(0x107000, 0x60)
        ln1 = mem.alloc(0x108000, 0x60)
        md0 = mem.alloc(0x10000001000, 0x100)
        md1 = mem.alloc(0x10000002000, 0x100)

        mem.write(co + OW.CO_DEPLOYMENT_STATUS, struct.pack("<Q", dep))
        mem.write(c_arr, struct.pack("<Q", conv))
        mem.write_pdx_array(dep, OW.CO_DEPLOYMENT_CONVEYORS, c_arr, 1)

        mem.write(conv + 0x08, struct.pack("<ii", 72, 11))
        mem.write(conv + 0x20, struct.pack("<Q", tpl))
        mem.write(conv + 0x48, struct.pack("<i", 2))
        mem.write(conv + 0x4C, struct.pack("<i", 6521))
        mem.write(conv + 0x50, struct.pack("<i", 1))
        mem.write_stdstring(tpl + OW.DT_NAME, "Panzer_Div")

        mem.write(ln_arr, struct.pack("<2Q", ln0, ln1))
        mem.write_pdx_array(conv, 0x78, ln_arr, 2)
        mem.write(ln0 + 0x08, struct.pack("<ii", 71, 201))
        mem.write(ln0 + 0x30, struct.pack("<Q", md0))
        mem.write(ln1 + 0x08, struct.pack("<ii", 71, 202))
        mem.write(ln1 + 0x30, struct.pack("<Q", md1))

        mem.write(md0 + 0x60, struct.pack("<I", 45000))
        mem.write(md0 + 0x68, struct.pack("<q", 92000))
        mem.write(md0 + 0xB0, struct.pack("<i", 9800))
        mem.write(md1 + 0x60, struct.pack("<I", 100000))
        mem.write(md1 + 0x68, struct.pack("<q", 100000))
        mem.write(md1 + 0xB0, struct.pack("<i", 10000))

        g = _FakeEcoGame(mem, co)

        batch_calls = [0]
        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", side_effect=_make_batch_reader(mem, batch_calls)):
            fast_res = g.conveyors("GER")
        reads_fast = mem.scalar_reads

        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", return_value=None):
            py_res = g.conveyors("GER")
        reads_py = mem.scalar_reads

        self.assertEqual(fast_res, py_res)
        self.assertEqual(fast_res[0]["template"], "Panzer_Div")
        self.assertEqual(fast_res[0]["lines_done"], 1)
        self.assertGreaterEqual(batch_calls[0], 3)
        self.assertLess(reads_fast, reads_py)

    def test_construction_queue_batch_equivalence_and_fallback(self):
        mem = _BufMem()
        co = mem.alloc(0x100000, 0x1000)
        ps = mem.alloc(0x102000, 0x100)
        st_arr = mem.alloc(0x103000, 0x40)
        st = mem.alloc(0x104000, 0x200)
        sb_arr = mem.alloc(0x105000, 0x40)
        bld0 = mem.alloc(0x106000, 0x80)
        cq_arr = mem.alloc(0x107000, 0x40)
        line0 = mem.alloc(0x108000, 0xA0)
        line1 = mem.alloc(0x109000, 0xA0)

        mem.write(co + OW.CO_PRODUCTION_STATUS, struct.pack("<Q", ps))
        mem.write(st_arr, struct.pack("<Q", st))
        mem.write_pdx_array(co, OW.CO_STATES, st_arr, 1)
        mem.write(st + OW.ST_ID, struct.pack("<i", 64))
        mem.write(sb_arr, struct.pack("<Q", bld0))
        mem.write_pdx_array(st, OW.ST_BUILDINGS, sb_arr, 1)
        mem.write(bld0 + OW.BG_TYPE_ID, struct.pack("<i", 20002))
        mem.write(bld0 + OW.BG_LEVEL, struct.pack("<h", 7))

        mem.write(line0 + 0x00, struct.pack("<Q", mem.base + OW.VT_BUILDING_LINE))
        mem.write(line0 + 0x18, struct.pack("<i", 15))
        mem.write(line0 + OW.BL_COST, struct.pack("<q", 7200 * OW.FIXED))
        mem.write(line0 + OW.BL_RATE, struct.pack("<q", 75 * OW.FIXED))
        mem.write(line0 + OW.BL_PROGRESS, struct.pack("<q", 3600 * OW.FIXED))
        mem.write(line0 + OW.BL_BUILDING, struct.pack("<Q", bld0))

        mem.write(line1 + 0x00, struct.pack("<Q", mem.base + 0x123456))
        mem.write(line1 + 0x18, struct.pack("<i", 5))

        mem.write(cq_arr, struct.pack("<2Q", line0, line1))
        mem.write_pdx_array(ps, OW.PS_CONSTRUCTION, cq_arr, 2)

        g = _FakeEcoGame(mem, co)

        batch_calls = [0]
        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", side_effect=_make_batch_reader(mem, batch_calls)):
            fast_res = g.construction_queue("GER")
        reads_fast = mem.scalar_reads

        mem.scalar_reads = 0
        with mock.patch.object(fastmem, "read_batch", return_value=None):
            py_res = g.construction_queue("GER")
        reads_py = mem.scalar_reads

        self.assertEqual(fast_res, py_res)
        self.assertEqual(fast_res[0]["building"], "arms_factory")
        self.assertEqual(fast_res[0]["state"], 64)
        self.assertEqual(fast_res[1]["building"], "railway")
        self.assertGreaterEqual(batch_calls[0], 3)
        self.assertLess(reads_fast, reads_py)


if __name__ == "__main__":
    unittest.main()
