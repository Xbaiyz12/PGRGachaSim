"""战双模拟抽卡 - PIL 渲染器（复刻 templates 下三张 HTML 模板版式）"""

import io
import math
import base64
import binascii
import threading
from pathlib import Path
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageChops, ImageOps

from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.utils.fonts.fonts import core_font

PLUGIN_DIR = Path(__file__).resolve().parent
TEXTURE_DIR = PLUGIN_DIR / "texture2d"
EFFECTS_DIR = TEXTURE_DIR / "effects"
BG_PATH = TEXTURE_DIR / "gacha_bg.jpg"

_SKEW_K = math.tan(math.radians(-8.0))
_ITALIC_SHEAR = math.tan(math.radians(14.0))

# MiSans hhea 度量：ascent=1044, descent=-282（upem=1000）；pytakumi normal 行高约 1.326em
_ASCENT_EM = 1.044
_DESCENT_EM = 0.282
_NORMAL_LH_EM = 1.326

_JPEG_QUALITY = 90

_TEXT = (238, 242, 248, 255)
_TEXT_GOLD = (232, 166, 66, 255)
_LINE = (120, 160, 220, 46)
_LINE_UP = (216, 110, 96, 191)
_DIM_SUMMARY = (230, 236, 245, 140)
_DIM_SELECT = (125, 138, 165, 255)
_SELECT_TEXT = (232, 240, 255, 255)

_POS_CN = {1: "左", 2: "中", 3: "右", 4: "左", 5: "中", 6: "右"}

# 固定组合素材缓存（底图/光效层/背景），键空间有界
_STATIC_IMG_CACHE: dict[tuple[object, ...], Image.Image] = {}
_BG_CACHE: dict[int, Image.Image] = {}


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return default


def _rarity_class(level: int) -> str:
    if level >= 6:
        return "r6"
    if level == 5:
        return "rs"
    if level == 4:
        return "ra"
    return "rb"


def _as_dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, object] = {}
    for k, v in value.items():
        if isinstance(k, str):
            out[k] = v
    return out


def _as_dict_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [_as_dict(v) for v in value if isinstance(v, dict)]


class _FontThreadLocal(threading.local):
    def __init__(self) -> None:
        self.fonts: dict[tuple[int, int], ImageFont.FreeTypeFont] = {}


# FreeType face 非线程安全，线程本地缓存保证 Core 线程池并发绘制时各线程独立字体实例
_FONT_TLS = _FontThreadLocal()


def _font(size: int, weight: int) -> ImageFont.FreeTypeFont:
    key = (int(size), min(700, max(150, int(weight))))
    cache = _FONT_TLS.fonts
    f = cache.get(key)
    if f is None:
        f = core_font(key[0], key[1])
        cache[key] = f
    return f


def _font10(size: int, weight: int) -> ImageFont.FreeTypeFont:
    return _font(int(size) * 10, weight)


@lru_cache(maxsize=4096)
def _char_adv(size: int, weight: int, ch: str) -> float:
    # Pillow 未启用 raqm 时 BASIC 布局会按整数像素提示 advance，10 倍字号测量还原亚像素步进
    return _font10(size, weight).getlength(ch) / 10.0


def _advances(text: str, size: int, weight: int) -> list[float]:
    return [_char_adv(size, weight, ch) for ch in text]


def _text_box_w(text: str, size: int, weight: int, ls: float = 0.0) -> float:
    if not text:
        return 0.0
    return sum(_advances(text, size, weight)) + ls * len(text)


def _font_metrics(size: int) -> tuple[float, float]:
    return _ASCENT_EM * size, _DESCENT_EM * size


def _normal_lh(size: int) -> int:
    return max(1, round(_NORMAL_LH_EM * size))


def _baseline_from_top(top: float, size: int, lh: float | None = None) -> float:
    line_h = float(lh) if lh is not None else float(_normal_lh(size))
    a, d = _font_metrics(size)
    return top + (line_h + a - d) / 2.0


def _baseline_from_bottom(bottom: float, size: int, lh: float | None = None) -> float:
    line_h = float(lh) if lh is not None else float(_normal_lh(size))
    a, d = _font_metrics(size)
    return bottom - (line_h - a + d) / 2.0


@lru_cache(maxsize=1024)
def _fit_ellipsis(text: str, size: int, weight: int, max_w: float) -> str:
    if _text_box_w(text, size, weight, 0.0) <= max_w:
        return text
    ell_w = _char_adv(size, weight, "…")
    advs = _advances(text, size, weight)
    acc = 0.0
    keep = 0
    for i, adv in enumerate(advs):
        if acc + adv + ell_w > max_w:
            break
        acc += adv
        keep = i + 1
    if keep <= 0:
        return "…"
    return text[:keep] + "…"


@lru_cache(maxsize=256)
def _text_sprite(
    text: str,
    size: int,
    weight: int,
    color: tuple[int, int, int, int],
    ls: float = 0.0,
    shadow: tuple[int, int, float, int, int, int, int] | None = None,
    italic: bool = False,
) -> tuple[Image.Image, int, int]:
    advs = _advances(text, size, weight)
    box_w = sum(advs) + ls * max(0, len(text) - 1)
    pad = 40
    base_local = pad + int(size * 1.2)
    sw = max(4, int(math.ceil(box_w)) + 2 * pad + 40)
    sh = max(4, 2 * pad + int(size * 2.2))

    mask = Image.new("L", (sw, sh), 0)
    draw = ImageDraw.Draw(mask)
    font = _font(size, weight)
    cx = float(pad)
    for ch, adv in zip(text, advs):
        draw.text((cx, base_local), ch, font=font, fill=255, anchor="ls")
        cx += adv + ls

    if italic:
        mask = mask.transform(
            (sw, sh),
            Image.Transform.AFFINE,
            (1.0, _ITALIC_SHEAR, -_ITALIC_SHEAR * base_local, 0.0, 1.0, 0.0),
            resample=Image.Resampling.BICUBIC,
        )

    layer = Image.new("RGBA", (sw, sh), (color[0], color[1], color[2], 255))
    if color[3] != 255:
        lut = [min(255, max(0, round(v * color[3] / 255.0))) for v in range(256)]
        layer.putalpha(mask.point(lut))
    else:
        layer.putalpha(mask)

    if shadow is not None and text:
        dx, dy, sigma, sr, sg, sb, sa = shadow
        blurred = mask.filter(ImageFilter.GaussianBlur(sigma))
        shifted = Image.new("L", (sw, sh), 0)
        shifted.paste(blurred, (int(dx), int(dy)))
        if sa != 255:
            slut = [min(255, max(0, round(v * sa / 255.0))) for v in range(256)]
            shifted = shifted.point(slut)
        sh_img = Image.new("RGBA", (sw, sh), (sr, sg, sb, 255))
        sh_img.putalpha(shifted)
        sh_img.alpha_composite(layer)
        layer = sh_img

    return layer, pad, base_local


