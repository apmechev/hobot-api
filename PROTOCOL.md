# HOBOT LEGEE D8 — control protocol notes

Derived from the decompiled Hobot app (com.hobottek.legee7 v2.043), mainly
`LEGEE.java`, `D8RegionCleanActivity.java`, `draw/CurrentMapObj.java`, `draw/RoomObj.java`.

## Device
- Tuya device, protocol 3.3, device ID and LAN IP come from your own config
- Control is plain Tuya datapoints (DPs). The app's Gizwits and BLE code paths are not used for the D8.
- LAN control via tinytuya is working; the `localKey` was read from the app's memory
  in a rooted emulator and lives in `hobot_config.json` (re-pairing invalidates it).

## Datapoints
Full vendor schema in `schema.json` (33 DPs), pulled from the app's heap. The app's
own `TUYA_KEY_*` constant names differ from the vendor codes — the codes below are
what the device actually publishes.

| DP  | code                   | type | notes |
|-----|------------------------|------|-------|
| 2   | switch_go              | bool | |
| 3   | mode                   | enum | `auto` `scan` `coast` `kitchen` `home` `forward` `backward` `left_turn` `right_turn` `pause` `stop` `custom_auto` `custom_pause` `custom_home` `zone` + custom1-6 |
| 4   | direction_control      | enum | `mode_0`..`mode_15` — the global cleaning mode (`mode_N`, N as in the room table) |
| 5   | status                 | enum | `ok` `full_charged` `charging` `robot_here` `low_battery` `stuck` `emergency_stop` `startup_fail` `factory_fail` `hw_fault` `sensor_blinding` `low_battery_charging` `K_error` + custom1-6 |
| 6   | residual_electricity   | value | battery %, 0-100 |
| 16  | clean_area             | value | unit not stated in schema |
| 17  | clean_time             | value | seconds |
| 101 | remote_water           | bool | |
| 104 | push_control           | value | |
| 107 | device_info            | string | `LEGEE_D8,V1.5.00,V0.0_V2.3,<serial>` |
| 108 | status_work_state      | enum | `aligning` `scanning` `coasting` `spoting` `homing` `docked` `pause` `stop` `remoting` `refueling` + custom1-6 |
| 109 | status_zone_mode       | enum | `full_cleaning` `zone_cleaning` + custom1-6 |
| 113 | status_water_tank      | enum | `ok` `empty` `stuck` `not_installed` + custom1-6 |
| 114 | status_trash_can       | enum | `ok` `full` `stuck` `no_hepa` `no_filter` `not_installed` + custom1-6 |
| 117 | status_error_code      | value | scale 1 |
| 119 | user_command           | raw | hex string; carries binary sub-commands (rooms, zones, ...) |
| 102,103,105,106,111,115,116,118,120-128 | audio_control, cleaning_parameter, mode_scheduling, silent_schedule, status_hosting, docker_coordnate, initial_map_config, robot_posture, transparent_control, trans_0..trans_7 | raw/value | not decoded |

**Raw DPs (119, 102, 105, 111, 115, 116, 118, 121-128) travel base64-encoded**, not as hex.
The Hobot app hands its SDK a hex string and the SDK converts; tinytuya does not, so the
client must base64-encode on send and decode on receive. Sending hex is silently accepted
and misinterpreted — the device echoed `949902` back as `949902//` and ignored it.

The robot answers a `0x94` request in the **set_value response itself** (`{'dps': {'119': ...}}`),
not as an async push, so waiting on `receive()` alone times out.

Enum DPs are sent and reported as the *string*, never the index — the app converts its
internal numbers through these ranges. DP 3 index 0 = `auto`, 4 = `home`, 9 = `pause`,
10 = `stop`, which matches the app's `autoCleanCommand()` / `stopCleanCommand()`.

## Room cleaning (D8)
Two steps, as `D8RegionCleanActivity.saveRoom()` / `doAutoClean()`:

1. **Write room selection** to DP 119:
   ```
   94 99 01 <N> [ <roomId> <mode|anti> <mask> <selected> ] * N
   ```
   - `01` = "select-area-now" (clean immediately); `00` = save for schedule
   - `N` = number of rooms; one 4-byte record per room (send ALL rooms, set `selected`=1 on the ones to clean)
   - `mode` (low nibble), UI labels: 0 Standard, 1 Power Suction, 2 ECO, 3 Deep Cleaning, 4 Stain, 5 Tangless, 6 Dry, 7 Customized
   - `anti` = 0x80 → shown as "X2" in the app (second pass)
   - `mask`: per-room flags, meaning not yet decoded — copy what the robot reports
2. Wait for DP 119 reply with byte[2] == 1 (ack), then **start**: DP 3 = range[0] (`"auto"`).

**Last selection**: DP 119 = `949902` → `95 99 01 N (id mode)*N`. This returns only the rooms of the *previous* room-clean selection, NOT the full room table (the app gets that from map data) — so the full table is kept in the client config.

### Captured from the app (2026-12-17, "kitchen, dry mode")
```
→ 119 = 949902
← 119 = 95 99 01 08  64 03 68 03 67 00 69 03 6b 00 66 03 6a 06 65 06   (8 rooms: id, mode)
→ 119 = 94 99 01 08  64060001 65060000 67000000 68030000 69030000 6a060000 6b000000 66030000
← 119 = 959901                                                       (ack ok)
→ 3   = "auto"   (robot then reports 108 = "aligning")
```
- Room IDs are 0x64..0x6b (100..107): 100 kitchen, 101 kids-bedroom, 102 atrium,
  103 living room, 104 bathroom, 105 office, 106 master-bedroom, 107 dining room.
- All 8 modes confirmed by starting each from the app and reading the selection back:
  0 Standard, 1 Power Suction, 2 ECO, 3 Deep Cleaning, 4 Stain, 5 Tangless, 6 Dry, 7 Customized.
- Multi-room selection confirmed (dining=eco + office=tangless in one command).
- `mask` was 0 in every capture. The per-room *default* mode in the table is not stable —
  the app rewrites it, so don't treat it as authoritative.
- The app also sends `6a99..`, `12aa68`, `07bb` around the start: these look like map/status polling, not needed to start a clean.

## Maintenance
- Water tank empty: DP 113 = `empty`. Dustbin full: DP 114 = `full`. Sensor fault: DP 5 = `sensor_blinding`.
- **Sensor-cleaning reminder = DP 114 `no_hepa`.** The D8 has no HEPA sensor; the vendor reuses
  that value for the usage-hours "Please clean the sensors" reminder (shown on the app's
  *Sensors Status*, while *Trash Bin Status* stays green).
- **Reset it** ("Maintenance completed." in the app): DP 119 = `35 05 00` → reply `36 05 01 ...`,
  and DP 114 goes `no_hepa` → `ok`. Captured 2026-12-17. Other `35 05 xx` / `35 xx` items
  (e.g. trash bin) are untested.
- The Maintenance page sends no query when opened; it renders from DPs already received.

Custom zone clean: DP 119 = `74 99 <customZoneString>` (format not decoded yet).
