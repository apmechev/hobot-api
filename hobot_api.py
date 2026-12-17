"""LAN control for the HOBOT LEGEE D8 (Tuya protocol 3.3) via tinytuya.

Config comes from a JSON file (default hobot_config.json) and/or env vars:
    HOBOT_DEV_ID, HOBOT_IP, HOBOT_LOCAL_KEY, HOBOT_VERSION (default 3.3)

Protocol notes: see PROTOCOL.md. Datapoint table: see schema.json.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import tinytuya

# --- datapoint schema -------------------------------------------------------
# Taken from the robot's own Tuya schema (schema.json). "code" is the vendor's
# name for the datapoint. Enum DPs are sent and reported as the *string*, never
# the index -- the app converts its internal numbers via these ranges.
_CUSTOM = ["custom1", "custom2", "custom3", "custom4", "custom5", "custom6"]

DPS: dict[str, dict] = {
    "2": {"code": "switch_go", "type": "bool"},
    "3": {"code": "mode", "type": "enum", "range": [
        "auto", "scan", "coast", "kitchen", "home", "forward", "backward",
        "left_turn", "right_turn", "pause", "stop", "custom_auto",
        "custom_pause", "custom_home", "zone"] + _CUSTOM},
    "4": {"code": "direction_control", "type": "enum",
          "range": [f"mode_{i}" for i in range(16)]},
    "5": {"code": "status", "type": "enum", "range": [
        "ok", "full_charged", "charging", "robot_here", "low_battery", "stuck",
        "emergency_stop", "startup_fail", "factory_fail", "hw_fault",
        "sensor_blinding", "low_battery_charging", "K_error"] + _CUSTOM},
    "6": {"code": "residual_electricity", "type": "value", "unit": "%", "scale": 0},
    "16": {"code": "clean_area", "type": "value", "unit": "", "scale": 0},
    "17": {"code": "clean_time", "type": "value", "unit": "sec", "scale": 0},
    "101": {"code": "remote_water", "type": "bool"},
    "102": {"code": "audio_control", "type": "raw"},
    "103": {"code": "cleaning_parameter", "type": "raw"},
    "104": {"code": "push_control", "type": "value", "unit": "", "scale": 0},
    "105": {"code": "mode_scheduling", "type": "raw"},
    "106": {"code": "silent_schedule", "type": "raw"},
    "107": {"code": "device_info", "type": "string"},
    "108": {"code": "status_work_state", "type": "enum", "range": [
        "aligning", "scanning", "coasting", "spoting", "homing", "docked",
        "pause", "stop", "remoting", "refueling"] + _CUSTOM},
    "109": {"code": "status_zone_mode", "type": "enum",
            "range": ["full_cleaning", "zone_cleaning"] + _CUSTOM},
    "111": {"code": "status_hosting", "type": "raw"},
    "113": {"code": "status_water_tank", "type": "enum",
            "range": ["ok", "empty", "stuck", "not_installed"] + _CUSTOM},
    "114": {"code": "status_trash_can", "type": "enum", "range": [
        "ok", "full", "stuck", "no_hepa", "no_filter", "not_installed"] + _CUSTOM},
    "115": {"code": "docker_coordnate", "type": "raw"},
    "116": {"code": "initial_map_config", "type": "raw"},
    "117": {"code": "status_error_code", "type": "value", "unit": "", "scale": 1},
    "118": {"code": "robot_posture", "type": "raw"},
    "119": {"code": "user_command", "type": "raw"},
    "120": {"code": "transparent_control", "type": "value", "unit": "", "scale": 1},
    **{str(121 + i): {"code": f"trans_{i}", "type": "raw"} for i in range(8)},
}

DP_MODE = "3"               # start / pause / stop / dock
DP_CLEAN_MODE = "4"         # global cleaning mode ("mode_N")
DP_STATUS = "5"
DP_BATTERY = "6"
DP_WATER_TANK = "113"
DP_TRASH_CAN = "114"
DP_CLEAN_AREA = "16"
DP_CLEAN_TIME = "17"
DP_DEVICE_INFO = "107"
DP_WORK_STATE = "108"
DP_ERROR_CODE = "117"
DP_USER_COMMAND = "119"

# DP 119 sub-commands (first byte of the hex payload)
CMD_ROOMS = 0x94          # write room selection / settings
CMD_ROOMS_REPLY = 0x95    # robot's ack for CMD_ROOMS (byte[2] == 1 -> ok)
CMD_CUSTOM_ZONE = 0x74
CMD_SENSORS_CLEANED = bytes([0x35, 0x05, 0x00])  # app: Sensors Status -> "Maintenance completed."
CMD_MAINTENANCE_REPLY = 0x36                     # ack: 36 05 01 ...

# Cleaning modes. The number is both the low nibble of a room record (DP 119)
# and the index of DP 4's enum ("mode_N"). Labels come from the app's English
# strings; 1 (Power Suction), 3 (Deep Cleaning) and 6 (Dry) are confirmed by
# captured app commands, the rest are from the app source.
MODES = {
    "standard": 0,
    "power_suction": 1,
    "eco": 2,
    "deep_cleaning": 3,
    "stain": 4,
    "tangless": 5,
    "dry": 6,
    "customized": 7,
}
MODE_NAMES = {v: k for k, v in MODES.items()}
TWO_PASS = 0x80  # "X2" in the app


# Values that mean "a human needs to do something", per DP. Anything not listed
# ("ok", "charging", "docked", ...) is treated as fine.
ALERTS = {
    DP_WATER_TANK: {
        "empty": "water tank empty",
        "stuck": "water tank stuck",
        "not_installed": "water tank not installed",
    },
    DP_TRASH_CAN: {
        "full": "dustbin full - empty it and clean/change the filters",
        "stuck": "dustbin stuck",
        # The D8 reuses "no_hepa" as the usage-hours "please clean the sensors"
        # reminder (the app shows it on Sensors Status, not Trash Bin). Confirmed:
        # sending CMD_SENSORS_CLEANED flipped this DP from no_hepa to ok.
        "no_hepa": "sensors need cleaning (then run: sensors-cleaned)",
        "no_filter": "filter not detected",
        "not_installed": "dustbin not installed",
    },
    DP_STATUS: {
        "sensor_blinding": "sensors blocked or dirty - clean the sensors",
        "stuck": "robot stuck",
        "low_battery": "low battery",
        "emergency_stop": "emergency stop",
        "startup_fail": "startup failed",
        "factory_fail": "factory self-test failed",
        "hw_fault": "hardware fault",
        "K_error": "K error",
    },
}


def _fmt_num(v):
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


# Tuya "raw" datapoints travel base64-encoded. The Hobot app hands its SDK a hex
# string and the SDK converts; tinytuya does not, so we convert here.
def raw_encode(payload: bytes) -> str:
    return base64.b64encode(payload).decode()


def raw_decode(value) -> bytes | None:
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def decode_dp(dp: str, value):
    """Return (code, pretty_value) for one reported datapoint."""
    meta = DPS.get(str(dp))
    if not meta:
        return f"dp_{dp}", str(value)
    code, pretty = meta["code"], value
    if meta["type"] == "value" and isinstance(value, (int, float)):
        scale = meta.get("scale", 0)
        if scale:
            value = value / (10 ** scale)
        pretty = _fmt_num(value)
        if meta.get("unit"):
            pretty += f" {meta['unit']}"
        if code == "clean_time":
            secs = int(value)
            pretty += f" ({secs // 60}m {secs % 60}s)"
    elif dp == DP_CLEAN_MODE and isinstance(value, str) and value.startswith("mode_"):
        # "mode_3" -> "deep_cleaning"; unknown numbers stay as they are
        n = value[len("mode_"):]
        pretty = MODE_NAMES.get(int(n), value) if n.isdigit() else value
    elif meta["type"] == "enum" and isinstance(value, str):
        pretty = value
        if value not in meta.get("range", []):
            pretty += " (not in schema)"
        elif value.startswith("custom"):
            pretty += " (vendor-specific, meaning unknown)"
    elif meta["type"] == "bool":
        pretty = "on" if value else "off"
    elif meta["type"] == "raw":
        raw = raw_decode(value)
        pretty = raw.hex() if raw is not None else str(value)
    else:
        pretty = str(value)
    return code, str(pretty)


def decode_status(dps: dict) -> list[tuple[str, str, str]]:
    """[(dp, code, pretty_value)] sorted by datapoint number."""
    return [(dp, *decode_dp(dp, v))
            for dp, v in sorted(dps.items(), key=lambda kv: int(kv[0]))]


@dataclass
class Room:
    room_id: int
    name: str = ""
    mode: int = 0          # see MODES
    mask: int = 0          # per-room flags (not decoded; 0 in every capture so far)
    two_pass: bool = False

    def record(self, selected: bool) -> bytes:
        b1 = (self.mode & 0x0F) | (TWO_PASS if self.two_pass else 0)
        return bytes([self.room_id & 0xFF, b1, self.mask & 0xFF, 1 if selected else 0])


def _room_from_config(r: dict) -> Room:
    """Config room entry -> Room. `preferred_mode` may be a number or a mode name;
    the old key `mode` is still accepted."""
    r = dict(r)
    pm = r.pop("preferred_mode", r.pop("mode", 0))
    if isinstance(pm, str):
        if pm not in MODES:
            raise SystemExit(f"hobot_api: unknown preferred_mode {pm!r} for room "
                             f"{r.get('room_id')}; known: {', '.join(MODES)}")
        pm = MODES[pm]
    return Room(mode=int(pm), **r)


def load_config(path: str | Path | None = None) -> dict:
    """Read config from a JSON file (if given/exists) overlaid with env vars."""
    cfg: dict = {}
    # first existing wins: explicit path, $HOBOT_CONFIG, ./hobot_config.json,
    # ~/.config/hobot-api/config.json
    candidates = [path, os.environ.get("HOBOT_CONFIG"), "hobot_config.json",
                  Path.home() / ".config" / "hobot-api" / "config.json"]
    for c in candidates:
        if c and Path(c).exists():
            cfg.update(json.loads(Path(c).read_text()))
            break
    for key, env in [("dev_id", "HOBOT_DEV_ID"), ("ip", "HOBOT_IP"),
                     ("local_key", "HOBOT_LOCAL_KEY"), ("version", "HOBOT_VERSION")]:
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    cfg.setdefault("version", 3.3)
    return cfg


class LegeeD8:
    def __init__(self, dev_id: str, ip: str, local_key: str, version: float = 3.3,
                 rooms: list[Room] | None = None):
        self.dev = tinytuya.Device(dev_id, ip, local_key, version=float(version))
        self.dev.set_socketPersistent(True)
        self.rooms = rooms or []

    @classmethod
    def from_config(cls, path: str | Path | None = None) -> "LegeeD8":
        cfg = load_config(path)
        missing = [k for k in ("dev_id", "ip", "local_key") if not cfg.get(k)]
        if cfg.get("local_key") == "PUT_LOCAL_KEY_HERE":
            missing.append("local_key (still the placeholder)")
        if missing:
            raise SystemExit(
                f"hobot_api: missing config: {', '.join(missing)}.\n"
                "Copy hobot_config.example.json to hobot_config.json and fill it in, "
                "or set HOBOT_DEV_ID / HOBOT_IP / HOBOT_LOCAL_KEY.")
        rooms = [_room_from_config(r) for r in cfg.get("rooms", [])]
        # optional user aliases for modes: [{"mode_id": 3, "name": "deep-clean"}, ...]
        for m in cfg.get("modes", []):
            MODES[m["name"]] = int(m["mode_id"])
        return cls(cfg["dev_id"], cfg["ip"], cfg["local_key"], cfg["version"], rooms)

    # --- low level ----------------------------------------------------------
    def status(self) -> dict:
        r = self.dev.status()
        if "Error" in r:
            raise RuntimeError(r)
        return r.get("dps", {})

    def set_dp(self, dp: str, value) -> dict:
        meta = DPS.get(dp, {})
        if meta.get("type") == "enum" and value not in meta["range"]:
            raise ValueError(f"DP {dp} ({meta['code']}) accepts only: {meta['range']}")
        return self.dev.set_value(dp, value)

    def user_command(self, payload: bytes) -> dict:
        return self.set_dp(DP_USER_COMMAND, raw_encode(payload))

    def wait_for(self, dp: str, predicate, timeout: float = 15.0):
        """Block until DP `dp` is reported with a value satisfying predicate."""
        end = time.time() + timeout
        while time.time() < end:
            msg = self.dev.receive()
            dps = (msg or {}).get("dps", {}) if isinstance(msg, dict) else {}
            if dp in dps and predicate(dps[dp]):
                return dps[dp]
        raise TimeoutError(f"no matching DP {dp} within {timeout}s")

    # --- high level ---------------------------------------------------------
    def set_mode(self, mode: str) -> dict:
        """DP 3: 'auto', 'home', 'pause', 'stop', 'zone', 'scan', ... """
        return self.set_dp(DP_MODE, mode)

    def start(self) -> dict:
        return self.set_mode("auto")

    def pause(self) -> dict:
        return self.set_mode("pause")

    def stop(self) -> dict:
        return self.set_mode("stop")

    def dock(self) -> dict:
        """Send the robot back to its dock."""
        return self.set_mode("home")

    def set_clean_mode(self, mode: str) -> dict:
        """DP 4: set the global cleaning mode (a key of MODES)."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}; known: {', '.join(MODES)}")
        return self.set_dp(DP_CLEAN_MODE, f"mode_{MODES[mode]}")

    def alerts(self, dps: dict | None = None) -> list[str]:
        """Things that need attention: water, dustbin/filters, sensor faults, errors.

        Does NOT yet include the app's usage-hours "please clean the sensors"
        reminder - where the robot reports that counter is still unknown.
        """
        dps = self.status() if dps is None else dps
        out = [msg for dp, table in ALERTS.items()
               if (msg := table.get(dps.get(dp)))]
        err = dps.get(DP_ERROR_CODE)
        if err:
            out.append(f"error code {err}")
        return out

    def sensors_cleaned(self, timeout: float = 15.0) -> None:
        """Tell the robot the sensors were cleaned (resets the reminder, DP 114 -> ok).

        Same as ticking "Maintenance completed." under Sensors Status in the app.
        Only call this after actually cleaning them.
        """
        self._request(CMD_SENSORS_CLEANED, CMD_MAINTENANCE_REPLY, timeout)

    def battery(self) -> int | None:
        return self.status().get(DP_BATTERY)

    def work_state(self) -> str | None:
        return self.status().get(DP_WORK_STATE)

    def _rooms_request(self, payload: bytes, timeout: float) -> bytes:
        """Send a 0x94 sub-command on DP 119 and return the robot's 0x95 reply."""
        return self._request(payload, CMD_ROOMS_REPLY, timeout)

    def _request(self, payload: bytes, reply_cmd: int, timeout: float = 15.0) -> bytes:
        """Send a DP 119 sub-command and return the robot's reply (first byte reply_cmd).

        The robot normally answers in the set_value response itself; if it does
        not, fall back to waiting for an async push. byte[2] == 1 means success.
        """
        def is_reply(v) -> bool:
            raw = raw_decode(v)
            return bool(raw) and len(raw) >= 3 and raw[0] == reply_cmd

        resp = self.user_command(payload)
        dps = resp.get("dps", {}) if isinstance(resp, dict) else {}
        value = dps.get(DP_USER_COMMAND)
        if not is_reply(value):
            value = self.wait_for(DP_USER_COMMAND, is_reply, timeout)
        raw = raw_decode(value)
        if raw[2] != 1:
            raise RuntimeError(f"robot rejected request {payload.hex()}: {raw.hex()}")
        return raw

    def last_selection(self, timeout: float = 15.0) -> list[Room]:
        """Rooms of the last room-clean selection: DP119 '949902' -> '95 99 01 N (id mode)*N'.

        NOTE: this is only the previously *selected* rooms, not the full room table
        (the app reads that from map data). Names come from the config.
        """
        raw = self._rooms_request(bytes([CMD_ROOMS, 0x99, 0x02]), timeout)
        names = {r.room_id: r.name for r in self.rooms}
        out = []
        for i in range(raw[3]):
            rid, b1 = raw[4 + 2 * i], raw[5 + 2 * i]
            out.append(Room(rid, names.get(rid, ""), b1 & 0x0F, 0, bool(b1 & TWO_PASS)))
        return out

    def room(self, key: int | str) -> Room:
        for r in self.rooms:
            if r.room_id == key or (r.name and r.name.lower() == str(key).lower()):
                return r
        raise KeyError(f"unknown room {key!r}; known: {[(r.room_id, r.name) for r in self.rooms]}")

    def clean_rooms(self, selection: dict[int | str, str], two_pass: bool = False,
                    start: bool = True, timeout: float = 15.0) -> None:
        """Clean only the given rooms, each with its own mode.

        selection: {room_id_or_name: mode_name}, e.g. {"kitchen": "dry", 103: "eco"}
        Like the app, the full room table from the config is sent, with only the
        chosen rooms selected; unselected rooms keep their configured mode.
        """
        table = self.rooms
        if not table:
            raise RuntimeError("no rooms in config - add the full room table to hobot_config.json")
        chosen = {self.room(k).room_id: MODES[m] for k, m in selection.items()}
        body = bytearray([CMD_ROOMS, 0x99, 0x01, len(table)])
        for r in table:
            sel = r.room_id in chosen
            rec = Room(r.room_id, r.name, chosen.get(r.room_id, r.mode), r.mask,
                       two_pass if sel else r.two_pass)
            body += rec.record(sel)
        self._rooms_request(bytes(body), timeout)
        if start:
            self.start()


