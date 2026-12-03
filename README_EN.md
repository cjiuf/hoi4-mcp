# SiliconOKW — Native Windows MCP Automation Toolkit for Hearts of Iron IV (1.19.5.0)

<p align="center">
  <a href="README.md">简体中文</a> · <b>English</b>
</p>

> [!IMPORTANT]
> **Project Status & Disclaimer**
> - Most of the code in this repository was written via **vibe coding**.
> - **The historical Germany path has been thoroughly verified.**
> - If you run into tool bugs or memory offset mismatches on a specific game build, **Issues and PRs are very welcome** — I will try my best to fix them.

<p align="center">
  <b>Native memory observation & legitimate command-queue automation for Windows x64 <code>Hearts of Iron IV 1.19.5.0</code></b><br>
  <sub>Zero-pause Win32 read-only inspection · Native <code>CCommandQueue</code> player commands · Dual-mode MCP (Full 179 play tools / Compact 5 tools)</sub>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/HOI4-1.19.5.0%20(Operation%20Postern)-2b3440?style=for-the-badge">
  <img src="https://img.shields.io/badge/Platform-Windows%20x64%20PE-3d6b4a?style=for-the-badge">
  <img src="https://img.shields.io/badge/MCP-Full%20179%20%7C%20Compact%205-c8a04a?style=for-the-badge">
  <img src="https://img.shields.io/badge/Acceleration-Rust%20PyO3%20%2B%20Rayon-a85520?style=for-the-badge">
  <img src="https://img.shields.io/badge/License-MIT-3d6b4a?style=for-the-badge">
</p>

---

## 1. Overview

**SiliconOKW** is an MCP automation and reverse-engineering toolkit built for the **Windows Steam build of Hearts of Iron IV `1.19.5.0` (`Operation Postern v1.19.5.0.7c6c`)**.

Using **zero-pause Win32 `ReadProcessMemory` inspection** and the game's own **`CCommandQueue` player command channel**, it lets LLMs read live war state and issue legitimate player actions:

- **Not a cheat tool**: Every action constructs a genuine engine `CCommand` subclass and passes through the game's own `CanExecute` validation — no console commands, no raw memory value edits, and no mouse/keyboard UI click injection.
- **Dual-mode stdio MCP server**: Supports both **Full mode (179 granular play tools; `hoi4_debug_*` disabled by default)** and **Compact 5-tool mode (schema < 1k tokens, 72 Plan DSL actions & 28 read-only inspect topics)** with zero third-party MCP SDK dependencies.
- **Optional Rust native acceleration**: Includes `native/hoi4_fastmem` (PyO3 + Rayon multi-threaded Win32 memory scanner & batch reader) with seamless fallback to pure Python/numpy when absent.

---

## 2. Highlights & Remaining Edge Items

### Newly Completed Capabilities
- **Read-Only Theatre Topology & Battlefield Awareness**: Connected-component front splitting (including allied territory & maritime homeland anchors), cross-frame green/yellow/red combat bubble trends, railway & supply bottleneck diagnostics, target air-region coverage & idle wing transfer recommendations, encirclement-cut & undefended-port radar (`hoi4_inspect(topic="front_topology")`), and pre-war window advisories.
- **Land / Air / Naval Equipment Variant Designer**: Native PE `1.19.5.0` variant commands (`CCreate/Update/SetObsolete/RenameEquipmentVariantCommand`), tech-adaptive veteran blueprint presets, custom slot/module editing, `dry_run` stat/XP preview, and production line integration.
- **Three-Tier Front Isolation & Amphibious/Airborne State Machines**: Single-threaded `frontd` separating `line_holder` battleplans from `spearhead` micro (`set_army_role` / `set_spearhead_task`), native `naval_invasion`, `arm_paradrop_assault` & `arm_coastal_assault` (Sealion joint state machine with pre-planned `naval_order_id` reuse and forced pause on trigger), plus live factory efficiency smooth-transition guards and enemy armor threat alerts.
- **Full Mid/Late-Game Mechanics**: Intelligence Agency (creation, upgrades, operatives, missions, operations), Experimental Facilities & Special Projects (facilities, scientists, project start/stop/prototype rewards), and **19 generic polymorphic diplomatic actions** (`diplomatic_actions`).

