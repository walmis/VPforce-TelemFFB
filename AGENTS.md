# TelemFFB Development Guide for AI Coding Agents

## Project Overview
TelemFFB is a Python/PyQt6 desktop application that generates force feedback (FFB) telemetry effects for flight simulator devices. It bridges telemetry data from simulators (DCS, MSFS 2020/2024, IL-2 Sturmovik/Korea, BMS Falcon, X-Plane) to VPforce FFB hardware (Rhino joystick, DIY pedals, collective controls, trim wheel) via direct USB HID communication using `hidapi` and `libusb1`.

**Core concept**: Receive telemetry → Parse into `BaseTelemetryData` → Route through aircraft-specific effect classes (composed from MixIns) → Send HID commands to FFB device.

**License**: GPL v3

**Topic-specific references** (read the matching doc when the task touches that area):
- Adding or restructuring an **aircraft class** → `docs/adding_an_aircraft_class.md`
- Editing **`defaults.xml`** (settings, model overrides, sc_overrides) → `docs/defaults_xml_reference.md`

---

## Architecture: The Big Picture

### Component Hierarchy
```
main.py (orchestrator - 16-phase startup)
├── TelemManager (QObject + threading.Thread) - Routes telemetry to aircraft instances
│   ├── SimListenerManager - Manages sim-specific listeners (DCS, MSFS, IL2, BMS, X-Plane)
│   │   ├── SimDCS    → DcsIpcThread (shared mem IPC) + NetworkThread (UDP fallback port 34380)
│   │   ├── SimMSFS   → SimConnectSock (pysimconnect fork)
│   │   ├── SimIL2    → NetworkThread (UDP port 34385, from `portIL2` setting) + IL2PacketForwarder
│   │   ├── SimBMS    → SharedMemThread + BMSManager
│   │   └── SimXPLANE → NetworkThread (UDP port 34390) + X-Plane plugin
│   └── Aircraft instances (per-sim modules) - Process telemetry per-aircraft
├── MainWindow (PyQt6) - UI, settings dialogs, status indicators
├── FFBRhino / HapticEffect - Direct USB HID device communication (hidapi)
├── IPCNetworkThread (UDP sockets) - Multi-instance coordination
├── SettingsManager - XML config read/write, profile management, offline mode
└── ExceptionTracker - Captures errors, provides reporting API (Qt viewer dialog in ui/dialogs/)
```

### Startup Flow (main.py phases)
1. Qt app init (Fusion style, Segoe UI 10pt)
2. CLI args (`CmdLineArgs.parse()`), master/child determination, mutex check
3. System settings (`utils.SystemSettings`), theme setup, device config
4. Version info, config paths (dev vs production), legacy config migration
5. Logging init (console + file + dedup + ANSI colorization)
6. LogWindow, stdout/stderr redirection via `OutLog`
6.5. ExceptionTracker init
7. Legacy userconfig conversion
8. SettingsManager init (with corruption recovery)
9. Device connection + firmware validation (min v1.0.18)
10. TelemManager start
11. IPC setup + signal connections
12. Child instance auto-launch (`_launch_children`); window display (minimized/tray/normal)
14. Async initialization (VPConf profile push, gain reading)
15. Event loop (`app.exec()`)
16. Cleanup (notify children, stop listeners, reset gains/deadzone)

### Aircraft Effect System (MixIn Architecture)
Aircraft classes are **composed from MixIns** using multiple inheritance. Each MixIn implements one effect category, inherits from `AircraftEffectUtilsBase`, and may override `on_telemetry()` / `on_timeout()` / `on_event()`. The MRO order in `AircraftBase` defines the execution order — one MixIn per file.

- **All generic effect MixIns live in `telemffb/sim/base/`** — one class per file (17: PedalSpringOverride, HelicopterEffects, Weapons, Deadzone, HydraulicLoss, DecelerationEffect, EngineRumble, WindEffect, AdvancedSpring (composes GForce + DynamicSpring), MotionEffects, BuffetingEffect, ElevatorDroop, AoAEffects, DynamicSpring, FFBForces, GForceEffect, AircraftParams). `AircraftBase` (`telemffb/sim/aircraft_base.py`) composes twelve of them, in this MRO order: PedalSpringOverride → HelicopterEffects → Weapons → Deadzone → HydraulicLoss → Deceleration → EngineRumble → Wind → AdvancedSpring → MotionEffects → Buffeting → ElevatorDroop.
- **MSFS/X-Plane MixIns** (`telemffb/sim/msfs_xp/`): FlightControls (non-FBW), FBWFlightControls (AP following, custom axes), HeliControls, SimConnect (event sending), Trimwheel, NosewheelShimmy, SteeringFriction, Turbulence.
- **Aircraft classes** per sim: `aircrafts_dcs.py` (DCS + BMS, inline), `aircrafts_il2.py` (IL-2, inline), `aircrafts_msfs_xp.py` (re-exports one class per file from `msfs_xp/`: `Aircraft`, `JetAircraft`, `PropellerAircraft`, `TurbopropAircraft`, `GliderAircraft`, and the `Helicopter` family).

