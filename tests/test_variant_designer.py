# -*- coding: utf-8 -*-
"""P1 装备设计器（Variant Builder）离线单元测试。

覆盖：
1. designmeta 静态脚本解析（槽位继承/覆写、mission_type_stats、升级门槛、特别工程门禁、纯 JSON 缓存无 .pkl）；
2. validate_design 合法性校验（非法槽位、跨分类模块、缺必选槽、数量上限、升级科技上限、飞机推重比、XP 计费）；
3. resolve_preset 陆/空/海科技自适应降级与飞机减重裁剪；
4. variant_win 四大命令二进制字节布局精确核验（Create 0x190 / Update 0x180 / SetObsolete 0x38 / Rename 0x50）；
5. 0 注入 XP 预算拦截与三态回读核验（verified / rejected / unverified）；
6. Plan DSL 参数规范与 equipment_designer 详查主题契约、fastmem/纯 Python 等价读取。

严禁 import mcp.tools.*（遵循仓内契约测试红线）。
"""
from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CALLING = os.path.join(ROOT, "calling")
if CALLING not in sys.path:
    sys.path.insert(0, CALLING)

import designmeta as DM  # noqa: E402
import offsets as O  # noqa: E402
import offsets_win as OW  # noqa: E402
import turnengine as TE  # noqa: E402
import variant_win as VW  # noqa: E402


# ---------------------------------------------------------------------------
# 轻量离线模拟游戏脚本目录与 FakeProc / FakeGame
# ---------------------------------------------------------------------------

_MINI_TANK_TXT = """
equipments = {
    medium_tank_chassis = {
        year = 1934
        is_archetype = yes
        is_buildable = no
        type = armor
        interface_category = interface_category_armor
        module_slots = {
            turret_type_slot = {
                required = yes
                allowed_module_categories = { tank_medium_turret_type }
            }
            main_armament_slot = {
                required = yes
                allowed_module_categories = { tank_small_main_armament tank_medium_main_armament }
            }
            suspension_type_slot = {
                required = yes
                allowed_module_categories = { tank_suspension_type }
            }
            armor_type_slot = {
                required = yes
                allowed_module_categories = { tank_armor_type }
            }
            engine_type_slot = {
                required = yes
                allowed_module_categories = { tank_engine_type }
            }
            special_type_slot_1 = {
                required = no
                allowed_module_categories = { tank_radio_module tank_special_module }
            }
            special_type_slot_2 = {
                required = no
                allowed_module_categories = { tank_radio_module tank_special_module }
            }
        }
        module_count_limit = {
            module = sloped_armor
            count < 2
        }
        module_count_limit = {
            category = tank_radio_module
            count < 2
        }
        default_modules = {
            main_armament_slot = empty
            turret_type_slot = tank_medium_one_man_tank_turret
            suspension_type_slot = tank_bogie_suspension
            armor_type_slot = tank_riveted_armor
            engine_type_slot = tank_gasoline_engine
        }
        build_cost_ic = 4
        reliability = 0.8
        maximum_speed = 4
        armor_value = 20
        resources = { steel = 1 }
    }
    medium_tank_chassis_1 = {
        year = 1938
        archetype = medium_tank_chassis
        module_slots = inherit
        upgrades = { tank_nsb_engine_upgrade tank_nsb_armor_upgrade }
        build_cost_ic = 5
        armor_value = 30
    }
    medium_tank_chassis_2 = {
        year = 1940
        archetype = medium_tank_chassis
        parent = medium_tank_chassis_1
        module_slots = inherit
        upgrades = { tank_nsb_engine_upgrade tank_nsb_armor_upgrade }
        build_cost_ic = 6
        armor_value = 40
    }
}
"""

_MINI_PLANE_TXT = """
equipments = {
    small_plane_airframe = {
        year = 1933
        is_archetype = yes
        is_buildable = no
        type = fighter
        interface_category = interface_category_air
        build_cost_ic = 4
        reliability = 0.8
        air_range = 500
        maximum_speed = 400
        module_slots = {
            fixed_main_weapon_slot = {
                required = yes
                allowed_module_categories = { fighter_weapon cas_weapon }
            }
            fixed_auxiliary_weapon_slot_1 = {
                required = no
                allowed_module_categories = { fighter_weapon cas_weapon }
            }
            engine_type_slot = {
                required = yes
                allowed_module_categories = { plane_engine_type }
            }
            special_type_slot_1 = {
                required = no
                allowed_module_categories = { plane_special_module_small }
            }
            special_type_slot_2 = {
                required = no
                allowed_module_categories = { plane_special_module_small }
            }
        }
        module_count_limit = {
            module = drop_tanks
            count < 2
        }
        default_modules = {
            engine_type_slot = engine_1_1x
        }
    }
    small_plane_airframe_1 = {
        year = 1936
        archetype = small_plane_airframe
        module_slots = inherit
    }
}
"""

_MINI_SHIP_TXT = """
equipments = {
    ship_hull_light = {
        year = 1922
        is_archetype = yes
        is_buildable = no
        type = screen_ship
        interface_category = interface_category_screen_ships
        build_cost_ic = 400
        naval_speed = 32
        reliability = 0.8
        module_slots = {
            fixed_ship_battery_slot = {
                required = yes
                allowed_module_categories = { ship_light_battery }
            }
            fixed_ship_engine_slot = {
                required = yes
                allowed_module_categories = { light_ship_engine }
            }
            mid_1_custom_slot = {
                required = no
                allowed_module_categories = { ship_depth_charge ship_torpedo }
            }
        }
        default_modules = {
            fixed_ship_engine_slot = light_ship_engine_1
        }
    }
    ship_hull_light_1 = {
        year = 1922
        archetype = ship_hull_light
        module_slots = inherit
    }
    ship_hull_light_2 = {
        year = 1936
        archetype = ship_hull_light
        parent = ship_hull_light_1
        module_slots = inherit
    }
}
"""