### Remaining Edge Items (PRs Welcome)
- **High-level wrapper for sea transport reinforcement** (`CTransportUnitCommand` RVAs are verified in `offsets_win.py`; post-landing reinforcement currently relies on front-line automatic sea transit)
- **Automatic string-key-to-token resolution for `create_operation`** (currently accepts integer `operation_id`)
- **Fine-grained Military Industrial Organization (MIO) trait spending** and a few DLC-specific diplomatic actions

---

## 3. Architecture

```text
┌──────────────────────────────────────────────────────────────────────┐
│  MCP Client (Claude Code / Claude Desktop / Cursor / Custom Agent)  │
└─────────────────────────────────┬────────────────────────────────────┘
                                  │ JSON-RPC 2.0 over stdio
┌─────────────────────────────────▼────────────────────────────────────┐
│  clausewitz.py / mcp/server.py                                       │
│    • Full mode:    179 granular play hoi4_* tools                    │
│    • Compact mode: 5 tools + turnengine (72 actions / 28 topics)     │
└──────────────────┬───────────────────────────────┬───────────────────┘
                   │ Pure read-only inspection     │ Native command queue
┌──────────────────▼────────────────┐ ┌────────────▼───────────────────┐
│  calling/ (Core Call Layer)       │ │  calling/cmdwin.py & winject   │
│    • mem.py / fastmem.py (Rust)   │ │    • Dual-page W^X + PE gate   │
│    • game.py / offsets_win.py     │ │    • Native ctor + CanExecute  │
│    • front_topology / doctrine    │ │    • fake_vtable CRT guard     │
│    • designmeta / variant_win     │ │    • post_drained verification │
│    • armyops_win / airops_win     │ │                                │
│    • intel_win / projects_win     │ │                                │
│    • paradrop_sm / divreserve     │ │                                │
│    • macros / autopilot / reddots │ │                                │
└──────────────────┬────────────────┘ └────────────┬───────────────────┘
                   │ ReadProcessMemory              │ CCommandQueue::Post
┌──────────────────▼───────────────────────────────▼───────────────────┐
│  hoi4.exe  (Hearts of Iron IV 1.19.5.0 Windows x64 PE)              │
└──────────────────────────────────────────────────────────────────────┘
```

### Code-Enforced Guardrails & Safety Nets
- **Anti-blunder macro guardrails**: Alert/red-dot gates (`reddots`, including hard peace-conference blocking), `Standing Orders v1` phase autopilot (`autopilot`), automated `housekeep`, `rebalance_production` with live efficiency smooth-transition protection, `upgrade_template_preset`, and `strategic_health` diagnostics.
- **Battle-plan & crash protection**: Native `CompletePlan` / `COrderNewFrontCommand` (`0xD57D90` connected enemy-area matching), single-arrow or whole-army halt (`hoi4_execute_plan(executing=false)`), per-enemy & per-role front isolation, `hoi4_move_divisions(spread=true)` BFS anti-stacking retreat, zero-division order cleanup (preventing `0xB2E62E` crashes), dual-page W^X injection, and `fake_vtable` cross-heap CRT free protection.

---

## 4. Quick Start

See [INSTALL.md](INSTALL.md) for detailed setup & troubleshooting (in Chinese).

### 1) Requirements
- Windows 10 / 11 x64
- Python 3.11+
- Steam version of Hearts of Iron IV **`1.19.5.0`** (`hoi4.exe`)
- Run the MCP server under the **same Windows integrity level** as the game (no admin required if neither is elevated)

### 2) Install & Check

