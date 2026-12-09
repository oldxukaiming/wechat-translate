"""微信截图翻译风格的原位译文渲染器。

特性：
1. 自动采样每个 OCR 文本块外缘背景颜色（中位数），自适应 Teams 深色/浅色主题与彩色气泡；
2. 根据感知亮度自动匹配高对比度字体颜色（深底白字、浅底黑字）；
3. 自动加载 Windows 微软雅黑字体，二分查找最佳字号并支持中英文混排按像素宽度折行；
4. 记录每个译文块的渲染边界，支持 GUI 中鼠标点击任意译文块即时复制原文/译文。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from translator import TextBlock

_FONT_CACHE: dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}
_FONT_PATH_RESOLVED: Optional[str] = None


def _find_cjk_font() -> str:
    global _FONT_PATH_RESOLVED
    if _FONT_PATH_RESOLVED is not None:
        return _FONT_PATH_RESOLVED

    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        r"C:\Windows\Fonts\arial.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            _FONT_PATH_RESOLVED = path
            return path
    _FONT_PATH_RESOLVED = ""
    return ""


def _get_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = max(10, min(72, int(size)))
    path = _find_cjk_font()
    if not path:
        return ImageFont.load_default()
    key = (path, size)
    font = _FONT_CACHE.get(key)
    if font is None:
        font = ImageFont.truetype(path, size=size)
        _FONT_CACHE[key] = font
    return font


def _sample_background_color(
    img_arr: np.ndarray, x1: int, y1: int, x2: int, y2: int
) -> Tuple[int, int, int]:
    """采样文字框外围一圈 3px 像素的中位数 RGB 作为背景色，抗噪且贴合气泡底色。"""
    h, w, _ = img_arr.shape
    pad = 3
    ox1 = max(0, x1 - pad)
    oy1 = max(0, y1 - pad)
    ox2 = min(w, x2 + pad)
    oy2 = min(h, y2 + pad)

    samples = []
    if oy1 < y1 and ox2 > ox1:
        samples.append(img_arr[oy1:y1, ox1:ox2].reshape(-1, 3))
    if y2 < oy2 and ox2 > ox1:
        samples.append(img_arr[y2:oy2, ox1:ox2].reshape(-1, 3))
    if ox1 < x1 and y2 > y1:
        samples.append(img_arr[y1:y2, ox1:x1].reshape(-1, 3))
    if x2 < ox2 and y2 > y1:
        samples.append(img_arr[y1:y2, x2:ox2].reshape(-1, 3))

    if not samples:
        patch = img_arr[max(0, y1) : min(h, y2), max(0, x1) : min(w, x2)].reshape(-1, 3)
        if patch.size == 0:
            return (255, 255, 255)
        med = np.median(patch, axis=0)
    else:
        border = np.concatenate(samples, axis=0)
        if border.size == 0:
            return (255, 255, 255)
        med = np.median(border, axis=0)

    return (int(med[0]), int(med[1]), int(med[2]))


def _choose_text_color(bg: Tuple[int, int, int]) -> Tuple[int, int, int, int]:
    """按感知亮度自动选择高可读性文字颜色。"""
    luma = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    if luma < 140:
        return (245, 247, 250, 255)
    return (20, 24, 31, 255)


def _choose_border_color(bg: Tuple[int, int, int]) -> Tuple[int, int, int, int]:
    luma = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    if luma < 140:
        return (255, 255, 255, 36)
    return (0, 0, 0, 28)


def _wrap_text(
    text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_width: float
) -> List[str]:
    """支持中英文混排的按像素宽度智能折行。"""
    if max_width <= 12:
        return [text]

    lines: List[str] = []
    for raw_para in text.splitlines() or [""]:
        if not raw_para:
            lines.append("")
            continue
        cur = ""
        # 英文尽量按空格断词，中文可逐字断行
        tokens: List[str] = []
        buf = ""
        for ch in raw_para:
            if ord(ch) < 128 and not ch.isspace():
                buf += ch
            else:
                if buf:
                    tokens.append(buf)
                    buf = ""
                tokens.append(ch)
        if buf:
            tokens.append(buf)

        for tok in tokens:
            candidate = cur + tok
            if font.getlength(candidate) <= max_width:
                cur = candidate
            else:
                if cur.strip():
                    lines.append(cur.rstrip())
                    cur = tok.lstrip()
                else:
                    # 单个超长英文单词硬切分
                    piece = ""
                    for ch in tok:
                        if font.getlength(piece + ch) <= max_width or not piece:
                            piece += ch
                        else:
                            lines.append(piece)
                            piece = ch
                    cur = piece
        if cur:
            lines.append(cur.rstrip())
    return lines or [""]


def _fit_text_layout(
    text: str, box_w: int, box_h: int, line_count_hint: int = 1
) -> Tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, List[str], int]:
    """二分寻找能优雅塞进目标矩形框内的最大字号。"""
    pad_x = 8
    pad_y = 4
    avail_w = max(24, box_w - pad_x)
    avail_h = max(16, box_h - pad_y)

    # 估算理想最大字号（参考原始行高，避免短词字号暴涨显得突兀）
    est_line_h = box_h / max(1, line_count_hint)
    max_font = max(12, min(42, int(est_line_h * 0.85)))
    min_font = 11

    best_font = _get_font(min_font)
    best_lines = _wrap_text(text, best_font, avail_w)
    best_line_step = int(min_font * 1.25)

    lo, hi = min_font, max_font
    while lo <= hi:
        mid = (lo + hi) // 2
        font = _get_font(mid)
        wrapped = _wrap_text(text, font, avail_w)
        line_step = max(mid + 2, int(mid * 1.24))
        total_h = len(wrapped) * line_step
        if total_h <= avail_h:
            best_font = font
            best_lines = wrapped
            best_line_step = line_step
            lo = mid + 1
        else:
            hi = mid - 1

    return best_font, best_lines, best_line_step


@dataclass
class RenderedRegion:
    """记录原位译文图上每个可点击的译文块区域。"""

    rect: Tuple[int, int, int, int]
    block: TextBlock


def render_translated_overlay(
    image: Image.Image,
    blocks: List[TextBlock],
    opacity: float = 0.95,
) -> Tuple[Image.Image, List[RenderedRegion]]:
    """将译文块按原位置渲染到 Teams 截图中，返回合成图与交互区域列表。"""
    base = image.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    img_arr = np.asarray(image.convert("RGB"))
    alpha_val = max(60, min(255, int(round(opacity * 255))))

    regions: List[RenderedRegion] = []
    img_w, img_h = base.size

    for blk in blocks:
        if blk.skipped or not blk.translated or blk.translated.strip() == blk.text.strip():
            continue

        x1 = max(0, int(blk.left) - 3)
        y1 = max(0, int(blk.top) - 2)
        x2 = min(img_w, int(blk.right) + 3)
        y2 = min(img_h, int(blk.bottom) + 2)
        bw = x2 - x1
        bh = y2 - y1
        if bw < 12 or bh < 10:
            continue

        bg_rgb = _sample_background_color(img_arr, x1, y1, x2, y2)
        fg_rgba = _choose_text_color(bg_rgb)
        border_rgba = _choose_border_color(bg_rgb)

        font, wrapped, line_step = _fit_text_layout(
            blk.translated, bw, bh, line_count_hint=max(1, len(blk.lines))
        )

        # 如果最小字号仍然超出原框高度，适度向下微扩底框确保文字完整可读
        needed_h = len(wrapped) * line_step + 6
        if needed_h > bh:
            extra = min(needed_h - bh, 80)
            y2 = min(img_h, y2 + extra)
            bh = y2 - y1

        radius = max(3, min(8, bh // 5))
        draw.rounded_rectangle(
            [x1, y1, x2, y2],
            radius=radius,
            fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], alpha_val),
            outline=border_rgba,
            width=1,
        )

        total_text_h = len(wrapped) * line_step
        cur_y = y1 + max(2, (bh - total_text_h) // 2)
        for line_str in wrapped:
            if cur_y + line_step * 0.5 > y2 + 4:
                break
            draw.text((x1 + 4, cur_y), line_str, font=font, fill=fg_rgba)
            cur_y += line_step

        regions.append(RenderedRegion(rect=(x1, y1, x2, y2), block=blk))

    composed = Image.alpha_composite(base, overlay).convert("RGB")
    return composed, regions