_MINI_MODULES_TXT = """
equipment_modules = {
    tank_medium_one_man_tank_turret = {
        category = tank_medium_turret_type
        add_stats = { build_cost_ic = 1 breakthrough = 8 }
    }
    tank_medium_three_man_tank_turret = {
        category = tank_medium_turret_type
        parent = tank_medium_one_man_tank_turret
        add_stats = { build_cost_ic = 2 breakthrough = 18 }
    }
    tank_small_cannon = {
        category = tank_small_main_armament
        add_stats = { soft_attack = 10 hard_attack = 5 build_cost_ic = 1 }
    }
    tank_close_support_gun = {
        category = tank_small_main_armament
        add_stats = { soft_attack = 20 hard_attack = 5 build_cost_ic = 2 }
    }
    tank_medium_howitzer = {
        category = tank_medium_main_armament
        add_stats = { soft_attack = 32 hard_attack = 4 build_cost_ic = 3 }
    }
    tank_bogie_suspension = {
        category = tank_suspension_type
        add_stats = { build_cost_ic = 0 }
    }
    tank_torsion_bar_suspension = {
        category = tank_suspension_type
        add_stats = { build_cost_ic = 1 reliability = 0.15 }
    }
    tank_riveted_armor = {
        category = tank_armor_type
        xp_cost = 8
        multiply_stats = { build_cost_ic = -0.2 }
    }
    tank_welded_armor = {
        category = tank_armor_type
        xp_cost = 8
        multiply_stats = { armor_value = 0.3 }
        build_cost_resources = { chromium = 1 }
    }
    tank_gasoline_engine = {
        category = tank_engine_type
        add_stats = { build_cost_ic = 1 maximum_speed = 1.0 }
    }
    tank_radio_1 = {
        category = tank_radio_module
        add_stats = { build_cost_ic = 0.5 breakthrough = 2 }
    }
    sloped_armor = {
        category = tank_special_module
        add_stats = { build_cost_ic = 1 }
        multiply_stats = { armor_value = 0.2 }
    }
    wet_ammo_storage = {
        category = tank_special_module
        add_stats = { build_cost_ic = 1 reliability = 0.15 }
    }
    engine_1_1x = {
        category = plane_engine_type
        add_stats = { thrust = 11 build_cost_ic = 12 }
    }
    engine_2_1x = {
        category = plane_engine_type
        parent = engine_1_1x
        add_stats = { thrust = 16 build_cost_ic = 14 }
    }
    light_mg_2x = {
        category = fighter_weapon
        xp_cost = 1
        add_stats = { air_attack = 6 weight = 2 build_cost_ic = 1 }
    }
    light_mg_4x = {
        category = fighter_weapon
        xp_cost = 1
        add_stats = { air_attack = 10 weight = 4 build_cost_ic = 2 }
    }
    heavy_mg_4x = {
        category = fighter_weapon
        xp_cost = 1
        add_stats = { air_attack = 16 weight = 6 build_cost_ic = 3 }
    }
    bomb_locks = {
        category = cas_weapon
        xp_cost = 2
        add_stats = { build_cost_ic = 1 }
        mission_type_stats = {
            limit = { cas }
            add_stats = { weight = 5 air_ground_attack = 6 }
        }
    }
    drop_tanks = {
        category = plane_special_module_small
        xp_cost = 2
        add_stats = { weight = 3 build_cost_ic = 1 }
        multiply_stats = { air_range = 0.25 }
    }
    armor_plate_small = {
        category = plane_special_module_small
        xp_cost = 2
        add_stats = { weight = 4 air_defence = 4 build_cost_ic = 1 }
    }
    ship_light_battery_1 = {
        category = ship_light_battery
        add_stats = { lg_attack = 1 build_cost_ic = 90 }
    }
    light_ship_engine_1 = {
        category = light_ship_engine
        add_stats = { build_cost_ic = 80 }
    }
    ship_depth_charge_1 = {
        category = ship_depth_charge
        add_stats = { sub_attack = 8 build_cost_ic = 50 }
    }
    heavy_ship_nuclear_engine_1 = {
        category = light_ship_engine
        add_stats = { build_cost_ic = 500 }
    }
}
"""

_MINI_UPGRADES_TXT = """
upgrades = {
    tank_nsb_engine_upgrade = {
        max_level = 20
        cost = land
        linear_cost = { cost_by_level = 1 }
        level_requirements = {
            5 = { has_tech = engine_tech_1 }
            10 = { has_tech = engine_tech_2 }
        }
        reliability = -0.015
        add_stats = { build_cost_ic = 0.1 maximum_speed = 0.1 }
    }
    tank_nsb_armor_upgrade = {
        max_level = 20
        cost = land
        linear_cost = { cost_by_level = 1 }
        level_requirements = {
            5 = { has_tech = armor_tech_1 }
        }
        reliability = -0.015
        add_stats = { build_cost_ic = 0.2 armor_value = 2.5 }
    }
}
"""

_MINI_TECHS_TXT = """
technologies = {
    gwtank_chassis = {
        enable_equipment_modules = {
            tank_medium_one_man_tank_turret tank_medium_three_man_tank_turret
            tank_bogie_suspension tank_torsion_bar_suspension
            tank_riveted_armor tank_gasoline_engine sloped_armor wet_ammo_storage
        }
    }
    basic_medium_tank_chassis = {
        enable_equipments = { medium_tank_chassis_1 }
    }
    improved_medium_tank_chassis = {
        enable_equipments = { medium_tank_chassis_2 }
    }
    interwar_artillery = {
        enable_equipment_modules = { tank_small_cannon tank_close_support_gun }
    }
    artillery1 = {
        enable_equipment_modules = { tank_medium_howitzer }
    }
    armor_tech_1 = {
        enable_equipment_modules = { tank_welded_armor }
    }
    radio = {
        enable_equipment_modules = { tank_radio_1 }
    }
    iw_small_airframe = {
        enable_equipment_modules = { engine_1_1x light_mg_2x }
    }
    basic_small_airframe = {
        enable_equipments = { small_plane_airframe_1 }
    }
    aa_lmg = {
        enable_equipment_modules = { light_mg_4x }
    }
    aa_hmg = {
        enable_equipment_modules = { heavy_mg_4x }
    }
    engines_2 = {
        enable_equipment_modules = { engine_2_1x }
    }
    early_bombs = {
        enable_equipment_modules = { bomb_locks }
    }
    range_improvements = {
        enable_equipment_modules = { drop_tanks }
    }
    survivability_studies = {
        enable_equipment_modules = { armor_plate_small }
    }
    early_ship_hull_light = {
        enable_equipments = { ship_hull_light_1 }
        enable_equipment_modules = { ship_light_battery_1 light_ship_engine_1 }
    }
    basic_ship_hull_light = {
        enable_equipments = { ship_hull_light_2 }
    }
    basic_depth_charges = {
        enable_equipment_modules = { ship_depth_charge_1 }
    }
}
"""

_MINI_SP_TXT = """
sp_nuclear_ship = {
    enable_equipment_modules = { heavy_ship_nuclear_engine_1 }
}
"""


