"""Turn a day's carousel into an edited vertical Reel (1080x1920, 30fps, with music).

Structure (about 15-22 seconds):
  1. Hook (2.6s): b-roll clip of Tessa, the cover title popping in word by word, subtitle pill.
  2. One fast scene per tip (2.8s text / up to 4.6s prompt): animated background, step label,
     title words sliding up, and prompts typing themselves into a chat-style box.
  3. Call to action (2.6s): second b-roll clip, "Follow for daily AI shortcuts", "Free guide in bio".
Scenes whip in from the right, a progress bar runs along the top, and a music bed (assets/music)
fades in and out. Drafts without slide text fall back to quick cuts of the slide images.

Usage: python scripts/reel.py YYYY-MM-DD      -> writes drafts/<date>/reel.mp4
"""
from __future__ import annotations

import datetime as dt
import json
import math
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from common import DRAFTS, ROOT

W, H, FPS = 1080, 1920, 30
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
FONTS = ROOT / "assets" / "fonts"
BROLL = sorted((ROOT / "assets" / "broll").glob("*.mp4"))
MUSIC = sorted((ROOT / "assets" / "music").glob("*.mp3"))

PAPER = (252, 250, 248)
INK = (43, 36, 32)
ROSE = (190, 84, 110)
BLUSH = (247, 222, 226)
SAGE = (214, 228, 216)
SKY = (220, 232, 246)
WHITE = (255, 255, 255)
TRANS = 7  # frames for the whip transition


# ---------------------------------------------------------------- helpers
@lru_cache(maxsize=None)
def font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS / f"Poppins-{weight}.ttf"), size)


