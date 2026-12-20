# eave-fx

**Smooth, local light effects for LIFX permanent outdoor lights and other multizone strips.**
Twinkle, meteor, chase, flash, color-changing bulbs and 13 more, running on your own server at 12 frames a
second. No phone app has to stay open, and nothing goes through the cloud. Home Assistant is the
remote.

![A house with eave lights cycling through Candy cane chase, Blue & white chase, Color-changing bulbs, Multicolor chase, Rainbow wipe and Multicolor shuffle](docs/images/demo.gif)

<sub>Rendered from the engine's own effect code. The two unlit bulbs on the left eave are "dark zones".</sub>

## Why

LIFX permanent outdoor lights are great, but:

- The app's animated effects run **on your phone**. Close the app and they stop.
- Home Assistant's LIFX integration paints one command at a time, so chases and twinkles are slow
  and jerky.
- The light's built-in "move" effect can't skip zones, so you can't keep a section dark.

eave-fx is a small Python service that draws every frame itself and streams it to the light over
the LIFX LAN protocol (`SetExtendedColorZones`: 82 zones per packet, two packets per frame for 120
zones). The light fades between frames, so motion looks smooth.

## Features

- **20 effects**: midnight countdown, fireworks, twinkle, meteor, flame, candles (flicker), chase, glitter chase, fade, rainbow,
  breathe, light show, wipe, scanner, ripple, marquee flash, waves, color-changing bulbs, shuffle
  and static patterns.
- **70 ready-made looks** in one file, [`looks.yaml`](looks.yaml): candy cane, classic multicolor bulbs,
  blue & white, Halloween, 4th of July, pastels, sports colors and more. Add your own in a line of YAML.
- **Holiday calendar**: tonight's look is drawn from the holiday's looks, weighted toward the ones you
  star and pick most, never the same two nights running (Easter and Thanksgiving dates are worked out
  each year). Picked something else? **Back to tonight's look** puts the calendar's pick back on.
- **A page per holiday**: each holiday's dates, how many nights are left, tonight's pick and the
  nights before it. Add or remove looks from its rotation (kept in the state file, looks.yaml stays as
  it is), make any look tonight's look, or start a schedule for its dates. While a holiday is on, the
  page picks up its colors.
- **Home page**: what's on, tonight's holiday look, the next scheduled step, favorites and the
  holidays coming up.
