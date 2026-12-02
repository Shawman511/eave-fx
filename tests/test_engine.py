"""Tests that need no light: looks, calendar, effects, crossfade, direct mode, HTTP."""
import datetime
import json
import os
import sys
import time
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import eave_fx as fx  # noqa: E402

LOOKS = os.path.join(ROOT, "looks.yaml")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    # The engine talks UDP to the light; nothing answers in tests.
    monkeypatch.setattr(fx, "query_power", lambda host, timeout=1.5: True)
    monkeypatch.setattr(fx, "read_strip", lambda host, timeout=0.6: None)
    monkeypatch.setattr(fx, "query_zone_count", lambda host, timeout=2.0: 120)


def engine(**kw):
    return fx.Engine("127.0.0.1", zones=120, fps=12, default_dark=[22, 30], **kw)


def test_looks_file_loads_and_is_consistent():
    looks = fx.Looks(LOOKS)
    assert looks.error is None
    assert len(looks.looks) >= 50
    ids = [l["id"] for l in looks.looks]
    assert len(ids) == len(set(ids)), "look ids must be unique"
    for l in looks.looks:
        assert l["effect"] in fx.EFFECTS, l
    for fav in looks.favorites:
        assert looks.find(fav), fav
    for entry in looks.calendar:
        for lid in entry["looks"]:
            assert looks.find(lid), (entry["name"], lid)


@pytest.mark.parametrize("day,holiday", [
    ("2026-12-01", "Christmas"), ("2026-12-26", "Christmas"), ("2026-12-31", "New Year"),
    ("2027-01-01", "New Year"), ("2027-01-02", None), ("2027-03-28", "Easter"),   # Easter 2027
    ("2026-11-26", "Thanksgiving"), ("2026-11-23", "Thanksgiving"), ("2026-10-31", "Halloween"),
    ("2026-08-01", None),
])
def test_holiday_calendar(day, holiday):
    name, look = fx.Looks(LOOKS).tonight(datetime.date.fromisoformat(day))
    assert name == holiday
    assert (look is not None) == (holiday is not None)


def test_holiday_looks_take_turns():
    looks = fx.Looks(LOOKS)
    nights = {looks.tonight(datetime.date(2026, 12, d))[1]["id"] for d in range(1, 11)}
    assert len(nights) > 5


@pytest.mark.parametrize("name", sorted(fx.EFFECTS))
def test_every_effect_stays_in_range(name):
    eff = fx.EFFECTS[name](120, {"effect": name, "colors": [[255, 0, 0], "white", 2700], "brightness": 80})
    for n in range(36):
        frame = eff.frame(n / 12, 1 / 12)
        assert len(frame) == 120
        for _h, s, v, k in frame:
            assert 0 <= s <= 1.0001 and 0 <= v <= 1.0001 and 1500 <= k <= 9000


def test_dark_zones_stay_dark_and_crossfade_blends():
    e = engine(crossfade=1.0)
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    e.handle({"effect": "static", "colors": [[0, 0, 255]], "brightness": 60})
    e.render_once()
    blue = e.last_frame[0]
    assert e.last_frame[22][2] == 0 and e.last_frame[30][2] == 0
    e.handle({"effect": "static", "colors": [[255, 0, 0]], "brightness": 60})
    time.sleep(0.5)
    e.render_once()
    mid = e.last_frame[0]
    assert mid[0] != blue[0] and abs(mid[0]) > 0.01, "half way through the crossfade the hue is in between"
    time.sleep(0.7)
    e.render_once()
    assert e.last_frame[0][0] < 0.01 or e.last_frame[0][0] > 0.99, "after the crossfade it is red"
    assert e.last_frame[22][2] == 0


def test_direct_mode_starts_looks_and_brightness_restarts():
    e = engine()
    sent = []
    e.sock = type("S", (), {"sendto": lambda self, pkt, addr: sent.append(pkt)})()
    looks = fx.Looks(LOOKS)
    assert fx.start_look(e, looks, looks.find("christmas_meteor"))
    assert e.cmd["effect"] == "meteor" and e.cmd["name"] == "Christmas meteor"
    assert fx.current_look_name(e, looks) == "Christmas meteor"
    e.set_brightness(40)
    assert e.cmd["brightness"] == 40
    fx.start_look(e, looks, looks.find("normal"))
    assert e.cmd["colors"] == [2700] and fx.current_look_name(e, looks) == "Normal (white)"
    fx.start_look(e, looks, looks.find("off"))
    assert e.cmd is None
    assert any(struct_type(p) == fx.SET_LIGHT_POWER for p in sent)


def test_homeassistant_mode_publishes_a_request():
    e = engine()
    e.mode = "homeassistant"
    asked = []
    e.request = lambda payload: asked.append(payload) or True
    looks = fx.Looks(LOOKS)
    assert fx.start_look(e, looks, looks.find("candy_cane_chase"))
    assert asked[0]["script"] == "eave_fx" and asked[0]["variables"]["name"] == "Candy cane chase"
    assert e.cmd is None, "in homeassistant mode Home Assistant starts the look"


def struct_type(pkt):
    return int.from_bytes(pkt[32:34], "little")


def test_http_endpoints():
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    srv = fx.start_http(fx.Widget(e, looks), 18799, set())
    try:
        base = "http://127.0.0.1:18799"
        assert b"<title>Eave lights</title>" in urllib.request.urlopen(base + "/").read()
        groups = json.loads(urllib.request.urlopen(base + "/looks.json").read())["groups"]
        assert sum(len(g["looks"]) for g in groups) == len(looks.all)
        req = urllib.request.Request(base + "/looks/candy_cane_chase", method="POST")
        assert json.loads(urllib.request.urlopen(req).read())["message"].startswith("Started")
        widget = json.loads(urllib.request.urlopen(base + "/dashboard.json").read())
        assert widget["status"] in ("ok", "warn") and widget["actions"]
        frame = json.loads(urllib.request.urlopen(base + "/frame.json").read())
        assert frame["look"] == "Candy cane chase"
    finally:
        srv.shutdown()


def test_action_hosts_are_enforced():
    e = engine()
    srv = fx.start_http(fx.Widget(e, fx.Looks(LOOKS)), 18798, {"10.9.9.9"})
    try:
        req = urllib.request.Request("http://127.0.0.1:18798/looks/off", method="POST")
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        assert err.value.code == 403
    finally:
        srv.shutdown()