def _paste_text(
    canvas: Image.Image,
    text: str,
    x: float,
    baseline_y: float,
    size: int,
    weight: int,
    color: tuple[int, int, int, int],
    ls: float = 0.0,
    align: str = "left",
    max_w: float | None = None,
    ellipsis: bool = False,
    shadow: tuple[int, int, float, int, int, int, int] | None = None,
    italic: bool = False,
) -> None:
    if not text:
        return
    if max_w is not None and ellipsis:
        text = _fit_ellipsis(text, size, weight, max_w)
        if not text:
            return
    box_w = _text_box_w(text, size, weight, ls)
    start_x = x
    if align == "center":
        start_x = x - box_w / 2.0
    elif align == "right":
        start_x = x - box_w
    sprite, pad, base_local = _text_sprite(text, size, weight, color, ls, shadow, italic)
    canvas.alpha_composite(sprite, (int(round(start_x)) - pad, int(round(baseline_y)) - base_local))


@lru_cache(maxsize=128)
def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    scale = 4
    big = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(big)
    draw.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=max(0, int(radius)) * scale, fill=255)
    return big.resize((w, h), Image.Resampling.BILINEAR)


@lru_cache(maxsize=128)
def _panel_bg_image(
    w: int,
    h: int,
    top: tuple[int, int, int, int],
    bottom: tuple[int, int, int, int],
) -> Image.Image:
    arr = np.empty((h, w, 4), dtype=np.uint8)
    t = np.linspace(0.0, 1.0, max(1, h), dtype=np.float32)
    for ch in range(4):
        col = top[ch] + (bottom[ch] - top[ch]) * t
        arr[:, :, ch] = np.clip(np.round(np.broadcast_to(col[:, None], (h, w))), 0, 255).astype(np.uint8)
    return Image.fromarray(arr, mode="RGBA")


def _draw_border_ring(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    border: tuple[int, int, int, int],
    border_w: int = 1,
) -> None:
    if border_w <= 0 or border[3] <= 0:
        return
    ring = _rounded_mask(w, h, radius).copy()
    if w - 2 * border_w > 0 and h - 2 * border_w > 0:
        inner = _rounded_mask(w - 2 * border_w, h - 2 * border_w, max(0, radius - border_w))
        ring_inner = Image.new("L", (w, h), 0)
        ring_inner.paste(inner, (border_w, border_w))
        ring = ImageChops.subtract(ring, ring_inner)
    b_img = Image.new("RGBA", (w, h), (border[0], border[1], border[2], 255))
    lut = [min(255, max(0, round(v * border[3] / 255.0))) for v in range(256)]
    b_img.putalpha(ring.point(lut))
    canvas.alpha_composite(b_img, (x, y))


def _draw_panel(
    canvas: Image.Image,
    x: int,
    y: int,
    w: int,
    h: int,
    radius: int,
    bg_top: tuple[int, int, int, int],
    bg_bottom: tuple[int, int, int, int] | None = None,
    border: tuple[int, int, int, int] | None = None,
    border_w: int = 1,
) -> None:
    if w <= 0 or h <= 0:
        return
    bottom = bg_bottom if bg_bottom is not None else bg_top
    panel = _panel_bg_image(w, h, bg_top, bottom).copy()
    panel.putalpha(ImageChops.multiply(panel.getchannel("A"), _rounded_mask(w, h, radius)))
    canvas.alpha_composite(panel, (x, y))
    if border is not None:
        _draw_border_ring(canvas, x, y, w, h, radius, border, border_w)


@lru_cache(maxsize=64)
def _vertical_stops_gradient(
    w: int,
    h: int,
    stops: tuple[tuple[float, int, int, int, int], ...],
) -> Image.Image:
    arr = np.empty((h, w, 4), dtype=np.uint8)
    t = np.linspace(0.0, 1.0, max(1, h), dtype=np.float32)
    pos = [s[0] for s in stops]
    for ch in range(4):
        vals = [s[ch + 1] for s in stops]
        col: np.ndarray = np.interp(t, pos, vals)
        arr[:, :, ch] = np.clip(np.round(np.broadcast_to(col[:, None], (h, w))), 0, 255).astype(np.uint8)
    return Image.fromarray(arr, mode="RGBA")


@lru_cache(maxsize=16)
def _dark_tech_bg(w: int, h: int) -> Image.Image:
    y_idx, x_idx = np.mgrid[0:h, 0:w].astype(np.float32)
    px = x_idx + 0.5
    py = y_idx + 0.5

    angle = math.radians(160.0)
    dx = math.sin(angle)
    dy = -math.cos(angle)
    line_len = abs(w * dx) + abs(h * dy)
    cx, cy = w / 2.0, h / 2.0
    t = ((px - (cx - dx * line_len / 2.0)) * dx + (py - (cy - dy * line_len / 2.0)) * dy) / line_len
    t = np.clip(t, 0.0, 1.0)

    out = np.empty((h, w, 4), dtype=np.float32)
    c0 = (7.0, 11.0, 20.0)
    c1 = (13.0, 21.0, 38.0)
    for ch in range(3):
        col = np.where(
            t <= 0.52, c0[ch] + (c1[ch] - c0[ch]) * (t / 0.52), c1[ch] + (c0[ch] - c1[ch]) * ((t - 0.52) / 0.48)
        )
        out[:, :, ch] = col
    out[:, :, 3] = 255.0

    ecx, ecy = 0.5 * w, -0.1 * h
    rx = math.sqrt(2.0) * max(ecx, w - ecx)
    ry = math.sqrt(2.0) * max(ecy, h - ecy)
    dist = np.sqrt(((px - ecx) / rx) ** 2 + ((py - ecy) / ry) ** 2)
    alpha = 0.22 * np.clip(1.0 - dist / 0.55, 0.0, 1.0)
    for ch, cv in enumerate((90.0, 140.0, 220.0)):
        out[:, :, ch] = out[:, :, ch] * (1.0 - alpha) + cv * alpha

    return Image.fromarray(np.clip(np.round(out), 0, 255).astype(np.uint8), mode="RGBA")


def _effect_raw(filename: str) -> Image.Image | None:
    key = ("raw", filename)
    if key in _STATIC_IMG_CACHE:
        return _STATIC_IMG_CACHE[key]
    path = EFFECTS_DIR / filename
    if not path.is_file():
        return None
    try:
        im = Image.open(path).convert("RGBA")
    except OSError:
        return None
    _STATIC_IMG_CACHE[key] = im
    return im


@lru_cache(maxsize=64)
def _strip_bg(rc: str, w: int, h: int) -> Image.Image:
    im = _effect_raw(f"strip_{rc}.png")
    if im is None:
        return Image.new("RGBA", (w, h), (30, 34, 46, 255))
    return im.resize((w, h), Image.Resampling.BILINEAR)


@lru_cache(maxsize=32)
def _glow_resized(rc: str, w: int, h: int, flip: bool) -> Image.Image | None:
    im = _effect_raw(f"glow_{rc}.png")
    if im is None:
        return None
    out = im.resize((w, h), Image.Resampling.BILINEAR)
    if flip:
        out = out.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    return out


