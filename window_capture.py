"""Windows 多显示器 / 异构 DPI 窗口枚举与画面截获模块（针对 Microsoft Teams 优化）。

特性：
1. 进程级 + 线程级 Per-Monitor DPI Awareness V2，彻底解决主屏 100% / 副屏 150% 4K 及负坐标（如 y=-1087）偏移问题；
2. 优先匹配 Microsoft Teams 进程（ms-teams.exe / Teams.exe）或窗口标题，并标注所在显示器（[屏1]/[屏2]/[跨屏]）；
3. 使用 CreateDIBSection（设备无关内存位图）执行 PrintWindow(PW_RENDERFULLCONTENT)，摆脱单屏 DC 尺寸限制；
4. 自动检测跨屏/异构 DPI 导致的黑帧或局部截断，无缝回退至 Win32 虚拟桌面 BitBlt（GetDC(None)），原生支持负坐标与跨显示器抓取；
5. 支持三种抓图模式：auto（智能自动）、screen（虚拟屏幕直抓，100% 跨屏无障碍）、printwindow（强制后台抓图）；
6. 内置归一化 ROI 裁剪与轻量级帧变化检测。
"""

from __future__ import annotations

import ctypes
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple

import numpy as np
import win32con
import win32gui
import win32process
from PIL import Image

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
dwmapi = ctypes.windll.dwmapi
kernel32 = ctypes.windll.kernel32

# 显式声明 64 位 Windows API 签名，避免句柄截断或负坐标溢出
user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PW_RENDERFULLCONTENT = 0x00000002
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DIB_RGB_COLORS = 0
BI_RGB = 0
SRCCOPY = 0x00CC0020
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
GA_ROOT = 2

_DPI_ENABLED = False


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC,
    ctypes.POINTER(_BITMAPINFO),
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP


def enable_dpi_awareness() -> None:
    """开启 Per-Monitor DPI Awareness V2，避免高分屏/异构多屏截图错位或模糊。"""
    global _DPI_ENABLED
    if _DPI_ENABLED:
        return
    try:
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            _DPI_ENABLED = True
            return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        _DPI_ENABLED = True
        return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
        _DPI_ENABLED = True
    except Exception:
        pass


@contextmanager
def _per_monitor_v2_thread_scope() -> Iterator[None]:
    """确保当前工作线程临时处于 Per-Monitor V2 上下文，保证多屏坐标一致。"""
    enable_dpi_awareness()
    prev_ctx = None
    try:
        prev_ctx = user32.SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    except Exception:
        prev_ctx = None
    try:
        yield
    finally:
        if prev_ctx:
            try:
                user32.SetThreadDpiAwarenessContext(prev_ctx)
            except Exception:
                pass


def get_monitors() -> List[Tuple[int, int, int, int, bool]]:
    """返回所有显示器的物理矩形列表 (left, top, right, bottom, is_primary)。"""
    monitors: List[Tuple[int, int, int, int, bool]] = []
    cb_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    def _cb(hmon: int, _hdc: int, _lprc: object, _lp: int) -> bool:
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            monitors.append((r.left, r.top, r.right, r.bottom, bool(mi.dwFlags & 1)))
        return True

    try:
        user32.EnumDisplayMonitors(None, None, cb_type(_cb), 0)
    except Exception:
        pass
    # 主屏排第 1，其余按左到右排序
    monitors.sort(key=lambda m: (0 if m[4] else 1, m[0], m[1]))
    return monitors


def _describe_window_monitors(
    rect: Tuple[int, int, int, int], monitors: List[Tuple[int, int, int, int, bool]]
) -> Tuple[str, bool]:
    """判断窗口位于哪块显示器或是否跨越多块显示器。"""
    if len(monitors) <= 1:
        return "", False
    l, t, r, b = rect
    # 收缩 12px 避免 DWM 阴影边缘误判为跨屏
    il, it, ir, ib = l + 12, t + 12, r - 12, b - 12
    if ir <= il or ib <= it:
        il, it, ir, ib = l, t, r, b

    hit_indices: List[int] = []
    for idx, (ml, mt, mr, mb, _primary) in enumerate(monitors, start=1):
        ox = min(ir, mr) - max(il, ml)
        oy = min(ib, mb) - max(it, mt)
        if ox > 16 and oy > 16:
            hit_indices.append(idx)

    if len(hit_indices) > 1:
        return "[跨屏] ", True
    if len(hit_indices) == 1:
        return f"[屏{hit_indices[0]}] ", False
    return "", False


