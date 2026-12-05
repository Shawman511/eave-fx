"""Tests that need no light: looks, calendar, effects, crossfade, direct mode, HTTP."""
import datetime
import json
import struct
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
    sent.clear()
    fx.start_look(e, looks, looks.find("normal"))
    assert e.cmd is None and e.white_on and fx.current_look_name(e, looks) == "Normal (white)"
    assert fx.SET_COLOR in [struct_type(p) for p in sent], "white is one whole-strip SetColor"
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
        assert sum(len(g["looks"]) for g in groups) == len(looks.looks)  # built-ins are buttons, not tiles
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


# --------------------------------------------------------------------- stars, picks, holiday draw, white

def test_stars_and_picks_are_saved(tmp_path):
    path = str(tmp_path / "state.json")
    st = fx.State(path)
    assert st.toggle_star("icy_twinkle") is True
    st.pick("candy_cane_chase")
    st.pick("candy_cane_chase")
    again = fx.State(path)
    assert again.starred("icy_twinkle") and again.picks("candy_cane_chase") == 2
    assert again.weight("icy_twinkle") == 6 and again.weight("candy_cane_chase") == 3
    assert again.toggle_star("icy_twinkle") is False


def test_favorites_stars_then_most_picked_then_defaults(tmp_path):
    looks = fx.Looks(LOOKS)
    st = fx.State(str(tmp_path / "s.json"))
    st.toggle_star("flame")
    for _ in range(3):
        st.pick("rainbow")
    st.pick("meteor")  # one pick isn't enough to be a favorite
    favs = st.favorites(looks)
    assert favs[:2] == ["flame", "rainbow"] and "meteor" not in favs
    assert len(favs) == 8 and favs[-1] == "off"


def test_hand_picks_are_counted_once():
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    picked = []
    e.on_pick = lambda cmd: picked.append(cmd["name"])
    fx.start_look(e, looks, looks.find("candy_cane_chase"))
    e.set_brightness(40)                                           # restarting the look isn't a new pick
    fx.start_look(e, looks, looks.find("christmas_meteor"), manual=False)  # the calendar isn't a pick
    assert picked == ["Candy cane chase"]
    assert "src" not in e.cmd, "src isn't kept, so a resume after restart doesn't count again"


def test_holiday_draw_is_weighted_stable_and_avoids_repeats(tmp_path):
    import datetime
    looks = fx.Looks(LOOKS)
    st = fx.State(str(tmp_path / "s.json"))
    day = datetime.date(2026, 12, 10)
    first = st.tonight(looks, day)[1]["id"]
    st.toggle_star("icy_twinkle")
    assert st.tonight(looks, day)[1]["id"] == first, "tonight's look stays put once drawn"
    nights = [st.tonight(looks, day + datetime.timedelta(days=d))[1]["id"] for d in range(1, 16)]
    assert all(a != b for a, b in zip(nights, nights[1:])), "never the same two nights running"
    for _ in range(10):
        st.pick("candy_cane_chase")
    st.data["nights"] = []
    many = [st.tonight(looks, datetime.date(2026, 11, 28) + datetime.timedelta(days=d))[1]["id"] for d in range(28)]
    assert many.count("candy_cane_chase") > 28 / 12, "picked and starred looks come up more often"
    assert st.tonight(looks, datetime.date(2026, 8, 1)) == (None, None)


def test_white_and_brightness_direct_mode():
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    sent = []
    e.sock = type("S", (), {"sendto": lambda self, pkt, addr: sent.append(pkt)})()
    assert fx.set_white(e, 4000, 60)
    assert e.cmd is None and e.white_on and e.white_k == 4000 and e.brightness == 60
    color = [p for p in sent if struct_type(p) == fx.SET_COLOR][-1]
    assert color[36:45] == struct.pack("<BHHHH", 0, 0, 0, int(0.6 * 65535), 4000)
    sent.clear()
    assert fx.set_level(e, 30) and e.white_on
    assert struct.unpack("<H", [p for p in sent if struct_type(p) == fx.SET_COLOR][-1][41:43])[0] == int(0.3 * 65535)


def test_white_and_brightness_homeassistant_mode():
    e = engine()
    e.mode = "homeassistant"
    asked = []
    e.request = lambda payload: asked.append(payload) or True
    fx.set_white(e, 3000, 70)
    fx.set_level(e, 40)  # nothing streaming: Home Assistant's white look gets the new brightness
    e.cmd = {"effect": "chase", "brightness": 50}
    fx.set_level(e, 20)
    assert asked == [{"script": "eave_white", "variables": {"kelvin": 3000, "brightness": 70}},
                     {"script": "eave_white", "variables": {"kelvin": 3000, "brightness": 40}},
                     {"script": "brightness", "variables": {"value": 20}}]