def _screen_composite_at(dst: Image.Image, src: Image.Image, pos: tuple[int, int], opacity: float = 1.0) -> None:
    x, y = pos
    region = dst.crop((x, y, x + src.width, y + src.height))
    scr_rgb = ImageChops.screen(region.convert("RGB"), src.convert("RGB"))
    mask = src.getchannel("A")
    if opacity != 1.0:
        lut = [min(255, max(0, round(v * opacity))) for v in range(256)]
        mask = mask.point(lut)
    merged = Image.composite(scr_rgb.convert("RGBA"), region, mask)
    dst.paste(merged, (x, y))


def _apply_light_filter(im: Image.Image, blur: float, brightness: float, saturate: float) -> Image.Image:
    out = im.convert("RGBa").filter(ImageFilter.GaussianBlur(blur)).convert("RGBA")
    r, g, b, a = out.split()
    if brightness != 1.0:
        blut = [min(255, max(0, round(v * brightness))) for v in range(256)]
        r, g, b = r.point(blut), g.point(blut), b.point(blut)
    if saturate != 1.0:
        arr = np.stack(
            [np.asarray(r, dtype=np.float32), np.asarray(g, dtype=np.float32), np.asarray(b, dtype=np.float32)],
            axis=-1,
        )
        s = saturate
        mat = np.array(
            [
                [0.213 + 0.787 * s, 0.715 - 0.715 * s, 0.072 - 0.072 * s],
                [0.213 - 0.213 * s, 0.715 + 0.285 * s, 0.072 - 0.072 * s],
                [0.213 - 0.213 * s, 0.715 - 0.715 * s, 0.072 + 0.928 * s],
            ],
            dtype=np.float32,
        )
        res = arr @ mat.T
        r = Image.fromarray(np.clip(np.round(res[:, :, 0]), 0, 255).astype(np.uint8), mode="L")
        g = Image.fromarray(np.clip(np.round(res[:, :, 1]), 0, 255).astype(np.uint8), mode="L")
        b = Image.fromarray(np.clip(np.round(res[:, :, 2]), 0, 255).astype(np.uint8), mode="L")
    return Image.merge("RGBA", (r, g, b, a))


def _light_overlay(rc: str, w: int, h: int, is_top: bool) -> Image.Image | None:
    key = ("light_overlay", rc, w, h, is_top)
    if key in _STATIC_IMG_CACHE:
        return _STATIC_IMG_CACHE[key]

    glow = _effect_raw(f"glow_{rc}.png")
    extra = _effect_raw(f"light_{'top' if is_top else 'bottom'}_{rc}_extra.png")
    if glow is None or extra is None:
        return None

    # background-image: url(glow), url(extra)：列表第一张在最上层
    layer = extra.resize((w, h), Image.Resampling.BILINEAR)
    layer.alpha_composite(glow.resize((w, h), Image.Resampling.BILINEAR))

    if rc == "r6":
        brightness, saturate, opacity = 1.55, 1.15, 1.0
    elif rc == "rs":
        brightness, saturate, opacity = 1.3, 1.0, 0.98
    else:
        brightness, saturate, opacity = 1.1, 1.0, 0.9

    layer = _apply_light_filter(layer, 3.0, brightness, saturate)

    # mask 三个色标 (0,0) / (0.55,0.55) / (1,1) 共线，等效 alpha 0→1 线性渐变
    arr = np.asarray(layer, dtype=np.float32).copy()
    ramp = (np.arange(h, dtype=np.float32) + 0.5) / float(max(1, h))
    arr[:, :, 3] = np.clip(arr[:, :, 3] * ramp[:, None] * opacity, 0.0, 255.0)
    layer = Image.fromarray(np.clip(np.round(arr), 0, 255).astype(np.uint8), mode="RGBA")

    if not is_top:
        layer = layer.transpose(Image.Transpose.FLIP_TOP_BOTTOM)

    _STATIC_IMG_CACHE[key] = layer
    return layer


def _skew_sprite_local(src: Image.Image, oy_local: float, spread: int = 2) -> tuple[Image.Image, int, int]:
    """计算相对 ex=0, ey=0 斜切后的紧凑精灵与粘贴偏移；平移 ex/ey 时只需平移粘贴点。"""
    w, h = src.size
    k = _SKEW_K
    xs = [k * (0.0 - oy_local), w + k * (0.0 - oy_local), k * (h - oy_local), w + k * (h - oy_local)]
    xmin = int(math.floor(min(xs))) - spread
    xmax = int(math.ceil(max(xs))) + spread
    ymin = -spread
    ymax = h + spread
    bw, bh = max(1, xmax - xmin), max(1, ymax - ymin)

    a, b = 1.0, -k
    c = xmin - k * ymin + k * oy_local
    d, e, f = 0.0, 1.0, ymin
    out = (
        src.convert("RGBa")
        .transform((bw, bh), Image.Transform.AFFINE, (a, b, c, d, e, f), resample=Image.Resampling.BICUBIC)
        .convert("RGBA")
    )
    return out, xmin, ymin


def _paste_skewed(canvas: Image.Image, src: Image.Image, ex: float, ey: float, oy_global: float) -> None:
    """把未斜切图 src（局部尺寸 w×h）按父坐标 (ex, ey) 与斜切中心全局 y=oy_global 做 skewX(-8deg) 后叠到 canvas。"""
    w, h = src.size
    k = _SKEW_K
    xs = [
        ex + k * (ey - oy_global),
        ex + w + k * (ey - oy_global),
        ex + k * (ey + h - oy_global),
        ex + w + k * (ey + h - oy_global),
    ]
    xmin = int(math.floor(min(xs))) - 2
    xmax = int(math.ceil(max(xs))) + 2
    ymin = int(math.floor(ey)) - 2
    ymax = int(math.ceil(ey + h)) + 2
    bw, bh = max(1, xmax - xmin), max(1, ymax - ymin)

    a, b = 1.0, -k
    c = xmin - k * ymin - ex + k * oy_global
    d, e = 0.0, 1.0
    f = ymin - ey
    out = (
        src.convert("RGBa")
        .transform((bw, bh), Image.Transform.AFFINE, (a, b, c, d, e, f), resample=Image.Resampling.BILINEAR)
        .convert("RGBA")
    )
    canvas.alpha_composite(out, (xmin, ymin))


@lru_cache(maxsize=8)
def _skewed_light_piece(rc: str, w: int, h: int, is_top: bool, oy_local: float) -> tuple[Image.Image, int, int] | None:
    ov = _light_overlay(rc, w, h, is_top)
    if ov is None:
        return None
    return _skew_sprite_local(ov, oy_local)


@lru_cache(maxsize=4)
def _skewed_splash_piece(rc: str) -> tuple[Image.Image, int, int] | None:
    sp = _effect_raw(f"splash_{rc}.png")
    if sp is None or sp.getchannel("A").getextrema()[1] == 0:
        return None
    sp_full = sp if sp.size == (172, 1100) else sp.resize((172, 1100), Image.Resampling.BILINEAR)
    return _skew_sprite_local(sp_full, 532.0)