def ease_out(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def ease_back(t: float) -> float:
    """Overshoot a little, then settle (a 'pop')."""
    t = max(0.0, min(1.0, t))
    c = 1.70158
    return 1 + (c + 1) * (t - 1) ** 3 + c * (t - 1) ** 2


def wrap_words(words: list[str], f: ImageFont.FreeTypeFont, width: int, gap: int) -> list[list[tuple[str, int]]]:
    """Greedy wrap; returns lines of (word, word_width)."""
    lines, line, lw = [], [], 0
    for w in words:
        ww = int(f.getlength(w))
        if line and lw + gap + ww > width:
            lines.append(line)
            line, lw = [], 0
        line.append((w, ww))
        lw += (gap if lw else 0) + ww
    if line:
        lines.append(line)
    return lines


def fit_font(text: str, weight: str, start: int, width: int, max_lines: int) -> tuple[ImageFont.FreeTypeFont, list]:
    size = start
    while size > 30:
        f = font(weight, size)
        lines = wrap_words(text.split(), f, width, int(size * 0.28))
        if len(lines) <= max_lines:
            return f, lines
        size -= 4
    f = font(weight, 30)
    return f, wrap_words(text.split(), f, width, 9)


def shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    for stop in (". ", "? ", "! "):
        if stop in cut:
            return cut[: cut.rindex(stop) + 1]
    return cut.rstrip(",;:") + "..."


def draw_animated_words(img: Image.Image, lines: list, f: ImageFont.FreeTypeFont, top: int, t: float, start: float,
                        per_word: float, color, stroke: int = 0, stroke_color=INK, align: str = "left",
                        x0: int = 90, pop: bool = False, highlight_last: int = 0) -> int:
    """Draw wrapped words appearing one after another. Returns the y below the block."""
    d = ImageDraw.Draw(img)
    lh = int(f.size * 1.18)
    gap = int(f.size * 0.28)
    total = sum(len(l) for l in lines)
    i = 0
    y = top
    for line in lines:
        lw = sum(ww for _, ww in line) + gap * (len(line) - 1)
        x = (W - lw) // 2 if align == "center" else x0
        for word, ww in line:
            appear = start + i * per_word
            p = (t - appear) / 0.22
            if p > 0:
                k = ease_back(p) if pop else ease_out(p)
                dy = int((1 - k) * (30 if not pop else 0))
                if highlight_last and i >= total - highlight_last:
                    pad = int(f.size * 0.12)
                    d.rounded_rectangle((x - pad, y + int(f.size * 0.18), x + ww + pad, y + lh - int(f.size * 0.02)),
                                        radius=14, fill=ROSE)
                if pop and k < 1.0:
                    # scale the word for the pop
                    tmp = Image.new("RGBA", (ww + 40, lh + 40), (0, 0, 0, 0))
                    ImageDraw.Draw(tmp).text((20, 20), word, font=f, fill=color, stroke_width=stroke,
                                             stroke_fill=stroke_color)
                    s = max(0.2, 0.6 + 0.4 * k)
                    tmp = tmp.resize((max(1, int(tmp.width * s)), max(1, int(tmp.height * s))), Image.BICUBIC)
                    img.paste(tmp, (x + (ww + 40 - tmp.width) // 2 - 20, y + (lh + 40 - tmp.height) // 2 - 20), tmp)
                else:
                    d.text((x, y + dy), word, font=f, fill=color, stroke_width=stroke, stroke_fill=stroke_color)
            x += ww + gap
            i += 1
        y += lh
    return y


class Clip:
    """Streams frames of a b-roll clip, scaled and cropped to 1080x1920, looping if needed."""

    def __init__(self, path: Path, offset: float = 0.0):
        self.path, self.offset, self.proc = path, offset, None
        self._open()

    def _open(self):
        if self.proc:
            self.proc.kill()
        self.proc = subprocess.Popen(
            [FFMPEG, "-loglevel", "error", "-ss", f"{self.offset:.2f}", "-i", str(self.path),
             "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS}",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            stdout=subprocess.PIPE)

    def frame(self) -> Image.Image:
        data = self.proc.stdout.read(W * H * 3)
        if len(data) < W * H * 3:
            self.offset = 0.0
            self._open()
            data = self.proc.stdout.read(W * H * 3)
        return Image.frombytes("RGB", (W, H), data)

    def close(self):
        if self.proc:
            self.proc.kill()


def gradient_overlay() -> Image.Image:
    """Dark fade at the bottom and a lighter one at the top so white text reads on video."""
    g = Image.new("L", (1, H))
    for y in range(H):
        bottom = max(0.0, (y - H * 0.35) / (H * 0.65))
        top = max(0.0, (H * 0.18 - y) / (H * 0.18))
        g.putpixel((0, y), int(255 * min(1.0, 0.78 * bottom ** 1.3 + 0.35 * top)))
    g = g.resize((W, H))
    over = Image.new("RGBA", (W, H), (25, 20, 18, 0))
    over.putalpha(g)
    return over


GRADIENT = None


def paper_background(t: float, seed: int) -> Image.Image:
    """Soft brand colors with slowly drifting circles."""
    img = Image.new("RGB", (W, H), PAPER)
    d = ImageDraw.Draw(img)
    blobs = [(BLUSH, 0.82, 0.10, 360), (SAGE, 0.12, 0.88, 330), (SKY, 0.88, 0.80, 220)]
    for i, (c, bx, by, r) in enumerate(blobs):
        ph = t * 0.6 + i * 2.1 + seed
        cx = W * bx + math.sin(ph) * 40
        cy = H * by + math.cos(ph * 0.8) * 50
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=c)
    return img


AVATAR = ROOT / "assets" / "tessa-avatar.jpg"


@lru_cache(maxsize=1)
def avatar() -> Image.Image | None:
    if not AVATAR.exists():
        return None
    a = Image.open(AVATAR).convert("RGB").resize((96, 96), Image.LANCZOS)
    m = Image.new("L", (96, 96), 0)
    ImageDraw.Draw(m).ellipse((0, 0, 95, 95), fill=255)
    a.putalpha(m)
    return a


def footer(img: Image.Image) -> None:
    """Small brand bar near the bottom: avatar, handle and a save nudge."""
    d = ImageDraw.Draw(img)
    y = H - 260
    av = avatar()
    x = 90
    if av:
        img.paste(av, (x, y), av)
        x += 116
    d.text((x, y + 8), "@tessa_turing", font=font("Bold", 38), fill=INK)
    d.text((x, y + 52), "Plain-English AI help", font=font("Medium", 30), fill=(120, 110, 104))
    fs = font("Bold", 34)
    txt = "Save for later"
    tw = int(fs.getlength(txt))
    d.rounded_rectangle((W - 90 - tw - 60, y + 14, W - 90, y + 84), radius=35, fill=ROSE)
    d.text((W - 90 - tw - 30, y + 28), txt, font=fs, fill=WHITE)


# ---------------------------------------------------------------- scenes
def scene_hook(cover: dict, clip: Clip):
    title = cover.get("title", "")
    sub = cover.get("subtitle", "")
    f, lines = fit_font(title, "ExtraBold", 104, W - 160, 4)
    n_words = sum(len(l) for l in lines)
    per = min(0.16, 1.4 / max(1, n_words))
    dur = max(2.6, 0.5 + n_words * per + 1.2)

    def draw(t: float) -> Image.Image:
        frame = clip.frame()
        z = 1.0 + 0.06 * (t / dur)  # slow push-in
        if z > 1.0:
            zw, zh = int(W * z), int(H * z)
            frame = frame.resize((zw, zh), Image.BILINEAR).crop(((zw - W) // 2, (zh - H) // 2, (zw - W) // 2 + W, (zh - H) // 2 + H))
        frame = frame.convert("RGBA")
        frame.alpha_composite(GRADIENT)
        lh = int(f.size * 1.18)
        top = int(H * 0.70) - (len(lines) * lh) // 2
        y = draw_animated_words(frame, lines, f, top, t, 0.15, per, WHITE, stroke=0, align="center", pop=True,
                                highlight_last=min(2, n_words // 3))
        if sub and t > 0.25 + n_words * per:
            p = ease_out((t - 0.25 - n_words * per) / 0.3)
            fs = font("SemiBold", 40)
            tw = int(fs.getlength(sub))
            x = (W - tw) // 2
            yy = y + 30 + int((1 - p) * 20)
            d = ImageDraw.Draw(frame)
            d.rounded_rectangle((x - 30, yy, x + tw + 30, yy + 72), radius=36, fill=(255, 255, 255, int(235 * p)))
            d.text((x, yy + 12), sub, font=fs, fill=INK + (int(255 * p),))
        return frame.convert("RGB")

    return dur, draw


def scene_tip(slide: dict, step: int, steps: int, seed: int):
    kicker = (slide.get("kicker") or f"Step {step}").upper()
    title = slide.get("title", "")
    is_prompt = bool(slide.get("prompt")) and slide.get("type") == "prompt"
    body = shorten(slide.get("body", ""), 120)
    prompt = " ".join(slide.get("prompt", "").split())
    ft, tlines = fit_font(title, "ExtraBold", 100, W - 180, 3)
    tw = sum(len(l) for l in tlines)
    per = min(0.07, 0.6 / max(1, tw))
    type_speed = 110  # characters per second
    if is_prompt:
        dur = min(4.4, max(3.0, 0.8 + tw * per + len(prompt) / type_speed + 1.0))
    else:
        dur = 2.6

    fp = font("Medium", 44)
    fb = font("Medium", 50)
    blines = wrap_words(body.split(), fb, W - 180, 12) if body and not is_prompt else []
    plines = wrap_words(prompt.split(), fp, W - 260, 11) if is_prompt else []
    # vertical centering of the whole block
    block = 110 + len(tlines) * int(ft.size * 1.18)
    block += (90 + 150 + len(plines) * 60) if is_prompt else (30 + len(blines) * 70)
    top0 = max(250, (H - block) // 2 - 60)

    def draw(t: float) -> Image.Image:
        img = paper_background(t, seed)
        d = ImageDraw.Draw(img)
        # step label
        fk = font("Bold", 34)
        label = f"{step}/{steps}  {kicker}" if steps > 1 else kicker
        lw = int(fk.getlength(label))
        p = ease_out(t / 0.25)
        ly = top0 - int((1 - p) * 20)
        d.rounded_rectangle((90, ly, 90 + lw + 56, ly + 70), radius=35, fill=INK)
        d.text((118, ly + 14), label, font=fk, fill=WHITE)
        y = draw_animated_words(img, tlines, ft, top0 + 110, t, 0.15, per, INK)
        if is_prompt:
            start = 0.35 + tw * per
            if t > start:
                pp = ease_out((t - start) / 0.25)
                box_top = y + 50 + int((1 - pp) * 40)
                lh = 60
                box_h = 150 + max(1, len(plines)) * lh
                shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                ImageDraw.Draw(shadow).rounded_rectangle((90, box_top + 14, W - 90, box_top + box_h + 14), radius=36,
                                                         fill=(43, 36, 32, 40))
                img.paste(shadow.filter(ImageFilter.GaussianBlur(14)), (0, 0), shadow.filter(ImageFilter.GaussianBlur(14)))
                d.rounded_rectangle((90, box_top, W - 90, box_top + box_h), radius=36, fill=WHITE)
                d.text((130, box_top + 30), "COPY THIS PROMPT", font=font("Bold", 30), fill=ROSE)
                shown = int(max(0.0, t - start - 0.2) * type_speed)
                yy = box_top + 90
                count = 0
                for line in plines:
                    words = []
                    for w, _ in line:
                        if count + len(w) <= shown:
                            words.append(w)
                            count += len(w) + 1
                        else:
                            if shown > count:
                                words.append(w[: shown - count])
                            count = shown + 1
                            break
                    txt = " ".join(words)
                    d.text((130, yy), txt, font=fp, fill=INK)
                    if count > shown and txt is not None:
                        cx = 130 + int(fp.getlength(txt)) + 6
                        if int(t * 2.5) % 2 == 0:
                            d.rectangle((cx, yy + 6, cx + 5, yy + 52), fill=ROSE)
                        break
                    yy += lh
        elif blines and t > 0.3 + tw * per:
            p = ease_out((t - 0.3 - tw * per) / 0.3)
            col = tuple(int(c * p + 252 * (1 - p)) for c in (85, 76, 70))
            yy = y + 30
            for line in blines:
                d.text((90, yy), " ".join(w for w, _ in line), font=fb, fill=col)
                yy += 70
        footer(img)
        return img

    return dur, draw


def scene_cta(clip: Clip):
    dur = 2.8

    def draw(t: float) -> Image.Image:
        frame = clip.frame().convert("RGBA")
        frame.alpha_composite(GRADIENT)
        f1 = font("ExtraBold", 92)
        lines = wrap_words("Follow for a new AI shortcut every day".split(), f1, W - 160, 26)
        lh = int(f1.size * 1.18)
        top = int(H * 0.70) - len(lines) * lh // 2
        y = draw_animated_words(frame, lines, f1, top, t, 0.1, 0.08, WHITE, align="center", pop=True, highlight_last=2)
        if t > 1.0:
            p = ease_out((t - 1.0) / 0.3)
            pulse = 1 + 0.04 * math.sin((t - 1.0) * 8)
            fs = font("Bold", 46)
            txt = "Free guide in bio"
            tw = int(fs.getlength(txt) * pulse)
            bw, bh = tw + 90, int(96 * pulse)
            x, yy = (W - bw) // 2, y + 50
            d = ImageDraw.Draw(frame)
            d.rounded_rectangle((x, yy, x + bw, yy + bh), radius=bh // 2, fill=ROSE + (int(255 * p),))
            d.text(((W - fs.getlength(txt)) / 2, yy + (bh - 60) / 2), txt, font=fs, fill=(255, 255, 255, int(255 * p)))
        return frame.convert("RGB")

    return dur, draw


def scene_image(path: Path, dur: float):
    """Fallback for old drafts: the slide image with a slow zoom."""
    base = Image.open(path).convert("RGB")
    base = base.resize((W, round(W * base.height / base.width)), Image.LANCZOS)

    def draw(t: float) -> Image.Image:
        img = paper_background(t, 1)
        z = 1.0 + 0.05 * (t / dur)
        s = base.resize((int(base.width * z), int(base.height * z)), Image.BILINEAR)
        img.paste(s, ((W - s.width) // 2, (H - s.height) // 2))
        return img

    return dur, draw


# ---------------------------------------------------------------- assembly
def build_scenes(post: dict, day_index: int) -> tuple[list, list[Clip]]:
    clips = []
    slides = post.get("slides") or []
    if slides and BROLL:
        c1 = Clip(BROLL[day_index % len(BROLL)])
        c2 = Clip(BROLL[(day_index + 1) % len(BROLL)], offset=2.2)  # end of the clip: smiling at camera
        clips = [c1, c2]
        body = [s for s in slides[1:] if s.get("type") != "cta"]
        prompts = [s for s in body if s.get("type") == "prompt" and s.get("prompt")]
        texts = [s for s in body if s not in prompts]
        mids = (texts[:1] + prompts[:4]) if prompts else texts[:4]
        scenes = [scene_hook(slides[0], c1)]
        scenes += [scene_tip(s, i + 1, len(mids), seed=i) for i, s in enumerate(mids)]
        scenes.append(scene_cta(c2))
    else:
        imgs = [ROOT / p for p in post["images"]]
        scenes = [scene_image(p, 1.8 if i == 0 else 2.6) for i, p in enumerate(imgs)]
    return scenes, clips


def render(day: str) -> Path:
    global GRADIENT
    GRADIENT = gradient_overlay()
    folder = DRAFTS / day
    post = json.loads((folder / "post.json").read_text())
    day_index = dt.date.fromisoformat(day[:10]).toordinal()
    scenes, clips = build_scenes(post, day_index)
    total = sum(d for d, _ in scenes)
    out = folder / "reel.mp4"

    with tempfile.TemporaryDirectory() as tmp:
        video = Path(tmp) / "video.mp4"
        enc = subprocess.Popen(
            [FFMPEG, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
             "-r", str(FPS), "-i", "-", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
             "-pix_fmt", "yuv420p", str(video)],
            stdin=subprocess.PIPE)
        prev_last = None
        elapsed = 0.0
        for idx, (dur, draw) in enumerate(scenes):
            n = int(round(dur * FPS))
            for i in range(n):
                t = i / FPS
                frame = draw(t)
                # whip transition: the new scene slides in from the right over the old one
                if prev_last is not None and i < TRANS:
                    k = ease_out((i + 1) / TRANS)
                    off = int(W * (1 - k))
                    comp = Image.new("RGB", (W, H))
                    comp.paste(prev_last.crop((0, 0, W, H)), (-int(W * 0.35 * k), 0))
                    comp.paste(frame, (off, 0))
                    frame = comp
                # progress bar
                prog = (elapsed + t) / total
                d = ImageDraw.Draw(frame)
                d.rectangle((0, 0, W, 10), fill=(235, 225, 220))
                d.rectangle((0, 0, int(W * prog), 10), fill=ROSE)
                enc.stdin.write(frame.tobytes())
                if i == n - 1:
                    prev_last = frame
            elapsed += dur
        enc.stdin.close()
        enc.wait()
        for c in clips:
            c.close()

        if MUSIC:
            track = MUSIC[day_index % len(MUSIC)]
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(video), "-i", str(track),
                 "-filter_complex",
                 f"[1:a]atrim=0:{total:.2f},afade=t=in:st=0:d=0.3,afade=t=out:st={max(0, total - 1.2):.2f}:d=1.2,"
                 f"volume=0.9[a]",
                 "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
                 "-shortest", "-movflags", "+faststart", str(out)], check=True)
        else:
            subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-i", str(video), "-f", "lavfi", "-i",
                 "anullsrc=r=48000:cl=stereo", "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac",
                 "-shortest", "-movflags", "+faststart", str(out)], check=True)
    return out


make_reel = render  # name used by the workflow


if __name__ == "__main__":
    print(render(sys.argv[1]))