def test_http_stars_white_brightness(tmp_path):
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    srv = fx.start_http(fx.Widget(e, looks, state=fx.State(str(tmp_path / "s.json"))), 18797, set())
    try:
        base = "http://127.0.0.1:18797"

        def post(p):
            return json.loads(urllib.request.urlopen(urllib.request.Request(base + p, method="POST")).read())["message"]
        assert "added to favorites" in post("/stars/flame")
        data = json.loads(urllib.request.urlopen(base + "/looks.json").read())
        assert data["stars"] == ["flame"] and data["favorites"][0] == "flame"
        assert "normal" not in data["favorites"] and "off" not in data["favorites"]
        assert post("/white?kelvin=5000&brightness=55") == "White, 5000 K."
        frame = json.loads(urllib.request.urlopen(base + "/frame.json").read())
        assert frame["kelvin"] == 5000 and frame["brightness"] == 55 and frame["look"] == "Normal (white)"
        assert post("/brightness?value=25") == "Brightness 25%."
    finally:
        srv.shutdown()


def test_offline_light_is_not_reported_as_white(monkeypatch):
    e = engine()
    looks = fx.Looks(LOOKS)
    assert fx.current_look_name(e, looks, None) == "Not answering"
    assert fx.current_look_name(e, looks, True) == "Normal (white)"
    assert fx.current_look_name(e, looks, False) == "Lights off"
    monkeypatch.setattr(fx, "query_power", lambda host, timeout=1.5: None)
    w = fx.Widget(e, looks)
    assert w.frame()["look"] == "Not answering"


# --------------------------------------------------------------------- custom looks

def test_custom_look_is_checked():
    looks = fx.Looks(LOOKS)
    look = fx.custom_look({"effect": "wave", "colors": ["#00a0ff", "white", 2700, [255, 0, 0]], "speed": -2,
                           "block": 4, "base": "candy_cane_waves"}, looks)
    assert look["colors"] == [[0, 160, 255], "white", 2700, [255, 0, 0]]
    assert look["speed"] == -2 and look["block"] == 4 and look["name"] == "Candy cane waves (custom)"
    assert fx.custom_look({"effect": "rainbow"})["name"] == "Custom rainbow"
    for bad in ({"effect": "nope"}, {"effect": "chase", "colors": ["red"]}, {"effect": "chase", "colors": ["#fff"]},
                {"effect": "chase", "colors": ["#ff0000"] * 9}, "chase"):
        with pytest.raises(ValueError):
            fx.custom_look(bad, looks)
    assert fx.custom_look({"effect": "chase", "speed": 99, "block": 0})["speed"] == 5.0
    assert all(e["id"] in fx.EFFECTS for e in fx.EFFECT_INFO)


