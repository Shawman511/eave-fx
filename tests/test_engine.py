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
                {"effect": "chase", "colors": ["#ff0000"] * 13}, "chase"):
        with pytest.raises(ValueError):
            fx.custom_look(bad, looks)
    assert fx.custom_look({"effect": "chase", "speed": 99, "block": 0})["speed"] == 10.0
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


def fake_mqtt(monkeypatch, e, tmp_path, sched=None):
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
    if sched is not None:
        c = fx.start_mqtt(e, args, sched.looks, sched.state, sched)
    else:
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


def quiet(e):
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    return e


def test_live_speed_change_keeps_the_chase_where_it_is():
    e = quiet(engine(crossfade=0))
    e.handle({"effect": "chase", "colors": [[255, 0, 0], [0, 0, 255]], "speed": 1, "block": 3})
    e.t0 -= 2.0  # 2 s into the look
    before = e.effect.frame(time.monotonic() - e.t0, 0)
    since, eff = e.since, e.effect
    e.tweak({"speed": 3})
    after = e.effect.frame(time.monotonic() - e.t0, 0)
    assert e.effect is eff and e.since == since, "same effect, no restart"
    same = sum(abs(a[0] - b[0]) < 0.02 for a, b in zip(before, after))
    assert same > 110, "a speed change doesn't jump the pattern"
    e.tweak({"speed": -3})  # reverse too
    rev = e.effect.frame(time.monotonic() - e.t0, 0)
    assert sum(abs(a[0] - b[0]) < 0.02 for a, b in zip(after, rev)) > 110


def test_tweak_changes_colors_and_brightness_live_and_a_new_movement_restarts():
    e = quiet(engine())
    looks = fx.Looks(LOOKS)
    fx.start_look(e, looks, looks.find("candy_cane_chase"))
    eff = e.effect
    e.tweak({"colors": [[0, 255, 0]], "brightness": 40})
    assert e.effect is eff and e.effect.pal[0][0] == pytest.approx(1 / 3, abs=0.01) and e.effect.bri == 0.4
    assert e.cmd["name"] == "Candy cane chase (custom)" and e.brightness == 40
    assert e.last_on["colors"] == [[0, 255, 0]]
    e.tweak({"effect": "twinkle"})
    assert isinstance(e.effect, fx.Twinkle) and e.cmd["colors"] == [[0, 255, 0]], "colors carry over"
    assert e.cmd["name"] == "Candy cane chase (custom)"
    e.handle({"effect": "stop"})
    with pytest.raises(ValueError):
        e.tweak({"speed": 2})
    e.tweak({"effect": "flame"})
    assert isinstance(e.effect, fx.Flame) and e.cmd["name"] == "Custom flame"


def test_blend_turns_blocks_into_a_gradient():
    crisp = fx.Static(8, {"colors": [[255, 0, 0], [0, 0, 255]], "block": 4})
    smooth = fx.Static(8, {"colors": [[255, 0, 0], [0, 0, 255]], "block": 4, "blend": 1})
    assert crisp.frame(0, 0)[2][0] == 0, "crisp: still red half way through the block"
    assert 0.7 < smooth.frame(0, 0)[2][0] < 0.95, "blend 1: half way from red to blue"


def test_shuffle_and_every_effect_take_live_color_changes():
    for name, cls in fx.EFFECTS.items():
        eff = cls(60, {"colors": [[255, 0, 0], [0, 255, 0], [0, 0, 255], "white"], "speed": 2})
        for n in range(5):
            eff.frame(n / 12, 1 / 12)
        eff.update({"colors": [[255, 0, 0]], "speed": 0.1, "block": 7, "blend": 0.5, "brightness": 30})
        for n in range(5, 30):
            for _h, s, v, _k in eff.frame(n / 12, 1 / 12):
                assert 0 <= s <= 1.0001 and 0 <= v <= 1.0001, name


