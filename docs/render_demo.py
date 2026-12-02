#!/usr/bin/env python3
"""Render the README images from the engine's real effect code (no light needed):

  docs/images/demo.gif     a house at night cycling through a few looks, with crossfades
  docs/images/effects.png  one strip per effect

    pip install pillow pyyaml
    python docs/render_demo.py
"""
import math
import os
import random
import sys

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import eave_fx as fx  # noqa: E402

OUT = os.path.join(HERE, "images")
ZONES, FPS, DARK = 120, 12, {22, 30}
random.seed(7)


def font(size, bold=False):
    for name in (["segoeuib.ttf", "DejaVuSans-Bold.ttf"] if bold else ["segoeui.ttf", "DejaVuSans.ttf"]):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def rgb(z):
    h = fx.hsvk_hex(*z)
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


# --------------------------------------------------------------------------- house scene
W, H = 960, 400


def roofline():
    """120 points along the eaves: left eave, up the gable, down, right eave."""
    pts = [(120, 205), (330, 205), (480, 105), (630, 205), (840, 205)]
    segs = list(zip(pts, pts[1:]))
    lens = [math.dist(a, b) for a, b in segs]
    total, out = sum(lens), []
    for i in range(ZONES):
        d = (i + 0.5) / ZONES * total
        for (a, b), L in zip(segs, lens):
            if d <= L:
                f = d / L
                out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
                break
            d -= L
    return out


def background():
    img = Image.new("RGB", (W, H))
    px = img.load()
    for y in range(H):  # night sky
        t = y / H
        c = (int(8 + 10 * t), int(12 + 14 * t), int(26 + 18 * t))
        for x in range(W):
            px[x, y] = c
    d = ImageDraw.Draw(img)
    for _ in range(70):
        x, y = random.randrange(W), random.randrange(150)
        v = random.randint(90, 200)
        d.point((x, y), fill=(v, v, v + 20))
    d.ellipse((820, 30, 860, 70), fill=(232, 226, 205))  # moon
    d.ellipse((832, 26, 872, 66), fill=(10, 14, 30))
    house = (22, 27, 38)
    outline = [(110, 207), (330, 207), (480, 107), (630, 207), (850, 207), (850, 330), (110, 330)]
    d.polygon(outline, fill=house)
    d.line([(104, 209), (330, 209), (480, 109), (630, 209), (856, 209)], fill=(44, 52, 68), width=3)  # roof edge
    for x0 in (170, 260, 690, 780):  # windows, warm inside
        d.rounded_rectangle((x0, 238, x0 + 46, 280), 4, fill=(70, 52, 26))
        d.line([(x0 + 23, 240), (x0 + 23, 278)], fill=house, width=2)
    d.rounded_rectangle((454, 252, 506, 330), 6, fill=(34, 28, 24))  # door
    d.rectangle((0, 330, W, H), fill=(10, 14, 12))  # lawn
    d.rectangle((0, 330, W, 334), fill=(22, 28, 26))
    return img


