# Home Assistant

eave-fx talks to Home Assistant over MQTT. Set `MQTT_HOST` (and a user) in `.env`, and the
engine shows up on its own through MQTT discovery. No YAML is needed for the basics.

## What you get

A device called **Eave effects engine** with:

| Entity | What it is |
|---|---|
| `select.eave_effects_engine_look` | Every look from `looks.yaml` by name, plus Normal (white) and Lights off. Pick one to start it. |
| `number.eave_effects_engine_brightness` | 1-100 %. Changes the running look (with a crossfade) and the looks after it. *(direct mode)* |
| `sensor.eave_effects_engine_holiday_look_tonight` | Tonight's look from the holiday calendar, or `None`. The holiday name is an attribute. |
| `sensor.eave_effects_engine_effect` | The running effect (`off` when idle); the full command is in the attributes. |
| `binary_sensor.eave_effects_engine_status` | Connected / disconnected (MQTT last will). |

![The device page in Home Assistant](../docs/images/home-assistant-device.png)

For the MQTT user, a Home Assistant user works when you use the Mosquitto add-on: create a local,
non-admin user (for example `eave-fx`) and put its name and password in `.env`.

## A dashboard card

```yaml
type: entities
title: Eave lights
entities:
  - entity: select.eave_effects_engine_look
    name: Look
  - entity: number.eave_effects_engine_brightness
    name: Brightness
  - entity: sensor.eave_effects_engine_holiday_look_tonight
    name: Tonight's holiday look
  - type: weblink
    name: All looks (live view)
    url: http://eave-fx.local:8787/   # wherever the web page is
```

## Holiday looks at sunset

Turn the lights on at sunset with tonight's holiday look, or a favorite when there's no holiday:

```yaml
automation:
  - alias: Eaves on at sunset
    triggers:
      - trigger: sun
        event: sunset
    actions:
      - if:
          - condition: template
            value_template: "{{ states('sensor.eave_effects_engine_holiday_look_tonight') not in ['None', 'unknown', 'unavailable'] }}"
        then:
          # The engine starts tonight's look itself (weighted by stars and picks; not counted as a pick).
          - action: mqtt.publish
            data: { topic: eaves/fx/holiday/start, payload: "" }
        else:
          - action: select.select_option
            target: { entity_id: select.eave_effects_engine_look }
            data: { option: Normal (white) }

  - alias: Eaves off at sunrise
    triggers:
      - trigger: sun
        event: sunrise
    actions:
      - action: select.select_option
        target: { entity_id: select.eave_effects_engine_look }
        data: { option: Lights off }
```

## White, and counting your buttons

`eaves/fx/white/set` takes `{"kelvin": 2700, "brightness": 80}`. Looks you start from your own
buttons count toward favorites when the command carries `"src": "tap"` (in `eaves/fx/set`).

## A welcome light (overlay)

Hold some zones bright white for a few minutes on top of whatever is running. Handy when someone
gets home after dark. The always-dark zones stay dark.

```yaml
action: mqtt.publish
data:
  topic: eaves/fx/overlay
  payload: '{"zones": [0,1,2,3,4,5,6,7,8,9,10,11,12,13], "color": "white", "brightness": 100, "seconds": 300}'
```

`{"clear": true}` ends it early.

## Your own scripts in charge: `FX_LOOK_MODE=homeassistant`

By default the engine starts looks itself (**direct** mode). If Home Assistant already runs your
lights through its own scripts (a "last look" helper, a motion spotlight that has to pause looks...),
set `FX_LOOK_MODE=homeassistant`. The engine then never starts a look on its own. When someone
picks a look (the select, the web page, the dashboard widget) it publishes a request instead:

```json
topic eaves/fx/request
{"script": "eave_fx", "variables": {"effect": "chase", "colors": [[255,0,0],"white"], "block": 2, "name": "Candy cane chase"}}
{"script": "eave_restore"}      // Normal (white)
{"script": "off"}               // Lights off
{"script": "eave_white", "variables": {"kelvin": 4000, "brightness": 60}}   // White button / warmth slider
{"script": "brightness", "variables": {"value": 40}}                         // brightness slider
```

and your automation decides what to do with it. A minimal version:

```yaml
automation:
  - alias: Eaves - run looks requested by eave-fx
    mode: queued
    triggers:
      - trigger: mqtt
        topic: eaves/fx/request
    actions:
      - variables:
          req: "{{ trigger.payload_json if trigger.payload_json is mapping else {} }}"
      - choose:
          - conditions: "{{ req.script == 'eave_fx' }}"
            sequence:
              # Your script: send the look to the engine (eaves/fx/set) plus whatever else you do.
              - action: script.turn_on
                target: { entity_id: script.eave_fx }
                data:
                  variables: >-
                    {{ dict((req.variables or {}).items()
                       | selectattr(0, 'in', ['effect','colors','block','speed','brightness','name']) | list) }}
          - conditions: "{{ req.script == 'eave_restore' }}"
            sequence:
              - action: mqtt.publish        # stop the running effect first, or its next frame paints over white
                data: { topic: eaves/fx/set, payload: '{"effect": "stop"}' }
              - action: light.turn_on       # your white look
                target: { entity_id: light.house_eaves }
                data: { kelvin: 2700, brightness_pct: 80 }
          - conditions: "{{ req.script == 'off' }}"
            sequence:
              - action: mqtt.publish        # stop streaming, then power off
                data: { topic: eaves/fx/set, payload: '{"effect": "stop"}' }
              - action: light.turn_off
                target: { entity_id: light.house_eaves }

script:
  eave_fx:
    fields:
      effect: {}
      colors: {}
      block: {}
      speed: {}
      brightness: {}
      name: {}
    sequence:
      - action: light.turn_on
        target: { entity_id: light.house_eaves }
      - action: mqtt.publish
        data:
          topic: eaves/fx/set
          payload: >-
            {{ {'effect': effect, 'colors': colors | default([]), 'block': block | default(3),
                'speed': speed | default(1), 'brightness': brightness | default(80),
                'name': name | default(''), 'dark': [22, 30]} | to_json }}
```

Only allow the scripts you expect: the request topic can be published by anything that can log
in to your broker.

## The LIFX integration and eave-fx together

Keep Home Assistant's LIFX integration for on/off and plain colors. When you change the light
from Home Assistant while an effect is running, stop the effect first so the two don't fight:

```yaml
action: mqtt.publish
data: { topic: eaves/fx/set, payload: '{"effect": "stop"}' }
```