@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process_name: str
    class_name: str
    rect: Tuple[int, int, int, int]
    is_teams: bool = False
    is_minimized: bool = False
    monitor_tag: str = ""
    spans_monitors: bool = False

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    def display_label(self) -> str:
        prefix = "[Teams] " if self.is_teams else ""
        proc = f" ({self.process_name})" if self.process_name else ""
        short_title = self.title if len(self.title) <= 46 else self.title[:43] + "..."
        return f"{prefix}{self.monitor_tag}{short_title}{proc}"


def _get_process_name(hwnd: int) -> str:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not pid:
            return ""
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buf_len = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                full_path = buf.value
                return full_path.rsplit("\\", 1)[-1]
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        pass
    return ""


def _is_window_cloaked(hwnd: int) -> bool:
    try:
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_CLOAKED),
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _get_extended_frame_bounds(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    try:
        rect = wintypes.RECT()
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            wintypes.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return None


def _is_teams_window(title: str, process_name: str) -> bool:
    p = process_name.lower()
    t = title.lower()
    if p in ("ms-teams.exe", "teams.exe", "msteams.exe"):
        return True
    if "microsoft teams" in t or t.endswith(" - teams") or t == "teams":
        return True
    return False


def list_windows(exclude_hwnds: Optional[set] = None) -> List[WindowInfo]:
    """枚举所有显示器上的可见窗口，并将 Microsoft Teams 窗口置顶排序。"""
    with _per_monitor_v2_thread_scope():
        exclude = set(exclude_hwnds or ())
        monitors = get_monitors()
        windows: List[WindowInfo] = []

        ignored_classes = {
            "Progman",
            "WorkerW",
            "Shell_TrayWnd",
            "Shell_SecondaryTrayWnd",
            "Windows.UI.Core.CoreWindow",
        }

        def enum_cb(hwnd: int, _extra: object) -> bool:
            if hwnd in exclude:
                return True
            if not win32gui.IsWindowVisible(hwnd):
                return True
            title = win32gui.GetWindowText(hwnd).strip()
            if not title:
                return True
            cls = win32gui.GetClassName(hwnd)
            if cls in ignored_classes:
                return True
            if _is_window_cloaked(hwnd):
                return True

            is_min = bool(win32gui.IsIconic(hwnd))
            rect = _get_extended_frame_bounds(hwnd) or win32gui.GetWindowRect(hwnd)
            w = rect[2] - rect[0]
            h = rect[3] - rect[1]
            if not is_min and (w < 120 or h < 80):
                return True

            proc = _get_process_name(hwnd)
            is_teams = _is_teams_window(title, proc)
            mon_tag, spans = _describe_window_monitors(rect, monitors) if not is_min else ("", False)
            windows.append(
                WindowInfo(
                    hwnd=hwnd,
                    title=title,
                    process_name=proc,
                    class_name=cls,
                    rect=rect,
                    is_teams=is_teams,
                    is_minimized=is_min,
                    monitor_tag=mon_tag,
                    spans_monitors=spans,
                )
            )
            return True

        win32gui.EnumWindows(enum_cb, None)

        # 排序：Teams 窗口（非最小化优先）> 其他非最小化窗口 > 最小化窗口
        windows.sort(
            key=lambda item: (
                0 if item.is_teams else 1,
                1 if item.is_minimized else 0,
                -(item.width * item.height),
            )
        )
        return windows


# ==================== 底层 DIB 抓图实现（支持多屏/负坐标/异构DPI） ====================


def _create_topdown_dib(width: int, height: int) -> Tuple[int, int, ctypes.c_void_p]:
    """创建与单屏设备无关的 32 位 BGRA 顶向下内存位图（支持任意跨屏大尺寸）。"""
    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height  # 负值表示自顶向下扫描行
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB

    mem_dc = gdi32.CreateCompatibleDC(None)
    if not mem_dc:
        raise RuntimeError("CreateCompatibleDC 失败。")
    bits_ptr = ctypes.c_void_p(0)
    hbmp = gdi32.CreateDIBSection(
        mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
    )
    if not hbmp or not bits_ptr.value:
        gdi32.DeleteDC(mem_dc)
        raise RuntimeError("CreateDIBSection 失败。")
    return mem_dc, hbmp, bits_ptr


def _dib_to_pil(bits_ptr: ctypes.c_void_p, width: int, height: int) -> Image.Image:
    buf_size = width * height * 4
    raw = ctypes.string_at(bits_ptr, buf_size)
    return Image.frombuffer("RGB", (width, height), raw, "raw", "BGRX", 0, 1).copy()


def _is_black_or_truncated(img: Image.Image) -> bool:
    """检测 PrintWindow 是否返回全黑帧，或跨异构 DPI 屏时出现右侧/底侧大面积死黑截断。"""
    small = img.resize((96, 60)).convert("L")
    arr = np.asarray(small, dtype=np.float32)

    # 1. 整体全黑
    if float(arr.mean()) < 1.5 and float(arr.std()) < 1.0:
        return True

    # 2. 跨不同缩放显示器时 PrintWindow 常见症状：左上角有内容，右侧或底侧出现整片纯黑条
    top_left_has_content = float(arr[:30, :48].mean()) > 8.0
    if top_left_has_content:
        right_strip = arr[:, -14:]
        bottom_strip = arr[-10:, :]
        if (float(right_strip.mean()) < 0.8 and float(right_strip.std()) < 0.4) or (
            float(bottom_strip.mean()) < 0.8 and float(bottom_strip.std()) < 0.4
        ):
            return True
    return False


def _capture_via_print_window(hwnd: int) -> Optional[Image.Image]:
    """使用 CreateDIBSection + PrintWindow(PW_RENDERFULLCONTENT) 抓图（支持后台/遮挡）。"""
    win_rect = win32gui.GetWindowRect(hwnd)
    left, top, right, bottom = win_rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None

    mem_dc = 0
    hbmp = 0
    old_obj = 0
    try:
        mem_dc, hbmp, bits_ptr = _create_topdown_dib(width, height)
        old_obj = gdi32.SelectObject(mem_dc, hbmp)
        ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, wintypes.UINT(PW_RENDERFULLCONTENT))
        if not ok:
            return None
        img = _dib_to_pil(bits_ptr, width, height)
    except Exception:
        return None
    finally:
        if mem_dc and old_obj:
            try:
                gdi32.SelectObject(mem_dc, old_obj)
            except Exception:
                pass
        if hbmp:
            try:
                gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        if mem_dc:
            try:
                gdi32.DeleteDC(mem_dc)
            except Exception:
                pass

    if _is_black_or_truncated(img):
        return None

    # 安全裁掉 Win10/11 的透明 DWM 阴影边（仅当偏移在正常阴影范围 0~24px 内才裁剪，避免异构 DPI 误裁）
    ext = _get_extended_frame_bounds(hwnd)
    if ext is not None:
        el, et, er, eb = ext
        dl = el - left
        dt = et - top
        dr = right - er
        db = bottom - eb
        if 0 <= dl <= 24 and 0 <= dt <= 24 and 0 <= dr <= 24 and 0 <= db <= 24:
            dx1, dy1 = dl, dt
            dx2, dy2 = img.width - dr, img.height - db
            if dx2 - dx1 > 50 and dy2 - dy1 > 50:
                img = img.crop((dx1, dy1, dx2, dy2))
    return img