def scene(bg, frame, pts, label, tf, sf):
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    bulbs = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bulbs)
    for i, ((x, y), z) in enumerate(zip(pts, frame)):
        if i in DARK:  # always-dark zones: an unlit bulb
            bd.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(48, 54, 64, 255))
            continue
        c = rgb(z)
        gd.ellipse((x - 9, y - 9, x + 9, y + 9), fill=c)
        bd.ellipse((x - 3, y - 3, x + 3, y + 3), fill=c + (255,))
    glow = glow.filter(ImageFilter.GaussianBlur(9)).point(lambda v: v * 7 // 10)
    out = ImageChops.add(bg, glow)
    out.paste(bulbs, (0, 0), bulbs)
    d = ImageDraw.Draw(out)
    d.rounded_rectangle((24, H - 52, 24 + d.textlength(label, font=tf) + 28, H - 16), 10, fill=(20, 26, 36))
    d.text((38, H - 47), label, font=tf, fill=(233, 237, 242))
    d.text((W - 24, H - 34), "eave-fx", font=sf, fill=(140, 150, 166), anchor="ra")
    return out


def demo_gif():
    looks = fx.Looks(os.path.join(os.path.dirname(HERE), "looks.yaml"))
    order = ["candy_cane_chase", "blue_white_chase", "color_changing_bulbs", "multicolor_chase", "rainbow_wipe",
             "multicolor_shuffle"]
    pts, bg = roofline(), background()
    tf, sf = font(20, True), font(15)
    frames, prev, secs, xfade = [], None, 3.0, 1.0
    for lid in order:
        look = looks.find(lid)
        cmd = {k: look[k] for k in ("effect", "colors", "block", "speed") if k in look}
        cmd["brightness"] = look.get("brightness", 85)
        eff = fx.EFFECTS[cmd["effect"]](ZONES, cmd)
        for n in range(int(secs * FPS)):
            t = n / FPS
            fr = eff.frame(t, 1 / FPS)
            if prev is not None and t < xfade:  # the engine's crossfade
                f = t / xfade
                f = f * f * (3 - 2 * f)
                fr = [(*fx.mix((a[0], a[1], a[3]), (b[0], b[1], b[3]), f)[:2], a[2] + (b[2] - a[2]) * f,
                       fx.mix((a[0], a[1], a[3]), (b[0], b[1], b[3]), f)[2]) for a, b in zip(prev, fr)]
            frames.append(scene(bg, fr, pts, look["name"], tf, sf))
            last = fr
        prev = last
    # One palette for the whole GIF, built from frames of every look (so no look gets odd colors).
    sample = frames[::9]
    sheet = Image.new("RGB", (W, H * len(sample)))
    for i, f in enumerate(sample):
        sheet.paste(f, (0, H * i))
    pal = sheet.quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    q = [f.quantize(palette=pal, dither=Image.Dither.NONE) for f in frames]
    path = os.path.join(OUT, "demo.gif")
    q[0].save(path, save_all=True, append_images=q[1:], duration=int(1000 / FPS), loop=0, optimize=True)
    print("wrote", path, len(frames), "frames", os.path.getsize(path) // 1024, "KB")


# --------------------------------------------------------------------------- effect strips
def effects_png():
    rows = [("twinkle", [[255, 0, 0], [0, 160, 0]]), ("meteor", [[255, 0, 0], "white"]), ("flame", None),
            ("flicker", [2200]), ("chase", [[255, 0, 0], "white"]), ("glitter", [[255, 0, 0], [0, 160, 0]]),
            ("fade", [[255, 0, 0], [0, 90, 255]]), ("rainbow", None), ("breathe", [[255, 130, 180]]),
            ("show", [[255, 0, 0], [0, 160, 0]]), ("wipe", [[255, 0, 0], [0, 160, 0]]),
            ("scanner", [[255, 0, 0], [0, 160, 0]]), ("ripple", [[255, 150, 190], [120, 180, 255], [120, 255, 170]]),
            ("marquee", [[255, 0, 0], [0, 160, 0]]), ("wave", [[0, 90, 255], [0, 200, 200]]),
            ("cycle", [[255, 0, 0], [0, 170, 0], [0, 60, 255], [255, 90, 0], [255, 190, 0]]),
            ("shuffle", [[255, 0, 0], [0, 170, 0], [0, 60, 255], [255, 90, 0], [255, 190, 0]]),
            ("static", [[255, 0, 0], [0, 160, 0], "white"])]
    rw, rh, left, pad = 1100, 44, 150, 24
    img = Image.new("RGB", (rw, pad * 2 + rh * len(rows)), (13, 16, 21))
    d = ImageDraw.Draw(img)
    tf = font(17, True)
    for r, (name, cols) in enumerate(rows):
        cmd = {"effect": name, "brightness": 85, "block": 1 if name in ("cycle", "shuffle") else 3}
        if cols:
            cmd["colors"] = cols
        eff = fx.EFFECTS[name](ZONES, cmd)
        fr = None
        for n in range(int(2.2 * FPS)):  # run a moment so the effect is under way
            fr = eff.frame(n / FPS, 1 / FPS)
        y = pad + r * rh + rh // 2
        d.text((pad, y), name, font=tf, fill=(233, 237, 242), anchor="lm")
        step = (rw - left - pad) / ZONES
        glow = Image.new("RGB", img.size, (0, 0, 0))
        gd = ImageDraw.Draw(glow)
        for i, z in enumerate(fr):
            x = left + step * i + step / 2
            c = rgb(z)
            gd.ellipse((x - 5, y - 5, x + 5, y + 5), fill=c)
            d.ellipse((x - 2.6, y - 2.6, x + 2.6, y + 2.6), fill=c)
        glow = glow.filter(ImageFilter.GaussianBlur(4))
        img = Image.blend(img, Image.composite(glow, img, glow.convert("L").point(lambda v: 255 if v > 8 else 0)), 0.35)
        d = ImageDraw.Draw(img)
        for i, z in enumerate(fr):
            x = left + step * i + step / 2
            d.ellipse((x - 2.6, y - 2.6, x + 2.6, y + 2.6), fill=rgb(z))
    path = os.path.join(OUT, "effects.png")
    img.save(path, optimize=True)
    print("wrote", path, img.size)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    effects_png()
    demo_gif()
