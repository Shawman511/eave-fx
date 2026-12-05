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
        self.all = BUILTIN_LOOKS + self.looks
        self.by_id = {l["id"]: l for l in self.all}
        self.by_name = {l["name"].lower(): l for l in self.all}
        log.info("looks: %d from %s", len(self.looks), path)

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
                ids = [x for x in entry.get("looks") or [] if self.find(x)]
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
                ids = [x for x in entry.get("looks") or [] if self.find(x)]
                if ids:
                    return entry.get("name"), self.find(ids[day.toordinal() % len(ids)])  # take turns, night by night
        return None, None


class State:
    """What the household likes: starred looks, how often each look was picked by hand, and the
    looks drawn for recent holiday nights. Kept in a small JSON file (FX_STATE)."""

    def __init__(self, path=None):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"stars": [], "picks": {}, "nights": []}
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
    def __init__(self, n, cmd):
        self.n = n
        self.cmd = cmd
        cols = cmd.get("colors") or [[255, 180, 120]]
        self.pal = [parse_color(c) for c in cols]
        self.bri = max(0.0, min(1.0, float(cmd.get("brightness", 80)) / 100))
        self.speed = float(cmd.get("speed", 1.0))
        self.block = max(1, int(cmd.get("block", 3)))

    def pattern(self, i, offset=0.0):
        return self.pal[int(math.floor((i + offset) / self.block)) % len(self.pal)]


class Static(Effect):
    def frame(self, t, dt):
        return [(p[0], p[1], self.bri * p[3], p[2]) for p in map(self.pattern, range(self.n))]


class Chase(Effect):
    """Pattern scrolls smoothly. speed = zones per second (negative reverses)."""
    def frame(self, t, dt):
        off = t * self.speed * 4  # speed 1.0 = 4 zones/s
        out = []
        for i in range(self.n):
            x = (i + off) / self.block
            f = x - math.floor(x)
            a = self.pal[int(math.floor(x)) % len(self.pal)]
            b = self.pal[(int(math.floor(x)) + 1) % len(self.pal)]
            c = mix(a, b, max(0.0, (f - 0.8) / 0.2))  # crisp blocks, soft edge
            out.append((c[0], c[1], self.bri * c[3], c[2]))
        return out


class Fade(Effect):
    """Whole strip drifts through the palette. speed 1.0 = 4 s per color."""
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
        super().__init__(n, cmd)
        self.level = [0.0] * n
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
        if not cmd.get("colors"):
            cmd = dict(cmd, colors=[2200])
        super().__init__(n, cmd)
        self.v = [1.0] * n
        self.target = [1.0] * n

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
    def frame(self, t, dt):
        spread = 1.0 / max(1.0, float(self.cmd.get("spread", 60)))
        return [((t * self.speed / 10 + i * spread) % 1.0, 1.0, self.bri, 3500) for i in range(self.n)]


class Breathe(Effect):
    """Pattern slowly brightening and dimming. speed 1.0 = 6 s per breath."""
    def frame(self, t, dt):
        f = 0.5 - 0.5 * math.cos(2 * math.pi * t * self.speed / 6)
        v = self.bri * (0.15 + 0.85 * f)
        return [(p[0], p[1], v * p[3], p[2]) for p in map(self.pattern, range(self.n))]


class Show(Effect):
    """Old-style light show: the pattern fades in, holds, fades out, then comes back shifted to
    the next colors. speed 1.0 = 6 s per cycle."""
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


EFFECTS = {"static": Static, "pattern": Static, "chase": Chase, "fade": Fade, "twinkle": Twinkle,
           "meteor": Meteor, "flame": Flame, "flicker": Flicker, "rainbow": Rainbow, "breathe": Breathe,
           "show": Show, "wipe": Wipe, "scanner": Scanner, "glitter": Glitter, "ripple": Ripple,
           "marquee": Marquee, "wave": Wave, "cycle": Cycle, "shuffle": Shuffle}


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
            cmd = {k: look[k] for k in ("effect", "colors", "block", "speed") if k in look}
        cmd["brightness"] = look.get("brightness", self.brightness)
        cmd["name"] = look["name"]
        if manual:
            cmd["src"] = "tap"
        self.sock.sendto(set_light_power(True, 0), (self.host, LIFX_PORT))
        self.handle(cmd)

    def set_brightness(self, value):
        """Direct mode: brightness 1-100 for the running look (restarts it, crossfading) and the
        looks after it."""
        self.brightness = max(1, min(100, int(float(value))))
        self.on_brightness(self.brightness)
        cmd = self.cmd
        if cmd:
            self.handle({**cmd, "brightness": self.brightness})  # not a new pick: no "src"
        elif self.white_on:
            self.handle({"effect": "white", "kelvin": self.white_k, "brightness": self.brightness})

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
        self.on_state({"effect": "white", "kelvin": k, "brightness": b, "name": "Normal (white)"})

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
            self.on_state(cmd)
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
    {"id": "shuffle", "name": "Shuffle", "colors": True}, {"id": "flicker", "name": "Candle flicker", "colors": True},
    {"id": "flame", "name": "Flame", "colors": False}, {"id": "rainbow", "name": "Rainbow", "colors": False},
]
MAX_CUSTOM_COLORS = 8


