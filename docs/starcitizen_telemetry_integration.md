# Star Citizen Telemetry: Format and TelemFFB Integration Plan

**Status:** Design document — nothing here is implemented yet
**Audience:** TelemFFB developers
**Sources:** [CitizenFFB](https://github.com/CitizenFFB/CitizenFFB) (community reference implementation, MIT),
[RSI SDK 5.0.4 Telemetry API docs](https://developers.robertsspaceindustries.com/sc/sdk/5.0.0/telemetry/) (the only published release)

---

## 1. What this document is

Star Citizen is the first supported sim with an **official, built-in telemetry API** — no
shared-memory scraping, no third-party game mod, no SimConnect. The game client hosts a
**gRPC server** on `127.0.0.1:2942` that streams game state as **Protocol Buffers** frames,
including a dedicated `force_feedback` section with per-axis resistance/damping values the
*game itself computes*.

That is a different transport and a different data model from everything TelemFFB has today
(UDP, shared memory, SimConnect), so the integration is a new listener + transport module
rather than a variant of an existing one. This document covers:

1. the telemetry service and its wire format (§2–§3),
2. how the CitizenFFB project maps the data to force feedback (§4),
3. the concrete integration plan against TelemFFB's architecture (§5),
4. open decisions (§6) and sources/licensing (§7).

The protobuf schema below is the **read-only subset** CitizenFFB maintains of the RSI
SDK `sc-5.0.4` schema — it covers everything an FFB bridge needs. Field numbers are taken
from CitizenFFB's `flight.proto`; the RSI docs confirm the message structure (Frame,
Feedback, Axes, Vehicle, …) but not the numbers — the full SDK proto is the authoritative
source and must be checked when generating stubs. Where the full SDK carries more fields
than the subset, that is noted.

---

## 2. The telemetry service (transport)

### 2.1 Enabling it

The service is **off by default**. In game: **Options → Comms, FOIP, VR & Head Tracking**:

| Setting | Effect |
|---|---|
| Local Services Access | `Local Only` accepts connections from this computer only |
| Game Telemetry | Turns the service on; it listens on `127.0.0.1:2942` at once |
| Game Telemetry Actions | Lets apps trigger game actions (off by default) — see §5.6 |
| Game Telemetry Debug Info | Adds debug statistics to each frame (off by default) |
| Game Telemetry Passphrase | The secret every call must send |

The same settings exist as `user.cfg` lines in the game folder (e.g.
`StarCitizen\LIVE\user.cfg`):

```
server.game.telemetry.enabled = 1
server.game.telemetry.passphrase = MySecret123
server.game.telemetry.stream.interval.ms = 50
server.game.telemetry.debug.displayinfo = 1
server.game.telemetry.trigger.actions.enabled = 1
```

`stream.interval.ms` controls the frame rate: **default 50 ms = 20 Hz**. Several
applications may be connected at the same time — CitizenFFB and TelemFFB can coexist.

The connection is **not encrypted**; RSI's guidance is local-only unless the network is
trusted. TelemFFB should connect to `127.0.0.1` only and offer no remote-host setting.

### 2.2 Authentication

Every call must send the passphrase in a gRPC metadata entry — `Bearer` is case-sensitive:

```
authorization: Bearer <passphrase>
```

The passphrase is up to 128 printable ASCII characters. Status codes to handle:

| Status code | Cause | TelemFFB behavior |
|---|---|---|
| `UNAUTHENTICATED` | Passphrase missing/wrong, or the player regenerated it | Stop retrying with the old value; surface a re-prompt |
| `RESOURCE_EXHAUSTED` | A burst of wrong passphrases; every call fails up to 1 s | Back off before retrying |
| `UNAVAILABLE` | The game has no passphrase yet | Not an error to retry immediately |

When the player regenerates the passphrase, the game **closes open streams** with
`UNAUTHENTICATED`; a retry with the old value fails. The client must re-prompt, like
CitizenFFB does ("Restart after a disconnect or passphrase change").

### 2.3 Methods

| RPC | Purpose |
|---|---|
| `GameTelemetryService.TelemetryStream(Request) → stream Frame` | Server-streaming frames, default 20 Hz, for as long as the connection is open |
| `ListTriggerableActions` | Game actions the app may trigger (gear, VTOL, assists, …) — optional phase 2, §5.6 |
| `TriggerGameAction` | Triggers one action by name — same actions the player triggers with a key; heavily rate limited |

### 2.4 Versioning

The API is defined with Protocol Buffers and **published per game release** (SDK 5.0.4 is
the only published release; RSI warns there is no backward-compatibility guarantee between
game releases). The integration must therefore treat the proto files as **versioned build
inputs**: regenerate Python stubs when a new SDK release ships, and keep the generated
module out of hand edits.

---

## 3. Frame format (protobuf)

Package `sc.game.telemetry.v1`. A frame carries only the sections that apply to the
player's situation; the richest data comes from the pilot seat of a ship.

### 3.1 Frame sections (full SDK)

| Section | Filled when | Contents (FFB-relevant parts in bold) |
|---|---|---|
| `header` | Always | **Sequence number** and game time |
| `game` | Always, also in menus | Session state, pause, game mode, debug stats |
| `actor` | A local player exists | Vitals, locomotion, seat, crew role, location, contract |
| `vehicle` | Seated at a vehicle's controls | **Identity, health, shields, power, quantum drive, flight state, flight instruments** |
| `weapons` | Weapon controls available | Active weapon group, weapon states |
| `turret` | Operating a manned turret | Turret settings |
| `events` | Something happened since last frame | Spawn, seat enter/leave, downed, death, respawn |
| `force_feedback` | — | **Per-axis resistance, weapon recoil, stick shaker** |

Frame semantics that matter to a listener:

- `header.sequence` increases by one per frame. If it stops increasing while the connection
  is open, **the stream is frozen**.
- A frame **without `actor`** means there is no player yet (e.g. main menu) — *not* that
  the connection is lost.
- RSI's docs page currently marks `force_feedback` as "Not filled yet". CitizenFFB v0.2.x
  is built around it and reports working live reception in flight (README/user guide), so
  the docs note is stale or lagging. **Verify against a live game early in implementation**;
  the proto is authoritative, the docs page may lag.

### 3.2 The FFB-relevant subset

This is CitizenFFB's read-only subset of `sc-5.0.4` (`flight.proto`, MIT project, schema
terms in §7):