def test_tweak_input_is_checked():
    assert fx.clean_tweak({"speed": 0, "block": 99, "blend": 3, "brightness": 0}) == \
        {"speed": 0.02, "block": fx.MAX_BLOCK, "blend": 1.0, "brightness": 1}
    assert fx.clean_tweak({"speed": -40})["speed"] == -fx.MAX_SPEED
    for bad in ({"effect": "nope"}, {"colors": []}, {"colors": ["#12"]}, []):
        with pytest.raises(ValueError):
            fx.clean_tweak(bad)
    assert fx.clean_tweak({"effect": "rainbow", "colors": []}) == {"effect": "rainbow"}


def post_json(base, path, body=None):
    req = urllib.request.Request(base + path, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read())["message"]


def test_http_live_tweak_my_looks_and_settings(tmp_path):
    e = quiet(engine(crossfade=0))
    looks = fx.Looks(LOOKS)
    path = str(tmp_path / "s.json")
    srv = fx.start_http(fx.Widget(e, looks, state=fx.State(path)), 18793, set())
    try:
        base = "http://127.0.0.1:18793"
        post_json(base, "/tweak", {"effect": "chase", "colors": ["#ff0000", "white"], "speed": 0.5})
        assert e.cmd["effect"] == "chase" and e.cmd["speed"] == 0.5
        frame = json.loads(urllib.request.urlopen(base + "/frame.json").read())
        assert frame["cmd"]["colors"] == [[255, 0, 0], "white"], "the page can load what's on into the editor"
        post_json(base, "/tweak", {"speed": 6, "blend": 1})
        assert e.cmd["speed"] == 6 and e.effect.blend == 1

        assert post_json(base, "/mylooks", {"name": "Porch party", "effect": "chase", "colors": ["#ff0000", "white"],
                                            "speed": 6, "blend": 1}) == "Saved Porch party to My looks."
        assert e.cmd["name"] == "Porch party"
        data = json.loads(urllib.request.urlopen(base + "/looks.json").read())
        mine = data["groups"][0]
        assert mine["name"] == "My looks" and mine["looks"][0]["id"] == "my-porch-party"
        assert data["limits"]["colors"] == 12 and data["settings"]["dark"] == [22, 30]
        e.handle({"effect": "stop"})
        post_json(base, "/looks/my-porch-party")
        assert e.cmd["name"] == "Porch party" and e.cmd["blend"] == 1 and e.cmd["speed"] == 6
        with pytest.raises(urllib.error.HTTPError) as err:
            post_json(base, "/mylooks", {"effect": "chase", "colors": ["#ff0000"]})
        assert err.value.code == 400, "a saved look needs a name"

        post_json(base, "/settings", {"dark": [1, 2, 500], "crossfade": 2.5, "white_k": 3000})
        assert e.default_dark == [1, 2] and e.dark == {1, 2} and e.crossfade == 2.5 and e.white_k == 3000
        saved = fx.State(path)
        assert saved.data["settings"]["dark"] == [1, 2] and saved.data["mine"][0]["name"] == "Porch party"
        e2 = quiet(engine())
        e2.apply_settings(saved.data["settings"])
        assert e2.default_dark == [1, 2] and e2.crossfade == 2.5

        assert post_json(base, "/mylooks/my-porch-party/delete") == "Deleted."
        assert not fx.State(path).data["mine"]
    finally:
        srv.shutdown()


def test_resume_brings_back_the_last_look_even_after_a_restart(tmp_path):
    e = quiet(engine())
    state = fx.State(str(tmp_path / "s.json"))
    e.on_last = state.set_last_on
    assert not e.resume(), "nothing has been on yet"
    e.handle({"effect": "twinkle", "colors": [[255, 0, 0]], "name": "Red twinkle"})
    e.handle({"effect": "stop"})
    assert e.resume() and e.cmd["name"] == "Red twinkle"
    e.white_fade = 0
    e.handle({"effect": "white", "kelvin": 3200, "brightness": 60})
    e.handle({"effect": "stop"})
    e2 = quiet(engine())
    e2.white_fade = 0
    e2.last_on = fx.State(str(tmp_path / "s.json")).data["last_on"]
    assert e2.resume() and e2.white_on and e2.white_k == 3200 and e2.white_b == 60