def _main(argv: list[str]) -> int:
    bot = LegeeD8.from_config()
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "status":
        dps = bot.status()
        if "--raw" in argv:
            print(json.dumps(dps, indent=2))
        else:
            for dp, code, pretty in decode_status(dps):
                print(f"{dp:>4}  {code:22s} {pretty}")
    elif cmd == "rooms":
        for r in bot.rooms:
            print(f"{r.room_id:4d}  {r.name or '?':15s} mode={MODE_NAMES.get(r.mode, r.mode)}"
                  f"{' x2' if r.two_pass else ''}")
    elif cmd == "alerts":
        found = bot.alerts()
        print("\n".join(f"! {a}" for a in found) if found else "all ok")
        return 2 if found else 0       # non-zero exit lets cron/scripts react
    elif cmd == "sensors-cleaned":
        bot.sensors_cleaned()
        print("sensor-cleaning reminder reset")
    elif cmd == "last":
        # what the robot has stored from the last room-clean selection
        for r in bot.last_selection():
            print(f"{r.room_id:4d}  {r.name or '?':15s} mode={MODE_NAMES.get(r.mode, r.mode)}"
                  f"{' x2' if r.two_pass else ''}")
    elif cmd == "mode" and len(argv) >= 3:
        bot.set_mode(argv[2])
        print("mode ->", argv[2])
    elif cmd == "clean" and len(argv) >= 3:
        # python hobot_api.py clean kitchen=dry 103=eco
        sel = {}
        for arg in argv[2:]:
            room, mode = arg.split("=")
            sel[int(room) if room.isdigit() else room] = mode
        bot.clean_rooms(sel)
        print("started", sel)
    else:
        print("usage: hobot-api status [--raw]")
        print("       hobot-api alerts     (exit 2 if anything needs attention)")
        print("       hobot-api sensors-cleaned   (reset reminder AFTER cleaning)")
        print("       hobot-api rooms      (table from your config)")
        print("       hobot-api last       (last selection, read from the robot)")
        print("       hobot-api clean <room>=<mode> ...")
        print("       hobot-api mode <auto|home|pause|stop|zone|...>")
        print("\nclean modes:", ", ".join(MODES))
        print("dp 3 modes:", ", ".join(DPS[DP_MODE]["range"][:15]))
        return 1
    return 0


def main() -> None:
    """Console-script entry point (`hobot-api ...`)."""
    import sys
    raise SystemExit(_main(["hobot-api", *sys.argv[1:]]))


if __name__ == "__main__":
    main()