```proto
syntax = "proto3";
package sc.game.telemetry.v1;

service GameTelemetryService {
  rpc TelemetryStream(Request) returns (stream Frame);
}
message Request {}

message Frame {
  Header   header         = 1;
  Vehicle  vehicle        = 3;
  Feedback force_feedback = 7;
}

message Header { uint64 sequence = 1; }

message Feedback {
  Axes  angular      = 2;
  float gunfire      = 4;
  float stick_shaker = 5;
}
message Axes { Axis x = 1; Axis y = 2; Axis z = 3; }
message Axis { float resistance = 1; float damping = 2; }

message Vehicle { Ship state = 2; }   // the subset names the field "state"; the full SDK calls it ship
message Ship {
  string  name         = 1;
  string  class_name   = 2;
  int32   type         = 4;
  Controls flight      = 8;
  Power   power        = 9;
  Shields shields      = 10;
  optional float health = 11;
  Quantum quantum_travel = 13;
}
message Controls { Configuration state = 1; Instruments instruments = 3; }
message Configuration { bool is_landed = 1; int32 gear = 2; int32 vtol = 3; }
message Instruments {
  float speed                    = 1;
  Gauge g_meter                  = 4;
  Boost boost                    = 5;
  float vertical_speed_indicator = 8;
  float atmospheric_density      = 9;
}
message Gauge { float current = 1; }
message Boost { bool engaged = 1; float output = 2; }
message Power { bool engines = 2; bool shield_generators = 8; bool shield_emitters = 9; }
message Shields { float level = 1; repeated float faces = 2; }
message Quantum { int32 state = 1; float spool_ratio = 2; }
```

