#!/usr/bin/env python3
"""eave-fx: a self-hosted effects engine for LIFX multizone lights.

Streams whole-strip frames to a LIFX multizone light (Permanent Outdoor, Z strips, Beam,
neon) over the LAN protocol, 12 times a second, so effects run smoothly and locally, with no
phone app and no cloud: twinkle, meteor, flame, candles, chase, glitter chase, fade, rainbow,
breathe, light show, wipe, scanner, ripple, marquee flash, waves, color-changing bulbs (cycle),
shuffle and static patterns.
Zones you mark as always-dark stay dark (for gaps, or windows you don't want lit).

Looks (an effect + colors + speed) live in looks.yaml, with a holiday calendar. You pick
them from Home Assistant (MQTT discovery: a "Look" select, brightness, status), from the
built-in web page, or from any dashboard that reads dashboard.json.

MQTT (base topic FX_TOPIC, default eaves/fx):
  set          JSON command: {"effect": "twinkle", "colors": [[255,150,190], "white", 2700],
               "brightness": 60, "speed": 1.0, "block": 3, "dark": [22, 30]}, {"effect": "stop"}, or
               {"effect": "white", "kelvin": 2700, "brightness": 80} (whole-strip white on the white LEDs)
  overlay      hold some zones at one color for a while, on top of the effect:
               {"zones": [0, 1, 2], "color": "white", "brightness": 100, "seconds": 300}, {"clear": true}
  look/set     a look name or id (the Look select in Home Assistant)
  white/set    {"kelvin": 2700, "brightness": 80}: plain white
  light/set    the Home Assistant light (JSON schema): {"state": "ON", "brightness": 60, "effect": "<look>"}
  speed/set    0.05-10, live (keeps the direction); crossfade/set seconds; dark/set "22, 30"
  settings/set {"dark": [22, 30], "crossfade": 1, "white_k": 2700, "brightness": 80}; settings is retained
  resume       turn back on with the last look or white that was on (after a person spotlight,
               or at sunset when the holiday looks are off)
  schedule/<id>/set  ON/OFF: turn a schedule on or off (a Home Assistant switch per schedule)
  schedule_skip/set  ON: skip the schedules for the rest of today; schedule_next is the next step
  holiday/start  start tonight's holiday look (for a sunset automation; not counted as a pick)
                (also the "Back to tonight's look" button in Home Assistant)
  brightness/set   1-100 (direct mode)
  state        retained JSON of the running command (effect "off" when idle)
  look         retained name of the running look
  holiday      retained {"holiday": ..., "look": ...}: tonight's look from the calendar
  status       retained "online" / "offline" (last will)
  request      FX_LOOK_MODE=homeassistant only: published instead of starting a look, so a
               Home Assistant automation can run it (see homeassistant/README.md)

HTTP (FX_HTTP_PORT, default 8787):
  GET  /                    web page: live view of the strip and every look, by group
  GET  /dashboard.json      status widget: current look, frame rate, strip power, recent looks
  GET  /frame.json, /looks.json   what the page polls
  POST /looks/<id>, /actions/<id>  start a look (only from FX_HTTP_ACTION_HOSTS, if set)
  POST /custom              start any movement with your own colors (JSON: effect, colors, speed, block, base)
  POST /tonight             back to tonight's holiday look (not counted as a pick)
  POST /stars/<id>          star / unstar a look
  POST /tweak               change the running look live (JSON: any of effect, colors, speed, block, blend,
                            brightness, name); a new movement starts it
  POST /mylooks             save a look to My looks (JSON: name, effect, colors, ...); /mylooks/<id>/delete
  POST /settings            JSON: dark (zone list), crossfade (s), white_k, brightness; kept in FX_STATE
  POST /resume              back on with the last look or white that was on
  POST /white?kelvin=2700&brightness=80, /brightness?value=60
  GET  /healthz

Colors: [r,g,b] (0-255), "white" (soft mixed white that sits well next to colors), or a
kelvin number (true white when every zone is white).

Quick test without MQTT:
  python eave_fx.py --host 192.168.1.50 --query
  python eave_fx.py --host 192.168.1.50 --test twinkle --seconds 20 --colors '[2700]'
"""
import argparse
import asyncio
import collections
import colorsys
import json
import logging
import math
import os
import random
import re
import socket
import struct
import threading
import time

log = logging.getLogger("eave_fx")

# ----------------------------------------------------------------------------- LIFX LAN

LIFX_PORT = 56700
MAX_ZONES_PER_PACKET = 82
SOURCE = random.randint(2, 0xFFFFFFFF)

GET_EXTENDED_COLOR_ZONES = 511
STATE_EXTENDED_COLOR_ZONES = 512
SET_EXTENDED_COLOR_ZONES = 510
SET_MULTIZONE_EFFECT = 508


def lifx_packet(ptype, payload=b"", seq=0, res_required=False):
    """LIFX LAN header (36 bytes) + payload. Tagged with an all-zero target so the light
    accepts it on unicast without knowing its MAC."""
    size = 36 + len(payload)
    flags = 1024 | (1 << 12) | (1 << 13)  # protocol 1024, addressable, tagged
    frame = struct.pack("<HHI", size, flags, SOURCE)
    addr = b"\x00" * 8 + b"\x00" * 6 + struct.pack("<BB", 1 if res_required else 0, seq & 0xFF)
    proto = struct.pack("<QHH", 0, ptype, 0)
    return frame + addr + proto + payload


def set_extended_color_zones(index, colors, duration_ms, apply):
    """colors: list of (h, s, b, k) as 0..65535 ints (k in kelvin). apply: 0 no, 1 yes."""
    body = b"".join(struct.pack("<HHHH", *c) for c in colors)
    body += b"\x00" * (8 * (MAX_ZONES_PER_PACKET - len(colors)))
    return lifx_packet(SET_EXTENDED_COLOR_ZONES,
                       struct.pack("<IBHB", int(duration_ms), apply, index, len(colors)) + body)


SET_LIGHT_POWER = 117


def set_light_power(on, duration_ms=1000):
    """SetLightPower: switch the whole light on or off (fades over duration_ms)."""
    return lifx_packet(SET_LIGHT_POWER, struct.pack("<HI", 65535 if on else 0, int(duration_ms)))


SET_COLOR = 102
SET_COLOR_ZONES = 501


def set_color(h, s, b, k, duration_ms=1000):
    """SetColor: the whole light at once (h, s, b 0..65535, k kelvin). For white (s=0) this is
    what switches on the strip's dedicated white LEDs; per-zone white doesn't."""
    return lifx_packet(SET_COLOR, struct.pack("<BHHHHI", 0, int(h), int(s), int(b), int(k), int(duration_ms)))


def set_color_zones(start, end, h, s, b, k, duration_ms=0, apply=1):
    """SetColorZones: zones start..end (inclusive) to one color."""
    return lifx_packet(SET_COLOR_ZONES, struct.pack("<BBHHHHIB", start, end, int(h), int(s), int(b), int(k),
                                                    int(duration_ms), apply))


def zone_runs(zones):
    """[1, 2, 3, 7] -> [(1, 3), (7, 7)]"""
    runs = []
    for z in sorted(set(zones)):
        if runs and z == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], z)
        else:
            runs.append((z, z))
    return runs


def stop_firmware_effect():
    """SetMultiZoneEffect type OFF: ends a firmware Move started from Home Assistant."""
    return lifx_packet(SET_MULTIZONE_EFFECT, struct.pack("<IBHIQII", 0, 0, 0, 0, 0, 0, 0) + b"\x00" * 32)


GET_POWER = 20
STATE_POWER = 22


def lifx_query(host, ptype, reply_type, timeout=2.0):
    """Send one Get* packet and return the payload of the matching State* reply (or None)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(lifx_packet(ptype, res_required=True), (host, LIFX_PORT))
        end = time.time() + timeout
        while time.time() < end:
            data, _ = s.recvfrom(2048)
            if len(data) >= 36 and struct.unpack_from("<H", data, 32)[0] == reply_type:
                return data[36:]
    except OSError:
        return None
    finally:
        s.close()
    return None


def query_zone_count(host, timeout=2.0):
    data = lifx_query(host, GET_EXTENDED_COLOR_ZONES, STATE_EXTENDED_COLOR_ZONES, timeout)
    return struct.unpack_from("<H", data, 0)[0] if data and len(data) >= 2 else None


def query_power(host, timeout=1.5):
    """True (on) / False (off) / None (no answer)."""
    data = lifx_query(host, GET_POWER, STATE_POWER, timeout)
    return (struct.unpack_from("<H", data, 0)[0] > 0) if data and len(data) >= 2 else None


def read_strip(host, timeout=0.6):
    """What the strip is showing right now: list of (h, s, v, k) per zone (0..1 floats), or None.
    The light answers GetExtendedColorZones with one StateExtendedColorZones per 82 zones."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    zones, total = {}, None
    try:
        s.sendto(lifx_packet(GET_EXTENDED_COLOR_ZONES, res_required=True), (host, LIFX_PORT))
        end = time.time() + timeout
        while time.time() < end and (total is None or len(zones) < total):
            data, _ = s.recvfrom(2048)
            if len(data) < 41 or struct.unpack_from("<H", data, 32)[0] != STATE_EXTENDED_COLOR_ZONES:
                continue
            total, index, count = struct.unpack_from("<HHB", data, 36)
            for i in range(count):
                h, sat, b, k = struct.unpack_from("<HHHH", data, 41 + 8 * i)
                zones[index + i] = (h / 65535, sat / 65535, b / 65535, k or 3500)
    except OSError:
        pass
    finally:
        s.close()
    if not total or len(zones) < total:
        return None
    return [zones[i] for i in range(total)]


def kelvin_rgb(k):
    """Approximate color of a kelvin white (for previews)."""
    t = max(1000, min(40000, k)) / 100
    r = 255 if t <= 66 else 329.7 * (t - 60) ** -0.1332
    g = 99.47 * math.log(t) - 161.12 if t <= 66 else 288.12 * (t - 60) ** -0.0755
    b = 255 if t >= 66 else (0 if t <= 19 else 138.52 * math.log(t - 10) - 305.04)
    return [max(0, min(255, int(x))) for x in (r, g, b)]


def hsvk_hex(h, s, v, k):
    """(h, s, v, k) -> '#rrggbb' as the eye roughly sees it (for previews)."""
    if s < 0.02:
        rgb = kelvin_rgb(k)
    else:
        r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, 1.0)
        w = kelvin_rgb(k) if s < 0.5 else [255, 255, 255]
        rgb = [int((x * 255) * s + wv * (1 - s)) for x, wv in zip((r, g, b), w)]
    vv = max(0.0, min(1.0, v)) ** 0.6  # LEDs look brighter than their level
    return "#%02x%02x%02x" % tuple(int(c * vv) for c in rgb)


# ----------------------------------------------------------------------------- looks

# Built-in looks. In direct mode "normal" is a plain warm white (FX_WHITE_K) and "off" switches
# the light off; in homeassistant mode they ask Home Assistant (request) instead.
BUILTIN_LOOKS = [
    {"id": "normal", "name": "Normal (white)", "group": "White", "icon": "mdi:home-lightbulb",
     "swatch": ["#fff4e6"], "request": {"script": "eave_restore"}},
    {"id": "off", "name": "Lights off", "group": "White", "icon": "mdi:lightbulb-off",
     "swatch": ["#333333"], "request": {"script": "off"}, "confirm": "Turn the eave lights off?", "style": "danger"},
]


def _special_day(year, word):
    import datetime
    if word == "easter":  # Anonymous Gregorian algorithm
        a, b, c = year % 19, year // 100, year % 100
        d, e = b // 4, b % 4
        g = (8 * b + 13) // 25
        h = (19 * a + b - d - g + 15) % 30
        i, k = c // 4, c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 19 * l) // 433
        month = (h + l - 7 * m + 90) // 25
        return datetime.date(year, month, (h + l - 7 * m + 33 * month + 19) % 32)
    if word == "thanksgiving":  # 4th Thursday of November
        first = datetime.date(year, 11, 1)
        return first + datetime.timedelta(days=(3 - first.weekday()) % 7 + 21)
    raise ValueError(word)


def _cal_date(year, spec):
    import datetime
    spec = str(spec).strip().lower()
    m = re.fullmatch(r"(easter|thanksgiving)\s*([+-]\s*\d+)?", spec)
    if m:
        return _special_day(year, m.group(1)) + datetime.timedelta(days=int((m.group(2) or "0").replace(" ", "")))
    mm, dd = (int(x) for x in spec.split("-"))
    return datetime.date(year, mm, dd)


MY_LOOKS = "My looks"


