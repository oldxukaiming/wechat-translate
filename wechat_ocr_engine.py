"""微信 4.x 本地 OCR 动态库（mmmojo_64.dll + wxocr.dll）纯 Python 绿色便携封装。

无需额外编译 C++ 扩展、无需打开或登录微信、亦可在未安装微信的电脑上独立运行：
1. 优先直接加载同目录 ocr_runtime/ 下的绿色便携运行库（Weixin.exe + mmmojo_64.dll + wxocr.dll + 模型）；
2. 若本地便携库缺失，则自动从本机微信 4.x 安装目录提取并补齐至 ocr_runtime/；
3. 通过 ctypes 加载 mmmojo_64.dll 启动独立 wxocr 子进程，使用精简 Protobuf Wire 协议通信。
"""

from __future__ import annotations

import ctypes
import glob
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PIL import Image


# ==================== 精简 Protobuf Wire 编解码器 ====================


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _encode_field_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def _encode_field_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _decode_proto_fields(buf: bytes) -> List[Tuple[int, int, object]]:
    """解码 Protobuf 二进制消息为 (field_num, wire_type, value) 列表。"""
    i = 0
    n = len(buf)
    fields: List[Tuple[int, int, object]] = []
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:  # varint
            val = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            fields.append((field_num, 0, val))
        elif wire_type == 1:  # 64-bit
            if i + 8 > n:
                break
            fields.append((field_num, 1, buf[i : i + 8]))
            i += 8
        elif wire_type == 2:  # length-delimited
            length = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if i + length > n:
                break
            fields.append((field_num, 2, buf[i : i + length]))
            i += length
        elif wire_type == 5:  # 32-bit
            if i + 4 > n:
                break
            fields.append((field_num, 5, buf[i : i + 4]))
            i += 4
        else:
            break
    return fields


def _bytes_to_f32(raw: bytes) -> float:
    return struct.unpack("<f", raw)[0]


# ==================== OCR 数据结构 ====================


@dataclass
class OCRLine:
    """单行 OCR 识别结果及其图像像素坐标。"""

    text: str
    left: float
    top: float
    right: float
    bottom: float
    confidence: float = 1.0
    paragraph_id: int = 0
    polygon: List[Tuple[float, float]] = field(default_factory=list)

    @property
    def width(self) -> float:
        return max(1.0, self.right - self.left)

    @property
    def height(self) -> float:
        return max(1.0, self.bottom - self.top)

    @property
    def center_y(self) -> float:
        return (self.top + self.bottom) * 0.5


@dataclass
class OCRResult:
    """整张图片的 OCR 识别结果。"""

    lines: List[OCRLine]
    image_width: int
    image_height: int
    elapsed_ms: float = 0.0
    error_code: int = 0


def _parse_point(raw: bytes) -> Tuple[float, float]:
    x = 0.0
    y = 0.0
    for fn, wt, val in _decode_proto_fields(raw):
        if fn == 1 and wt == 5:
            x = _bytes_to_f32(val)  # type: ignore[arg-type]
        elif fn == 2 and wt == 5:
            y = _bytes_to_f32(val)  # type: ignore[arg-type]
    return (x, y)


def _parse_box(raw: bytes) -> List[Tuple[float, float]]:
    pts: Dict[int, Tuple[float, float]] = {}
    for fn, wt, val in _decode_proto_fields(raw):
        if fn in (1, 2, 3, 4) and wt == 2:
            pts[fn] = _parse_point(val)  # type: ignore[arg-type]
    return [pts[k] for k in sorted(pts.keys())]


def _parse_ocr_line(raw: bytes) -> Optional[OCRLine]:
    text = ""
    left = top = right = bottom = 0.0
    has_ltrb = False
    confidence = 1.0
    paragraph_id = 0
    polygon: List[Tuple[float, float]] = []

    for fn, wt, val in _decode_proto_fields(raw):
        if fn == 1 and wt == 2:
            polygon = _parse_box(val)  # type: ignore[arg-type]
        elif fn == 2 and wt == 2:
            text = bytes(val).decode("utf-8", errors="replace").strip()  # type: ignore[arg-type]
        elif fn == 3 and wt == 5:
            confidence = _bytes_to_f32(val)  # type: ignore[arg-type]
        elif fn == 5 and wt == 5:
            left = _bytes_to_f32(val)  # type: ignore[arg-type]
            has_ltrb = True
        elif fn == 6 and wt == 5:
            top = _bytes_to_f32(val)  # type: ignore[arg-type]
        elif fn == 7 and wt == 5:
            right = _bytes_to_f32(val)  # type: ignore[arg-type]
        elif fn == 8 and wt == 5:
            bottom = _bytes_to_f32(val)  # type: ignore[arg-type]
        elif fn == 9 and wt == 0:
            paragraph_id = int(val)  # type: ignore[arg-type]

    if not text:
        return None

    if not has_ltrb and polygon:
        xs = [p[0] for p in polygon]
        ys = [p[1] for p in polygon]
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)

    return OCRLine(
        text=text,
        left=left,
        top=top,
        right=right,
        bottom=bottom,
        confidence=confidence,
        paragraph_id=paragraph_id,
        polygon=polygon,
    )