def test_http_custom_direct_and_homeassistant(tmp_path):
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    picked = []
    e.on_pick = lambda cmd: picked.append(cmd["name"])
    srv = fx.start_http(fx.Widget(e, looks, state=fx.State(str(tmp_path / "s.json"))), 18796, set())
    try:
        base = "http://127.0.0.1:18796"

        def custom(body):
            req = urllib.request.Request(base + "/custom", data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json"})
            return json.loads(urllib.request.urlopen(req).read())["message"]
        assert custom({"effect": "chase", "colors": ["#00a0ff", "white"], "speed": 1.5, "block": 2,
                       "base": "candy_cane_chase"}) == "Started Candy cane chase (custom)."
        assert e.cmd["effect"] == "chase" and e.cmd["colors"] == [[0, 160, 255], "white"] and e.cmd["block"] == 2
        assert picked == [], "a custom look isn't a pick of the look it started from"
        frame = json.loads(urllib.request.urlopen(base + "/frame.json").read())
        assert frame["look"] == "Candy cane chase (custom)"
        data = json.loads(urllib.request.urlopen(base + "/looks.json").read())
        assert data["effects"] and any("colors" in l for g in data["groups"] for l in g["looks"])
        with pytest.raises(urllib.error.HTTPError) as err:
            custom({"effect": "chase", "colors": ["blue"]})
        assert err.value.code == 400

        e.mode = "homeassistant"
        asked = []
        e.request = lambda payload: asked.append(payload) or True
        custom({"effect": "twinkle", "colors": ["#ff0000"], "speed": 1})
        assert asked == [{"script": "eave_fx", "variables": {"effect": "twinkle", "colors": [[255, 0, 0]], "block": 3,
                                                             "speed": 1.0, "name": "Custom twinkle"}}]
    finally:
        srv.shutdown()


def test_white_blanks_dark_zones_only_after_the_fade():
    """A zone change while the strip fades into white turns its white LEDs off, so the dark
    zones are blanked once the fade is over, and not at all if another look starts first."""
    e = engine()
    sent = []
    e.sock = type("S", (), {"sendto": lambda self, pkt, addr: sent.append((time.monotonic(), pkt))})()
    e.white_fade = 0.1
    t0 = time.monotonic()
    e.handle({"effect": "white", "kelvin": 3000, "brightness": 70})
    assert not [p for _, p in sent if struct_type(p) == fx.SET_COLOR_ZONES], "nothing per zone during the fade"
    time.sleep(1.0)
    zones = [(t, p) for t, p in sent if struct_type(p) == fx.SET_COLOR_ZONES]
    assert [(p[36], p[37]) for _, p in zones] == [(22, 22), (30, 30)]
    assert all(t - t0 >= 0.1 + 0.6 for t, _ in zones)
    sent.clear()
    e.handle({"effect": "white", "kelvin": 3000})
    e.handle({"effect": "chase", "colors": [[255, 0, 0]]})
    time.sleep(1.0)
    assert not [p for _, p in sent if struct_type(p) == fx.SET_COLOR_ZONES] and not e.white_on
    assert fx.zone_runs([5, 1, 2, 3, 7]) == [(1, 3), (5, 5), (7, 7)]


def test_http_back_to_tonights_look(tmp_path):
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    picked = []
    e.on_pick = lambda cmd: picked.append(cmd["name"])
    w = fx.Widget(e, looks, state=fx.State(str(tmp_path / "s.json")))
    tonight = {"look": looks.find("candy_cane_chase")}
    w.state.tonight = lambda looks, day=None: ("Christmas", tonight["look"]) if tonight["look"] else (None, None)
    srv = fx.start_http(w, 18797, set())
    try:
        base = "http://127.0.0.1:18797"

        def post(path):
            req = urllib.request.Request(base + path, method="POST")
            return json.loads(urllib.request.urlopen(req).read())["message"]
        post("/looks/normal")
        picked.clear()
        assert post("/tonight") == "Back to Candy cane chase."
        assert e.cmd["name"] == "Candy cane chase"
        assert picked == [], "going back to tonight's look isn't a hand pick"
        assert "Back to tonight's look" in urllib.request.urlopen(base + "/").read().decode()
        tonight["look"] = None
        with pytest.raises(urllib.error.HTTPError) as err:
            post("/tonight")
        assert err.value.code == 404
    finally:
        srv.shutdown()


class FakeMQTT:
    """Stands in for paho's Client: records subscriptions and publishes."""
    def __init__(self, *a, **kw):
        self.subs, self.pubs = [], []

    def subscribe(self, topic):
        self.subs.append(topic)

    def publish(self, topic, payload=None, retain=False):
        self.pubs.append((topic, payload))

    def __getattr__(self, name):  # will_set, connect_async, loop_start, unsubscribe, ...
        return lambda *a, **kw: None


def fake_mqtt(monkeypatch, e, tmp_path):
    import types
    mod = types.ModuleType("paho.mqtt.client")
    mod.Client = FakeMQTT
    mod.CallbackAPIVersion = types.SimpleNamespace(VERSION2=2)
    pkg, sub = types.ModuleType("paho"), types.ModuleType("paho.mqtt")
    pkg.mqtt, sub.client = sub, mod
    monkeypatch.setitem(sys.modules, "paho", pkg)
    monkeypatch.setitem(sys.modules, "paho.mqtt", sub)
    monkeypatch.setitem(sys.modules, "paho.mqtt.client", mod)
    args = types.SimpleNamespace(topic="eaves/fx", mqtt_user="", mqtt_password="", mqtt_host="h", mqtt_port=1883,
                                 public_url="")
    c = fx.start_mqtt(e, args, fx.Looks(LOOKS), fx.State(str(tmp_path / "s.json")))
    ok = types.SimpleNamespace(is_failure=False)
    return c, lambda: c.on_connect(c, None, None, ok, None)


def test_mqtt_reconnect_does_not_replay_the_retained_look(monkeypatch, tmp_path):
    """Only a fresh start resumes the retained look. After a broker reconnect it would be our own
    state, and replaying it could switch on a strip Home Assistant turned off meanwhile."""
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    c, connect = fake_mqtt(monkeypatch, e, tmp_path)
    connect()
    assert "eaves/fx/state" in c.subs, "first connect: pick up the look from before a restart"
    c.subs.clear()
    connect()  # broker reconnect, strip idle
    assert "eaves/fx/state" not in c.subs
    assert ("eaves/fx/state", json.dumps({"effect": "off"})) in c.pubs

    e2 = engine()
    e2.sock = type("S", (), {"sendto": lambda *a: None})()
    e2.white_fade = 0.0
    e2.handle({"effect": "white", "kelvin": 3000, "brightness": 50})
    c2, connect2 = fake_mqtt(monkeypatch, e2, tmp_path)
    connect2()
    assert "eaves/fx/state" not in c2.subs, "white is on: nothing to resume"
    state = [json.loads(p) for t, p in c2.pubs if t == "eaves/fx/state"][-1]
    assert state["effect"] == "white" and state["kelvin"] == 3000 and state["brightness"] == 50


def test_white_is_not_overwritten_by_a_frame_in_flight():
    import threading
    e = engine(crossfade=0)
    sent = []
    def send(self, pkt, addr):  # sending a frame takes a moment, so white could slip in between
        if struct_type(pkt) == fx.SET_EXTENDED_COLOR_ZONES:
            time.sleep(0.05)
        sent.append(struct_type(pkt))
    e.sock = type("S", (), {"sendto": send})()
    e.handle({"effect": "chase", "colors": [[255, 0, 0]], "brightness": 80})
    slow = e.effect.frame
    e.effect.frame = lambda t, dt: (time.sleep(0.2), slow(t, dt))[1]
    sent.clear()
    r = threading.Thread(target=e.render_once)
    r.start()
    time.sleep(0.05)
    e.handle({"effect": "white", "kelvin": 2700, "brightness": 80})
    r.join()
    assert fx.SET_COLOR in sent
    assert fx.SET_EXTENDED_COLOR_ZONES not in sent[sent.index(fx.SET_COLOR):], "no old frame after white"


def test_overlay_puts_a_still_look_back_and_skips_dark_zones(monkeypatch):
    e = engine()
    sent = []
    e.sock = type("S", (), {"sendto": lambda self, pkt, addr: sent.append(pkt)})()
    red = [(0.0, 1.0, 0.5, 3500)] * 120
    monkeypatch.setattr(fx, "read_strip", lambda host, timeout=0.6: red)
    e.handle_overlay({"zones": [0, 1, 2, 22], "color": "white", "seconds": 0.05})
    assert e.overlay[0] == {0, 1, 2}, "dark zone 22 is never lit"
    e.render_once()
    time.sleep(0.1)
    sent.clear()
    e.render_once()
    assert sent == [fx.set_extended_color_zones(0, [fx.to_hsbk(*red[0])] * 3, 400, 1)], "zones put back"

    e2 = engine()
    sent2 = []
    e2.sock = type("S", (), {"sendto": lambda self, pkt, addr: sent2.append(struct_type(pkt))})()
    e2.white_fade = 0.0
    e2.handle({"effect": "white", "kelvin": 2700, "brightness": 80, "dark": [5]})
    e2.handle_overlay({"zones": [4, 5, 6], "color": "white", "seconds": 300})
    assert e2.overlay[0] == {4, 6}, "white's own dark zones count"
    sent2.clear()
    e2.handle_overlay({"clear": True})
    assert fx.SET_COLOR in sent2, "white is set again (the overlay's zone writes dropped the white LEDs)"


def test_custom_color_value_sets_brightness():
    f = fx.Static(3, {"colors": [[0, 0, 0], [128, 0, 0], [255, 0, 0]], "block": 1, "brightness": 80}).frame(0, 0.1)
    assert f[0][2] == 0, "black stays off"
    assert abs(f[1][2] - 0.8 * 128 / 255) < 1e-6 and abs(f[2][2] - 0.8) < 1e-6


def test_reversed_meteor_lights_the_strip():
    m = fx.Meteor(120, {"colors": [[255, 0, 0]], "speed": -1, "brightness": 80})
    lit = 0
    for i in range(60):
        lit = max(lit, sum(1 for z in m.frame(i / 12, 1 / 12) if z[2] > 0.1))
    assert lit > 5, "meteors come in from the far end"
    assert len(m.meteors) < 10, "meteors are removed once they pass the near end"


def test_direct_mode_look_button_answers_right_away():
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    w = fx.Widget(e, fx.Looks(LOOKS))
    t = time.monotonic()
    assert w.start("candy_cane_chase")[0] == 200
    assert time.monotonic() - t < 1.0