def test_mqtt_resume_topic(monkeypatch, tmp_path):
    e = quiet(engine())
    c, connect = fake_mqtt(monkeypatch, e, tmp_path)
    connect()
    assert "eaves/fx/resume" in c.subs
    e.handle({"effect": "meteor", "colors": [[0, 0, 255]], "name": "Blue meteor"})
    e.handle({"effect": "stop"})
    msg = type("M", (), {"topic": "eaves/fx/resume", "payload": b"", "retain": False})()
    c.on_message(c, None, msg)
    assert e.cmd["name"] == "Blue meteor"


def mqtt_msg(c, topic, payload):
    msg = type("M", (), {"topic": "eaves/fx/" + topic, "payload": payload.encode(), "retain": False})()
    c.on_message(c, None, msg)


def test_home_assistant_gets_the_engines_controls(monkeypatch, tmp_path):
    """The engine is in charge; Home Assistant gets a light, speed, fade, dark zones and resume."""
    e = quiet(engine(crossfade=0))
    e.white_fade = 0
    c, connect = fake_mqtt(monkeypatch, e, tmp_path)
    connect()
    topics = [t for t, _ in c.pubs]
    for kind in ("light/eave_fx/light", "number/eave_fx/speed", "number/eave_fx/crossfade", "text/eave_fx/dark",
                 "button/eave_fx/resume"):
        assert f"homeassistant/{kind}/config" in topics, kind
    light_cfg = json.loads(dict(c.pubs)["homeassistant/light/eave_fx/light/config"])
    assert "Candy cane chase" in light_cfg["effect_list"] and "Lights off" not in light_cfg["effect_list"]
    settings = json.loads([p for t, p in c.pubs if t == "eaves/fx/settings"][-1])
    assert settings["dark"] == [22, 30] and settings["dark_text"] == "22, 30"

    mqtt_msg(c, "light/set", json.dumps({"state": "ON", "effect": "Candy cane chase", "brightness": 40}))
    assert e.cmd["name"] == "Candy cane chase" and e.cmd["brightness"] == 40
    mqtt_msg(c, "speed/set", "1")
    assert e.cmd["name"] == "Candy cane chase", "the same speed keeps the look's name"
    mqtt_msg(c, "speed/set", "3")
    assert e.cmd["speed"] == 3
    mqtt_msg(c, "light/set", json.dumps({"state": "OFF"}))
    assert e.cmd is None
    mqtt_msg(c, "light/set", json.dumps({"state": "ON"}))
    assert e.cmd["effect"] == "chase" and e.cmd["speed"] == 3, "ON alone: back to the last look"

    mqtt_msg(c, "dark/set", "1, 2,3")
    assert e.default_dark == [1, 2, 3] and e.dark == {1, 2, 3}
    assert json.loads([p for t, p in c.pubs if t == "eaves/fx/settings"][-1])["dark_text"] == "1, 2, 3"
    assert fx.State(str(tmp_path / "s.json")).data["settings"]["dark"] == [1, 2, 3], "kept across restarts"
    mqtt_msg(c, "crossfade/set", "2.5")
    assert e.crossfade == 2.5

    mqtt_msg(c, "set", json.dumps({"effect": "twinkle", "colors": [[255, 0, 0]], "dark": [50, 51]}))
    assert e.dark == {1, 2, 3}, "a Home Assistant script's dark list doesn't override the engine's"
    light = json.loads([p for t, p in c.pubs if t == "eaves/fx/light"][-1])
    assert light["state"] == "ON"


# ---- schedules

TYLER = (32.30, -95.29)  # a city in Texas; Home Assistant gave 7:12 / 5:16 PM CST for this day


@pytest.fixture(autouse=True)
def central_time(request, monkeypatch):
    """Schedules run in the house's time zone (the container's TZ)."""
    if "sched" not in request.node.name and "sun" not in request.node.name:
        yield
        return
    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def local(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi).astimezone()


def make_sched(tmp_path, e=None):
    e = e or quiet(engine(crossfade=0))
    e.white_fade = 0
    looks = fx.Looks(LOOKS)
    return fx.Scheduler(e, looks, fx.State(str(tmp_path / "s.json")), *TYLER)