@lru_cache(maxsize=8)
def _gear_placeholder(w: int, h: int) -> Image.Image:
    # MiSans 不含 U+2699 齿轮字符，用矢量多边形绘制等价占位图标避免豆腐块
    scale = 4
    sw, sh = w * scale, h * scale
    mask = Image.new("L", (sw, sh), 0)
    draw = ImageDraw.Draw(mask)
    cx, cy = sw / 2.0, sh / 2.0
    r_outer = 44.0 * scale
    r_root = 34.0 * scale
    r_hole = 16.0 * scale
    tooth_half_deg = 12.0

    for k in range(8):
        a0 = math.radians(k * 45.0 - tooth_half_deg)
        a1 = math.radians(k * 45.0 + tooth_half_deg)
        pts = [
            (cx + r_root * math.cos(a0), cy + r_root * math.sin(a0)),
            (cx + r_outer * math.cos(a0), cy + r_outer * math.sin(a0)),
            (cx + r_outer * math.cos(a1), cy + r_outer * math.sin(a1)),
            (cx + r_root * math.cos(a1), cy + r_root * math.sin(a1)),
        ]
        draw.polygon(pts, fill=255)
    draw.ellipse(
        (cx - r_root - 4 * scale, cy - r_root - 4 * scale, cx + r_root + 4 * scale, cy + r_root + 4 * scale), fill=255
    )
    draw.ellipse((cx - r_hole, cy - r_hole, cx + r_hole, cy + r_hole), fill=0)
    mask = mask.resize((w, h), Image.Resampling.BILINEAR).point([int(round(v * 77 / 255.0)) for v in range(256)])
    out = Image.new("RGBA", (w, h), (230, 240, 255, 255))
    out.putalpha(mask)
    return out


@lru_cache(maxsize=2)
def _strip_shadow_piece(w: int, h: int) -> tuple[Image.Image, int, int]:
    spread = 36
    k = _SKEW_K
    oy_local = h / 2.0
    xs = [k * (0.0 - oy_local), w + k * (0.0 - oy_local), k * (h - oy_local), w + k * (h - oy_local)]
    xmin = int(math.floor(min(xs))) - spread
    xmax = int(math.ceil(max(xs))) + spread
    ymin = -spread
    ymax = h + spread
    bw, bh = max(1, xmax - xmin), max(1, ymax - ymin)
    a, b = 1.0, -k
    c = xmin - k * ymin + k * oy_local
    rect = Image.new("L", (w, h), 255)
    sharp = rect.transform(
        (bw, bh), Image.Transform.AFFINE, (a, b, c, 0.0, 1.0, float(ymin)), resample=Image.Resampling.BILINEAR
    )
    mask = ImageChops.multiply(sharp.filter(ImageFilter.GaussianBlur(12.0)), ImageChops.invert(sharp))
    mask = mask.point([min(255, max(0, round(v * 0.55))) for v in range(256)])
    sh = Image.new("RGBA", (bw, bh), (0, 0, 0, 255))
    sh.putalpha(mask)
    return sh, xmin, ymin


def _decode_data_image(data_url: str) -> Image.Image | None:
    # 不缓存解码后的全尺寸原图，避免大图常驻内存；上层缓存处理后的成品小图
    if not data_url or not data_url.startswith("data:") or "," not in data_url:
        return None
    try:
        raw = base64.b64decode(data_url.split(",", 1)[1])
        im = Image.open(io.BytesIO(raw))
        return im.convert("RGBA")
    except (ValueError, OSError, binascii.Error):
        return None


@lru_cache(maxsize=32)
def _strip_figure_cover(data_url: str, w: int, h: int) -> Image.Image | None:
    im = _decode_data_image(data_url)
    if im is None:
        return None
    return ImageOps.fit(im, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.18))


@lru_cache(maxsize=64)
def _pool_figure_cover(data_url: str, w: int, h: int) -> Image.Image | None:
    im = _decode_data_image(data_url)
    if im is None:
        return None
    return ImageOps.fit(im, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))


@lru_cache(maxsize=32)
def _summary_figure_cover(data_url: str, w: int, h: int) -> Image.Image | None:
    """百连汇总卡立绘：角色立绘是近方形半身像，裁成横向卡片时重心偏上保留头肩"""
    im = _decode_data_image(data_url)
    if im is None:
        return None
    return ImageOps.fit(im, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.2))


@lru_cache(maxsize=96)
def _icon_box_sized(data_url: str, ws: int, hs: int) -> Image.Image | None:
    im = _decode_data_image(data_url)
    if im is None:
        return None
    nw, nh = im.size
    if nw <= 0 or nh <= 0:
        return None
    # 复刻 flex 容器内 img.icon { width:178%; height:auto; max-height:58%; min-width:auto } 的收缩规则
    w_spec = 1.78 * ws
    h_spec = w_spec * nh / nw
    max_h = 0.58 * hs
    if h_spec > max_h:
        h_spec = max_h
        w_spec = h_spec * nw / nh
    min_w = min(w_spec, float(nw))
    w_box = min(w_spec, max(float(ws), min_w))
    h_box = w_box * nh / nw
    if h_box > max_h:
        h_box = max_h
        w_box = h_box * nw / nh
    tw, th = max(1, round(w_box)), max(1, round(h_box))
    return im.resize((tw, th), Image.Resampling.LANCZOS)


@lru_cache(maxsize=128)
def _contain_fit(data_url: str, bw: int, bh: int) -> Image.Image | None:
    im = _decode_data_image(data_url)
    if im is None:
        return None
    return ImageOps.contain(im, (bw, bh), method=Image.Resampling.LANCZOS)


@lru_cache(maxsize=128)
def _cover_thumb(data_url: str, bw: int, bh: int, radius: int) -> Image.Image | None:
    im = _decode_data_image(data_url)
    if im is None:
        return None
    fitted = ImageOps.fit(im, (bw, bh), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    if radius <= 0:
        return fitted
    out = fitted.copy()
    out.putalpha(ImageChops.multiply(out.getchannel("A"), _rounded_mask(bw, bh, radius)))
    return out


def _draw_result_bg(w: int, h: int, has_bg: bool) -> Image.Image:
    if w in _BG_CACHE:
        return _BG_CACHE[w]
    bg_raw: Image.Image | None = None
    if has_bg and BG_PATH.is_file():
        try:
            bg_raw = Image.open(BG_PATH).convert("RGBA")
        except OSError:
            bg_raw = None
    if bg_raw is None:
        canvas = Image.new("RGBA", (w, h), (10, 12, 16, 255))
    else:
        canvas = ImageOps.fit(bg_raw, (w, h), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5)).convert("RGBA")
        shade = _vertical_stops_gradient(w, h, ((0.0, 6, 8, 12, 41), (1.0, 6, 8, 12, 87)))
        canvas.alpha_composite(shade)
    _BG_CACHE[w] = canvas
    return canvas