```powershell
python -m pip install -r requirements.txt

# Set HOI4_PATH if the game is installed outside standard Steam libraries
$env:HOI4_PATH = "D:\SteamLibrary\steamapps\common\Hearts of Iron IV"

# Environment check
python clausewitz.py doctor

# Pure read-only status summary (after loading a save in-game)
python clausewitz.py status
```

### 3) Attach to an MCP Client

- **Compact 5-tool mode (recommended for campaigns)**:
  ```powershell
  claude mcp add hoi4 -- python "D:\path\to\SiliconOKW\clausewitz.py" serve --compact
  ```
- **Full 179-tool mode** (all `hoi4_debug_*` cheat/debug tools are disabled and hidden by default; set `HOI4_MCP_ALLOW_DEBUG=1` for local RE debugging, and `hoi4_debug_eval` additionally requires `HOI4_MCP_ALLOW_EVAL=1`):
  ```powershell
  claude mcp add hoi4 -- python "D:\path\to\SiliconOKW\clausewitz.py" serve
  ```
- More JSON templates are available in [mcp/config/](mcp/config/).

### 4) Optional: Build the Rust Memory Scanner Extension

```powershell
powershell -File native/hoi4_fastmem/build_win.ps1
```

Precompiled `calling/hoi4_fastmem.pyd` is bundled in GitHub Releases; without it, `calling/fastmem.py` automatically falls back to pure Python/numpy.

### 5) Must-Read Before Using

1. **Keep the game window unminimized**: Minimizing HOI4 freezes the simulation clock and makes D3D thread suspend/resume risky; check window status before issuing commands.
2. **Purge empty orders after loading a save**: Run `hoi4_purge_orders` after loading a save and before unpausing to clear leftover 0-division orders (prevents `0xB2E62E` crashes).
3. **Send write commands serially and verify by reading back**: A `-32001` timeout does not necessarily mean the command failed — verify live state with a read-only tool before retrying.
4. **Stop background front micro before reloading or switching saves**: Call `hoi4_clear_front_directive()` first and confirm `frontd` is `idle`.

---

## 5. Repository Layout

| Path | Description |
|---|---|
| `clausewitz.py` | Unified CLI entry point: `serve` (`--compact`), `doctor`, `status`, `brief`, `tools`, `tables`, `shell` |
| `calling/` | Core Win32 memory layer, game object model, PE `1.19.5.0` offsets (`offsets_win.py`), command tables & guardrails |
| `mcp/` | Zero-dependency stdio MCP server (`server.py`) and Windows client config templates |
| `native/` | `hoi4_fastmem` (Rust Win32 parallel scanner) and `hoi4_recalc` (PE offset verifier) |
| `research/` | PE `1.19.5.0` disassembly notes (`WINDOWS_1.19.5.md`), offline RE helpers & regression tests (`research/windows/test_*.py`) |
| `docs/` | Strategy prompt reference (`STRATEGY_PROMPT.md`) and fixed-point / dynamic variable notes |
| `tools/` | Standalone release bundle builder (`build_bundle.py`) |

---

## 6. Offline Regression Tests

Run the full offline test suite and single-source offset check on Windows without launching the game:

```powershell
python tests/run_hermetic.py --with-legacy -q
python research/windows/test_offsets_single_source.py
```

---

## 7. License & Disclaimer

- Released under the [MIT License](LICENSE). Issues for bugs / build-specific offsets and PRs for missing features are warmly welcome.
- **Security Note**: All `hoi4_debug_*` tools are disabled by default (`hoi4_debug_eval` requires both `HOI4_MCP_ALLOW_DEBUG=1` and `HOI4_MCP_ALLOW_EVAL=1`). No `*.pkl` files are tracked in the repository; all offline indexes use pure JSON / JSON.GZ (`HOI4_NO_PICKLE=1` supported).
- **Disclaimer**: This project is intended strictly for **single-player AI automation research and educational purposes**. It does not include any Hearts of Iron IV game binaries, DLC unlockers, or copyrighted game assets, and must **never** be used for multiplayer cheating or any violation of the game's Terms of Service. Because it interacts with live process memory, please back up your saves and use at your own risk.