def custom_look(body, looks=None):
    """Check a custom look from the web page and turn it into a look the engine (or Home Assistant)
    can start. Raises ValueError with a readable message."""
    if not isinstance(body, dict):
        raise ValueError("expected a JSON object")
    effect = str(body.get("effect") or "").lower()
    if effect not in EFFECTS:
        raise ValueError(f"unknown movement {effect!r}")
    colors = []
    for c in body.get("colors") or []:
        if isinstance(c, str) and c.lower() == "white":
            colors.append("white")
        elif isinstance(c, (int, float)) and not isinstance(c, bool):
            colors.append(max(1500, min(9000, int(c))))
        elif isinstance(c, str) and len(c) == 7 and c[0] == "#":
            colors.append([int(c[i:i + 2], 16) for i in (1, 3, 5)])
        elif isinstance(c, list) and len(c) == 3:
            colors.append([max(0, min(255, int(v))) for v in c])
        else:
            raise ValueError(f"bad color {c!r}")
    if len(colors) > MAX_CUSTOM_COLORS:
        raise ValueError(f"at most {MAX_CUSTOM_COLORS} colors")
    speed = max(-5.0, min(5.0, float(body.get("speed", 1.0))))
    block = max(1, min(12, int(body.get("block", 3))))
    base = looks.find(body.get("base")) if looks and body.get("base") else None
    label = next((e["name"] for e in EFFECT_INFO if e["id"] == effect), effect.title())
    look = {"id": "custom", "name": f"{base['name']} (custom)" if base else f"Custom {label.lower()}",
            "effect": effect, "speed": round(speed, 2), "block": block}
    if colors:
        look["colors"] = colors
    return look


def set_white(engine, kelvin=None, brightness=None):
    """One-tap white at a color temperature and brightness. Returns False if it couldn't be done."""
    k = max(1500, min(9000, int(float(kelvin or engine.white_k))))
    b = max(1, min(100, int(float(brightness or engine.brightness))))
    engine.white_k = k
    if engine.mode == "homeassistant":
        return bool(engine.request and engine.request({"script": "eave_white", "variables": {"kelvin": k, "brightness": b}}))
    engine.brightness = b
    engine.on_brightness(b)
    engine.start_look({"id": "normal", "name": "Normal (white)"}, manual=False)
    return True


def set_level(engine, value):
    """Brightness 1-100 for whatever is on: the running effect, or the white look."""
    v = max(1, min(100, int(float(value))))
    if engine.mode == "homeassistant":
        engine.brightness = v
        if engine.cmd is None:  # a still white look from Home Assistant
            return set_white(engine, engine.white_k, v)
        return bool(engine.request and engine.request({"script": "brightness", "variables": {"value": v}}))
    engine.set_brightness(v)
    return True