def _draw_strip(item: dict[str, object], w: int, h: int) -> Image.Image:
    level = _as_int(item.get("level"), 3)
    rc = _rarity_class(level)
    category = _as_str(item.get("category"))
    name = _as_str(item.get("name"))
    amount = _as_int(item.get("amount"), 1)
    position = _as_int(item.get("position"), 0)
    duplicate = bool(item.get("duplicate"))
    shard_amount = _as_int(item.get("shard_amount"), 0)
    is_up = bool(item.get("is_up"))

    strip = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    strip.alpha_composite(_strip_bg(rc, w, h))

    figure_url = _as_str(item.get("figure"))
    icon_url = _as_str(item.get("icon"))
    if figure_url and category != "fragment":
        fig = _strip_figure_cover(figure_url, w, h)
        if fig is not None:
            strip.alpha_composite(fig, (0, 0))
    elif icon_url:
        ic = _icon_box_sized(icon_url, w, h)
        if ic is not None:
            tw, th = ic.size
            pad = 36
            sh_mask = ic.getchannel("A").filter(ImageFilter.GaussianBlur(9.0))
            shifted = Image.new("L", (tw + 2 * pad, th + 2 * pad), 0)
            shifted.paste(sh_mask, (pad, pad + 6))
            sh_layer = Image.new("RGBA", shifted.size, (0, 0, 0, 255))
            sh_layer.putalpha(shifted.point([min(255, max(0, round(v * 0.6))) for v in range(256)]))
            sh_layer.alpha_composite(ic, (pad, pad))
            strip.alpha_composite(sh_layer, (round((w - tw) / 2) - pad, round((h - th) / 2) - pad))
    else:
        ph_text = (name[:1] if name else "") or "?"
        a, d = _font_metrics(52)
        ph_base = h / 2.0 + (a - d) / 2.0
        _paste_text(strip, ph_text, w / 2.0, ph_base, 52, 700, (255, 255, 255, 64), align="center")

    glow_bottom = _glow_resized(rc, w, 290, False)
    if glow_bottom is not None:
        _screen_composite_at(strip, glow_bottom, (0, h - 290), 1.0)
    glow_top = _glow_resized(rc, w, 132, True)
    if glow_top is not None:
        _screen_composite_at(strip, glow_top, (0, 0), 0.85)

    # .mini-card（z-index 5）
    if duplicate or position:
        mx = int(round(w / 2.0 - 28))
        my = h - 102

        sh_box = Image.new("L", (96, 96), 0)
        ImageDraw.Draw(sh_box).rectangle((20, 23, 75, 78), fill=255)
        sh_outside = ImageChops.invert(sh_box)
        sh = ImageChops.multiply(sh_box.filter(ImageFilter.GaussianBlur(5.0)), sh_outside)
        sh = sh.point([int(round(v * 0.5)) for v in range(256)])
        sh_img = Image.new("RGBA", (96, 96), (0, 0, 0, 255))
        sh_img.putalpha(sh)
        strip.alpha_composite(sh_img, (mx - 20, my - 20))

        card_layer = Image.new("RGBA", (56, 56), (0, 0, 0, 0))
        _draw_panel(card_layer, 0, 0, 56, 56, 0, (10, 14, 22, 89), None, (216, 185, 136, 115), 1)
        mini_img_url = _as_str(item.get("shard_icon")) or icon_url
        if mini_img_url:
            mimg = _contain_fit(mini_img_url, 46, 46)
            if mimg is not None:
                card_layer.alpha_composite(mimg, (5 + (46 - mimg.width) // 2, 5 + (46 - mimg.height) // 2))
        strip.alpha_composite(card_layer, (mx, my))

        if position:
            ptext = f"{position:02d}"
            pw = max(20, int(math.ceil(_text_box_w(ptext, 12, 800, 0.0))) + 8)
            px, py = mx - 5, my - 5
            psh_box = Image.new("L", (pw + 20, 40), 0)
            ImageDraw.Draw(psh_box).rectangle((10, 12, 10 + pw - 1, 31), fill=255)
            psh = ImageChops.multiply(psh_box.filter(ImageFilter.GaussianBlur(3.0)), ImageChops.invert(psh_box))
            psh = psh.point([int(round(v * 0.6)) for v in range(256)])
            psh_img = Image.new("RGBA", psh.size, (0, 0, 0, 255))
            psh_img.putalpha(psh)
            strip.alpha_composite(psh_img, (px - 10, py - 10))

            ps = Image.new("RGBA", (pw, 20), (200, 52, 44, 255))
            strip.alpha_composite(ps, (px, py))
            _paste_text(
                strip,
                ptext,
                px + pw / 2.0,
                _baseline_from_top(py, 12, 20.0),
                12,
                800,
                (255, 255, 255, 255),
                align="center",
            )

    # .name（z-index 6）
    strip.alpha_composite(
        _vertical_stops_gradient(w, 40, ((0.0, 5, 7, 10, 0), (0.45, 5, 7, 10, 209), (1.0, 5, 7, 10, 242))),
        (0, h - 40),
    )
    label = name
    if duplicate:
        label = f"{name}碎片"
    elif position and position in _POS_CN:
        label = f"{name}·{_POS_CN[position]}"
    _paste_text(
        strip,
        label,
        w / 2.0,
        _baseline_from_top(h - 40, 14, 40.0),
        14,
        600,
        (240, 244, 250, 235),
        align="center",
        max_w=w - 16,
        ellipsis=True,
        shadow=(0, 1, 2.0, 0, 0, 0, 230),
    )

    # z-index 7：.convert-tag、.up、.count
    if duplicate:
        r1 = "转为碎片 "
        r2 = f"x{shard_amount}"
        r1_ls = 1.0
        r1_node_w = sum(_advances(r1, 13, 700)) + r1_ls * max(0, len(r1) - 1)
        r2_w = _text_box_w(r2, 15, 700, 0.0)
        content_w = r1_node_w + 4.0 + r2_w
        tag_w = int(math.ceil(content_w)) + 22
        tag_h = 29
        tx = int(round(w / 2.0 - tag_w / 2.0))
        ty = 46
        tag = Image.new("RGBA", (tag_w, tag_h), (0, 0, 0, 0))
        _draw_panel(tag, 0, 0, tag_w, tag_h, 0, (10, 26, 46, 209), None, (120, 190, 255, 217), 1)
        tag_base_local = _baseline_from_top(4, 15, float(_normal_lh(15)))
        _paste_text(tag, r1, 11, tag_base_local, 13, 700, (207, 232, 255, 255), ls=r1_ls)
        _paste_text(tag, r2, 11 + r1_node_w + 4.0, tag_base_local, 15, 700, (255, 233, 168, 255), ls=0.0)
        strip.alpha_composite(tag, (tx, ty))

    if is_up and level >= 6 and not duplicate:
        up_w = int(math.ceil(_text_box_w("UP", 11, 800, 1.0))) + 12
        up_panel = Image.new("RGBA", (up_w, 20), (0, 0, 0, 0))
        _draw_panel(up_panel, 0, 0, up_w, 20, 0, (216, 185, 136, 242))
        strip.alpha_composite(up_panel, (8, 4))
        _paste_text(strip, "UP", 14, _baseline_from_top(4, 11), 11, 800, (32, 24, 8, 255), ls=1.0)

    if category != "fragment" and amount > 1:
        _paste_text(
            strip,
            f"x{amount}",
            w - 10,
            _baseline_from_top(4, 22),
            22,
            800,
            (255, 255, 255, 255),
            ls=1.0,
            align="right",
            shadow=(0, 2, 4.0, 0, 0, 0, 217),
            italic=True,
        )

    return strip


def _draw_fade_line(canvas: Image.Image, x0: int, x1: int, y: int, left_solid: bool) -> None:
    w = x1 - x0
    if w <= 0:
        return
    ramp = np.linspace(0.0, 1.0, w, dtype=np.float32)
    if not left_solid:
        ramp = 1.0 - ramp
    arr = np.zeros((1, w, 4), dtype=np.uint8)
    arr[0, :, 0] = 232
    arr[0, :, 1] = 238
    arr[0, :, 2] = 246
    arr[0, :, 3] = np.clip(np.round(ramp * 89), 0, 255).astype(np.uint8)
    canvas.alpha_composite(Image.fromarray(arr, mode="RGBA"), (x0, y))


def _draw_result_sync(ctx: dict[str, object]) -> bytes | None:
    try:
        draw_type = _as_int(ctx.get("draw_type"), 10)
        single = draw_type == 1
        items = _as_dict_list(ctx.get("items"))

        wc = 1000 if single else 2000
        hc = 1100
        canvas = _draw_result_bg(wc, hc, bool(_as_str(ctx.get("background")))).copy()

        ws = 300 if single else 172
        hs = 880 if single else 828
        strip_top = 96 if single else 118
        n = len(items)
        total_w = n * ws + max(0, n - 1) * 8
        x0 = (wc - total_w) / 2.0

        # z-index 2：.strips
        sh_piece, sh_dx, sh_dy = _strip_shadow_piece(ws, hs)
        for i, item in enumerate(items):
            ex = x0 + i * (ws + 8)
            strip_img = _draw_strip(item, ws, hs)
            canvas.alpha_composite(sh_piece, (int(round(ex)) + sh_dx, strip_top + sh_dy))
            _paste_skewed(canvas, strip_img, ex, float(strip_top), strip_top + hs / 2.0)

        # z-index 3：.light-layer
        for i, item in enumerate(items):
            rc = _rarity_class(_as_int(item.get("level"), 3))
            if rc == "rb":
                continue
            ex = x0 + i * (ws + 8)
            if single:
                top_h, bot_h = 96, 124
                top_y, bot_y = 0, 976
            else:
                top_h = {"r6": 118, "rs": 96, "ra": 74}[rc]
                bot_h = {"r6": 154, "rs": 126, "ra": 96}[rc]
                top_y, bot_y = 118 - top_h, 946
            top_piece = _skewed_light_piece(rc, ws, top_h, True, 550.0 - top_y)
            if top_piece is not None:
                ov, dx, dy = top_piece
                canvas.alpha_composite(ov, (int(round(ex)) + dx, top_y + dy))
            bot_piece = _skewed_light_piece(rc, ws, bot_h, False, 550.0 - bot_y)
            if bot_piece is not None:
                ov, dx, dy = bot_piece
                canvas.alpha_composite(ov, (int(round(ex)) + dx, bot_y + dy))

        # z-index 4：.splash-layer（仅十连，transform-origin: 50% 532px）
        if not single:
            for i, item in enumerate(items):
                rc = _rarity_class(_as_int(item.get("level"), 3))
                sp_piece = _skewed_splash_piece(rc)
                if sp_piece is None:
                    continue
                ov, dx, dy = sp_piece
                ex = 104 + 180 * i
                canvas.alpha_composite(ov, (ex + dx, dy))

        # z-index 10：顶栏
        pool_name = _as_str(ctx.get("pool_name"))
        avatar_url = _as_str(ctx.get("avatar"))
        has_avatar = bool(avatar_url)
        pl_left = 40 if single else 56
        pl_fs = 26 if single else 30
        pl_lh = _normal_lh(pl_fs)
        ImageDraw.Draw(canvas).rectangle((pl_left, 34, pl_left + 4, 34 + pl_lh - 1), fill=(216, 185, 136, 255))
        _paste_text(
            canvas,
            pool_name,
            pl_left + 23,
            _baseline_from_top(34, pl_fs),
            pl_fs,
            700,
            (238, 242, 248, 255),
            ls=4.0,
            shadow=(0, 2, 6.0, 0, 0, 0, 204),
        )

        daily_text = f"6★UP ×{_as_int(ctx.get('up_count'), 0)} ｜ 距上次 UP {_as_int(ctx.get('since_up'), 0)} 抽 ｜ 今日 {_as_int(ctx.get('daily_count'), 0)} 抽"
        daily_right = wc - (118 if has_avatar else 56)
        _paste_text(
            canvas, daily_text, daily_right, _baseline_from_top(44, 17), 17, 400, _DIM_SUMMARY, ls=2.0, align="right"
        )

        if has_avatar:
            av = _cover_thumb(avatar_url, 50, 50, 25)
            ax = wc - 104
            ay = 22
            circ = Image.new("L", (200, 200), 0)
            ImageDraw.Draw(circ).ellipse((0, 0, 199, 199), fill=255)
            circ = circ.resize((50, 50), Image.Resampling.BILINEAR)
            if av is not None:
                av2 = av.copy()
                av2.putalpha(ImageChops.multiply(av2.getchannel("A"), circ))
                canvas.alpha_composite(av2, (ax + 1, ay + 1))
            rmask = Image.new("L", (208, 208), 0)
            ImageDraw.Draw(rmask).ellipse((0, 0, 207, 207), outline=255, width=4)
            rmask = rmask.resize((52, 52), Image.Resampling.BILINEAR).point([int(round(v * 0.7)) for v in range(256)])
            rlayer = Image.new("RGBA", (52, 52), (216, 185, 136, 255))
            rlayer.putalpha(rmask)
            canvas.alpha_composite(rlayer, (ax, ay))

        # z-index 10：底栏
        hint_fs = 20
        hint_lh = _normal_lh(hint_fs)
        hint_box_bottom = hc - 46
        hint_base = _baseline_from_bottom(hint_box_bottom, hint_fs, hint_lh)
        _paste_text(
            canvas,
            "点击任意位置关闭",
            wc / 2.0,
            hint_base,
            hint_fs,
            400,
            (232, 238, 246, 158),
            ls=8.0,
            align="center",
            shadow=(0, 2, 4.0, 0, 0, 0, 204),
        )

        hint_text_w = _text_box_w("点击任意位置关闭", hint_fs, 400, 8.0)
        line_w = 90 if single else 320
        line_y = int(round(hint_box_bottom - hint_lh / 2.0))
        gap_px = 26
        left_line_end = int(round(wc / 2.0 - hint_text_w / 2.0)) - gap_px
        left_line_start = left_line_end - line_w
        _draw_fade_line(canvas, left_line_start, left_line_end, line_y, False)
        right_line_start = int(round(wc / 2.0 + hint_text_w / 2.0)) + gap_px
        _draw_fade_line(canvas, right_line_start, right_line_start + line_w, line_y, True)

        sig = _as_str(ctx.get("signature_code"))
        if sig:
            sig_fs = 13
            _paste_text(
                canvas,
                f"特征码: {sig}",
                56,
                _baseline_from_bottom(hc - 22, sig_fs),
                sig_fs,
                400,
                (200, 208, 220, 82),
                ls=1.0,
            )

        _paste_text(
            canvas,
            "PGRGachaSim",
            wc - 56,
            _baseline_from_bottom(hc - 22, 13),
            13,
            400,
            (200, 208, 220, 71),
            ls=1.0,
            align="right",
        )

        out = io.BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=_JPEG_QUALITY)
        return out.getvalue()
    except Exception as e:
        logger.warning(f"[战双·模拟抽卡] PIL 抽卡结果图渲染失败: {e}")
        return None


@to_thread
def render_result_pil(ctx: dict[str, object]) -> bytes | None:
    return _draw_result_sync(ctx)


def _draw_summary_sync(ctx: dict[str, object]) -> bytes | None:
    try:
        pool_name = _as_str(ctx.get("pool_name"))
        total = _as_int(ctx.get("total"), 0)
        signature_code = _as_str(ctx.get("signature_code"))
        daily_count = _as_int(ctx.get("daily_count"), 0)
        up_count = _as_int(ctx.get("up_count"), 0)
        since_up = _as_int(ctx.get("since_up"), 0)
        counts = _as_dict(ctx.get("counts"))
        high = _as_dict_list(ctx.get("high"))

        # 汇总卡改为立绘展示：4 列网格，每卡上方 400px 立绘、下方 104px 信息区
        card_w, fig_h, info_h, gap = 462, 400, 104, 20
        card_h = fig_h + info_h
        step_x, step_y = card_w + 20, card_h + gap
        high_count = len(high)
        rows = (high_count + 3) // 4 if high_count > 0 else 0
        cards_h = (rows * step_y - gap) if rows > 0 else 110
        footer_y = 288 + cards_h + 44
        height = footer_y + 80
        w = 2000

        canvas = _dark_tech_bg(w, height).copy()

        _paste_text(canvas, f"{pool_name} · 百连汇总", 64, _baseline_from_top(44, 40), 40, 700, _TEXT, ls=6.0)
        stats_text = f"6★UP ×{up_count} ｜ 距上次 UP {since_up} 抽 ｜ 今日 {daily_count} 抽"
        _paste_text(
            canvas, stats_text, w - 64, _baseline_from_top(58, 21), 21, 400, _DIM_SUMMARY, ls=2.0, align="right"
        )

        canvas.alpha_composite(Image.new("RGBA", (w - 128, 1), _LINE), (64, 120))

        chip_specs: list[tuple[int, list[tuple[str, tuple[int, int, int, int]]]]] = [
            (64, [("共 ", _TEXT), (str(total), _TEXT_GOLD), (" 抽", _TEXT)]),
            (276, [("6★ ", _TEXT), (f"×{_as_int(counts.get('6'), 0)}", _TEXT_GOLD)]),
            (472, [("5★ ", _TEXT), (f"×{_as_int(counts.get('5'), 0)}", _TEXT_GOLD)]),
            (668, [("4★ ", _TEXT), (f"×{_as_int(counts.get('4'), 0)}", _TEXT_GOLD)]),
            (864, [("其他 ", _TEXT), (f"×{_as_int(counts.get('3'), 0)}", _TEXT_GOLD)]),
        ]
        chip_base = _baseline_from_top(153, 22, 52.0)
        for left, runs in chip_specs:
            content_w = sum(_text_box_w(t, 22, 700, 2.0) for t, _ in runs)
            cw = int(math.ceil(content_w)) + 50
            _draw_panel(canvas, left, 152, cw, 54, 8, (28, 42, 70, 89), None, _LINE, 1)
            cur_x = left + 25.0
            for text, col in runs:
                _paste_text(canvas, text, cur_x, chip_base, 22, 700, col, ls=2.0)
                cur_x += _text_box_w(text, 22, 700, 2.0)

        _paste_text(canvas, "5★ 及以上", 64, _baseline_from_top(236, 26), 26, 700, _TEXT, ls=4.0)
        if high_count == 0:
            _paste_text(
                canvas, "本次百连未出现 5★ 及以上", 64, _baseline_from_top(292, 24), 24, 400, _DIM_SUMMARY, ls=2.0
            )

        for idx, item in enumerate(high):
            level = _as_int(item.get("level"), 0)
            is_up = bool(item.get("is_up")) and level >= 6
            cx = 64 + (idx % 4) * step_x
            cy = 288 + (idx // 4) * step_y
            layer = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
            _draw_panel(layer, 0, 0, card_w, card_h, 12, (28, 42, 70, 217), (10, 16, 30, 242), None)

            # 立绘优先；武器/辅助机等无立绘的用图标居中放大兜底
            fig_url = _as_str(item.get("figure"))
            fig = _summary_figure_cover(fig_url, card_w - 2, fig_h) if fig_url else None
            if fig is not None:
                layer.alpha_composite(fig, (1, 1))
            else:
                icon_url = _as_str(item.get("icon"))
                ic = _contain_fit(icon_url, 300, 300) if icon_url else None
                if ic is not None:
                    layer.alpha_composite(
                        ic, (1 + (card_w - 2 - ic.width) // 2, 1 + (fig_h - ic.height) // 2)
                    )
                else:
                    layer.alpha_composite(_gear_placeholder(card_w - 2, fig_h), (1, 1))

            # 卡图底部渐隐到面板底色，信息区与立绘自然衔接
            fade_h = 96
            layer.alpha_composite(
                _vertical_stops_gradient(
                    card_w - 2, fade_h, ((0.0, 10, 16, 30, 0), (1.0, 10, 16, 30, 235))
                ),
                (1, 1 + fig_h - fade_h),
            )

            if is_up:
                up_w = int(math.ceil(_text_box_w("UP", 18, 800, 2.0))) + 22
                ux, uy = card_w - 14 - up_w, 14
                _draw_panel(layer, ux, uy, up_w, 30, 6, (200, 52, 44, 230))
                _paste_text(
                    layer, "UP", ux + 11, _baseline_from_top(uy, 18, 30.0), 18, 800, (255, 255, 255, 255), ls=2.0
                )

            _paste_text(
                layer,
                _as_str(item.get("name")),
                20,
                _baseline_from_top(fig_h + 14, 26, 36.0),
                26,
                700,
                _TEXT,
                max_w=card_w - 40,
                ellipsis=True,
            )
            meta = f"第 {_as_int(item.get('pity_count'), 0)} 抽 · {level}★"
            if bool(item.get("duplicate")):
                meta += f" · 转碎片×{_as_int(item.get('shard_amount'), 0)}"
            _paste_text(
                layer,
                meta,
                20,
                _baseline_from_top(fig_h + 56, 20, 28.0),
                20,
                400,
                _DIM_SUMMARY,
                max_w=card_w - 40,
                ellipsis=True,
            )

            # 整卡圆角裁切后补描边，避免立绘直角压到圆角边框
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), _rounded_mask(card_w, card_h, 12)))
            _draw_border_ring(layer, 0, 0, card_w, card_h, 12, _LINE_UP if is_up else _LINE, 1)
            canvas.alpha_composite(layer, (cx, cy))

        footer_text = f"详细出货记录见「抽卡记录」 · {signature_code} · PGRGachaSim"
        _paste_text(
            canvas,
            footer_text,
            w / 2.0,
            _baseline_from_top(footer_y, 19),
            19,
            400,
            (230, 236, 245, 82),
            ls=2.0,
            align="center",
        )

        out = io.BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=_JPEG_QUALITY)
        return out.getvalue()
    except Exception as e:
        logger.warning(f"[战双·模拟抽卡] PIL 百连汇总图渲染失败: {e}")
        return None


