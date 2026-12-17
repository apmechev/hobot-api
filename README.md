# hobot-api

Local (LAN-only) control of a **HOBOT LEGEE D8** robot vacuum/mop from Python and
the command line — no cloud, no phone. Start a clean in specific rooms with a
specific mode per room, read status and battery, send it home, and check for
"empty the water tank / clean the sensors" alerts.

The D8 is a Tuya device (the Hobot app logs in through the Tuya SDK), so this
talks the Tuya LAN protocol (3.3) with [`tinytuya`](https://github.com/jasonacox/tinytuya).
The Hobot-specific part — how rooms and modes are encoded — was worked out from the
app and verified against a real robot; it's written up in [PROTOCOL.md](PROTOCOL.md).

> Unofficial and unaffiliated with HOBOT. Tested on one robot (LEGEE D8, firmware
> V1.5.00). Other LEGEE models (7, D7, Q10, R10) use similar datapoints but are untested.

## Install

```bash
pip install git+https://github.com/apmechev/hobot-api.git     # or a tag: ...hobot-api.git@v0.1.0
```

This installs the `hobot-api` command and the `hobot_api` module (dependency: `tinytuya`).
For development, clone the repo and `pip install -e .`.

Create a config from [`hobot_config.example.json`](hobot_config.example.json) and fill it
in (see below). It is looked up, first match wins, at: the path you pass, `$HOBOT_CONFIG`,
`./hobot_config.json`, then `~/.config/hobot-api/config.json`. On a server, use the last
one (or env vars) so it doesn't depend on the working directory.

## Configuration

```json
{
  "dev_id": "YOUR_DEVICE_ID",
  "ip": "192.168.0.x",
  "local_key": "PUT_LOCAL_KEY_HERE",
  "version": 3.3,
  "rooms": [
    {"room_id": 100, "name": "kitchen",  "preferred_mode": "dry"},
    {"room_id": 104, "name": "bathroom", "preferred_mode": "deep_cleaning"}
  ],
  "modes": [{"mode_id": 3, "name": "deep-clean"}]
}
```

| key | meaning |
|---|---|
| `dev_id`, `ip`, `local_key` | the robot's Tuya device ID, LAN address and per-device key. See [Getting the local key](#getting-the-local-key). Give the robot a DHCP reservation so `ip` stays valid. |
| `rooms` | the **full** room table. The robot expects every room on each command, so list them all. `preferred_mode` is the mode a room keeps when it isn't selected; a mode name or number. |
| `modes` | optional extra aliases for modes (`name` → `mode_id`). |

Any of `dev_id`, `ip`, `local_key`, `version` can instead come from
`HOBOT_DEV_ID`, `HOBOT_IP`, `HOBOT_LOCAL_KEY`, `HOBOT_VERSION`; `HOBOT_CONFIG` points at
a different config file.

Room IDs (the D8 numbers them from 100) aren't named anywhere the LAN can see.
To map them, start a single-room clean from the Hobot app and run `hobot-api last`
— the robot reports the selected room's ID and mode. Use a different mode per room if you
start several at once.

## Command line

```bash
hobot-api status [--raw]      # decoded datapoints (battery, state, tank, bin, ...)
hobot-api alerts              # exit code 2 if anything needs attention
hobot-api rooms               # the room table from your config
hobot-api last                # last room selection, read from the robot
hobot-api clean kitchen=dry bathroom=deep_cleaning
hobot-api clean 104=eco       # rooms by ID work too
hobot-api mode home           # DP 3: auto | home | pause | stop | zone | ...
hobot-api sensors-cleaned     # reset the "clean the sensors" reminder
```

Cleaning modes (confirmed against the robot): `standard` `power_suction` `eco`
`deep_cleaning` `stain` `tangless` `dry` `customized`.

## Python

```python
from hobot_api import LegeeD8

bot = LegeeD8.from_config()
bot.status()                                   # raw datapoints
bot.alerts()                                   # ['water tank empty', ...]
bot.clean_rooms({"kitchen": "dry", "office": "eco"}, two_pass=False)
bot.pause(); bot.start(); bot.dock()
bot.set_clean_mode("eco")                      # global mode (DP 4)
```

## Alerts

`alerts()` reports a water tank that is empty/stuck, a full or missing dustbin, blocked
sensors, a stuck robot, low battery, hardware faults, and any non-zero error code.

One quirk: the D8 has no HEPA sensor, and reuses the dustbin value `no_hepa` as its
usage-hours **"please clean the sensors"** reminder. `alerts()` reports it that way, and
`sensors-cleaned` clears it (the same as ticking *Maintenance completed* in the app).

## What works, what doesn't

Works over the LAN: status/battery/state, start/pause/stop/dock, per-room cleaning with
per-room modes (including several rooms at once), alerts, the sensor-reminder reset.

Not available locally — the robot only sends these to the app through Tuya's cloud:
the map, the robot's position, and the cleaning diary/history. So there's no way to tell
*which room* it's in or stuck in. A single-room run tells you by itself.

Gaps and unverified bits:
- Only **writes from the app** have been compared byte-for-byte with this client; the
  first command sent *by* this client should be watched.
- The empty-tank and full-bin values come from the robot's schema and haven't been seen
  in the wild.
- Datapoints 5 (`custom4`), 104 (`push_control`) and the per-room `mask` byte are not decoded.
- The unit of `clean_area` isn't stated; it looks like dm² (÷100 → m²), unconfirmed.

## Getting the local key

The `local_key` is per device and changes if you re-pair the robot. The Hobot app has no
way to export it, and the Tuya SDK keeps its stored data encrypted, so the key has to be
read while the app is running. What worked here:

1. Create a rooted Android x86_64 emulator (a Google APIs image, not Play Store) and install
   the Hobot app's APKs — pull the exact split APKs from your phone with `adb pull`.
2. Log in to your own Hobot account in the emulator (the robot's device list syncs from the
   cloud; nothing is re-paired, so your saved map is untouched).
3. Dump the app's heap (`adb shell am dumpheap`) and search it for `"localKey"` next to your
   device ID. The same dump also contains the device's full datapoint schema.
4. Delete the dump — it contains your session — and keep the key in `hobot_config.json` only.

Alternatives: the Tuya IoT platform / `tinytuya wizard` can fetch the key, but linking an
account needs the Tuya or Smart Life app, and the Hobot app can't be linked.
Re-pairing in Smart Life would work but you'd lose the Hobot app's map and room data.

## Logging every minute

A cron-style logger that records battery/state only when they change or the robot is
cleaning was written as a separate job in a private scripts repo; it's a thin wrapper
over `LegeeD8.status()` and easy to recreate.

## Files

| file | |
|---|---|
| `hobot_api.py` | the client and CLI |
| `PROTOCOL.md` | datapoints, room/mode encoding, captured exchanges |
| `schema.json` | the robot's Tuya datapoint schema |
| `hobot_config.example.json` | config template |

## License

MIT — see [LICENSE](LICENSE).

## Security

`hobot_config.json` holds the device key, which gives full local control of the robot to
anyone on your network. It is git-ignored; don't commit or share it.