class Looks:
    """looks.yaml: the looks, the dashboard favorites and the holiday calendar."""

    def __init__(self, path=None):
        self.path, self.looks, self.favorites, self.calendar, self.error = path, [], [], [], None
        if path:
            try:
                import yaml
                with open(path, encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                self.looks = [dict(l) for l in data.get("looks") or [] if l.get("id") and l.get("name") and l.get("effect")]
                self.favorites = [str(x) for x in data.get("favorites") or []]
                self.calendar = list(data.get("calendar") or [])
            except Exception as exc:  # keep running without looks
                self.error = f"{type(exc).__name__}: {exc}"
                log.error("looks: %s", self.error)
        self.mine = []
        self.rotation = {}
        self._index()
        log.info("looks: %d from %s", len(self.looks), path)

    def _index(self):
        self.all = BUILTIN_LOOKS + self.mine + self.looks
        self.by_id = {l["id"]: l for l in self.all}
        self.by_name = {l["name"].lower(): l for l in self.all}

    def set_mine(self, mine):
        """Looks saved from the web page (State "mine"), shown first as "My looks"."""
        self.mine = [dict(l, group=MY_LOOKS) for l in mine or [] if l.get("id") and l.get("name") and l.get("effect")]
        self._index()

    def set_rotation(self, rotation):
        """Holiday rotations changed on the web page (State "rotation"): {holiday name: [look ids]}."""
        self.rotation = {str(k): [str(x) for x in v] for k, v in (rotation or {}).items() if isinstance(v, list)}

    def entry_ids(self, entry):
        """The holiday's looks: the web page's rotation if it set one, else looks.yaml's. Only looks
        that exist."""
        ids = self.rotation.get(entry.get("name"))
        if ids is None:
            ids = entry.get("looks") or []
        return [x for x in ids if self.find(x)]

    def holidays(self, today=None):
        """Every calendar entry with its current or next dates: [{name, start, end, active, days,
        looks, default, edited}], in calendar order."""
        import datetime
        today = today or datetime.date.today()
        out = []
        for entry in self.calendar:
            rng = None
            for y in (today.year - 1, today.year, today.year + 1):
                try:
                    a, b = _cal_date(y, entry["from"]), _cal_date(y, entry["to"])
                except Exception:
                    break
                if b < a:  # wraps the new year
                    b = _cal_date(y + 1, entry["to"])
                if b >= today:
                    rng = (a, b)
                    break
            if not rng:
                continue
            a, b = rng
            out.append({"name": entry.get("name"), "start": a.isoformat(), "end": b.isoformat(),
                        "active": a <= today <= b, "days": max(0, (a - today).days),
                        "looks": self.entry_ids(entry),
                        "default": [x for x in entry.get("looks") or [] if self.find(x)],
                        "edited": entry.get("name") in self.rotation})
        return out

    def find(self, key):
        key = str(key or "").strip()
        return self.by_id.get(key) or self.by_name.get(key.lower())

    @staticmethod
    def request(look):
        """What to ask Home Assistant for, to start this look."""
        if "request" in look:
            return look["request"]
        v = {k: look[k] for k in ("effect", "colors", "block", "speed", "brightness") if k in look}
        v["name"] = look["name"]
        return {"script": "eave_fx", "variables": v}

    def holiday(self, day=None):
        """(calendar entry name, [look ids]) for the given date (default today), or (None, [])."""
        import datetime
        day = day or datetime.date.today()
        for entry in self.calendar:
            try:
                a, b = _cal_date(day.year, entry["from"]), _cal_date(day.year, entry["to"])
                hit = a <= day <= b if a <= b else (day >= a or day <= b)  # ranges can wrap the new year
            except Exception as exc:
                log.warning("calendar entry %r: %s", entry.get("name"), exc)
                continue
            if hit:
                ids = self.entry_ids(entry)
                if ids:
                    return entry.get("name"), ids
        return None, []

    def tonight(self, day=None):
        """(calendar entry name, look) by simple rotation, or (None, None). The engine uses
        State.tonight, which weighs the draw by stars and picks."""
        import datetime
        day = day or datetime.date.today()
        for entry in self.calendar:
            try:
                a, b = _cal_date(day.year, entry["from"]), _cal_date(day.year, entry["to"])
                hit = a <= day <= b if a <= b else (day >= a or day <= b)  # ranges can wrap the new year
            except Exception as exc:
                log.warning("calendar entry %r: %s", entry.get("name"), exc)
                continue
            if hit:
                ids = self.entry_ids(entry)
                if ids:
                    return entry.get("name"), self.find(ids[day.toordinal() % len(ids)])  # take turns, night by night
        return None, None


class State:
    """What the household likes: starred looks, how often each look was picked by hand, and the
    looks drawn for recent holiday nights. Kept in a small JSON file (FX_STATE)."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"stars": [], "picks": {}, "nights": [], "mine": [], "settings": {}, "last_on": None,
                     "schedules": [], "schedule_skip": None, "schedule_fired": [], "rotation": {}}
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    saved = json.load(f)
                self.data.update({k: saved[k] for k in self.data if k in saved})
            except Exception as exc:
                log.error("state %s: %s (starting fresh)", path, exc)

    def save(self):
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as exc:
            log.error("can't save state to %s: %s", self.path, exc)

    def starred(self, lid):
        return lid in self.data["stars"]

    def toggle_star(self, lid):
        """-> True if the look is starred now."""
        with self.lock:
            stars = self.data["stars"]
            if lid in stars:
                stars.remove(lid)
            else:
                stars.append(lid)
            self.save()
            return lid in stars

    def pick(self, lid):
        with self.lock:
            self.data["picks"][lid] = self.data["picks"].get(lid, 0) + 1
            self.save()

    def picks(self, lid):
        return int(self.data["picks"].get(lid, 0))

    def weight(self, lid):
        """Tickets in the holiday draw: 1, +1 per hand pick (up to +10), +5 when starred."""
        return 1 + min(self.picks(lid), 10) + (5 if self.starred(lid) else 0)

    def tonight(self, looks, day=None):
        """(holiday name, look) for the date: a draw weighted by stars and picks, made once per day
        and kept (so picking looks during the evening doesn't change it), and not a repeat of the
        last two nights when there's a choice. (None, None) when it's no holiday."""
        import datetime
        day = day or datetime.date.today()
        name, ids = looks.holiday(day)
        if not ids:
            return None, None
        key = day.isoformat()
        with self.lock:
            nights = [n for n in self.data["nights"] if isinstance(n, list) and len(n) == 2]
            for d, lid in nights:
                if d == key and lid in ids:
                    return name, looks.find(lid)
            recent = [lid for d, lid in sorted(nights) if d < key][-2:]
            pool = [x for x in ids if x not in recent] or ids
            lid = random.Random(day.toordinal()).choices(pool, weights=[self.weight(x) for x in pool])[0]
            nights = [n for n in nights if n[0] != key] + [[key, lid]]
            self.data["nights"] = sorted(nights)[-14:]
            self.save()
        return name, looks.find(lid)

    def pick_tonight(self, lid, day=None):
        """Make a look tonight's holiday look (replaces the draw for the date)."""
        import datetime
        key = (day or datetime.date.today()).isoformat()
        with self.lock:
            nights = [n for n in self.data["nights"] if isinstance(n, list) and len(n) == 2 and n[0] != key]
            self.data["nights"] = sorted(nights + [[key, lid]])[-14:]
            self.save()

    def save_mine(self, look):
        """Save (or replace, by name) a look made on the web page. -> the saved look."""
        with self.lock:
            mine = [l for l in self.data["mine"] if l.get("name", "").lower() != look["name"].lower()]
            old = next((l for l in self.data["mine"] if l.get("name", "").lower() == look["name"].lower()), None)
            if old:
                lid = old["id"]
            else:
                slug = re.sub(r"[^a-z0-9]+", "-", look["name"].lower()).strip("-")[:30] or "look"
                lid, n = "my-" + slug, 2
                while any(l["id"] == lid for l in mine):
                    lid, n = f"my-{slug}-{n}", n + 1
            saved = dict(look, id=lid)
            mine.append(saved)
            self.data["mine"] = mine
            self.save()
            return saved

    def delete_mine(self, lid):
        with self.lock:
            before = len(self.data["mine"])
            self.data["mine"] = [l for l in self.data["mine"] if l.get("id") != lid]
            if lid in self.data["stars"]:
                self.data["stars"].remove(lid)
            self.save()
            return len(self.data["mine"]) < before

    def set_settings(self, st):
        with self.lock:
            self.data["settings"] = {**self.data["settings"], **st}
            self.save()

    def set_last_on(self, cmd):
        with self.lock:
            if cmd != self.data.get("last_on"):
                self.data["last_on"] = cmd
                self.save()

    def favorites(self, looks, limit=8):
        """Starred looks, then the most-picked ones (2+ picks), then looks.yaml's favorites."""
        top = sorted((lid for lid, n in self.data["picks"].items() if n >= 2), key=lambda x: -self.picks(x))
        out = []
        for lid in list(self.data["stars"]) + top + list(looks.favorites):
            if lid not in out and looks.find(lid):
                out.append(lid)
        out = out[:limit]
        if "off" in looks.favorites and "off" not in out and out:
            out[-1] = "off"  # keep a way to switch off on the widget
        return out


# ----------------------------------------------------------------------------- colors

def parse_color(c):
    """-> (h 0..1, s 0..1, kelvin, value 0..1). The effect's brightness is scaled by the color's own
    value, so a dark red (#800000) is half as bright as red and black stays off."""
    if isinstance(c, str):  # "white": soft mixed white, same as the HA looks
        return (120 / 360, 0.10, 3500, 1.0)
    if isinstance(c, (int, float)):  # kelvin: true white
        return (0.0, 0.0, max(1500, min(9000, int(c))), 1.0)
    r, g, b = (max(0, min(255, int(v))) / 255 for v in c[:3])
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    return (h, s, 3500, v)


def color_hex(c):
    h, s, k, v = parse_color(c)
    return hsvk_hex(h, s, v, k)


def mix(a, b, f):
    """Blend two (h, s, k) or (h, s, k, value) colors; hue takes the short way round."""
    dh = ((b[0] - a[0] + 0.5) % 1.0) - 0.5
    if a[1] < 0.02:
        h = b[0]
    elif b[1] < 0.02:
        h = a[0]
    else:
        h = (a[0] + dh * f) % 1.0
    out = (h, a[1] + (b[1] - a[1]) * f, int(a[2] + (b[2] - a[2]) * f))
    if len(a) > 3 and len(b) > 3:
        out += (a[3] + (b[3] - a[3]) * f,)
    return out


def to_hsbk(h, s, v, k):
    return (int((h % 1.0) * 65535), int(max(0, min(1, s)) * 65535),
            int(max(0, min(1, v)) * 65535), int(k))


# ----------------------------------------------------------------------------- effects
# Each effect is a class with frame(t, dt) -> list of (h, s, v, k) per zone (v 0..1).

class Effect:
    # PHASE: the movement is a function of t * rate(), so a live speed change can keep the strip
    # where it is (the engine rescales time) instead of jumping.
    PHASE = False
    BLEND = 0.0  # default blend between color blocks (0 crisp .. 1 a smooth gradient)

    def __init__(self, n, cmd):
        self.n = n
        self.update(cmd)

    def update(self, cmd):
        """Take new settings (colors, brightness, speed, block, blend) without restarting."""
        self.cmd = cmd
        cols = cmd.get("colors") or [[255, 180, 120]]
        self.pal = [parse_color(c) for c in cols]
        self.bri = max(0.0, min(1.0, float(cmd.get("brightness", 80)) / 100))
        self.speed = float(cmd.get("speed", 1.0))
        self.block = max(1, int(cmd.get("block", 3)))
        b = cmd.get("blend")
        self.blend = max(0.0, min(1.0, float(self.BLEND if b is None else b)))

    def rate(self):
        """What t is multiplied by in the movement (for keeping the phase on a speed change)."""
        return abs(self.speed)

    def pattern(self, i, offset=0.0):
        x = (i + offset) / self.block
        k = int(math.floor(x))
        a = self.pal[k % len(self.pal)]
        if self.blend <= 0 or len(self.pal) < 2:
            return a
        f = (x - k - (1 - self.blend)) / self.blend  # the last `blend` of each block blends into the next
        if f <= 0:
            return a
        return mix(a, self.pal[(k + 1) % len(self.pal)], min(1.0, f))


class Static(Effect):
    def frame(self, t, dt):
        return [(p[0], p[1], self.bri * p[3], p[2]) for p in map(self.pattern, range(self.n))]


class Chase(Effect):
    """Pattern scrolls smoothly. speed = zones per second (negative reverses)."""
    PHASE = True
    BLEND = 0.2  # crisp blocks, soft edge

    def rate(self):
        return self.speed

    def frame(self, t, dt):
        off = t * self.speed * 4  # speed 1.0 = 4 zones/s
        out = []
        for i in range(self.n):
            c = self.pattern(i, off)
            out.append((c[0], c[1], self.bri * c[3], c[2]))
        return out


class Fade(Effect):
    """Whole strip drifts through the palette. speed 1.0 = 4 s per color."""
    PHASE = True

    def rate(self):
        return max(0.05, self.speed)

    def frame(self, t, dt):
        per = 4.0 / max(0.05, self.speed)
        x = t / per
        a = self.pal[int(x) % len(self.pal)]
        b = self.pal[(int(x) + 1) % len(self.pal)]
        f = x - int(x)
        f = f * f * (3 - 2 * f)
        c = mix(a, b, f)
        return [(c[0], c[1], self.bri * c[3], c[2])] * self.n


class Twinkle(Effect):
    """Base pattern with random lights flashing bright and fading out.
    speed 1.0 = about 10 new sparkles per second across the strip."""
    def __init__(self, n, cmd):
        self.level = [0.0] * n
        super().__init__(n, cmd)

    def update(self, cmd):
        super().update(cmd)
        self.base = min(self.bri, 0.6) * 0.55
        self.peak = max(self.bri, 0.85)

    def frame(self, t, dt):
        decay = math.exp(-dt / 0.45)
        self.level = [l * decay for l in self.level]
        for _ in range(int(self.speed * 10 * dt + random.random())):
            self.level[random.randrange(self.n)] = 1.0
        out = []
        for i in range(self.n):
            h, s, k, pv = self.pattern(i)
            l = self.level[i]
            out.append((h, s * (1 - 0.6 * l), (self.base + (self.peak - self.base) * l) * pv, k))
        return out


class Meteor(Effect):
    """Bright heads with fading tails shooting along the strip, colors from the palette.
    speed 1.0 = 20 zones per second."""
    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        self.trail = [(0.0, 0.0, 0.0, 3500)] * n
        self.meteors = []
        self.next = 0.0

    def frame(self, t, dt):
        fade = math.exp(-dt / 0.35)
        trail = [(h, s, v * fade * (0.7 + 0.3 * random.random()), k) for h, s, v, k in self.trail]
        back = self.speed < 0  # negative speed: meteors come in from the far end
        if t >= self.next:
            c = random.choice(self.pal)
            self.meteors.append([self.n + 3.0 if back else -3.0, c])
            self.next = t + random.uniform(0.8, 2.2) / max(0.2, abs(self.speed))
        v_zps = 20 * self.speed
        for m in self.meteors:
            start = m[0]
            m[0] += v_zps * dt
            lo, hi = (m[0], start) if back else (start, m[0])
            for z in range(int(max(0, math.ceil(lo) if back else lo)), int(min(self.n, hi + 1))):
                trail[z] = (m[1][0], m[1][1], self.bri * m[1][3], m[1][2])
        self.meteors = [m for m in self.meteors if -3 < m[0] < self.n + 3]
        self.trail = trail
        return [(h, s * (0.8 if v > self.bri * 0.9 else 1.0), v, k) for h, s, v, k in trail]


class Flame(Effect):
    """Fire along the eaves: reds/oranges/yellows with flickering heat."""
    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        self.heat = [random.random() for _ in range(n)]
        self.target = list(self.heat)

    def frame(self, t, dt):
        k = 1 - math.exp(-dt / (0.18 / max(0.2, self.speed)))
        out = []
        for i in range(self.n):
            if random.random() < 3.0 * dt * self.speed:
                self.target[i] = random.random() ** 1.5
            self.heat[i] += (self.target[i] - self.heat[i]) * k
            x = self.heat[i]
            hue = 0.005 + 0.10 * x  # deep red -> yellow
            out.append((hue, 1.0 - 0.25 * x, self.bri * (0.25 + 0.75 * x), 3500))
        return out


class Flicker(Effect):
    """Candle-like warm light: steady glow with random soft dips. Uses the first color
    (default 2200 K)."""
    def __init__(self, n, cmd):
        self.v = [1.0] * n
        self.target = [1.0] * n
        super().__init__(n, cmd)

    def update(self, cmd):
        super().update(cmd if cmd.get("colors") else dict(cmd, colors=[2200]))

    def frame(self, t, dt):
        k = 1 - math.exp(-dt / 0.12)
        out = []
        for i in range(self.n):
            if random.random() < 2.5 * dt * self.speed:
                self.target[i] = random.uniform(0.45, 1.0) if random.random() < 0.6 else 1.0
            self.v[i] += (self.target[i] - self.v[i]) * k
            h, s, kel, pv = self.pattern(i)
            out.append((h, s, self.bri * self.v[i] * pv, kel))
        return out


class Rainbow(Effect):
    """Rainbow flowing along the strip. speed 1.0 = one full cycle every 10 s."""
    PHASE = True

    def rate(self):
        return self.speed

    def frame(self, t, dt):
        spread = 1.0 / max(1.0, float(self.cmd.get("spread", 60)))
        return [((t * self.speed / 10 + i * spread) % 1.0, 1.0, self.bri, 3500) for i in range(self.n)]


class Breathe(Effect):
    """Pattern slowly brightening and dimming. speed 1.0 = 6 s per breath."""
    PHASE = True

    def rate(self):
        return self.speed

    def frame(self, t, dt):
        f = 0.5 - 0.5 * math.cos(2 * math.pi * t * self.speed / 6)
        v = self.bri * (0.15 + 0.85 * f)
        return [(p[0], p[1], v * p[3], p[2]) for p in map(self.pattern, range(self.n))]


class Show(Effect):
    """Old-style light show: the pattern fades in, holds, fades out, then comes back shifted to
    the next colors. speed 1.0 = 6 s per cycle."""
    PHASE = True

    def rate(self):
        return max(0.05, self.speed)

    def frame(self, t, dt):
        cyc = 6.0 / max(0.05, self.speed)
        k = int(t / cyc)
        u = (t % cyc) / cyc
        if u < 0.25:
            f = u / 0.25
        elif u < 0.5:
            f = 1.0
        elif u < 0.75:
            f = 1 - (u - 0.5) / 0.25
        else:
            f = 0.0
        f = f * f * (3 - 2 * f)
        out = []
        for i in range(self.n):
            h, s, kel, pv = self.pal[(int(i / self.block) + k) % len(self.pal)]
            out.append((h, s, self.bri * f * pv, kel))
        return out


class Wipe(Effect):
    """Each palette color sweeps along the strip over the last one, holds, then the next.
    speed 1.0 = 24 zones per second, 1.5 s hold. Negative speed wipes from the far end."""
    PHASE = True

    def frame(self, t, dt):
        v = 24 * max(0.05, abs(self.speed))
        cyc = (self.n + 4) / v + 1.5
        k, u = int(t / cyc), t % cyc
        head = u * v
        new, old = self.pal[k % len(self.pal)], self.pal[(k - 1) % len(self.pal)]
        out = []
        for i in range(self.n):
            pos = i if self.speed >= 0 else self.n - 1 - i
            f = max(0.0, min(1.0, head - pos))  # one-zone soft edge
            c = mix(old, new, f)
            out.append((c[0], c[1], self.bri * c[3], c[2]))
        return out


class Scanner(Effect):
    """A bright comet bouncing end to end over a dim pattern; it takes the next color each pass.
    speed 1.0 = 30 zones per second."""
    PHASE = True

    def frame(self, t, dt):
        v = 30 * max(0.05, abs(self.speed))
        span = max(1, self.n - 1)
        x = (t * v) % (2 * span)
        k = int(t * v / span)
        head = x if x <= span else 2 * span - x
        hc = self.pal[k % len(self.pal)]
        out = []
        for i in range(self.n):
            d = abs(i - head)
            glow = math.exp(-d / 2.5) if d < 14 else 0.0
            c = mix(self.pattern(i), hc, glow)
            out.append((c[0], c[1], self.bri * (0.2 + 0.8 * glow) * c[3], c[2]))
        return out


class Glitter(Chase):
    """The chase, with white glints sparkling over it. speed 1.0 = 4 zones/s, ~8 glints/s."""
    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        self.glint = [0.0] * n

    def frame(self, t, dt):
        base = super().frame(t, dt)
        decay = math.exp(-dt / 0.25)
        self.glint = [g * decay for g in self.glint]
        for _ in range(int(8 * max(0.2, abs(self.speed)) * dt + random.random())):
            self.glint[random.randrange(self.n)] = 1.0
        out = []
        for (h, s, v, k), g in zip(base, self.glint):
            out.append((h, s * (1 - g), v + (max(v, 0.9) - v) * g, k))
        return out


class Ripple(Effect):
    """Drops land at random spots and spread out as rings of color over a dim pattern.
    speed 1.0 = a new drop about every 0.8 s, rings move 18 zones/s."""
    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        self.drops = []  # [center, start time, color]
        self.next = 0.0

    def frame(self, t, dt):
        sp = max(0.1, abs(self.speed))
        if t >= self.next:
            self.drops.append([random.uniform(0, self.n), t, random.choice(self.pal)])
            self.next = t + random.uniform(0.4, 1.2) / sp
        self.drops = [d for d in self.drops if t - d[1] < 2.5 / sp]
        out = []
        for i in range(self.n):
            col, lvl = self.pattern(i), 0.15
            for c0, t0, dc in self.drops:
                age = (t - t0) * sp
                r = age * 18
                ring = math.exp(-((abs(i - c0) - r) ** 2) / 4.0) * max(0.0, 1 - age / 2.5)
                if ring > 0.02:
                    col = mix(col, dc, min(1.0, ring * 1.5))
                    lvl = max(lvl, ring)
            out.append((col[0], col[1], self.bri * lvl * col[3], col[2]))
        return out


class Marquee(Effect):
    """Classic flashing Christmas lights: alternate blocks blink on and off in turn, with a
    quick soft edge. speed 1.0 = 2 flashes per second."""
    PHASE = True

    def frame(self, t, dt):
        rate = 2 * max(0.05, abs(self.speed))
        ph = t * rate
        k, u = int(ph), ph - int(ph)
        f = min(1.0, u / 0.12)  # fast fade in
        out = []
        for i in range(self.n):
            g = int(i / self.block)
            on = (g + k) % 2 == 0
            was = (g + k - 1) % 2 == 0
            lvl = (f if on else 1 - f) if on != was else (1.0 if on else 0.0)
            h, s, kel, pv = self.pattern(i)
            out.append((h, s, self.bri * (0.06 + 0.94 * lvl) * pv, kel))
        return out


class Wave(Effect):
    """Brightness rolls along the strip in waves over the pattern (the "in waves" mode of
    old light controllers). speed 1.0 = 10 zones/s, waves 24 zones apart."""
    PHASE = True

    def rate(self):
        return self.speed

    def frame(self, t, dt):
        out = []
        for i in range(self.n):
            w = 0.5 + 0.5 * math.sin(2 * math.pi * (i - t * 10 * self.speed) / 24)
            h, s, kel, pv = self.pattern(i)
            out.append((h, s, self.bri * (0.08 + 0.92 * w * w) * pv, kel))
        return out


class Cycle(Effect):
    """Old-style color-changing bulbs: every bulb fades through the colors, one step ahead of its
    neighbor, so side-by-side bulbs never match. Holds each color, then blends to the next.
    speed 1.0 = 3 s per color."""
    PHASE = True

    def frame(self, t, dt):
        per = 3.0 / max(0.05, abs(self.speed))
        n = len(self.pal)
        out = []
        for i in range(self.n):
            x = t / per + (i // self.block)
            k = int(math.floor(x))
            u = x - k
            f = max(0.0, (u - 0.55) / 0.45)  # hold, then fade
            f = f * f * (3 - 2 * f)
            c = mix(self.pal[k % n], self.pal[(k + 1) % n], f)
            out.append((c[0], c[1], self.bri * c[3], c[2]))
        return out


class Shuffle(Effect):
    """Random bulbs fade to a new color, never the same as their neighbors'.
    speed 1.0 = about 6 bulbs a second."""
    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        m = len(self.pal)
        # Start already shuffled: random colors, each different from the bulb before it.
        self.idx = []
        for i in range(n):
            prev = self.idx[i - 1] if i else None
            self.idx.append(random.choice([k for k in range(m) if k != prev] or [0]))
        self.src = [self.pal[k] for k in self.idx]
        self.f = [1.0] * n

    def update(self, cmd):
        super().update(cmd)
        if hasattr(self, "idx"):  # live color change: keep every bulb on a color that still exists
            self.idx = [k % len(self.pal) for k in self.idx]

    def frame(self, t, dt):
        m = len(self.pal)
        for i in range(self.n):
            if self.f[i] < 1.0:
                self.f[i] = min(1.0, self.f[i] + dt / 0.5)
        if m > 1:
            for _ in range(int(6 * max(0.1, abs(self.speed)) * dt + random.random())):
                i = random.randrange(self.n)
                if self.f[i] < 1.0:
                    continue
                near = {self.idx[j] for j in (i - 1, i + 1) if 0 <= j < self.n} | {self.idx[i]}
                choices = [k for k in range(m) if k not in near] or [k for k in range(m) if k != self.idx[i]]
                self.src[i] = self.pal[self.idx[i]]
                self.idx[i] = random.choice(choices)
                self.f[i] = 0.0
        out = []
        for i in range(self.n):
            f = self.f[i] * self.f[i] * (3 - 2 * self.f[i])
            c = mix(self.src[i], self.pal[self.idx[i]], f)
            out.append((c[0], c[1], self.bri * c[3], c[2]))
        return out


class Fireworks(Effect):
    """Rockets streak a few zones along the dark eaves and burst: a white flash, then sparks in the
    palette's colors fly out both ways, slow down, crackle and fade. About every 30 s a finale
    fires a rapid volley. speed 1.0 = about one burst a second."""
    WHITE = (0.0, 0.0, 5500, 1.0)

    def __init__(self, n, cmd):
        super().__init__(n, cmd)
        self.rockets = []  # [launch time, pos, velocity, zones left to fly]
        self.sparks = []   # [pos, velocity, life 1..0, fade per s, color]
        self.next = 0.0
        self.finale = None

    def launch(self, at):
        back = random.random() < 0.5
        self.rockets.append([at, random.uniform(0, self.n - 1), -30.0 if back else 30.0,
                             random.uniform(3, 9)])

    def burst(self, pos):
        big = random.random() < 0.3
        colors = random.sample(self.pal, min(len(self.pal), 2 if big else 1))
        for dz in (-2, -1, 0, 1, 2):  # the flash
            self.sparks.append([pos + dz, 0.0, 1.0 - 0.2 * abs(dz), 7.0, self.WHITE])
        for _ in range(random.randint(28, 40) if big else random.randint(16, 24)):
            v = random.uniform(4, 30 if big else 20) * random.choice((-1, 1))
            self.sparks.append([pos, v, 1.0, random.uniform(0.5, 0.9), random.choice(colors)])

    def frame(self, t, dt):
        sp = max(0.2, abs(self.speed))
        if self.finale is None:
            self.finale = t + random.uniform(20, 35) / sp
        if t >= self.next:
            self.launch(t)
            self.next = t + random.uniform(0.3, 1.2) / sp
        if t >= self.finale:  # a volley, staggered over ~2 s
            for _ in range(random.randint(6, 10)):
                self.launch(t + random.uniform(0, 2.0))
            self.finale = t + random.uniform(25, 40) / sp
            self.next = t + 3.0 / sp
        out = [(0.0, 0.0, 0.0, 3500)] * self.n
        best = [0.0] * self.n

        def put(pos, c, v, glow=True):
            z = int(round(pos))
            for zz, vv in ((z, v), (z - 1, v * 0.35), (z + 1, v * 0.35)) if glow else ((z, v),):
                if 0 <= zz < self.n and vv > best[zz]:
                    best[zz] = vv
                    out[zz] = (c[0], c[1], vv, c[2])

        live = []
        for r in self.rockets:
            if t < r[0]:
                live.append(r)
                continue
            step = r[2] * dt
            r[1] += step
            r[3] -= abs(step)
            if r[3] <= 0 or not 0 <= r[1] < self.n:
                self.burst(min(self.n - 1, max(0.0, r[1])))
                continue
            put(r[1], self.WHITE, self.bri * 0.4, False)  # the rising spark, dim
            put(r[1] - r[2] * 0.04, self.WHITE, self.bri * 0.15, False)
            live.append(r)
        self.rockets = live
        drag = math.exp(-dt / 0.45)
        keep = []
        for s in self.sparks:
            s[0] += s[1] * dt
            s[1] *= drag
            s[2] -= s[3] * dt
            if s[2] <= 0:
                continue
            v = s[2] ** 1.3
            if s[2] < 0.45 and random.random() < 0.35:  # crackle as it dies
                v = s[2] if random.random() < 0.3 else 0.0
            put(s[0], s[4], self.bri * v * s[4][3])
            keep.append(s)
        self.sparks = keep[-400:]
        return out


class Countdown(Effect):
    """A countdown to midnight by the house clock. Until the last minute: a twinkle that speeds up
    over the last 5 minutes. The last minute: a fuse burns the eaves down from end to end with a
    sparking tip. The last 10 s: the eaves are 10 blocks and one goes out each second with a
    flash (10, 9, ... 1). Midnight: a 3 s strobe, then fireworks, extra fast for 10 minutes.
    Started up to 30 minutes after midnight (a restart), it goes straight to the fireworks."""
    clock = staticmethod(time.time)
    WHITE = (0.0, 0.0, 5500, 1.0)

    def __init__(self, n, cmd):
        import datetime
        self.tw = Twinkle(n, cmd)
        self.fw = Fireworks(n, cmd)
        super().__init__(n, cmd)
        now = datetime.datetime.fromtimestamp(self.clock())
        mid = datetime.datetime(now.year, now.month, now.day)
        if now - mid > datetime.timedelta(minutes=30):
            mid += datetime.timedelta(days=1)
        self.target = mid.timestamp()
        self.went_off = False

    def update(self, cmd):
        super().update(cmd)
        if hasattr(self, "fw"):
            self.tw.update(cmd)
            self.fw.update({**cmd, "brightness": 100})

    def frame(self, t, dt):
        left = self.target - self.clock()
        n = self.n
        if left > 60:
            self.tw.speed = abs(self.speed) * (1.0 + 3.0 * max(0.0, 1 - (left - 60) / 240))
            return self.tw.frame(t, dt)
        if left > 10:  # the fuse: lit from the far end down to the burning tip
            tip = n * (left - 10) / 50
            tick = 0.75 + 0.25 * math.exp(-((-left) % 1.0) / 0.15)  # a soft beat each second
            out = []
            for i in range(n):
                if i > tip + 0.5:
                    out.append((0.0, 0.0, 0.0, 3500))
                elif i > tip - 2.5:
                    out.append((self.WHITE[0], self.WHITE[1], self.bri * random.uniform(0.6, 1.0), self.WHITE[2]))
                else:
                    c = self.pattern(i, t * 2)
                    out.append((c[0], c[1], self.bri * c[3] * tick, c[2]))
            return out[::-1]
        if left > 0:  # 10 blocks, one fewer each second, with a flash on the second
            secs = math.ceil(left)
            flash = math.exp(-(secs - left) / 0.25)
            c = self.pal[secs % len(self.pal)]
            per = n / 10
            out = []
            for i in range(n):
                k = int(i // per)
                if k >= secs or (i % per) > per - 1.5:  # gone, or the gap between blocks
                    out.append((0.0, 0.0, 0.0, 3500))
                else:
                    v = 0.45 + 0.55 * flash
                    out.append((c[0], c[1] * (1 - 0.5 * flash), self.bri * c[3] * v, c[2]))
            return out
        if left > -3:  # midnight: strobe white and the colors
            k = int(-left * 8)
            c = self.WHITE if k % 2 == 0 else self.pal[(k // 2) % len(self.pal)]
            return [(c[0], c[1], c[3], c[2])] * n
        if not self.went_off and left > -60:  # open with a volley
            self.fw.finale = t
        self.went_off = True
        self.fw.speed = abs(self.speed) * (2.0 if left > -600 else 1.0)  # the Speed slider scales it
        return self.fw.frame(t, dt)


EFFECTS = {"static": Static, "pattern": Static, "chase": Chase, "fade": Fade, "twinkle": Twinkle,
           "meteor": Meteor, "flame": Flame, "flicker": Flicker, "rainbow": Rainbow, "breathe": Breathe,
           "show": Show, "wipe": Wipe, "scanner": Scanner, "glitter": Glitter, "ripple": Ripple,
           "marquee": Marquee, "wave": Wave, "cycle": Cycle, "shuffle": Shuffle, "fireworks": Fireworks,
           "countdown": Countdown}


def effect_label(effect):
    return next((e["name"] for e in EFFECT_INFO if e["id"] == effect), str(effect).title())


def tweaked_name(name, effect):
    """Name for a look changed by hand: "Candy cane chase (custom)", or "Custom chase"."""
    name = str(name or "").strip()
    if name.endswith("(custom)"):
        return name
    if name and not name.startswith("Custom ") and name != "Normal (white)":
        return f"{name} (custom)"
    return f"Custom {effect_label(effect).lower()}"


# ----------------------------------------------------------------------------- engine

class Engine:
    def __init__(self, host, zones=None, fps=12.0, default_dark=(), crossfade=1.0):
        self.host = host
        self.fps = fps
        # Crossfade: a new look blends in from what the strip showed, over this many seconds.
        self.crossfade = max(0.0, float(crossfade))
        self.from_frame = None   # frame to blend from while a new look fades in
        self.last_frame = None   # last frame sent (for the next crossfade and the web preview)
        # Always-dark zones used when a command carries no "dark" list (HA normally sends it).
        self.default_dark = [int(z) for z in default_dark]
        self.zones = zones or query_zone_count(host) or 120
        self.cmd = None
        self.effect = None
        self.dark = set()
        self.t0 = 0.0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.lock = threading.Lock()
        # Held while a frame is drawn and sent, and while white is set, so a frame computed just
        # before White can't land on the strip after it.
        self.tx = threading.Lock()
        self.on_state = lambda cmd: None
        # Timed overlay: some zones held at one color on top of whatever is running
        # (e.g. a white path light on the driveway run when someone arrives home).
        self.overlay = None  # (set of zones, (h, s, v, k), monotonic expiry, colors to put back or None)
        self._overlay_done = None  # an overlay that just ran out, for the frame loop to clean up
        # For the status widget.
        self.started = time.time()
        self.since = None          # wall time the current effect started
        self.frames = 0            # frames sent since start
        self.errors = 0
        self.last_error = None
        self.history = collections.deque(maxlen=6)  # (wall time, label)
        self.mqtt_ok = False
        self.request = None  # set by start_mqtt: publishes to <topic>/request (homeassistant mode)
        self.mode = "direct"      # or "homeassistant": looks are started by Home Assistant
        self.brightness = 80      # direct mode: brightness for looks that don't set their own
        self.white_k = 2700       # direct mode: the "Normal (white)" look
        self.white_b = 80         # its brightness
        self.white_on = False     # the strip is on the whole-strip white (true white LEDs)
        self.white_fade = 1.0     # seconds to fade into white
        self._white_gen = 0       # bumps on every look change; a late dark-zone blank checks it
        self.on_brightness = lambda v: None
        self.on_pick = lambda cmd: None  # a look was picked by hand (cmd carried "src": "tap")
        self.last_on = None  # the last look or white that was on (kept through a stop, for resume)
        self.on_last = lambda cmd: None  # last_on changed (saved, so resume works after a restart)
        self.on_settings = lambda st: None  # settings changed (published to Home Assistant)
        self.fps_now = None  # None until a full 2 s window of the current look has been measured
        self._rate_t, self._rate_f = time.monotonic(), 0
        log.info("LIFX %s: %d zones, %.0f fps", host, self.zones, fps)

    @staticmethod
    def label(cmd):
        if not cmd:
            return "Idle"
        name = str(cmd.get("name") or "").strip()
        eff = str(cmd.get("effect", "")).lower()
        return name or (eff[:1].upper() + eff[1:])

    def state_now(self):
        """What's on, for the retained MQTT state: the running effect, white, or off."""
        if self.cmd:
            return self.cmd
        if self.white_on:
            return {"effect": "white", "kelvin": self.white_k, "brightness": self.white_b, "name": "Normal (white)"}
        return {"effect": "off"}

    def handle_overlay(self, cmd):
        """{"zones": [0, 1, ...], "color": "white" | kelvin | [r,g,b], "brightness": 100, "seconds": 300}
        or {"clear": true}. Dark zones are never lit. With no effect running the zones are put back
        as they were when it ends. Safe to call from any thread."""
        secs = float(cmd.get("seconds", 0) or 0)
        if cmd.get("clear") or secs <= 0:
            with self.lock:
                ov, self.overlay = self.overlay, None
            log.info("overlay cleared")
            if ov:
                with self.tx:
                    self._end_overlay(ov)
            return
        saved = None
        if self.effect is None and self.overlay is None and not self.white_on:
            saved = read_strip(self.host)  # still look: remember it, to put back afterwards
        with self.lock:
            if self.overlay is not None:
                saved = self.overlay[3]
            dark = self.dark or set(self.default_dark)
            zones = {int(z) for z in cmd.get("zones", []) if 0 <= int(z) < self.zones} - dark
            h, s, k, cv = parse_color(cmd.get("color", "white"))
            v = max(0.0, min(1.0, float(cmd.get("brightness", 100)) / 100)) * cv
            self.overlay = (zones, (h, s, v, k), time.monotonic() + secs, saved)
            log.info("overlay %d zones for %.0f s", len(zones), secs)

    def _overlay_now(self):
        ov = self.overlay
        if ov and time.monotonic() >= ov[2]:
            self.overlay, self._overlay_done, ov = None, ov, None
        return ov

    def _end_overlay(self, ov):
        """An overlay ended (call with self.tx held). A running effect repaints by itself; white is
        set again (a zone write drops the white LEDs); a still look gets its saved colors back."""
        if self.effect is not None:
            return
        if self.white_on:
            self._send_white(self.white_k, self.white_b, sorted(self.dark), self._white_gen, fade=0.5)
            return
        saved = ov[3]
        if not saved:
            return
        for a, z in zone_runs(sorted(ov[0])):
            for s0 in range(a, z + 1, MAX_ZONES_PER_PACKET):
                cnt = min(MAX_ZONES_PER_PACKET, z + 1 - s0)
                cols = [to_hsbk(*saved[i]) if i < len(saved) else to_hsbk(0, 0, 0, 3500) for i in range(s0, s0 + cnt)]
                self.sock.sendto(set_extended_color_zones(s0, cols, 400, 1), (self.host, LIFX_PORT))

    def start_look(self, look, manual=True):
        """Direct mode: start a look from looks.yaml right here. manual: picked by a person (counts
        toward favorites and the holiday draw), not by the calendar."""
        lid = look.get("id")
        if lid == "off":
            self.handle({"effect": "stop"})
            self.sock.sendto(set_light_power(False), (self.host, LIFX_PORT))
            return
        if lid == "normal":
            cmd = {"effect": "white", "kelvin": self.white_k}
        else:
            cmd = {k: look[k] for k in ("effect", "colors", "block", "speed", "blend") if k in look}
        cmd["brightness"] = look.get("brightness", self.brightness)
        cmd["name"] = look["name"]
        if manual:
            cmd["src"] = "tap"
        self.sock.sendto(set_light_power(True, 0), (self.host, LIFX_PORT))
        self.handle(cmd)

    def set_brightness(self, value):
        """Direct mode: brightness 1-100 for the running look (changed live, in place) and the
        looks after it."""
        self.brightness = max(1, min(100, int(float(value))))
        self.on_brightness(self.brightness)
        if self.cmd:
            try:
                self.tweak({"brightness": self.brightness})
            except ValueError:  # it stopped meanwhile
                pass
        elif self.white_on:
            self.handle({"effect": "white", "kelvin": self.white_k, "brightness": self.brightness})

    def resume(self):
        """Turn the strip back on with the last look or white that was on (after a stop, the person
        spotlight or a sunrise). -> False if nothing has been on yet."""
        cmd = self.last_on
        if not cmd:
            return False
        log.info("resume %s", self.label(cmd))
        self.sock.sendto(set_light_power(True, 0), (self.host, LIFX_PORT))
        self.handle(cmd)
        return True

    def tweak(self, params):
        """Change the running look live: any of colors, speed, block, blend, brightness, name (from
        clean_tweak). Same movement: applied to the running effect in place, keeping its motion
        (no restart, no crossfade). A new movement, or nothing running: starts it, with the
        current settings carried over."""
        params = dict(params)
        with self.lock:
            cur = dict(self.cmd) if self.cmd else None
        if cur is None or ("effect" in params and params["effect"] != cur.get("effect")):
            if cur is None and "effect" not in params:
                raise ValueError("nothing running to change: pick a movement")
            keep = {k: v for k, v in (cur or {}).items() if k in ("colors", "speed", "block", "blend", "brightness", "dark", "zones")}
            if "effect" in params and "blend" not in params:
                keep.pop("blend", None)  # each movement has its own default edge
            cmd = {**keep, **params}
            cmd.setdefault("brightness", self.brightness)
            cmd.setdefault("name", tweaked_name(cur.get("name") if cur else None, cmd["effect"]))
            self.sock.sendto(set_light_power(True, 0), (self.host, LIFX_PORT))
            self.handle(cmd)
            return cmd
        with self.tx:
            with self.lock:
                if self.effect is None or self.cmd is None:
                    raise ValueError("the look stopped")
                new = {**self.cmd, **params}
                was = {"speed": 1.0, "block": 3, **self.cmd}  # a look that leaves them out runs at these
                changed = {k for k in params if k != "brightness" and json.dumps(params[k]) != json.dumps(was.get(k))
                           and not (isinstance(params[k], (int, float)) and isinstance(was.get(k), (int, float))
                                    and float(params[k]) == float(was[k]))}
                if "name" not in params and changed:  # brightness alone, or the same values, keep the name
                    new["name"] = tweaked_name(self.cmd.get("name"), new.get("effect"))
                now = time.monotonic()
                old = self.effect.rate()
                self.effect.update(new)
                if self.effect.PHASE:
                    r = self.effect.rate()
                    if old and r:  # keep the strip where it is: t * rate stays the same
                        self.t0 = now - (now - self.t0) * old / r
                self.from_frame = None
                self.cmd = new
                self.last_on = new
        if "brightness" in params:
            self.brightness = int(float(new["brightness"]))
            self.on_brightness(self.brightness)
        self.on_state(new)
        self.on_last(new)
        return new

    def settings(self):
        return {"dark": sorted(self.default_dark), "crossfade": self.crossfade, "white_k": self.white_k,
                "brightness": self.brightness}

    def apply_settings(self, st):
        """Settings (from the web page or Home Assistant): dark (zone list), crossfade (s), white_k,
        brightness. In direct mode the engine's dark zones apply to every look, whoever started it."""
        if "crossfade" in st:
            self.crossfade = max(0.0, min(5.0, float(st["crossfade"])))
        if "white_k" in st:
            self.white_k = max(1500, min(9000, int(st["white_k"])))
        if "brightness" in st:
            self.brightness = max(1, min(100, int(st["brightness"])))
        if "dark" in st:
            dark = sorted({int(z) for z in st["dark"] if 0 <= int(z) < self.zones})
            with self.lock:
                changed = dark != self.default_dark
                self.default_dark = dark
                if self.effect is not None and (self.mode == "direct" or (self.cmd or {}).get("dark") is None):
                    self.dark = set(dark)
                white = self.white_on
            if white and changed:
                self.handle({"effect": "white", "kelvin": self.white_k, "brightness": self.white_b})
        self.on_settings(self.settings())

    def _white(self, cmd):
        """Plain white on the strip's dedicated white LEDs: one whole-strip SetColor, then, once
        the fade is over, blank the always-dark zones. A zone change during the fade makes the
        strip drop its white LEDs and mix the white from the color LEDs instead."""
        k = max(1500, min(9000, int(float(cmd.get("kelvin") or self.white_k))))
        b = max(1, min(100, int(float(cmd.get("brightness") or self.brightness))))
        dark = cmd.get("dark")
        dark = [int(z) for z in (self.default_dark if dark is None else dark) if 0 <= int(z) < self.zones]
        with self.tx:  # no frame of the old look can go out after this
            with self.lock:
                if self.effect:
                    log.info("stop")
                self.effect, self.cmd, self.since = None, None, time.time()
                self.from_frame = self.last_frame = None
                self.fps_now, self._rate_t, self._rate_f = None, time.monotonic(), self.frames
                self.white_k, self.white_b, self.white_on = k, b, True
                self.dark = set(dark)
                self._white_gen += 1
                gen = self._white_gen
                self.history.appendleft((self.since, "Normal (white)"))
            self._send_white(k, b, dark, gen)
        log.info("white %d K, %d%%", k, b)
        white = {"effect": "white", "kelvin": k, "brightness": b, "name": "Normal (white)"}
        self.last_on = white
        self.on_state(white)
        self.on_last(white)

    def _send_white(self, k, b, dark, gen, fade=None):
        fade = max(0.0, float(self.white_fade if fade is None else fade))
        self.sock.sendto(set_light_power(True, 0), (self.host, LIFX_PORT))
        self.sock.sendto(set_color(0, 0, b / 100 * 65535, k, fade * 1000), (self.host, LIFX_PORT))
        if dark:
            t = threading.Timer(fade + 0.7, self._blank_dark, (gen, dark, k))
            t.daemon = True
            t.start()

    def _blank_dark(self, gen, dark, k):
        if gen != self._white_gen or not self.white_on:  # something else started since
            return
        for a, z in zone_runs(dark):
            self.sock.sendto(set_color_zones(a, z, 0, 0, 0, k), (self.host, LIFX_PORT))

    def handle(self, cmd):
        """Start / stop an effect. Safe to call from any thread."""
        cmd = dict(cmd)
        tapped = cmd.pop("src", None) == "tap"  # picked by hand; not kept, so a resume doesn't count again
        name = str(cmd.get("effect", "stop")).lower()
        if name == "white":  # {"effect": "white", "kelvin": 2700, "brightness": 80}
            self._white(cmd)
            return
        with self.lock:
            self.white_on = False
            self._white_gen += 1
        # Starting from idle (a white look or off): read what the strip shows, to fade from it.
        idle_view = None
        if name not in ("stop", "off", "none", "") and self.effect is None and self.crossfade > 0:
            idle_view = read_strip(self.host)
        with self.lock:
            if name in ("stop", "off", "none", ""):
                if self.effect:
                    log.info("stop")
                    self.history.appendleft((time.time(), "Stopped"))
                self.effect, self.cmd, self.since = None, None, None
                self.from_frame = self.last_frame = None
                self.fps_now, self._rate_t, self._rate_f = None, time.monotonic(), self.frames
                self.on_state({"effect": "off"})
                return
            cls = EFFECTS.get(name)
            if not cls:
                log.warning("unknown effect %r", name)
                return
            n = int(cmd.get("zones") or self.zones)
            dark = cmd.get("dark")
            if dark is None:
                dark = self.default_dark
            self.dark = {int(z) for z in dark if 0 <= int(z) < n}
            src = self.last_frame if self.effect is not None else idle_view
            self.from_frame = list(src) if self.crossfade > 0 and src and len(src) >= n else None
            self.effect = cls(n, cmd)
            self.cmd = cmd
            self.t0 = time.monotonic()
            self.last = self.t0
            self.since = time.time()
            self.history.appendleft((self.since, self.label(cmd)))
            # Start a fresh frame-rate window, so the idle time before this look doesn't count.
            self.fps_now, self._rate_t, self._rate_f = None, time.monotonic(), self.frames
            self.sock.sendto(stop_firmware_effect(), (self.host, LIFX_PORT))
            log.info("start %s: %s", name, json.dumps({k: v for k, v in cmd.items() if k != "dark"}))
            self.last_on = cmd
            self.on_state(cmd)
        self.on_last(cmd)
        if tapped:
            self.on_pick(cmd)

    def render_once(self):
        with self.tx:
            self._render()
            with self.lock:
                done, self._overlay_done = self._overlay_done, None
            if done:
                self._end_overlay(done)

    def _render(self):
        dur = 1000 / self.fps
        with self.lock:
            ov = self._overlay_now()
            if not self.effect:
                if ov:  # nothing streaming: just keep the overlay zones lit (one packet per run)
                    zs = sorted(ov[0])
                    runs, start = [], None
                    for i, z in enumerate(zs):
                        if start is None:
                            start = z
                        if i == len(zs) - 1 or zs[i + 1] != z + 1:
                            runs.append((start, z))
                            start = None
                    for a, b in runs:
                        for s0 in range(a, b + 1, MAX_ZONES_PER_PACKET):
                            cnt = min(MAX_ZONES_PER_PACKET, b + 1 - s0)
                            self.sock.sendto(set_extended_color_zones(s0, [to_hsbk(*ov[1])] * cnt, 400, 1),
                                             (self.host, LIFX_PORT))
                return
            now = time.monotonic()
            dt = min(0.5, now - self.last)
            self.last = now
            frame = self.effect.frame(now - self.t0, dt)
            dark = self.dark
        src = self.from_frame
        if src is not None:
            f = (now - self.t0) / self.crossfade if self.crossfade else 1.0
            if f >= 1.0:
                self.from_frame = None
            else:
                f = f * f * (3 - 2 * f)
                out = []
                for a, b in zip(src, frame):
                    c = mix((a[0], a[1], a[3]), (b[0], b[1], b[3]), f)
                    out.append((c[0], c[1], a[2] + (b[2] - a[2]) * f, c[2]))
                frame = out
        if ov:
            for z in ov[0]:
                if z < len(frame):
                    frame[z] = ov[1]
        self.last_frame = [(0.0, 0.0, 0.0, 3500) if i in dark else z for i, z in enumerate(frame)]
        hsbk = [to_hsbk(0, 0, 0, 3500) if i in dark else to_hsbk(*z) for i, z in enumerate(frame)]
        chunks = range(0, len(hsbk), MAX_ZONES_PER_PACKET)
        for n, start in enumerate(chunks):
            apply = 1 if n == len(chunks) - 1 else 0
            self.sock.sendto(set_extended_color_zones(start, hsbk[start:start + MAX_ZONES_PER_PACKET], dur, apply),
                             (self.host, LIFX_PORT))
        self.frames += 1

    async def run(self):
        period = 1 / self.fps
        nxt = time.monotonic()
        while True:
            try:
                self.render_once()
            except Exception as exc:  # keep streaming whatever happens
                self.errors += 1
                self.last_error = (time.time(), f"{type(exc).__name__}: {exc}"[:150])
                log.exception("frame failed")
            now = time.monotonic()
            if now - self._rate_t >= 2.0:  # measured frame rate, for the widget
                if self.effect:
                    self.fps_now = (self.frames - self._rate_f) / (now - self._rate_t)
                self._rate_t, self._rate_f = now, self.frames
            nxt += period
            await asyncio.sleep(max(0.0, nxt - time.monotonic()))
            if time.monotonic() - nxt > 1:
                nxt = time.monotonic()


# ----------------------------------------------------------------------------- MQTT

NO_ANSWER = "Not answering"
_ASK = object()


def current_look_name(engine, looks, power=_ASK):
    """The running look's name, Custom, Normal (white), Lights off, or Not answering when idle and
    the light gives no reply (power None)."""
    cmd = engine.cmd
    if cmd:
        look = looks.find(cmd.get("name"))
        return look["name"] if look and look["id"] != "off" else "Custom"
    if power is _ASK:
        for _ in range(3):
            power = query_power(engine.host, timeout=0.8)
            if power is not None:
                break
    if power is None:
        return NO_ANSWER
    return "Normal (white)" if power else "Lights off"


def start_look(engine, looks, look, manual=True):
    """Start a look: here (direct mode), or by asking Home Assistant (homeassistant mode).
    manual: picked by a person (counts toward favorites and the holiday draw).
    Returns False if it couldn't be started."""
    if engine.mode == "homeassistant":
        req = looks.request(look)
        if manual and req.get("script") == "eave_fx":
            req = {**req, "variables": {**req["variables"], "src": "tap"}}
        return bool(engine.request and engine.request(req))
    engine.start_look(look, manual)
    return True


# Movements for the custom look editor: label, and whether the movement uses your colors.
EFFECT_INFO = [
    {"id": "static", "name": "Still", "colors": True}, {"id": "chase", "name": "Chase", "colors": True},
    {"id": "twinkle", "name": "Twinkle", "colors": True}, {"id": "glitter", "name": "Glitter chase", "colors": True},
    {"id": "fade", "name": "Fade", "colors": True}, {"id": "breathe", "name": "Breathe", "colors": True},
    {"id": "wave", "name": "Waves", "colors": True}, {"id": "marquee", "name": "Flash", "colors": True},
    {"id": "wipe", "name": "Wipe", "colors": True}, {"id": "scanner", "name": "Scanner", "colors": True},
    {"id": "meteor", "name": "Meteor", "colors": True}, {"id": "ripple", "name": "Ripple", "colors": True},
    {"id": "show", "name": "Light show", "colors": True}, {"id": "cycle", "name": "Color-changing bulbs", "colors": True},
    {"id": "shuffle", "name": "Shuffle", "colors": True}, {"id": "fireworks", "name": "Fireworks", "colors": True},
    {"id": "countdown", "name": "Midnight countdown", "colors": True},
    {"id": "flicker", "name": "Candle flicker", "colors": True},
    {"id": "flame", "name": "Flame", "colors": False}, {"id": "rainbow", "name": "Rainbow", "colors": False},
]
MAX_CUSTOM_COLORS = 12
MAX_MINE = 100  # saved looks (keeps the state file small)
MAX_SPEED = 10.0
MAX_BLOCK = 20


def clean_colors(colors):
    out = []
    for c in colors or []:
        if isinstance(c, str) and c.lower() == "white":
            out.append("white")
        elif isinstance(c, (int, float)) and not isinstance(c, bool):
            out.append(max(1500, min(9000, int(c))))
        elif isinstance(c, str) and len(c) == 7 and c[0] == "#":
            out.append([int(c[i:i + 2], 16) for i in (1, 3, 5)])
        elif isinstance(c, list) and len(c) == 3:
            out.append([max(0, min(255, int(v))) for v in c])
        else:
            raise ValueError(f"bad color {c!r}")
    if len(out) > MAX_CUSTOM_COLORS:
        raise ValueError(f"at most {MAX_CUSTOM_COLORS} colors")
    return out


def live_speed(engine, value):
    """Change the running look's speed, keeping its direction and its name (a faster Candy cane
    chase is still Candy cane chase). -> the new speed. ValueError when no movement is running."""
    with engine.lock:
        cur = dict(engine.cmd) if engine.cmd else None
    if not cur:
        raise ValueError("nothing moving to speed up: start a look first")
    sign = -1 if float(cur.get("speed", 1)) < 0 else 1
    t = clean_tweak({"speed": sign * abs(num(value))})
    if cur.get("name"):
        t["name"] = cur["name"]
    engine.tweak(t)
    return t["speed"]


def num(x):
    """float(x), but only a real, finite number (no nan, inf or 1e999)."""
    v = float(x)
    if not math.isfinite(v):
        raise ValueError(f"{x!r} isn't a number")
    return v


def clean_name(x, limit=40):
    """A name people typed: no control characters or angle brackets, trimmed, at most `limit`."""
    t = re.sub(r"[\x00-\x1f\x7f<>]", "", str(x)).strip()
    return re.sub(r"\s+", " ", t)[:limit].strip()


def clean_tweak(body):
    """Check a partial look from the web page (any of effect, colors, speed, block, blend,
    brightness, name). Raises ValueError with a readable message."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    out = {}
    if body.get("effect") is not None:
        effect = str(body["effect"]).lower()
        if effect not in EFFECTS:
            raise ValueError(f"unknown movement {effect!r}")
        out["effect"] = effect
    if "colors" in body:
        cols = clean_colors(body["colors"])
        if cols:
            out["colors"] = cols
        elif out.get("effect", "") not in ("flame", "rainbow"):
            raise ValueError("pick at least one color")
    if body.get("speed") is not None:
        sp = max(-MAX_SPEED, min(MAX_SPEED, num(body["speed"])))
        out["speed"] = round(sp if abs(sp) >= 0.02 else math.copysign(0.02, sp or 1), 3)
    if body.get("block") is not None:
        out["block"] = max(1, min(MAX_BLOCK, int(body["block"])))
    if body.get("blend") is not None:
        out["blend"] = round(max(0.0, min(1.0, num(body["blend"]))), 2)
    if body.get("brightness") is not None:
        out["brightness"] = max(1, min(100, int(num(body["brightness"]))))
    if body.get("name"):
        out["name"] = clean_name(body["name"])
    return out


def custom_look(body, looks=None):
    """Check a custom look from the web page and turn it into a look the engine (or Home Assistant)
    can start. Raises ValueError with a readable message."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    if str(body.get("effect") or "").lower() not in EFFECTS:
        raise ValueError(f"unknown movement {str(body.get('effect') or '')!r}")
    c = clean_tweak({k: v for k, v in body.items() if k != "colors" or v})
    base = looks.find(body.get("base")) if looks and body.get("base") else None
    look = {"id": "custom", "name": c.get("name") or (f"{base['name']} (custom)" if base else
                                                       f"Custom {effect_label(c['effect']).lower()}"),
            "effect": c["effect"], "speed": c.get("speed", 1.0), "block": c.get("block", 3)}
    for k in ("colors", "blend", "brightness"):
        if k in c:
            look[k] = c[k]
    return look


def clean_settings(body, zones):
    """Check settings from the web page or Home Assistant. dark: a zone list or "22, 30"."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    st = {}
    if "dark" in body:
        d = body["dark"]
        if isinstance(d, str):
            d = [x for x in re.split(r"[\s,]+", d.strip()) if x]
        st["dark"] = sorted({int(z) for z in d if 0 <= int(z) < zones})
    if "crossfade" in body:
        st["crossfade"] = round(max(0.0, min(5.0, num(body["crossfade"]))), 1)
    if "white_k" in body:
        st["white_k"] = max(1500, min(9000, int(num(body["white_k"]))))
    if "brightness" in body:
        st["brightness"] = max(1, min(100, int(num(body["brightness"]))))
    return st


def change_settings(engine, state, body):
    """Apply and keep settings. -> the checked settings (empty: nothing to change)."""
    st = clean_settings(body, engine.zones)
    if st:
        engine.apply_settings(st)
        state.set_settings(st)
    return st


def set_white(engine, kelvin=None, brightness=None):
    """One-tap white at a color temperature and brightness. Returns False if it couldn't be done."""
    k = max(1500, min(9000, int(num(kelvin or engine.white_k))))
    b = max(1, min(100, int(num(brightness or engine.brightness))))
    engine.white_k = k
    if engine.mode == "homeassistant":
        return bool(engine.request and engine.request({"script": "eave_white", "variables": {"kelvin": k, "brightness": b}}))
    engine.brightness = b
    engine.on_brightness(b)
    engine.start_look({"id": "normal", "name": "Normal (white)"}, manual=False)
    return True


def set_level(engine, value):
    """Brightness 1-100 for whatever is on: the running effect, or the white look."""
    v = max(1, min(100, int(num(value))))
    if engine.mode == "homeassistant":
        engine.brightness = v
        if engine.cmd is None:  # a still white look from Home Assistant
            return set_white(engine, engine.white_k, v)
        return bool(engine.request and engine.request({"script": "brightness", "variables": {"value": v}}))
    engine.set_brightness(v)
    return True


# ----------------------------------------------------------------------------- schedules

MAX_SCHEDULES = 20
MAX_STEPS = 12
SCHEDULE_ACTIONS = ("look", "tonight", "resume", "white", "off")
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def sun_times(day, lat, lon):
    """(sunrise, sunset) for a date as local aware datetimes, or None for one that doesn't happen
    (polar day or night). The almanac sunrise equation; within a minute or two of the tables."""
    import datetime
    rad, deg = math.radians, math.degrees
    n = day.timetuple().tm_yday
    lng_hour = lon / 15.0
    out = []
    for rising in (True, False):
        t = n + ((6 if rising else 18) - lng_hour) / 24.0
        m = 0.9856 * t - 3.289
        lon_sun = (m + 1.916 * math.sin(rad(m)) + 0.020 * math.sin(rad(2 * m)) + 282.634) % 360
        ra = deg(math.atan(0.91764 * math.tan(rad(lon_sun)))) % 360
        ra = (ra + (math.floor(lon_sun / 90) * 90 - math.floor(ra / 90) * 90)) / 15.0
        sin_dec = 0.39782 * math.sin(rad(lon_sun))
        cos_dec = math.cos(math.asin(sin_dec))
        cos_h = (math.cos(rad(90.833)) - sin_dec * math.sin(rad(lat))) / (cos_dec * math.cos(rad(lat)))
        if not -1 <= cos_h <= 1:
            out.append(None)
            continue
        h = (360 - deg(math.acos(cos_h)) if rising else deg(math.acos(cos_h))) / 15.0
        ut = (h + ra - 0.06571 * t - 6.622 - lng_hour) % 24
        midnight = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc)
        when = midnight + datetime.timedelta(hours=ut)
        # The UTC time can land on the next or previous UTC day; keep it on the local date asked for.
        local = when.astimezone()
        if local.date() != day:
            local += datetime.timedelta(days=(day - local.date()).days)
        out.append(local)
    return tuple(out)


def _mmdd(s):
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(s).strip())
    if not m or not (1 <= int(m.group(1)) <= 12 and 1 <= int(m.group(2)) <= 31):
        raise ValueError(f"date {s!r}: use MM-DD, like 12-24")
    return f"{int(m.group(1)):02d}-{int(m.group(2)):02d}"


def clean_schedule(body, looks, have_sun=True):
    """Check a schedule from the web page. Raises ValueError with a message people can act on."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    name = clean_name(body.get("name") or "")
    if not name:
        raise ValueError("give the schedule a name")
    days = sorted({int(d) for d in body.get("days") or [] if 0 <= int(d) <= 6})
    dates = None
    if body.get("dates"):
        d = body["dates"]
        dates = {"from": _mmdd(d.get("from")), "to": _mmdd(d.get("to") or d.get("from"))}
    steps = []
    for s in (body.get("steps") or [])[:MAX_STEPS]:
        step = {}
        if s.get("sun"):
            if s["sun"] not in ("sunrise", "sunset"):
                raise ValueError("sun is sunrise or sunset")
            if not have_sun:
                raise ValueError("sunrise and sunset need the house's location (FX_LATITUDE and FX_LONGITUDE)")
            step["sun"] = s["sun"]
            step["offset"] = max(-180, min(180, int(num(s.get("offset") or 0))))
        else:
            m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(s.get("at") or "").strip())
            if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
                raise ValueError(f"time {s.get('at')!r}: use 24-hour HH:MM")
            step["at"] = f"{int(m.group(1)):02d}:{m.group(2)}"
        do = s.get("do") or "look"
        if do not in SCHEDULE_ACTIONS:
            raise ValueError(f"unknown step {do!r}")
        step["do"] = do
        if do == "look":
            look = looks.find(s.get("look"))
            if not look or look["id"] == "off":
                raise ValueError(f"no look {s.get('look')!r}")
            step["look"] = look["id"]
        if do == "white" and s.get("kelvin"):
            step["kelvin"] = max(1500, min(9000, int(num(s["kelvin"]))))
        if do in ("look", "white", "tonight", "resume") and s.get("brightness"):
            step["brightness"] = max(1, min(100, int(num(s["brightness"]))))
        steps.append(step)
    if not steps:
        raise ValueError("add at least one step")
    out = {"name": name, "enabled": bool(body.get("enabled", True)), "days": days, "dates": dates, "steps": steps}
    if body.get("id"):
        out["id"] = str(body["id"])
    return out


class Scheduler:
    """Runs the schedules kept in the state file. Each day, every enabled schedule that covers the
    day adds its steps; a more specific schedule (dates beat days of the week, which beat every
    day) takes over from the general ones between its first and last step (to the end of the day
    if it has only one), so a Christmas Eve schedule doesn't have to repeat the sunrise "off"."""

    GRACE = 180  # seconds: a step missed by up to this much (a restart) still runs

    def __init__(self, engine, looks, state, lat=None, lon=None):
        self.e, self.looks, self.state = engine, looks, state
        self.lat, self.lon = lat, lon
        self.on_change = lambda removed=None: None  # schedules or the next step changed (Home Assistant)
        self.lock = threading.RLock()
        self._last_summary = None

    @property
    def have_sun(self):
        return self.lat is not None and self.lon is not None

    @property
    def schedules(self):
        return self.state.data.setdefault("schedules", [])

    # ---- times
    def step_time(self, day, step):
        import datetime
        if step.get("sun"):
            if not self.have_sun:
                return None
            rise, sset = sun_times(day, self.lat, self.lon)
            base = rise if step["sun"] == "sunrise" else sset
            return base + datetime.timedelta(minutes=step.get("offset", 0)) if base else None
        h, m = (int(x) for x in step["at"].split(":"))
        return datetime.datetime(day.year, day.month, day.day, h, m).astimezone()

    @staticmethod
    def covers(sched, day):
        if sched.get("days") and day.weekday() not in sched["days"]:
            return False
        d = sched.get("dates")
        if d:
            md = f"{day.month:02d}-{day.day:02d}"
            a, b = d["from"], d["to"]
            if not (a <= md <= b if a <= b else md >= a or md <= b):
                return False
        return True

    @staticmethod
    def tier(sched):
        return 2 if sched.get("dates") else 1 if sched.get("days") else 0

    def plan(self, day):
        """[(time, schedule, step index, step)] for the date, in time order, after overrides."""
        import datetime
        todays = []
        for s in self.schedules:
            if not s.get("enabled", True) or not self.covers(s, day):
                continue
            items = [(self.step_time(day, st), i, st) for i, st in enumerate(s["steps"])]
            items = [x for x in items if x[0] is not None]
            if items:
                todays.append((s, items))
        end_of_day = datetime.datetime(day.year, day.month, day.day, 23, 59, 59).astimezone()
        windows = []
        for s, items in todays:
            times = [t for t, _, _ in items]
            windows.append((self.tier(s), min(times), max(times) if len(times) > 1 else end_of_day))
        out = []
        for s, items in todays:
            tier = self.tier(s)
            for t, i, st in items:
                if any(wt > tier and a <= t <= b for wt, a, b in windows):
                    continue
                out.append((t, s, i, st))
        return sorted(out, key=lambda x: x[0])

    def skipping(self, day):
        return self.state.data.get("schedule_skip") == day.isoformat()

    # ---- describing
    def describe(self, step):
        do = step["do"]
        if do == "look":
            look = self.looks.find(step.get("look"))
            text = look["name"] if look else step.get("look", "?")
        elif do == "white":
            text = f"White {step.get('kelvin', self.e.white_k)} K"
        else:
            text = {"tonight": "Tonight's holiday look", "resume": "The last look", "off": "Off"}[do]
        if step.get("brightness") and do != "off":
            text += f" at {step['brightness']}%"
        return text

    @staticmethod
    def clock(t):
        return t.strftime("%I:%M %p").lstrip("0")

    @staticmethod
    def when_label(step):
        if step.get("sun"):
            off = step.get("offset", 0)
            return step["sun"] + (f" {'+' if off > 0 else '−'} {abs(off)} min" if off else "")
        h, m = (int(x) for x in step["at"].split(":"))
        return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"

    def upcoming(self, now=None, days=370):
        """(time, schedule, step) of the next step to run, or None."""
        import datetime
        now = now or datetime.datetime.now().astimezone()
        for k in range(days):
            day = now.date() + datetime.timedelta(days=k)
            if self.skipping(day):
                continue
            for t, s, _i, st in self.plan(day):
                if t > now:
                    return t, s, st
        return None

    def summary(self, now=None):
        import datetime
        now = now or datetime.datetime.now().astimezone()
        nxt = self.upcoming(now)
        if not nxt:
            return "Nothing scheduled"
        t, s, st = nxt
        k = (t.date() - now.date()).days
        day = "" if k == 0 else "Tomorrow " if k == 1 else t.strftime("%a ") if k < 7 else f"{t:%b} {t.day} "
        sun = f" ({self.when_label(st)})" if st.get("sun") else ""
        return f"{self.describe(st)}, {day}{self.clock(t)}{sun}"

    # ---- running
    def run_step(self, step, why="schedule"):
        do = step["do"]
        log.info("%s: %s", why, self.describe(step))
        if do == "look":
            look = self.looks.find(step.get("look"))
            if not look:
                log.warning("%s: look %s is gone", why, step.get("look"))
                return False
            ok = start_look(self.e, self.looks, look, manual=False)
        elif do == "tonight":
            _holiday, look = self.state.tonight(self.looks)
            ok = start_look(self.e, self.looks, look, manual=False) if look else (self.e.resume() or set_white(self.e))
        elif do == "resume":
            ok = self.e.resume() or set_white(self.e)
        elif do == "white":
            return set_white(self.e, step.get("kelvin"), step.get("brightness"))
        else:
            return start_look(self.e, self.looks, self.looks.find("off"), manual=False)
        if ok and step.get("brightness"):
            set_level(self.e, step["brightness"])
        return ok

    def tick(self, now=None):
        """Run the steps that are due. -> how many ran."""
        import datetime
        now = now or datetime.datetime.now().astimezone()
        ran = 0
        with self.lock:
            day = now.date()
            fired = [f for f in self.state.data.get("schedule_fired", []) if f.startswith(day.isoformat())]
            due = []
            if not self.skipping(day):
                for t, s, i, st in self.plan(day):
                    key = f"{day.isoformat()}|{s['id']}|{i}|{t.strftime('%H:%M')}"
                    if t <= now and (now - t).total_seconds() <= self.GRACE and key not in fired:
                        due.append((key, s, st))
            for key, s, st in due:
                fired.append(key)
                self.state.data["schedule_fired"] = fired
                self.state.save()
                try:
                    self.run_step(st, f"schedule {s['name']}")
                    ran += 1
                except Exception:
                    log.exception("schedule %s", s["name"])
        summary = self.summary(now)
        if ran or summary != self._last_summary:
            self._last_summary = summary
            self.on_change()
        return ran

    def loop(self):
        while True:
            time.sleep(15)
            try:
                self.tick()
            except Exception:
                log.exception("scheduler")

    def start(self):
        threading.Thread(target=self.loop, name="scheduler", daemon=True).start()

    # ---- changes
    def save(self, body):
        s = clean_schedule(body, self.looks, self.have_sun)
        with self.lock:
            scheds = self.schedules
            old = next((x for x in scheds if x["id"] == s.get("id")), None) if s.get("id") else None
            if old is None:
                if len(scheds) >= MAX_SCHEDULES:
                    raise ValueError(f"up to {MAX_SCHEDULES} schedules")
                slug = re.sub(r"[^a-z0-9]+", "-", s["name"].lower()).strip("-")[:30] or "schedule"
                sid, n = slug, 2
                while any(x["id"] == sid for x in scheds):
                    sid, n = f"{slug}-{n}", n + 1
                s["id"] = sid
                scheds.append(s)
            else:
                old.clear()
                old.update(s)
            self.state.save()
        self._last_summary = None
        self.on_change()
        return s

    def delete(self, sid):
        with self.lock:
            before = len(self.schedules)
            self.state.data["schedules"] = [x for x in self.schedules if x["id"] != sid]
            self.state.save()
            gone = len(self.schedules) < before
        if gone:
            self._last_summary = None
            self.on_change(removed=sid)
        return gone

    def enable(self, sid, on):
        with self.lock:
            s = next((x for x in self.schedules if x["id"] == sid), None)
            if not s:
                return None
            s["enabled"] = bool(on)
            self.state.save()
        self._last_summary = None
        self.on_change()
        return s

    def skip_today(self, on):
        import datetime
        with self.lock:
            self.state.data["schedule_skip"] = datetime.date.today().isoformat() if on else None
            self.state.save()
        self._last_summary = None
        self.on_change()

    def as_json(self, now=None):
        import datetime
        now = now or datetime.datetime.now().astimezone()
        day = now.date()
        today = {(s["id"], i): t for t, s, i, _ in self.plan(day)}
        out = []
        for s in self.schedules:
            steps = []
            for i, st in enumerate(s["steps"]):
                t = today.get((s["id"], i))
                steps.append({**st, "label": self.describe(st), "when": self.when_label(st),
                              "today": self.clock(t) if t else None})
            out.append({**s, "steps": steps, "today": self.covers(s, day) and s.get("enabled", True)})
        sun = None
        if self.have_sun:
            rise, sset = sun_times(day, self.lat, self.lon)
            sun = {"sunrise": self.clock(rise) if rise else None, "sunset": self.clock(sset) if sset else None}
        return {"list": out, "next": self.summary(now), "sun": sun, "skip_today": self.skipping(day),
                "limits": {"schedules": MAX_SCHEDULES, "steps": MAX_STEPS}}


def start_mqtt(engine, args, looks, state=None, sched=None):
    import paho.mqtt.client as mqtt

    base = args.topic.rstrip("/")
    dev = {"identifiers": ["eave_fx"], "name": "Eave effects engine", "manufacturer": "self-hosted",
           "model": "eave_fx", **({"configuration_url": args.public_url} if args.public_url else {})}
    avail = {"availability_topic": base + "/status"}
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="eave-fx-%04x" % random.randint(0, 0xFFFF))
    if args.mqtt_user:
        client.username_pw_set(args.mqtt_user, args.mqtt_password)
    client.will_set(base + "/status", "offline", retain=True)
    restore = {"pending": False, "tried": False}

    def publish_look(power=_ASK):
        try:
            name = current_look_name(engine, looks, power)
            if name != NO_ANSWER:  # not a choice in the select: leave its last state
                client.publish(base + "/look", name, retain=True)
                publish_light(name)
        except Exception:
            log.exception("publish look")

    def publish_light(name):
        """The Home Assistant light: on/off, brightness, and the look as its effect."""
        cmd = engine.cmd
        on = name != "Lights off"
        b = int(float(cmd.get("brightness", engine.brightness))) if cmd else (engine.white_b if engine.white_on else engine.brightness)
        look = looks.find(name)
        client.publish(base + "/light", json.dumps({"state": "ON" if on else "OFF", "brightness": b,
                                                    "effect": look["name"] if on and look else None}), retain=True)

    def publish_settings(st=None):
        st = dict(st or engine.settings())
        st["dark_text"] = ", ".join(str(z) for z in st["dark"])
        client.publish(base + "/settings", json.dumps(st), retain=True)

    engine.on_settings = lambda st: engine.mqtt_ok and publish_settings(st)

    def publish_schedules(removed=None):
        """A switch per schedule, Skip today, and the next step as a sensor."""
        if sched is None:
            return
        if removed:
            client.publish(f"homeassistant/switch/eave_fx/sched_{removed.replace('-', '_')}/config", "", retain=True)
            client.publish(f"{base}/schedule/{removed}", "", retain=True)
        for sc in sched.schedules:
            uid = sc["id"].replace("-", "_")
            client.publish(f"homeassistant/switch/eave_fx/sched_{uid}/config", json.dumps({
                "name": f"Schedule: {sc['name']}", "unique_id": f"eave_fx_sched_{uid}", "icon": "mdi:calendar-clock",
                "command_topic": f"{base}/schedule/{sc['id']}/set", "state_topic": f"{base}/schedule/{sc['id']}",
                "device": dev, **avail}), retain=True)
            client.publish(f"{base}/schedule/{sc['id']}", "ON" if sc.get("enabled", True) else "OFF", retain=True)
        import datetime
        client.publish(base + "/schedule_skip", "ON" if sched.skipping(datetime.date.today()) else "OFF", retain=True)
        client.publish(base + "/schedule_next", sched.summary(), retain=True)

    if sched is not None:
        sched.on_change = lambda removed=None: engine.mqtt_ok and publish_schedules(removed)

    def publish_state(cmd):
        client.publish(base + "/state", json.dumps(cmd), retain=True)
        if cmd.get("speed") is not None:
            client.publish(base + "/speed", str(round(abs(float(cmd["speed"])), 2)), retain=True)
        # Right after a stop the strip is still on (Home Assistant's white look takes over).
        threading.Thread(target=publish_look, args=(True if not engine.cmd else _ASK,), daemon=True).start()

    engine.on_state = publish_state

    state = state or State()

    def publish_holiday():
        name, look = state.tonight(looks)
        client.publish(base + "/holiday", json.dumps({"look": look["name"] if look else "None",
                                                      "holiday": name or "None"}), retain=True)

    def request(payload):
        """homeassistant mode: ask Home Assistant to start a look (it runs it with its own scripts)."""
        if not engine.mqtt_ok:
            return False
        return client.publish(base + "/request", json.dumps(payload)).rc == 0

    engine.request = request

    def publish_brightness(value):
        client.publish(base + "/brightness", str(int(value)), retain=True)

    engine.on_brightness = publish_brightness

    def on_disconnect(c, userdata, flags, reason, props):
        engine.mqtt_ok = False
        log.warning("MQTT disconnected: %s", reason)

    def finish_restore():
        if restore["pending"]:  # nothing retained to resume
            restore["pending"] = False
            client.unsubscribe(base + "/state")
            publish_state(engine.state_now())

    def on_connect(c, userdata, flags, reason, props):
        if reason.is_failure:
            engine.mqtt_ok = False
            log.error("MQTT connect failed: %s", reason)
            return
        engine.mqtt_ok = True
        log.info("MQTT connected to %s:%s", args.mqtt_host, args.mqtt_port)
        c.subscribe(base + "/set")
        c.subscribe(base + "/overlay")
        c.subscribe(base + "/look/set")
        c.subscribe(base + "/brightness/set")
        c.subscribe(base + "/white/set")
        c.subscribe(base + "/holiday/start")
        c.subscribe(base + "/resume")
        if sched is not None:
            c.subscribe(base + "/schedule/+/set")
            c.subscribe(base + "/schedule_skip/set")
        for t in ("/light/set", "/speed/set", "/crossfade/set", "/dark/set", "/settings/set"):
            c.subscribe(base + t)
        if not restore["tried"] and engine.cmd is None and not engine.white_on:
            # Just started: pick up the look that was running before a restart or redeploy (the
            # retained state), instead of leaving the eaves on a still frame. Only once: after a
            # broker reconnect the retained state is our own, and replaying it could switch on a
            # strip that Home Assistant has since turned off.
            restore["tried"] = restore["pending"] = True
            c.subscribe(base + "/state")
            threading.Timer(3.0, finish_restore).start()
        else:
            restore["tried"] = True
            publish_state(engine.state_now())
        c.publish(base + "/status", "online", retain=True)
        c.publish("homeassistant/binary_sensor/eave_fx/status/config", json.dumps({
            "name": "Status", "unique_id": "eave_fx_status", "device_class": "connectivity",
            "state_topic": base + "/status", "payload_on": "online", "payload_off": "offline",
            "device": dev}), retain=True)
        c.publish("homeassistant/sensor/eave_fx/effect/config", json.dumps({
            "name": "Effect", "unique_id": "eave_fx_effect", "icon": "mdi:auto-fix",
            "state_topic": base + "/state", "value_template": "{{ value_json.effect }}",
            "json_attributes_topic": base + "/state", "device": dev, **avail}), retain=True)
        options = [l["name"] for l in looks.all] + ["Custom"]
        c.publish("homeassistant/select/eave_fx/look/config", json.dumps({
            "name": "Look", "unique_id": "eave_fx_look", "icon": "mdi:palette",
            "command_topic": base + "/look/set", "state_topic": base + "/look",
            "options": options, "device": dev, **avail}), retain=True)
        c.publish("homeassistant/sensor/eave_fx/holiday/config", json.dumps({
            "name": "Holiday look tonight", "unique_id": "eave_fx_holiday", "icon": "mdi:calendar-star",
            "state_topic": base + "/holiday", "value_template": "{{ value_json.look }}",
            "json_attributes_topic": base + "/holiday", "device": dev, **avail}), retain=True)
        c.publish("homeassistant/button/eave_fx/tonight/config", json.dumps({
            "name": "Back to tonight's look", "unique_id": "eave_fx_tonight", "icon": "mdi:calendar-refresh",
            "command_topic": base + "/holiday/start", "device": dev, **avail}), retain=True)
        # The engine is in charge; these give Home Assistant the same controls as the web page.
        c.publish("homeassistant/light/eave_fx/light/config", json.dumps({
            "name": None, "unique_id": "eave_fx_light", "icon": "mdi:home-roof", "schema": "json",
            "command_topic": base + "/light/set", "state_topic": base + "/light",
            "brightness": True, "brightness_scale": 100, "effect": True,
            "effect_list": [l["name"] for l in looks.all if l["id"] != "off"],
            "device": dev, **avail}), retain=True)
        c.publish("homeassistant/button/eave_fx/resume/config", json.dumps({
            "name": "Back to the last look", "unique_id": "eave_fx_resume", "icon": "mdi:restore",
            "command_topic": base + "/resume", "device": dev, **avail}), retain=True)
        c.publish("homeassistant/number/eave_fx/speed/config", json.dumps({
            "name": "Speed", "unique_id": "eave_fx_speed", "icon": "mdi:speedometer",
            "command_topic": base + "/speed/set", "state_topic": base + "/speed",
            "min": 0.05, "max": MAX_SPEED, "step": 0.05, "unit_of_measurement": "×", "mode": "box",
            "device": dev, **avail}), retain=True)
        c.publish("homeassistant/number/eave_fx/crossfade/config", json.dumps({
            "name": "Fade between looks", "unique_id": "eave_fx_crossfade", "icon": "mdi:transition",
            "command_topic": base + "/crossfade/set", "state_topic": base + "/settings",
            "value_template": "{{ value_json.crossfade }}", "min": 0, "max": 5, "step": 0.5,
            "unit_of_measurement": "s", "mode": "slider", "entity_category": "config",
            "device": dev, **avail}), retain=True)
        c.publish("homeassistant/text/eave_fx/dark/config", json.dumps({
            "name": "Always-dark zones", "unique_id": "eave_fx_dark", "icon": "mdi:lightbulb-off-outline",
            "command_topic": base + "/dark/set", "state_topic": base + "/settings",
            "value_template": "{{ value_json.dark_text }}", "pattern": "^[0-9, ]*$", "max": 255,
            "entity_category": "config", "device": dev, **avail}), retain=True)
        publish_settings()
        if sched is not None:
            c.publish("homeassistant/sensor/eave_fx/schedule_next/config", json.dumps({
                "name": "Next scheduled", "unique_id": "eave_fx_schedule_next", "icon": "mdi:calendar-arrow-right",
                "state_topic": base + "/schedule_next", "device": dev, **avail}), retain=True)
            c.publish("homeassistant/switch/eave_fx/schedule_skip/config", json.dumps({
                "name": "Skip schedules today", "unique_id": "eave_fx_schedule_skip", "icon": "mdi:calendar-remove",
                "command_topic": base + "/schedule_skip/set", "state_topic": base + "/schedule_skip",
                "device": dev, **avail}), retain=True)
            publish_schedules()
        if engine.mode == "direct":
            c.publish("homeassistant/number/eave_fx/brightness/config", json.dumps({
                "name": "Brightness", "unique_id": "eave_fx_brightness", "icon": "mdi:brightness-6",
                "command_topic": base + "/brightness/set", "state_topic": base + "/brightness",
                "min": 1, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
                "device": dev, **avail}), retain=True)
            publish_brightness(engine.brightness)
        publish_holiday()

    def light_command(w):
        """{"state": "ON"/"OFF", "brightness": 1-100, "effect": look name} from the light entity."""
        if str(w.get("state", "ON")).upper() == "OFF":
            start_look(engine, looks, looks.find("off"))
            return
        look = looks.find(w.get("effect")) if w.get("effect") else None
        if look:
            start_look(engine, looks, look)
        elif engine.cmd is None and not engine.white_on:
            if not engine.resume():
                set_white(engine)
        if w.get("brightness") is not None:
            set_level(engine, w["brightness"])

    def on_message(c, userdata, msg):
        try:
            text = msg.payload.decode()
            if msg.topic == base + "/state":
                if restore["pending"] and msg.retain:
                    restore["pending"] = False
                    c.unsubscribe(base + "/state")
                    prev = json.loads(text or "{}")
                    if isinstance(prev, dict) and str(prev.get("effect", "off")) not in ("off", "stop", "") \
                            and engine.cmd is None and not engine.white_on:
                        log.info("resuming %s after restart", engine.label(prev))
                        if engine.mode == "direct":
                            prev.pop("dark", None)
                        engine.handle(prev)
                    else:
                        publish_state(engine.state_now())
                return
            if sched is not None and msg.topic == base + "/schedule_skip/set":
                sched.skip_today(text.strip().upper() == "ON")
                return
            if sched is not None and msg.topic.startswith(base + "/schedule/") and msg.topic.endswith("/set"):
                sid = msg.topic[len(base + "/schedule/"):-len("/set")]
                if sched.enable(sid, text.strip().upper() == "ON") is None:
                    publish_schedules(removed=sid)  # a schedule that's gone: clear its switch
                return
            if msg.topic.endswith("/look/set"):
                look = looks.find(text)
                if not look:  # "Custom" or unknown: just show the real state again
                    publish_look()
                    return
                log.info("look picker: %s", look["name"])
                start_look(engine, looks, look)
                return
            if msg.topic.endswith("/brightness/set"):
                if engine.mode == "direct":
                    engine.set_brightness(text)
                return
            if msg.topic.endswith("/white/set"):  # {"kelvin": 2700, "brightness": 80} (either may be left out)
                w = json.loads(text or "{}") if text.strip().startswith("{") else {"kelvin": text}
                set_white(engine, w.get("kelvin"), w.get("brightness"))
                return
            if msg.topic.endswith("/light/set"):  # the Home Assistant light
                w = json.loads(text) if text.strip().startswith("{") else {"state": text}
                light_command(w)
                return
            if msg.topic.endswith("/speed/set"):  # live, keeps the direction
                if engine.cmd:
                    live_speed(engine, text)
                return
            if msg.topic.endswith("/crossfade/set"):
                change_settings(engine, state, {"crossfade": text})
                return
            if msg.topic.endswith("/dark/set"):
                change_settings(engine, state, {"dark": text})
                return
            if msg.topic.endswith("/settings/set"):
                change_settings(engine, state, json.loads(text or "{}"))
                return
            if msg.topic.endswith("/resume"):  # back on with the last look (after the spotlight, at sunset)
                if not engine.resume():
                    set_white(engine)
                return
            if msg.topic.endswith("/holiday/start"):  # sunset: tonight's holiday look (not a hand pick)
                name, look = state.tonight(looks)
                if look:
                    log.info("holiday: %s look tonight is %s", name, look["name"])
                    start_look(engine, looks, look, manual=False)
                else:
                    log.info("holiday/start: no holiday tonight")
                return
            cmd = json.loads(text or "{}")
            if msg.topic.endswith("/overlay"):
                engine.handle_overlay(cmd if isinstance(cmd, dict) else {"clear": True})
                return
            if isinstance(cmd, str):
                cmd = {"effect": cmd}
            if engine.mode == "direct" and isinstance(cmd, dict):
                cmd.pop("dark", None)  # the engine's own dark zones apply (Settings page)
            engine.handle(cmd)
        except Exception:
            log.exception("bad message on %s: %r", msg.topic, msg.payload[:200])

    def housekeeping():
        """Keep the picker right when Home Assistant turns a still look off, and the holiday
        sensor right after midnight."""
        last_day = None
        while True:
            time.sleep(20)
            if not engine.mqtt_ok:
                continue
            if engine.cmd is None:
                publish_look()
            today = time.strftime("%Y-%m-%d")
            if today != last_day:
                last_day = today
                publish_holiday()

    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message
    client.reconnect_delay_set(1, 30)
    client.connect_async(args.mqtt_host, args.mqtt_port, keepalive=30)
    client.loop_start()
    threading.Thread(target=housekeeping, name="housekeeping", daemon=True).start()
    return client


# ----------------------------------------------------------------------------- status widget + web page

def _ago(ts):
    s = max(0, int(time.time() - ts))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60} min ago"
    return f"{s // 86400} d ago"


def _duration(s):
    s = int(s)
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


class Widget:
    """Serves the status widget (dashboard.json) and the web page. Look buttons start looks the
    same way the Look select does (start_look: here, or through Home Assistant)."""

    def __init__(self, engine, looks, links=None, public_url="", state=None, sched=None):
        self.state = state or State()
        self.sched = sched
        self.public_url = public_url
        self.e = engine
        self.looks = looks
        self.links = links or []
        self._power = (0.0, None)  # (checked at, True/False/None)
        self._view = (0.0, None)   # (read at, strip frame) while idle

    def power(self):
        """Strip power, asked at most every 20 s. While it streams 24 packets a second the strip
        misses about half of these queries, so ask up to 4 times, and only report "no answer"
        after two rounds in a row fail (until then keep the last known answer)."""
        t, p = self._power
        if time.monotonic() - t > 20:
            got = None
            for _ in range(4):
                got = query_power(self.e.host, timeout=0.6)
                if got is not None:
                    break
            self._misses = 0 if got is not None else getattr(self, "_misses", 0) + 1
            if got is not None or self._misses >= 2:
                p = got
            self._power = (time.monotonic(), p)
        return p

    def favorites(self):
        favs = [self.looks.find(x) for x in self.state.favorites(self.looks)] or BUILTIN_LOOKS
        return [l for l in favs if l][:8]

    def dashboard(self):
        e = self.e
        with e.lock:
            cmd = dict(e.cmd) if e.cmd else None
            since, ov = e.since, e._overlay_now()
            history = list(e.history)
            fps = e.fps_now
        power = self.power()
        streaming = cmd is not None

        if power is None:
            status, summary = "error", f"The strip at {e.host} isn't answering."
        elif not e.mqtt_ok and e.mode == "homeassistant":
            status, summary = "error", "Not connected to Home Assistant (MQTT), so buttons won't work."
        elif streaming and fps is not None and fps < e.fps * 0.6:
            status = "warn"
            summary = f"{e.label(cmd)} is running slow ({fps:.1f} of {e.fps:.0f} fps)."
        elif streaming:
            status = "ok"
            summary = f"{e.label(cmd)} · {cmd.get('effect')} · {int(float(cmd.get('brightness', 80)))}%"
        elif power:
            status, summary = "ok", "Lights on with a still look from Home Assistant (no effect running)."
        else:
            status, summary = "ok", "Lights off."
        if ov:
            summary += f" Welcome light on {len(ov[0])} zones for {max(0, int(ov[2] - time.monotonic()))} s more."
        if self.looks.error:
            status, summary = "warn", f"looks.yaml didn't load ({self.looks.error[:120]}). " + summary

        stats = [
            {"label": "Look", "value": e.label(cmd) if streaming else ("Still" if power else "Off")},
            {"label": "Strip", "value": {True: "On", False: "Off", None: "No answer"}[power],
             "status": "error" if power is None else None},
            {"label": "Frame rate", "value": ("starting" if fps is None else f"{fps:.1f}") if streaming else "0",
             "unit": "" if streaming and fps is None else "fps",
             "status": "warn" if streaming and fps is not None and fps < e.fps * 0.6 else None},
            {"label": "Running for", "value": _duration(time.time() - since) if since else "-"},
            {"label": "MQTT", "value": "Connected" if e.mqtt_ok else "Not connected",
             "status": None if e.mqtt_ok or e.mode == "direct" else "error"},
            {"label": "Engine up", "value": _duration(time.time() - e.started)},
        ]
        if streaming:
            stats.insert(1, {"label": "Brightness", "value": int(float(cmd.get("brightness", 80))), "unit": "%"})
        holiday, tonight = self.state.tonight(self.looks)
        if tonight:
            stats.append({"label": f"{holiday} look tonight", "value": tonight["name"]})
        items = [{"title": label, "subtitle": _ago(ts), "status": "ok" if i == 0 and streaming else None}
                 for i, (ts, label) in enumerate(history[:5])]
        if e.last_error and time.time() - e.last_error[0] < 3600:
            items.insert(0, {"title": "Frame error", "subtitle": f"{e.last_error[1]} ({_ago(e.last_error[0])})",
                             "status": "warn"})
        actions = [{"id": l["id"], "label": l["name"], **{k: l[k] for k in ("confirm", "style") if k in l}}
                   for l in self.favorites()]
        return {"status": status, "summary": summary, "stats": stats, "items": items,
                "actions": actions,
                "links": ([{"label": "All looks", "url": self.public_url}] if self.public_url else []) + self.links}

    def start(self, look_id):
        """-> (http status, message)"""
        look = self.looks.find(look_id)
        if not look:
            return 404, f"No look {look_id!r}."
        before = self.e.since
        if not start_look(self.e, self.looks, look):
            return 503, "Not connected to Home Assistant, so the look couldn't be started."
        log.info("look button: %s", look["name"])
        if self.e.mode == "homeassistant":
            # Give Home Assistant a moment, so a refresh right after shows the new look.
            for _ in range(30):
                if self.e.since != before:
                    break
                time.sleep(0.1)
        self._power = (0.0, None)
        return 200, f"Started {look['name']}."

    def frame(self):
        """Live preview for the web page: zone colors as hex, plus what's running."""
        e = self.e
        with e.lock:
            frame = list(e.last_frame) if e.effect and e.last_frame else None
            cmd = dict(e.cmd) if e.cmd else None
            fps = e.fps_now
        if frame is None:  # idle: show what Home Assistant put on the strip (read at most every 3 s)
            t, view = self._view
            if time.monotonic() - t > 3:
                view = read_strip(e.host)
                self._view = (time.monotonic(), view)
            frame = view or []
            if frame and self.power() is False:
                frame = [(0.0, 0.0, 0.0, 3500)] * len(frame)
        return {"v": PAGE_VERSION, "zones": [hsvk_hex(*z) for z in frame], "dark": sorted(e.dark or e.default_dark),
                "kelvin": e.white_k, "brightness": int(float(cmd.get("brightness", e.brightness))) if cmd else e.brightness,
                "look": e.label(cmd) if cmd else current_look_name(e, self.looks, self.power()),
                "effect": cmd.get("effect") if cmd else None, "fps": round(fps, 1) if fps else None,
                "cmd": {k: cmd[k] for k in ("effect", "colors", "speed", "block", "blend", "brightness", "name")
                        if k in cmd} if cmd else None, "white_on": e.white_on}

    def star(self, look_id):
        look = self.looks.find(look_id)
        if not look or look["id"] in ("normal", "off"):
            return 404, f"No look {look_id!r} to star."
        on = self.state.toggle_star(look["id"])
        return 200, f"{look['name']} {'added to' if on else 'removed from'} favorites."

    def white(self, kelvin=None, brightness=None):
        if not set_white(self.e, kelvin, brightness):
            return 503, "Not connected to Home Assistant, so white couldn't be set."
        return 200, f"White, {self.e.white_k} K."

    def level(self, value):
        if not set_level(self.e, value):
            return 503, "Not connected to Home Assistant, so brightness couldn't be set."
        return 200, f"Brightness {int(num(value))}%."

    def speed(self, value):
        sp = live_speed(self.e, value)
        return 200, f"Speed {abs(sp):g}×."

    def custom(self, body):
        """Start any movement with your own colors.
        body: {"effect", "colors": ["#rrggbb" | "white" | kelvin, ...], "speed", "block", "base": look id}"""
        cmd = custom_look(body, self.looks)
        if not start_look(self.e, self.looks, cmd, manual=False):
            return 503, "Not connected to Home Assistant, so the look couldn't be started."
        log.info("custom look: %s %s", cmd["effect"], cmd.get("colors"))
        self._power = (0.0, None)
        return 200, f"Started {cmd['name']}."

    def holiday_looks(self, name, body):
        """Set a holiday's rotation from the web page. body: {"looks": [ids]} or {"reset": true}."""
        entry = next((c for c in self.looks.calendar if c.get("name") == name), None)
        if not entry:
            return 404, "No such holiday."
        rot = dict(self.state.data.get("rotation") or {})
        if body.get("reset"):
            rot.pop(name, None)
            msg = f"{name} is back to its usual looks."
        else:
            ids = []
            for x in body.get("looks") or []:
                look = self.looks.find(x)
                if not look or look["id"] in ("off", "normal"):
                    raise ValueError(f"no look {x!r}")
                if look["id"] not in ids:
                    ids.append(look["id"])
            if not ids:
                raise ValueError("keep at least one look in the rotation")
            rot[name] = ids[:40]
            msg = f"{name}: {len(ids)} look{'s' if len(ids) != 1 else ''} in the rotation."
        with self.state.lock:
            self.state.data["rotation"] = rot
            self.state.save()
        self.looks.set_rotation(rot)
        return 200, msg

    def holiday_tonight(self, lid):
        """Make a look tonight's holiday look and start it."""
        holiday, _ = self.looks.holiday()
        if not holiday:
            return 404, "No holiday tonight."
        look = self.looks.find(lid)
        if not look or look["id"] in ("off", "normal"):
            return 404, "No such look."
        self.state.pick_tonight(look["id"])
        if not start_look(self.e, self.looks, look, manual=False):
            return 503, "Saved as tonight's look, but it couldn't be started."
        self._power = (0.0, None)
        return 200, f"{look['name']} is tonight's {holiday} look."

    def tonight(self):
        """Back to tonight's holiday look after a hand pick (same as sunset; not counted as a pick)."""
        holiday, look = self.state.tonight(self.looks)
        if not look:
            return 404, "No holiday look tonight."
        if not start_look(self.e, self.looks, look, manual=False):
            return 503, "Not connected to Home Assistant, so the look couldn't be started."
        log.info("back to tonight's look: %s", look["name"])
        self._power = (0.0, None)
        return 200, f"Back to {look['name']}."

    def tweak(self, body):
        """Live change from the Create page: applied to the running look in place."""
        params = clean_tweak(body)
        if not params:
            return 400, "Nothing to change."
        cmd = self.e.tweak(params)
        self._power = (0.0, None)
        return 200, f"{cmd['name']}."

    def save_mine(self, body):
        """Save a look from the Create page to My looks (same name replaces it)."""
        c = clean_tweak(body)
        if not c.get("name"):
            return 400, "Give the look a name."
        if "effect" not in c:
            return 400, "Pick a movement."
        if c["effect"] not in ("flame", "rainbow") and not c.get("colors"):
            return 400, "Pick at least one color."
        look = {k: c[k] for k in ("name", "effect", "colors", "speed", "block", "blend", "brightness") if k in c}
        look["swatch"] = [color_hex(x) for x in c.get("colors", [])][:8]
        if len(self.state.data["mine"]) >= MAX_MINE and not any(
                l.get("name", "").lower() == look["name"].lower() for l in self.state.data["mine"]):
            return 400, f"My looks is full ({MAX_MINE}). Delete one first."
        saved = self.state.save_mine(look)
        self.looks.set_mine(self.state.data["mine"])
        with self.e.lock:  # the running look is this one now: show its saved name
            if self.e.cmd and self.e.cmd.get("effect") == saved["effect"] and self.e.cmd.get("colors") == saved.get("colors"):
                self.e.cmd["name"] = saved["name"]
        return 200, f"Saved {saved['name']} to My looks."

    def delete_mine(self, lid):
        if not self.state.delete_mine(lid):
            return 404, "No such saved look."
        self.looks.set_mine(self.state.data["mine"])
        return 200, "Deleted."

    def settings(self, body):
        if not change_settings(self.e, self.state, body):
            return 400, "Nothing to change."
        return 200, "Saved."

    def resume(self):
        if not self.e.resume():
            return 404, "Nothing has been on yet."
        self._power = (0.0, None)
        return 200, f"Back to {self.e.label(self.e.last_on)}."

    def save_schedule(self, body):
        if not self.sched:
            return 503, "Schedules are off."
        s = self.sched.save(body)
        return 200, f"Saved {s['name']}."

    def schedule_action(self, sid, action, q):
        if not self.sched:
            return 503, "Schedules are off."
        if action == "delete":
            return (200, "Deleted.") if self.sched.delete(sid) else (404, "No such schedule.")
        if action == "enable":
            s = self.sched.enable(sid, q.get("on", "1") not in ("0", "false", "off"))
            return (200, f"{s['name']} is {'on' if s['enabled'] else 'off'}.") if s else (404, "No such schedule.")
        if action == "run":  # try one step now
            s = next((x for x in self.sched.schedules if x["id"] == sid), None)
            i = int(q.get("step", "0"))
            if not s or not 0 <= i < len(s["steps"]):
                return 404, "No such step."
            self.sched.run_step(s["steps"][i], "try step")
            self._power = (0.0, None)
            return 200, f"Trying: {self.sched.describe(s['steps'][i])}."
        return 404, "not found"

    def skip_today(self, on):
        if not self.sched:
            return 503, "Schedules are off."
        self.sched.skip_today(on)
        return 200, "Skipping the schedules today." if on else "Schedules are back on today."

    def looks_json(self):
        # The page has White and Off buttons up top, so the built-in looks don't get a tab or tiles.
        groups = []
        if self.looks.mine:
            groups.append({"name": MY_LOOKS, "looks": [{k: l[k] for k in ("id", "name", "icon", "effect", "swatch", "colors",
                                                                          "speed", "block", "blend", "brightness") if k in l}
                                                       for l in self.looks.mine]})
        for l in self.looks.looks:
            if not groups or groups[-1]["name"] != l.get("group"):
                groups.append({"name": l.get("group") or "Looks", "looks": []})
            groups[-1]["looks"].append({k: l[k] for k in ("id", "name", "icon", "effect", "swatch", "confirm",
                                                          "colors", "speed", "block") if k in l})
        holiday, tonight = self.state.tonight(self.looks)
        favs = [x for x in self.state.favorites(self.looks, limit=12) if x not in ("normal", "off")][:8]
        e = self.e
        settings = {"dark": sorted(e.default_dark), "crossfade": e.crossfade, "white_k": e.white_k,
                    "brightness": e.brightness, "zones": e.zones, "mode": e.mode}
        return {"favorites": favs, "groups": groups, "effects": EFFECT_INFO, "settings": settings,
                "limits": {"colors": MAX_CUSTOM_COLORS, "speed": MAX_SPEED, "block": MAX_BLOCK},
                "stars": list(self.state.data["stars"]), "picks": dict(self.state.data["picks"]),
                "tonight": {"holiday": holiday, "look": tonight["name"], "id": tonight["id"]} if tonight else None,
                "holidays": self.looks.holidays(), "nights": list(self.state.data["nights"]),
                "schedules": self.sched.as_json() if self.sched else None}


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Eave lights</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><path fill='%23ffb347' d='M12 3 2 12h3v8h14v-8h3z'/></svg>">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@mdi/font@7.4.47/css/materialdesignicons.min.css" integrity="sha384-HphS8cQyN+eYiJ5PMbzShG6qZdRtvHPVLPkYb8JwMkmNgaIxrFVDhQe3jIbq3EZ2" crossorigin="anonymous" referrerpolicy="no-referrer">
<style>
:root{--bg:#0d1015;--panel:#151a21;--card:#1a2029;--line:#262e3a;--text:#e9edf2;--muted:#8d97a6;--accent:#7aa7ff;--star:#ffc24a;--danger:#ff6b6b}
@media (prefers-color-scheme: light){:root{--bg:#f3f5f8;--panel:#fff;--card:#fff;--line:#e1e5eb;--text:#1a1f26;--muted:#5f6876;--accent:#2f6fe0;--star:#e0a000;--danger:#d93838}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
button{font:inherit;color:inherit}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px}
header{position:sticky;top:0;z-index:3;background:var(--bg)}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;padding-top:14px}
h1{font-size:20px;margin:0;font-weight:650;letter-spacing:.2px;white-space:nowrap}
.now{color:var(--muted);font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:1 1 0;text-align:right}
.now b{color:var(--text);font-weight:600}
.house{margin:10px 0;background:#06080b;border:1px solid #1b222c;border-radius:14px;padding:14px 14px 10px;position:relative}
.house::before{content:"";position:absolute;left:14px;right:14px;top:29px;height:2px;background:#202833;border-radius:2px}
canvas{display:block;width:100%;height:32px;position:relative}
.controls{display:grid;grid-template-columns:auto auto 1fr 1fr 1fr;gap:10px 18px;align-items:center;margin:0 0 10px}
.brand{display:flex;align-items:center;gap:10px;flex:none}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;font-weight:700;letter-spacing:.3px;padding:3px 10px 3px 8px;border-radius:999px;color:#fff;background:var(--holgrad);text-decoration:none;white-space:nowrap;text-shadow:0 1px 2px #0008}
.badge .mdi{font-size:15px}
.holline{height:3px;background:var(--holgrad,var(--line));opacity:.85}
.spd{background:linear-gradient(90deg,#2a2f38,var(--accent))!important}
input[type=range]:disabled{opacity:.35}
input[type=range]:disabled::-webkit-slider-thumb{cursor:default}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:1px solid var(--line);background:var(--panel);border-radius:12px;padding:8px 14px;font-weight:600;cursor:pointer;white-space:nowrap}
.btn .mdi{font-size:19px}
.btn.on{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.danger{color:var(--danger)}
.btn:disabled{opacity:.45;cursor:default}
.btn.small{padding:5px 10px;font-size:13px;border-radius:10px}.btn.small .mdi{font-size:16px}
#white .mdi{color:#ffd9a0}
.slider{display:flex;flex-direction:column;gap:2px;min-width:0}
.slider label,.lbl{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:13px;color:var(--muted)}
.slider label b,.lbl b{color:var(--text);font-weight:600}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:10px;border-radius:6px;background:var(--line);outline:none;margin:7px 0}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;background:#fff;border:2px solid #0006;box-shadow:0 1px 4px #0008;cursor:pointer}
input[type=range]::-moz-range-thumb{width:20px;height:20px;border-radius:50%;background:#fff;border:2px solid #0006;cursor:pointer}
.kel{background:linear-gradient(90deg,#ff8a1f,#ffc68a,#fff1df,#e9f1ff,#bcd6ff)!important}
.bri{background:linear-gradient(90deg,#2a2f38,#fff5e6)!important}
.acc{background:linear-gradient(90deg,#2a2f38,var(--accent))!important}
nav.views{display:flex;gap:4px;margin:0 -4px}
nav.views a{display:flex;align-items:center;gap:7px;padding:10px 12px;color:var(--muted);text-decoration:none;font-weight:600;border-bottom:2px solid transparent}
nav.views a .mdi{font-size:19px}
nav.views a[aria-current=page]{color:var(--text);border-bottom-color:var(--accent)}
main.wrap{padding-top:18px;padding-bottom:48px}
.view[hidden]{display:none}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chips.scroll{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px;scrollbar-width:none}.chips.scroll::-webkit-scrollbar{display:none}
.chip{flex:none;display:flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--panel);border-radius:999px;padding:6px 12px;font-size:14px;cursor:pointer}
.chip .mdi{font-size:17px;color:var(--muted)}
.chip[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#fff}
.chip[aria-pressed=true] .mdi{color:#fff}
.tonight{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:14px;margin:14px 0;min-height:20px}
.tonight .mdi{font-size:18px;color:#ffb347}
.tonight .btn{margin-left:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.look{position:relative;border:1px solid var(--line);background:var(--card);border-radius:16px;padding:16px 10px 0;text-align:center;cursor:pointer;display:flex;flex-direction:column;align-items:center;gap:8px;overflow:hidden;min-height:112px;transition:border-color .15s,transform .15s}
.look:hover{border-color:var(--accent);transform:translateY(-1px)}
.look.on{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.look .gl{font-size:36px;line-height:1;filter:drop-shadow(0 0 8px var(--glow))}
.look .nm{font-size:14px;font-weight:500}
.look .gl.multi{color:transparent!important;-webkit-background-clip:text;background-clip:text;background-size:200% 100%;filter:drop-shadow(0 0 6px var(--glow))}
.look.on .gl.multi{animation:drift 3s linear infinite}
@keyframes drift{from{background-position:0 0}to{background-position:-100% 0}}
@media (prefers-reduced-motion: reduce){.look.on .gl.multi{animation:none}}
.look .live{position:absolute;top:12px;right:42px;font-size:11px;color:var(--accent);font-weight:700;letter-spacing:.4px}
.corner{position:absolute;top:4px;width:34px;height:34px;display:flex;align-items:center;justify-content:center;border:0;background:none;color:var(--muted);cursor:pointer;border-radius:10px;opacity:.55}
.corner:hover{opacity:1;background:#ffffff10;color:var(--text)}
.corner .mdi{font-size:19px}
.corner.l{left:4px}.corner.r{right:4px}
.corner.star.on{color:var(--star);opacity:1}
.sw{display:flex;width:calc(100% + 20px);height:6px;margin-top:auto}.sw span{flex:1}
.hint{color:var(--muted);font-size:13px;margin:14px 0 0}
.empty{color:var(--muted);border:1px dashed var(--line);border-radius:16px;padding:28px;text-align:center}
/* Home */
.home{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:18px;align-items:start}
.home .wide{grid-column:1/-1}
.nowname{font-size:24px;font-weight:700;margin:0;line-height:1.2}
.facts{display:flex;flex-wrap:wrap;gap:6px}
.fact{font-size:12px;font-weight:600;color:var(--muted);background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:3px 10px}
.lnk{color:var(--accent);text-decoration:none;font-weight:600;font-size:14px;display:inline-flex;align-items:center;gap:4px}
.lnk:hover{text-decoration:underline}
.mini{display:flex;align-items:center;gap:12px;border:1px solid var(--line);background:var(--panel);border-radius:12px;padding:10px 12px;cursor:pointer;text-align:left;width:100%}
.mini:hover{border-color:var(--accent)}
.mini .gl{font-size:26px}
.mini .tx{display:grid;min-width:0;flex:1}.mini .tx b{font-weight:650}.mini .tx span{color:var(--muted);font-size:13px}
.mini .bar{width:64px;height:8px;border-radius:4px;display:flex;overflow:hidden;flex:none}.mini .bar span{flex:1}
.list{display:grid;gap:8px}
/* Holidays */
.hcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
.hcard{position:relative;border:1px solid var(--line);background:var(--card);border-radius:16px;padding:16px 16px 22px;cursor:pointer;display:grid;gap:4px;overflow:hidden;text-decoration:none;color:inherit;transition:border-color .15s,transform .15s}
.hcard:hover{border-color:var(--accent);transform:translateY(-1px)}
.hcard.now{border-color:transparent;box-shadow:0 0 0 2px var(--hc1) inset}
.hcard .hn{font-size:17px;font-weight:700;display:flex;align-items:center;gap:8px}
.hcard .hd{color:var(--muted);font-size:13px}
.hcard .stripe{position:absolute;left:0;right:0;bottom:0;height:7px;display:flex}.hcard .stripe span{flex:1}
.when{font-size:12px;font-weight:700;color:var(--muted)}
.hcard.now .when{color:var(--text)}
.hhero{border-radius:18px;padding:22px;border:1px solid var(--line);background:linear-gradient(135deg,var(--hh1) 0%,transparent 70%),var(--card);display:grid;gap:10px;margin-bottom:18px;position:relative;overflow:hidden}
.hhero h2{margin:0;font-size:26px;display:flex;align-items:center;gap:10px}
.hhero .stripe{position:absolute;left:0;right:0;bottom:0;height:5px;display:flex}.hhero .stripe span{flex:1}
.crumb{display:inline-flex;align-items:center;gap:4px;color:var(--muted);text-decoration:none;font-size:14px;font-weight:600;margin-bottom:12px}
.crumb:hover{color:var(--text)}
.look.foot .nm{margin-bottom:34px}
.look .pill{position:absolute;left:8px;bottom:12px;font-size:10px;font-weight:800;letter-spacing:.4px;color:#fff;background:var(--accent);border-radius:999px;padding:1px 7px}
.addlooks{display:grid;gap:12px}
.addlooks .grp{display:grid;gap:6px}.addlooks .grp b{font-size:13px;color:var(--muted)}
.nights{display:grid;gap:6px}
.night{display:flex;gap:12px;align-items:center;font-size:14px;border-bottom:1px solid var(--line);padding:6px 0}
.night .d{min-width:92px;color:var(--muted);font-variant-numeric:tabular-nums}
/* Create */
.ed{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);gap:18px;align-items:start}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;display:grid;gap:14px}
.card h3{margin:0;font-size:15px;font-weight:650;display:flex;align-items:center;gap:8px}
.card h3 .mdi{color:var(--muted);font-size:19px}
.card h3 .sp{flex:1}
.colors{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
.cl{position:relative;width:48px;height:48px;border-radius:13px;border:2px solid #ffffff22;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;color:#0009;cursor:pointer;padding:0}
.cl.sel{outline:3px solid var(--accent);outline-offset:2px}
.add{height:48px;border:1px dashed var(--line);background:none;color:var(--muted);border-radius:13px;padding:0 12px;font-size:14px;cursor:pointer;display:flex;align-items:center;gap:6px}
.add:hover{color:var(--text);border-color:var(--muted)}
.add:disabled{opacity:.4;cursor:default}
.selpanel{border:1px solid var(--line);border-radius:12px;padding:12px;display:grid;gap:10px;background:var(--panel)}
.selrow{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.selrow input[type=text]{width:96px;background:var(--bg);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:6px 8px;font:inherit;font-family:ui-monospace,monospace}
.picker{position:relative;width:40px;height:34px;border-radius:9px;border:1px solid var(--line);overflow:hidden}
.picker input{position:absolute;inset:-8px;width:60px;height:52px;border:0;padding:0;cursor:pointer}
.dots{display:flex;flex-wrap:wrap;gap:7px}
.dot{width:30px;height:30px;border-radius:50%;border:2px solid #ffffff22;cursor:pointer;padding:0}
.dot.k{border-radius:9px;font-size:10px;font-weight:700;color:#0009;border-color:#0002}
.pal{display:flex;align-items:center;gap:8px;border:1px solid var(--line);background:var(--panel);border-radius:10px;padding:5px 10px 5px 6px;cursor:pointer;font-size:13px;flex:none}
.pal .bar{display:flex;width:44px;height:16px;border-radius:5px;overflow:hidden}.pal .bar span{flex:1}
.prev{background:#06080b;border:1px solid #1b222c;border-radius:12px;padding:12px}
.prev canvas{height:24px}
.row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.row .grow{flex:1}
.switch{display:flex;align-items:center;gap:8px;cursor:pointer;font-size:14px;user-select:none}
.switch input{width:38px;height:22px;appearance:none;-webkit-appearance:none;background:var(--line);border-radius:999px;position:relative;cursor:pointer;margin:0;transition:background .15s}
.switch input::after{content:"";position:absolute;top:3px;left:3px;width:16px;height:16px;border-radius:50%;background:#fff;transition:left .15s}
.switch input:checked{background:var(--accent)}.switch input:checked::after{left:19px}
.namein{flex:1;min-width:140px;background:var(--bg);border:1px solid var(--line);color:var(--text);border-radius:10px;padding:8px 10px;font:inherit}
.muted{color:var(--muted);font-size:13px;margin:0}
.stick{position:sticky;top:12px}
/* Settings */
.zones{display:grid;grid-template-columns:repeat(20,1fr);gap:4px}
.z{aspect-ratio:1;border-radius:6px;border:1px solid var(--line);background:var(--panel);font-size:10px;color:var(--muted);cursor:pointer;padding:0;display:flex;align-items:flex-end;justify-content:center;position:relative;overflow:hidden}
.z i{position:absolute;inset:3px 3px 13px;border-radius:4px}
.z.dark{background:repeating-linear-gradient(45deg,#000,#000 4px,#1a1a1a 4px,#1a1a1a 8px);color:#bbb}
.z.dark i{opacity:0}
.sets{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px;align-items:start}
/* Schedules */
.nextup .big{font-size:20px;font-weight:650;margin:0}
.scheds{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
.sched.off{opacity:.6}
.tag{font-size:12px;font-weight:600;color:var(--muted);border:1px solid var(--line);border-radius:999px;padding:2px 8px}
.steps{display:grid;gap:6px}
.step{display:flex;align-items:center;gap:10px;border:1px solid var(--line);background:var(--panel);border-radius:10px;padding:6px 6px 6px 10px;font-size:14px}
.step .when{min-width:96px;font-weight:600;font-variant-numeric:tabular-nums}.step .when small{display:block;font-weight:400;color:var(--muted);font-size:12px}
.step .what{display:flex;align-items:center;gap:6px}.step .what .mdi{color:var(--muted)}
.step .grow,.estep .grow{flex:1}
.btn.ghost{background:none;border-color:transparent}.btn.ghost:hover{border-color:var(--line)}
.editor{max-width:860px}
.fld{display:grid;gap:8px}.fld>span:first-child{font-size:13px;color:var(--muted);font-weight:600}
.inp{background:var(--bg);border:1px solid var(--line);color:var(--text);border-radius:9px;padding:7px 9px;font:inherit;min-width:0}
.inp.num{width:78px}
select.inp{max-width:100%}
.esteps{display:grid;gap:8px}
.estep select.grow{flex:1;min-width:160px}
.estep{display:flex;flex-wrap:wrap;align-items:center;gap:8px;border:1px solid var(--line);background:var(--panel);border-radius:12px;padding:8px}
.row.tight{gap:4px;flex-wrap:nowrap}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--panel);border:1px solid var(--line);padding:10px 16px;border-radius:12px;opacity:0;transition:opacity .2s;pointer-events:none;max-width:calc(100% - 32px);box-shadow:0 8px 24px #0006;z-index:9}
.toast.show{opacity:1}
@media (max-width:860px){.ed{grid-template-columns:1fr}.stick{position:static}.scheds{grid-template-columns:1fr}}
@media (max-width:640px){header{position:static}.top{flex-wrap:wrap;row-gap:4px}.now{flex-basis:100%;text-align:left}.controls{grid-template-columns:1fr 1fr}.controls .slider:last-child{grid-column:1/-1}nav.views a span{display:none}nav.views{justify-content:space-around}.zones{grid-template-columns:repeat(10,1fr)}}
@media (max-width:520px){.wrap{padding:0 14px}.grid{grid-template-columns:repeat(2,1fr);gap:10px}}
</style></head><body>
<header><div class="wrap">
  <div class="top"><div class="brand"><h1>Eave lights</h1><a class="badge" id="badge" hidden></a></div><div class="now" id="now">Loading…</div></div>
  <div class="house"><canvas id="strip" aria-label="Live view of the lights"></canvas></div>
  <div class="controls">
    <button class="btn" id="white" title="Plain white at the warmth and brightness here"><i class="mdi mdi-white-balance-sunny"></i>White</button>
    <button class="btn" id="power" title="Turn the lights off"><i class="mdi mdi-power"></i><span>Off</span></button>
    <div class="slider"><label for="kelvin">Warmth <b id="kv">2700 K</b></label><input id="kelvin" class="kel" type="range" min="2200" max="6500" step="100" value="2700"></div>
    <div class="slider"><label for="bright">Brightness <b id="bv">80%</b></label><input id="bright" class="bri" type="range" min="1" max="100" step="1" value="80"></div>
    <div class="slider"><label for="speed">Speed <b id="spv">—</b></label><input id="speed" class="spd" type="range" min="0" max="1000" step="1" value="500" disabled title="Speed of the look that's on"></div>
  </div>
  <nav class="views" aria-label="Pages">
    <a href="#home" data-view="home"><i class="mdi mdi-home-outline"></i><span>Home</span></a>
    <a href="#looks" data-view="looks"><i class="mdi mdi-view-grid-outline"></i><span>Looks</span></a>
    <a href="#holidays" data-view="holidays"><i class="mdi mdi-calendar-star"></i><span>Holidays</span></a>
    <a href="#create" data-view="create"><i class="mdi mdi-tune-variant"></i><span>Create</span></a>
    <a href="#schedules" data-view="schedules"><i class="mdi mdi-calendar-clock"></i><span>Schedules</span></a>
    <a href="#settings" data-view="settings"><i class="mdi mdi-cog-outline"></i><span>Settings</span></a>
  </nav>
</div><div class="holline"></div></header>
<main class="wrap">
  <section class="view" id="v-home"></section>
  <section class="view" id="v-holidays" hidden></section>
  <section class="view" id="v-looks" hidden><div class="chips scroll" id="groups" role="tablist"></div><p class="tonight" id="tonight"></p><div class="grid" id="grid"></div><p class="hint" id="hint"></p></section>
  <section class="view" id="v-create" hidden></section>
  <section class="view" id="v-schedules" hidden></section>
  <section class="view" id="v-settings" hidden></section>
</main>
<div class="toast" id="toast" role="status"></div>
<script>
const ICON={meteor:"mdi-meteor",twinkle:"mdi-shimmer",chase:"mdi-arrow-right-bold",fade:"mdi-gradient-horizontal",show:"mdi-firework",flame:"mdi-fire",flicker:"mdi-candle",rainbow:"mdi-looks",breathe:"mdi-heart-pulse",static:"mdi-palette",pattern:"mdi-palette",wipe:"mdi-format-paint",scanner:"mdi-arrow-left-right",glitter:"mdi-creation-outline",ripple:"mdi-water-outline",marquee:"mdi-string-lights",wave:"mdi-waves",cycle:"mdi-palette-swatch-variant",shuffle:"mdi-shuffle-variant",fireworks:"mdi-firework",countdown:"mdi-timer-outline"};
const HICON={"Christmas":"mdi-pine-tree","New Year":"mdi-party-popper","Valentine's":"mdi-heart","St. Patrick's":"mdi-clover","Easter":"mdi-egg-easter","Fourth of July":"mdi-flag","4th of July":"mdi-flag","Independence Day":"mdi-flag","Halloween":"mdi-halloween","Thanksgiving":"mdi-turkey","Hanukkah":"mdi-candelabra","Mardi Gras":"mdi-drama-masks","Fall":"mdi-leaf-maple","Memorial Day":"mdi-flag-outline","Labor Day":"mdi-hammer-wrench","Mother's Day":"mdi-flower","Father's Day":"mdi-tie","Cinco de Mayo":"mdi-guitar-acoustic"};
const SPEEDS=[["Crawl",0.1],["Slow",0.35],["Easy",0.65],["Normal",1],["Brisk",1.6],["Fast",2.5],["Very fast",4],["Turbo",7],["Max",10]];
const PALETTES=[["Christmas",["#ff0000","#00c040"]],["Old-fashioned",["#ff0000","#00c040","#0040ff","#ff8000","#ffc000"]],["Candy cane",["#ff0000","white"]],["Icy",["#a0d8ff","white","#4080ff"]],["Winter",["#0040ff","#a0d8ff","white"]],
  ["New Year",["#ffc000","white","#c0c0ff"]],["Valentine's",["#ff0040","#ff60a0","white"]],["St. Patrick's",["#00c040","#80ff40","#ffc000"]],["Easter",["#ffb0d0","#b0e0ff","#fff0a0","#c0ffc0"]],["Fourth of July",["#ff0000","white","#0030ff"]],
  ["Halloween",["#ff6000","#8000ff","#40ff00"]],["Fall",["#ff6a00","#c03000","#ffb000"]],["Hanukkah",["#0040ff","white"]],["Mardi Gras",["#8000ff","#00c040","#ffc000"]],
  ["Ocean",["#0030ff","#00a0ff","#00ffd0"]],["Sunset",["#ff2000","#ff6000","#ff00a0","#8000ff"]],["Forest",["#00c040","#008020","#80ff40"]],["Rainbow",["#ff0000","#ff8000","#ffe000","#00c040","#00a0ff","#0030ff","#8000ff"]],
  ["Warm whites",[2200,2700,3500]],["Cool whites",[4000,5000,6500]]];
const QUICK=["#ff0000","#ff4000","#ff8000","#ffb000","#ffe000","#a0ff00","#00c040","#00ffa0","#00e0ff","#00a0ff","#0040ff","#4000ff","#8000ff","#d000ff","#ff00c0","#ff4f8a","#ffb0d0","white"];
const KELVINS=[2200,2700,3000,4000,5000,6500];
let data=null,view=null,group=null,current="",curCmd=null,whiteOn=false,lightsOff=false,version=null,dragging=null,lastFrame=null;
const $=id=>document.getElementById(id);
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function icon(name){return el("i","mdi "+name)}
function btn(label,ic,cls,fn){const b=el("button","btn"+(cls?" "+cls:""));if(ic)b.append(icon(ic));if(label)b.append(label);if(fn)b.onclick=fn;return b}
function toast(t){const e=$("toast");e.textContent=t;e.classList.add("show");clearTimeout(toast.t);toast.t=setTimeout(()=>e.classList.remove("show"),2600)}
async function post(path,body){const r=await fetch(path,{method:"POST",headers:body?{"Content-Type":"application/json"}:{},body:body?JSON.stringify(body):undefined});let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.message||("HTTP "+r.status));return j}
async function act(path,body,quiet){try{const j=await post(path,body);if(!quiet)toast(j.message||"Done");return j}catch(e){toast(e.message||"Couldn't reach the engine");return null}}
// ---- colors
function kHex(k){const t=Math.max(1000,Math.min(40000,k))/100;const r=t<=66?255:329.7*Math.pow(t-60,-0.1332),g=t<=66?99.47*Math.log(t)-161.12:288.12*Math.pow(t-60,-0.0755),b=t>=66?255:(t<=19?0:138.52*Math.log(t-10)-305.04);
  return "#"+[r,g,b].map(v=>Math.max(0,Math.min(255,v|0)).toString(16).padStart(2,"0")).join("")}
function norm(c){return Array.isArray(c)?"#"+c.map(v=>Math.max(0,Math.min(255,+v|0)).toString(16).padStart(2,"0")).join(""):c}
function hexOf(c){return c==="white"?"#fff4e6":typeof c==="number"?kHex(c):c}
function rgb(h){return [1,3,5].map(i=>parseInt(h.slice(i,i+2),16))}
function hexRgb(a){return "#"+a.map(v=>Math.max(0,Math.min(255,Math.round(v))).toString(16).padStart(2,"0")).join("")}
function val(h){return Math.max(...rgb(h))/255}
function withVal(h,v){const a=rgb(h),m=Math.max(...a)||255;const f=v*255/m;return hexRgb(a.map(x=>(Math.max(...a)?x:255)*f))}
function mixHex(a,b,f){const x=rgb(a),y=rgb(b);return hexRgb(x.map((v,i)=>v+(y[i]-v)*f))}
function colorName(c){return c==="white"?"Soft white":typeof c==="number"?c+" K white":c.toUpperCase()}
function dark(c){const h=hexOf(c),a=rgb(h);return (a[0]*299+a[1]*587+a[2]*114)/1000<140}
// ---- routing (separate pages)
const VIEWS=["home","looks","holidays","create","schedules","settings"];
function route(){const h=decodeURIComponent(location.hash.slice(1));let [v,...rest]=h.split("/");
  if(v==="mine"){v="looks";rest=["My looks"]}
  view=VIEWS.includes(v)?v:"home";if(view==="looks"&&rest.length)group=rest.join("/");
  document.querySelectorAll("nav.views a").forEach(a=>a.setAttribute("aria-current",a.dataset.view===view?"page":"false"));
  VIEWS.forEach(n=>$("v-"+n).hidden=n!==view);
  if(!data)return;
  theme();
  if(view==="home")renderHome();else if(view==="holidays")renderHolidays(rest.join("/"));else if(view==="looks")renderLooks();else if(view==="create")renderCreate();else if(view==="schedules")renderSchedules(rest);else renderSettings()}
window.addEventListener("hashchange",route);
// ---- Looks
function groupNames(){return ["Favorites"].concat(data.groups.map(g=>g.name))}
function allLooks(){return data.groups.flatMap(g=>g.looks)}
function mainColor(l){const sw=l.swatch||[];return sw.find(c=>!/^#?f[0-9a-f]{5}$|white/i.test(c))||sw[0]||"var(--accent)"}
function tile(l,opts){
  opts=opts||{};const stars=new Set(data.stars||[]);
  const b=el("div","look"+(l.name===current?" on":""));b.setAttribute("role","button");b.tabIndex=0;b.setAttribute("aria-label",l.name);
  const ic=el("i","gl mdi "+((l.icon||"").startsWith("mdi:")?"mdi-"+l.icon.slice(4):(ICON[l.effect]||"mdi-palette")));
  const c=mainColor(l);ic.style.color=c;ic.style.setProperty("--glow",c.startsWith("var")?"transparent":c+"66");
  const sw0=l.swatch||[];
  if(sw0.length>1){const cols=sw0.concat(sw0),n=cols.length,st=cols.map((col,i)=>col+" "+(i*100/n).toFixed(2)+"% "+((i+1)*100/n).toFixed(2)+"%");ic.classList.add("multi");ic.style.backgroundImage="linear-gradient(120deg,"+st.join(",")+")"}
  const sw=el("span","sw");sw0.forEach(col=>{const s=el("span");s.style.background=col;sw.append(s)});
  b.append(ic,el("span","nm",l.name),sw);
  const on=stars.has(l.id),st=el("button","corner l star"+(on?" on":""));st.title=on?"Remove from favorites":"Add to favorites";st.setAttribute("aria-label",st.title+": "+l.name);
  st.append(icon(on?"mdi-star":"mdi-star-outline"));st.onclick=e=>{e.stopPropagation();star(l)};b.append(st);
  const tu=el("button","corner r");tu.title=opts.mine?"Edit":"Change it";tu.setAttribute("aria-label",tu.title+": "+l.name);tu.append(icon("mdi-tune-variant"));
  tu.onclick=e=>{e.stopPropagation();editLook(l)};b.append(tu);
  if(l.name===current){b.append(el("span","live","ON"))}
  b.onclick=()=>start(l);b.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();start(l)}};return b}
function renderLooks(){
  const ns=groupNames();if(!ns.includes(group)){let saved=null;try{saved=localStorage.getItem("fx-group")}catch(e){}group=ns.includes(saved)?saved:"Favorites"}
  $("groups").replaceChildren(...ns.map(n=>{const b=el("button","chip",n);b.setAttribute("role","tab");b.setAttribute("aria-pressed",n===group);
    b.onclick=()=>{group=n;try{localStorage.setItem("fx-group",n)}catch(e){}history.replaceState(null,"","#looks/"+encodeURIComponent(n));renderLooks()};return b}));
  const all=allLooks(),list=group==="Favorites"?data.favorites.map(id=>all.find(l=>l.id===id)).filter(Boolean):(data.groups.find(g=>g.name===group)||{looks:[]}).looks;
  const mine=group==="My looks";
  $("grid").replaceChildren(...list.map(l=>{const t=tile(l,{mine});if(mine){t.classList.add("foot");const d=el("button","corner");d.style.cssText="top:auto;bottom:10px;right:4px";d.title="Delete";d.setAttribute("aria-label","Delete "+l.name);d.append(icon("mdi-delete-outline"));
    d.onclick=async ev=>{ev.stopPropagation();if(!confirm("Delete "+l.name+"?"))return;if(await act("mylooks/"+encodeURIComponent(l.id)+"/delete")){await loadLooks();renderLooks()}};t.append(d)}return t}));
  if(mine&&!list.length){const em=el("div","empty");em.style.gridColumn="1/-1";em.append(el("p",null,"Nothing saved yet."),el("p","muted","Make something on Create, give it a name and press Save to My looks."));$("grid").append(em)}
  const t=$("tonight");t.replaceChildren();
  if(data.tonight){t.append(icon("mdi-calendar-star"),data.tonight.holiday+" look tonight: "+data.tonight.look);
    if(current!==data.tonight.look)t.append(btn("Back to tonight's look","mdi-calendar-refresh","small",()=>act("tonight")))}
  const hint=$("hint");hint.replaceChildren(group==="Favorites"?"Favorites are the looks you star, then the ones picked most. ":group==="My looks"?"Looks you saved from Create. They work everywhere: here, holidays, schedules and Home Assistant. ":"",
    "Change the speed of whatever's on with the Speed slider up top; the sliders icon on a look opens it in Create.");
  if(group==="My looks"){hint.append(" ");const a=el("a","lnk","New look");a.href="#create";a.onclick=()=>{ed=blank();sel=0;saveEd()};hint.append(a)}
}
async function start(l){if(l.confirm&&!confirm(l.confirm))return;toast("Starting "+l.name+"…");await act("looks/"+encodeURIComponent(l.id))}
async function star(l){const j=await act("stars/"+encodeURIComponent(l.id));if(j){await loadLooks();route()}}
// ---- Create
let ed=null,sel=0,liveTimer=null;
function info(id){return (data.effects||[]).find(e=>e.id===id)||{id,name:id,colors:true}}
function limits(){return data.limits||{colors:12,speed:10,block:20}}
function blank(){return {effect:"chase",colors:["#ff0000","white"],speed:1,block:3,blend:null,brightness:data.settings.brightness||80,name:"",base:""}}
function saveEd(){try{localStorage.setItem("fx-editor",JSON.stringify(ed))}catch(e){}}
function loadEd(){if(ed)return;try{ed=JSON.parse(localStorage.getItem("fx-editor"))}catch(e){}if(!ed||!ed.effect||!Array.isArray(ed.colors))ed=blank()}
function fromCmd(c,base){return {effect:c.effect==="pattern"?"static":c.effect,colors:(c.colors||[]).map(norm).slice(0,limits().colors),speed:Math.abs(+(c.speed??1))||1,reverse:+(c.speed??1)<0,
  block:c.block??3,blend:c.blend??null,brightness:c.brightness??data.settings.brightness??80,name:"",base:base||c.name||""}}
function editLook(l){ed=fromCmd(l,l.name);if(l.id&&String(l.id).startsWith("my-"))ed.name=l.name;sel=0;saveEd();location.hash="create"}
function liveOn(){try{return localStorage.getItem("fx-live")!=="0"}catch(e){return true}}
function payload(){const e=ed,inf=info(e.effect);const p={effect:e.effect,speed:(e.reverse?-1:1)*e.speed,block:e.block,brightness:e.brightness};
  if(inf.colors)p.colors=e.colors;if(e.blend!=null)p.blend=e.blend;
  p.name=e.name||(e.base?e.base.replace(/ \(custom\)$/,"")+" (custom)":"Custom "+inf.name.toLowerCase());return p}
function changed(redraw){saveEd();if(redraw)renderCreate();else paintPreview();
  if(!liveOn())return;clearTimeout(liveTimer);liveTimer=setTimeout(()=>act("tweak",payload(),true),160)}
function spToV(s){return Math.round(1000*Math.log(s/0.05)/Math.log(10/0.05))}
function vToSp(v){const s=0.05*Math.pow(10/0.05,v/1000);return s<1?Math.round(s*100)/100:Math.round(s*10)/10}
function defBlend(eff){return eff==="chase"||eff==="glitter"?0.2:0}
function section(title,ic,extra){const c=el("div","card"),h=el("h3");h.append(icon(ic),title,el("span","sp"));if(extra)h.append(extra);c.append(h);return c}
function renderCreate(){
  loadEd();const e=ed,inf=info(e.effect),L=limits(),root=$("v-create");
  // top bar
  const bar=el("div","row");bar.style.marginBottom="16px";
  const lv=el("label","switch"),cb=el("input");cb.type="checkbox";cb.checked=liveOn();cb.onchange=()=>{try{localStorage.setItem("fx-live",cb.checked?"1":"0")}catch(x){}renderCreate();if(cb.checked)act("tweak",payload())};
  lv.append(cb,"Live: changes show on the lights as you make them");
  bar.append(lv,el("span","grow"),btn("Load what's on","mdi-download","small",()=>{if(!curCmd){toast("No movement is running right now");return}ed=fromCmd(curCmd,curCmd.name);sel=0;saveEd();renderCreate();toast("Loaded "+curCmd.name)}),
    btn("Start over","mdi-restore","small",()=>{ed=blank();sel=0;changed(true)}));
  const grid=el("div","ed"),left=el("div"),right=el("div","stick");left.style.cssText="display:grid;gap:18px";right.style.display="grid";right.style.gap="18px";
  // movement
  const mv=section("Movement","mdi-motion-play-outline"),chips=el("div","chips");
  (data.effects||[]).forEach(x=>{const b=el("button","chip");b.setAttribute("aria-pressed",x.id===e.effect);b.append(icon(ICON[x.id]||"mdi-palette"),x.name);b.onclick=()=>{e.effect=x.id;e.blend=null;changed(true)};chips.append(b)});
  mv.append(chips);
  // colors
  const cc=section("Colors","mdi-palette-outline",el("span","muted",e.colors.length+" of "+L.colors)),row=el("div","colors");
  if(sel>=e.colors.length)sel=Math.max(0,e.colors.length-1);
  e.colors.forEach((col,i)=>{const t=el("button","cl"+(i===sel?" sel":""),col==="white"?"W":typeof col==="number"?(Math.round(col/100)/10)+"K":"");
    t.style.background=hexOf(col);t.title=colorName(col);t.setAttribute("aria-label","Color "+(i+1)+": "+colorName(col));t.onclick=()=>{sel=i;renderCreate()};row.append(t)});
  const full=e.colors.length>=L.colors;
  const addC=el("button","add");addC.append(icon("mdi-plus"),"Add");addC.disabled=full;addC.onclick=()=>{e.colors.push(e.colors[sel]&&typeof e.colors[sel]==="string"&&e.colors[sel]!=="white"?e.colors[sel]:"#00a0ff");sel=e.colors.length-1;changed(true)};
  row.append(addC);cc.append(row);
  if(!inf.colors)cc.append(el("p","muted",inf.name+" makes its own colors, so these aren't used."));
  if(e.colors.length){const c=e.colors[sel],sp=el("div","selpanel"),r1=el("div","selrow");
    r1.append(el("b",null,"Color "+(sel+1)));
    if(typeof c==="string"&&c!=="white"){const pk=el("label","picker"),pi=el("input");pi.type="color";pi.value=c;pk.style.background=c;pi.oninput=()=>{e.colors[sel]=pi.value;pk.style.background=pi.value;paintPreview();row.children[sel].style.background=pi.value;changed(false)};pi.onchange=()=>renderCreate();pk.append(pi);
      const hx=el("input");hx.type="text";hx.value=c;hx.setAttribute("aria-label","Hex color");hx.onchange=()=>{const v=hx.value.trim();if(/^#?[0-9a-f]{6}$/i.test(v)){e.colors[sel]=(v[0]==="#"?v:"#"+v).toLowerCase();changed(true)}else toast("Use six hex digits, like #ff8000")};r1.append(pk,hx)}
    else r1.append(el("span","muted",colorName(c)));
    r1.append(el("span","grow"));
    const mvL=btn("","mdi-chevron-left","small",()=>{if(sel>0){[e.colors[sel-1],e.colors[sel]]=[e.colors[sel],e.colors[sel-1]];sel--;changed(true)}});mvL.title="Move left";mvL.disabled=sel===0;
    const mvR=btn("","mdi-chevron-right","small",()=>{if(sel<e.colors.length-1){[e.colors[sel+1],e.colors[sel]]=[e.colors[sel],e.colors[sel+1]];sel++;changed(true)}});mvR.title="Move right";mvR.disabled=sel===e.colors.length-1;
    const dup=btn("","mdi-content-copy","small",()=>{e.colors.splice(sel+1,0,e.colors[sel]);sel++;changed(true)});dup.title="Duplicate";dup.disabled=full;
    const del=btn("","mdi-delete-outline","small danger",()=>{e.colors.splice(sel,1);changed(true)});del.title="Remove";del.disabled=e.colors.length<2;
    r1.append(mvL,mvR,dup,del);sp.append(r1);
    if(typeof c==="string"&&c!=="white"){const vf=el("div","slider"),vl=el("label"),vb=el("b",null,Math.round(val(c)*100)+"%"),vs=el("input");vl.append("Color brightness",vb);
      vs.type="range";vs.min="5";vs.max="100";vs.value=Math.round(val(c)*100);vs.className="bri";
      vs.oninput=()=>{e.colors[sel]=withVal(c,vs.value/100);vb.textContent=vs.value+"%";row.children[sel].style.background=e.colors[sel];changed(false)};vs.onchange=()=>renderCreate();vf.append(vl,vs);sp.append(vf)}
    if(typeof c==="number"){const kf=el("div","slider"),kl=el("label"),kb=el("b",null,c+" K"),ks=el("input");kl.append("True white warmth",kb);ks.type="range";ks.min="1500";ks.max="9000";ks.step="100";ks.value=c;ks.className="kel";
      ks.oninput=()=>{e.colors[sel]=+ks.value;kb.textContent=ks.value+" K";row.children[sel].style.background=kHex(+ks.value);changed(false)};ks.onchange=()=>renderCreate();kf.append(kl,ks);sp.append(kf)}
    const qd=el("div","dots");QUICK.forEach(q=>{const d=el("button","dot");d.style.background=hexOf(q);d.title=colorName(q);d.setAttribute("aria-label","Use "+colorName(q));d.onclick=()=>{e.colors[sel]=q;changed(true)};qd.append(d)});
    KELVINS.forEach(k=>{const d=el("button","dot k",(k/1000)+"K");d.style.background=kHex(k);d.title=k+" K true white";d.onclick=()=>{e.colors[sel]=k;changed(true)};qd.append(d)});
    sp.append(el("p","muted","Swap this color for:"),qd);cc.append(sp)}
  const ops=el("div","row");
  ops.append(btn("Reverse order","mdi-swap-horizontal","small",()=>{e.colors.reverse();sel=e.colors.length-1-sel;changed(true)}),
    btn("Shuffle","mdi-shuffle-variant","small",()=>{for(let i=e.colors.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[e.colors[i],e.colors[j]]=[e.colors[j],e.colors[i]]}changed(true)}),
    btn("Add gaps","mdi-dots-horizontal","small",()=>{if(e.colors.length*2>L.colors){toast("Too many colors to add gaps");return}e.colors=e.colors.flatMap(x=>[x,"#000000"]);changed(true)}));
  cc.append(ops);
  const pals=el("div","chips");PALETTES.forEach(([n,cols])=>{const p=el("button","pal"),bar=el("span","bar");cols.forEach(x=>{const s=el("span");s.style.background=hexOf(x);bar.append(s)});p.append(bar,n);p.onclick=()=>{e.colors=cols.slice();sel=0;changed(true)};pals.append(p)});
  cc.append(el("p","muted","Palettes:"),pals);
  left.append(mv,cc);
  // motion
  const mo=section("Speed and spacing","mdi-speedometer");
  const sf=el("div","slider"),sl=el("label"),sb=el("b",null,e.speed+"×"),ss=el("input");sl.append("Speed",sb);ss.type="range";ss.min="0";ss.max="1000";ss.value=spToV(e.speed);ss.className="acc";
  ss.oninput=()=>{e.speed=vToSp(+ss.value);sb.textContent=e.speed+"×";spChips.querySelectorAll(".chip").forEach(b=>b.setAttribute("aria-pressed",+b.dataset.s===e.speed));changed(false)};
  sf.append(sl,ss);
  const spChips=el("div","chips");SPEEDS.forEach(([n,s])=>{const b=el("button","chip",n);b.dataset.s=s;b.setAttribute("aria-pressed",s===e.speed);b.onclick=()=>{e.speed=s;changed(true)};spChips.append(b)});
  const dir=el("label","switch"),dc=el("input");dc.type="checkbox";dc.checked=!!e.reverse;dc.onchange=()=>{e.reverse=dc.checked;changed(false)};dir.append(dc,"Run the other way");
  const bf=el("div","slider"),bl=el("label"),bb=el("b",null,String(e.block)),bs=el("input");bl.append("Bulbs per color",bb);bs.type="range";bs.min="1";bs.max=String(L.block);bs.value=e.block;bs.className="acc";
  bs.oninput=()=>{e.block=+bs.value;bb.textContent=e.block;changed(false)};bf.append(bl,bs);
  const blv=e.blend==null?defBlend(e.effect):e.blend;
  const gf=el("div","slider"),gl=el("label"),gb=el("b",null,blv?Math.round(blv*100)+"%":"Crisp"),gs=el("input");gl.append("Blend between colors",gb);gs.type="range";gs.min="0";gs.max="100";gs.value=Math.round(blv*100);gs.className="acc";
  gs.oninput=()=>{e.blend=+gs.value/100;gb.textContent=e.blend?gs.value+"%":"Crisp";changed(false)};gf.append(gl,gs);
  const lf=el("div","slider"),ll=el("label"),lb=el("b",null,e.brightness+"%"),ls=el("input");ll.append("Brightness",lb);ls.type="range";ls.min="1";ls.max="100";ls.value=e.brightness;ls.className="bri";
  ls.oninput=()=>{e.brightness=+ls.value;lb.textContent=e.brightness+"%";changed(false)};lf.append(ll,ls);
  mo.append(sf,spChips,dir,bf,gf,lf);
  // preview + start + save
  const pv=section("Preview","mdi-eye-outline"),pb=el("div","prev"),cv=el("canvas");cv.id="cprev";cv.setAttribute("aria-label","Preview of the colors along the eaves");pb.append(cv);
  pv.append(pb,el("p","muted",liveOn()?"Live is on: the strip at the top shows the real lights.":"Live is off: press Start to send it to the lights."));
  const go=btn("Start on the lights","mdi-play","primary",()=>act("tweak",payload()));
  const sv=el("div","row"),nm=el("input");nm.className="namein";nm.placeholder="Name it to save it";nm.value=e.name||"";nm.maxLength=40;nm.oninput=()=>{e.name=nm.value;saveEd()};
  sv.append(nm,btn("Save to My looks","mdi-bookmark-plus-outline","",async()=>{if(!nm.value.trim()){toast("Give it a name first");nm.focus();return}
    const j=await act("mylooks",{...payload(),name:nm.value.trim()});if(j){await loadLooks()}}));
  pv.append(go,sv);
  right.append(mo,pv);grid.append(left,right);root.replaceChildren(bar,grid);paintPreview();
}
function paintPreview(){
  const cv=$("cprev");if(!cv||!ed)return;const e=ed,dpr=window.devicePixelRatio||1,w=cv.clientWidth,h=cv.clientHeight;
  cv.width=w*dpr;cv.height=h*dpr;const x=cv.getContext("2d");x.scale(dpr,dpr);const n=120,step=w/n,r=Math.max(1.4,Math.min(4.5,step/2.4));
  const blend=e.blend==null?defBlend(e.effect):e.blend,cols=e.colors.map(hexOf),dk=new Set(data.settings.dark||[]);
  for(let i=0;i<n;i++){let col;
    if(e.effect==="rainbow")col="hsl("+(i*3)+",100%,55%)";else if(e.effect==="flame")col="hsl("+(5+(i*37%30))+",100%,"+(45+(i*53%20))+"%)";
    else if(!cols.length)col="#333";else{const xx=i/e.block,k=Math.floor(xx),a=cols[k%cols.length],f=blend>0?(xx-k-(1-blend))/blend:0;col=f>0?mixHex(a,cols[(k+1)%cols.length],Math.min(1,f)):a}
    if(dk.has(i)||col==="#000000")continue;
    const sc=e.brightness/100*0.75+0.25;x.globalAlpha=sc;x.shadowColor=col;x.shadowBlur=9;x.fillStyle=col;x.beginPath();x.arc(step*i+step/2,h/2,r,0,Math.PI*2);x.fill()}
}
window.addEventListener("resize",()=>{if(view==="create")paintPreview()});
// ---- holidays: shared
const lookById=id=>allLooks().find(l=>l.id===id);
function swatchOf(ids){const out=[];(ids||[]).forEach(id=>{const l=lookById(id);(l&&l.swatch||[]).forEach(c=>{if(!out.includes(c))out.push(c)})});return out.length?out:["#3a4250"]}
function hues(ids){return swatchOf(ids).filter(c=>!/^#?f[0-9a-f]{5}$|white/i.test(c))}
function stripe(cols){const s=el("span","stripe");cols.forEach(c=>{const x=el("span");x.style.background=c;s.append(x)});return s}
function fmtDate(iso){const d=new Date(iso+"T12:00");return MONTHS[d.getMonth()]+" "+d.getDate()}
function range(h){return h.start===h.end?fmtDate(h.start):fmtDate(h.start)+" – "+fmtDate(h.end)}
function whenText(h){if(h.active){const d=Math.round((new Date(h.end+"T12:00")-new Date(new Date().toDateString()+" 12:00"))/864e5);return d<=0?"Now · last night":"Now · "+(d+1)+" nights left"}return h.days===1?"Tomorrow":"In "+h.days+" days"}
function activeHoliday(){return (data.holidays||[]).find(h=>h.active)}
function theme(){const h=data&&activeHoliday(),root=document.documentElement,bd=$("badge");
  if(!h){root.style.removeProperty("--holgrad");bd.hidden=true;return}
  const c=hues(h.looks);const cols=(c.length?c:swatchOf(h.looks)).slice(0,4);
  root.style.setProperty("--holgrad","linear-gradient(90deg,"+(cols.length>1?cols.join(","):cols[0]+","+cols[0])+")");
  bd.hidden=false;bd.href="#holidays/"+encodeURIComponent(h.name);bd.replaceChildren(icon(HICON[h.name]||"mdi-calendar-star"),h.name)}
function hcard(h){const a=el("a","hcard"+(h.active?" now":""));a.href="#holidays/"+encodeURIComponent(h.name);const c=hues(h.looks);a.style.setProperty("--hc1",c[0]||"var(--accent)");
  const n=el("span","hn");const ic=icon(HICON[h.name]||"mdi-calendar-star");ic.style.color=c[0]||"var(--muted)";n.append(ic,h.name);
  a.append(el("span","when",whenText(h)),n,el("span","hd",range(h)+" · "+h.looks.length+" look"+(h.looks.length===1?"":"s")+(h.edited?" · your picks":"")),stripe(swatchOf(h.looks)));return a}
function mini(l,sub,fn){const b=el("button","mini");const ic=el("i","gl mdi "+((l.icon||"").startsWith("mdi:")?"mdi-"+l.icon.slice(4):(ICON[l.effect]||"mdi-palette")));ic.style.color=mainColor(l);
  const tx=el("span","tx");tx.append(el("b",null,l.name),el("span",null,sub||""));const bar=el("span","bar");(l.swatch||[]).forEach(c=>{const x=el("span");x.style.background=c;bar.append(x)});
  b.append(ic,tx,bar);b.onclick=fn||(()=>start(l));return b}
// ---- Home
function renderHome(){
  const root=$("v-home"),g=el("div","home"),H=data.holidays||[],act0=activeHoliday();
  // now playing
  const nw=section("On now","mdi-play-circle-outline");const nm=el("p","nowname",current||"…");const facts=el("div","facts");
  if(curCmd){facts.append(el("span","fact",info(curCmd.effect).name));facts.append(el("span","fact","Speed "+Math.abs(+(curCmd.speed??1))+"×"));}
  facts.append(el("span","fact","Brightness "+$("bright").value+"%"));
  const qs=el("div","chips");if(curCmd){[["Slower",0.6],["Normal",null],["Faster",1.6]].forEach(([n,f])=>{const b=el("button","chip");b.append(icon(f==null?"mdi-speedometer-medium":f<1?"mdi-speedometer-slow":"mdi-speedometer"),n);
    b.onclick=async()=>{const cur=Math.abs(+(curCmd.speed??1))||1;const v=f==null?1:Math.max(0.05,Math.min(10,Math.round(cur*f*100)/100));await act("speed?value="+v)};qs.append(b)})}
  const nb=el("div","row");if(curCmd)nb.append(btn("Change it","mdi-tune-variant","small",()=>{ed=fromCmd(curCmd,curCmd.name);sel=0;saveEd();location.hash="create"}));
  nb.append(btn(lightsOff?"Turn on":"Turn off","mdi-power","small",()=>lightsOff?act("resume"):act("looks/off")));
  nw.append(nm,facts);if(curCmd)nw.append(qs);nw.append(nb);
  // tonight
  const tn=section(act0?act0.name+" tonight":"Tonight",act0?(HICON[act0.name]||"mdi-calendar-star"):"mdi-weather-night");
  if(act0&&data.tonight){const l=lookById(data.tonight.id);tn.append(el("p","muted",whenText(act0)+" · "+range(act0)));if(l)tn.append(mini(l,current===l.name?"On now":"Tonight's pick · tap to start"));
    const r=el("div","row");if(l&&current!==l.name)r.append(btn("Back to tonight's look","mdi-calendar-refresh","small primary",()=>act("tonight")));const a=el("a","lnk");a.href="#holidays/"+encodeURIComponent(act0.name);a.append("All "+act0.name+" looks",icon("mdi-chevron-right"));r.append(el("span","grow"),a);tn.append(r)}
  else{const nx=H.filter(h=>!h.active).sort((a,b)=>a.days-b.days)[0];tn.append(el("p","muted",nx?"No holiday tonight. Next up: "+nx.name+", "+whenText(nx).toLowerCase()+".":"No holiday tonight."))}
  // schedule
  const S=data.schedules;if(S){const nl=el("p",null,S.skip_today?"Skipping today. "+S.next:S.next);nl.style.cssText="margin:0;font-weight:600";
    const r=el("div","row");if(S.sun)r.append(el("span","muted","Sunset "+S.sun.sunset+" · sunrise "+S.sun.sunrise));const a=el("a","lnk");a.href="#schedules";a.append("Schedules",icon("mdi-chevron-right"));r.append(el("span","grow"),a);tn.append(el("hr"),nl,r);tn.lastChild.previousSibling.previousSibling.style.cssText="border:0;border-top:1px solid var(--line);width:100%;margin:2px 0"}
  // favorites
  const fv=section("Favorites","mdi-star-outline");fv.classList.add("wide");const gr=el("div","grid");data.favorites.map(lookById).filter(Boolean).forEach(l=>gr.append(tile(l)));fv.append(gr);
  // coming up
  const up=section("Coming up","mdi-calendar-month-outline");up.classList.add("wide");const hc=el("div","hcards");
  H.slice().sort((a,b)=>(a.active?-1:a.days)-(b.active?-1:b.days)).slice(0,4).forEach(h=>hc.append(hcard(h)));
  const al=el("a","lnk");al.href="#holidays";al.append("Every holiday",icon("mdi-chevron-right"));up.querySelector("h3").append(al);up.append(hc);
  g.append(nw,tn,fv,up);root.replaceChildren(g)}
// ---- Holidays
let adding=false;
function renderHolidays(name){
  const root=$("v-holidays"),H=data.holidays||[];
  if(name){const h=H.find(x=>x.name===name);if(h)return renderHoliday(h)}
  adding=false;
  const head=el("div","row");head.style.marginBottom="16px";head.append(el("p","muted","Each holiday has its own looks. On its nights, sunset starts one of them, taking turns and leaning toward the ones you star and pick most. Open one to choose its looks."));
  const hc=el("div","hcards");H.slice().sort((a,b)=>(a.active?-1:a.days)-(b.active?-1:b.days)).forEach(h=>hc.append(hcard(h)));
  if(!H.length)hc.append(el("div","empty","No holidays in looks.yaml's calendar."));
  root.replaceChildren(head,hc)}
function renderHoliday(h){
  const root=$("v-holidays"),c=hues(h.looks),inRot=new Set(h.looks);
  const back=el("a","crumb");back.href="#holidays";back.append(icon("mdi-chevron-left"),"Holidays");
  const hero=el("div","hhero");hero.style.setProperty("--hh1",(c[0]||"#7aa7ff")+"40");
  const t=el("h2");const ic=icon(HICON[h.name]||"mdi-calendar-star");ic.style.color=c[0]||"var(--muted)";t.append(ic,h.name);
  hero.append(el("span","when",whenText(h)),t,el("p","muted",range(h)+(h.start.slice(5)!==h.end.slice(5)?" · every year":"")+" · "+h.looks.length+" looks in the rotation"),stripe(swatchOf(h.looks)));
  const hr=el("div","row");
  if(h.active&&data.tonight){const l=lookById(data.tonight.id);if(l){hr.append(el("span",null,"Tonight: "),el("b",null,l.name));if(current!==l.name)hr.append(btn("Start it","mdi-play","small primary",()=>act("tonight")))}}
  hr.append(el("span","grow"),btn("Surprise me","mdi-dice-5-outline","small",()=>{const ids=h.looks.filter(x=>!lookById(x)||lookById(x).name!==current);const l=lookById(ids[Math.floor(Math.random()*ids.length)]);if(l)start(l)}));
  hero.append(hr);
  // rotation
  const rot=section("The rotation","mdi-sync",h.edited?btn("Back to the usual looks","mdi-restore","small",async()=>{if(await act("holiday/looks?name="+encodeURIComponent(h.name),{reset:true})){await loadLooks();route()}}):null);
  rot.append(el("p","muted","Tap a look to start it."+(h.active?" Use the calendar icon to make it tonight's look.":"")+" The × takes it out of the rotation."));
  const gr=el("div","grid");
  const save=async ids=>{if(await act("holiday/looks?name="+encodeURIComponent(h.name),{looks:ids})){await loadLooks();route()}};
  h.looks.map(lookById).filter(Boolean).forEach(l=>{const tl=tile(l);tl.classList.add("foot");
    const x=el("button","corner");x.style.cssText="top:auto;bottom:10px;right:4px";x.title="Take out of the rotation";x.setAttribute("aria-label","Take "+l.name+" out of the rotation");x.append(icon("mdi-close"));
    x.onclick=e=>{e.stopPropagation();if(h.looks.length<2){toast("Keep at least one look");return}save(h.looks.filter(i=>i!==l.id))};tl.append(x);
    if(h.active){const tn=el("button","corner");tn.style.cssText="top:auto;bottom:10px;left:4px";const on=data.tonight&&data.tonight.id===l.id;tn.title=on?"Tonight's look":"Make this tonight's look";tn.setAttribute("aria-label",tn.title+": "+l.name);tn.append(icon(on?"mdi-calendar-check":"mdi-calendar-plus"));if(on){tn.style.opacity=1;tn.style.color="var(--accent)"}
      tn.onclick=async e=>{e.stopPropagation();if(await act("holiday/tonight?look="+encodeURIComponent(l.id))){await loadLooks();route()}};tl.append(tn)}
    gr.append(tl)});
  rot.append(gr);
  const ad=btn(adding?"Done adding":"Add looks","mdi-plus","small"+(adding?" primary":""),()=>{adding=!adding;renderHoliday(h)});const ar=el("div","row");ar.append(ad);rot.append(ar);
  if(adding){const box=el("div","addlooks");data.groups.forEach(g=>{const looks=g.looks.filter(l=>l.id!=="off");if(!looks.length)return;const gp=el("div","grp"),ch=el("div","chips");gp.append(el("b",null,g.name));
      looks.forEach(l=>{const b=el("button","chip");b.setAttribute("aria-pressed",inRot.has(l.id));const sw=el("span","bar");sw.style.cssText="display:flex;width:22px;height:10px;border-radius:3px;overflow:hidden";(l.swatch||[]).forEach(cc=>{const x=el("span");x.style.cssText="flex:1;background:"+cc;sw.append(x)});b.append(sw,l.name);
        b.onclick=()=>{if(inRot.has(l.id)){if(h.looks.length<2){toast("Keep at least one look");return}save(h.looks.filter(i=>i!==l.id))}else save(h.looks.concat(l.id))};ch.append(b)});gp.append(ch);box.append(gp)});rot.append(box)}
  // history + schedule
  const side=el("div","home");side.style.marginTop="18px";
  const hs=section("Recent nights","mdi-history");const ns=el("div","nights");
  const past=(data.nights||[]).filter(([d])=>d>=h.start&&d<=h.end).sort().reverse();
  past.forEach(([d,id])=>{const l=lookById(id);const r=el("div","night");r.append(el("span","d",fmtDate(d)),el("span",l?null:"muted",l?l.name:id.replace(/_/g," ")+" (removed)"));ns.append(r)});
  if(!past.length)ns.append(el("p","muted",h.active?"Nothing yet this year.":"Shows here during "+h.name+"."));hs.append(ns);
  const sc=section("On a schedule","mdi-calendar-clock");const own=(data.schedules&&data.schedules.list||[]).filter(s=>s.dates&&s.dates.from<=h.end.slice(5)&&s.dates.to>=h.start.slice(5));
  sc.append(el("p","muted","Every night's sunset already starts a "+h.name+" look. Add a schedule for these dates to change times, like on later or a special look at a set time."));
  own.forEach(s=>{const r=el("div","step");r.append(el("span","when",runsOn(s)),el("span","what",s.name),el("span","grow"));const e2=btn("Edit","mdi-pencil-outline","small ghost",()=>{sed=JSON.parse(JSON.stringify(s));location.hash="schedules/edit/"+s.id});r.append(e2);sc.append(r)});
  sc.append(btn("New "+h.name+" schedule","mdi-plus","small",()=>{sed={name:h.name,enabled:true,days:[],dates:{from:h.start.slice(5),to:h.end.slice(5)},steps:[{sun:"sunset",offset:0,do:"tonight"},{at:"23:30",do:"off"}]};location.hash="schedules/edit/new"}));
  side.append(hs,sc);
  root.replaceChildren(back,hero,rot,side)}
// ---- Schedules
const DAYS=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"],MONTHS=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
const DOS=[["look","A look"],["tonight","Tonight's holiday look (or the last look)"],["resume","The last look"],["white","White"],["off","Off"]];
let sed=null;
function mdLabel(md){const [m,d]=md.split("-").map(Number);return MONTHS[m-1]+" "+d}
function runsOn(s){if(s.dates)return s.dates.from===s.dates.to?mdLabel(s.dates.from):mdLabel(s.dates.from)+" – "+mdLabel(s.dates.to);
  if(s.days&&s.days.length&&s.days.length<7){const d=s.days.slice().sort();if(d.join()==="0,1,2,3,4")return "Weekdays";if(d.join()==="5,6")return "Weekends";return d.map(i=>DAYS[i]).join(", ")}return "Every day"}
function newSched(){return {name:"",enabled:true,days:[],dates:null,steps:[{sun:"sunset",offset:0,do:"tonight"},{at:"23:00",do:"off"}]}}
function schedSwitch(label,on,fn){const l=el("label","switch"),i=el("input");i.type="checkbox";i.checked=on;i.onchange=()=>fn(i.checked,i);l.append(i,label);return l}
function renderSchedules(rest){
  const root=$("v-schedules"),S=data.schedules;
  if(!S){root.replaceChildren(el("div","empty","Schedules aren't available from this engine."));return}
  if(rest&&rest[0]==="edit"){return renderSchedEditor(rest[1])}
  sed=null;
  const top=el("div","card nextup");const h=el("h3");h.append(icon("mdi-calendar-arrow-right"),"Up next",el("span","sp"));
  h.append(schedSwitch("Skip today",S.skip_today,async(on,i)=>{if(!await act("schedules/skip?on="+(on?1:0)))i.checked=!on;else{await loadLooks();renderSchedules()}}));
  top.append(h,el("p","big",S.skip_today?"Skipping today. "+S.next:S.next));
  if(S.sun)top.append(el("p","muted","Today: sunset "+S.sun.sunset+" · sunrise "+S.sun.sunrise));
  else top.append(el("p","muted","Sunrise and sunset need the house's location (FX_LATITUDE and FX_LONGITUDE). Clock times work."));
  const head=el("div","row");head.style.margin="18px 0 12px";
  head.append(el("p","muted","Each schedule runs its steps on its days. A schedule for certain dates takes over from the everyday one between its first and last step, so holidays only need the evening they change."),el("span","grow"),
    btn("New schedule","mdi-plus","primary small",()=>{sed=newSched();location.hash="schedules/edit/new"}));
  const list=el("div","scheds");
  if(!S.list.length){const em=el("div","empty");em.append(el("p",null,"No schedules yet."),el("p","muted","Make one like “Every night: tonight's look at sunset, off at 11 PM”."));list.append(em)}
  S.list.forEach(s=>{const c=el("div","card sched"+(s.enabled?"":" off"));const hh=el("h3");hh.append(icon(s.dates?"mdi-calendar-star":"mdi-calendar-clock"),s.name,el("span","tag",runsOn(s)),el("span","sp"));
    hh.append(schedSwitch("",s.enabled,async(on,i)=>{if(!await act("schedules/"+encodeURIComponent(s.id)+"/enable?on="+(on?1:0)))i.checked=!on;else{await loadLooks();renderSchedules()}}));
    const steps=el("div","steps");s.steps.forEach((st,i)=>{const r=el("div","step"),w=el("span","when",st.when);if(st.today&&st.sun)w.append(el("small",null,"today "+st.today));
      const t=el("span","what");t.append(icon(st.do==="off"?"mdi-power":st.do==="white"?"mdi-lightbulb-outline":st.do==="look"?"mdi-palette":"mdi-restore"),st.label);
      const tr=btn("","mdi-play","small ghost",()=>act("schedules/"+encodeURIComponent(s.id)+"/run?step="+i));tr.title="Try this step now";tr.setAttribute("aria-label","Try "+st.label+" now");
      r.append(w,t,el("span","grow"),tr);steps.append(r)});
    const ft=el("div","row");if(!s.today&&s.enabled)ft.append(el("span","muted","Not today"));ft.append(el("span","grow"),
      btn("Edit","mdi-pencil-outline","small",()=>{sed=JSON.parse(JSON.stringify(s));location.hash="schedules/edit/"+s.id}),
      btn("Delete","mdi-delete-outline","small",async()=>{if(confirm("Delete "+s.name+"?")&&await act("schedules/"+encodeURIComponent(s.id)+"/delete")){await loadLooks();renderSchedules()}}));
    c.append(hh,steps,ft);list.append(c)});
  root.replaceChildren(top,head,list)}
function lookOptions(sel,cur){const og=[];data.groups.forEach(g=>{const o=el("optgroup");o.label=g.name;g.looks.forEach(l=>{if(l.id==="off")return;const op=el("option",null,l.name);op.value=l.id;if(l.id===cur)op.selected=true;o.append(op)});if(o.children.length)og.push(o)});sel.replaceChildren(...og)}
function field(label,input){const f=el("label","fld");f.append(el("span",null,label),input);return f}
function renderSchedEditor(id){
  const root=$("v-schedules"),S=data.schedules;
  if(!sed){const s=S.list.find(x=>x.id===id);sed=s?JSON.parse(JSON.stringify(s)):newSched()}
  const s=sed,c=el("div","card editor");const h=el("h3");h.append(icon("mdi-calendar-edit"),s.id?"Edit schedule":"New schedule",el("span","sp"));c.append(h);
  const nm=el("input","namein");nm.placeholder="Name, like Every night or Christmas Eve";nm.value=s.name||"";nm.maxLength=40;nm.oninput=()=>s.name=nm.value;c.append(field("Name",nm));
  // runs on
  const mode=s.dates?"dates":(s.days&&s.days.length?"days":"every");const modes=el("div","chips");
  [["every","Every day"],["days","Days of the week"],["dates","Dates"]].forEach(([k,l])=>{const b=el("button","chip",l);b.setAttribute("aria-pressed",k===mode);b.onclick=()=>{if(k==="every"){s.days=[];s.dates=null}else if(k==="days"){s.dates=null;if(!s.days.length)s.days=[4,5]}else{s.days=[];s.dates=s.dates||{from:"12-24",to:"12-24"}}renderSchedEditor()};modes.append(b)});
  const runs=el("div","fld");runs.append(el("span",null,"Runs on"),modes);
  if(mode==="days"){const dc=el("div","chips");DAYS.forEach((d,i)=>{const b=el("button","chip",d);b.setAttribute("aria-pressed",s.days.includes(i));b.onclick=()=>{s.days=s.days.includes(i)?s.days.filter(x=>x!==i):s.days.concat(i);if(!s.days.length)s.days=[i];renderSchedEditor()};dc.append(b)});runs.append(dc)}
  if(mode==="dates"){const dr=el("div","row");const pick=(key)=>{const [m,d]=s.dates[key].split("-").map(Number);const ms=el("select","inp");MONTHS.forEach((n,i)=>{const o=el("option",null,n);o.value=i+1;if(i+1===m)o.selected=true;ms.append(o)});
      const ds=el("input","inp num");ds.type="number";ds.min=1;ds.max=31;ds.value=d;const upd=()=>{s.dates[key]=String(ms.value).padStart(2,"0")+"-"+String(Math.max(1,Math.min(31,+ds.value||1))).padStart(2,"0")};ms.onchange=upd;ds.onchange=upd;const g=el("span","row");g.append(ms,ds);return g};
    dr.append(el("span","muted","From"),pick("from"),el("span","muted","to"),pick("to"));runs.append(dr,el("p","muted","Every year. Use the same date twice for one day; Dec 20 to Jan 5 crosses New Year."))}
  c.append(runs);
  // steps
  const sh=el("div","fld");sh.append(el("span",null,"Steps (they run in time order)"));const box=el("div","esteps");
  s.steps.forEach((st,i)=>{const r=el("div","estep");
    const kind=el("select","inp");[["at","At a time"],["sunset","Sunset"],["sunrise","Sunrise"]].forEach(([k,l])=>{const o=el("option",null,l);o.value=k;if((st.sun||"at")===k)o.selected=true;kind.append(o)});
    if(!S.sun)[...kind.options].forEach(o=>{if(o.value!=="at")o.disabled=true});
    kind.onchange=()=>{if(kind.value==="at"){delete st.sun;delete st.offset;st.at=st.at||"18:00"}else{delete st.at;st.sun=kind.value;st.offset=st.offset||0}renderSchedEditor()};
    r.append(kind);
    if(st.sun){const off=el("input","inp num");off.type="number";off.step=5;off.min=-180;off.max=180;off.value=st.offset||0;off.title="Minutes before (−) or after (+)";off.onchange=()=>st.offset=+off.value||0;const g=el("span","row tight");g.append(off,el("span","muted","min ±"));r.append(g)}
    else{const t=el("input","inp");t.type="time";t.value=st.at||"18:00";t.onchange=()=>st.at=t.value;r.append(t)}
    const what=el("select","inp");DOS.forEach(([k,l])=>{const o=el("option",null,l);o.value=k;if(st.do===k)o.selected=true;what.append(o)});
    what.onchange=()=>{st.do=what.value;if(st.do==="look"&&!st.look)st.look=(allLooks().find(l=>l.id!=="off")||{}).id;renderSchedEditor()};r.append(what);
    if(st.do==="look"){const ls=el("select","inp grow");lookOptions(ls,st.look);if(!st.look)st.look=ls.value;ls.onchange=()=>st.look=ls.value;r.append(ls)}
    if(st.do==="white"){const k=el("input","inp num");k.type="number";k.min=1500;k.max=9000;k.step=100;k.placeholder=String(data.settings.white_k);k.value=st.kelvin||"";k.onchange=()=>{st.kelvin=+k.value||undefined};const g=el("span","row tight");g.append(k,el("span","muted","K"));r.append(g)}
    if(st.do!=="off"){const b=el("input","inp num");b.type="number";b.min=1;b.max=100;b.placeholder="—";b.value=st.brightness||"";b.title="Brightness % (blank: the look's own)";b.onchange=()=>{st.brightness=+b.value||undefined};const g=el("span","row tight");g.append(b,el("span","muted","%"));r.append(g)}
    const rm=btn("","mdi-close","small ghost",()=>{s.steps.splice(i,1);renderSchedEditor()});rm.title="Remove step";rm.setAttribute("aria-label","Remove step");rm.disabled=s.steps.length<2;r.append(el("span","grow"),rm);
    box.append(r)});
  const add=el("button","add");add.append(icon("mdi-plus"),"Add a step");add.disabled=s.steps.length>=(S.limits||{}).steps;add.onclick=()=>{s.steps.push({at:"22:00",do:"off"});renderSchedEditor()};
  sh.append(box,add,el("p","muted","Brightness is optional (blank keeps the look's own). Tonight's holiday look falls back to the last look on ordinary nights."));c.append(sh);
  const ft=el("div","row");ft.append(schedSwitch("On",s.enabled!==false,on=>s.enabled=on),el("span","grow"),btn("Cancel",null,"small",()=>{sed=null;location.hash="schedules"}),
    btn("Save schedule","mdi-content-save-outline","primary small",async()=>{if(!(s.name||"").trim()){toast("Give the schedule a name");nm.focus();return}
      const body={id:s.id,name:s.name,enabled:s.enabled!==false,days:s.days||[],dates:s.dates,steps:s.steps.map(st=>{const o={do:st.do};if(st.sun){o.sun=st.sun;o.offset=st.offset||0}else o.at=st.at;["look","kelvin","brightness"].forEach(k=>{if(st[k])o[k]=st[k]});return o})};
      if(await act("schedules",body)){sed=null;await loadLooks();location.hash="schedules"}}));
  c.append(ft);root.replaceChildren(c)}
// ---- Settings
let pendingDark=null;
function renderSettings(){
  const s=data.settings,root=$("v-settings"),wrap=el("div","sets");
  if(!pendingDark)pendingDark=new Set(s.dark);
  const dz=section("Always-dark bulbs","mdi-lightbulb-off-outline");dz.style.gridColumn="1/-1";
  dz.append(el("p","muted","Tap bulbs to keep them dark in every look and in White (for windows, gaps or awkward corners). Bulb 0 is at the start of the run."));
  const zg=el("div","zones");zg.id="zonegrid";
  for(let i=0;i<s.zones;i++){const b=el("button","z"+(pendingDark.has(i)?" dark":""),String(i));b.append(el("i"));b.title="Bulb "+i+(pendingDark.has(i)?" (dark)":"");
    b.onclick=()=>{pendingDark.has(i)?pendingDark.delete(i):pendingDark.add(i);b.classList.toggle("dark",pendingDark.has(i));dirty()};zg.append(b)}
  const dr=el("div","row"),cnt=el("span","muted");const dirty=()=>{const same=[...pendingDark].sort((a,b)=>a-b).join()===s.dark.join();save.disabled=same;cnt.textContent=pendingDark.size+" dark"+(same?"":" (not saved)")};
  const save=btn("Save dark bulbs","mdi-content-save-outline","primary small",async()=>{const d=[...pendingDark].sort((a,b)=>a-b);if(await act("settings",{dark:d})){s.dark=d;data.settings.dark=d;dirty()}});
  dr.append(cnt,el("span","grow"),btn("Clear all","mdi-close","small",()=>{pendingDark.clear();renderSettings();}),save);dz.append(zg,dr);dirty();
  const lk=section("Looks","mdi-palette-outline");
  const cf=el("div","slider"),cl=el("label"),cb=el("b",null,s.crossfade+" s"),cs=el("input");cl.append("Fade between looks",cb);cs.type="range";cs.min="0";cs.max="5";cs.step="0.5";cs.value=s.crossfade;cs.className="acc";
  cs.oninput=()=>{cb.textContent=cs.value==="0"?"Cut":cs.value+" s"};cs.onchange=async()=>{if(await act("settings",{crossfade:+cs.value}))s.crossfade=+cs.value};cf.append(cl,cs);
  const bf=el("div","slider"),bl=el("label"),bb=el("b",null,s.brightness+"%"),bs=el("input");bl.append("Starting brightness for looks",bb);bs.type="range";bs.min="1";bs.max="100";bs.value=s.brightness;bs.className="bri";
  bs.oninput=()=>{bb.textContent=bs.value+"%"};bs.onchange=async()=>{if(await act("settings",{brightness:+bs.value}))s.brightness=+bs.value};bf.append(bl,bs);
  const wf=el("div","slider"),wl=el("label"),wb=el("b",null,s.white_k+" K"),ws=el("input");wl.append("White button warmth",wb);ws.type="range";ws.min="2200";ws.max="6500";ws.step="100";ws.value=s.white_k;ws.className="kel";
  ws.oninput=()=>{wb.textContent=ws.value+" K"};ws.onchange=async()=>{if(await act("settings",{white_k:+ws.value}))s.white_k=+ws.value};wf.append(wl,ws);
  lk.append(cf,bf,wf);
  const ab=section("About","mdi-information-outline");
  ab.append(el("p","muted",s.mode==="direct"?"The engine runs the lights and keeps everything here: looks, My looks, dark bulbs and settings. Home Assistant shows the same state and controls it (a light with every look as an effect, speed, fade, dark bulbs, back to the last look), and its automations (sunset, sunrise, person spotlight) go through the engine.":"Home Assistant mode: looks are started by Home Assistant's scripts, so live changes from Create apply but Home Assistant keeps its own memory of the last look."),
    el("p","muted",s.zones+" bulbs · "+(data.effects||[]).length+" movements · "+allLooks().length+" looks"));
  wrap.append(dz,lk,ab);root.replaceChildren(wrap);
}
// ---- top controls
function showK(){$("kv").textContent=$("kelvin").value+" K"} function showB(){$("bv").textContent=$("bright").value+"%"}
$("kelvin").oninput=()=>{dragging="k";showK()};$("bright").oninput=()=>{dragging="b";showB();if(curCmd){clearTimeout(showB.t);showB.t=setTimeout(()=>act("brightness?value="+$("bright").value,null,true),150)}};
$("kelvin").onchange=()=>{dragging=null;act("white?kelvin="+$("kelvin").value+"&brightness="+$("bright").value)};
$("bright").onchange=()=>{dragging=null;act("brightness?value="+$("bright").value)};
$("white").onclick=()=>act("white?kelvin="+$("kelvin").value+"&brightness="+$("bright").value);
$("power").onclick=()=>lightsOff?act("resume"):act("looks/off");
function showS(){const sp=$("speed");$("spv").textContent=sp.disabled?"—":vToSp(+sp.value)+"×"}
$("speed").oninput=()=>{dragging="s";showS();clearTimeout(showS.t);showS.t=setTimeout(()=>act("speed?value="+vToSp(+$("speed").value),null,true),150)};
$("speed").onchange=()=>{dragging=null;act("speed?value="+vToSp(+$("speed").value),null,true)};
function draw(f){
  const c=$("strip"),dpr=window.devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;
  const x=c.getContext("2d");x.scale(dpr,dpr);x.clearRect(0,0,w,h);const n=f.zones.length||120,step=w/n,r=Math.max(1.4,Math.min(4.5,step/2.4));
  f.zones.forEach((col,i)=>{if(col==="#000000")return;x.shadowColor=col;x.shadowBlur=10;x.fillStyle=col;x.beginPath();x.arc(step*i+step/2,h/2,r,0,Math.PI*2);x.fill()});
  if(view==="settings"){const g=$("zonegrid");if(g)f.zones.forEach((col,i)=>{const b=g.children[i];if(b)b.querySelector("i").style.background=col})}
}
async function poll(){
  try{const f=await (await fetch("frame.json",{cache:"no-store"})).json();
    if(version&&f.v&&f.v!==version){location.reload();return}
    version=version||f.v;lastFrame=f;draw(f);
    const was=current;current=f.look;curCmd=f.cmd;whiteOn=f.white_on;lightsOff=f.look==="Lights off";
    const now=$("now");now.replaceChildren();const spd=f.cmd&&f.effect&&f.effect!=="static"&&f.effect!=="pattern"?Math.abs(+(f.cmd.speed??1)):null;now.append(el("b",null,f.look),(f.effect?" · "+f.effect:"")+(spd!=null&&isFinite(spd)?" · "+(+spd.toFixed(1))+"× speed":""));
    $("white").classList.toggle("on",f.look==="Normal (white)");
    const p=$("power");p.querySelector("span").textContent=lightsOff?"On":"Off";p.title=lightsOff?"Turn back on with the last look":"Turn the lights off";p.classList.toggle("on",lightsOff);
    if(dragging!=="k"&&f.kelvin&&document.activeElement!==$("kelvin")){$("kelvin").value=f.kelvin;showK()}
    if(dragging!=="b"&&f.brightness&&document.activeElement!==$("bright")){$("bright").value=f.brightness;showB()}
    const sp=$("speed"),moving=!!(f.cmd&&f.effect&&f.effect!=="static"&&f.effect!=="pattern");sp.disabled=!moving;sp.title=moving?"Speed of "+f.look:"Start a moving look to change its speed";
    if(moving&&dragging!=="s"&&document.activeElement!==sp)sp.value=spToV(Math.max(0.05,Math.abs(+(f.cmd.speed??1))));showS();
    if(data&&(was!==current||(view==="home"&&JSON.stringify(curCmd&&curCmd.speed)!==poll.sp))&&(view==="looks"||view==="home"||view==="holidays"))route();poll.sp=JSON.stringify(curCmd&&curCmd.speed)}catch(e){$("now").textContent="Engine not answering"}
  setTimeout(poll,document.hidden?3000:250);
}
async function loadLooks(){data=await (await fetch("looks.json",{cache:"no-store"})).json()}
async function refresh(){try{await loadLooks();if(view==="looks"||view==="home"||view==="holidays")route()}catch(e){}}
setInterval(refresh,300000);document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh()});
(async()=>{route();poll();for(let n=0;;n++){try{await loadLooks();break}catch(e){$("now").textContent="Can't reach the engine, trying again…";await new Promise(r=>setTimeout(r,Math.min(15000,2000*(n+1))))}}route()})();
</script></body></html>
"""


# Changes whenever the page changes; open pages compare it and reload themselves after an update.
PAGE_VERSION = __import__("hashlib").sha256(PAGE.encode("utf-8")).hexdigest()[:10]
_SCRIPT_HASH = __import__("base64").b64encode(__import__("hashlib").sha256(
    PAGE.split("<script>", 1)[1].split("</script>", 1)[0].encode("utf-8")).digest()).decode()


def security_headers(frame_ancestors="'self'"):
    """Headers for every response. The page may only run its own script, load the icon font,
    talk to this engine and be framed by `frame_ancestors` (Home Assistant's dashboard)."""
    csp = ("default-src 'none'; script-src 'sha256-" + _SCRIPT_HASH + "'; style-src 'unsafe-inline' "
           "https://cdn.jsdelivr.net; font-src https://cdn.jsdelivr.net; img-src data:; connect-src 'self'; "
           "base-uri 'none'; form-action 'none'; frame-ancestors " + frame_ancestors)
    return {"Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=(), usb=(), payment=()"}


def cross_site(headers, host):
    """True when a browser sent this request from another site (a page elsewhere trying to press
    the buttons: CSRF). Requests from scripts and other servers (Atrium) send neither header."""
    origin = headers.get("Origin")
    if origin:
        from urllib.parse import urlsplit
        return origin == "null" or urlsplit(origin).netloc.lower() != (host or "").lower()
    return headers.get("Sec-Fetch-Site", "").lower() in ("cross-site", "same-site")


def start_http(widget, port, action_hosts, allowed_hosts=None, frame_ancestors="'self'"):
    """allowed_hosts: Host header values to answer (empty: any), against DNS rebinding."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    allowed = {h.strip().lower() for h in (allowed_hosts or []) if h.strip()}
    extra = security_headers(frame_ancestors)

    class Handler(BaseHTTPRequestHandler):
        server_version = "eave_fx"
        sys_version = ""
        timeout = 20  # seconds a connection may sit idle or half-sent

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self):
            if allowed and (self.headers.get("Host") or "").lower() not in allowed:
                self._send(421, {"message": "unknown host"})
                return False
            return True

        def _body(self, limit):
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("bad Content-Length") from None
            if n < 0 or n > limit:
                raise ValueError("body too large")
            return self.rfile.read(n) if n else b""

        def do_GET(self):
            if not self._host_ok():
                return
            path = self.path.split("?")[0]
            if path == "/dashboard.json":
                self._send(200, widget.dashboard())
            elif path == "/frame.json":
                self._send(200, widget.frame())
            elif path == "/looks.json":
                self._send(200, widget.looks_json())
            elif path in ("/", "/index.html"):
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._send(404, {"message": "not found"})

        def do_POST(self):
            from urllib.parse import parse_qs, unquote, urlsplit
            u = urlsplit(self.path)
            path, q = unquote(u.path), {k: v[-1] for k, v in parse_qs(u.query).items()}
            if not self._host_ok():
                return
            if action_hosts and self.client_address[0] not in action_hosts:
                log.warning("refused %s from %s", path, self.client_address[0])
                return self._send(403, {"message": "Buttons aren't allowed from this address (FX_HTTP_ACTION_HOSTS)."})
            if cross_site(self.headers, self.headers.get("Host")):
                log.warning("refused cross-site %s (Origin %s)", path, self.headers.get("Origin"))
                return self._send(403, {"message": "Buttons only work from this page."})
            try:
                if path.startswith("/actions/") or path.startswith("/looks/"):
                    code, msg = widget.start(path.split("/", 2)[2])
                elif path == "/custom":
                    code, msg = widget.custom(json.loads(self._body(8192) or b"{}"))
                elif path.startswith("/stars/"):
                    code, msg = widget.star(path[len("/stars/"):])
                elif path in ("/tweak", "/mylooks", "/settings"):
                    body = json.loads(self._body(8192) or b"{}")
                    code, msg = {"/tweak": widget.tweak, "/mylooks": widget.save_mine, "/settings": widget.settings}[path](body)
                elif path.startswith("/mylooks/") and path.endswith("/delete"):
                    code, msg = widget.delete_mine(path[len("/mylooks/"):-len("/delete")])
                elif path == "/schedules":
                    code, msg = widget.save_schedule(json.loads(self._body(16384) or b"{}"))
                elif path == "/schedules/skip":
                    code, msg = widget.skip_today(q.get("on", "1") not in ("0", "false", "off"))
                elif path.startswith("/schedules/") and path.count("/") == 3:
                    _, _, sid, action = path.split("/")
                    code, msg = widget.schedule_action(sid, action, q)
                elif path == "/resume":
                    code, msg = widget.resume()
                elif path == "/tonight":
                    code, msg = widget.tonight()
                elif path == "/holiday/looks":
                    code, msg = widget.holiday_looks(q.get("name", ""), json.loads(self._body(8192) or b"{}"))
                elif path == "/holiday/tonight":
                    code, msg = widget.holiday_tonight(q.get("look", ""))
                elif path == "/white":
                    code, msg = widget.white(q.get("kelvin"), q.get("brightness"))
                elif path == "/brightness":
                    code, msg = widget.level(q.get("value", "80"))
                elif path == "/speed":
                    code, msg = widget.speed(q.get("value", "1"))
                else:
                    code, msg = 404, "not found"
            except (TypeError, ValueError, ArithmeticError, RecursionError) as exc:
                code, msg = 400, f"Bad value: {exc}"
            except Exception:  # never drop the connection on a surprise
                log.exception("POST %s", path)
                code, msg = 500, "Something went wrong."
            self._send(code, {"message": msg})

        def log_message(self, fmt, *args):
            log.debug("http %s " + fmt, self.client_address[0], *args)

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="http", daemon=True).start()
    log.info("HTTP on :%d (look buttons from %s)", port, ", ".join(sorted(action_hosts)) or "anywhere")
    return srv


# ----------------------------------------------------------------------------- main

def main():
    env = os.environ.get
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--host", default=env("LIFX_HOST"), help="LIFX strip IP (env LIFX_HOST)")
    p.add_argument("--zones", type=int, default=int(env("LIFX_ZONES", "0")) or None, help="zone count (default: ask the light)")
    p.add_argument("--fps", type=float, default=float(env("FX_FPS", "12")))
    p.add_argument("--mqtt-host", default=env("MQTT_HOST"))
    p.add_argument("--mqtt-port", type=int, default=int(env("MQTT_PORT", "1883")))
    p.add_argument("--mqtt-user", default=env("MQTT_USER"))
    p.add_argument("--mqtt-password", default=env("MQTT_PASSWORD"))
    p.add_argument("--topic", default=env("MQTT_TOPIC", "eaves/fx"))
    p.add_argument("--query", action="store_true", help="print the zone count and exit")
    p.add_argument("--test", help="run one effect without MQTT")
    p.add_argument("--seconds", type=float, default=20)
    p.add_argument("--colors", default=None, help="JSON color list for --test")
    p.add_argument("--brightness", type=float, default=float(env("FX_BRIGHTNESS", "80")),
                   help="direct mode: brightness 1-100 for looks that don't set one (env FX_BRIGHTNESS)")
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--dark", default=env("FX_DARK", ""),
                   help="comma list of always-dark zones, used when a command has no 'dark' list (env FX_DARK)")
    p.add_argument("--http-port", type=int, default=int(env("FX_HTTP_PORT", "8787")),
                   help="port for the web page and status widget (0 = off)")
    p.add_argument("--action-hosts", default=env("FX_HTTP_ACTION_HOSTS", ""),
                   help="comma list of IPs allowed to press widget buttons (empty = anyone)")
    p.add_argument("--looks", default=env("FX_LOOKS", os.path.join(os.path.dirname(os.path.abspath(__file__)), "looks.yaml")),
                   help="looks file (env FX_LOOKS)")
    p.add_argument("--crossfade", type=float, default=float(env("FX_CROSSFADE", "1.0")),
                   help="seconds to blend from the old look to a new one (0 = cut)")
    p.add_argument("--mode", choices=["direct", "homeassistant"], default=env("FX_LOOK_MODE", "direct"),
                   help="direct: the engine starts looks itself; homeassistant: it asks Home Assistant to "
                        "(publishes <topic>/request) so your own scripts stay in charge (env FX_LOOK_MODE)")
    p.add_argument("--white", type=int, default=int(env("FX_WHITE_K", "2700")),
                   help="direct mode: kelvin for the Normal (white) look (env FX_WHITE_K)")
    p.add_argument("--public-url", default=env("FX_PUBLIC_URL", ""),
                   help="where people reach the web page, e.g. https://fx.example.com/ (env FX_PUBLIC_URL)")
    p.add_argument("--state", default=env("FX_STATE", "/data/state.json" if os.path.isdir("/data") else
                   os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")),
                   help="file for stars, pick counts and recent holiday nights (env FX_STATE)")
    p.add_argument("--links", default=env("FX_LINKS", ""),
                   help='widget links as JSON, e.g. [{"label": "Eaves", "url": "https://..."}]')
    p.add_argument("--latitude", type=float, default=float(env("FX_LATITUDE")) if env("FX_LATITUDE") else None,
                   help="the house's latitude, for sunrise and sunset in schedules (env FX_LATITUDE)")
    p.add_argument("--longitude", type=float, default=float(env("FX_LONGITUDE")) if env("FX_LONGITUDE") else None,
                   help="the house's longitude, west is negative (env FX_LONGITUDE)")
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if not a.host:
        p.error("--host / LIFX_HOST is required")

    if a.query:
        print(query_zone_count(a.host))
        return

    engine = Engine(a.host, a.zones, a.fps, [int(x) for x in a.dark.split(",") if x.strip().isdigit()], a.crossfade)
    engine.mode, engine.brightness, engine.white_k = a.mode, int(a.brightness), a.white
    looks = Looks(a.looks if a.looks and os.path.exists(a.looks) else None)
    state = State(a.state)

    def count_pick(cmd):
        look = looks.find(cmd.get("name"))
        if look and look["id"] not in ("normal", "off"):
            state.pick(look["id"])

    engine.on_pick = count_pick
    looks.set_mine(state.data["mine"])
    looks.set_rotation(state.data.get("rotation"))
    if state.data["settings"]:
        engine.apply_settings(state.data["settings"])  # saved from the web page; beats the env defaults
    engine.last_on = state.data.get("last_on")
    engine.on_last = state.set_last_on
    sched = Scheduler(engine, looks, state, a.latitude, a.longitude)

    async def runner():
        task = asyncio.create_task(engine.run())
        if a.test:
            cmd = {"effect": a.test, "brightness": a.brightness, "speed": a.speed}
            if a.colors:
                cmd["colors"] = json.loads(a.colors)
            engine.handle(cmd)
            await asyncio.sleep(a.seconds)
            engine.handle({"effect": "stop"})
            task.cancel()
            return
        if a.mqtt_host:
            start_mqtt(engine, a, looks, state, sched)
        elif a.mode == "homeassistant":
            p.error("homeassistant mode needs MQTT (--mqtt-host / MQTT_HOST)")
        else:
            log.info("no MQTT_HOST: web page only (no Home Assistant entities)")
        if a.http_port:
            links = json.loads(a.links) if a.links.strip() else []
            hosts = {h.strip() for h in a.action_hosts.split(",") if h.strip()}
            start_http(Widget(engine, looks, links, a.public_url, state, sched), a.http_port, hosts,
                       allowed_hosts=env("FX_HTTP_HOSTS", "").split(","),
                       frame_ancestors=env("FX_FRAME_ANCESTORS", "'self'"))
        elif not a.mqtt_host:
            p.error("nothing to do: set MQTT_HOST and/or FX_HTTP_PORT")
        if not a.test:
            sched.start()
            log.info("schedules: %d, next: %s%s", len(sched.schedules), sched.summary(),
                     "" if sched.have_sun else " (no FX_LATITUDE/FX_LONGITUDE: clock times only)")
        await task

    try:
        asyncio.run(runner())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