`AircraftEffectUtilsBase` provides: `effects` (the global `Dispenser`), current/previous `telem_data`, `check_button_press()` / `check_master_button_press()`, change detection with timing (`has_changed()` / `anything_has_changed()`), `apply_settings()` (XML params → attributes), device-type checks (`is_joystick()` / `is_pedals()` / `is_collective()` / `is_trimwheel()`), sim checks (`_sim_is_msfs()` etc.), `step_value_over_time()` (per-frame interpolation), and the three hooks.

**Class resolution**: `TelemManager` first looks up the aircraft name in `defaults.xml`; if not found (MSFS/X-Plane only) it falls back to SimConnect category + engine type:

| SimConnect data | Class |
|---|---|
| `Helicopter` | `Helicopter` |
| `Jet` category, or `Airplane` with engine type 1 | `JetAircraft` |
| `Airplane` engine type 0 (piston) | `PropellerAircraft` |
| `Airplane` engine type 5 | `TurbopropAircraft` |
| `Airplane` engine type 2 (none) | `GliderAircraft` |
| `Airplane` engine type 3 (helo) | `Helicopter` |

Full walkthrough of creating a new class (module placement, sc_overrides, registration, tests): `docs/adding_an_aircraft_class.md`.

### Global State
**Never use the `global` keyword.** All application-wide state lives in `telemffb.globals`:
```python
import telemffb.globals as G
```
Key attributes (the full list, annotation-only, is in the file — they have no runtime value until `main.py` startup phases set them; tests use `monkeypatch.setattr(G, ..., raising=False)`): `G.device_type` (`"joystick"` / `"pedals"` / `"collective"` / `"trimwheel"`), `G.master_instance` / `G.child_instance`, `G.effects` (global `HapticEffect` dispenser), `G.telem_manager`, `G.sim_listeners`, `G.main_window`, `G.settings_mgr`, `G.system_settings`, `G.ipc_instance`, `G.log_window`, `G.exception_tracker`, `G.device_info` / `G.device_devpath` / `G.device_usbpid` / `G.device_firmware_version` / `G.device_connection_status`, `G.userconfig_path` / `G.defaults_path` / `G.userconfig_rootpath`, `G.args`, `G.launched_instances`, `G.instance_dev_dict`, `G.active_buttons` / `G.master_buttons` / `G.child_buttons`, `G.button_states` (pressed buttons per device key, every instance) / `G.button_devices` (generic controller reader, master only), `G.startup_configurator_gains` / `G.vpconf_configurator_gains` / `G.current_configurator_gains`, `G.gain_override_dialog`, `G.useDarkMode`, `G.dev_build` / `G.release_version` / `G.is_exe`, `G.force_reload_aircraft_trigger`, `G.il2_ffb_device_ordinal`, `G.vpconf_init_pending`, `G.current_vpconf_profile`, `G.app_state` (the app-state model widgets subscribe to; see `telemffb/state/app_state.py`), `G.effect_levels` (the `EffectLevelsController`: per-role effect levels and the runtime mute; see `telemffb/state/effect_levels_controller.py`).