def _parse_ocr_resp(raw: bytes) -> Tuple[int, OCRResult]:
    task_id = 0
    error_code = 0
    img_w = 0
    img_h = 0
    lines: List[OCRLine] = []

    for fn, wt, val in _decode_proto_fields(raw):
        if fn == 1 and wt == 0:
            task_id = int(val)  # type: ignore[arg-type]
        elif fn == 2 and wt == 0:
            error_code = int(val)  # type: ignore[arg-type]
        elif fn == 3 and wt == 2:
            # OCRResultInfo: repeated field 3 = OCRResultLine
            for sub_fn, sub_wt, sub_val in _decode_proto_fields(val):  # type: ignore[arg-type]
                if sub_fn == 3 and sub_wt == 2:
                    line = _parse_ocr_line(sub_val)  # type: ignore[arg-type]
                    if line is not None:
                        lines.append(line)
        elif fn == 7 and wt == 0:
            img_w = int(val)  # type: ignore[arg-type]
        elif fn == 8 and wt == 0:
            img_h = int(val)  # type: ignore[arg-type]

    # 按自上而下、自左而右排序
    lines.sort(key=lambda item: (round(item.top / 12.0), item.left))
    return task_id, OCRResult(
        lines=lines,
        image_width=img_w,
        image_height=img_h,
        error_code=error_code,
    )


# ==================== 路径探测（绿色便携优先） ====================