def capture_screen_rect(left: int, top: int, right: int, bottom: int) -> Image.Image:
    """使用 Win32 虚拟桌面 BitBlt(GetDC(None)) 抓取任意多显示器矩形区域。

    原生支持：
    - 副显示器位于主屏左侧或上方产生的负坐标（例如 y = -1087）；
    - 主副屏不同 DPI 缩放（例如 100% 1080p + 150% 4K）；
    - 窗口同时横跨两块及以上显示器。
    """
    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

    # 钳制到虚拟桌面合法范围（防止最大化窗口 8px 溢出屏幕外导致黑边）
    if vw > 0 and vh > 0:
        cl = max(vx, left)
        ct = max(vy, top)
        cr = min(vx + vw, right)
        cb = min(vy + vh, bottom)
        if cr - cl >= 20 and cb - ct >= 20:
            left, top, right, bottom = cl, ct, cr, cb

    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        raise RuntimeError("目标区域超出虚拟桌面范围或尺寸无效。")

    screen_dc = 0
    mem_dc = 0
    hbmp = 0
    old_obj = 0
    try:
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            raise RuntimeError("GetDC(None) 获取虚拟桌面 DC 失败。")
        mem_dc, hbmp, bits_ptr = _create_topdown_dib(width, height)
        old_obj = gdi32.SelectObject(mem_dc, hbmp)
        ok = gdi32.BitBlt(mem_dc, 0, 0, width, height, screen_dc, left, top, SRCCOPY)
        if not ok:
            raise RuntimeError("虚拟桌面 BitBlt 截屏失败。")
        return _dib_to_pil(bits_ptr, width, height)
    finally:
        if mem_dc and old_obj:
            try:
                gdi32.SelectObject(mem_dc, old_obj)
            except Exception:
                pass
        if hbmp:
            try:
                gdi32.DeleteObject(hbmp)
            except Exception:
                pass
        if mem_dc:
            try:
                gdi32.DeleteDC(mem_dc)
            except Exception:
                pass
        if screen_dc:
            try:
                user32.ReleaseDC(None, screen_dc)
            except Exception:
                pass