def start_mqtt(engine, args, looks, state=None):
    import paho.mqtt.client as mqtt

    base = args.topic.rstrip("/")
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
        except Exception:
            log.exception("publish look")

    def publish_state(cmd):
        client.publish(base + "/state", json.dumps(cmd), retain=True)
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
        dev = {"identifiers": ["eave_fx"], "name": "Eave effects engine", "manufacturer": "self-hosted",
               "model": "eave_fx", **({"configuration_url": args.public_url} if args.public_url else {})}
        avail = {"availability_topic": base + "/status"}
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
        if engine.mode == "direct":
            c.publish("homeassistant/number/eave_fx/brightness/config", json.dumps({
                "name": "Brightness", "unique_id": "eave_fx_brightness", "icon": "mdi:brightness-6",
                "command_topic": base + "/brightness/set", "state_topic": base + "/brightness",
                "min": 1, "max": 100, "step": 1, "unit_of_measurement": "%", "mode": "slider",
                "device": dev, **avail}), retain=True)
            publish_brightness(engine.brightness)
        publish_holiday()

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
                        engine.handle(prev)
                    else:
                        publish_state(engine.state_now())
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

    def __init__(self, engine, looks, links=None, public_url="", state=None):
        self.state = state or State()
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
                "effect": cmd.get("effect") if cmd else None, "fps": round(fps, 1) if fps else None}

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
        return 200, f"Brightness {int(float(value))}%."

    def custom(self, body):
        """Start any movement with your own colors.
        body: {"effect", "colors": ["#rrggbb" | "white" | kelvin, ...], "speed", "block", "base": look id}"""
        cmd = custom_look(body, self.looks)
        if not start_look(self.e, self.looks, cmd, manual=False):
            return 503, "Not connected to Home Assistant, so the look couldn't be started."
        log.info("custom look: %s %s", cmd["effect"], cmd.get("colors"))
        self._power = (0.0, None)
        return 200, f"Started {cmd['name']}."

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

    def looks_json(self):
        # The page has White and Off buttons up top, so the built-in looks don't get a tab or tiles.
        groups = []
        for l in self.looks.looks:
            if not groups or groups[-1]["name"] != l.get("group"):
                groups.append({"name": l.get("group") or "Looks", "looks": []})
            groups[-1]["looks"].append({k: l[k] for k in ("id", "name", "icon", "effect", "swatch", "confirm",
                                                          "colors", "speed", "block") if k in l})
        holiday, tonight = self.state.tonight(self.looks)
        favs = [x for x in self.state.favorites(self.looks, limit=12) if x not in ("normal", "off")][:8]
        return {"favorites": favs, "groups": groups, "effects": EFFECT_INFO,
                "stars": list(self.state.data["stars"]), "picks": dict(self.state.data["picks"]),
                "tonight": {"holiday": holiday, "look": tonight["name"]} if tonight else None}


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>Eave lights</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'><path fill='%23ffb347' d='M12 3 2 12h3v8h14v-8h3z'/></svg>">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/@mdi/font@7.4.47/css/materialdesignicons.min.css">
<style>
:root{--bg:#0d1015;--panel:#151a21;--card:#1a2029;--line:#262e3a;--text:#e9edf2;--muted:#8d97a6;--accent:#7aa7ff;--star:#ffc24a}
@media (prefers-color-scheme: light){:root{--bg:#f3f5f8;--panel:#fff;--card:#fff;--line:#e1e5eb;--text:#1a1f26;--muted:#5f6876;--accent:#2f6fe0;--star:#e0a000}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:0 20px}
header{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line)}
.top{display:flex;align-items:baseline;justify-content:space-between;gap:12px;padding-top:18px}
h1{font-size:20px;margin:0;font-weight:650;letter-spacing:.2px}
.now{color:var(--muted);font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.now b{color:var(--text);font-weight:600}
.house{margin:14px 0 12px;background:#06080b;border:1px solid #1b222c;border-radius:14px;padding:16px 14px 12px;position:relative}
.house::before{content:"";position:absolute;left:14px;right:14px;top:31px;height:2px;background:#202833;border-radius:2px}
canvas{display:block;width:100%;height:32px;position:relative}
.controls{display:grid;grid-template-columns:auto auto 1fr 1fr;gap:12px 18px;align-items:center;margin:0 0 14px}
.white{display:flex;align-items:center;gap:8px;border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:12px;padding:9px 16px;font:inherit;font-weight:600;cursor:pointer}
.white .mdi{font-size:20px;color:#ffd9a0}
.white.on{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.white.off .mdi{color:var(--muted)}
.slider{display:flex;flex-direction:column;gap:4px;min-width:0}
.slider label{display:flex;justify-content:space-between;font-size:13px;color:var(--muted)}
.slider label b{color:var(--text);font-weight:600}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:10px;border-radius:6px;background:var(--line);outline:none;margin:6px 0}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;background:#fff;border:2px solid #0006;box-shadow:0 1px 4px #0008;cursor:pointer}
input[type=range]::-moz-range-thumb{width:20px;height:20px;border-radius:50%;background:#fff;border:2px solid #0006;cursor:pointer}
#kelvin{background:linear-gradient(90deg,#ff9b3d,#ffc68a,#fff1df,#e9f1ff,#bcd6ff)}
#bright{background:linear-gradient(90deg,#2a2f38,#fff5e6)}
nav{display:flex;gap:8px;overflow-x:auto;padding-bottom:14px;scrollbar-width:none}nav::-webkit-scrollbar{display:none}
nav button{flex:none;border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;padding:7px 14px;font:inherit;font-size:14px;cursor:pointer}
nav button[aria-selected=true]{background:var(--accent);border-color:var(--accent);color:#fff}
main{padding-top:18px;padding-bottom:40px}
.tonight{display:flex;align-items:center;gap:8px;color:var(--muted);font-size:14px;margin:0 0 14px;min-height:20px}
.tonight .mdi{font-size:18px;color:#ffb347}
.tonight button{margin-left:auto;flex:none;border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;padding:6px 12px;font:inherit;font-size:13px;cursor:pointer;display:flex;align-items:center;gap:6px}
.tonight button .mdi{font-size:16px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px}
.look{position:relative;border:1px solid var(--line);background:var(--card);color:var(--text);border-radius:16px;padding:16px 10px 0;text-align:center;cursor:pointer;font:inherit;display:flex;flex-direction:column;align-items:center;gap:8px;overflow:hidden;min-height:112px;transition:border-color .15s,transform .15s}
.look:hover{border-color:var(--accent);transform:translateY(-1px)}
.look.on{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.look .mdi{font-size:36px;line-height:1;filter:drop-shadow(0 0 8px var(--glow))}
.look .nm{font-size:14px;font-weight:500}
.look .mdi.multi{color:transparent!important;-webkit-background-clip:text;background-clip:text;background-size:200% 100%;filter:drop-shadow(0 0 6px var(--glow))}
.look.on .mdi.multi{animation:drift 3s linear infinite}
@keyframes drift{from{background-position:0 0}to{background-position:-100% 0}}
@media (prefers-reduced-motion: reduce){.look.on .mdi.multi{animation:none}}
.look .live{position:absolute;top:8px;right:10px;font-size:11px;color:var(--accent);font-weight:700;letter-spacing:.4px}
.star{position:absolute;top:4px;left:4px;width:34px;height:34px;display:flex;align-items:center;justify-content:center;border:0;background:none;color:var(--muted);cursor:pointer;border-radius:10px;font-size:20px;opacity:.55}
.star:hover{opacity:1;background:#ffffff10}
.star.on{color:var(--star);opacity:1}
.star .mdi{font-size:20px;filter:none}
.sw{display:flex;width:calc(100% + 20px);height:6px;margin-top:auto}.sw span{flex:1}
.hint{color:var(--muted);font-size:13px;margin:14px 0 0}
.tune{position:absolute;top:4px;right:4px;width:34px;height:34px;display:flex;align-items:center;justify-content:center;border:0;background:none;color:var(--muted);cursor:pointer;border-radius:10px;opacity:.55}
.tune:hover{opacity:1;background:#ffffff10;color:var(--text)}
.tune .mdi{font-size:19px;filter:none}
.look .live{right:42px;top:12px}
.editor{display:grid;gap:22px;max-width:760px}
.ed-head{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}
.ed-head h2{margin:0;font-size:18px;font-weight:650}
.ed-head span{color:var(--muted);font-size:14px}
.ed-head button{border:0;background:none;color:var(--accent);font:inherit;font-size:14px;cursor:pointer;padding:0}
.field>.lbl{display:flex;justify-content:space-between;font-size:13px;color:var(--muted);margin-bottom:8px}
.field>.lbl b{color:var(--text);font-weight:600}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chips button{display:flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:999px;padding:6px 12px;font:inherit;font-size:14px;cursor:pointer}
.chips button .mdi{font-size:17px;color:var(--muted)}
.chips button[aria-pressed=true]{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent) inset}
.chips button[aria-pressed=true] .mdi{color:var(--accent)}
.colors{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.cl{position:relative;width:52px;height:52px;border-radius:14px;border:2px solid #ffffff22;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;color:#0009}
.cl input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%;border:0;padding:0}
.cl .x{position:absolute;top:-8px;right:-8px;width:22px;height:22px;border-radius:50%;border:1px solid var(--line);background:var(--panel);color:var(--muted);font-size:14px;line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center;padding:0;z-index:1}
.cl .x:hover{color:var(--text)}
.add{height:52px;border:1px dashed var(--line);background:none;color:var(--muted);border-radius:14px;padding:0 14px;font:inherit;font-size:14px;cursor:pointer;display:flex;align-items:center;gap:6px}
.add:hover{color:var(--text);border-color:var(--muted)}
.add:disabled{opacity:.4;cursor:default}
.two{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.check{display:flex;align-items:center;gap:8px;font-size:14px;margin-top:4px;color:var(--muted);cursor:pointer}
.prev{background:#06080b;border:1px solid #1b222c;border-radius:14px;padding:14px}
.prev canvas{height:26px}
.go{justify-self:start;display:flex;align-items:center;gap:8px;border:0;background:var(--accent);color:#fff;border-radius:12px;padding:11px 22px;font:inherit;font-weight:650;cursor:pointer}
.go .mdi{font-size:20px}
.muted{color:var(--muted);font-size:13px;margin:8px 0 0}
#speed{background:linear-gradient(90deg,#2a2f38,var(--accent))}
@media (max-width:620px){.two{grid-template-columns:1fr}}
.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--panel);border:1px solid var(--line);padding:10px 16px;border-radius:12px;opacity:0;transition:opacity .2s;pointer-events:none;max-width:calc(100% - 32px);box-shadow:0 8px 24px #0006}
.toast.show{opacity:1}
@media (max-width:620px){.controls{grid-template-columns:1fr 1fr}.white{justify-content:center}}
@media (max-width:520px){.wrap{padding:0 14px}.grid{grid-template-columns:repeat(2,1fr);gap:10px}.top{flex-direction:column;gap:2px}}
</style></head><body>
<header><div class="wrap">
  <div class="top"><h1>Eave lights</h1><div class="now" id="now">Loading…</div></div>
  <div class="house"><canvas id="strip" aria-label="Live view of the lights"></canvas></div>
  <div class="controls">
    <button class="white" id="white" title="Plain white at the warmth and brightness below"><i class="mdi mdi-white-balance-sunny"></i>White</button>
    <button class="white off" id="off" title="Turn the lights off"><i class="mdi mdi-power"></i>Off</button>
    <div class="slider"><label for="kelvin">Warmth <b id="kv">2700 K</b></label><input id="kelvin" type="range" min="2200" max="6500" step="100" value="2700"></div>
    <div class="slider"><label for="bright">Brightness <b id="bv">80%</b></label><input id="bright" type="range" min="1" max="100" step="1" value="80"></div>
  </div>
  <nav id="tabs" role="tablist"></nav>
</div></header>
<main class="wrap"><p class="tonight" id="tonight"></p><div class="grid" id="grid"></div><p class="hint" id="hint"></p></main>
<div class="toast" id="toast" role="status"></div>
<script>
const FALLBACK={meteor:"mdi-meteor",twinkle:"mdi-shimmer",chase:"mdi-arrow-right-bold",fade:"mdi-gradient-horizontal",show:"mdi-firework",flame:"mdi-fire",flicker:"mdi-candle",rainbow:"mdi-looks",breathe:"mdi-heart-pulse",static:"mdi-palette",wipe:"mdi-format-paint",scanner:"mdi-arrow-left-right",glitter:"mdi-creation-outline",ripple:"mdi-water-outline",marquee:"mdi-string-lights",wave:"mdi-waves",cycle:"mdi-palette-swatch-variant",shuffle:"mdi-shuffle-variant"};
let data=null,tab=null,current="",version=null,dragging=null;
const $=id=>document.getElementById(id);
function toast(t){const el=$("toast");el.textContent=t;el.classList.add("show");clearTimeout(toast.t);toast.t=setTimeout(()=>el.classList.remove("show"),2500)}
function names(){return ["Favorites"].concat(data.groups.map(g=>g.name),["Custom"])}
function pick(n){tab=n;try{localStorage.setItem("fx-tab",n)}catch(e){}history.replaceState(null,"","#"+encodeURIComponent(n));tabs();grid()}
function tabs(){
  const ns=names();
  if(!tab){const h=decodeURIComponent(location.hash.slice(1));let saved=null;try{saved=localStorage.getItem("fx-tab")}catch(e){}tab=ns.includes(h)?h:ns.includes(saved)?saved:"Favorites"}
  $("tabs").replaceChildren(...ns.map(n=>{const b=document.createElement("button");b.textContent=n;b.setAttribute("role","tab");b.setAttribute("aria-selected",n===tab);b.onclick=()=>pick(n);return b}));
  const sel=$("tabs").querySelector("[aria-selected=true]");if(sel)sel.scrollIntoView({block:"nearest",inline:"nearest"});
}
function mainColor(l){const sw=l.swatch||[];return sw.find(c=>!/^#?f[0-9a-f]{5}$|white/i.test(c))||sw[0]||"var(--accent)"}
function grid(){
  if(tab==="Custom"){editor();return}
  const all=data.groups.flatMap(g=>g.looks), stars=new Set(data.stars||[]);
  const list=tab==="Favorites"?data.favorites.map(id=>all.find(l=>l.id===id)).filter(Boolean):data.groups.find(g=>g.name===tab).looks;
  $("grid").replaceChildren(...list.map(l=>{
    const b=document.createElement("div");b.className="look"+(l.name===current?" on":"");b.setAttribute("role","button");b.tabIndex=0;b.setAttribute("aria-label",l.name);
    const ic=document.createElement("i"),cls=(l.icon||"").startsWith("mdi:")?"mdi-"+l.icon.slice(4):(FALLBACK[l.effect]||"mdi-palette");
    ic.className="mdi "+(l.id==="off"?"mdi-power":l.id==="normal"?"mdi-home-lightbulb":cls);
    const c=l.id==="off"?"var(--muted)":mainColor(l);ic.style.color=c;ic.style.setProperty("--glow",c.startsWith("var")?"transparent":c+"66");
    const sw0=l.swatch||[];
    if(sw0.length>1){  // paint the glyph in the look's own colors: hard-edged diagonal bands, repeated so it can drift
      const cols=sw0.concat(sw0),n=cols.length,st=cols.map((col,i)=>col+" "+(i*100/n).toFixed(2)+"% "+((i+1)*100/n).toFixed(2)+"%");
      ic.classList.add("multi");ic.style.backgroundImage="linear-gradient(120deg,"+st.join(",")+")"}
    const nm=document.createElement("span");nm.className="nm";nm.textContent=l.name;
    const sw=document.createElement("span");sw.className="sw";(l.swatch||[]).forEach(col=>{const s=document.createElement("span");s.style.background=col;sw.append(s)});
    b.append(ic,nm,sw);
    if(l.id!=="off"&&l.id!=="normal"){const st=document.createElement("button");const on=stars.has(l.id);st.className="star"+(on?" on":"");st.title=on?"Remove from favorites":"Add to favorites";st.setAttribute("aria-label",st.title+": "+l.name);
      st.innerHTML='<i class="mdi '+(on?"mdi-star":"mdi-star-outline")+'"></i>';st.onclick=e=>{e.stopPropagation();star(l)};b.append(st);
      const tu=document.createElement("button");tu.className="tune";tu.title="Change the colors";tu.setAttribute("aria-label","Change the colors: "+l.name);
      tu.innerHTML='<i class="mdi mdi-palette-outline"></i>';tu.onclick=e=>{e.stopPropagation();customize(l)};b.append(tu)}
    if(l.name===current){const lv=document.createElement("span");lv.className="live";lv.textContent="ON";b.append(lv)}
    b.onclick=()=>start(l);b.onkeydown=e=>{if(e.key==="Enter"||e.key===" "){e.preventDefault();start(l)}};return b}));
  const t=$("tonight");t.replaceChildren();
  if(data.tonight){const i=document.createElement("i");i.className="mdi mdi-calendar-star";t.append(i,data.tonight.holiday+" look tonight: "+data.tonight.look);
    if(current!==data.tonight.look){const bk=document.createElement("button");bk.innerHTML='<i class="mdi mdi-calendar-refresh"></i>';bk.append("Back to tonight's look");bk.onclick=backTonight;t.append(bk)}}
  $("hint").textContent=tab==="Favorites"?"Favorites are the looks you star, then the ones picked most. Starred and often-picked looks also come up more on holiday nights.":"";
}
// ---- Custom: any movement with your own colors. Colors are "#rrggbb", "white" (soft white) or a kelvin number.
const DEFAULT_CUSTOM={effect:"chase",colors:["#ff0000","white"],speed:1,reverse:false,block:3};
let custom=null;
function kHex(k){const t=Math.max(1000,Math.min(40000,k))/100;const r=t<=66?255:329.7*Math.pow(t-60,-0.1332),g=t<=66?99.47*Math.log(t)-161.12:288.12*Math.pow(t-60,-0.0755),b=t>=66?255:(t<=19?0:138.52*Math.log(t-10)-305.04);
  return "#"+[r,g,b].map(v=>Math.max(0,Math.min(255,v|0)).toString(16).padStart(2,"0")).join("")}
function norm(c){return Array.isArray(c)?"#"+c.map(v=>Math.max(0,Math.min(255,+v|0)).toString(16).padStart(2,"0")).join(""):c}
function hexOf(c){return c==="white"?"#fff4e6":typeof c==="number"?kHex(c):c}
function fresh(){return JSON.parse(JSON.stringify(DEFAULT_CUSTOM))}
function saveCustom(){try{localStorage.setItem("fx-custom",JSON.stringify(custom))}catch(e){}}
function loadCustom(){if(custom)return;try{custom=JSON.parse(localStorage.getItem("fx-custom"))}catch(e){}if(!custom||!custom.effect||!Array.isArray(custom.colors))custom=fresh()}
function info(id){return (data.effects||[]).find(e=>e.id===id)||{id,name:id,colors:true}}
function customize(l){
  const sp=Number(l.speed??1);
  custom={effect:l.effect==="pattern"?"static":l.effect,colors:(l.colors||[]).map(norm).slice(0,8),speed:Math.abs(sp)||1,reverse:sp<0,block:l.block??3,base:l.id,baseName:l.name};
  saveCustom();pick("Custom");scrollTo(0,0)}
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=text;return e}
function field(label,value){const f=el("div","field"),l=el("div","lbl");l.append(label);if(value!=null){const b=el("b",null,value);l.append(b)}f.append(l);return f}
function editor(){
  loadCustom();$("tonight").replaceChildren();$("hint").textContent="";
  const c=custom,eff=info(c.effect),redo=()=>{saveCustom();editor()};
  const ed=el("section","editor");ed.style.gridColumn="1/-1";
  const hd=el("div","ed-head");hd.append(el("h2",null,"Custom look"));
  if(c.baseName)hd.append(el("span",null,"Starting from "+c.baseName));
  const rs=el("button",null,"Start over");rs.onclick=()=>{custom=fresh();redo()};hd.append(rs);
  const mv=field("Movement"),chips=el("div","chips");
  (data.effects||[]).forEach(e=>{const b=el("button");b.setAttribute("aria-pressed",e.id===c.effect);const i=el("i","mdi "+(FALLBACK[e.id]||"mdi-palette"));b.append(i,e.name);b.onclick=()=>{c.effect=e.id;redo()};chips.append(b)});
  mv.append(chips);
  const cf=field("Colors",c.colors.length+" of 8"),row=el("div","colors");
  c.colors.forEach((col,i)=>{
    const t=el("label","cl"),tx=el("span",null,col==="white"?"W":typeof col==="number"?(Math.round(col/100)/10)+"K":"");
    t.style.background=hexOf(col);t.title=col==="white"?"Soft white (tap to pick a color instead)":typeof col==="number"?col+" K white":"Tap to change";
    const inp=el("input");inp.type="color";inp.value=hexOf(col);inp.setAttribute("aria-label","Color "+(i+1));
    inp.oninput=()=>{c.colors[i]=inp.value;t.style.background=inp.value;tx.textContent="";paint()};inp.onchange=redo;
    t.append(tx,inp);
    if(c.colors.length>1){const x=el("button","x","×");x.title="Remove this color";x.setAttribute("aria-label","Remove color "+(i+1));x.onclick=e=>{e.preventDefault();c.colors.splice(i,1);redo()};t.append(x)}
    row.append(t)});
  const add=(icon,label,val)=>{const b=el("button","add");b.append(el("i","mdi "+icon),label);b.disabled=c.colors.length>=8;b.onclick=()=>{c.colors.push(val());redo()};return b};
  const PICKS=["#ff0000","#00a0ff","#00c040","#ffb000","#a040ff","#ff4fa0"];
  row.append(add("mdi-plus","Color",()=>PICKS.find(p=>!c.colors.includes(p))||"#ff0000"),add("mdi-white-balance-sunny","White",()=>"white"));
  cf.append(row);
  if(!eff.colors)cf.append(el("p","muted",eff.name+" makes its own colors, so these aren't used."));
  else if(!c.colors.length)cf.append(el("p","muted","Add at least one color."));
  const two=el("div","two");
  const sf=field("Speed",c.speed+"×"),sp=el("input");sp.type="range";sp.id="speed";sp.min="0.25";sp.max="4";sp.step="0.25";sp.value=c.speed;
  sp.oninput=()=>{c.speed=+sp.value;sf.querySelector("b").textContent=c.speed+"×"};sp.onchange=saveCustom;
  const rv=el("label","check"),cb=el("input");cb.type="checkbox";cb.checked=!!c.reverse;cb.onchange=()=>{c.reverse=cb.checked;saveCustom()};rv.append(cb,"Run the other way");
  sf.append(sp,rv);
  const bf=field("Bulbs per color",String(c.block)),bl=el("input");bl.type="range";bl.id="block";bl.min="1";bl.max="10";bl.step="1";bl.value=c.block;
  bl.oninput=()=>{c.block=+bl.value;bf.querySelector("b").textContent=c.block;paint()};bl.onchange=saveCustom;bf.append(bl);
  two.append(sf,bf);
  const pv=el("div","prev"),cv=el("canvas");cv.id="cprev";cv.setAttribute("aria-label","Preview of the colors along the eaves");pv.append(cv);
  const go=el("button","go");go.append(el("i","mdi mdi-play"),"Start");go.onclick=startCustom;
  ed.append(hd,mv,cf,two,pv,go);$("grid").replaceChildren(ed);paint();
}
function paint(){
  const cv=$("cprev");if(!cv)return;const c=custom,eff=info(c.effect),dpr=window.devicePixelRatio||1,w=cv.clientWidth,h=cv.clientHeight;
  cv.width=w*dpr;cv.height=h*dpr;const x=cv.getContext("2d");x.scale(dpr,dpr);const n=120,step=w/n,r=Math.max(1.4,Math.min(4.5,step/2.4));
  for(let i=0;i<n;i++){let col;
    if(c.effect==="rainbow")col="hsl("+(i*3)+",100%,55%)";else if(c.effect==="flame")col="hsl("+(5+(i*37%30))+",100%,"+(45+(i*53%20))+"%)";
    else if(!c.colors.length)col="#333";else col=hexOf(c.colors[Math.floor(i/c.block)%c.colors.length]);
    x.shadowColor=col;x.shadowBlur=9;x.fillStyle=col;x.beginPath();x.arc(step*i+step/2,h/2,r,0,Math.PI*2);x.fill()}
}
async function startCustom(){
  const c=custom,eff=info(c.effect);
  if(eff.colors&&!c.colors.length){toast("Add a color first");return}
  const body={effect:c.effect,colors:eff.colors?c.colors:[],speed:c.reverse?-c.speed:c.speed,block:c.block,base:c.base||null};
  toast("Starting…");
  try{const r=await fetch("custom",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.message||("HTTP "+r.status));toast(j.message||"Started")}
  catch(e){toast(e.message||"Couldn't reach the engine")}
}
window.addEventListener("resize",()=>{if(tab==="Custom")paint()});
async function post(path){const r=await fetch(path,{method:"POST"});let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(j.message||("HTTP "+r.status));return j}
async function start(l){
  if(l.confirm&&!confirm(l.confirm))return;
  toast("Starting "+l.name+"…");
  try{toast((await post("looks/"+encodeURIComponent(l.id))).message||"Started")}catch(e){toast(e.message||"Couldn't reach the engine")}
}
async function backTonight(){
  toast("Starting "+data.tonight.look+"…");
  try{toast((await post("tonight")).message||"Started")}catch(e){toast(e.message||"Couldn't reach the engine")}
}
async function star(l){
  try{const j=await post("stars/"+encodeURIComponent(l.id));data=await (await fetch("looks.json",{cache:"no-store"})).json();grid();toast(j.message)}catch(e){toast(e.message)}
}
async function loadLooks(){data=await (await fetch("looks.json",{cache:"no-store"})).json()}
function showK(){$("kv").textContent=$("kelvin").value+" K"} function showB(){$("bv").textContent=$("bright").value+"%"}
$("kelvin").oninput=()=>{dragging="k";showK()};$("bright").oninput=()=>{dragging="b";showB()};
$("kelvin").onchange=async()=>{dragging=null;try{toast((await post("white?kelvin="+$("kelvin").value+"&brightness="+$("bright").value)).message)}catch(e){toast(e.message)}};
$("bright").onchange=async()=>{dragging=null;try{toast((await post("brightness?value="+$("bright").value)).message)}catch(e){toast(e.message)}};
$("off").onclick=async()=>{try{toast((await post("looks/off")).message)}catch(e){toast(e.message)}};
$("white").onclick=async()=>{try{toast((await post("white?kelvin="+$("kelvin").value+"&brightness="+$("bright").value)).message)}catch(e){toast(e.message)}};
function draw(f){
  const c=$("strip"),dpr=window.devicePixelRatio||1,w=c.clientWidth,h=c.clientHeight;c.width=w*dpr;c.height=h*dpr;
  const x=c.getContext("2d");x.scale(dpr,dpr);x.clearRect(0,0,w,h);const n=f.zones.length||120,step=w/n,r=Math.max(1.4,Math.min(4.5,step/2.4));
  f.zones.forEach((col,i)=>{if(col==="#000000")return;x.shadowColor=col;x.shadowBlur=10;x.fillStyle=col;x.beginPath();x.arc(step*i+step/2,h/2,r,0,Math.PI*2);x.fill()});
}
async function poll(){
  try{const f=await (await fetch("frame.json",{cache:"no-store"})).json();
    if(version&&f.v&&f.v!==version){location.reload();return}  // the engine was updated: get the new page
    version=version||f.v;draw(f);
    const was=current;current=f.look;const now=$("now");now.replaceChildren();const b=document.createElement("b");b.textContent=f.look;
    now.append(b,(f.effect?" · "+f.effect:"")+(f.fps?" · "+f.fps+" fps":""));
    $("white").classList.toggle("on",f.look==="Normal (white)");$("off").classList.toggle("on",f.look==="Lights off");
    if(dragging!=="k"&&f.kelvin&&document.activeElement!==$("kelvin")){$("kelvin").value=f.kelvin;showK()}
    if(dragging!=="b"&&f.brightness&&document.activeElement!==$("bright")){$("bright").value=f.brightness;showB()}
    if(data&&was!==current&&tab!=="Custom")grid()}catch(e){$("now").textContent="Engine not answering"}
  setTimeout(poll,document.hidden?3000:250);
}
window.addEventListener("hashchange",()=>{const h=decodeURIComponent(location.hash.slice(1));if(data&&names().includes(h)&&h!==tab){tab=h;tabs();grid()}});
async function refresh(){try{await loadLooks();if(tab!=="Custom")grid()}catch(e){}}  // tonight's look changes at midnight
setInterval(refresh,300000);document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh()});
(async()=>{await loadLooks();tabs();grid();poll()})();
</script></body></html>
"""


# Changes whenever the page changes; open pages compare it and reload themselves after an update.
PAGE_VERSION = __import__("hashlib").sha256(PAGE.encode("utf-8")).hexdigest()[:10]


def start_http(widget, port, action_hosts):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        server_version = "eave_fx"

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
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
            if action_hosts and self.client_address[0] not in action_hosts:
                log.warning("refused %s from %s", path, self.client_address[0])
                return self._send(403, {"message": "Buttons aren't allowed from this address (FX_HTTP_ACTION_HOSTS)."})
            try:
                if path.startswith("/actions/") or path.startswith("/looks/"):
                    code, msg = widget.start(path.split("/", 2)[2])
                elif path == "/custom":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 8192:
                        raise ValueError("body too large")
                    code, msg = widget.custom(json.loads(self.rfile.read(n) or b"{}"))
                elif path.startswith("/stars/"):
                    code, msg = widget.star(path[len("/stars/"):])
                elif path == "/tonight":
                    code, msg = widget.tonight()
                elif path == "/white":
                    code, msg = widget.white(q.get("kelvin"), q.get("brightness"))
                elif path == "/brightness":
                    code, msg = widget.level(q.get("value", "80"))
                else:
                    code, msg = 404, "not found"
            except (TypeError, ValueError) as exc:
                code, msg = 400, f"Bad value: {exc}"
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
            start_mqtt(engine, a, looks, state)
        elif a.mode == "homeassistant":
            p.error("homeassistant mode needs MQTT (--mqtt-host / MQTT_HOST)")
        else:
            log.info("no MQTT_HOST: web page only (no Home Assistant entities)")
        if a.http_port:
            links = json.loads(a.links) if a.links.strip() else []
            hosts = {h.strip() for h in a.action_hosts.split(",") if h.strip()}
            start_http(Widget(engine, looks, links, a.public_url, state), a.http_port, hosts)
        elif not a.mqtt_host:
            p.error("nothing to do: set MQTT_HOST and/or FX_HTTP_PORT")
        await task

    try:
        asyncio.run(runner())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