@to_thread
def render_summary_pil(ctx: dict[str, object]) -> bytes | None:
    return _draw_summary_sync(ctx)


def _draw_pool_select_sync(ctx: dict[str, object]) -> bytes | None:
    try:
        cards = _as_dict_list(ctx.get("cards"))
        side_cards = _as_dict_list(ctx.get("side_cards"))
        prefix = _as_str(ctx.get("prefix"), "pgr")
        title = _as_str(ctx.get("title"), "切换卡池")
        side_title = _as_str(ctx.get("side_title"), "联动卡池")
        has_collab = bool(side_cards)

        # 布局参数与 templates/pool_select.html 的 absolute 坐标一一对应：
        # 内宽 1872 排 3 列（版本 2 列 + 最右联动列），卡宽 608、列距 24、卡图高 290
        w = 2000
        card_w = _as_int(ctx.get("card_w"), 608)
        gap = 24
        col_step = _as_int(ctx.get("col_step"), card_w + gap)
        cols = max(1, _as_int(ctx.get("cols"), 2))
        max_roles = max([len(_as_dict_list(c.get("roles"))) for c in [*cards, *side_cards]] or [1]) or 1
        card_h = _as_int(ctx.get("card_h"), 344 + max_roles * 62)
        step_y = _as_int(ctx.get("step_y"), card_h + gap)
        rows_main = (len(cards) + cols - 1) // cols if cards else 0
        rows = max(rows_main, len(side_cards), 1)
        grid_h = _as_int(ctx.get("grid_h"), rows * step_y - gap)
        side_left = _as_int(ctx.get("side_left"), cols * col_step)
        side_width = _as_int(ctx.get("side_width"), card_w)
        divider_h = _as_int(ctx.get("divider_h"), grid_h + 72)
        total_h = _as_int(ctx.get("total_h"), 150 + grid_h + 66)
        canvas = _dark_tech_bg(w, total_h).copy()

        # 标题：版本卡池居中于左侧两列，联动卡池标题居中于最右列
        title_w = cols * col_step - (col_step - card_w)
        _paste_text(
            canvas,
            title,
            64 + title_w / 2.0,
            _baseline_from_top(32, 46, 54.0),
            46,
            700,
            _SELECT_TEXT,
            ls=10.0,
            align="center",
            max_w=title_w,
            ellipsis=True,
        )
        if has_collab:
            _paste_text(
                canvas,
                side_title,
                64 + side_left + side_width / 2.0,
                _baseline_from_top(32, 40, 54.0),
                40,
                700,
                _TEXT_GOLD,
                ls=6.0,
                align="center",
                max_w=side_width,
                ellipsis=True,
            )
            # 竖向分隔线：金色 35% → 蓝灰 22%（120px 处）→ 蓝灰 10%
            stop_mid = min(1.0, 120.0 / max(1, divider_h))
            divider = _vertical_stops_gradient(
                2,
                divider_h,
                (
                    (0.0, 232, 166, 66, 89),
                    (stop_mid, 120, 160, 220, 56),
                    (1.0, 120, 160, 220, 26),
                ),
            )
            canvas.alpha_composite(divider, (64 + side_left - 13, 94))

        sub_text = f"回复 {prefix}切换卡池 编号或名称 选择（如：卡俄斯 命运）· 每格下方为编号"
        if has_collab:
            sub_text += f" · 最右列为{side_title}（金色描边）"
        _paste_text(
            canvas,
            sub_text,
            w / 2.0,
            _baseline_from_top(94, 24),
            24,
            400,
            _DIM_SELECT,
            ls=2.0,
            align="center",
            max_w=w - 128,
            ellipsis=True,
        )

        def _draw_card(card: dict[str, object], x: int, y: int, is_side: bool) -> None:
            layer = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
            _draw_panel(layer, 0, 0, card_w, card_h, 12, (28, 42, 70, 217), (10, 16, 30, 242), None)

            fig_url = _as_str(card.get("figure"))
            fig = _pool_figure_cover(fig_url, card_w - 2, 290) if fig_url else None
            if fig is not None:
                layer.alpha_composite(fig, (1, 1))
            else:
                layer.alpha_composite(_gear_placeholder(card_w - 2, 290), (1, 1))

            _paste_text(
                layer,
                _as_str(card.get("name")),
                card_w / 2.0,
                _baseline_from_top(301, 28, 36.0),
                28,
                700,
                _SELECT_TEXT,
                align="center",
                max_w=card_w - 26,
                ellipsis=True,
            )

            for j, role in enumerate(_as_dict_list(card.get("roles"))):
                rname = _as_str(role.get("name"))
                theme_no = role.get("theme_no", 0)
                fate_no = role.get("fate_no", 0)
                theme_label = _as_str(role.get("theme_label")) or "主题"
                fate_label = _as_str(role.get("fate_label")) or "命运"
                _paste_text(
                    layer,
                    rname,
                    15,
                    _baseline_from_top(345 + j * 62, 22, 28.0),
                    22,
                    400,
                    _SELECT_TEXT,
                    max_w=card_w - 30,
                    ellipsis=True,
                )
                _paste_text(
                    layer,
                    f"{theme_label}{theme_no} · {fate_label}{fate_no}",
                    15,
                    _baseline_from_top(373 + j * 62, 20, 26.0),
                    20,
                    700,
                    _TEXT_GOLD,
                    max_w=card_w - 30,
                    ellipsis=True,
                )

            # overflow:hidden 圆角裁切后补边框；联动卡用金色描边 + 内阴影
            layer.putalpha(ImageChops.multiply(layer.getchannel("A"), _rounded_mask(card_w, card_h, 12)))
            border = (232, 166, 66, 89) if is_side else _LINE
            _draw_border_ring(layer, 0, 0, card_w, card_h, 12, border, 1)
            if is_side:
                _draw_border_ring(layer, 1, 1, card_w - 2, card_h - 2, 11, (232, 166, 66, 20), 1)
            canvas.alpha_composite(layer, (x, y))

        for i, card in enumerate(cards):
            _draw_card(card, 64 + (i % cols) * col_step, 150 + (i // cols) * step_y, False)
        for i, card in enumerate(side_cards):
            _draw_card(card, 64 + side_left, 150 + i * step_y, True)

        _paste_text(
            canvas,
            "PGRGachaSim by Xbaiyz12",
            w / 2.0,
            _baseline_from_bottom(total_h - 16, 20),
            20,
            400,
            _DIM_SELECT,
            ls=2.0,
            align="center",
        )

        out = io.BytesIO()
        canvas.convert("RGB").save(out, format="JPEG", quality=_JPEG_QUALITY)
        return out.getvalue()
    except Exception as e:
        logger.warning(f"[战双·模拟抽卡] PIL 卡池选择图渲染失败: {e}")
        return None


@to_thread
def render_pool_select_pil(ctx: dict[str, object]) -> bytes | None:
    return _draw_pool_select_sync(ctx)