EVERY_NIGHT = {"name": "Every night", "steps": [{"sun": "sunset", "do": "tonight"}, {"at": "23:00", "do": "off"},
                                                {"sun": "sunrise", "do": "off"}]}
XMAS_EVE = {"name": "Christmas Eve", "dates": {"from": "12-24", "to": "12-24"},
            "steps": [{"at": "17:00", "do": "look", "look": "candy_cane_chase", "brightness": 70},
                      {"at": "23:30", "do": "white", "kelvin": 2400}]}


def test_sunrise_and_sunset_match_the_almanac():
    utc = datetime.timezone.utc
    rise, sset = fx.sun_times(datetime.date(2026, 12, 11), *TYLER)
    want_rise = datetime.datetime(2026, 12, 11, 13, 12, tzinfo=utc)
    want_set = datetime.datetime(2026, 12, 11, 23, 16, tzinfo=utc)
    assert abs((rise - want_rise).total_seconds()) < 180 and abs((sset - want_set).total_seconds()) < 180
    summer = fx.sun_times(datetime.date(2026, 6, 21), *TYLER)
    assert (summer[1] - summer[0]).total_seconds() / 3600 > 14, "long summer days"
    assert fx.sun_times(datetime.date(2026, 6, 21), 78.2, 15.6) == (None, None), "midnight sun: no sunset"


def test_sched_input_is_checked():
    looks = fx.Looks(LOOKS)
    for bad, word in [({"steps": [{"at": "18:00", "do": "off"}]}, "name"), ({"name": "x", "steps": []}, "step"),
                      ({"name": "x", "steps": [{"at": "25:00", "do": "off"}]}, "time"),
                      ({"name": "x", "steps": [{"at": "18:00", "do": "look", "look": "nope"}]}, "look"),
                      ({"name": "x", "steps": [{"at": "18:00", "do": "dance"}]}, "dance"),
                      ({"name": "x", "dates": {"from": "13-01"}, "steps": [{"at": "18:00", "do": "off"}]}, "MM-DD")]:
        with pytest.raises(ValueError, match=word):
            fx.clean_schedule(bad, looks)
    with pytest.raises(ValueError, match="location"):
        fx.clean_schedule(EVERY_NIGHT, looks, have_sun=False)
    extra = [{"sun": "sunset", "offset": -999, "do": "resume"}]
    s = fx.clean_schedule({**XMAS_EVE, "steps": XMAS_EVE["steps"] + extra}, looks)
    assert s["steps"][2]["offset"] == -180 and s["dates"] == {"from": "12-24", "to": "12-24"}


def test_sched_dated_one_takes_over_the_evening_but_keeps_the_sunrise(tmp_path):
    sc = make_sched(tmp_path)
    every, eve = sc.save(EVERY_NIGHT), sc.save(XMAS_EVE)
    assert every["id"] == "every-night" and eve["id"] == "christmas-eve"
    plain = [(s["id"], st["do"]) for _t, s, _i, st in sc.plan(datetime.date(2026, 12, 23))]
    assert plain == [("every-night", "off"), ("every-night", "tonight"), ("every-night", "off")]
    eve_plan = [(t.strftime("%H:%M"), s["id"], st["do"]) for t, s, _i, st in sc.plan(datetime.date(2026, 12, 24))]
    want = [("every-night", "off"), ("christmas-eve", "look"), ("christmas-eve", "white")]
    assert [x[1:] for x in eve_plan] == want, eve_plan
    assert sc.covers({"dates": {"from": "12-20", "to": "01-05"}}, datetime.date(2027, 1, 2)), "ranges cross New Year"
    assert not sc.covers({"days": [5, 6]}, datetime.date(2026, 12, 23)), "a Wednesday isn't a weekend"


