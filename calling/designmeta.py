# -*- coding: utf-8 -*-
"""HOI4 装备设计器离线静态规则库（坦克 / 飞机 / 舰船底盘、模块、升级与老手预设）。

职责与红线：
1. 100% 离线静态解析游戏安装目录下：
   - ``common/units/equipment/*.txt``（底盘原型与继承链、合法槽位、默认模块、数量上限）
   - ``common/units/equipment/modules/*.txt``（陆/空/海全部模块分类、属性、XP 成本、资源、转换关系）
   - ``common/units/equipment/upgrades/*.txt``（引擎/装甲等升级点成本与科技门槛）
   - ``common/technologies/*.txt``（模块与底盘前置解锁科技）
   - ``common/special_projects/**/*.txt``（标记特别工程专属模块，防止误判为开局默认解锁）
2. 纯 JSON 缓存走 ``safe_cache`` 存入用户本地目录（``session_state.state_path``），
   严禁生成任何 ``.pkl`` 文件，严禁执行任何进程注入。
3. 提供科技自适应降级裁剪（``resolve_preset``）与完整合法性/XP/属性预览校验
   （``validate_design``），既可服务实机写命令 0 注入预检，也可完全脱离游戏目录做单元测试。
"""
from __future__ import annotations

import glob
import hashlib
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import session_state as _SS

_CACHE_SCHEMA = 2

# 源自 HOI4 1.19.5.0 common/defines/00_defines.lua 的权威默认 XP 成本
DEFAULT_MODULE_ADD_XP = 5.0
DEFAULT_MODULE_REPLACE_XP = 6.0
DEFAULT_MODULE_CONVERT_XP = 3.0
DEFAULT_MODULE_REMOVE_XP = 1.0

# 汇总预览时重点展示的核心战斗与工业数值字段
_TRACKED_STATS = frozenset({
    "build_cost_ic",
    "reliability",
    "maximum_speed",
    "soft_attack",
    "hard_attack",
    "breakthrough",
    "defense",
    "armor_value",
    "ap_attack",
    "hardness",
    "fuel_consumption",
    "max_strength",
    "air_attack",
    "air_defence",
    "air_agility",
    "air_ground_attack",
    "air_bombing",
    "air_range",
    "naval_strike_attack",
    "naval_strike_targetting",
    "air_superiority",
    "thrust",
    "weight",
    "lg_attack",
    "lg_armor_piercing",
    "hg_attack",
    "hg_armor_piercing",
    "torpedo_attack",
    "sub_attack",
    "anti_air_attack",
    "surface_detection",
    "sub_detection",
    "surface_visibility",
    "sub_visibility",
    "naval_speed",
    "naval_range",
})

# 进程内数据库缓存（注册到 session_state 以便测试重置）
_MEM_DB: Dict[str, Dict[str, Any]] = {}
_SS.register_cache("designmeta._MEM_DB", container=_MEM_DB)


# ---------------------------------------------------------------------------
# 路径与 Clausewitz 轻量文本解析
# ---------------------------------------------------------------------------

def game_dir() -> Optional[str]:
    """定位本地 HOI4 安装目录（优先环境变量与 mapdata，绝不硬编码仓库私有路径）。"""
    env_dir = os.environ.get("HOI4_GAME_DIR")
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    try:
        import mapdata
        gd = getattr(mapdata, "GAME", None)
        if gd and os.path.isdir(gd):
            return gd
    except Exception:
        pass
    try:
        import equipmeta
        gd = equipmeta._game_dir()
        if gd and os.path.isdir(gd):
            return gd
    except Exception:
        pass
    return None


def _strip_comments(text: str) -> str:
    out = []
    for line in text.splitlines():
        idx = line.find("#")
        if idx >= 0:
            line = line[:idx]
        s = line.strip()
        if s:
            out.append(s)
    return "\n".join(out)


def _iter_container_blocks(body: str, container_key: str):
    """遍历文本中所有 ``container_key = { key1 = { ... } ... }`` 一级子块。"""
    n = len(body)
    pat = re.compile(r"\b%s\s*=\s*\{" % re.escape(container_key))
    for m in pat.finditer(body):
        pos = m.end()
        depth = 1
        while pos < n and depth > 0:
            ch = body[pos]
            if ch == "}":
                depth -= 1
                pos += 1
                continue
            if ch.isspace():
                pos += 1
                continue
            if depth == 1:
                if ch == "@":
                    nl = body.find("\n", pos)
                    pos = n if nl < 0 else nl + 1
                    continue
                km = re.match(r"([A-Za-z0-9_.\-]+)\s*=\s*\{", body[pos:])
                if km:
                    key = km.group(1)
                    b_start = pos + km.end()
                    b_depth = 1
                    j = b_start
                    while j < n and b_depth > 0:
                        c2 = body[j]
                        if c2 == "{":
                            b_depth += 1
                        elif c2 == "}":
                            b_depth -= 1
                        j += 1
                    yield key, body[b_start:j - 1]
                    pos = j
                    continue
            if ch == "{":
                depth += 1
            pos += 1


def _parse_block_items(block: str) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """扫描块内顶层（depth=0）的标量赋值与子块，保持出现顺序。

    返回 ``(scalars, subblocks)``：
    - ``scalars``: ``[(key, val), ...]``（支持 ``key = val`` 与 ``key < val`` 等）
    - ``subblocks``: ``[(key, inner_text), ...]``
    """
    scalars: List[Tuple[str, str]] = []
    subblocks: List[Tuple[str, str]] = []
    n = len(block)
    i = 0
    while i < n:
        ch = block[i]
        if ch.isspace() or ch in ("}", ";"):
            i += 1
            continue
        if ch == "@":
            nl = block.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        # 匹配 key = { ... }
        bm = re.match(r"([A-Za-z0-9_.\-]+)\s*=\s*\{", block[i:])
        if bm:
            key = bm.group(1)
            b_start = i + bm.end()
            depth = 1
            j = b_start
            while j < n and depth > 0:
                if block[j] == "{":
                    depth += 1
                elif block[j] == "}":
                    depth -= 1
                j += 1
            subblocks.append((key, block[b_start:j - 1]))
            i = j
            continue
        # 匹配 key = "quoted" 或 key = token 或 key < token
        sm = re.match(
            r"([A-Za-z0-9_.\-]+)\s*([=<>])\s*(?:\"([^\"]*)\"|([^\s\{\}]+))",
            block[i:],
        )
        if sm:
            key = sm.group(1)
            op = sm.group(2)
            val = sm.group(3) if sm.group(3) is not None else sm.group(4)
            scalars.append((key if op == "=" else f"{key}{op}", val))
            i += sm.end()
            continue
        # 未识别的单游离 token，向前推进防死循环
        if ch == "{":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if block[j] == "{":
                    depth += 1
                elif block[j] == "}":
                    depth -= 1
                j += 1
            i = j
        else:
            j = i
            while j < n and not block[j].isspace() and block[j] not in "{}":
                j += 1
            i = max(i + 1, j)
    return scalars, subblocks