- **Speed for anything that moves**: the Speed slider at the top of every page changes the look that's
  on, live, keeping its name and direction (also Home Assistant's speed control).
- **Favorites that learn**: star looks on the web page; the most-picked looks join them automatically.
- **One-tap White** with warmth (kelvin) and brightness sliders; brightness also dims a running effect.
- **Create, live**: the Create page (or the sliders button on any look) changes the look on the lights
  as you drag, without restarting it: the movement, up to 12 colors (any color, soft white, or true
  white at any kelvin, each with its own brightness), 20 palettes, speed from 0.05× to 10× with
  presets, direction, bulbs per color (1-20) and how much the colors blend into each other.
- **My looks**: name what you made and save it; saved looks sit with the built-in ones (star them,
  start them from Home Assistant).
- **Schedules**: "Every night: tonight's holiday look at sunset, off at sunrise", "Weekends: warm white
  at 10 PM", "Christmas Eve: candy cane at 5, white at 11:30". Steps at a clock time or at sunrise/sunset
  (± minutes, worked out for your location), each starting a look, tonight's holiday look, the last look,
  White or Off, with an optional brightness. A schedule for certain dates takes over from the everyday one
  for its evening only. Skip today, try a step now, and a switch per schedule in Home Assistant.
- **Settings on the page**: tap bulbs to make them always-dark, set the fade between looks, the
  starting brightness and the White warmth. Kept in the state file, so they survive restarts.
- **Dark zones** stay dark in every effect.
- **Crossfade** between looks, including from whatever the light was showing before.
- **Home Assistant** through MQTT discovery: a Look select, brightness, tonight's holiday look,
  status. No YAML needed.
- **Web page** with a live view of the strip and every look, by group. It works on a phone.
- **Dashboard widget**: `GET /dashboard.json` (status, current look, frame rate, buttons) for
  homelab dashboards.
- **Overlay**: hold some zones at one color for a while on top of the running effect (a welcome
  light when someone gets home).
- **Survives restarts**: it picks the running look back up after a redeploy, and `resume` turns the
  lights back on with whatever was last on (for a person spotlight or sunset automation).
- One Python file, two dependencies (`paho-mqtt`, `PyYAML`), about 30 MB of RAM and 2 % of a CPU core.

![The web page: a live view of the strip, a tab per group of looks, and look buttons in each look's colors](docs/images/web-desktop.png)

<p align="center">
  <img src="docs/images/web-phone.png" alt="The web page on a phone" height="560">
  &nbsp;&nbsp;
  <img src="docs/images/home-assistant-device.png" alt="The Eave effects engine device in Home Assistant: Look select, Effect, Holiday look tonight, Status" height="560">
</p>
<p align="center"><sub>The web page on a phone, and the device eave-fx creates in Home Assistant.</sub></p>

## Quick start (Docker)

```sh
git clone https://github.com/Shawman511/eave-fx.git
cd eave-fx
cp .env.example .env      # set LIFX_HOST (and MQTT_* for Home Assistant)
docker compose up -d --build
```

Open `http://<server>:8787/` and pick a look.

Give the light a fixed IP address in your router first. The engine must reach the light on UDP
port 56700, so run it on the same network (or one that routes to the light's VLAN).

### Without Docker

```sh
pip install -r requirements.txt
LIFX_HOST=192.168.1.50 python eave_fx.py                     # web page only
python eave_fx.py --host 192.168.1.50 --query                # how many zones?
python eave_fx.py --host 192.168.1.50 --test twinkle --seconds 20 --colors '[2700]'
```

## Effects

![Every effect, one strip each](docs/images/effects.png)

| Effect | What it does | `speed: 1.0` |
|---|---|---|
| `twinkle` | Base pattern with random lights flashing bright and fading | about 10 sparkles a second |
| `meteor` | Bright heads with fading tails shooting along the strip | 20 zones a second |
| `flame` | Fire: reds, oranges and yellows with flickering heat | |
| `flicker` | Candle glow with soft dips (default 2200 K) | |
| `chase` | The pattern scrolls smoothly (negative speed reverses) | 4 zones a second |
| `glitter` | The chase with white glints sparkling over it | |
| `fade` | The whole strip drifts through the colors | 4 s per color |
| `rainbow` | A rainbow flowing along the strip | 10 s per cycle |
| `breathe` | The pattern brightens and dims | 6 s per breath |
| `show` | Old-style light show: fade in, hold, fade out, next colors | 6 s per cycle |
| `wipe` | Each color sweeps over the last, holds, then the next | 24 zones a second |
| `scanner` | A bright comet bouncing end to end over a dim pattern | 30 zones a second |
| `ripple` | Drops land at random and spread out as rings of color | a drop every ~0.8 s |
| `marquee` | Classic flashing Christmas lights: alternate blocks blink | 2 flashes a second |
| `wave` | Brightness rolls along the strip in waves | 10 zones a second |
| `cycle` | Old-style color-changing bulbs: each bulb fades through the colors, a step ahead of its neighbor | 3 s per color |
| `shuffle` | Random bulbs fade to a new color, never matching their neighbors | about 6 bulbs a second |
| `fireworks` | Rockets burst into sparks of the colors that spread, crackle and fade; a finale volley about every 30 s | about one burst a second |
| `countdown` | Counts down to midnight by the clock: twinkle, a fuse over the last minute, 10 blocks going out one a second, a strobe at midnight, then fireworks | |
| `static` | A plain repeating pattern | |

## Looks

A look is an effect with colors. They live in [`looks.yaml`](looks.yaml):

```yaml
looks:
  - {id: candy_cane_chase, name: "Candy cane chase", group: "Chases & fades", icon: "mdi:candycane",
     effect: chase, colors: [[255, 0, 0], "white"], block: 2, swatch: ["rgb(255,0,0)", "#fff4e6"]}
```

| Key | |
|---|---|
| `colors` | `[r, g, b]` (a darker color is dimmer: `[128, 0, 0]` is half-bright red), `"white"` (a soft white that sits well next to colors) or a kelvin number like `2700` (true white when every zone is white) |
| `block` | Zones per color before the pattern repeats (default 3). `1` gives every bulb its own color, like a string of classic multicolor bulbs |
| `speed` | 1.0 is normal; 2 is twice as fast; negative runs the other way |
| `brightness` | 1-100; otherwise the Brightness setting |
| `group`, `icon`, `swatch` | Where and how the look shows on the web page |

The same file holds the default `favorites` and the holiday `calendar`. Restart the container after
editing it.

### Favorites and the holiday draw

Star a look on the web page (the ☆ in its corner) and it goes to the top of **Favorites**. Every look
someone picks by hand (web page, Look select, dashboard widget, or a Home Assistant button that sends
`src: tap`) gets +1. Looks picked twice or more join Favorites after the starred ones, then the
`favorites:` from looks.yaml fill the rest (up to 8).

On holiday nights each of the holiday's looks gets tickets: 1, +1 per pick (up to +10), and +5 if
starred. Tonight's look is drawn once a day and kept, and it's never the same as either of the last
two nights when there's a choice.

## Home Assistant

Point `MQTT_HOST` at your broker (the Mosquitto add-on works) and the engine appears as a device.
The engine stays in charge (looks, My looks, dark zones and settings live in it); Home Assistant
gets the same controls as the web page:

- a **light** (on/off, brightness, and every look as its effect; on by itself goes back to the last look)
- **Look** select, **Brightness**, **Speed** (live), **Fade between looks**, **Always-dark zones**
- **Back to the last look** and **Back to tonight's look** buttons
- **Holiday look tonight**, **Effect** and **Status**

Dark-zone lists sent by Home Assistant scripts in `set` commands are ignored in `direct` mode, so the
engine's own list (Settings page, or the Always-dark zones entity) applies to every look. See
[homeassistant/README.md](homeassistant/README.md) for a dashboard card, holiday looks at sunset,
a welcome light, and `FX_LOOK_MODE=homeassistant` for setups where your own scripts should stay in
charge.

## Configuration

All settings are environment variables (see [`.env.example`](.env.example)); each also has a
command-line flag (`python eave_fx.py --help`).

| Variable | Default | |
|---|---|---|
| `LIFX_HOST` | (required) | The light's IP address |
| `LIFX_ZONES` | ask the light | Zone count |
| `FX_DARK` | | Always-dark zones, e.g. `22,30` |
| `FX_FPS` | `12` | Frames per second |
| `FX_CROSSFADE` | `1.0` | Seconds to blend into a new look (0 = cut) |
| `FX_LOOK_MODE` | `direct` | `direct`, or `homeassistant` to let Home Assistant start looks |
| `FX_BRIGHTNESS` | `80` | Brightness for looks that don't set one |
| `FX_WHITE_K` | `2700` | Kelvin for the Normal (white) look |
| `FX_LOOKS` | `looks.yaml` next to the script | Looks file |
| `MQTT_HOST`, `MQTT_PORT`, `MQTT_USER`, `MQTT_PASSWORD` | | Broker; leave `MQTT_HOST` empty for the web page only |
| `MQTT_TOPIC` | `eaves/fx` | Base topic |
| `FX_HTTP_PORT` | `8787` | Web page and widget (0 = off) |
| `FX_HTTP_ACTION_HOSTS` | anyone | IPs allowed to press look buttons, e.g. your reverse proxy |
| `FX_PUBLIC_URL` | | Link to the web page, shown in Home Assistant and the widget |
| `FX_LATITUDE`, `FX_LONGITUDE` | | The house's location, for sunrise and sunset in schedules (clock times work without) |
| `FX_STATE` | `/data/state.json` | Stars, pick counts, recent holiday nights, My looks, schedules, the last look and the Settings page (the compose file keeps `/data` in a volume) |

Dark zones, fade, brightness and White warmth set on the Settings page are saved in `FX_STATE` and
take over from `FX_DARK`, `FX_CROSSFADE`, `FX_BRIGHTNESS` and `FX_WHITE_K`.

## MQTT

| Topic (under `eaves/fx/`) | |
|---|---|
| `set` | A command: `{"effect": "twinkle", "colors": [[255,0,0], "white"], "brightness": 60, "speed": 1, "block": 3, "dark": [22,30]}`, or `{"effect": "stop"}` |
| `look/set` | A look's name or id |
| `white/set` | `{"kelvin": 2700, "brightness": 80}` |
| `holiday/start` | Start tonight's holiday look (for a sunset automation; not counted as a pick) |
| `resume` | Back on with the last look or white that was on (after a person spotlight, or at sunset) |
| `schedule/<id>/set`, `schedule_skip/set` | `ON`/`OFF`: a schedule (one switch each in Home Assistant), or skip the schedules today. `schedule_next` is the next step, e.g. `Off, Tomorrow 7:12 AM (sunrise)` |
| `light/set` | The Home Assistant light (JSON schema): `{"state": "ON", "brightness": 60, "effect": "Candy cane chase"}` |
| `speed/set`, `crossfade/set`, `dark/set` | Live speed (0.05-10), fade seconds, always-dark zones (`22, 30`) |
| `settings/set` | `{"dark": [22, 30], "crossfade": 1, "white_k": 2700, "brightness": 80}` (retained state on `settings`) |
| `brightness/set` | 1-100 |
| `overlay` | `{"zones": [0,1,2], "color": "white", "brightness": 100, "seconds": 300}` or `{"clear": true}` |
| `state`, `look`, `brightness`, `holiday`, `status` | Retained state (`status` is the last will) |
| `request` | Published in `homeassistant` mode instead of starting a look |

## HTTP

| | |
|---|---|
| `GET /` | The web page |
| `GET /dashboard.json` | Status widget: `status`, `summary`, `stats`, `items` (recent looks), `actions` (favorites) |
| `GET /frame.json` | The colors on the strip right now |
| `GET /looks.json` | Looks by group, favorites, tonight's holiday look |
| `POST /looks/<id>` | Start a look (also `/actions/<id>`) |
| `POST /custom` | Start any movement with your own colors. JSON: `effect`, `colors` (`"#rrggbb"`, `"white"` or a kelvin number, up to 12), `speed` (-10 to 10, negative reverses), `block` (1-20), `blend` (0-1), `brightness`, optional `base` (look id it started from) |
| `POST /tweak` | Change the running look live, in place (same fields as `/custom`, any subset, plus `name`). A new `effect` starts it |
| `POST /mylooks` | Save to My looks (JSON as `/custom` plus `name`; the same name replaces it). `POST /mylooks/<id>/delete` removes one |
| `POST /settings` | JSON: `dark` (zone list), `crossfade` (seconds), `white_k`, `brightness` |
| `POST /resume` | Back on with the last look or white that was on |
| `POST /schedules` | Save a schedule. JSON: `name`, `days` (0 = Monday; empty = every day) or `dates` (`{"from": "12-24", "to": "12-24"}`), `steps` (`{"at": "23:00"}` or `{"sun": "sunset", "offset": -15}`, plus `do`: `look` (with `look` id), `tonight`, `resume`, `white` (`kelvin`), `off`; optional `brightness`), `enabled`; give `id` to edit one |
| `POST /schedules/<id>/enable?on=0`, `/schedules/<id>/delete`, `/schedules/<id>/run?step=0`, `/schedules/skip?on=1` | Turn one off, delete it, try a step now, skip today |
| `POST /tonight` | Back to tonight's holiday look after picking another one (not counted as a pick) |
| `POST /stars/<id>` | Star or unstar a look |
| `POST /white?kelvin=2700&brightness=80` | Plain white |
| `POST /brightness?value=60` | Brightness of whatever is on |
| `GET /healthz` | Health check |

## Security

The LIFX LAN protocol has no authentication: anything on the light's network can already control
it. eave-fx doesn't add a login either. Keep port 8787 on your LAN, or behind a reverse proxy that
handles sign-in, and set `FX_HTTP_ACTION_HOSTS` to that proxy's address so only it can press
buttons. Give the engine its own MQTT user.

## Tested with

LIFX Permanent Outdoor (120 zones, firmware with extended multizone support) and Home Assistant
2026.9. Other LIFX multizone lights with `SetExtendedColorZones` (Z strip, Beam, Neon, String)
should work; reports welcome.

## Development

```sh
pip install -r requirements.txt pytest ruff pillow
ruff check . && pytest -q
python docs/render_demo.py      # regenerate docs/images/demo.gif and effects.png
```

## License

[MIT](LICENSE). Not affiliated with LIFX.