def test_sched_steps_run_once_on_time(tmp_path):
    sc = make_sched(tmp_path)
    sc.save(XMAS_EVE)
    e = sc.e
    assert sc.tick(local(2026, 12, 24, 16, 59)) == 0
    assert sc.tick(local(2026, 12, 24, 17, 1)) == 1
    assert e.cmd["name"] == "Candy cane chase" and e.cmd["brightness"] == 70
    assert sc.tick(local(2026, 12, 24, 17, 1)) == 0, "only once"
    again = fx.Scheduler(e, sc.looks, fx.State(str(tmp_path / "s.json")), *TYLER)
    assert again.tick(local(2026, 12, 24, 17, 2)) == 0, "not again after a restart"
    assert sc.tick(local(2026, 12, 24, 23, 45)) == 0, "too late (engine was down): skipped"
    assert sc.summary(local(2026, 12, 24, 12, 0)) == "Candy cane chase at 70%, 5:00 PM"
    assert sc.summary(local(2026, 12, 24, 23, 40)) == "Candy cane chase at 70%, Dec 24 5:00 PM", "next year"
    sc.enable("christmas-eve", False)
    assert sc.summary() == "Nothing scheduled" and sc.tick(local(2026, 12, 24, 17, 0)) == 0


def test_sched_skip_today_and_steps(tmp_path):
    sc = make_sched(tmp_path)
    sc.save({"name": "Late", "steps": [{"at": "23:58", "do": "white", "kelvin": 3000},
                                       {"at": "23:59", "do": "resume"}]})
    today = datetime.date.today()
    sc.skip_today(True)
    assert sc.skipping(today) and sc.tick(local(today.year, today.month, today.day, 23, 58)) == 0
    sc.skip_today(False)
    assert sc.tick(local(today.year, today.month, today.day, 23, 58)) == 1
    assert sc.e.white_on and sc.e.white_k == 3000
    sc.e.handle({"effect": "chase", "colors": [[255, 0, 0]], "name": "Red"})
    sc.e.handle({"effect": "stop"})
    assert sc.tick(local(today.year, today.month, today.day, 23, 59)) == 1 and sc.e.cmd["name"] == "Red", "resume"


def test_sched_http(tmp_path):
    sc = make_sched(tmp_path)
    srv = fx.start_http(fx.Widget(sc.e, sc.looks, state=sc.state, sched=sc), 18794, set())
    try:
        base = "http://127.0.0.1:18794"
        assert "Saved" in post_json(base, "/schedules", EVERY_NIGHT)
        data = json.loads(urllib.request.urlopen(base + "/looks.json").read())["schedules"]
        assert data["list"][0]["steps"][0]["when"] == "sunset" and data["sun"]["sunset"].endswith("PM")
        assert data["list"][0]["steps"][1]["label"] == "Off" and data["list"][0]["steps"][1]["when"] == "11:00 PM"
        post_json(base, "/schedules", {**EVERY_NIGHT, "id": "every-night", "name": "Nightly"})
        assert [s["name"] for s in sc.schedules] == ["Nightly"], "same id: edited in place"
        post_json(base, "/schedules/every-night/run?step=0", {})
        assert sc.e.white_on or sc.e.cmd, "tried the step"
        post_json(base, "/schedules/every-night/enable?on=0", {})
        assert sc.schedules[0]["enabled"] is False
        with pytest.raises(urllib.error.HTTPError):
            post_json(base, "/schedules", {"name": "Bad", "steps": [{"at": "9pm", "do": "off"}]})
        post_json(base, "/schedules/every-night/delete", {})
        assert sc.schedules == [] and fx.State(str(tmp_path / "s.json")).data["schedules"] == []
    finally:
        srv.shutdown()


def test_sched_home_assistant_switches(monkeypatch, tmp_path):
    sc = make_sched(tmp_path)
    sc.save(EVERY_NIGHT)
    c, connect = fake_mqtt(monkeypatch, sc.e, tmp_path, sched=sc)
    connect()
    pubs = dict(c.pubs)
    assert "homeassistant/switch/eave_fx/sched_every_night/config" in pubs
    assert "homeassistant/sensor/eave_fx/schedule_next/config" in pubs and pubs["eaves/fx/schedule_next"] != ""
    mqtt_msg(c, "schedule/every-night/set", "OFF")
    assert sc.schedules[0]["enabled"] is False and dict(c.pubs)["eaves/fx/schedule/every-night"] == "OFF"
    assert dict(c.pubs)["eaves/fx/schedule_next"] == "Nothing scheduled"
    mqtt_msg(c, "schedule_skip/set", "ON")
    assert sc.skipping(datetime.date.today())
    sc.delete("every-night")
    assert c.pubs[-1][0] in ("eaves/fx/schedule_next",) and \
        ("homeassistant/switch/eave_fx/sched_every_night/config", "") in c.pubs, "a deleted schedule's switch goes away"