def _parse_float_map(inner: str, macros: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    out: Dict[str, float] = {}
    scalars, _ = _parse_block_items(inner)
    for k, v in scalars:
        val = _to_float(v, macros)
        if val is not None:
            out[k] = val
    return out


def _to_float(val: str, macros: Optional[Dict[str, float]] = None) -> Optional[float]:
    if not val:
        return None
    if val.startswith("@") and macros and val in macros:
        return macros[val]
    try:
        return float(val)
    except ValueError:
        return None


def _extract_macros(clean: str) -> Dict[str, float]:
    macros: Dict[str, float] = {}
    for m in re.finditer(r"(@[A-Za-z0-9_.\-]+)\s*=\s*([-+]?[0-9]*\.?[0-9]+)", clean):
        try:
            macros[m.group(1)] = float(m.group(2))
        except ValueError:
            pass
    return macros


def _parse_token_list(inner: str) -> List[str]:
    if "{" in inner or "=" in inner:
        return []
    return [tok.strip('"') for tok in inner.split() if tok.strip('"')]


def _infer_domain(key: str, interface_cat: str = "", filename: str = "") -> str:
    low = f"{key} {interface_cat} {filename}".lower()
    if any(t in low for t in ("plane", "airframe", "air_", "interface_category_air")):
        return "air"
    if any(t in low for t in ("ship", "submarine", "hull", "naval", "capital_ship", "screen_ship")):
        return "naval"
    if any(t in low for t in ("tank", "armor", "land", "amphibious", "railway", "train")):
        return "land"
    return "other"


def _domain_to_xp_branch(domain: str) -> str:
    if domain == "air":
        return "air"
    if domain == "naval":
        return "navy"
    return "army"


# ---------------------------------------------------------------------------
# 静态文件解析：科技解锁 / 模块 / 底盘 / 升级
# ---------------------------------------------------------------------------

def _parse_tech_and_sp_unlocks(gdir: str) -> Tuple[Dict[str, List[str]], Dict[str, List[str]], Set[str]]:
    """解析 technologies/*.txt 与 special_projects/**/*.txt。

    返回 ``(mod_to_techs, eq_to_techs, sp_modules)``。
    """
    mod_to_techs: Dict[str, List[str]] = {}
    eq_to_techs: Dict[str, List[str]] = {}
    sp_modules: Set[str] = set()

    tech_glob = os.path.join(gdir, "common", "technologies", "*.txt")
    for tf in sorted(glob.glob(tech_glob)):
        try:
            with open(tf, "r", encoding="utf-8", errors="ignore") as fh:
                clean = _strip_comments(fh.read())
        except OSError:
            continue
        for tkey, tblk in _iter_container_blocks(clean, "technologies"):
            for em in re.finditer(r"\benable_equipment_modules\s*=\s*\{([^}]+)\}", tblk):
                for tok in _parse_token_list(em.group(1)):
                    lst = mod_to_techs.setdefault(tok, [])
                    if tkey not in lst:
                        lst.append(tkey)
            for ee in re.finditer(r"\benable_equipments\s*=\s*\{([^}]+)\}", tblk):
                for tok in _parse_token_list(ee.group(1)):
                    lst = eq_to_techs.setdefault(tok, [])
                    if tkey not in lst:
                        lst.append(tkey)

    sp_glob = os.path.join(gdir, "common", "special_projects", "**", "*.txt")
    for spf in sorted(glob.glob(sp_glob, recursive=True)):
        try:
            with open(spf, "r", encoding="utf-8", errors="ignore") as fh:
                clean = _strip_comments(fh.read())
        except OSError:
            continue
        for em in re.finditer(r"\benable_equipment_modules\s*=\s*\{([^}]+)\}", clean):
            sp_modules.update(_parse_token_list(em.group(1)))

    return mod_to_techs, eq_to_techs, sp_modules


def _parse_modules(
    gdir: str,
    mod_to_techs: Dict[str, List[str]],
    sp_modules: Set[str],
) -> Dict[str, Dict[str, Any]]:
    modules: Dict[str, Dict[str, Any]] = {}
    mod_glob = os.path.join(gdir, "common", "units", "equipment", "modules", "*.txt")
    for mf in sorted(glob.glob(mod_glob)):
        fn = os.path.basename(mf)
        try:
            with open(mf, "r", encoding="utf-8", errors="ignore") as fh:
                clean = _strip_comments(fh.read())
        except OSError:
            continue
        macros = _extract_macros(clean)
        for mkey, mblk in _iter_container_blocks(clean, "equipment_modules"):
            if mkey == "limit":
                continue
            scalars, subblocks = _parse_block_items(mblk)
            kv: Dict[str, str] = {}
            allow_eq: List[str] = []
            forbid_eq: List[str] = []
            forbid_exact: List[str] = []
            for k, v in scalars:
                if k == "allow_equipment_type":
                    allow_eq.append(v)
                elif k == "forbid_equipment_type":
                    forbid_eq.append(v)
                elif k == "forbid_equipment_type_exact_match":
                    forbid_exact.append(v)
                else:
                    kv[k] = v

            add_stats: Dict[str, float] = {}
            mult_stats: Dict[str, float] = {}
            avg_stats: Dict[str, float] = {}
            resources: Dict[str, float] = {}
            convert_from: List[Dict[str, Any]] = []
            mission_stats: List[Dict[str, Any]] = []
            for sk, sblk in subblocks:
                if sk == "add_stats":
                    add_stats.update(_parse_float_map(sblk, macros))
                elif sk == "multiply_stats":
                    mult_stats.update(_parse_float_map(sblk, macros))
                elif sk == "add_average_stats":
                    avg_stats.update(_parse_float_map(sblk, macros))
                elif sk == "build_cost_resources":
                    resources.update(_parse_float_map(sblk, macros))
                elif sk == "mission_type_stats":
                    _, m_subs = _parse_block_items(sblk)
                    m_lim: List[str] = []
                    m_add: Dict[str, float] = {}
                    m_avg: Dict[str, float] = {}
                    for msk, msblk in m_subs:
                        if msk == "limit":
                            m_lim.extend(_parse_token_list(msblk))
                        elif msk == "add_stats":
                            m_add.update(_parse_float_map(msblk, macros))
                        elif msk == "add_average_stats":
                            m_avg.update(_parse_float_map(msblk, macros))
                    if m_add or m_avg:
                        mission_stats.append({
                            "missions": m_lim,
                            "add_stats": m_add,
                            "add_average_stats": m_avg,
                        })
                elif sk == "can_convert_from":
                    cf_sc, _ = _parse_block_items(sblk)
                    cf_kv = dict(cf_sc)
                    entry: Dict[str, Any] = {}
                    if "module" in cf_kv:
                        entry["module"] = cf_kv["module"]
                    if "module_category" in cf_kv:
                        entry["module_category"] = cf_kv["module_category"]
                    if "convert_cost_ic" in cf_kv:
                        cv = _to_float(cf_kv["convert_cost_ic"], macros)
                        if cv is not None:
                            entry["convert_cost_ic"] = cv
                    if entry:
                        convert_from.append(entry)

            req_techs = list(mod_to_techs.get(mkey, ()))
            # 在 1.19.5.0 中所有常规模块都列于 technologies/*.txt；未出现在任何科技中的模块
            # 基本均为特别工程或特殊事件限定（如核引擎、冰航母甲板、喷气轴流引擎等）。
            sp_only = (mkey in sp_modules) or (not req_techs)

            xp_val = _to_float(kv.get("xp_cost", ""), macros)
            dismantle_val = _to_float(kv.get("dismantle_cost_ic", ""), macros)

            modules[mkey] = {
                "key": mkey,
                "category": kv.get("category", ""),
                "parent": kv.get("parent"),
                "abbreviation": kv.get("abbreviation", ""),
                "domain": _infer_domain(mkey, kv.get("category", ""), fn),
                "xp_cost": xp_val,
                "dismantle_cost_ic": dismantle_val or 0.0,
                "add_stats": add_stats,
                "multiply_stats": mult_stats,
                "add_average_stats": avg_stats,
                "mission_stats": mission_stats,
                "build_cost_resources": resources,
                "can_convert_from": convert_from,
                "allow_equipment_type": allow_eq,
                "forbid_equipment_type": forbid_eq,
                "forbid_equipment_type_exact_match": forbid_exact,
                "required_techs": req_techs,
                "special_project_only": bool(sp_only),
            }
    return modules


def _parse_module_slots_block(inner: str) -> Dict[str, Any]:
    """解析 ``module_slots = { ... }``，保留 ``inherit`` / ``empty`` / 具体槽位定义。"""
    slots: Dict[str, Any] = {}
    scalars, subblocks = _parse_block_items(inner)
    for k, v in scalars:
        # 例：fixed_auxiliary_weapon_slot_1 = inherit / empty
        slots[k] = v
    for sk, sblk in subblocks:
        sc, sb = _parse_block_items(sblk)
        kv = dict(sc)
        cats: List[str] = []
        for ssk, ssblk in sb:
            if ssk == "allowed_module_categories":
                cats.extend(_parse_token_list(ssblk))
        slots[sk] = {
            "required": kv.get("required", "no").lower() == "yes",
            "allowed_module_categories": cats,
        }
    return slots


def _parse_chassis(gdir: str, eq_to_techs: Dict[str, List[str]]) -> Dict[str, Dict[str, Any]]:
    raw: Dict[str, Dict[str, Any]] = {}
    eq_glob = os.path.join(gdir, "common", "units", "equipment", "*.txt")
    for ef in sorted(glob.glob(eq_glob)):
        fn = os.path.basename(ef)
        try:
            with open(ef, "r", encoding="utf-8", errors="ignore") as fh:
                clean = _strip_comments(fh.read())
        except OSError:
            continue
        macros = _extract_macros(clean)
        for ekey, eblk in _iter_container_blocks(clean, "equipments"):
            scalars, subblocks = _parse_block_items(eblk)
            kv: Dict[str, str] = {}
            stats: Dict[str, float] = {}
            for k, v in scalars:
                kv[k] = v
                if k in _TRACKED_STATS:
                    fv = _to_float(v, macros)
                    if fv is not None:
                        stats[k] = fv

            slots_mode: Any = None
            default_mods: Dict[str, str] = {}
            resources: Dict[str, float] = {}
            upgrades: List[str] = []
            limits: List[Dict[str, Any]] = []
            if kv.get("module_slots") == "inherit":
                slots_mode = "inherit"

            for sk, sblk in subblocks:
                if sk == "module_slots":
                    slots_mode = _parse_module_slots_block(sblk)
                elif sk == "default_modules":
                    dm_sc, _ = _parse_block_items(sblk)
                    for dk, dv in dm_sc:
                        default_mods[dk] = dv
                elif sk == "resources":
                    resources.update(_parse_float_map(sblk, macros))
                elif sk == "upgrades":
                    upgrades.extend(_parse_token_list(sblk))
                elif sk == "module_count_limit":
                    lm_sc, _ = _parse_block_items(sblk)
                    lm_entry: Dict[str, Any] = {}
                    for lk, lv in lm_sc:
                        if lk == "module":
                            lm_entry["module"] = lv
                        elif lk == "category":
                            lm_entry["category"] = lv
                        elif lk == "count<":
                            fv = _to_float(lv, macros)
                            if fv is not None:
                                lm_entry["max_count"] = max(0, int(fv) - 1)
                        elif lk == "count":
                            fv = _to_float(lv, macros)
                            if fv is not None:
                                lm_entry["max_count"] = int(fv)
                    if "max_count" in lm_entry and ("module" in lm_entry or "category" in lm_entry):
                        limits.append(lm_entry)

            year_val = _to_float(kv.get("year", ""), macros)
            raw[ekey] = {
                "key": ekey,
                "archetype": kv.get("archetype"),
                "parent": kv.get("parent"),
                "year": int(year_val) if year_val is not None else None,
                "is_archetype": kv.get("is_archetype", "no").lower() == "yes",
                "is_buildable": kv.get("is_buildable", "yes").lower() != "no",
                "type": kv.get("type", ""),
                "interface_category": kv.get("interface_category", ""),
                "file": fn,
                "slots_mode": slots_mode,
                "default_modules": default_mods,
                "resources": resources,
                "upgrades": upgrades,
                "module_count_limits": limits,
                "stats": stats,
            }

    # 递归继承展开（archetype -> parent -> current）
    resolved_cache: Dict[str, Dict[str, Any]] = {}

    def _resolve(key: str, visiting: Set[str]) -> Dict[str, Any]:
        if key in resolved_cache:
            return resolved_cache[key]
        cur = raw[key]
        if key in visiting:
            return {}
        visiting.add(key)

        base_chain: List[Dict[str, Any]] = []
        arch = cur.get("archetype")
        parent = cur.get("parent")
        if arch and arch in raw and arch != key:
            base_chain.append(_resolve(arch, visiting))
        if parent and parent in raw and parent != key and parent != arch:
            base_chain.append(_resolve(parent, visiting))

        merged_stats: Dict[str, float] = {}
        merged_res: Dict[str, float] = {}
        merged_defaults: Dict[str, str] = {}
        merged_slots: Dict[str, Dict[str, Any]] = {}
        merged_upgrades: List[str] = []
        merged_limits: List[Dict[str, Any]] = []
        inherited_iface = ""
        inherited_type = ""

        for base in base_chain:
            merged_stats.update(base.get("base_stats") or {})
            merged_res.update(base.get("base_resources") or {})
            merged_defaults.update(base.get("default_modules") or {})
            if base.get("module_slots"):
                merged_slots = {
                    sk: {
                        "required": bool(sv["required"]),
                        "allowed_module_categories": list(sv["allowed_module_categories"]),
                    }
                    for sk, sv in base["module_slots"].items()
                }
            if base.get("upgrades"):
                merged_upgrades = list(base["upgrades"])
            if base.get("module_count_limits"):
                merged_limits = [dict(x) for x in base["module_count_limits"]]
            if base.get("interface_category"):
                inherited_iface = base["interface_category"]
            if base.get("type"):
                inherited_type = base["type"]

        # 叠加当前定义
        merged_stats.update(cur["stats"])
        if cur["resources"]:
            merged_res = dict(cur["resources"])
        merged_defaults.update(cur["default_modules"])
        if cur["upgrades"]:
            merged_upgrades = list(cur["upgrades"])
        if cur["module_count_limits"]:
            merged_limits.extend(dict(x) for x in cur["module_count_limits"])

        sm = cur["slots_mode"]
        if isinstance(sm, dict):
            # 在 HOI4 中，module_slots = { ... } 显式列出该底盘的全部槽位；
            # 若某槽位值为 "inherit"，沿用父级同名槽位；值为 "empty" 则移除该槽位。
            new_slots: Dict[str, Dict[str, Any]] = {}
            for sk, sv in sm.items():
                if sv == "inherit":
                    if sk in merged_slots:
                        new_slots[sk] = dict(merged_slots[sk])
                elif sv == "empty":
                    continue
                elif isinstance(sv, dict):
                    new_slots[sk] = {
                        "required": bool(sv["required"]),
                        "allowed_module_categories": list(sv["allowed_module_categories"]),
                    }
            merged_slots = new_slots
        elif sm is None and not merged_slots:
            merged_slots = {}

        iface = cur["interface_category"] or inherited_iface
        eq_type = cur["type"] or inherited_type
        domain = _infer_domain(key, f"{iface} {eq_type}", cur["file"])

        res = {
            "key": key,
            "archetype": arch or (key if cur["is_archetype"] else None),
            "parent": parent,
            "year": cur["year"],
            "is_archetype": bool(cur["is_archetype"]),
            "is_buildable": bool(cur["is_buildable"]),
            "type": eq_type,
            "interface_category": iface,
            "domain": domain,
            "xp_branch": _domain_to_xp_branch(domain),
            "module_slots": merged_slots,
            "default_modules": {k: v for k, v in merged_defaults.items() if v and v != "empty"},
            "module_count_limits": merged_limits,
            "upgrades": merged_upgrades,
            "base_stats": merged_stats,
            "base_resources": merged_res,
            "required_techs": list(eq_to_techs.get(key, ())),
        }
        visiting.discard(key)
        resolved_cache[key] = res
        return res

    out: Dict[str, Dict[str, Any]] = {}
    for k in raw:
        r = _resolve(k, set())
        if r.get("module_slots"):
            out[k] = r
    return out


def _parse_upgrades(gdir: str) -> Dict[str, Dict[str, Any]]:
    upgrades: Dict[str, Dict[str, Any]] = {}
    up_glob = os.path.join(gdir, "common", "units", "equipment", "upgrades", "*.txt")
    for uf in sorted(glob.glob(up_glob)):
        try:
            with open(uf, "r", encoding="utf-8", errors="ignore") as fh:
                clean = _strip_comments(fh.read())
        except OSError:
            continue
        macros = _extract_macros(clean)
        for ukey, ublk in _iter_container_blocks(clean, "upgrades"):
            scalars, subblocks = _parse_block_items(ublk)
            kv = dict(scalars)
            max_lv = int(_to_float(kv.get("max_level", "5"), macros) or 5)
            cost_branch = kv.get("cost", "land")
            cost_by_level = 1.0
            add_stats: Dict[str, float] = {}
            mult_stats: Dict[str, float] = {}
            level_reqs: Dict[int, str] = {}

            for k, v in scalars:
                if k in _TRACKED_STATS:
                    fv = _to_float(v, macros)
                    if fv is not None:
                        # 顶层 reliability 等为每级增量（tank_nsb_engine_upgrade: reliability = -0.015）
                        if k == "reliability":
                            add_stats[k] = fv
                        else:
                            mult_stats[k] = fv

            for sk, sblk in subblocks:
                if sk == "linear_cost":
                    lc_sc, _ = _parse_block_items(sblk)
                    cbl = _to_float(dict(lc_sc).get("cost_by_level", "1"), macros)
                    if cbl is not None:
                        cost_by_level = cbl
                elif sk == "add_stats":
                    add_stats.update(_parse_float_map(sblk, macros))
                elif sk == "level_requirements":
                    _, req_blocks = _parse_block_items(sblk)
                    for lv_str, rblk in req_blocks:
                        try:
                            lv_i = int(lv_str)
                        except ValueError:
                            continue
                        r_sc, _ = _parse_block_items(rblk)
                        r_kv = dict(r_sc)
                        if "has_tech" in r_kv:
                            level_reqs[lv_i] = r_kv["has_tech"]

            upgrades[ukey] = {
                "key": ukey,
                "max_level": max_lv,
                "cost_branch": cost_branch,
                "cost_by_level": cost_by_level,
                "level_requirements": level_reqs,
                "add_stats": add_stats,
                "mult_stats": mult_stats,
            }
    return upgrades


def _fingerprint_game_scripts(gdir: str) -> str:
    h = hashlib.sha256()
    h.update(os.path.normcase(os.path.abspath(gdir)).encode("utf-8", "ignore"))
    patterns = (
        os.path.join(gdir, "common", "units", "equipment", "*.txt"),
        os.path.join(gdir, "common", "units", "equipment", "modules", "*.txt"),
        os.path.join(gdir, "common", "units", "equipment", "upgrades", "*.txt"),
        os.path.join(gdir, "common", "technologies", "*.txt"),
    )
    for pat in patterns:
        for fp in sorted(glob.glob(pat)):
            try:
                st = os.stat(fp)
                h.update(f"{os.path.basename(fp)}:{st.st_size}:{int(st.st_mtime)}|".encode("utf-8"))
            except OSError:
                continue
    return h.hexdigest()[:24]


def load_design_db(gdir: Optional[str] = None, force_rebuild: bool = False) -> Dict[str, Any]:
    """加载或构建离线装备设计器规则库（纯 JSON 本地缓存，0 注入）。"""
    gd = gdir or game_dir()
    if not gd or not os.path.isdir(gd):
        raise FileNotFoundError("无法定位 HOI4 游戏安装目录（可设置 HOI4_GAME_DIR）")

    norm_gd = os.path.normcase(os.path.abspath(gd))
    if not force_rebuild and norm_gd in _MEM_DB:
        return _MEM_DB[norm_gd]

    fp = _fingerprint_game_scripts(gd)
    cache_path = _SS.state_path("designmeta_v1.json")

    if not force_rebuild:
        try:
            import safe_cache
            if safe_cache.exists(cache_path):
                cached = safe_cache.load(cache_path)
                if (
                    isinstance(cached, dict)
                    and cached.get("schema") == _CACHE_SCHEMA
                    and cached.get("fingerprint") == fp
                    and cached.get("modules")
                    and cached.get("chassis")
                ):
                    _MEM_DB[norm_gd] = cached
                    return cached
        except Exception:
            pass

    mod_to_techs, eq_to_techs, sp_modules = _parse_tech_and_sp_unlocks(gd)
    modules = _parse_modules(gd, mod_to_techs, sp_modules)
    chassis = _parse_chassis(gd, eq_to_techs)
    upgrades = _parse_upgrades(gd)

    db = {
        "schema": _CACHE_SCHEMA,
        "fingerprint": fp,
        "modules": modules,
        "chassis": chassis,
        "upgrades": upgrades,
        "defines": {
            "add_xp": DEFAULT_MODULE_ADD_XP,
            "replace_xp": DEFAULT_MODULE_REPLACE_XP,
            "convert_xp": DEFAULT_MODULE_CONVERT_XP,
            "remove_xp": DEFAULT_MODULE_REMOVE_XP,
        },
    }
    _MEM_DB[norm_gd] = db
    try:
        import safe_cache
        safe_cache.save(cache_path, db, fmt="json")
    except Exception:
        pass
    return db


# ---------------------------------------------------------------------------
# 解锁判定、合法性检查、XP 计费与属性预览
# ---------------------------------------------------------------------------

def is_module_unlocked(
    mod_key: str,
    researched_techs: Iterable[str],
    db: Optional[Dict[str, Any]] = None,
    known_active_modules: Optional[Iterable[str]] = None,
) -> Tuple[bool, List[str]]:
    """判断指定模块在当前科技状态下是否已解锁，返回 ``(unlocked, missing_techs)``。"""
    db = db or load_design_db()
    mod = (db.get("modules") or {}).get(mod_key)
    if not mod:
        return False, ["<unknown_module>"]
    active_set = set(known_active_modules or ())
    if mod_key in active_set:
        return True, []
    req = list(mod.get("required_techs") or ())
    if mod.get("special_project_only") and not req:
        return False, ["<special_project>"]
    if not req:
        return True, []
    tech_set = set(researched_techs or ())
    if any(t in tech_set for t in req):
        return True, []
    return False, req


def max_allowed_upgrade_level(
    upgrade_key: str,
    researched_techs: Iterable[str],
    db: Optional[Dict[str, Any]] = None,
) -> int:
    """根据国家已研科技返回升级项（如引擎/装甲等级）允许的最大等级。"""
    db = db or load_design_db()
    up = (db.get("upgrades") or {}).get(upgrade_key)
    if not up:
        return 0
    tech_set = set(researched_techs or ())
    max_lv = int(up.get("max_level") or 0)
    reqs = up.get("level_requirements") or {}
    # JSON 序列化后 int 键可能变为 str 键，兼容两种
    parsed_reqs = sorted((int(k), str(v)) for k, v in reqs.items())
    for threshold, req_tech in parsed_reqs:
        if req_tech not in tech_set:
            return max(0, min(max_lv, threshold - 1))
    return max_lv


def unlocked_modules_for_chassis(
    chassis_key: str,
    researched_techs: Iterable[str],
    db: Optional[Dict[str, Any]] = None,
    known_active_modules: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """列出某底盘每个合法槽位当前已解锁的全部模块。"""
    db = db or load_design_db()
    ch = (db.get("chassis") or {}).get(chassis_key)
    if not ch:
        return {"ok": False, "error": f"未知的可设计底盘: {chassis_key}"}
    mods_db = db.get("modules") or {}
    slots_out: Dict[str, Any] = {}
    for sk, sdef in (ch.get("module_slots") or {}).items():
        allowed_cats = set(sdef.get("allowed_module_categories") or ())
        avail = []
        for mk, mdef in mods_db.items():
            if mdef.get("category") not in allowed_cats:
                continue
            ok_u, _ = is_module_unlocked(mk, researched_techs, db=db, known_active_modules=known_active_modules)
            if ok_u:
                avail.append({
                    "key": mk,
                    "category": mdef.get("category"),
                    "xp_cost": mdef.get("xp_cost"),
                    "ic": (mdef.get("add_stats") or {}).get("build_cost_ic", 0.0),
                    "add_stats": mdef.get("add_stats") or {},
                })
        avail.sort(key=lambda x: (str(x["category"]), str(x["key"])))
        slots_out[sk] = {
            "required": bool(sdef.get("required")),
            "allowed_categories": list(sdef.get("allowed_module_categories") or ()),
            "unlocked_modules": avail,
        }
    return {
        "ok": True,
        "chassis": chassis_key,
        "domain": ch.get("domain"),
        "xp_branch": ch.get("xp_branch"),
        "upgrades": list(ch.get("upgrades") or ()),
        "slots": slots_out,
    }


def _module_slot_xp_cost(
    old_mod: Optional[str],
    new_mod: Optional[str],
    mods_db: Dict[str, Dict[str, Any]],
    defines: Dict[str, float],
) -> float:
    """按 HOI4 1.19.5.0 规则计算单个槽位变动的 XP 成本。"""
    if old_mod == new_mod:
        return 0.0
    if new_mod is None:
        return float(defines.get("remove_xp", DEFAULT_MODULE_REMOVE_XP))
    m_new = mods_db.get(new_mod) or {}
    explicit = m_new.get("xp_cost")
    if explicit is not None:
        return float(explicit)
    if old_mod is None:
        return float(defines.get("add_xp", DEFAULT_MODULE_ADD_XP))
    m_old = mods_db.get(old_mod) or {}
    # 同分类、继承父子关系、或声明 can_convert_from 视为低费转换
    same_cat = bool(m_old.get("category") and m_old.get("category") == m_new.get("category"))
    parent_rel = (m_new.get("parent") == old_mod) or (m_old.get("parent") == new_mod)
    conv_match = any(
        cf.get("module") == old_mod
        or (cf.get("module_category") and cf.get("module_category") == m_old.get("category"))
        for cf in (m_new.get("can_convert_from") or ())
    )
    if same_cat or parent_rel or conv_match:
        return float(defines.get("convert_xp", DEFAULT_MODULE_CONVERT_XP))
    return float(defines.get("replace_xp", DEFAULT_MODULE_REPLACE_XP))


def estimate_design_stats(
    chassis_key: str,
    modules: Dict[str, str],
    upgrades: Optional[Dict[str, int]] = None,
    db: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, float], Dict[str, float]]:
    """根据底盘基础值 + 各模块 add/multiply/average + 升级点数估算核心属性与资源消耗。"""
    db = db or load_design_db()
    ch = (db.get("chassis") or {}).get(chassis_key) or {}
    mods_db = db.get("modules") or {}
    ups_db = db.get("upgrades") or {}

    base: Dict[str, float] = {k: float(v) for k, v in (ch.get("base_stats") or {}).items()}
    mult: Dict[str, float] = {}
    avg_sum: Dict[str, float] = {}
    avg_cnt: Dict[str, int] = {}
    res: Dict[str, float] = {k: float(v) for k, v in (ch.get("base_resources") or {}).items()}

    mission_extra_weight = 0.0
    mission_cas_atk = 0.0
    mission_nav_atk = 0.0
    mission_strat_atk = 0.0
    for mk in modules.values():
        if not mk or mk == "empty":
            continue
        mdef = mods_db.get(mk)
        if not mdef:
            continue
        for k, v in (mdef.get("add_stats") or {}).items():
            base[k] = base.get(k, 0.0) + float(v)
        for k, v in (mdef.get("multiply_stats") or {}).items():
            mult[k] = mult.get(k, 0.0) + float(v)
        for k, v in (mdef.get("add_average_stats") or {}).items():
            avg_sum[k] = avg_sum.get(k, 0.0) + float(v)
            avg_cnt[k] = avg_cnt.get(k, 0) + 1
        for rk, rv in (mdef.get("build_cost_resources") or {}).items():
            res[rk] = res.get(rk, 0.0) + float(rv)
        # 飞机任务挂载（炸弹/鱼雷）按最重单任务重量计入起飞重量，并透出主任务攻击力
        ms_list = mdef.get("mission_stats") or ()
        if ms_list:
            mw = max(float((ms.get("add_stats") or {}).get("weight", 0.0)) for ms in ms_list)
            mission_extra_weight += mw
            mc = max(float((ms.get("add_stats") or {}).get("air_ground_attack", 0.0)) for ms in ms_list)
            mn = max(float((ms.get("add_stats") or {}).get("naval_strike_attack", 0.0)) for ms in ms_list)
            mb = max(float((ms.get("add_stats") or {}).get("air_bombing", 0.0)) for ms in ms_list)
            mission_cas_atk += mc
            mission_nav_atk += mn
            mission_strat_atk += mb

    if mission_extra_weight > 0:
        base["weight"] = base.get("weight", 0.0) + mission_extra_weight
    if mission_cas_atk > 0:
        base["air_ground_attack"] = base.get("air_ground_attack", 0.0) + mission_cas_atk
    if mission_nav_atk > 0:
        base["naval_strike_attack"] = base.get("naval_strike_attack", 0.0) + mission_nav_atk
    if mission_strat_atk > 0:
        base["air_bombing"] = base.get("air_bombing", 0.0) + mission_strat_atk

    for uk, lv in (upgrades or {}).items():
        lv_i = int(lv or 0)
        if lv_i <= 0:
            continue
        udef = ups_db.get(uk)
        if not udef:
            continue
        for k, v in (udef.get("add_stats") or {}).items():
            base[k] = base.get(k, 0.0) + float(v) * lv_i
        for k, v in (udef.get("mult_stats") or {}).items():
            mult[k] = mult.get(k, 0.0) + float(v) * lv_i

    for k, s in avg_sum.items():
        base[k] = base.get(k, 0.0) + s / max(1, avg_cnt[k])

    final: Dict[str, float] = {}
    for k in sorted(set(base) | set(mult)):
        v = base.get(k, 0.0)
        m = mult.get(k, 0.0)
        if k == "reliability":
            final[k] = round(max(0.0, v * (1.0 + m)), 3)
        else:
            final[k] = round(v * (1.0 + m), 2)

    res_clean = {k: round(v, 2) for k, v in sorted(res.items()) if v > 0}
    return final, res_clean


def validate_design(
    chassis_key: str,
    modules: Dict[str, str],
    upgrades: Optional[Dict[str, int]] = None,
    researched_techs: Optional[Iterable[str]] = None,
    parent_modules: Optional[Dict[str, str]] = None,
    parent_upgrades: Optional[Dict[str, int]] = None,
    db: Optional[Dict[str, Any]] = None,
    known_active_modules: Optional[Iterable[str]] = None,
    check_techs: bool = True,
) -> Dict[str, Any]:
    """全面静态校验装备设计合法性，返回 ``{ok, errors, warnings, xp_cost, xp_branch, preview_stats, resources}``。"""
    db = db or load_design_db()
    ch = (db.get("chassis") or {}).get(chassis_key)
    if not ch:
        return {"ok": False, "errors": [f"未知的可设计底盘: {chassis_key}"], "warnings": []}

    mods_db = db.get("modules") or {}
    ups_db = db.get("upgrades") or {}
    defines = db.get("defines") or {}
    slots_def = ch.get("module_slots") or {}
    clean_mods = {sk: mk for sk, mk in (modules or {}).items() if mk and mk != "empty"}
    clean_ups = {uk: int(lv) for uk, lv in (upgrades or {}).items() if lv is not None}

    errors: List[str] = []
    warnings: List[str] = []

    # 1. 槽位合法性 + 分类合法性 + 科技解锁
    mod_counts: Dict[str, int] = {}
    cat_counts: Dict[str, int] = {}
    for sk, mk in clean_mods.items():
        if sk not in slots_def:
            errors.append(f"非法槽位 {sk!r}（底盘 {chassis_key} 不存在该槽位）")
            continue
        mdef = mods_db.get(mk)
        if not mdef:
            errors.append(f"未知模块 {mk!r}（槽位 {sk}）")
            continue
        allowed = set(slots_def[sk].get("allowed_module_categories") or ())
        mcat = mdef.get("category")
        if mcat not in allowed:
            errors.append(
                f"槽位 {sk} 不允许安装模块 {mk}（模块分类 {mcat} 不在允许列表 {sorted(allowed)} 中）"
            )
        if check_techs and researched_techs is not None:
            ok_u, missing = is_module_unlocked(
                mk, researched_techs, db=db, known_active_modules=known_active_modules
            )
            if not ok_u:
                errors.append(f"模块 {mk} 尚未解锁（需先研发科技之一: {missing}）")
        mod_counts[mk] = mod_counts.get(mk, 0) + 1
        if mcat:
            cat_counts[mcat] = cat_counts.get(mcat, 0) + 1

    # 2. 必选槽位检查
    for sk, sdef in slots_def.items():
        if sdef.get("required") and sk not in clean_mods:
            errors.append(f"缺少必选槽位 {sk}（允许分类: {sdef.get('allowed_module_categories')}）")

    # 3. module_count_limits 检查
    for lim in ch.get("module_count_limits") or ():
        max_c = int(lim.get("max_count", 99))
        if "module" in lim:
            mk = lim["module"]
            if mod_counts.get(mk, 0) > max_c:
                errors.append(f"模块 {mk} 数量超限（当前 {mod_counts[mk]} > 上限 {max_c}）")
        elif "category" in lim:
            ck = lim["category"]
            if cat_counts.get(ck, 0) > max_c:
                errors.append(f"模块分类 {ck} 数量超限（当前 {cat_counts[ck]} > 上限 {max_c}）")

    # 4. 升级等级检查
    valid_ups = set(ch.get("upgrades") or ())
    for uk, lv in clean_ups.items():
        if valid_ups and uk not in valid_ups:
            errors.append(f"底盘 {chassis_key} 不支持升级项 {uk}")
            continue
        if lv < 0:
            errors.append(f"升级项 {uk} 等级不能为负: {lv}")
            continue
        udef = ups_db.get(uk)
        if udef:
            cap = int(udef.get("max_level") or 20)
            if check_techs and researched_techs is not None:
                cap = max_allowed_upgrade_level(uk, researched_techs, db=db)
            if lv > cap:
                errors.append(f"升级项 {uk} 等级 {lv} 超过当前科技允许上限 {cap}")

    # 5. 估算属性与飞机推重比硬检
    stats, resources = estimate_design_stats(chassis_key, clean_mods, clean_ups, db=db)
    if ch.get("domain") == "air":
        thrust = float(stats.get("thrust", 0.0))
        weight = float(stats.get("weight", 0.0))
        if thrust < weight:
            errors.append(f"飞机推重比不足：总重量 {weight:.1f} > 发动机推力 {thrust:.1f}")
        elif thrust > 0 and weight / thrust > 0.95:
            warnings.append(f"飞机接近满载（weight={weight:.1f} / thrust={thrust:.1f}）")
    if stats.get("reliability", 1.0) < 0.5:
        warnings.append(f"可靠性偏低（{stats.get('reliability', 0.0):.2f} < 0.50）")

    # 6. XP 费用计算（相对 parent_modules/default_modules + parent_upgrades）
    base_mods = dict(parent_modules) if parent_modules is not None else dict(ch.get("default_modules") or {})
    base_mods = {sk: mk for sk, mk in base_mods.items() if mk and mk != "empty"}
    base_ups = dict(parent_upgrades or {})

    xp_cost = 0.0
    for sk in set(base_mods) | set(clean_mods):
        xp_cost += _module_slot_xp_cost(base_mods.get(sk), clean_mods.get(sk), mods_db, defines)
    for uk in set(base_ups) | set(clean_ups):
        old_lv = int(base_ups.get(uk, 0) or 0)
        new_lv = int(clean_ups.get(uk, 0) or 0)
        if new_lv > old_lv:
            cbl = float((ups_db.get(uk) or {}).get("cost_by_level", 1.0))
            xp_cost += (new_lv - old_lv) * cbl

    return {
        "ok": len(errors) == 0,
        "chassis": chassis_key,
        "domain": ch.get("domain"),
        "xp_branch": ch.get("xp_branch"),
        "xp_cost": round(xp_cost, 2),
        "modules": clean_mods,
        "upgrades": clean_ups,
        "preview_stats": stats,
        "resources": resources,
        "errors": errors,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 内置老手蓝图预设库（陆 / 空 / 海 9 套经典方案）与科技自适应降级裁剪
# ---------------------------------------------------------------------------

PRESETS: Dict[str, Dict[str, Any]] = {
    "med_tank_soft_1938": {
        "title": "1938 高软攻步坦协同中坦",
        "domain": "land",
        "default_name": "Pz IV Soft-38",
        "chassis_candidates": [
            "medium_tank_chassis_1",
            "medium_tank_chassis_2",
            "medium_tank_chassis_0",
            "light_tank_chassis_2",
        ],
        "slot_candidates": {
            "turret_type_slot": [
                "tank_medium_three_man_tank_turret",
                "tank_medium_two_man_tank_turret",
                "tank_medium_one_man_tank_turret",
                "tank_light_two_man_tank_turret",
                "tank_light_one_man_tank_turret",
            ],
            "main_armament_slot": [
                "tank_medium_howitzer",
                "tank_close_support_gun",
                "tank_medium_cannon",
                "tank_small_cannon_2",
                "tank_small_cannon",
                "tank_auto_cannon",
                "tank_heavy_machine_gun",
            ],
            "suspension_type_slot": [
                "tank_torsion_bar_suspension",
                "tank_christie_suspension",
                "tank_bogie_suspension",
            ],
            "armor_type_slot": [
                "tank_welded_armor",
                "tank_riveted_armor",
                "tank_cast_armor",
            ],
            "engine_type_slot": [
                "tank_gasoline_engine",
                "tank_diesel_engine",
            ],
            "special_type_slot_1": ["tank_radio_2", "tank_radio_1", None],
            "special_type_slot_2": ["wet_ammo_storage", "additional_machine_guns", None],
            "special_type_slot_3": ["sloped_armor", "additional_machine_guns", None],
            "special_type_slot_4": ["easy_maintenance", "additional_machine_guns", "secondary_turret_hmg", None],
        },
        "upgrades": {
            "tank_nsb_engine_upgrade": 4,
            "tank_nsb_armor_upgrade": 4,
        },
    },
    "med_tank_1940": {
        "title": "1940 均衡主力突击中坦",
        "domain": "land",
        "default_name": "Pz IV Main-40",
        "chassis_candidates": [
            "medium_tank_chassis_2",
            "medium_tank_chassis_1",
            "medium_tank_chassis_0",
        ],
        "slot_candidates": {
            "turret_type_slot": [
                "tank_medium_three_man_tank_turret",
                "tank_medium_two_man_tank_turret",
                "tank_medium_one_man_tank_turret",
            ],
            "main_armament_slot": [
                "tank_medium_cannon_2",
                "tank_medium_howitzer_2",
                "tank_medium_howitzer",
                "tank_medium_cannon",
                "tank_close_support_gun",
                "tank_small_cannon_2",
                "tank_small_cannon",
            ],
            "suspension_type_slot": [
                "tank_torsion_bar_suspension",
                "tank_christie_suspension",
                "tank_bogie_suspension",
            ],
            "armor_type_slot": [
                "tank_welded_armor",
                "tank_cast_armor",
                "tank_riveted_armor",
            ],
            "engine_type_slot": [
                "tank_gasoline_engine",
                "tank_diesel_engine",
            ],
            "special_type_slot_1": ["tank_radio_3", "tank_radio_2", "tank_radio_1", None],
            "special_type_slot_2": ["wet_ammo_storage", "sloped_armor", None],
            "special_type_slot_3": ["sloped_armor", "easy_maintenance", "additional_machine_guns", None],
            "special_type_slot_4": ["easy_maintenance", "additional_machine_guns", "secondary_turret_hmg", None],
        },
        "upgrades": {
            "tank_nsb_engine_upgrade": 8,
            "tank_nsb_armor_upgrade": 6,
        },
    },
    "sp_art_cheap": {
        "title": "廉价高软攻固定炮塔火力支援车",
        "domain": "land",
        "default_name": "StuG III Cheap",
        "chassis_candidates": [
            "medium_tank_chassis_1",
            "medium_tank_chassis_0",
            "light_tank_chassis_2",
            "light_tank_chassis_1",
        ],
        "slot_candidates": {
            "turret_type_slot": [
                "tank_medium_fixed_superstructure_turret",
                "tank_light_fixed_superstructure_turret",
                "tank_medium_two_man_tank_turret",
                "tank_light_two_man_tank_turret",
            ],
            "main_armament_slot": [
                "tank_medium_howitzer_2",
                "tank_medium_howitzer",
                "tank_close_support_gun",
                "tank_small_cannon_2",
                "tank_small_cannon",
            ],
            "suspension_type_slot": [
                "tank_bogie_suspension",
                "tank_christie_suspension",
            ],
            "armor_type_slot": [
                "tank_riveted_armor",
                "tank_welded_armor",
            ],
            "engine_type_slot": [
                "tank_gasoline_engine",
                "tank_diesel_engine",
            ],
            "special_type_slot_1": ["additional_machine_guns", "tank_radio_1", None],
            "special_type_slot_2": ["extra_ammo_storage", None],
        },
        "upgrades": {
            "tank_nsb_engine_upgrade": 2,
            "tank_nsb_armor_upgrade": 0,
        },
    },
    "fighter_1936_meta": {
        "title": "1936 高性价比制空战斗机",
        "domain": "air",
        "default_name": "Bf 109 Meta-36",
        "chassis_candidates": [
            "small_plane_airframe_1",
            "small_plane_airframe_2",
            "small_plane_airframe_0",
        ],
        "slot_candidates": {
            "fixed_main_weapon_slot": [
                "heavy_mg_4x",
                "light_mg_4x",
                "aircraft_cannon_1_2x",
                "heavy_mg_2x",
                "light_mg_2x",
            ],
            "fixed_auxiliary_weapon_slot_1": [
                "heavy_mg_4x",
                "light_mg_4x",
                "heavy_mg_2x",
                "light_mg_2x",
                None,
            ],
            "engine_type_slot": [
                "engine_2_1x",
                "engine_3_1x",
                "engine_1_1x",
            ],
            "special_type_slot_1": [
                "self_sealing_fuel_tanks_small",
                "armor_plate_small",
                "drop_tanks",
                None,
            ],
            "special_type_slot_2": [
                "drop_tanks",
                "armor_plate_small",
                "fuel_tanks_small",
                None,
            ],
        },
        "trim_order": [
            "special_type_slot_2",
            "special_type_slot_1",
            "fixed_auxiliary_weapon_slot_1",
        ],
        "upgrades": {},
    },
    "fighter_1940_meta": {
        "title": "1940 制空主力战斗机",
        "domain": "air",
        "default_name": "Fw 190 Meta-40",
        "chassis_candidates": [
            "small_plane_airframe_2",
            "small_plane_airframe_3",
            "small_plane_airframe_1",
        ],
        "slot_candidates": {
            "fixed_main_weapon_slot": [
                "heavy_mg_4x",
                "aircraft_cannon_1_2x",
                "light_mg_4x",
                "light_mg_2x",
            ],
            "fixed_auxiliary_weapon_slot_1": [
                "heavy_mg_4x",
                "aircraft_cannon_1_2x",
                "light_mg_4x",
                "light_mg_2x",
                None,
            ],
            "fixed_auxiliary_weapon_slot_2": [
                "heavy_mg_4x",
                "light_mg_4x",
                "heavy_mg_2x",
                None,
            ],
            "engine_type_slot": [
                "engine_3_1x",
                "engine_2_1x",
                "engine_1_1x",
            ],
            "special_type_slot_1": [
                "self_sealing_fuel_tanks_small",
                "armor_plate_small",
                None,
            ],
            "special_type_slot_2": [
                "drop_tanks",
                "fuel_tanks_small",
                "armor_plate_small",
                None,
            ],
            "special_type_slot_3": [
                "armor_plate_small",
                "fuel_tanks_small",
                None,
            ],
        },
        "trim_order": [
            "special_type_slot_3",
            "fixed_auxiliary_weapon_slot_2",
            "special_type_slot_2",
            "special_type_slot_1",
            "fixed_auxiliary_weapon_slot_1",
        ],
        "upgrades": {},
    },
    "cas_1938": {
        "title": "1938 俯冲强击机 CAS",
        "domain": "air",
        "default_name": "Ju 87 CAS-38",
        "chassis_candidates": [
            "small_plane_airframe_1",
            "small_plane_airframe_2",
            "small_plane_airframe_0",
        ],
        "slot_candidates": {
            "fixed_main_weapon_slot": [
                "heavy_bomb_locks",
                "bomb_locks",
                "small_bomb_bay",
            ],
            "fixed_auxiliary_weapon_slot_1": [
                "bomb_locks",
                "small_bomb_bay",
                "tank_buster_1",
                None,
            ],
            "engine_type_slot": [
                "engine_2_1x",
                "engine_3_1x",
                "engine_1_1x",
            ],
            "special_type_slot_1": [
                "dive_brakes_small",
                "self_sealing_fuel_tanks_small",
                "armor_plate_small",
                None,
            ],
            "special_type_slot_2": [
                "non_strategic_materials_small",
                "drop_tanks",
                "fuel_tanks_small",
                None,
            ],
        },
        "trim_order": [
            "special_type_slot_2",
            "special_type_slot_1",
            "fixed_auxiliary_weapon_slot_1",
        ],
        "upgrades": {},
    },
    "nav_bomber_1936": {
        "title": "1936 海军鱼雷轰炸机",
        "domain": "air",
        "default_name": "He 115 Nav-36",
        "chassis_candidates": [
            "small_plane_airframe_1",
            "small_plane_airframe_2",
            "small_plane_airframe_0",
        ],
        "slot_candidates": {
            "fixed_main_weapon_slot": [
                "torpedo_mounting_2",
                "torpedo_mounting",
                "armor_piercing_bomb_locks",
                "bomb_locks",
            ],
            "engine_type_slot": [
                "engine_2_1x",
                "engine_3_1x",
                "engine_1_1x",
            ],
            "special_type_slot_1": [
                "floats",
                "drop_tanks",
                "fuel_tanks_small",
                None,
            ],
            "special_type_slot_2": [
                "drop_tanks",
                "fuel_tanks_small",
                "non_strategic_materials_small",
                None,
            ],
        },
        "trim_order": [
            "special_type_slot_2",
            "special_type_slot_1",
        ],
        "upgrades": {},
    },
    "dd_cheap_screen": {
        "title": "廉价护航反潜驱逐舰",
        "domain": "naval",
        "default_name": "Z-Screen DD",
        "chassis_candidates": [
            "ship_hull_light_2",
            "ship_hull_light_3",
            "ship_hull_light_1",
        ],
        "slot_candidates": {
            "fixed_ship_battery_slot": [
                "ship_light_battery_2",
                "ship_light_battery_1",
                "dp_light_battery_2",
                "dp_light_battery_1",
            ],
            "fixed_ship_engine_slot": [
                "light_ship_engine_3",
                "light_ship_engine_2",
                "light_ship_engine_1",
            ],
            "fixed_ship_fire_control_system_slot": [
                "ship_sonar_2",
                "ship_sonar_1",
                "ship_fire_control_system_0",
                None,
            ],
            "fixed_ship_torpedo_slot": [
                "ship_torpedo_2",
                "ship_torpedo_1",
                None,
            ],
            "mid_1_custom_slot": [
                "ship_depth_charge_2",
                "ship_depth_charge_1",
                None,
            ],
            "rear_1_custom_slot": [
                "ship_depth_charge_2",
                "ship_depth_charge_1",
                None,
            ],
        },
        "upgrades": {},
    },
    "sub_raider_1940": {
        "title": "1940 远洋破交潜艇",
        "domain": "naval",
        "default_name": "Type VIIC Raider",
        "chassis_candidates": [
            "ship_hull_submarine_3",
            "ship_hull_submarine_2",
            "ship_hull_submarine_1",
        ],
        "slot_candidates": {
            "fixed_ship_torpedo_slot": [
                "ship_torpedo_sub_3",
                "ship_torpedo_sub_2",
                "ship_torpedo_sub_1",
            ],
            "fixed_ship_engine_slot": [
                "sub_ship_engine_3",
                "sub_ship_engine_2",
                "sub_ship_engine_1",
            ],
            "rear_1_custom_slot": [
                "ship_torpedo_sub_3",
                "ship_torpedo_sub_2",
                "ship_torpedo_sub_1",
                None,
            ],
            "mid_1_custom_slot": [
                "ship_sub_snorkel_2",
                "ship_sub_snorkel_1",
                None,
            ],
        },
        "upgrades": {},
    },
}


def list_presets() -> List[Dict[str, Any]]:
    return [
        {
            "preset": k,
            "title": v["title"],
            "domain": v["domain"],
            "default_name": v["default_name"],
            "chassis_candidates": list(v["chassis_candidates"]),
        }
        for k, v in sorted(PRESETS.items())
    ]


def resolve_preset(
    preset_name: str,
    researched_techs: Iterable[str],
    available_chassis: Optional[Iterable[str]] = None,
    parent_modules_by_chassis: Optional[Dict[str, Dict[str, str]]] = None,
    parent_upgrades_by_chassis: Optional[Dict[str, Dict[str, int]]] = None,
    custom_name: Optional[str] = None,
    db: Optional[Dict[str, Any]] = None,
    known_active_modules: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """将预设蓝图结合当前国家已研科技自适应降级裁剪为 100% 合法的可落盘设计。"""
    db = db or load_design_db()
    spec = PRESETS.get(preset_name)
    if not spec:
        return {
            "ok": False,
            "error": f"未知预设 {preset_name!r}，可选: {sorted(PRESETS)}",
        }

    tech_set = set(researched_techs or ())
    avail_set = set(available_chassis) if available_chassis is not None else None
    chassis_db = db.get("chassis") or {}
    mods_db = db.get("modules") or {}
    adaptations: List[str] = []

    # 1. 选择已解锁底盘
    chosen_chassis = None
    for idx, ck in enumerate(spec["chassis_candidates"]):
        cdef = chassis_db.get(ck)
        if not cdef:
            continue
        if avail_set is not None:
            unlocked = ck in avail_set
        else:
            req = cdef.get("required_techs") or ()
            unlocked = (not req) or any(t in tech_set for t in req)
        if unlocked:
            chosen_chassis = ck
            if idx > 0:
                adaptations.append(
                    f"底盘从首选 {spec['chassis_candidates'][0]} 降级为已解锁 {ck}"
                )
            break

    if not chosen_chassis:
        return {
            "ok": False,
            "preset": preset_name,
            "error": f"国家尚未解锁预设 {preset_name} 的任何候选底盘: {spec['chassis_candidates']}",
        }

    cdef = chassis_db[chosen_chassis]
    slots_def = cdef.get("module_slots") or {}
    chosen_mods: Dict[str, str] = {}
    used_mod_counts: Dict[str, int] = {}
    used_cat_counts: Dict[str, int] = {}

    # 整理数量上限
    mod_limit_map: Dict[str, int] = {}
    cat_limit_map: Dict[str, int] = {}
    for lim in cdef.get("module_count_limits") or ():
        if "module" in lim:
            mod_limit_map[lim["module"]] = min(mod_limit_map.get(lim["module"], 99), int(lim["max_count"]))
        elif "category" in lim:
            cat_limit_map[lim["category"]] = min(cat_limit_map.get(lim["category"], 99), int(lim["max_count"]))

    def _can_pick(sk: str, mk: str) -> bool:
        mdef = mods_db.get(mk)
        if not mdef:
            return False
        mcat = mdef.get("category")
        if mcat not in set(slots_def[sk].get("allowed_module_categories") or ()):
            return False
        if used_mod_counts.get(mk, 0) >= mod_limit_map.get(mk, 99):
            return False
        if mcat and used_cat_counts.get(mcat, 0) >= cat_limit_map.get(mcat, 99):
            return False
        ok_u, _ = is_module_unlocked(
            mk, tech_set, db=db, known_active_modules=known_active_modules
        )
        return ok_u

    # 2. 按槽位候选链自适应降级选模块
    for sk, cands in (spec.get("slot_candidates") or {}).items():
        if sk not in slots_def:
            continue
        picked = None
        first_valid_for_slot = None
        for cand in cands:
            if cand is None:
                break
            mdef = mods_db.get(cand)
            if mdef and mdef.get("category") in set(slots_def[sk].get("allowed_module_categories") or ()):
                if first_valid_for_slot is None:
                    first_valid_for_slot = cand
            if _can_pick(sk, cand):
                picked = cand
                break
        if picked is not None:
            chosen_mods[sk] = picked
            used_mod_counts[picked] = used_mod_counts.get(picked, 0) + 1
            mc = (mods_db.get(picked) or {}).get("category")
            if mc:
                used_cat_counts[mc] = used_cat_counts.get(mc, 0) + 1
            if first_valid_for_slot and picked != first_valid_for_slot:
                adaptations.append(f"槽位 {sk}: {first_valid_for_slot} 未解锁或已达上限 -> 降级为 {picked}")
        else:
            if slots_def[sk].get("required"):
                # 兜底扫描所有已解锁合法模块（避免预设列表漏掉某开局基础模块）
                fallback_found = None
                for mk, mdef in sorted(mods_db.items()):
                    if _can_pick(sk, mk):
                        fallback_found = mk
                        break
                if fallback_found:
                    chosen_mods[sk] = fallback_found
                    used_mod_counts[fallback_found] = used_mod_counts.get(fallback_found, 0) + 1
                    mc = (mods_db.get(fallback_found) or {}).get("category")
                    if mc:
                        used_cat_counts[mc] = used_cat_counts.get(mc, 0) + 1
                    adaptations.append(f"必选槽位 {sk}: 兜底选用已解锁模块 {fallback_found}")
            elif first_valid_for_slot:
                adaptations.append(f"可选槽位 {sk}: 候选均未解锁或已达上限，已跳过")

    # 确保所有必选槽位都覆盖（即便预设未列出该槽位）
    for sk, sdef in slots_def.items():
        if sdef.get("required") and sk not in chosen_mods:
            dmod = (cdef.get("default_modules") or {}).get(sk)
            if dmod and _can_pick(sk, dmod):
                chosen_mods[sk] = dmod
                adaptations.append(f"必选槽位 {sk}: 补齐默认模块 {dmod}")

    # 3. 飞机推重比自适应裁剪（若 weight > thrust，按 trim_order 逐个卸下非必选模块或降级副武器）
    if cdef.get("domain") == "air":
        stats_tmp, _ = estimate_design_stats(chosen_chassis, chosen_mods, {}, db=db)
        if stats_tmp.get("thrust", 0.0) < stats_tmp.get("weight", 0.0):
            trim_seq = list(spec.get("trim_order") or []) + [
                sk for sk, sd in slots_def.items() if not sd.get("required") and sk not in (spec.get("trim_order") or ())
            ]
            for sk in trim_seq:
                if sk not in chosen_mods or slots_def[sk].get("required"):
                    continue
                # 尝试在同一槽位向更轻模块降级，否则卸除
                cur_m = chosen_mods[sk]
                cur_w = float(((mods_db.get(cur_m) or {}).get("add_stats") or {}).get("weight", 0.0))
                if cur_w <= 0:
                    continue
                replaced = False
                for cand in (spec.get("slot_candidates") or {}).get(sk, ()):
                    if not cand or cand == cur_m:
                        continue
                    cw = float(((mods_db.get(cand) or {}).get("add_stats") or {}).get("weight", 0.0))
                    if cw < cur_w and _can_pick(sk, cand):
                        chosen_mods[sk] = cand
                        adaptations.append(f"飞机推重比不足: 槽位 {sk} 从 {cur_m} 减重为 {cand}")
                        replaced = True
                        break
                if not replaced:
                    removed = chosen_mods.pop(sk)
                    adaptations.append(f"飞机推重比不足: 裁剪可选槽位 {sk} ({removed})")
                stats_tmp, _ = estimate_design_stats(chosen_chassis, chosen_mods, {}, db=db)
                if stats_tmp.get("thrust", 0.0) >= stats_tmp.get("weight", 0.0):
                    break

    # 4. 升级等级科技自适应夹紧
    chosen_ups: Dict[str, int] = {}
    valid_ups = set(cdef.get("upgrades") or ())
    for uk, want_lv in (spec.get("upgrades") or {}).items():
        if valid_ups and uk not in valid_ups:
            continue
        cap = max_allowed_upgrade_level(uk, tech_set, db=db)
        lv = min(int(want_lv), cap)
        chosen_ups[uk] = lv
        if lv < int(want_lv):
            adaptations.append(f"升级项 {uk}: 目标 {want_lv} 级受科技限制夹紧为 {lv} 级")

    parent_mods = (parent_modules_by_chassis or {}).get(chosen_chassis)
    parent_ups = (parent_upgrades_by_chassis or {}).get(chosen_chassis)
    val = validate_design(
        chosen_chassis,
        chosen_mods,
        chosen_ups,
        researched_techs=tech_set,
        parent_modules=parent_mods,
        parent_upgrades=parent_ups,
        db=db,
        known_active_modules=known_active_modules,
        check_techs=True,
    )
    val["preset"] = preset_name
    val["title"] = spec["title"]
    val["name"] = (custom_name or spec["default_name"]).strip()
    val["adaptations"] = adaptations
    return val