def _build_mini_game_dir(root: str) -> str:
    eq_dir = os.path.join(root, "common", "units", "equipment")
    mod_dir = os.path.join(eq_dir, "modules")
    up_dir = os.path.join(eq_dir, "upgrades")
    tech_dir = os.path.join(root, "common", "technologies")
    sp_dir = os.path.join(root, "common", "special_projects", "projects")
    for d in (eq_dir, mod_dir, up_dir, tech_dir, sp_dir):
        os.makedirs(d, exist_ok=True)
    with open(os.path.join(eq_dir, "tank_chassis.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_TANK_TXT)
    with open(os.path.join(eq_dir, "plane_airframes.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_PLANE_TXT)
    with open(os.path.join(eq_dir, "ship_hull_light.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_SHIP_TXT)
    with open(os.path.join(mod_dir, "00_all_modules.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_MODULES_TXT)
    with open(os.path.join(up_dir, "land_upgrades.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_UPGRADES_TXT)
    with open(os.path.join(tech_dir, "00_techs.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_TECHS_TXT)
    with open(os.path.join(sp_dir, "00_sp.txt"), "w", encoding="utf-8") as f:
        f.write(_MINI_SP_TXT)
    return root


class _FakeMem:
    """极简确定性字节寻址内存模拟（供离线校验二进制布局与纯只读解析）。"""

    def __init__(self, base: int = 0x140000000, pid: int = 99999):
        self.base = base
        self.pid = pid
        self.be = None
        self._chunks: dict[int, bytearray] = {}
        self._next_alloc = 0x200000000

    def alloc_raw(self, size: int) -> int:
        addr = (self._next_alloc + 15) & ~15
        self._next_alloc = addr + max(16, int(size))
        self._chunks[addr] = bytearray(max(16, int(size)))
        return addr

    def _locate(self, addr: int, size: int):
        for start, buf in self._chunks.items():
            if start <= addr and addr + size <= start + len(buf):
                return buf, addr - start
        return None, 0

    def write(self, addr: int, data: bytes):
        buf, off = self._locate(int(addr), len(data))
        if buf is None:
            # 允许直接向新区间写入（如全局基址段）
            self._chunks[int(addr)] = bytearray(data)
            return
        buf[off:off + len(data)] = data

    def read(self, addr: int, size: int) -> bytes:
        buf, off = self._locate(int(addr), int(size))
        if buf is None:
            raise OSError(f"unmapped read {hex(addr)}+{size}")
        return bytes(buf[off:off + int(size)])

    def try_read(self, addr: int, size: int):
        try:
            return self.read(addr, size)
        except OSError:
            return None

    def u8(self, a: int) -> int:
        return self.read(a, 1)[0]

    def i32(self, a: int) -> int:
        return struct.unpack("<i", self.read(a, 4))[0]

    def u64(self, a: int) -> int:
        return struct.unpack("<Q", self.read(a, 8))[0]

    def i64(self, a: int) -> int:
        return struct.unpack("<q", self.read(a, 8))[0]

    def stdstring(self, a: int) -> str:
        n = self.u64(a + 16)
        if not (0 < n < 512):
            return ""
        raw = self.read(a, n) if n <= 15 else self.read(self.u64(a), n)
        return raw.decode("utf-8", "replace")


def _write_fake_str(mem: _FakeMem, addr: int, s: str):
    raw = s.encode("utf-8")
    n = len(raw)
    if n <= 15:
        buf = bytearray(32)
        buf[:n] = raw
        struct.pack_into("<QQ", buf, 16, n, 15)
        mem.write(addr, bytes(buf))
    else:
        hp = mem.alloc_raw(n + 1)
        mem.write(hp, raw + b"\x00")
        mem.write(addr, struct.pack("<QQQQ", hp, 0, n, n))


def _write_fake_pdx_arr(mem: _FakeMem, addr: int, elems: bytes, count: int):
    if count <= 0:
        mem.write(addr, struct.pack("<QiiQ", 0, 0, 0, mem.base + O.G_DEFAULT_ALLOC))
        return 0
    buf = mem.alloc_raw(len(elems))
    mem.write(buf, elems)
    mem.write(addr, struct.pack("<QiiQ", buf, count, count, mem.base + O.G_DEFAULT_ALLOC))
    return buf


class _FakeCountry:
    def __init__(self, tag: str, tag_id: int, ptr: int):
        self.tag = tag
        self.tag_id = tag_id
        self.ptr = ptr


class _FakeGame:
    def __init__(self, mem: _FakeMem, country: _FakeCountry, researched: set[str]):
        self.p = mem
        self._country = country
        self._researched = set(researched)

    def _c(self, tag=None):
        return self._country

    def researched(self, tag=None):
        return sorted(self._researched)


def _setup_fake_live_env(army_xp: float = 100.0, air_xp: float = 50.0, navy_xp: float = 50.0):
    """构造含 CEquipmentDatabase / CCountry / CEquipmentVariant 的完整离线内存镜像。"""
    mem = _FakeMem()
    # 1. CEquipmentDatabase
    db_ptr = mem.alloc_raw(0x200)
    mem.write(db_ptr, struct.pack("<Q", mem.base + OW.DESIGN_VT_EQ_DB))
    mem.write(mem.base + OW.G_EQUIPMENT_DB, struct.pack("<Q", db_ptr))

    # 2. 模块池（CEquipmentModule）
    mod_specs = [
        (28001, 1001, "tank_medium_one_man_tank_turret"),
        (28002, 1001, "tank_medium_three_man_tank_turret"),
        (28003, 1002, "tank_close_support_gun"),
        (28004, 1002, "tank_medium_howitzer"),
        (28005, 1003, "tank_bogie_suspension"),
        (28006, 1003, "tank_torsion_bar_suspension"),
        (28007, 1004, "tank_riveted_armor"),
        (28008, 1004, "tank_welded_armor"),
        (28009, 1005, "tank_gasoline_engine"),
        (28010, 1006, "tank_radio_1"),
        (28011, 1007, "sloped_armor"),
        (28012, 1007, "wet_ammo_storage"),
    ]
    mod_ptrs = []
    mod_by_key = {}
    for mid, cat_id, mkey in mod_specs:
        mp = mem.alloc_raw(0x80)
        mem.write(mp, struct.pack("<Q", mem.base + OW.DESIGN_VT_MODULE))
        mem.write(mp + OW.DESIGN_MOD_ID, struct.pack("<i", mid))
        mem.write(mp + OW.DESIGN_MOD_VALID, bytes([1]))
        _write_fake_str(mem, mp + OW.DESIGN_MOD_KEY, mkey)
        mem.write(mp + OW.DESIGN_MOD_CAT_ID, struct.pack("<i", cat_id))
        mod_ptrs.append(mp)
        mod_by_key[mkey] = mp
    _write_fake_pdx_arr(mem, db_ptr + OW.DESIGN_DB_MODULES, b"".join(struct.pack("<Q", x) for x in mod_ptrs), len(mod_ptrs))

    # 3. 升级定义池（CEquipmentUpgrade）
    upg_specs = [(27973, "tank_nsb_engine_upgrade"), (27974, "tank_nsb_armor_upgrade")]
    upg_ptrs = []
    for uid, ukey in upg_specs:
        up = mem.alloc_raw(0x60)
        mem.write(up, struct.pack("<Q", mem.base + OW.DESIGN_VT_UPGRADE))
        mem.write(up + OW.DESIGN_UPG_ID, struct.pack("<i", uid))
        _write_fake_str(mem, up + OW.DESIGN_UPG_KEY, ukey)
        upg_ptrs.append(up)
    _write_fake_pdx_arr(mem, db_ptr + OW.DESIGN_DB_UPGRADES, b"".join(struct.pack("<Q", x) for x in upg_ptrs), len(upg_ptrs))

    # 4. CEquipmentType (medium_tank_chassis_1) + 7 个槽位
    et_ptr = mem.alloc_raw(0x600)
    mem.write(et_ptr + O.ET_ID, struct.pack("<i", 20330))
    mem.write(et_ptr + OW.DESIGN_ET_VALID, bytes([1]))
    _write_fake_str(mem, et_ptr + O.ET_NAME, "medium_tank_chassis_1")

    slot_specs = [
        (28794, "turret_type_slot", [1001]),
        (28523, "main_armament_slot", [1002]),
        (28795, "suspension_type_slot", [1003]),
        (28796, "armor_type_slot", [1004]),
        (28737, "engine_type_slot", [1005]),
        (28738, "special_type_slot_1", [1006, 1007]),
        (28739, "special_type_slot_2", [1006, 1007]),
    ]
    slots_buf = mem.alloc_raw(len(slot_specs) * OW.DESIGN_SLOT_STRIDE)
    for idx, (sid, skey, cats) in enumerate(slot_specs):
        base_s = slots_buf + idx * OW.DESIGN_SLOT_STRIDE
        mem.write(base_s + OW.DESIGN_SLOT_ID, struct.pack("<i", sid))
        _write_fake_pdx_arr(mem, base_s + OW.DESIGN_SLOT_CATS, b"".join(struct.pack("<i", c) for c in cats), len(cats))
        _write_fake_str(mem, base_s + OW.DESIGN_SLOT_KEY, skey)
    mem.write(
        et_ptr + OW.DESIGN_ET_SLOTS,
        struct.pack("<QiiQ", slots_buf, len(slot_specs), len(slot_specs), mem.base + O.G_DEFAULT_ALLOC),
    )
    _write_fake_pdx_arr(mem, db_ptr + OW.DESIGN_DB_EQ_TYPES, struct.pack("<Q", et_ptr), 1)

    # 5. 空白父变体（medium_tank_chassis_1）
    pvar = mem.alloc_raw(0x500)
    mem.write(pvar, struct.pack("<Q", mem.base + OW.VARIANT_VT))
    mem.write(pvar + OW.VARIANT_HANDLE, struct.pack("<ii", 70, 4758))
    mem.write(pvar + O.EV_TYPE_ID, struct.pack("<i", 20330))
    mem.write(pvar + OW.VARIANT_OWNER_TAG, struct.pack("<i", 1))
    _write_fake_str(mem, pvar + OW.VARIANT_NAME, "")
    mem.write(pvar + OW.VARIANT_UPGRADES, struct.pack("<Q", mem.base + OW.VARIANT_UPGRADES_VT))
    up1_raw = b"".join(struct.pack("<QB7x", up, 0) for up in upg_ptrs)
    _write_fake_pdx_arr(mem, pvar + OW.VARIANT_UP_LEVELS, up1_raw, len(upg_ptrs))
    _write_fake_pdx_arr(mem, pvar + OW.VARIANT_UP_LOCKED, b"", 0)
    _write_fake_pdx_arr(mem, pvar + OW.VARIANT_UP_ENABLED, b"".join(struct.pack("<Q", up) for up in upg_ptrs), len(upg_ptrs))
    def_mods = [
        (28794, mod_by_key["tank_medium_one_man_tank_turret"]),
        (28795, mod_by_key["tank_bogie_suspension"]),
        (28796, mod_by_key["tank_riveted_armor"]),
        (28737, mod_by_key["tank_gasoline_engine"]),
    ]
    _write_fake_pdx_arr(
        mem, pvar + OW.VARIANT_MODULES,
        b"".join(struct.pack("<IIQ", sid, 0, mp) for sid, mp in def_mods),
        len(def_mods),
    )
    mem.write(pvar + OW.VARIANT_EQ_TYPE, struct.pack("<Q", et_ptr))
    mem.write(pvar + OW.VARIANT_PARENT, struct.pack("<Q", 0))
    mem.write(pvar + OW.VARIANT_OBSOLETE, bytes([0]))
    mem.write(pvar + OW.VARIANT_ICON, struct.pack("<i", 0))

    # 6. CCountry + CProductionStatus + CCountryExperienceStatus
    c_ptr = mem.alloc_raw(0x1800)
    ps_ptr = mem.alloc_raw(0x300)
    exp_ptr = mem.alloc_raw(0x80)
    mem.write(c_ptr + O.CO_PRODUCTION_STATUS, struct.pack("<Q", ps_ptr))
    mem.write(c_ptr + O.CO_EXPERIENCE_STATUS, struct.pack("<Q", exp_ptr))
    mem.write(exp_ptr + OW.DESIGN_XP_ARMY_Q15, struct.pack("<q", int(round(army_xp * OW.DESIGN_XP_Q15_SCALE))))
    mem.write(exp_ptr + OW.DESIGN_XP_NAVY_Q15, struct.pack("<q", int(round(navy_xp * OW.DESIGN_XP_Q15_SCALE))))
    mem.write(exp_ptr + OW.DESIGN_XP_AIR_Q15, struct.pack("<q", int(round(air_xp * OW.DESIGN_XP_Q15_SCALE))))
    _write_fake_pdx_arr(mem, ps_ptr + O.PS_VARIANTS_ACTIVE, struct.pack("<Q", pvar), 1)
    _write_fake_pdx_arr(mem, ps_ptr + O.PS_VARIANTS_ALL, struct.pack("<Q", pvar), 1)
    _write_fake_pdx_arr(mem, ps_ptr + O.PS_MIL_LINES, b"", 0)

    techs = {
        "gwtank_chassis", "basic_medium_tank_chassis", "interwar_artillery",
        "armor_tech_1", "radio",
    }
    country = _FakeCountry("GER", 1, c_ptr)
    game = _FakeGame(mem, country, techs)
    return mem, game, {"db": db_ptr, "et": et_ptr, "pvar": pvar, "ps": ps_ptr, "exp": exp_ptr, "mods": mod_by_key, "upgs": upg_ptrs}


class TestVariantDesigner(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("HOI4_STATE_DIR")
        os.environ["HOI4_STATE_DIR"] = os.path.join(self._td.name, "state")
        DM._MEM_DB.clear()
        VW._CATALOG_CACHE.clear()
        VW._SLOTS_CACHE.clear()
        self.gdir = _build_mini_game_dir(os.path.join(self._td.name, "hoi4"))
        self.db = DM.load_design_db(self.gdir, force_rebuild=True)

    def tearDown(self):
        if self._old_state is None:
            os.environ.pop("HOI4_STATE_DIR", None)
        else:
            os.environ["HOI4_STATE_DIR"] = self._old_state
        self._td.cleanup()

    def test_01_parse_design_db_and_json_cache_no_pkl(self):
        self.assertIn("medium_tank_chassis_1", self.db["chassis"])
        self.assertIn("small_plane_airframe_1", self.db["chassis"])
        self.assertIn("ship_hull_light_2", self.db["chassis"])
        ch = self.db["chassis"]["medium_tank_chassis_1"]
        self.assertEqual(ch["domain"], "land")
        self.assertEqual(ch["xp_branch"], "army")
        self.assertTrue(ch["module_slots"]["turret_type_slot"]["required"])
        self.assertFalse(ch["module_slots"]["special_type_slot_1"]["required"])
        self.assertIn("tank_nsb_engine_upgrade", ch["upgrades"])
        # mission_type_stats 解析
        bl = self.db["modules"]["bomb_locks"]
        self.assertTrue(bl["mission_stats"])
        self.assertEqual(bl["mission_stats"][0]["add_stats"]["air_ground_attack"], 6.0)
        # 确认缓存文件是 .json 而非 .pkl
        state_dir = os.environ["HOI4_STATE_DIR"]
        files = os.listdir(state_dir)
        self.assertTrue(any(f.endswith(".json") for f in files))
        self.assertFalse(any(f.endswith(".pkl") for f in files))
        # 热加载一致
        DM._MEM_DB.clear()
        db2 = DM.load_design_db(self.gdir, force_rebuild=False)
        self.assertEqual(set(db2["modules"]), set(self.db["modules"]))

    def test_02_module_unlock_and_special_project_gate(self):
        ok1, miss1 = DM.is_module_unlocked("tank_close_support_gun", {"interwar_artillery"}, db=self.db)
        self.assertTrue(ok1)
        self.assertEqual(miss1, [])
        ok2, miss2 = DM.is_module_unlocked("tank_medium_howitzer", {"interwar_artillery"}, db=self.db)
        self.assertFalse(ok2)
        self.assertIn("artillery1", miss2)
        # 特别工程模块默认不解锁，但若活档已知出现则允许
        ok3, _ = DM.is_module_unlocked("heavy_ship_nuclear_engine_1", {"early_ship_hull_light"}, db=self.db)
        self.assertFalse(ok3)
        ok4, _ = DM.is_module_unlocked(
            "heavy_ship_nuclear_engine_1", {"early_ship_hull_light"}, db=self.db,
            known_active_modules={"heavy_ship_nuclear_engine_1"},
        )
        self.assertTrue(ok4)

    def test_03_validate_rejects_illegal_slot_and_wrong_category(self):
        techs = {"gwtank_chassis", "interwar_artillery"}
        v = DM.validate_design(
            "medium_tank_chassis_1",
            {
                "turret_type_slot": "tank_medium_three_man_tank_turret",
                "main_armament_slot": "tank_gasoline_engine",  # 错分类
                "suspension_type_slot": "tank_bogie_suspension",
                "armor_type_slot": "tank_riveted_armor",
                "engine_type_slot": "tank_gasoline_engine",
                "bogus_slot": "sloped_armor",  # 非法槽位
            },
            researched_techs=techs,
            db=self.db,
        )
        self.assertFalse(v["ok"])
        joined = " ".join(v["errors"])
        self.assertIn("非法槽位", joined)
        self.assertIn("不允许安装", joined)

    def test_04_validate_rejects_missing_required_slot(self):
        v = DM.validate_design(
            "medium_tank_chassis_1",
            {
                "turret_type_slot": "tank_medium_three_man_tank_turret",
                # 缺少 main_armament_slot
                "suspension_type_slot": "tank_bogie_suspension",
                "armor_type_slot": "tank_riveted_armor",
                "engine_type_slot": "tank_gasoline_engine",
            },
            researched_techs={"gwtank_chassis", "interwar_artillery"},
            db=self.db,
        )
        self.assertFalse(v["ok"])
        self.assertTrue(any("main_armament_slot" in e for e in v["errors"]))

    def test_05_validate_enforces_module_count_limit(self):
        v = DM.validate_design(
            "medium_tank_chassis_1",
            {
                "turret_type_slot": "tank_medium_three_man_tank_turret",
                "main_armament_slot": "tank_close_support_gun",
                "suspension_type_slot": "tank_bogie_suspension",
                "armor_type_slot": "tank_riveted_armor",
                "engine_type_slot": "tank_gasoline_engine",
                "special_type_slot_1": "sloped_armor",
                "special_type_slot_2": "sloped_armor",  # 超 count < 2 上限
            },
            researched_techs={"gwtank_chassis", "interwar_artillery"},
            db=self.db,
        )
        self.assertFalse(v["ok"])
        self.assertTrue(any("数量超限" in e for e in v["errors"]))

    def test_06_validate_enforces_upgrade_tech_cap(self):
        base_mods = {
            "turret_type_slot": "tank_medium_three_man_tank_turret",
            "main_armament_slot": "tank_close_support_gun",
            "suspension_type_slot": "tank_bogie_suspension",
            "armor_type_slot": "tank_riveted_armor",
            "engine_type_slot": "tank_gasoline_engine",
        }
        v_bad = DM.validate_design(
            "medium_tank_chassis_1", base_mods,
            upgrades={"tank_nsb_engine_upgrade": 5},
            researched_techs={"gwtank_chassis", "interwar_artillery"},
            db=self.db,
        )
        self.assertFalse(v_bad["ok"])
        self.assertTrue(any("超过当前科技允许上限 4" in e for e in v_bad["errors"]))
        v_ok = DM.validate_design(
            "medium_tank_chassis_1", base_mods,
            upgrades={"tank_nsb_engine_upgrade": 4},
            researched_techs={"gwtank_chassis", "interwar_artillery"},
            db=self.db,
        )
        self.assertTrue(v_ok["ok"])

    def test_07_validate_air_thrust_weight_guard(self):
        # engine_1_1x 推力 11，但 2x heavy_mg_4x (12) + armor_plate_small (4) = 16 > 11
        v = DM.validate_design(
            "small_plane_airframe_1",
            {
                "fixed_main_weapon_slot": "heavy_mg_4x",
                "fixed_auxiliary_weapon_slot_1": "heavy_mg_4x",
                "engine_type_slot": "engine_1_1x",
                "special_type_slot_1": "armor_plate_small",
            },
            researched_techs={"iw_small_airframe", "aa_hmg", "survivability_studies"},
            db=self.db,
        )
        self.assertFalse(v["ok"])
        self.assertTrue(any("推重比不足" in e for e in v["errors"]))

    def test_08_xp_cost_calculation_add_convert_replace_remove_upgrade(self):
        parent_mods = {
            "turret_type_slot": "tank_medium_one_man_tank_turret",
            "suspension_type_slot": "tank_bogie_suspension",
            "armor_type_slot": "tank_riveted_armor",
            "engine_type_slot": "tank_gasoline_engine",
            "special_type_slot_2": "sloped_armor",
        }
        # 变更明细：
        # turret: one_man -> three_man (同分类 convert = +3)
        # main_armament: None -> close_support_gun (add = +5)
        # armor: riveted -> welded (显式 xp_cost = +8)
        # special_1: None -> tank_radio_1 (add = +5)
        # special_2: sloped_armor -> None (remove = +1)
        # upgrades: engine 0->4 (+4), armor 0->2 (+2)
        # 合计 = 3 + 5 + 8 + 5 + 1 + 4 + 2 = 28.0
        v = DM.validate_design(
            "medium_tank_chassis_1",
            {
                "turret_type_slot": "tank_medium_three_man_tank_turret",
                "main_armament_slot": "tank_close_support_gun",
                "suspension_type_slot": "tank_bogie_suspension",
                "armor_type_slot": "tank_welded_armor",
                "engine_type_slot": "tank_gasoline_engine",
                "special_type_slot_1": "tank_radio_1",
            },
            upgrades={"tank_nsb_engine_upgrade": 4, "tank_nsb_armor_upgrade": 2},
            researched_techs={"gwtank_chassis", "interwar_artillery", "armor_tech_1", "radio"},
            parent_modules=parent_mods,
            parent_upgrades={"tank_nsb_engine_upgrade": 0, "tank_nsb_armor_upgrade": 0},
            db=self.db,
        )
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(v["xp_cost"], 28.0)

    def test_09_preset_tech_adaptive_downgrade_land(self):
        # 仅研发 1938 底盘与基础科技（缺 1940 底盘、缺榴弹炮、缺 engine_tech_1 / armor_tech_1）
        low_techs = {"gwtank_chassis", "basic_medium_tank_chassis", "interwar_artillery", "radio"}
        r = DM.resolve_preset("med_tank_1940", low_techs, db=self.db)
        self.assertTrue(r["ok"], r.get("errors"))
        self.assertEqual(r["chassis"], "medium_tank_chassis_1")
        self.assertEqual(r["modules"]["main_armament_slot"], "tank_close_support_gun")
        self.assertEqual(r["modules"]["armor_type_slot"], "tank_riveted_armor")
        self.assertEqual(r["upgrades"]["tank_nsb_engine_upgrade"], 4)
        self.assertEqual(r["upgrades"]["tank_nsb_armor_upgrade"], 4)
        self.assertTrue(len(r["adaptations"]) >= 3)

    def test_10_preset_air_thrust_weight_auto_trim(self):
        # 仅有 engine_1_1x (推力 11)，但解锁了重机枪 + 副油箱 + 装甲板（满载重 19 > 11）
        # 期望自动裁剪/减重至 weight <= 11 且 ok=True
        techs = {
            "iw_small_airframe", "basic_small_airframe",
            "aa_lmg", "aa_hmg", "range_improvements", "survivability_studies",
        }
        r = DM.resolve_preset("fighter_1936_meta", techs, db=self.db)
        self.assertTrue(r["ok"], r.get("errors"))
        st = r["preview_stats"]
        self.assertLessEqual(st["weight"], st["thrust"])
        self.assertTrue(any("推重比不足" in a for a in r["adaptations"]))

    def test_11_preset_naval_adaptive_downgrade(self):
        techs = {"early_ship_hull_light", "basic_depth_charges"}
        r = DM.resolve_preset("dd_cheap_screen", techs, db=self.db)
        self.assertTrue(r["ok"], r.get("errors"))
        self.assertEqual(r["chassis"], "ship_hull_light_1")
        self.assertEqual(r["modules"]["fixed_ship_battery_slot"], "ship_light_battery_1")
        self.assertEqual(r["modules"]["mid_1_custom_slot"], "ship_depth_charge_1")

    def test_12_build_create_variant_cmd_exact_layout(self):
        mem, g, ctx = _setup_fake_live_env()
        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem.alloc_raw(sz)):
            cat = VW.load_live_equipment_catalog(g, force_reload=True)
            # 短名 (<=15B SSO)
            cmd = VW.build_create_variant_cmd(
                g,
                tag_id=1,
                eq_type_ptr=ctx["et"],
                parent_var_ptr=ctx["pvar"],
                parent_packed_handle=VW._pack_handle(70, 4758),
                name="Pz IV D",
                slot_module_pairs=[
                    (28794, ctx["mods"]["tank_medium_three_man_tank_turret"]),
                    (28523, ctx["mods"]["tank_close_support_gun"]),
                ],
                upgrades={"tank_nsb_engine_upgrade": 4, "tank_nsb_armor_upgrade": 3},
                xp_cost=25.0,
                icon=2,
                catalog=cat,
            )
            self.assertEqual(mem.u64(cmd), mem.base + OW.DESIGN_VT_CREATE)
            self.assertEqual(mem.u64(cmd + 0x28), ctx["et"])
            self.assertEqual(mem.i32(cmd + 0x30), 1)
            self.assertEqual(mem.u64(cmd + 0x34), VW._pack_handle(70, 4758))
            self.assertEqual(mem.u8(cmd + 0x3C), 1)
            self.assertEqual(VW._read_std_string(mem, cmd + 0x40), "Pz IV D")
            self.assertEqual(mem.u64(cmd + 0x60), mem.base + OW.VARIANT_UPGRADES_VT)
            # 核验 upgrades up1 覆写等级 (engine=4, armor=3)
            u1_d = mem.u64(cmd + 0x68)
            self.assertEqual(mem.i32(cmd + 0x68 + 0xC), 2)
            self.assertEqual(mem.u8(u1_d + 8), 4)
            self.assertEqual(mem.u8(u1_d + 16 + 8), 3)
            # 核验 modules 数组 (+0xB0)
            m_d = mem.u64(cmd + 0xB0)
            self.assertEqual(mem.i32(cmd + 0xBC), 2)
            sid0, _, mp0 = struct.unpack("<IIQ", mem.read(m_d, 16))
            self.assertEqual((sid0, mp0), (28794, ctx["mods"]["tank_medium_three_man_tank_turret"]))
            # 核验 icon / optional / xp_cost / tail
            self.assertEqual(mem.i32(cmd + 0xC8), 2)
            self.assertEqual(mem.u8(cmd + 0xD0), 0xAA)
            self.assertEqual(mem.u8(cmd + 0x148), 0)
            self.assertEqual(mem.i64(cmd + 0x150), 25 * O.FIXED)
            self.assertEqual(mem.u64(cmd + 0x168), mem.base + OW.DESIGN_VT_CREATE_TAIL)
            self.assertEqual(mem.u8(cmd + 0x18C), 0)

            # 长名 (>15B 堆分配) 往返验证
            long_name = "Panzerkampfwagen IV Ausf. F2"
            cmd2 = VW.build_create_variant_cmd(
                g, tag_id=1, eq_type_ptr=ctx["et"], parent_var_ptr=ctx["pvar"],
                parent_packed_handle=None, name=long_name, slot_module_pairs=[],
                xp_cost=10.0, catalog=cat,
            )
            self.assertEqual(VW._read_std_string(mem, cmd2 + 0x40), long_name)
            self.assertEqual(mem.u8(cmd2 + 0x3C), 0)

    def test_13_build_update_obsolete_rename_cmd_exact_layout(self):
        mem, g, ctx = _setup_fake_live_env()
        packed = VW._pack_handle(70, 4758)
        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem.alloc_raw(sz)):
            cat = VW.load_live_equipment_catalog(g, force_reload=True)
            c_obs = VW.build_set_obsolete_cmd(g, packed, True)
            self.assertEqual(mem.u64(c_obs), mem.base + OW.DESIGN_VT_SET_OBSOLETE)
            self.assertEqual(mem.u64(c_obs + 0x28), packed)
            self.assertEqual(mem.u8(c_obs + 0x30), 1)

            c_ren = VW.build_rename_variant_cmd(g, packed, "Tiger I")
            self.assertEqual(mem.u64(c_ren), mem.base + OW.DESIGN_VT_RENAME)
            self.assertEqual(mem.u64(c_ren + 0x28), packed)
            self.assertEqual(VW._read_std_string(mem, c_ren + 0x30), "Tiger I")

            c_upd = VW.build_update_variant_cmd(
                g, target_packed_handle=packed, eq_type_ptr=ctx["et"], target_var_ptr=ctx["pvar"],
                name="Pz IV G", slot_module_pairs=[(28523, ctx["mods"]["tank_close_support_gun"])],
                xp_cost=12.0, catalog=cat,
            )
            self.assertEqual(mem.u64(c_upd), mem.base + OW.DESIGN_VT_UPDATE)
            self.assertEqual(mem.u64(c_upd + 0x28), packed)
            self.assertEqual(mem.u64(c_upd + 0x30), ctx["et"])
            self.assertEqual(VW._read_std_string(mem, c_upd + 0x38), "Pz IV G")
            self.assertEqual(mem.i64(c_upd + 0x140), 12 * O.FIXED)

    def test_14_design_equipment_xp_budget_rejected_zero_inject(self):
        _mem, g, _ctx = _setup_fake_live_env(army_xp=2.0)  # XP 严重不足
        with mock.patch("win_pipeline.WinCommandPipeline") as mock_pipe:
            res = VW.design_equipment(
                g,
                chassis="medium_tank_chassis_1",
                name="Too Expensive",
                modules={
                    "turret_type_slot": "tank_medium_three_man_tank_turret",
                    "main_armament_slot": "tank_close_support_gun",
                    "suspension_type_slot": "tank_torsion_bar_suspension",
                    "armor_type_slot": "tank_welded_armor",
                    "engine_type_slot": "tank_gasoline_engine",
                },
                dry_run=False,
                tag="GER",
                db=self.db,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "rejected")
            self.assertEqual(res["blocked_by"], "insufficient_xp")
            # 确认完全未触碰 WinCommandPipeline（0 注入）
            mock_pipe.assert_not_called()

    def test_15_design_equipment_three_state_readback(self):
        import win_pipeline as WP
        valid_mods = {
            "turret_type_slot": "tank_medium_three_man_tank_turret",
            "main_armament_slot": "tank_close_support_gun",
            "suspension_type_slot": "tank_bogie_suspension",
            "armor_type_slot": "tank_riveted_armor",
            "engine_type_slot": "tank_gasoline_engine",
        }

        # (a) CanExecute 拒绝 -> rejected
        mem1, g1, _ctx1 = _setup_fake_live_env(army_xp=100.0)
        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem1.alloc_raw(sz)), \
             mock.patch.object(WP.WinCommandPipeline, "attach_fake_vtable", return_value=0), \
             mock.patch.object(WP.WinCommandPipeline, "can_exec", return_value=False):
            r_rej = VW.design_equipment(
                g1, "medium_tank_chassis_1", "Pz Rej", valid_mods,
                dry_run=False, tag="GER", db=self.db,
            )
            self.assertFalse(r_rej["ok"])
            self.assertEqual(r_rej["status"], "rejected")
            self.assertEqual(r_rej["blocked_by"], "can_execute_refused")

        # (b) 投递后新变体出现且扣 XP -> verified
        mem2, g2, ctx2 = _setup_fake_live_env(army_xp=100.0)

        def _fake_post_creates_variant(self_pipe, cmd, **kw):
            # 在 PS_VARIANTS_ACTIVE 追加一个新变体并扣除 8.0 XP
            nv = mem2.alloc_raw(0x500)
            mem2.write(nv, struct.pack("<Q", mem2.base + OW.VARIANT_VT))
            mem2.write(nv + OW.VARIANT_HANDLE, struct.pack("<ii", 70, 5001))
            mem2.write(nv + O.EV_TYPE_ID, struct.pack("<i", 20330))
            mem2.write(nv + OW.VARIANT_OWNER_TAG, struct.pack("<i", 1))
            _write_fake_str(mem2, nv + OW.VARIANT_NAME, "Pz Verified")
            mem2.write(nv + OW.VARIANT_EQ_TYPE, struct.pack("<Q", ctx2["et"]))
            mem2.write(nv + OW.VARIANT_PARENT, struct.pack("<Q", ctx2["pvar"]))
            mem2.write(nv + OW.VARIANT_OBSOLETE, bytes([0]))
            _write_fake_pdx_arr(mem2, ctx2["ps"] + O.PS_VARIANTS_ACTIVE, struct.pack("<QQ", ctx2["pvar"], nv), 2)
            _write_fake_pdx_arr(mem2, ctx2["ps"] + O.PS_VARIANTS_ALL, struct.pack("<QQ", ctx2["pvar"], nv), 2)
            mem2.write(ctx2["exp"] + OW.DESIGN_XP_ARMY_Q15, struct.pack("<q", int(round(92.0 * OW.DESIGN_XP_Q15_SCALE))))
            return {"posted": 1, "drained": True}

        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem2.alloc_raw(sz)), \
             mock.patch.object(WP.WinCommandPipeline, "attach_fake_vtable", return_value=0), \
             mock.patch.object(WP.WinCommandPipeline, "can_exec", return_value=True), \
             mock.patch.object(WP.WinCommandPipeline, "post_drained", _fake_post_creates_variant):
            r_ok = VW.design_equipment(
                g2, "medium_tank_chassis_1", "Pz Verified", valid_mods,
                dry_run=False, tag="GER", db=self.db,
            )
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertEqual(r_ok["status"], "verified")
            self.assertEqual(r_ok["variant_handle"], [70, 5001])
            self.assertEqual(r_ok["xp_spent"], 8.0)

        # (c) 投递后无新变体 -> unverified
        mem3, g3, _ctx3 = _setup_fake_live_env(army_xp=100.0)
        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem3.alloc_raw(sz)), \
             mock.patch.object(WP.WinCommandPipeline, "attach_fake_vtable", return_value=0), \
             mock.patch.object(WP.WinCommandPipeline, "can_exec", return_value=True), \
             mock.patch.object(WP.WinCommandPipeline, "post_drained", return_value={"posted": 1, "drained": True}):
            r_unv = VW.design_equipment(
                g3, "medium_tank_chassis_1", "Pz Ghost", valid_mods,
                dry_run=False, tag="GER", db=self.db,
            )
            self.assertFalse(r_unv["ok"])
            self.assertEqual(r_unv["status"], "unverified")

    def test_16_plan_dsl_validation_and_inspect_topic(self):
        self.assertIn("equipment_designer", TE.ALLOWED_INSPECT_TOPICS)
        for op in ("design_equipment_preset", "design_equipment", "set_variant_obsolete", "rename_equipment_variant"):
            self.assertIn(op, TE.ALLOWED_ACTIONS)
            self.assertIn(op, TE.ACTION_SPECS)

        ok_good, errs_good = TE.validate_plan({
            "actions": [
                {"op": "design_equipment_preset", "args": {"preset": "med_tank_soft_1938", "dry_run": True}},
                {"op": "design_equipment", "args": {
                    "chassis": "medium_tank_chassis_1",
                    "name": "Pz IV",
                    "modules": {"main_armament_slot": "tank_close_support_gun"},
                    "upgrades": {},
                    "dry_run": True,
                }},
                {"op": "set_variant_obsolete", "args": {"variant": [70, 4758], "obsolete": True}},
                {"op": "create_production_line", "args": {"equipment": "medium_tank_chassis_1", "variant_handle": [70, 5001]}},
            ]
        })
        self.assertTrue(ok_good, errs_good)

        # 缺必填参数 / 非法字段必须被拦截
        ok_bad, errs_bad = TE.validate_plan({
            "actions": [
                {"op": "design_equipment", "args": {"chassis": "medium_tank_chassis_1", "bad_arg": 1}},
            ]
        })
        self.assertFalse(ok_bad)
        self.assertTrue(errs_bad)

    def test_17_readonly_fastmem_and_pure_python_equivalence(self):
        mem, g, _ctx = _setup_fake_live_env(army_xp=77.5, air_xp=33.25, navy_xp=44.0)

        class _FakeFastmem:
            @staticmethod
            def is_enabled():
                return True

            @staticmethod
            def read_batch(proc, reqs):
                return [proc.try_read(a, s) for a, s in reqs]

        with mock.patch.object(DM, "load_design_db", return_value=self.db):
            VW._CATALOG_CACHE.clear()
            VW._SLOTS_CACHE.clear()
            with mock.patch.object(VW, "_fastmem_module", return_value=_FakeFastmem):
                res_fast = VW.equipment_variants(g, "GER", include_obsolete=True, include_blank_chassis=True)

            VW._CATALOG_CACHE.clear()
            VW._SLOTS_CACHE.clear()
            with mock.patch.object(VW, "_fastmem_module", return_value=None):
                res_py = VW.equipment_variants(g, "GER", include_obsolete=True, include_blank_chassis=True)

        self.assertEqual(res_fast, res_py)
        self.assertEqual(res_fast["xp"], {"army": 77.5, "navy": 44.0, "air": 33.25})
        self.assertEqual(res_fast["count"], 1)
        self.assertEqual(res_fast["variants"][0]["chassis"], "medium_tank_chassis_1")
        self.assertEqual(len(res_fast["variants"][0]["modules"]), 4)

    def test_18_mark_old_obsolete_preserves_blank_chassis_and_preset_single_scan(self):
        import win_pipeline as WP
        # 场景：同底盘有 1 个空白父底盘 (handle=[70, 1001], is_blank_chassis=True)
        # 与 1 个旧命名变体 (handle=[70, 1002], name='Pz Old', is_blank_chassis=False)
        mem, g, ctx = _setup_fake_live_env(army_xp=100.0)
        old_named = mem.alloc_raw(0x4A0)
        mem.write(old_named, struct.pack("<Q", mem.base + OW.VARIANT_VT))
        mem.write(old_named + OW.VARIANT_HANDLE, struct.pack("<II", 70, 1002))
        mem.write(old_named + O.EV_TYPE_ID, struct.pack("<i", 20330))
        mem.write(old_named + OW.VARIANT_OWNER_TAG, struct.pack("<i", 1))
        _write_fake_str(mem, old_named + OW.VARIANT_NAME, "Pz Old")
        mem.write(old_named + OW.VARIANT_EQ_TYPE, struct.pack("<Q", ctx["et"]))
        mem.write(old_named + OW.VARIANT_PARENT, struct.pack("<Q", ctx["pvar"]))
        mem.write(old_named + OW.VARIANT_OBSOLETE, bytes([0]))
        _write_fake_pdx_arr(mem, ctx["ps"] + O.PS_VARIANTS_ACTIVE, struct.pack("<QQ", ctx["pvar"], old_named), 2)
        _write_fake_pdx_arr(mem, ctx["ps"] + O.PS_VARIANTS_ALL, struct.pack("<QQ", ctx["pvar"], old_named), 2)

        def _fake_post(_self, _cmd, **_kw):
            nv = mem.alloc_raw(0x4A0)
            mem.write(nv, struct.pack("<Q", mem.base + OW.VARIANT_VT))
            mem.write(nv + OW.VARIANT_HANDLE, struct.pack("<II", 70, 5099))
            mem.write(nv + O.EV_TYPE_ID, struct.pack("<i", 20330))
            mem.write(nv + OW.VARIANT_OWNER_TAG, struct.pack("<i", 1))
            _write_fake_str(mem, nv + OW.VARIANT_NAME, "Pz IV Soft-38")
            mem.write(nv + OW.VARIANT_EQ_TYPE, struct.pack("<Q", ctx["et"]))
            mem.write(nv + OW.VARIANT_PARENT, struct.pack("<Q", ctx["pvar"]))
            mem.write(nv + OW.VARIANT_OBSOLETE, bytes([0]))
            _write_fake_pdx_arr(
                mem, ctx["ps"] + O.PS_VARIANTS_ACTIVE,
                struct.pack("<QQQ", ctx["pvar"], old_named, nv), 3,
            )
            _write_fake_pdx_arr(
                mem, ctx["ps"] + O.PS_VARIANTS_ALL,
                struct.pack("<QQQ", ctx["pvar"], old_named, nv), 3,
            )
            return {"posted": 1, "drained": True}

        obsoleted_handles = []
        eq_scan_calls = [0]
        orig_eq_vars = VW.equipment_variants

        def _counting_eq_vars(*a, **kw):
            eq_scan_calls[0] += 1
            return orig_eq_vars(*a, **kw)

        with mock.patch("cmdwin.alloc", side_effect=lambda _g, sz: mem.alloc_raw(sz)), \
             mock.patch.object(WP.WinCommandPipeline, "attach_fake_vtable", return_value=0), \
             mock.patch.object(WP.WinCommandPipeline, "can_exec", return_value=True), \
             mock.patch.object(WP.WinCommandPipeline, "post_drained", _fake_post), \
             mock.patch.object(VW, "equipment_variants", side_effect=_counting_eq_vars), \
             mock.patch.object(
                 VW, "set_variant_obsolete",
                 side_effect=lambda _g, h, **_k: (obsoleted_handles.append(h), {"ok": True, "handle": h})[1],
             ):
            res = VW.design_equipment_preset(
                g,
                "med_tank_soft_1938",
                mark_old_obsolete=True,
                dry_run=False,
                tag="GER",
                db=self.db,
            )

        self.assertTrue(res["ok"], res)
        # 仅淘汰旧命名变体 [70, 1002]，严禁把空白父底盘 [70, 1001] 标过时！
        self.assertEqual(obsoleted_handles, [[70, 1002]])
        # design_equipment_preset 复用 v_full，仅扫描 1 次 equipment_variants
        self.assertEqual(eq_scan_calls[0], 1)

    def test_19_production_lines_exposes_variant_name_and_efficiency(self):
        from types import SimpleNamespace
        from domains.economy import EconomyMixin

        mem = _FakeMem()
        ps = mem.alloc_raw(0x200)
        line = mem.alloc_raw(0x120)
        var = mem.alloc_raw(0x100)
        eff_buf = mem.alloc_raw(150 * 8)

        # 构造 CEquipmentVariant：type_id=17000, name="Pz IV Soft-38", handle={70, 5367}
        mem.write(var + O.EV_TYPE_ID, struct.pack("<i", 17000))
        mem.write(var + OW.VARIANT_HANDLE, struct.pack("<II", 70, 5367))
        _write_fake_str(mem, var + OW.VARIANT_NAME, "Pz IV Soft-38")

        # 构造 5 个工厂槽位实时效率（前 3 槽 80%、后 2 槽 60% -> 5 厂平均 = 72.0%）
        q80 = int(round(80.0 * OW.ML_EFFICIENCY_Q15_SCALE))
        q60 = int(round(60.0 * OW.ML_EFFICIENCY_Q15_SCALE))
        mem.write(eff_buf, struct.pack("<5q", q80, q80, q80, q60, q60))

        # 构造 CMilitaryProductionLine
        mem.write(line, struct.pack("<Q", mem.base + O.VT_MIL_LINE))
        mem.write(line + O.ML_VARIANT, struct.pack("<Q", var))
        mem.write(line + O.ML_FACTORIES, struct.pack("<i", 5))
        mem.write(line + O.ML_UNIT_COST, struct.pack("<q", 12 * O.FIXED))
        mem.write(line + O.ML_OUTPUT, struct.pack("<q", 18 * O.FIXED))
        mem.write(line + O.ML_EFF_COST, struct.pack("<q", 4 * O.FIXED))
        mem.write(line + O.ML_EFFICIENCY_ARR, struct.pack("<Qii", eff_buf, 150, 150))
        mem.write(line + O.ML_PRIORITY, struct.pack("<i", 1))
        _write_fake_pdx_arr(mem, ps + O.PS_LINES, struct.pack("<Q", line), 1)

        co_ptr = mem.alloc_raw(0x1000)
        mem.write(co_ptr + O.CO_PRODUCTION_STATUS, struct.pack("<Q", ps))

        class _FakeEcoGame(EconomyMixin):
            def __init__(self):
                self.p = mem
                self._eq_by_id = {17000: "medium_tank_chassis_1"}
                self._eq_by_name = {"medium_tank_chassis_1": 17000}

            def _c(self, tag=None):
                return SimpleNamespace(ptr=co_ptr, tag="GER")

            def _rs_tag_key(self, tag=None):
                return "GER"

            def handle_of(self, ptr):
                t, i = struct.unpack("<ii", mem.read(ptr + 0x08, 8))
                return {"type": t, "id": i}

        rows = _FakeEcoGame().production_lines("GER", include_obsolete=False)
        self.assertEqual(len(rows), 1)
        r0 = rows[0]
        self.assertEqual(r0["equipment"], "medium_tank_chassis_1")
        self.assertEqual(r0["variant_name"], "Pz IV Soft-38")
        self.assertEqual(r0["variant_handle"], [70, 5367])
        self.assertAlmostEqual(r0["efficiency"], 0.72, places=4)
        self.assertAlmostEqual(r0["efficiency_pct"], 72.0, places=2)


if __name__ == "__main__":
    unittest.main()