def test_fireworks_burst_and_spread():
    fx.random.seed(3)
    eff = fx.Fireworks(120, {"colors": [[255, 0, 180]], "brightness": 100})
    lit = []
    for n in range(12 * 6):
        lit.append(sum(1 for _h, _s, v, _k in eff.frame(n / 12, 1 / 12) if v > 0.05))
    assert max(lit) >= 8, "a burst lights a spread of zones"
    assert min(lit) < max(lit), "and fades again"


def test_countdown_follows_the_clock(monkeypatch):
    import datetime
    mid = datetime.datetime(2027, 1, 1).timestamp()
    now = [mid - 120]
    monkeypatch.setattr(fx.Countdown, "clock", staticmethod(lambda: now[0]))
    eff = fx.Countdown(120, {"colors": [[255, 0, 180], [0, 220, 255]], "brightness": 80})
    assert eff.target == mid

    def lit(f):
        return sum(1 for _h, _s, v, _k in f if v > 0.02)
    now[0] = mid - 35  # half way down the fuse
    assert 40 < lit(eff.frame(0, 1 / 12)) < 80
    now[0] = mid - 3.5  # four blocks left, each 11 lit zones
    assert lit(eff.frame(1, 1 / 12)) == 44
    now[0] = mid + 1  # the strobe: everything full
    assert all(v > 0.9 for _h, _s, v, _k in eff.frame(2, 1 / 12))
    now[0] = mid + 600 * 2  # a restart 20 min after midnight still counts to this midnight
    assert fx.Countdown(120, {}).target == mid


def test_holiday_rotation_dates_and_tonights_pick(tmp_path):
    import datetime
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    looks = fx.Looks(LOOKS)
    w = fx.Widget(e, looks, state=fx.State(str(tmp_path / "s.json")))
    hs = {h["name"]: h for h in looks.holidays(datetime.date(2026, 12, 29))}
    ny = hs["New Year"]
    assert ny["active"] and ny["start"] == "2026-12-27" and ny["end"] == "2027-01-01", "wraps the new year"
    assert not hs["Halloween"]["active"] and hs["Halloween"]["start"].startswith("2027-")
    code, _ = w.holiday_looks("Christmas", {"looks": ["candy_cane_chase", "classic_bulbs"]})
    assert code == 200
    assert looks.holiday(datetime.date(2026, 12, 20)) == ("Christmas", ["candy_cane_chase", "classic_bulbs"])
    assert fx.State(str(tmp_path / "s.json")).data["rotation"]["Christmas"] == ["candy_cane_chase", "classic_bulbs"]
    with pytest.raises(ValueError):
        w.holiday_looks("Christmas", {"looks": ["nope"]})
    with pytest.raises(ValueError):
        w.holiday_looks("Christmas", {"looks": []})
    assert w.holiday_looks("Nope", {"looks": ["classic_bulbs"]})[0] == 404
    w.holiday_looks("Christmas", {"reset": True})
    assert len(looks.holiday(datetime.date(2026, 12, 20))[1]) > 2
    looks.holiday = lambda day=None: ("Christmas", ["classic_bulbs"])
    assert w.holiday_tonight("classic_bulbs")[0] == 200
    assert w.state.data["nights"][-1] == [datetime.date.today().isoformat(), "classic_bulbs"]
    assert e.cmd["name"] == "Classic bulbs"