### Configuration System (XML-based)
Two parallel XML files:
- `defaults.xml` — shipped defaults (full schema and 6-layer resolution hierarchy: `docs/defaults_xml_reference.md`)
- `userconfig_v3.xml` — user overrides (in `%LOCALAPPDATA%\VPForce-TelemFFB\`)

`telemffb/xmlutils.py` is a **legacy facade** over the `telemffb/xml/` package — `XmlStore` (I/O, parsing, tree management, file locking), `ConfigResolver` (reads), `ConfigWriter` (writes); all read/write operations go through that triple. The module-level names (`auto_user_root` & co) are **one-way sync targets** (store → globals): reading them still works, but assigning to them changes no behavior — in tests, inject fixture trees via `XmlStore`.

Locking: per-file OS-level `FileLock` (`telemffb/namedmutex.py`) — shared for reads, exclusive for writes, and writes go through temp-file + atomic replace, so a crash mid-write never leaves a half-written file. `update_roots()` re-parses both files; the parsed trees persist until the next call (a recreated store — device-scope switch — adopts the previous trees), so **call it after any programmatic change**. `try_parse()` is lock-aware: it holds the shared lock only while reading bytes, retries on `ParseError`, and returns `None` on lock timeout instead of blocking (safe from worker threads). The facade itself is main-thread-only in practice (its singleton is not thread-safe).

Config hierarchy: SIM → CLASS → MODEL → PROFILE (profile is an optional overlay). `SettingsManager` wraps XML ops with state tracking, offline mode support, and PyQt signals.

### Telemetry Flow
1. Sim-specific listener receives raw data (DCS shared mem/UDP, MSFS SimConnect, IL-2 UDP, BMS shared mem, X-Plane UDP via plugin)
2. Data normalized to semicolon-delimited string: `KEY1=val1~val2;KEY2=val3;...` (tilde = array)
3. `TelemManager.submit_frame(data)` queues on a condition variable; `run()` parses into `BaseTelemetryData`, calculates frame timing, merges IPC telemetry (master)
4. Aircraft resolved by name + source (see resolution table); new aircraft creates a new instance
5. `aircraft.on_telemetry(telem_data)` runs the MixIn chain; effects update on the device via HID
6. TelemetryTap captures the frame for analysis; `telemetryReceived` signal emitted for the UI

**Timeout & sim exit detection**: per-frame timeout from `telemTimeout` (default 200 ms) → `on_timeout()` fires once, periodic effects stop. After a 5 s grace, `_check_sim_process()` polls the OS process list every 5 s; if gone → `notify_sim_exited()`, clears aircraft, restarts listeners.

### Multi-Instance Architecture
- **Master** auto-launches **child** instances (one per additional device); children handle their own device and send button/telemetry data to the master
- IPC over UDP sockets on localhost (**not** ZMQ): master binds a random port, children connect via `--masterport`; keepalive 1 s interval, 3 missed → exit; message types: `Keepalive:<json>` (the master's keepalive repeats the effect mute and levels state, so a dropped `MUTE:` / `LEVELS:` heals within a second), `Child Keepalive:<dev>:<status>`, `MUTE:<json>`, `LEVELS:<role>:<json>`, `telem:<json>`, `effects:<json>`, `MASTER INSTANCE QUIT`, `RESTART SIMS`, `SHOW WINDOW`, `TOGGLE OFFLINE:`, `LOADCONFIG:`, `MASTER_BUTTONS:`, `BUTTONS:`, `BTNROLE:<json>` (a child's buttons under the key it stores them by), `BTNDEV:<key>:<json>` (master relays one device's pressed buttons)
- Win32 named mutex (`namedmutex.py`) prevents duplicate masters unless `G.allow_multi_instance`; master auto-assigns `devpath_*` settings by product string or VID:PID

---

## Key Developer Workflows

### Building the Application
1. **Development mode**: `python main.py`
2. **Resource compilation**: `makeresources.bat` (generates `resources.py` from `resources.qrc`)
3. **Production build**: PyInstaller with `VPforce-TelemFFB.spec` (bundles X-Plane plugin, hidapi.dll, simconnect.dll, export scripts, defaults.xml, config.ini; aggressively trims Qt modules) → `dist/VPforce-TelemFFB/`

### Running Tests
```bash
pytest -n auto                  # Run all tests in parallel (pytest-xdist, one worker per CPU core)
pytest tests/test_*.py -n auto  # A subset, still parallel
pytest --cov=telemffb -n auto   # Coverage, still parallel (pytest-cov merges the workers' data)
```
- **Always run the full suite with `-n auto`** (pytest-xdist): ~100 s serial → ~20 s on a 32-core machine, identical results. Never run the full suite serial.
- Dev environment: `pip install -r requirements-dev.txt` (pulls in the runtime `requirements.txt` plus `pytest`, `pytest-cov`, `pytest-xdist`).
- Test framework in `tests/framework/`: `MockFFBDevice` (`connected` / `set_connected()` for higher-level tests), `MockInputData`, `MockConditionEffect`, `MockHapticEffect`, `MockEffectDispenser`, `MockSimConnect`, `MockDampener`, `MockSpringCondition`, `BaseTelemetryEffectTestCase` (base class with full setup/teardown)
- `conftest.py` — autouse fixture resets `G.effects` and `G.master_buttons`
- Markers: `unit`, `integration`, `msfs`, `xplane`, `joystick`, `pedals`, `collective`, `helicopter`, `slow`
- Warnings treated as errors (except DeprecationWarning)
- The `xmlutils` module globals are one-way (store → globals): to inject a fixture tree in tests, use `XmlStore` — setting `xu.auto_user_root` alone no longer affects reads/writes
- `HapticEffect.device` is a **class attribute** — tests that construct devices must save/restore it
- `telemffb.hw.hid` is a `MagicMock` in `sys.modules` — install yours with `sys.modules.setdefault('telemffb.hw.hid', MagicMock())` and patch the module **as `ffb_rhino` sees it** (`ffb_rhino_module.hid`), never via a fresh `import telemffb.hw.hid` (a sibling test may have swapped the `sys.modules` entry, so a fresh import can bind a different mock)
- `main.py` is **Windows-only** (`MainWindow` → `SimTelemListener` → `IL2Manager` imports `pygetwindow`, which raises on import off Windows) — tests that need it must guard with `skipif` or use static source checks. (`winreg` itself is imported lazily in the functions that use it, so it never blocks a module import.)

---

## Coding Guidelines

### Globals
All application state lives in `telemffb.globals` (imported as `G`). Never use the `global` keyword, and never use globals as default arguments — they are evaluated once at function definition time, not at call time:

```python
# Don't do this
def foo(val=G.some_setting): ...

# Do this instead
def foo(val=None):
    if val is None:
        val = G.some_setting
```

### Structure
One class per file. Large classes belong in their own module under `telemffb/sim/base/` or `telemffb/sim/msfs_xp/`. Prefix private members with `_` to signal they're internal to the class (`self._my_var`) — cross-module code only uses the public API.

**Keep the filesystem structure logical — organize by domain, not by kind.** The `telemffb/` root holds only true application-level modules (entry-point plumbing, global state, facades, cross-cutting services); everything else lives in the subpackage of its domain:

| Subpackage | Domain |
|---|---|
| `telemffb/ui/` | All Qt code — `generated/` (pyuic output, never hand-edited), `dialogs/`, `panels/`, `widgets/` |
| `telemffb/sim/` | Aircraft effects — `base/` MixIns, `msfs_xp/` classes, per-sim aircraft modules |
| `telemffb/telem/` | Telemetry routing + per-sim listeners |
| `telemffb/tap/` | DirectInput telemetry tap (config parsing, sim discovery/install, reconcile) |
| `telemffb/preview/` | Effect preview (spec catalog + runner, settings-window controller) |
| `telemffb/plot/` | Telemetry plot process (datagram protocol, feed from the telemetry thread, launcher, the plot process's entry) |
| `telemffb/hw/` | USB HID / FFB hardware |
| `telemffb/utils/` | Utilities (star-import façade over category modules) |
| `telemffb/xml/` | XML I/O internals behind the `xmlutils` façade |
| `telemffb/state/` | App-state model (`AppState`) widgets subscribe to, as opposed to `app_events`'s fire-and-forget pub/sub |

Rules when adding or moving code:
- A new module goes into the subpackage of its domain — never a new module at the `telemffb/` root. If no subpackage fits, create one instead of adding another root module.
- Subpackage `__init__.py` files are **docstring-only** (no imports, no re-exports) — imports stay explicit and lazy, which avoids order-dependent import cycles.
- Imports: files in `ui/`, `tap/`, `preview/` use absolute imports (`from telemffb.ui.dialogs.X import X`); `utils/` and `xml/` keep their one-level sibling relatives.
- When a subpackage outgrows one domain (≈10+ modules of a second concern), split it into sub-subpackages rather than letting it sprawl.

### MixIns
Aircraft effects are built from MixIns that inherit from `AircraftEffectUtilsBase`. When overriding hooks, always chain up:

```python
@override
def on_telemetry(self, telem_data):
    super().on_telemetry(telem_data)
    # your logic here
```

Do the same for `on_timeout()` and `on_event()`.

### Performance
Telemetry runs at 60–120 Hz. Keep `on_telemetry()` lean: no heavy math, no I/O, no allocations you can avoid. Precompute what you can outside the hot path.

### Error Handling
In the telemetry hot path, never let an exception propagate — it kills the processing loop. Catch broadly, call `logging.exception()`, and keep going. In UI/threaded code, you can be more specific. In the device layer, failures surface as explicit exceptions and liveness checks rather than asserts.

### Threading & GUI
`TelemManager` runs in its own thread. Never touch Qt widgets from background threads — route everything through `utils.schedule_on_main_thread(lambda: ...)`, or use PyQt signals.

### Effects & HID Values
**Work exclusively in normalized units when touching effect values.** The application-level FFB pipeline computes, stores, and passes values as floats in normalized ranges; the Rhino firmware's fixed-point units (magnitude/saturation **0..4096**, coefficient/offset **−4096..4096**) are the *device* boundary only. Do **not** write, store, or return device-unit values anywhere in application code (MixIns, aircraft classes, effect helpers) — compute in normalized space and let the setters do the one and only ×4096 conversion.

Normalized ranges by quantity:
- `magnitude`, `saturation` — **0.0..1.0** (0 = none, 1.0 = full scale)
- `coefficient`, `offset` — **−1.0..1.0** (signed, 0 = neutral)

The type-sniffing setters perform the conversion at the final boundary:

- `FFBReport_SetCondition.set_coefficient()` / `.set_offset()` / `.set_saturation()` — a `float` argument is scaled by 4096 (rounded, clamped) internally; an `int` is passed through as device units.
- `HapticEffect._conditional_effect` (damper/inertia/friction) and `HapticEffect.detent` — same sniffing via the `_to_device_units()` helper.
- `cpOffset` is a raw `c_int16` field with **no** sniffing — a raw write needs explicit conversion (`to_device_units()` from `telemffb.utils.conversions`). Prefer `spring.set_offset(value)` over a raw `cpOffset =` assignment.

**Never** pre-scale a value before calling a setter: passing a device-unit float (e.g. `2048.0`) to `set_offset()` would be scaled again and clamped to 4096. If a value is already in device units, pass it as an `int`. When in doubt, pass a normalized `float` — it is the convention, and the setters accept it.

`G.effects` is a `Dispenser` — accessing `G.effects["name"]` lazily creates the effect on first use, then returns the cached instance. Effect names must be unique within an aircraft instance.

**Effect levels.** Every send from `HapticEffect` to a device handle passes through its `_send_periodic` / `_send_constant` / `_send_condition` / `_send_envelope` methods, which apply the TelemFFB effect levels and mute (`telemffb/hw/effect_levels.py`: Master times the effect type's level, 0 while muted) and remember the unscaled request so `HapticEffect.reapply_levels()` can re-send it after a change. Application code never applies the levels itself and never calls a handle's setters directly: a send that bypasses these methods is neither scaled nor muted. The UI and IPC change levels only through `G.effect_levels`.

When you create a new effect, register its name in the effects translator: `effect_dict` in `telemffb/utils/misc.py` (`EffectTranslator.effect_dict`, available as `telemffb.utils.EffectTranslator.effect_dict`). Each entry maps an effect-name pattern (regex supported, e.g. `"blade_slap.*"`) to `["Human Readable Name", "intensity_setting_name"]`. The translator supplies the readable name shown in the effects panel, and the setting-name half is how the UI links an active effect to its slider (green highlight and live % force display). An unregistered effect still works but appears under its raw internal name with no slider linkage.

A number slider that shows a live value published by aircraft code (a telemetry key holding a fraction 0..1) is registered beside it in `LiveValueTranslator` (`telemffb/utils/misc.py`): `readout_dict` for a live force readout that also sets the handle color, `text_dict` for the value as text only. Each maps the setting name to the telemetry key.

### Device Input Access
`HapticEffect.device` is a **class attribute** holding the connected `FFBRhino` (or `None` when unplugged). In the telemetry hot path, never dereference it raw — a hot-unplug mid-frame raises `AttributeError` and kills the processing loop. Use the shared helpers on `AircraftEffectUtilsBase`:

- `self._device_feeding()` — `True` only when the device is connected **and** delivering HID input. Use as the per-frame guard before any device access (axis reads, axis-override sends). Re-checked every frame so a hot-unplug releases sim axis overrides and a reconnect reclaims them.
- `self._get_device_axes()` / `_get_device_raw_axes()` / `_get_device_CP_XY()` / `_get_device_forces()` — return `(0.0, 0.0)` when the device or its input report is absent. `_get_device_raw_axes()` returns `rawAxisXY()` when the firmware axis override is active, else `axisXY()`.
- `self._get_device_report()` — the raw `FFBReport_Input` or `None`; `check_button_press()` already uses it.

When you need the full input report (buttons, `CP_XY`, `CP_scaled_axisXY`), guard with `self._device_feeding()` first, then `HapticEffect.device.get_input()` — the guard makes the subsequent dereference safe. Do **not** use `assert HapticEffect.device is not None` in production paths (asserts are stripped under `python -O` and a failed assert kills the telemetry thread).

Non-hot-path code (UI, startup, IPC handlers) may check `HapticEffect.device is None` directly.

### Button Bindings
A button setting is either a bare int (button n on the device in this instance's slot) or a qualified id string `<key>:<n>` naming one physical device by identity (`VVVV:PPPP` with an optional `#suffix`; see `telemffb/hw/button_refs.py`). Always test a binding with `self.check_button_press(value, check_master, report=None)`, which resolves both forms (qualified ids through `G.button_states`); never compare a setting value numerically or test it against `getPressedButtons()` yourself.

### Telemetry Data
Raw telemetry arrives as semicolon-delimited key-value pairs, with tilde-separated arrays: `KEY1=val1~val2;KEY2=val3;...`. `TelemManager` parses this into `BaseTelemetryData` — a dict-backed container that also supports dot-access (`telem_data.AoA`). All known fields are type-annotated on the class for IDE autocomplete; values default to `None` when absent. Access safely with `telem_data.get("key", default)` or dot-access with a `None` check.

### Style
Follow PEP 8. Write docstrings in reStructuredText format. Use type hints where they help readability. Prefer `typing.Optional` and `typing.Literal["joystick", "pedals", "collective", "trimwheel"]` for device types.

Imports go at the top of the file, just after any module comments and docstrings, and before module globals and constants, grouped in the standard order:

1. Standard library imports
2. Third-party imports
3. Local application imports

This rule may only be broken to avoid circular imports — and even then, the circular dependency should be fixed upstream rather than worked around.

---

## Key Files to Understand

| File | Purpose |
|------|---------|
| `main.py` | 16-phase application bootstrap |
| `telemffb/globals.py` | Single source of truth for app state |
| `telemffb/hw/ffb_rhino.py` | USB HID protocol, effect definitions, ctypes structs |
| `telemffb/hw/ffb_sdl.py` | **DEPRECATED** SDL haptic backend (kept for posterity) |
| `telemffb/xmlutils.py` | Legacy facade over `telemffb/xml/` (module-global API, one-way sync) |
| `telemffb/xml/` (`store.py`, `read.py`, `write.py`, `merge.py`) | XML I/O, per-file locking, parsing, settings resolution |
| `telemffb/utils/` | Utility package — star-import façade (`__init__.py`), flat modules: `_math` (math/scaling/filters), `filesystem` (paths/zip/process), `device` (roles/identity/USB), `settings` (`SystemSettings`/registry/legacy migration), `_logging` (ANSI/OutLog/early-log/DedupHandler/LoggingFilter), `network` (HTTP/support bundle/version check), `integration` (IL-2/DCS/X-Plane/VPconf), `misc` (Dispenser, `EffectTranslator.effect_dict`, `LiveValueTranslator`, threads, Teleplot); plus own-path modules `Vector`, `SharedMemReader`, `TransformExpr`, `TurbulenceModulator`, `AxisJitter`, `conversions`, `msfs_panel_install` (MSFS panel installer), `winpaths` (Windows shell-folder paths). `_math`/`_logging` are underscored (old monolith star-exported stdlib names of the same shape). |
| `telemffb/telem/TelemManager.py` | Telemetry routing, aircraft instantiation, sim exit detection |
| `telemffb/telem/SimTelemListener.py` | SimListenerManager + per-sim listener classes |
| `telemffb/sim/aircraft_base.py` | MixIn composition + base aircraft behavior |
| `telemffb/sim/BaseTelemetryData.py` | Dict-backed telemetry container with typed attribute hints |
| `telemffb/sim/base/AircraftEffectUtilsBase.py` | Base utilities all MixIns inherit from |
| `telemffb/sim/aircrafts_dcs.py` | DCS aircraft class + DCS command injection |
| `telemffb/sim/aircrafts_il2.py` | IL-2 aircraft class + damage/buffet effects |
| `telemffb/sim/aircrafts_msfs_xp.py` | Module exports for MSFS/XP aircraft |
| `telemffb/sim/msfs_xp/Aircraft.py` | Base MSFS/XP aircraft class |
| `telemffb/sim/msfs_xp/MsfsXpFBWFlightControlsMixIn.py` | FBW control forces + AP following |
| `telemffb/sim/msfs_xp/MsfsXpFlightControlsMixIn.py` | Non-FBW stick forces |
| `telemffb/SettingsManager.py` | XML config manager, profiles, offline mode |
| `telemffb/IPCNetworkThread.py` | UDP IPC between master/child instances |
| `telemffb/MainWindow.py` | Main PyQt6 window (stays at root); hosts the settings UI and status indicators |
| `telemffb/ui/` | All Qt code: `generated/` (pyuic output — never hand-edit; regenerate with the `SM/` scripts), `dialogs/` (19 dialogs), `panels/` (4), `widgets/` (`SettingsLayout`, `LogWindow`, `LogTailWindow`, `FrameTimeWidget`, `custom_widgets`) |
| `telemffb/tap/` | DirectInput telemetry tap: `tap_config` (read/amend `dinput8.ini`), `tap_install` (sim discovery/install), `tap_reconcile` (keep the ini in step with the configured devices) |
| `telemffb/preview/` | Effect preview: `engine` (spec catalog + runner) and `controller` (settings-window integration) |
| `telemffb/plot/` | Telemetry plot process: `protocol` (JSON datagrams), `feed` (per-frame send from the telemetry thread), `process` (launch this program with `--plot-window`, keepalive, show/stop), `app` (the plot process's entry: feed listener thread, `TelemetryPlotWindow`). Plotting never runs on the TelemFFB main thread. |
| `telemffb/ExceptionTracker.py` | Error capture, logging handler, reporting API (Qt viewer dialog: `ui/dialogs/ExceptionViewerDialog.py`) |
| `telemffb/namedmutex.py` | Win32 named mutex (ctypes) |
| `telemffb/CmdLineArgs.py` | CLI argument parser |
| `styles.py` | Light/dark mode QSS stylesheets |

Line counts are large (`xmlutils.py` ~950, `ffb_rhino.py` ~1800) — search within them rather than reading top to bottom. The `telemffb/utils/` modules are all ≤ ~1150 lines each.

---

## When Making Changes

1. **Adding new effects**: Create a MixIn in `telemffb/sim/base/` (generic) or `telemffb/sim/msfs_xp/` (sim-specific). Inherit from `AircraftEffectUtilsBase`. Add to `AircraftBase`'s MRO or the aircraft subclass. Use `@override`. Call `super()` in each hook. Register the effect name in `effect_dict` (`telemffb/utils/misc.py`).
2. **New aircraft type**: Follow `docs/adding_an_aircraft_class.md` — one class per file under `msfs_xp/` (MSFS/X-Plane) or inline in the DCS/IL-2 module; register in `defaults.xml`; MSFS/X-Plane-only: telemetry remapping via `<sc_overrides>`.
3. **UI changes**: Qt code lives in `telemffb/ui/` — new files go into `dialogs/`, `panels/`, or `widgets/` (never the package root); `MainWindow.py` itself stays at root. `ui/generated/` is pyuic output — never hand-edit it, regenerate from the `.ui` sources with the `SM/` scripts. Use existing QSS from `styles.py`, Fusion style conventions. All GUI updates from non-main threads via `utils.schedule_on_main_thread()`.
4. **Config changes**: See `docs/defaults_xml_reference.md`. Update `defaults.xml` (new default values) and ensure the read path in `telemffb/xml/` handles the new keys. New enum settings go into `SettingsManager`'s class-level dicts. Writes go through the store's locked write path, then `update_roots()`.
5. **Testing new features**: Add tests to `tests/`. Use `BaseTelemetryEffectTestCase` from `tests/framework/base.py`. Mark with the appropriate pytest markers. Run `pytest` before committing.
6. **New telemetry fields**: Add a typed attribute + docstring (sims, source, units) to `BaseTelemetryData`; populate in the sim-specific listener/parser.

**Effect lifecycle pattern**:
```python
effect = self.effects.get("effect_name")  # Get from global dispenser
if not effect:
    effect = HapticEffect(effect_type=EFFECT_SINE)
    effect.start()  # Allocates on device
    self.effects.set("effect_name", effect)

effect.magnitude = calculate_magnitude(telem_data)
effect.start()  # Sends to device (updates + restarts)

# On timeout/cleanup:
effect.stop()  # Frees device resource
```

---

## Dependencies & External Integrations

**Runtime** (`requirements.txt`): `pyqt6==6.12.1`, `pysimconnect` (custom fork at github.com/walmis/pysimconnect — rolling `master.zip`), `libusb1`, `numpy==2.3.0`, `akima`, `pyqtgraph==0.14.0` (the Monitor plot window; it imports QtOpenGL and QtOpenGLWidgets unconditionally, so the spec no longer excludes them, and the spec excludes `scipy`, which pyqtgraph only imports under guards), `psutil`, `stransi`, `pygetwindow`, `configobj`.
**Development/Testing** (`requirements-dev.txt`, which pulls in the runtime `requirements.txt` via `-r`): `pytest`, `pytest-cov`, `pytest-xdist` (for the `-n auto` parallel runs) — strict markers and warnings-as-errors configured in `pytest.ini`.
**Bundled binaries**: `dll/hidapi.dll`, `simconnect/simconnect.dll`, `xplane-plugin/` (auto-installed).

---

## Common Pitfalls

1. **Don't use global variables as default args** — see Coding Guidelines → Globals
2. **Never write the XML config files directly** — the multi-instance setup is protected by the per-file locks and atomic replace inside `XmlStore`; route writes through the store, then refresh the in-memory trees with `update_roots()` (they persist until called)
3. **Every new effect name must be registered in the effects translator** (`effect_dict` in `telemffb/utils/misc.py`) — see Coding Guidelines → Effects & HID Values
4. **Always check `G.master_instance` vs `G.child_instance`** when implementing features that differ per instance type
5. **FFBRhino device communication is USB-latency sensitive** — batch HID updates when possible
6. **GUI updates from worker threads** — use `utils.schedule_on_main_thread()` or Qt signals
7. **MixIn `super()` chain** — always call `super().on_telemetry()`, `super().on_timeout()`, `super().on_event()`
8. **Telemetry data is dict-like** — use `telem_data.get('key', default)` for safe access, or dot-access for known fields
9. **Per-frame performance matters** — telemetry runs at 60–120 Hz; no per-frame log lines, no exceptions escaping `on_telemetry()`
10. **IPC is UDP, not TCP** — messages may be dropped; don't assume delivery ordering
11. **`ffb_sdl.py` is deprecated** — do not use, kept for historical reference only
12. **Never `assert` on runtime state in production paths** (device liveness included) — asserts are stripped under `python -O` and would silently kill the calling thread; use explicit checks instead
13. **Never dereference `HapticEffect.device` raw in the telemetry hot path** — a hot-unplug mid-frame raises `AttributeError` and kills the processing loop. Guard with `self._device_feeding()` first, or use the `_get_device_*()` helpers which return safe defaults. See Coding Guidelines → Device Input Access
14. **Never store or pass device-unit (0..4096 / −4096..4096) effect values in application code** — work in normalized units (magnitude/saturation `0.0..1.0`, coefficient/offset `−1.0..1.0`) and let the type-sniffing setters perform the single ×4096 conversion at the device boundary. Pre-scaling a `float` before a setter double-scales it and clamps to 4096. See Coding Guidelines → Effects & HID Values

---

## Git Workflow

- Keep `main` clean and working. Develop features on short-lived branches:
  ```
  git checkout -b feature/descriptive-name
  ```
- Commit frequently with descriptive messages. Run `pytest` before committing.
- When ready, push the branch and open a pull request into `main`. Keep PRs small and focused on one concern.
- Never force-push to `main`. Avoid `--no-verify` or `--no-gpg-sign`.

### Commit Message Format

Use [Conventional Commits](https://www.conventionalcommits.org/) with a scope:

```
type(scope): subject

Body paragraph(s) explaining what changed and why. Reference specific files,
parameters, or telemetry variables. Note caveats, TODOs, or known limitations.
```

**Types**: `feat`, `fix`, `refactor`, `docs`, `test`, `chore`

**Scopes**: module or component name, e.g. `msfs-xp`, `flight-controls`, `conversions`, `telem`, `hw`, `ui`, `xml`

**Examples**:
- `refactor(msfs-xp): extract turbulence effect into TurbulenceMixIn` — body lists moved params, methods, and notes "no behaviour change"
- `docs(flight-controls): add physics audit TODOs to MsfsXpFlightControlsMixIn` — body lists affected methods with specific caveats
- `fix(conversions): add TODO for incorrect vsound constant and add rho0 alias` — body states impact (~27% gain error), rationale for leaving as-is, and secondary changes

---

## Questions to Ask When Reviewing Code

- Does this need access to global state? Use `telemffb.globals as G`
- Is this effect device-type specific? Check `G.device_type` / `self.is_joystick()` etc.
- Could this run in a child instance? Check `G.master_instance` / `G.child_instance`
- Will this be called per-frame? Consider performance (60–120 Hz telemetry rate)
- Does this modify XML? Route writes through the store's locked write path (never raw file I/O), then call `update_roots()`. Note the `xmlutils` facade is main-thread-only in practice
- Is this sim-specific behavior? Keep it in sim-specific modules, not base classes
- Does this touch the GUI from a background thread? Use `schedule_on_main_thread()` or signals
- Are all `super()` calls present in the MixIn chain?
- Is the effect name unique within the aircraft instance, and registered in `effect_dict`?
- Do private (`_`-prefixed) members stay private to their class?
- Does this touch `HapticEffect.device` in the hot path? Guard with `self._device_feeding()` or use the `_get_device_*()` helpers — never a raw dereference or `assert`