def capture_window(
    hwnd: int,
    roi_norm: Optional[Tuple[float, float, float, float]] = None,
    force_screen_grab: bool = False,
    capture_mode: str = "auto",
) -> Image.Image:
    """截获指定窗口画面（完整支持多显示器、负坐标副屏与跨屏窗口）。

    Args:
        hwnd: 目标窗口句柄
        roi_norm: 可选归一化裁剪区域 (rx1, ry1, rx2, ry2)，范围 0.0~1.0
        force_screen_grab: 兼容旧参数，为 True 时等同于 capture_mode="screen"
        capture_mode: "auto"（智能：支持后台且跨屏异常自动切虚拟桌面直抓）
                      / "screen"（虚拟桌面跨屏直抓）
                      / "printwindow"（强制后台 PrintWindow）
    """
    if force_screen_grab:
        capture_mode = "screen"

    with _per_monitor_v2_thread_scope():
        if not win32gui.IsWindow(hwnd):
            raise RuntimeError("目标窗口已关闭或不存在，请刷新窗口列表。")
        if win32gui.IsIconic(hwnd):
            raise RuntimeError("目标窗口当前处于最小化状态，请先将其还原（可留在后台被遮挡）。")

        ext_rect = _get_extended_frame_bounds(hwnd) or win32gui.GetWindowRect(hwnd)
        monitors = get_monitors()
        _, spans_monitors = _describe_window_monitors(ext_rect, monitors)

        img: Optional[Image.Image] = None

        if capture_mode == "screen":
            try:
                img = capture_screen_rect(*ext_rect)
            except Exception:
                img = _capture_via_print_window(hwnd)
                if img is None:
                    raise
        elif capture_mode == "printwindow":
            img = _capture_via_print_window(hwnd)
            if img is None:
                img = capture_screen_rect(*ext_rect)
        else:
            # 智能模式：若窗口横跨多块显示器，优先直接走虚拟桌面跨屏抓取避免异构 DPI 撕裂；
            # 否则优先 PrintWindow（支持后台遮挡），检测到黑屏/局部截断时自动回退虚拟桌面直抓。
            if spans_monitors:
                try:
                    img = capture_screen_rect(*ext_rect)
                except Exception:
                    img = None
                if img is None or _is_black_or_truncated(img):
                    pw_img = _capture_via_print_window(hwnd)
                    if pw_img is not None:
                        img = pw_img
                if img is None:
                    raise RuntimeError("跨显示器截获失败，请尝试切换抓图模式或确认目标窗口未被最小化。")
            else:
                img = _capture_via_print_window(hwnd)
                if img is None:
                    img = capture_screen_rect(*ext_rect)

        # 应用归一化 ROI 区域裁剪
        if roi_norm is not None:
            rx1, ry1, rx2, ry2 = roi_norm
            rx1, rx2 = max(0.0, min(rx1, rx2)), min(1.0, max(rx1, rx2))
            ry1, ry2 = max(0.0, min(ry1, ry2)), min(1.0, max(ry1, ry2))
            cx1 = int(round(rx1 * img.width))
            cy1 = int(round(ry1 * img.height))
            cx2 = int(round(rx2 * img.width))
            cy2 = int(round(ry2 * img.height))
            if cx2 - cx1 >= 20 and cy2 - cy1 >= 20:
                img = img.crop((cx1, cy1, cx2, cy2))

        return img


class FrameChangeDetector:
    """轻量级帧变化检测器，避免静止画面重复 OCR 与翻译。"""

    def __init__(self, mad_threshold: float = 1.4, changed_ratio_threshold: float = 0.004) -> None:
        self.mad_threshold = mad_threshold
        self.changed_ratio_threshold = changed_ratio_threshold
        self._last_fp: Optional[np.ndarray] = None
        self._last_size: Optional[Tuple[int, int]] = None

    def reset(self) -> None:
        self._last_fp = None
        self._last_size = None

    def has_changed(self, img: Image.Image) -> bool:
        fp = np.asarray(
            img.resize((200, 120), Image.Resampling.BILINEAR).convert("L"), dtype=np.float32
        )
        if self._last_fp is None or self._last_size != img.size:
            self._last_fp = fp
            self._last_size = img.size
            return True

        diff = np.abs(fp - self._last_fp)
        mad = float(diff.mean())
        changed_ratio = float((diff > 12.0).mean())
        if mad >= self.mad_threshold or changed_ratio >= self.changed_ratio_threshold:
            self._last_fp = fp
            self._last_size = img.size
            return True
        return False