def test_speed_keeps_the_look_and_its_name():
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    w = fx.Widget(e, fx.Looks(LOOKS))
    with pytest.raises(ValueError):
        w.speed("2")
    e.handle({"effect": "chase", "colors": [[255, 0, 0], "white"], "speed": -1, "name": "Candy cane chase"})
    assert w.speed("2.5") == (200, "Speed 2.5×.")
    assert e.cmd["speed"] == -2.5 and e.cmd["name"] == "Candy cane chase"


def test_security_helpers():
    assert fx.num("2.5") == 2.5
    for bad in ("nan", "inf", "-inf", "1e999"):
        with pytest.raises(ValueError):
            fx.num(bad)
    assert fx.clean_name("  <img src=x onerror=alert(1)>\x00\n Hi ") == "img src=x onerror=alert(1) Hi"
    assert not fx.cross_site({}, "fx.example"), "scripts and servers (Atrium) send no Origin"
    assert not fx.cross_site({"Origin": "https://fx.example", "Sec-Fetch-Site": "same-origin"}, "fx.example")
    assert fx.cross_site({"Origin": "https://evil.example"}, "fx.example")
    assert fx.cross_site({"Origin": "null"}, "fx.example")
    assert fx.cross_site({"Sec-Fetch-Site": "same-site"}, "fx.example"), "another *.example site"
    with pytest.raises(ValueError):
        fx.clean_settings({"crossfade": "nan"}, 120)
    with pytest.raises(ValueError):
        fx.clean_tweak({"speed": "inf"})


def test_http_hardening(tmp_path):
    import socket
    e = engine()
    e.sock = type("S", (), {"sendto": lambda *a: None})()
    w = fx.Widget(e, fx.Looks(LOOKS), state=fx.State(str(tmp_path / "s.json")))
    srv = fx.start_http(w, 18795, set(), allowed_hosts=["127.0.0.1:18795"], frame_ancestors="'self' https://ha.example")
    base = "http://127.0.0.1:18795"

    def post(path, body=None, headers=None):
        req = urllib.request.Request(base + path, data=body, method="POST", headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as err:
            return err.code
    try:
        r = urllib.request.urlopen(base + "/")
        csp = r.headers["Content-Security-Policy"]
        page = r.read().decode()
        assert "frame-ancestors 'self' https://ha.example" in csp
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        import base64
        import hashlib
        js = page.split("<script>", 1)[1].split("</script>", 1)[0]
        digest = base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()
        assert "sha256-" + digest in csp, "the page's own script runs"
        assert post("/brightness?value=50", headers={"Origin": "https://evil.example"}) == 403, "CSRF"
        assert post("/brightness?value=50", headers={"Origin": base}) == 200
        assert post("/brightness?value=1e999") == 400
        assert post("/speed?value=nan") == 400
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(urllib.request.Request(base + "/looks.json", headers={"Host": "evil.example"}))
        assert err.value.code == 421, "DNS rebinding"
        s = socket.create_connection(("127.0.0.1", 18795), timeout=5)
        s.sendall(b"POST /settings HTTP/1.1\r\nHost: 127.0.0.1:18795\r\nContent-Length: -1\r\n\r\n{}")
        assert b" 400 " in s.recv(200), "a negative length doesn't hang the server"
        s.close()
        for i in range(fx.MAX_MINE):
            w.state.data["mine"].append({"id": f"my-{i}", "name": f"x{i}", "effect": "chase", "colors": [[1, 2, 3]]})
        more = json.dumps({"name": "one more", "effect": "chase", "colors": ["#ff0000"]}).encode()
        assert post("/mylooks", more) == 400
    finally:
        srv.shutdown()


def test_countdown_follows_the_speed_slider(monkeypatch):
    import datetime
    mid = datetime.datetime(2026, 12, 31, 23, 58).timestamp()
    monkeypatch.setattr(fx.Countdown, "clock", staticmethod(lambda: mid))
    c = fx.Countdown(30, {"effect": "countdown", "colors": [[255, 0, 0]], "speed": 1})
    c.frame(0.0, 0.1)
    base = c.tw.speed
    c.update({"effect": "countdown", "colors": [[255, 0, 0]], "speed": 3})
    c.frame(0.1, 0.1)
    assert abs(c.tw.speed - 3 * base) < 1e-9