def get_app_dir() -> Path:
    """获取程序根目录（同时兼容源码直接运行与打包后的可执行文件）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_default_runtime_dir() -> str:
    return str(get_app_dir() / "ocr_runtime")


def is_portable_runtime_ready(runtime_dir: str) -> bool:
    """判断目录是否已包含完整绿色便携 OCR 运行库（无需安装微信）。"""
    required = ("Weixin.exe", "mmmojo_64.dll", "wxocr.dll")
    return all(os.path.isfile(os.path.join(runtime_dir, name)) for name in required)


def find_weixin_install() -> Tuple[str, str]:
    """自动查找本机微信 4.x 的 Weixin.exe 与最新版本号目录（含 mmmojo_64.dll）。"""
    candidate_roots = [
        r"C:\Program Files (x86)\Tencent\Weixin",
        r"C:\Program Files\Tencent\Weixin",
        r"D:\Program Files\Tencent\Weixin",
        r"D:\Program Files (x86)\Tencent\Weixin",
    ]
    # 尝试从注册表补充查找
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for subkey in (
                r"Software\Tencent\Weixin",
                r"Software\WOW6432Node\Tencent\Weixin",
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        install_path, _ = winreg.QueryValueEx(key, "InstallPath")
                        if install_path and install_path not in candidate_roots:
                            candidate_roots.insert(0, install_path)
                except OSError:
                    pass
    except Exception:
        pass

    for root in candidate_roots:
        exe = os.path.join(root, "Weixin.exe")
        if not os.path.isfile(exe):
            continue
        # 查找包含 mmmojo_64.dll 的最新版本子目录
        ver_dirs = []
        for entry in os.listdir(root):
            full = os.path.join(root, entry)
            if os.path.isdir(full) and os.path.isfile(os.path.join(full, "mmmojo_64.dll")):
                ver_dirs.append(full)
        if ver_dirs:
            ver_dirs.sort(reverse=True)
            return exe, ver_dirs[0]

    raise FileNotFoundError(
        "未在 ocr_runtime/ 找到便携运行库，且未检测到本机微信 4.x 安装目录。"
        "请确保 ocr_runtime/ 中包含 Weixin.exe、mmmojo_64.dll 与 wxocr.dll，或在设置中指定路径。"
    )


def ensure_ocr_runtime(
    wechat_ver_dir: str,
    runtime_dir: Optional[str] = None,
    weixin_exe: Optional[str] = None,
) -> str:
    """确保包含 wxocr.dll 与 .xnet 模型文件的目录就绪，并尽量同步为绿色便携包。"""
    if runtime_dir is None:
        runtime_dir = get_default_runtime_dir()

    wxocr_dll = os.path.join(runtime_dir, "wxocr.dll")
    if not os.path.isfile(wxocr_dll):
        # 优先从微信目录中的 WeChatOcr.bin 解压
        ocr_bin = os.path.join(wechat_ver_dir, "WeChatOcr.bin")
        if os.path.isfile(ocr_bin):
            os.makedirs(runtime_dir, exist_ok=True)
            with zipfile.ZipFile(ocr_bin, "r") as zf:
                zf.extractall(runtime_dir)

    # 若 wxocr.dll 已在 runtime_dir，顺手同步 Weixin.exe 与 mmmojo_64.dll 以便后续完全脱离微信运行
    if os.path.isfile(wxocr_dll):
        try:
            if weixin_exe and os.path.isfile(weixin_exe):
                dst_exe = os.path.join(runtime_dir, "Weixin.exe")
                if not os.path.isfile(dst_exe):
                    shutil.copy2(weixin_exe, dst_exe)
            src_mojo = os.path.join(wechat_ver_dir, "mmmojo_64.dll")
            dst_mojo = os.path.join(runtime_dir, "mmmojo_64.dll")
            if os.path.isfile(src_mojo) and not os.path.isfile(dst_mojo):
                shutil.copy2(src_mojo, dst_mojo)
        except OSError:
            pass
        return runtime_dir

    # 回退检查 AppData 中微信已解压的 XPlugin 插件目录
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        pattern = os.path.join(
            appdata, "Tencent", "xwechat", "XPlugin", "plugins", "WeChatOcr", "*", "extracted"
        )
        matches = sorted(glob.glob(pattern), reverse=True)
        for folder in matches:
            if os.path.isfile(os.path.join(folder, "wxocr.dll")):
                return folder

    raise FileNotFoundError(
        f"未找到 WeChatOcr.bin 或 wxocr.dll（检查目录：{wechat_ver_dir}）。"
    )


# ==================== WeChat 4.x OCR 引擎 ====================

_READ_CB = ctypes.CFUNCTYPE(None, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p)
_CONN_CB = ctypes.CFUNCTYPE(None, ctypes.c_bool, ctypes.c_void_p)
_DISCONN_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
_LAUNCH_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
_FAIL_CB = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_void_p)
_ERR_CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)

_MMMOJO_INITIALIZED = False
_MMMOJO_INIT_LOCK = threading.Lock()


class WeChatOCREngine:
    """基于微信 4.x mmmojo_64.dll + wxocr.dll 的离线高精度 OCR 引擎。"""

    REQ_ID_OCR = 10010
    RESP_ID_OCR = 10011
    PUSH_ID_READY = 10001

    def __init__(
        self,
        weixin_exe: Optional[str] = None,
        wechat_ver_dir: Optional[str] = None,
        runtime_dir: Optional[str] = None,
    ) -> None:
        target_runtime = runtime_dir or get_default_runtime_dir()

        # 优先绿色便携模式：用户未手动覆写路径且 ocr_runtime/ 完整时，直接脱离系统微信运行
        if not weixin_exe and not wechat_ver_dir and is_portable_runtime_ready(target_runtime):
            self.weixin_exe = os.path.join(target_runtime, "Weixin.exe")
            self.wechat_ver_dir = target_runtime
            self.runtime_dir = target_runtime
            self.is_portable = True
        else:
            if not weixin_exe or not wechat_ver_dir:
                auto_exe, auto_ver = find_weixin_install()
                weixin_exe = weixin_exe or auto_exe
                wechat_ver_dir = wechat_ver_dir or auto_ver
            self.runtime_dir = ensure_ocr_runtime(
                wechat_ver_dir, target_runtime, weixin_exe=weixin_exe
            )
            # 若自动同步后便携目录已齐全，且用户未强行指定外部路径，也切换为便携加载
            if is_portable_runtime_ready(self.runtime_dir) and os.path.abspath(
                self.runtime_dir
            ) == os.path.abspath(target_runtime):
                self.weixin_exe = os.path.join(self.runtime_dir, "Weixin.exe")
                self.wechat_ver_dir = self.runtime_dir
                self.is_portable = True
            else:
                self.weixin_exe = weixin_exe
                self.wechat_ver_dir = wechat_ver_dir
                self.is_portable = False

        self.mode_label = "绿色便携模式" if self.is_portable else "系统微信模式"

        self._mmmojo = None
        self._env = None
        self._dll_dir_handle = None
        self._callbacks = []
        self._w_exe_ref = None

        self._lock = threading.Lock()
        self._ready_event = threading.Event()
        self._connected = False
        self._started = False

        self._task_seq = 100
        self._pending: Dict[int, Tuple[threading.Event, List[OCRResult]]] = {}
        self._pending_lock = threading.Lock()

        # 复用一个私有临时目录，写入 BMP（无压缩编码，速度极快）给 wxocr.dll 读取
        self._tmp_dir = tempfile.mkdtemp(prefix="wxocr_cap_")

    def start(self, timeout: float = 10.0) -> None:
        """初始化 mmmojo_64.dll 并启动 wxocr 子进程。"""
        with self._lock:
            if self._started and self._connected:
                return

            global _MMMOJO_INITIALIZED
            if self._mmmojo is None:
                self._dll_dir_handle = os.add_dll_directory(self.wechat_ver_dir)
                dll_path = os.path.join(self.wechat_ver_dir, "mmmojo_64.dll")
                mm = ctypes.CDLL(dll_path)

                mm.InitializeMMMojo.argtypes = [ctypes.c_int, ctypes.c_void_p]
                mm.CreateMMMojoEnvironment.restype = ctypes.c_void_p
                mm.AppendMMSubProcessSwitchNative.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_wchar_p,
                ]
                mm.StartMMMojoEnvironment.argtypes = [ctypes.c_void_p]
                mm.StopMMMojoEnvironment.argtypes = [ctypes.c_void_p]
                mm.RemoveMMMojoEnvironment.argtypes = [ctypes.c_void_p]
                mm.CreateMMMojoWriteInfo.argtypes = [
                    ctypes.c_int,
                    ctypes.c_bool,
                    ctypes.c_uint32,
                ]
                mm.CreateMMMojoWriteInfo.restype = ctypes.c_void_p
                mm.GetMMMojoWriteInfoRequest.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_uint32,
                ]
                mm.GetMMMojoWriteInfoRequest.restype = ctypes.c_void_p
                mm.SendMMMojoWriteInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                mm.SendMMMojoWriteInfo.restype = ctypes.c_bool
                mm.GetMMMojoReadInfoRequest.argtypes = [
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_uint32),
                ]
                mm.GetMMMojoReadInfoRequest.restype = ctypes.c_void_p
                mm.RemoveMMMojoReadInfo.argtypes = [ctypes.c_void_p]
                self._mmmojo = mm

            with _MMMOJO_INIT_LOCK:
                if not _MMMOJO_INITIALIZED:
                    self._mmmojo.InitializeMMMojo(0, None)
                    _MMMOJO_INITIALIZED = True

            self._ready_event.clear()
            self._connected = False

            env = self._mmmojo.CreateMMMojoEnvironment()
            if not env:
                raise RuntimeError("CreateMMMojoEnvironment 返回空指针。")
            self._env = env

            # 保持 ctypes 对象引用，防止被 GC 回收
            self._w_exe_ref = ctypes.c_wchar_p(self.weixin_exe)
            self._mmmojo.SetMMMojoEnvironmentInitParams(
                ctypes.c_void_p(env), ctypes.c_int(0), ctypes.c_int(1)
            )
            self._mmmojo.SetMMMojoEnvironmentInitParams(
                ctypes.c_void_p(env), ctypes.c_int(2), self._w_exe_ref
            )
            self._mmmojo.AppendMMSubProcessSwitchNative(env, b"type", "wxocr")
            self._mmmojo.AppendMMSubProcessSwitchNative(env, b"app-path", self.runtime_dir)
            self._mmmojo.AppendMMSubProcessSwitchNative(
                env, b"user-lib-dir", self.wechat_ver_dir
            )
            self._mmmojo.AppendMMSubProcessSwitchNative(env, b"no-sandbox", "")

            cb_push = _READ_CB(self._on_read_push)
            cb_conn = _CONN_CB(self._on_remote_connect)
            cb_disconn = _DISCONN_CB(self._on_remote_disconnect)
            cb_launch = _LAUNCH_CB(self._on_process_launched)
            cb_fail = _FAIL_CB(self._on_process_launch_failed)
            cb_err = _ERR_CB(self._on_mojo_error)
            self._callbacks = [cb_push, cb_conn, cb_disconn, cb_launch, cb_fail, cb_err]

            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(1), cb_push
            )
            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(4), cb_conn
            )
            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(5), cb_disconn
            )
            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(6), cb_launch
            )
            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(7), cb_fail
            )
            self._mmmojo.SetMMMojoEnvironmentCallbacks(
                ctypes.c_void_p(env), ctypes.c_int(8), cb_err
            )

            self._mmmojo.StartMMMojoEnvironment(env)
            self._started = True

        if not self._ready_event.wait(timeout):
            self.stop()
            raise TimeoutError(
                "等待微信 OCR DLL 服务就绪超时（未收到 wxocr.dll 握手信号）。"
            )

    def stop(self) -> None:
        """停止 wxocr 子进程并释放环境。"""
        with self._lock:
            if self._mmmojo is not None and self._env is not None:
                try:
                    self._mmmojo.StopMMMojoEnvironment(self._env)
                    self._mmmojo.RemoveMMMojoEnvironment(self._env)
                except Exception:
                    pass
                self._env = None
            self._started = False
            self._connected = False
            self._ready_event.clear()

        # 清理临时目录
        try:
            for name in os.listdir(self._tmp_dir):
                try:
                    os.remove(os.path.join(self._tmp_dir, name))
                except OSError:
                    pass
        except OSError:
            pass

    def _on_read_push(self, req_id: int, read_info: int, _user_data: int) -> None:
        try:
            sz = ctypes.c_uint32(0)
            ptr = self._mmmojo.GetMMMojoReadInfoRequest(read_info, ctypes.byref(sz))
            data = ctypes.string_at(ptr, sz.value) if ptr and sz.value else b""
            self._mmmojo.RemoveMMMojoReadInfo(read_info)

            if req_id == self.PUSH_ID_READY:
                self._connected = True
                self._ready_event.set()
                return

            if req_id == self.RESP_ID_OCR and data:
                task_id, result = _parse_ocr_resp(data)
                with self._pending_lock:
                    slot = self._pending.get(task_id)
                if slot is not None:
                    ev, holder = slot
                    holder.append(result)
                    ev.set()
        except Exception:
            pass

    def _on_remote_connect(self, is_connected: bool, _user_data: int) -> None:
        self._connected = bool(is_connected)

    def _on_remote_disconnect(self, _user_data: int) -> None:
        self._connected = False
        # 唤醒所有等待中的任务避免死等
        with self._pending_lock:
            for ev, _ in self._pending.values():
                ev.set()

    def _on_process_launched(self, _user_data: int) -> None:
        pass

    def _on_process_launch_failed(self, _err: int, _user_data: int) -> None:
        self._connected = False

    def _on_mojo_error(self, _buf: int, _sz: int, _user_data: int) -> None:
        pass

    def ocr_file(self, image_path: str, timeout: float = 15.0) -> OCRResult:
        """对本地图片文件执行微信离线 OCR 识别。"""
        if not self._started or not self._connected:
            self.start()

        t0 = time.perf_counter()
        abs_path = os.path.abspath(image_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"待识别图片不存在：{abs_path}")

        with self._pending_lock:
            self._task_seq += 1
            task_id = self._task_seq
            ev = threading.Event()
            holder: List[OCRResult] = []
            self._pending[task_id] = (ev, holder)

        try:
            # ParseOCRReqMessage:
            #   field 1 (varint): task_id
            #   field 2 (bytes):  pic_path (UTF-8)
            #   field 6 (msg):    OcrOption { field 1 (bool): enable_ocr = 1 }
            ocr_option = _encode_field_varint(1, 1)
            payload = (
                _encode_field_varint(1, task_id)
                + _encode_field_bytes(2, abs_path.encode("utf-8"))
                + _encode_field_bytes(6, ocr_option)
            )

            wi = self._mmmojo.CreateMMMojoWriteInfo(1, False, self.REQ_ID_OCR)
            if not wi:
                raise RuntimeError("CreateMMMojoWriteInfo 失败。")
            buf_ptr = self._mmmojo.GetMMMojoWriteInfoRequest(wi, len(payload))
            ctypes.memmove(buf_ptr, payload, len(payload))
            ok = self._mmmojo.SendMMMojoWriteInfo(self._env, wi)
            if not ok:
                raise RuntimeError("SendMMMojoWriteInfo 发送 OCR 任务失败。")

            if not ev.wait(timeout):
                raise TimeoutError("微信 OCR 识别超时。")
            if not holder:
                # 可能子进程断开，尝试重启一次
                self.stop()
                raise RuntimeError("微信 OCR 进程连接意外中断。")

            res = holder[0]
            res.elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return res
        finally:
            with self._pending_lock:
                self._pending.pop(task_id, None)

    def ocr_image(self, image: Image.Image, timeout: float = 15.0) -> OCRResult:
        """对 PIL.Image 执行微信离线 OCR 识别。"""
        if image.mode != "RGB":
            image = image.convert("RGB")
        tmp_path = os.path.join(
            self._tmp_dir, f"frame_{threading.get_ident()}_{time.time_ns()}.bmp"
        )
        try:
            image.save(tmp_path, format="BMP")
            return self.ocr_file(tmp_path, timeout=timeout)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