Field semantics (verified against CitizenFFB's use):

| Field | Type | Semantics |
|---|---|---|
| `Feedback.angular.{x,y,z}` | `Axes` | The three stick axes. CitizenFFB maps **x = pitch (vertical), y = roll, z = yaw** (the player picks which of roll/yaw is the horizontal binding) |
| `Axis.resistance` | `float` | Game-computed friction for that axis, ~0..1. CitizenFFB clamps to 0..1 and treats non-finite (NaN) as 0 |
| `Axis.damping` | `float` | Game-computed damping for that axis, same range/defensive handling |
| `Feedback.gunfire` | `float` | Recoil intensity, 0..1 |
| `Feedback.stick_shaker` | `float` | Stall/danger warning intensity; CitizenFFB clamps defensively to 0..1 (its mapping test feeds `-1` and expects 0) |
| `Ship.name` | `string` | Ship display name |
| `Ship.class_name` | `string` | Internal class identifier (e.g. `ANVL_Hornet_F7C`, `ORIG_100i`) — stable key for catalogs/profiles |
| `Ship.type` | `int32` | Enum, meaning not documented in the subset |
| `Configuration.is_landed` | `bool` | Airborne↔landed transitions drive touchdown effects |
| `Configuration.gear` / `vtol` | `int32` | Deployment state enums; exact values not documented in the subset (CitizenFFB detects *transitions*) |
| `Instruments.speed` | `float` | Speed; CitizenFFB treats it as approximating airspeed in m/s (full-scale calibration 200 m/s) |
| `Instruments.g_meter.current` | `float` | G-force (units assumed G — verify against SDK reference) |
| `Instruments.boost` | `Boost` | `engaged` + `output` (thrust level) |
| `Instruments.vertical_speed_indicator` | `float` | Vertical speed; used for touchdown scaling |
| `Instruments.atmospheric_density` | `float` | kg/m³ (Earth sea level ≈ 1.225; space ≈ 0) |
| `Power.engines` | `bool` | Engine-on state |
| `Shields.level` + `faces` | `float` + `repeated float` | Total shield level and per-face levels (4-face ships allow directional damage cues) |
| `Ship.health` | `optional float` | Hull health; a reported drop to zero is only a destruction *estimate* |
| `Quantum.state` / `spool_ratio` | `int32` / `float` | Quantum travel state (includes idle/aligning) and spool progress |

Units marked "verify" above are inferred from CitizenFFB's behavior, not from the SDK
reference pages — confirm them when the SDK proto/docs are checked in during
implementation.

### 3.3 What the game computes for you

Unlike DCS/IL-2/BMS (where TelemFFB derives all forces from raw state), SC ships publish
**ready-made force cues**: `resistance` and `damping` are the game's own FFB values for
each axis, plus `gunfire` and `stick_shaker`. An FFB bridge mostly *applies* these rather
than synthesizing them; the rest of the ship state (§3.2) supports the situational effects
listed in §4.2.

### 3.4 A verified wire example

CitizenFFB's offline test (`Program.Test()`) decodes a fixed test vector:

```
0A0208013A0E12070A050D0000803F250000003F
```

which parses to: `header.sequence = 1`, `angular.x.resistance = 1.0`, `gunfire = 0.5`
(proto3 wire types as in §3.2; the C# test asserts this exact decode). This is a
ready-made **test fixture** for the parser tests in §5.8.

---

## 4. How CitizenFFB maps telemetry to FFB (reference implementation)

CitizenFFB (C#, .NET 10, gRPC client + DirectInput/WinForms) is the working reference for
every mapping decision below. Its console mode uses only the six native fields; the GUI
adds eleven synthesized effects.

### 4.1 Native feedback fields (the six that use the game's own values)

| Game signal | Stick response |
|---|---|
| Roll or yaw `resistance` | Friction when moving sideways |
| Pitch `resistance` | Friction when moving forward/back |
| Roll or yaw `damping` | More drag during faster sideways movement |
| Pitch `damping` | More drag during faster forward/back movement |
| `gunfire` intensity | **Vertical** vibration while the game reports recoil |
| `stick_shaker` intensity | **Horizontal** vibration for stall/danger warnings |

Implementation details worth copying: vibration frequencies 25 Hz (vertical) / 12.5 Hz
(horizontal); each effect request lasts 250 ms; each mixed channel caps at 25% of scale
(the cap is per channel, not total torque); missing native feedback **clears** those six
inputs rather than holding the last value.

### 4.2 Synthesized effects from ship state

| Effect | Trigger / response |
|---|---|
| Boost rumble | `boost.engaged` → sideways rumble proportional to `output` |
| Air stiffness | Centering spring grows with density × speed²; full strength at 200 m/s in 1.225 kg/m³ |
| High G | Extra friction above 1 G, full at 6 G |
| Engine resistance | Added friction while `power.engines`, fading 0.9 s after shutdown |
| Gear / VTOL | Separate pulse on each deploy/retract transition |
| Hull loss | Pulse on `health` decrease (direction/cause unknown) |
| Shield loss | Pulse on `level` drop; 4-face ships use sideways vibration for dominant-side loss |
| Touchdown | Airborne→landed transition, scaled by preceding descent rate |
| Quantum spool | Rising rumble during partial spool in idle/aligning states |
| Quantum entry/exit | Kick when entering or leaving travel |
| Zero health | Decaying pulse when reported positive health reaches zero (destruction estimate only) |

Additional reference behaviors: ship **size profiles** from a 281-entry class-name catalog
(`Ships.csv`: Small/Medium/Large/Capital → 85/100/115/125%, unknown → Medium); an
**atmosphere multiplier** blending 90% (space) → 110% (full atmosphere) by density;
stream watchdog of **8 s until the first frame, then 300 ms** between frames before
declaring the stream dead; a **learned trigger fallback** supplying gunfire when the game
sends none.

---

## 5. Integration into TelemFFB

### 5.1 What is new versus existing sims

| | DCS / IL-2 / BMS | MSFS / X-Plane | **Star Citizen** |
|---|---|---|---|
| Transport | Shared memory / UDP | SimConnect (custom socket fork) / UDP | **gRPC (HTTP/2) + protobuf** |
| Data format | Binary structs / text packets | SimConnect events | **Protobuf frames @ 20 Hz** |
| Auth | None | None | **Bearer passphrase** |
| Forces | TelemFFB computes | TelemFFB computes | **Game computes** (resistance/damping/gunfire/shaker) + TelemFFB synthesizes the rest |
| Device commands | DCS command injection | SimConnect events | `TriggerGameAction` (optional, §5.6) |
| Native FFB conflict | Yes — the DirectInput tap exists for these (see `TAP_SIM_KEYS`) | — | **No** — the game sends data, not device commands; TelemFFB is the sole FFB writer |

Consequences:

- New runtime dependencies (`grpcio`, `protobuf`) — the only sim that needs them.
- SC does **not** belong in `SettingsManager.TAP_SIM_KEYS` (nothing to tap — SC has no
  native FFB to absorb; see the §5.1 table).
- Class resolution is XML-only (like DCS/IL-2/BMS): there is no SimConnect category
  fallback for SC in `_extract_aircraft_info`.

### 5.2 Wiring points

Mirroring the five-wiring-point structure of
[adding_an_aircraft_class.md](adding_an_aircraft_class.md), the sim registration is:

| # | What | Where |
|---|------|-------|
| 1 | Sim key + label | [SettingsManager.py](../telemffb/SettingsManager.py) `SIM_LABELS`: `"SC": "Star Citizen"` |
| 2 | System settings | [settings.py](../telemffb/utils/settings.py): `enableSC: bool` annotation + `globl_sys_dict` default `False`; optionally `validateSC` and the passphrase key (§6) |
| 3 | Settings UI | [SystemSettingsDialog.py](../telemffb/ui/dialogs/SystemSettingsDialog.py): SC tab, enable checkbox, passphrase entry; add `'SC'` to `select_enabled_sim()`'s tuple |
| 4 | Listener | [SimTelemListener.py](../telemffb/telem/SimTelemListener.py): `class SimSC(SimTelemListener)` + append to `SimListenerManager.sims`; `validate()` = TCP connect to `127.0.0.1:2942` (the game shows a passphrase only when the service runs) |
| 5 | Transport module | **New** `telemffb/telem/SCTelemetryClient.py` — the gRPC streaming client (§5.3) |
| 6 | Aircraft module | [TelemManager.py](../telemffb/telem/TelemManager.py) `aircraft_module_for_source`: `"SC": aircrafts_sc`; **new** `telemffb/sim/aircrafts_sc.py` with a generic `Aircraft` class (inline, like DCS/IL-2) |
| 7 | Config | `defaults.xml`: `<SC>` sections (class defaults, optional per-ship `<models>` entries) — same cascade as other sims |
| 8 | Telemetry fields | [BaseTelemetryData.py](../telemffb/sim/BaseTelemetryData.py): new typed attributes (§5.4) |
| 9 | Sim-exit detection | `TelemManager._SIM_PROCESS_NAMES`: `'SC': ['StarCitizen.exe']` — **verify the exact process name against a running install before adding it**: the table is fail-*unsafe* in one direction — a wrong name makes `_check_sim_process()` fire a false sim exit, while a missing entry only skips the check |

`NewAircraftWizard.py` picks the label up from `SIM_LABELS` automatically; `--sim SC`
works through the existing `G.args.sim` path in `is_enabled`. Master/child IPC needs
nothing: frames submitted through `TelemManager` are merged and relayed by the existing
IPC machinery.

### 5.3 Transport module (`SCTelemetryClient.py`)

Pattern to follow: [DcsIpcThread.py](../telemffb/telem/DcsIpcThread.py) /
[NetworkThread.py](../telemffb/telem/NetworkThread.py) — a worker thread owned by the
listener that ends every frame in `G.telem_manager.submit_frame(...)`.

Responsibilities:

1. **Connect**: `grpc.insecure_channel("127.0.0.1:2942")` (no proxy), open
   `TelemetryStream` with metadata `("authorization", "Bearer " + passphrase)`.
2. **Per frame**: parse the protobuf `Frame`; defensively handle missing sections (a frame
   without `vehicle` = not in a ship → submit a minimal frame or skip, per §3.1); guard
   against stale/duplicate frames the way CitizenFFB does (`sequence` must increase).
3. **Serialize to TelemFFB's internal format** and submit:
   `src=SC;N=<ship name>;SCPitchR=...;...` — the `KEY=val;KEY2=val2` (tilde = array)
   format `TelemManager._parse_telemetry_data` expects. `src=SC` is stamped by the client
   exactly as IL2's parser stamps `src` via `IL2TelemParser(src=self.name)`.
4. **Threading**: gRPC callbacks run on grpcio's thread pool — never touch Qt from there.
   `submit_frame()` is the sanctioned thread-safe entry point (condition-variable queue);
   anything UI-facing goes through `utils.schedule_on_main_thread()` or signals.
5. **Lifecycle**: reconnect with backoff on stream end; on `UNAUTHENTICATED` stop retrying
   and emit a state the dialog can show (passphrase changed); on `stop()` cancel the call
   and shut the channel down. Stream-end is also the primary sim-exit signal for SC —
   call `notify_sim_exited()` when the stream closes while the game should be running;
   the `_check_sim_process()` backstop (§5.2 #9) covers the rest.
6. **Watchdog**: CitizenFFB's 8 s/300 ms watchdog is the model, but TelemFFB already has
   one — `telemTimeout` (default 200 ms) fires `on_timeout()`, and the 5 s grace + process
   check handle exit. At the default 20 Hz (50 ms/frame) 200 ms is fine; if a user raises
   `stream.interval.ms`, `telemTimeout` must rise with it (note this in the setting's
   `info` text).

### 5.4 Telemetry field mapping

Reuse of existing `BaseTelemetryData` fields:

| Proto | TelemFFB field | Notes |
|---|---|---|
| `Ship.name` | `N` | Aircraft identity for resolution; a name change triggers the normal aircraft rebuild path |
| — | `src` | Stamped `"SC"` by the client |
| `Instruments.speed` | `Speed` | Units m/s (verify); existing spring/wind code consumes `Speed` |
| `Instruments.g_meter.current` | `GMeter` | Feeds the existing GForce path |
| `FFBType` | — | Set by `TelemManager` as usual |

New SC fields (typed annotations + docstrings per the `BaseTelemetryData` convention —
Sims/Source/Units/Notes):

| Proto | Proposed field(s) | Consumer |
|---|---|---|
| `Feedback.angular.{x,y,z}.resistance/damping` | `scStickAxes` (normalized `[[res, damp], ...]` or six scalars `scPitchR/scPitchD/scRollR/...`) | SC aircraft class → friction/damper effects |
| `Feedback.gunfire` | `scGunfire` | Vibration effect |
| `Feedback.stick_shaker` | `scStickShaker` | Vibration effect |
| `Instruments.atmospheric_density` | `scAtmoDensity` | Air-stiffness spring |
| `Instruments.boost` | `scBoostEngaged`, `scBoostOutput` | Rumble effect |
| `Ship.flight.state.is_landed/gear/vtol` | `scIsLanded`, `scGear`, `scVtol` | Transition pulses |
| `Ship.power.engines` | `scEnginesOn` | Engine-resistance friction |
| `Shields.level/faces` | `scShieldLevel`, `scShieldFaces` | Damage pulses |
| `Ship.health` | `scHealth` | Damage/destruction cues |
| `Quantum.state/spool_ratio` | `scQuantumState`, `scQuantumSpool` | Spool rumble, entry/exit kicks |
| `Ship.class_name` | `scClassName` | Catalog/profile lookup (optional, §6) |

All values stay in **normalized units** in application code (magnitude/saturation
0.0..1.0); the ×4096 conversion happens only at the setter boundary, per the repo
convention. Defensive parsing: treat non-finite floats as 0, clamp 0..1 — proto3 floats
can carry NaN and CitizenFFB does exactly this.

### 5.5 Effect mapping (SC aircraft class)

The native fields map onto existing primitives — this is mostly pass-through, not new
physics:

| SC signal | TelemFFB effect |
|---|---|
| Axis `resistance` | Friction effect (`FFBReport` friction), magnitude = normalized resistance |
| Axis `damping` | Damper via `HapticEffect._conditional_effect` |
| `gunfire`, `stick_shaker` | Sine vibration effects (vertical/horizontal as in §4.1); register effect names in `EffectTranslator.effect_dict` |
| High G | Existing `GForceEffect` MixIn (fed by `GMeter`) |
| Boost / engines | Existing `EngineRumble` MixIn |
| Air stiffness | Closest existing machinery: spring/`AdvancedSpring` path or a small new MixIn (density × speed² centering) |
| Gear/VTOL/quantum/touchdown/damage pulses | New small MixIn (or inline `on_telemetry` logic) using change detection (`has_changed()`) like IL-2's damage/buffet code |

Device-type note: the native feedback covers **stick axes only** — SC is a joystick-first
sim. Pedals/collective/trimwheel get no native SC feedback (spring modes only); the SC
class should no-op effect setup for non-joystick device types.

### 5.6 Game actions (optional phase 2)

`TriggerGameAction` lets a device button run the same action the player binds to a key
(gear `v_deploy_landing_system`, VTOL, flight assists) with no per-ship key remapping —
the SC equivalent of DCS command injection in
[aircrafts_dcs.py](../telemffb/sim/aircrafts_dcs.py). Constraints from RSI: requires
**Game Telemetry Actions** enabled in game; actions are heavily rate limited and must be
triggered **in response to button events, never in a loop or on a timer**; some actions
are holdable (`hold_ms`, up to 10 s). Keep this out of v1 — the telemetry path alone
delivers the FFB experience.

### 5.7 Dependencies and build

- **New runtime deps**: `grpcio` + `protobuf` (the standard pairing; Python wheels exist
  for Windows x64). Alternatives considered and rejected: hand-rolled HTTP/2 is not
  realistic; `grpclib` is asyncio-only and does not fit the threaded-Qt model.
- **Stub generation**: vendor the RSI SDK proto files (or CitizenFFB's `flight.proto`
  subset as the starting point) under e.g. `telemffb/telem/proto/`, generate
  `*_pb2.py` / `*_pb2_grpc.py` with `grpcio-tools`, and commit the generated files (the
  repo already commits generated code, e.g. `ui/generated/`). Regenerate on every SC SDK
  release (§2.4).
- **PyInstaller**: `VPforce-TelemFFB.spec` needs the grpcio native libraries and the
  generated stub modules added; grpcio noticeably grows the bundle — worth stating in the
  release notes.

### 5.8 Testing

- **Parser/client unit tests** with the recorded frame fixture from §3.4 plus synthetic
  frames (missing `vehicle`, NaN floats, sequence regression) — mock the gRPC stub the way
  `MockSimConnect` mocks SimConnect.
- **Listener test** following [test_il2_listeners.py](../tests/test_il2_listeners.py)
  (enable/disable, start/stop, validate).
- Full suite with `pytest -n auto` before committing; new tests get the `unit` marker.

### 5.9 Security notes

- The passphrase is a **secret**: never log it, never include it in IPC telemetry,
  exception reports, or support bundles. (CitizenFFB explicitly excludes it from logs and
  settings.)
- Connect to `127.0.0.1` only; the service is unencrypted, so any "remote host" option
  would leak the passphrase and telemetry on the network.
- Where the passphrase is stored is an open decision (§6); whatever is chosen, it must
  not end up in the XML config cascade or the effect preview.

---

## 6. Open decisions

1. **Dependency**: confirm `grpcio` + `protobuf` as the transport stack (bundle-size
   cost accepted) — or spike a lighter alternative before committing.
2. **Passphrase storage**: (a) system settings (QSettings/ini, plaintext — the same trust
   model as the game's own `user.cfg`), (b) prompt on every connect (CitizenFFB never
   stores it). Recommendation: (a) for usability, with the §5.9 logging exclusions.
3. **Ship catalog scope**: v1 = one generic `Aircraft` class for all ships (unknown ships
   already resolve to the module's generic class via the `defaults.xml` fallback); a
   CitizenFFB-style 281-entry size/atmosphere catalog is a follow-up, keyed on
   `scClassName`.
4. **Axis mapping UI**: how the player picks roll-vs-yaw for the horizontal axis (SC
   binds axes differently per ship) — a setting on the SC class, mirroring CitizenFFB's
   R/Y choice.
5. **Proto versioning process**: who regenerates stubs per SC release, and whether to
   track the full SDK schema or keep the FFB subset.
6. **Frame handling outside ships**: submit a minimal frame (so menus clear effects via
   the normal timeout path) or skip frames without `vehicle` — decide with the watchdog
   behavior in §5.3.6.

---

## 7. Sources and licensing

- **CitizenFFB** — https://github.com/CitizenFFB/CitizenFFB — MIT-licensed code; its
  README states the **telemetry schema and external materials carry separate terms** and
  asks that Star Citizen integrations stay free and non-commercial. TelemFFB is GPL v3,
  also non-commercial community software, so the integration is compatible — but this
  document is a design reference only; do not copy CitizenFFB code into the tree without
  attribution review.
- **RSI SDK 5.0.4 Telemetry API** — https://developers.robertsspaceindustries.com/sc/sdk/5.0.0/telemetry/
  — the authoritative transport/auth/semantics docs; the SDK download contains the full
  proto files and the Telemetry Viewer reference implementation.
- **RSI acceptable use**: the telemetry service is for hardware integration and companion
  apps; using it to automate gameplay or gain advantage is prohibited. TelemFFB's FFB
  use is squarely within the intended use; §5.6's game-action triggering must respect the
  rate limits and stay player-initiated.
- Star Citizen and related names belong to Cloud Imperium Games / Roberts Space
  Industries. CitizenFFB is an unofficial community project; neither project is endorsed
  by RSI/CIG.