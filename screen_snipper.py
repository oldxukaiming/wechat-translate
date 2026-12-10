"""跨多显示器全屏直接画框选区组件（类微信截图体验，支持异构 DPI 与负坐标副屏）。

设计亮点：
1. 为每块显示器分别创建独立的无边框置顶遮罩窗口，通过 Win32 SetWindowPos 精确落位到物理坐标
   (ml, mt, mw, mh)，彻底规避 Tkinter geometry 将负坐标 -1087 误解析为“距底边偏移”的问题；
2. 冻结每块显示器的真实画面并叠加微暗遮罩，拖拽时选区内部实时还原 100% 高亮清晰画面，
   同时显示亮青色边框与实时像素尺寸；
3. 使用 Win32 GetCursorPos 读取全局物理像素坐标，天然支持在主屏、4K 副屏以及跨两块显示器连续拉框；
4. 完美适配 Citrix 远程桌面、全屏视频/PPT 及任何无法枚举独立子窗口的场景。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import tkinter as tk
from typing import Callable, List, Optional, Tuple

from PIL import Image, ImageEnhance, ImageTk

from window_capture import (
    capture_screen_rect,
    enable_dpi_awareness,
    get_monitors,
)

user32 = ctypes.windll.user32
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_SHOWWINDOW = 0x0040
SWP_NOACTIVATE = 0x0010

user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND


def _get_cursor_physical_pos() -> Tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


class _MonitorOverlay:
    """单块显示器上的独立全屏遮罩窗口。"""

    def __init__(
        self,
        parent: tk.Misc,
        rect: Tuple[int, int, int, int],
        raw_img: Optional[Image.Image],
        on_down: Callable[[], None],
        on_move: Callable[[], None],
        on_up: Callable[[], None],
        on_cancel: Callable[[], None],
    ) -> None:
        self.rect = rect
        ml, mt, mr, mb = rect
        self.width = max(1, mr - ml)
        self.height = max(1, mb - mt)
        self.raw_img = raw_img

        self.win = tk.Toplevel(parent)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg="#000000")

        self.canvas = tk.Canvas(
            self.win,
            width=self.width,
            height=self.height,
            bg="#000000",
            highlightthickness=0,
            cursor="crosshair",
        )
        self.canvas.pack(fill="both", expand=True)

        self._bg_photo: Optional[ImageTk.PhotoImage] = None
        self._crop_photo: Optional[ImageTk.PhotoImage] = None
        self._crop_img_id: Optional[int] = None
        self._rect_id: Optional[int] = None
        self._size_bg_id: Optional[int] = None
        self._size_txt_id: Optional[int] = None

        if raw_img is not None:
            # 冻结桌面并轻微压暗作为底图
            dim = ImageEnhance.Brightness(raw_img).enhance(0.52)
            self._bg_photo = ImageTk.PhotoImage(dim)
            self.canvas.create_image(0, 0, anchor="nw", image=self._bg_photo)
        else:
            # 无法截屏时的半透明兜底
            self.win.attributes("-alpha", 0.35)

        # 顶部居中操作提示条
        tip_w = 500
        cx = self.width // 2
        self.canvas.create_rectangle(
            cx - tip_w // 2,
            18,
            cx + tip_w // 2,
            52,
            fill="#181A1F",
            outline="#00D2FF",
            width=1,
        )
        self.canvas.create_text(
            cx,
            35,
            text="按住鼠标左键拖拽画框选取要翻译的区域 · 松开确认 · 右键或 ESC 取消",
            fill="#FFFFFF",
            font=("Microsoft YaHei UI", 10, "bold"),
        )

        self.win.update_idletasks()
        hwnd = user32.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
        user32.SetWindowPos(hwnd, HWND_TOPMOST, ml, mt, self.width, self.height, SWP_SHOWWINDOW)

        self.canvas.bind("<ButtonPress-1>", lambda _e: on_down())
        self.canvas.bind("<B1-Motion>", lambda _e: on_move())
        self.canvas.bind("<ButtonRelease-1>", lambda _e: on_up())
        self.canvas.bind("<ButtonPress-3>", lambda _e: on_cancel())
        self.win.bind("<Escape>", lambda _e: on_cancel())

    def update_selection(self, sel_rect: Optional[Tuple[int, int, int, int]]) -> None:
        """在当前显示器上渲染选区交集（亮青色框 + 框内原图高亮 + 尺寸角标）。"""
        for item_id in (self._crop_img_id, self._rect_id, self._size_bg_id, self._size_txt_id):
            if item_id is not None:
                self.canvas.delete(item_id)
        self._crop_img_id = None
        self._rect_id = None
        self._size_bg_id = None
        self._size_txt_id = None
        self._crop_photo = None

        if sel_rect is None:
            return

        ml, mt, mr, mb = self.rect
        sl, st, sr, sb = sel_rect
        il = max(ml, sl)
        it = max(mt, st)
        ir = min(mr, sr)
        ib = min(mb, sb)
        if ir - il < 2 or ib - it < 2:
            return

        lx1, ly1 = il - ml, it - mt
        lx2, ly2 = ir - ml, ib - mt

        if self.raw_img is not None:
            cx1 = max(0, min(self.raw_img.width - 1, lx1))
            cy1 = max(0, min(self.raw_img.height - 1, ly1))
            cx2 = max(cx1 + 1, min(self.raw_img.width, lx2))
            cy2 = max(cy1 + 1, min(self.raw_img.height, ly2))
            crop = self.raw_img.crop((cx1, cy1, cx2, cy2))
            self._crop_photo = ImageTk.PhotoImage(crop)
            self._crop_img_id = self.canvas.create_image(lx1, ly1, anchor="nw", image=self._crop_photo)

        self._rect_id = self.canvas.create_rectangle(
            lx1, ly1, lx2, ly2, outline="#00E5FF", width=2
        )

        # 显示总选区物理尺寸
        total_w = sr - sl
        total_h = sb - st
        label = f" {total_w} × {total_h} "
        ty = ly1 - 24 if ly1 >= 28 else ly1 + 6
        tx = min(max(6, lx1), max(6, self.width - 130))
        self._size_bg_id = self.canvas.create_rectangle(
            tx, ty, tx + 116, ty + 22, fill="#111318", outline="#00E5FF", width=1
        )
        self._size_txt_id = self.canvas.create_text(
            tx + 58, ty + 11, text=label, fill="#00E5FF", font=("Consolas", 9, "bold")
        )

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class ScreenRegionSnipper:
    """管理所有显示器的全屏画框选区会话。"""

    def __init__(
        self,
        parent: tk.Misc,
        on_selected: Callable[[Tuple[int, int, int, int]], None],
        on_cancel: Optional[Callable[[], None]] = None,
    ) -> None:
        enable_dpi_awareness()
        self.parent = parent
        self.on_selected = on_selected
        self.on_cancel = on_cancel
        self._overlays: List[_MonitorOverlay] = []
        self._start_pos: Optional[Tuple[int, int]] = None
        self._active = True

        monitors = get_monitors()
        if not monitors:
            monitors = [(0, 0, 1920, 1080, True)]

        for ml, mt, mr, mb, _primary in monitors:
            try:
                raw_img = capture_screen_rect(ml, mt, mr, mb)
            except Exception:
                raw_img = None
            ov = _MonitorOverlay(
                parent=parent,
                rect=(ml, mt, mr, mb),
                raw_img=raw_img,
                on_down=self._handle_down,
                on_move=self._handle_move,
                on_up=self._handle_up,
                on_cancel=self._handle_cancel,
            )
            self._overlays.append(ov)

        if self._overlays:
            try:
                self._overlays[0].win.focus_force()
            except Exception:
                pass

    def _handle_down(self) -> None:
        if not self._active:
            return
        self._start_pos = _get_cursor_physical_pos()

    def _handle_move(self) -> None:
        if not self._active or self._start_pos is None:
            return
        x0, y0 = self._start_pos
        x1, y1 = _get_cursor_physical_pos()
        sel = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        for ov in self._overlays:
            ov.update_selection(sel)

    def _handle_up(self) -> None:
        if not self._active or self._start_pos is None:
            return
        x0, y0 = self._start_pos
        x1, y1 = _get_cursor_physical_pos()
        self._close_all()

        left, right = min(x0, x1), max(x0, x1)
        top, bottom = min(y0, y1), max(y0, y1)
        if right - left < 24 or bottom - top < 24:
            if self.on_cancel:
                self.on_cancel()
            return
        self.on_selected((left, top, right, bottom))

    def _handle_cancel(self) -> None:
        if not self._active:
            return
        self._close_all()
        if self.on_cancel:
            self.on_cancel()

    def _close_all(self) -> None:
        self._active = False
        for ov in self._overlays:
            ov.destroy()
        self._overlays.clear()
