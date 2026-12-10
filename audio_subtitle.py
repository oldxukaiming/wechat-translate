"""系统/Teams/Citrix 音频实时捕获（原生 Windows WASAPI）与多引擎语音转写翻译模块。

特性：
1. 纯 Python ctypes 调用 Windows 原生 WASAPI（无需虚拟声卡、无需编译 C 扩展，完美兼容绿色便携版）；
2. 新增“自动监听全部音频输出（兼容 Citrix / 默认通信 / 蓝牙 / USB）”模式：
   同时打开系统所有活跃输出端的 WASAPI Loopback，自动拾取正在出声的通道并实时汇报拾音设备名，
   彻底解决 Citrix 音频重定向到通信设备（eCommunications）或非默认输出端导致抓不到声音的问题；
3. 同时支持手动指定单个音频输出设备（Loopback）或音频输入设备（eCapture，如立体声混音 Stereo Mix / 虚拟声卡 / 麦克风）；
4. 内置静音补帧机制 + 能量门限 VAD 智能断句 + 无声诊断提示；
5. 支持三种语音识别引擎（免费在线 / 本地离线 Faster-Whisper / OpenAI 兼容语音 API），并复用 TranslatorManager 实时输出双语字幕。
"""

from __future__ import annotations

import ctypes
import io
import os
import queue
import struct
import threading
import time
import uuid
import wave
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import requests
import win32gui
import win32process

from translator import TranslatorConfig, TranslatorManager, should_skip_translation

# ==================== 支持的语音源语言 ====================

ASR_SOURCE_LANGUAGES: Dict[str, Dict[str, str]] = {
    "en-US": {"label": "英语 (English)", "whisper": "en", "api": "en"},
    "zh-CN": {"label": "中文 (普通话)", "whisper": "zh", "api": "zh"},
    "ja-JP": {"label": "日语 (日本語)", "whisper": "ja", "api": "ja"},
    "ko-KR": {"label": "韩语 (한국어)", "whisper": "ko", "api": "ko"},
    "de-DE": {"label": "德语 (Deutsch)", "whisper": "de", "api": "de"},
    "fr-FR": {"label": "法语 (Français)", "whisper": "fr", "api": "fr"},
    "es-ES": {"label": "西班牙语 (Español)", "whisper": "es", "api": "es"},
    "auto": {"label": "自动检测 (仅Whisper/API)", "whisper": "", "api": ""},
}


# ==================== Win32 WASAPI COM 定义 ====================

ole32 = ctypes.windll.ole32
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None
ole32.CoCreateInstance.argtypes = [
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_void_p),
]
ole32.CoCreateInstance.restype = ctypes.c_long
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
ole32.CoTaskMemFree.restype = None
ole32.PropVariantClear.argtypes = [ctypes.c_void_p]
ole32.PropVariantClear.restype = ctypes.c_long


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", _GUID),
        ("pid", wintypes.DWORD),
    ]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("pwszVal", ctypes.c_void_p),
        ("pad", ctypes.c_void_p),
    ]


def _make_guid(guid_str: str) -> _GUID:
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), uuid.UUID(guid_str).bytes_le, 16)
    return g


CLSID_MMDeviceEnumerator = _make_guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = _make_guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IAudioClient = _make_guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
IID_IAudioCaptureClient = _make_guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
IID_IUnknown = _make_guid("00000000-0000-0000-C000-000000000046")
IID_IAgileObject = _make_guid("94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90")
IID_IActivateAudioInterfaceCompletionHandler = _make_guid(
    "41D949AB-9862-444A-80F6-C261334DA5EB"
)

# PKEY_Device_FriendlyName = {a45c254e-df1c-4efd-8020-67d146a850e0}, 14
PKEY_Device_FriendlyName = _PROPERTYKEY(
    _make_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14
)

KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = uuid.UUID("00000003-0000-0010-8000-00aa00389b71").bytes_le
KSDATAFORMAT_SUBTYPE_PCM = uuid.UUID("00000001-0000-0010-8000-00aa00389b71").bytes_le

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY = 0x08000000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
DEVICE_STATE_ACTIVE = 0x00000001
E_RENDER = 0
E_CAPTURE = 1
E_CONSOLE = 0
E_COMMUNICATIONS = 2
STGM_READ = 0
VT_LPWSTR = 31
VT_BLOB = 65

AUTO_ALL_OUTPUTS_ID = "__AUTO_ALL_OUTPUTS__"
PROCESS_LOOPBACK_ALL_ID = "__PROCESS_LOOPBACK_ALL__"
PROCESS_LOOPBACK_TEAMS_ID = "__PROCESS_LOOPBACK_TEAMS__"
DEFAULT_COMM_OUTPUT_ID = "__DEFAULT_COMM_OUTPUT__"
DEFAULT_CONSOLE_OUTPUT_ID = "__DEFAULT_CONSOLE_OUTPUT__"

VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"


class _AUDIOCLIENT_ACTIVATION_PARAMS(ctypes.Structure):
    _fields_ = [
        ("ActivationType", wintypes.DWORD),       # 1 = PROCESS_LOOPBACK
        ("TargetProcessId", wintypes.DWORD),
        ("ProcessLoopbackMode", wintypes.DWORD),  # 0 = INCLUDE_TREE, 1 = EXCLUDE_TREE
    ]


class _BLOB_PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("wReserved2", wintypes.WORD),
        ("wReserved3", wintypes.WORD),
        ("cbSize", wintypes.ULONG),
        ("pBlobData", ctypes.c_void_p),
    ]


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


_QI_FN = ctypes.WINFUNCTYPE(
    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
)
_AR_FN = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
_AC_FN = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
_VALID_HANDLER_IIDS = {
    bytes(IID_IUnknown),
    bytes(IID_IAgileObject),
    bytes(IID_IActivateAudioInterfaceCompletionHandler),
}


def _com_call(ptr: ctypes.c_void_p, idx: int, restype: object, argtypes: list, *args: object):
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[idx])
    return fn(ptr, *args)


def _com_release(ptr: Optional[ctypes.c_void_p]) -> None:
    if ptr and ptr.value:
        try:
            _com_call(ptr, 2, wintypes.ULONG, [])
        except Exception:
            pass
        ptr.value = None


def _get_device_id(dev_ptr: ctypes.c_void_p) -> str:
    id_ptr = ctypes.c_wchar_p()
    if _com_call(dev_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_wchar_p)], ctypes.byref(id_ptr)) != 0:
        return ""
    val = id_ptr.value or ""
    ole32.CoTaskMemFree(ctypes.cast(id_ptr, ctypes.c_void_p))
    return val


def _get_device_friendly_name(dev_ptr: ctypes.c_void_p, fallback: str = "") -> str:
    prop_ptr = ctypes.c_void_p()
    try:
        if (
            _com_call(
                dev_ptr,
                4,
                ctypes.c_long,
                [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
                STGM_READ,
                ctypes.byref(prop_ptr),
            )
            == 0
        ):
            pv = _PROPVARIANT()
            if (
                _com_call(
                    prop_ptr,
                    5,
                    ctypes.c_long,
                    [ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)],
                    ctypes.byref(PKEY_Device_FriendlyName),
                    ctypes.byref(pv),
                )
                == 0
            ):
                if pv.vt == VT_LPWSTR and pv.pwszVal:
                    name = ctypes.wstring_at(pv.pwszVal)
                    ole32.PropVariantClear(ctypes.byref(pv))
                    return name
                ole32.PropVariantClear(ctypes.byref(pv))
    finally:
        _com_release(prop_ptr)
    return fallback


@dataclass
class AudioOutputDevice:
    device_id: str
    name: str
    is_loopback: bool = True


def _enum_endpoints_raw(enum_ptr: ctypes.c_void_p, data_flow: int) -> List[Tuple[str, str]]:
    """枚举指定方向（eRender=0 / eCapture=1）的所有活跃 WASAPI 端点，返回 [(id, friendly_name)]。"""
    out: List[Tuple[str, str]] = []
    coll_ptr = ctypes.c_void_p()
    try:
        hr = _com_call(
            enum_ptr,
            3,
            ctypes.c_long,
            [ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            data_flow,
            DEVICE_STATE_ACTIVE,
            ctypes.byref(coll_ptr),
        )
        if hr != 0:
            return out

        count = wintypes.UINT(0)
        if _com_call(coll_ptr, 3, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(count)) != 0:
            return out

        for i in range(count.value):
            dev_ptr = ctypes.c_void_p()
            try:
                if (
                    _com_call(
                        coll_ptr,
                        4,
                        ctypes.c_long,
                        [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)],
                        i,
                        ctypes.byref(dev_ptr),
                    )
                    != 0
                ):
                    continue
                dev_id = _get_device_id(dev_ptr)
                if not dev_id:
                    continue
                name = _get_device_friendly_name(dev_ptr, fallback=dev_id)
                out.append((dev_id, name))
            finally:
                _com_release(dev_ptr)
    finally:
        _com_release(coll_ptr)
    return out


def _get_default_endpoint_id(enum_ptr: ctypes.c_void_p, data_flow: int, role: int) -> str:
    dev_ptr = ctypes.c_void_p()
    try:
        hr = _com_call(
            enum_ptr,
            4,
            ctypes.c_long,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
            data_flow,
            role,
            ctypes.byref(dev_ptr),
        )
        if hr == 0 and dev_ptr.value:
            return _get_device_id(dev_ptr)
    finally:
        _com_release(dev_ptr)
    return ""


def list_audio_output_devices() -> List[AudioOutputDevice]:
    """枚举全部可用音频源：全通道自动拾音 + 内核级进程环回（Citrix VDA 专用）+ 输出端 + 输入/混音端。"""
    devices: List[AudioOutputDevice] = [
        AudioOutputDevice(
            device_id=AUTO_ALL_OUTPUTS_ID,
            name="[自动] 全部输出+内核环回自动拾音（Citrix 推荐）",
            is_loopback=True,
        ),
        AudioOutputDevice(
            device_id=PROCESS_LOOPBACK_ALL_ID,
            name="[内核环回] 截获全系统进程音频（绕过虚拟声卡）",
            is_loopback=True,
        ),
        AudioOutputDevice(
            device_id=PROCESS_LOOPBACK_TEAMS_ID,
            name="[内核环回] 仅截获 Microsoft Teams 进程音频",
            is_loopback=True,
        ),
        AudioOutputDevice(
            device_id=DEFAULT_COMM_OUTPUT_ID,
            name="[通信] 系统默认通信输出（Teams/Citrix 常用）",
            is_loopback=True,
        ),
        AudioOutputDevice(
            device_id=DEFAULT_CONSOLE_OUTPUT_ID,
            name="[媒体] 系统默认扬声器/耳机输出",
            is_loopback=True,
        ),
    ]

    hr_init = ole32.CoInitializeEx(None, 0)
    need_uninit = hr_init in (0, 1)
    enum_ptr = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            23,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr != 0:
            return devices

        def_console = _get_default_endpoint_id(enum_ptr, E_RENDER, E_CONSOLE)
        def_comm = _get_default_endpoint_id(enum_ptr, E_RENDER, E_COMMUNICATIONS)

        for dev_id, name in _enum_endpoints_raw(enum_ptr, E_RENDER):
            tags = []
            if dev_id == def_console:
                tags.append("默认媒体")
            if dev_id == def_comm:
                tags.append("默认通信")
            tag_str = f"[输出·{'/'.join(tags)}] " if tags else "[输出] "
            devices.append(AudioOutputDevice(device_id=dev_id, name=f"{tag_str}{name}", is_loopback=True))

        # 同时列出活跃输入设备（如“立体声混音 Stereo Mix” / 虚拟音频线 / 麦克风），作为 Citrix VDA 兜底
        for dev_id, name in _enum_endpoints_raw(enum_ptr, E_CAPTURE):
            devices.append(AudioOutputDevice(device_id=dev_id, name=f"[输入/混音] {name}", is_loopback=False))
    except Exception:
        pass
    finally:
        _com_release(enum_ptr)
        if need_uninit:
            ole32.CoUninitialize()

    return devices


# ==================== 音频格式转换与 VAD 智能断句 ====================


def _resample_to_16k_mono_i16(
    raw: bytes,
    frames: int,
    channels: int,
    src_rate: int,
    bits_per_sample: int,
    is_float: bool,
) -> Tuple[np.ndarray, float]:
    """将 WASAPI 音频帧转为 16kHz 单声道 int16 数组，同时返回归一化 RMS 音量 (0~1)。"""
    if frames <= 0 or not raw:
        return np.zeros(0, dtype=np.int16), 0.0

    if is_float and bits_per_sample == 32:
        samples = np.frombuffer(raw, dtype=np.float32)
    elif bits_per_sample == 16:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif bits_per_sample == 32:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        samples = np.frombuffer(raw, dtype=np.float32)

    if channels > 1:
        usable = (len(samples) // channels) * channels
        mono = samples[:usable].reshape(-1, channels).mean(axis=1)
    else:
        mono = samples

    if mono.size == 0:
        return np.zeros(0, dtype=np.int16), 0.0

    rms = float(np.sqrt(np.mean(mono * mono)))

    if src_rate != 16000 and mono.size > 1:
        target_len = max(1, int(round(mono.size * 16000.0 / src_rate)))
        x_old = np.linspace(0.0, 1.0, mono.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, target_len, endpoint=False)
        mono = np.interp(x_new, x_old, mono).astype(np.float32)

    pcm_i16 = np.clip(mono * 32767.0, -32768.0, 32767.0).astype(np.int16)
    return pcm_i16, min(1.0, rms)


class _WasapiStreamHandle:
    """单个 WASAPI 输出（Loopback）或输入（Capture）流封装，便于多设备并发监听。"""

    def __init__(self, dev_id: str, name: str, is_loopback: bool) -> None:
        self.dev_id = dev_id
        self.name = name
        self.is_loopback = is_loopback
        self.dev_ptr = ctypes.c_void_p()
        self.client_ptr = ctypes.c_void_p()
        self.cap_ptr = ctypes.c_void_p()
        self.wfex_ptr = ctypes.c_void_p()
        self.started = False
        self.channels = 2
        self.rate = 48000
        self.block_align = 8
        self.bits = 32
        self.is_float = True

    def open(self, enum_ptr: ctypes.c_void_p) -> None:
        if self.dev_id == DEFAULT_COMM_OUTPUT_ID:
            hr = _com_call(
                enum_ptr,
                4,
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                E_RENDER,
                E_COMMUNICATIONS,
                ctypes.byref(self.dev_ptr),
            )
        elif self.dev_id in ("", DEFAULT_CONSOLE_OUTPUT_ID):
            hr = _com_call(
                enum_ptr,
                4,
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                E_RENDER,
                E_CONSOLE,
                ctypes.byref(self.dev_ptr),
            )
        else:
            hr = _com_call(
                enum_ptr,
                5,
                ctypes.c_long,
                [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)],
                self.dev_id,
                ctypes.byref(self.dev_ptr),
            )
        if hr != 0:
            raise RuntimeError(f"打开音频设备失败 (0x{hr & 0xFFFFFFFF:x})")

        if not self.name:
            self.name = _get_device_friendly_name(self.dev_ptr, fallback=self.dev_id or "默认输出")

        hr = _com_call(
            self.dev_ptr,
            3,
            ctypes.c_long,
            [ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioClient),
            23,
            None,
            ctypes.byref(self.client_ptr),
        )
        if hr != 0:
            raise RuntimeError(f"激活 IAudioClient 失败 (0x{hr & 0xFFFFFFFF:x})")

        hr = _com_call(
            self.client_ptr, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(self.wfex_ptr)
        )
        if hr != 0:
            raise RuntimeError(f"获取混音格式失败 (0x{hr & 0xFFFFFFFF:x})")

        fmt_hdr = ctypes.string_at(self.wfex_ptr, 18)
        wFormatTag, nChannels, nSamplesPerSec, _avg, nBlockAlign, wBitsPerSample, cbSize = struct.unpack(
            "<HHIIHHH", fmt_hdr
        )
        is_float = wFormatTag == 3
        if wFormatTag == 0xFFFE and cbSize >= 22:
            ext_bytes = ctypes.string_at(self.wfex_ptr, 40)
            is_float = ext_bytes[24:40] == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT

        self.channels = nChannels
        self.rate = nSamplesPerSec
        self.block_align = nBlockAlign
        self.bits = wBitsPerSample
        self.is_float = is_float

        stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self.is_loopback else 0
        # 优先传 0 让 Citrix/RDP 虚拟声卡自动匹配驱动原生对齐周期，失败时回退 1s 缓冲
        hr = _com_call(
            self.client_ptr,
            3,
            ctypes.c_long,
            [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
            AUDCLNT_SHAREMODE_SHARED,
            stream_flags,
            0,
            0,
            self.wfex_ptr,
            None,
        )
        if hr != 0:
            hr = _com_call(
                self.client_ptr,
                3,
                ctypes.c_long,
                [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                AUDCLNT_SHAREMODE_SHARED,
                stream_flags,
                10_000_000,
                0,
                self.wfex_ptr,
                None,
            )
        if hr != 0:
            raise RuntimeError(f"初始化 WASAPI 流失败 (0x{hr & 0xFFFFFFFF:x})")

        hr = _com_call(
            self.client_ptr,
            14,
            ctypes.c_long,
            [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioCaptureClient),
            ctypes.byref(self.cap_ptr),
        )
        if hr != 0:
            raise RuntimeError(f"获取 IAudioCaptureClient 失败 (0x{hr & 0xFFFFFFFF:x})")

        hr = _com_call(self.client_ptr, 10, ctypes.c_long, [])
        if hr != 0:
            raise RuntimeError(f"启动音频流失败 (0x{hr & 0xFFFFFFFF:x})")
        self.started = True

    def drain_packets(self) -> Tuple[Optional[np.ndarray], float, bool]:
        """排空当前缓冲区中的所有音频包，返回 (16k_mono_pcm, peak_rms, alive)。"""
        pkt_frames = wintypes.UINT(0)
        hr = _com_call(self.cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
        if hr != 0:
            return None, 0.0, False

        chunks: List[np.ndarray] = []
        peak_rms = 0.0

        while pkt_frames.value > 0:
            data_ptr = ctypes.c_void_p()
            num_frames = wintypes.UINT(0)
            flags = wintypes.DWORD(0)

            hr = _com_call(
                self.cap_ptr,
                3,
                ctypes.c_long,
                [
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(wintypes.UINT),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ],
                ctypes.byref(data_ptr),
                ctypes.byref(num_frames),
                ctypes.byref(flags),
                None,
                None,
            )
            if hr != 0:
                break

            try:
                fc = num_frames.value
                if fc > 0:
                    if flags.value & AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                        out_len = max(1, int(round(fc * 16000.0 / self.rate)))
                        chunks.append(np.zeros(out_len, dtype=np.int16))
                    else:
                        raw_bytes = ctypes.string_at(data_ptr, fc * self.block_align)
                        pcm_16k, rms = _resample_to_16k_mono_i16(
                            raw_bytes, fc, self.channels, self.rate, self.bits, self.is_float
                        )
                        if pcm_16k.size > 0:
                            chunks.append(pcm_16k)
                            peak_rms = max(peak_rms, rms)
            finally:
                _com_call(self.cap_ptr, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)

            hr = _com_call(self.cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
            if hr != 0:
                break

        if not chunks:
            return None, 0.0, True
        return np.concatenate(chunks), peak_rms, True

    def close(self) -> None:
        if self.started and self.client_ptr.value:
            try:
                _com_call(self.client_ptr, 11, ctypes.c_long, [])
            except Exception:
                pass
            self.started = False
        if self.wfex_ptr.value:
            try:
                ole32.CoTaskMemFree(self.wfex_ptr)
            except Exception:
                pass
            self.wfex_ptr.value = None
        _com_release(self.cap_ptr)
        _com_release(self.client_ptr)
        _com_release(self.dev_ptr)


def _find_teams_pid() -> Optional[int]:
    """查找当前会话中正在运行的 Microsoft Teams 进程 PID。"""
    found: List[int] = []
    k32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def _cb(hwnd: int, _extra: object) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if not pid:
                return True
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h:
                try:
                    n = wintypes.DWORD(512)
                    buf = ctypes.create_unicode_buffer(512)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                        exe = buf.value.rsplit("\\", 1)[-1].lower()
                        if exe in ("ms-teams.exe", "teams.exe", "msteams.exe"):
                            found.append(pid)
                            return False
                finally:
                    k32.CloseHandle(h)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        pass
    return found[0] if found else None


class _ProcessLoopbackHandle:
    """Windows 10 2004+/Win11/Server 2022 内核级进程环回捕获（绕过 Citrix/RDP 虚拟声卡限制）。"""

    def __init__(self, target_pid: int, exclude_tree: bool, name: str) -> None:
        self.target_pid = target_pid
        self.exclude_tree = exclude_tree
        self.name = name
        self.client_ptr = ctypes.c_void_p()
        self.cap_ptr = ctypes.c_void_p()
        self.started = False
        self._op_ptr = ctypes.c_void_p()
        self._refs: list = []

    def open(self, _enum_ptr: Optional[ctypes.c_void_p] = None) -> None:
        mmdevapi = ctypes.windll.mmdevapi
        mmdevapi.ActivateAudioInterfaceAsync.argtypes = [
            ctypes.c_wchar_p,
            ctypes.POINTER(_GUID),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        mmdevapi.ActivateAudioInterfaceAsync.restype = ctypes.c_long

        ev = threading.Event()
        holder: List[Tuple[int, int, int]] = []

        def _qi(this: int, riid: object, ppv: object) -> int:
            if ctypes.string_at(riid, 16) in _VALID_HANDLER_IIDS:
                ppv[0] = this  # type: ignore[index]
                return 0
            ppv[0] = 0  # type: ignore[index]
            return -2147467262  # E_NOINTERFACE

        def _completed(_this: int, op_ptr: int) -> int:
            hr_res = ctypes.c_long(0)
            unk = ctypes.c_void_p(0)
            hr = _com_call(
                ctypes.c_void_p(op_ptr),
                3,
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(hr_res),
                ctypes.byref(unk),
            )
            holder.append((hr, hr_res.value, unk.value or 0))
            ev.set()
            return 0

        cb_qi = _QI_FN(_qi)
        cb_ar = _AR_FN(lambda _t: 1)
        cb_rl = _AR_FN(lambda _t: 1)
        cb_ac = _AC_FN(_completed)
        vtable = (ctypes.c_void_p * 4)(
            ctypes.cast(cb_qi, ctypes.c_void_p),
            ctypes.cast(cb_ar, ctypes.c_void_p),
            ctypes.cast(cb_rl, ctypes.c_void_p),
            ctypes.cast(cb_ac, ctypes.c_void_p),
        )
        handler_obj = ctypes.c_void_p(ctypes.addressof(vtable))

        mode = 1 if self.exclude_tree else 0
        params = _AUDIOCLIENT_ACTIVATION_PARAMS(1, self.target_pid, mode)
        pv = _BLOB_PROPVARIANT()
        pv.vt = VT_BLOB
        pv.cbSize = ctypes.sizeof(params)
        pv.pBlobData = ctypes.addressof(params)
        self._refs = [cb_qi, cb_ar, cb_rl, cb_ac, vtable, handler_obj, params, pv]

        hr = mmdevapi.ActivateAudioInterfaceAsync(
            VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
            ctypes.byref(IID_IAudioClient),
            ctypes.byref(pv),
            ctypes.byref(handler_obj),
            ctypes.byref(self._op_ptr),
        )
        if hr != 0:
            raise RuntimeError(f"ActivateAudioInterfaceAsync 失败 (0x{hr & 0xFFFFFFFF:x})")
        if not ev.wait(4.0) or not holder:
            raise RuntimeError("等待内核进程环回激活超时。")

        _hr_get, hr_act, client_val = holder[0]
        if hr_act != 0 or not client_val:
            raise RuntimeError(f"当前 Windows 版本不支持内核进程环回 (0x{hr_act & 0xFFFFFFFF:x})")

        self.client_ptr = ctypes.c_void_p(client_val)
        # 直接请求 16kHz 单声道 16-bit PCM，不依赖物理/虚拟声卡 GetMixFormat
        wfx = _WAVEFORMATEX(1, 1, 16000, 32000, 2, 16, 0)
        flags = (
            AUDCLNT_STREAMFLAGS_LOOPBACK
            | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
            | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
        )
        hr = _com_call(
            self.client_ptr,
            3,
            ctypes.c_long,
            [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
            AUDCLNT_SHAREMODE_SHARED,
            flags,
            0,
            0,
            ctypes.byref(wfx),
            None,
        )
        if hr != 0:
            raise RuntimeError(f"内核进程环回 Initialize 失败 (0x{hr & 0xFFFFFFFF:x})")

        hr = _com_call(
            self.client_ptr,
            14,
            ctypes.c_long,
            [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioCaptureClient),
            ctypes.byref(self.cap_ptr),
        )
        if hr != 0:
            raise RuntimeError(f"获取内核进程环回 CaptureClient 失败 (0x{hr & 0xFFFFFFFF:x})")

        hr = _com_call(self.client_ptr, 10, ctypes.c_long, [])
        if hr != 0:
            raise RuntimeError(f"启动内核进程环回失败 (0x{hr & 0xFFFFFFFF:x})")
        self.started = True

    def drain_packets(self) -> Tuple[Optional[np.ndarray], float, bool]:
        pkt_frames = wintypes.UINT(0)
        hr = _com_call(self.cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
        if hr != 0:
            return None, 0.0, False

        chunks: List[np.ndarray] = []
        peak_rms = 0.0
        while pkt_frames.value > 0:
            data_ptr = ctypes.c_void_p()
            num_frames = wintypes.UINT(0)
            flags = wintypes.DWORD(0)
            hr = _com_call(
                self.cap_ptr,
                3,
                ctypes.c_long,
                [
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(wintypes.UINT),
                    ctypes.POINTER(wintypes.DWORD),
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ],
                ctypes.byref(data_ptr),
                ctypes.byref(num_frames),
                ctypes.byref(flags),
                None,
                None,
            )
            if hr != 0:
                break
            try:
                fc = num_frames.value
                if fc > 0:
                    if flags.value & AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                        chunks.append(np.zeros(fc, dtype=np.int16))
                    else:
                        raw = ctypes.string_at(data_ptr, fc * 2)
                        arr = np.frombuffer(raw, dtype=np.int16).copy()
                        rms = float(np.sqrt(np.mean((arr.astype(np.float32) / 32768.0) ** 2)))
                        chunks.append(arr)
                        peak_rms = max(peak_rms, rms)
            finally:
                _com_call(self.cap_ptr, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)

            hr = _com_call(self.cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
            if hr != 0:
                break

        if not chunks:
            return None, 0.0, True
        return np.concatenate(chunks), peak_rms, True

    def close(self) -> None:
        if self.started and self.client_ptr.value:
            try:
                _com_call(self.client_ptr, 11, ctypes.c_long, [])
            except Exception:
                pass
            self.started = False
        _com_release(self.cap_ptr)
        _com_release(self.client_ptr)
        _com_release(self._op_ptr)
        self._refs = []


def diagnose_citrix_audio(sample_sec: float = 1.0) -> str:
    """一键实测当前环境（含 Citrix VDA 远端）所有音频通道与内核进程环回状态，输出诊断报告。"""
    lines: List[str] = []
    teams_pid = _find_teams_pid()
    lines.append(f"• Teams 进程检测：{'已运行 (PID=' + str(teams_pid) + ')' if teams_pid else '未检测到可见 Teams 窗口'}")

    is_remote_session = bool(ctypes.windll.user32.GetSystemMetrics(0x1000))  # SM_REMOTESESSION
    session_name = os.environ.get("SESSIONNAME", "")
    citrix_hint = "ICA" in session_name.upper() or is_remote_session
    lines.append(
        f"• 会话环境：{'远程桌面会话 (' + (session_name or 'Remote') + ')' if citrix_hint else '本地桌面会话 (' + (session_name or 'Console') + ')'}"
    )

    hr_init = ole32.CoInitializeEx(None, 0)
    need_uninit = hr_init in (0, 1)
    enum_ptr = ctypes.c_void_p()
    probes: List[Tuple[str, object, float]] = []
    opened: List[Tuple[str, object]] = []

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            23,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr != 0:
            lines.append(f"• [错误] 无法初始化 WASAPI (0x{hr & 0xFFFFFFFF:x})")
            return "\n".join(lines)

        # 1. 探测内核级 Process Loopback
        try:
            pl = _ProcessLoopbackHandle(os.getpid(), exclude_tree=True, name="内核进程环回(全进程)")
            pl.open()
            opened.append(("内核进程环回(全进程)", pl))
            lines.append("• 内核进程环回 (Process Loopback)：支持 ✅")
        except Exception as exc:
            lines.append(f"• 内核进程环回 (Process Loopback)：不支持 ({exc})")

        # 2. 探测所有活跃输出设备
        renders = _enum_endpoints_raw(enum_ptr, E_RENDER)
        captures = _enum_endpoints_raw(enum_ptr, E_CAPTURE)
        lines.append(f"• 活跃音频输出设备数：{len(renders)}，输入设备数：{len(captures)}")
        for dev_id, name in renders:
            st = _WasapiStreamHandle(dev_id, name, is_loopback=True)
            try:
                st.open(enum_ptr)
                opened.append((f"[输出] {name}", st))
            except Exception as exc:
                st.close()
                lines.append(f"   - [输出] {name}：打开 Loopback 失败 ({exc})")

        # 3. 实时采样 1 秒记录各通道峰值 RMS 与收包次数
        peaks: Dict[str, Tuple[float, int]] = {label: (0.0, 0) for label, _ in opened}
        t_end = time.time() + sample_sec
        while time.time() < t_end:
            for label, st in opened:
                pcm, rms, alive = st.drain_packets()  # type: ignore[attr-defined]
                if alive and pcm is not None and pcm.size > 0:
                    prev_rms, prev_cnt = peaks[label]
                    peaks[label] = (max(prev_rms, rms), prev_cnt + 1)
            time.sleep(0.05)

        lines.append("\n【1秒实时信号采样结果】")
        any_sound = False
        for label, (peak, cnt) in peaks.items():
            has_sig = peak >= 0.002
            if has_sig:
                any_sound = True
            flag = "🔊 检测到声音！" if has_sig else ("有静音包" if cnt > 0 else "无数据")
            lines.append(f"  · {label}：峰值={peak:.4f} ({flag})")

        lines.append("\n【诊断结论与建议】")
        if any_sound:
            lines.append("✅ 已捕获到真实音频信号！直接使用“[自动] 全部输出+内核环回自动拾音”即可正常出双语字幕。")
        elif citrix_hint:
            lines.append(
                "⚠️ 远端音频通道当前完全无声（峰值=0）。若此时你本地耳机正听到 Teams 声音，说明公司开启了\n"
                "   「Citrix HDX Teams 媒体卸载（WebRTC Offloading）」—— 语音流直接发往你的本地电脑解码，\n"
                "   未经过远端虚拟机系统，因此在 Citrix 远端内物理上不存在 Teams 音频流。\n\n"
                "👉 两种立即可用方案：\n"
                "   1) 【纯远端推荐·零音频依赖】在远端 Teams 会议中打开「更多 → 语言和语音 → 实时字幕」，\n"
                "      然后点击本工具顶部「屏幕画框 (Ctrl+Alt+S)」框住字幕条 + 0.2s 自动监控，实时秒翻字幕！\n"
                "   2) 【本机收音】把本绿色便携包放在你自己的本地电脑运行，即可直接捕获本地耳机里的会议音频。"
            )
        else:
            lines.append("ℹ️ 当前 1 秒内未播放声音，请在对方说话或播放视频时再次点击“音频诊断”。")
    finally:
        for _label, st in opened:
            try:
                st.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        _com_release(enum_ptr)
        if need_uninit:
            ole32.CoUninitialize()

    return "\n".join(lines)


class SpeechSegmenter:
    """基于能量门限的实时语音断句器（带前置缓冲、静音断句与最长句强制切分）。"""

    SAMPLE_RATE = 16000

    def __init__(
        self,
        rms_threshold: float = 0.008,
        silence_sec: float = 0.70,
        min_speech_sec: float = 0.45,
        max_segment_sec: float = 6.8,
        pre_roll_sec: float = 0.35,
    ) -> None:
        self.rms_threshold = rms_threshold
        self.silence_sec = silence_sec
        self.min_speech_sec = min_speech_sec
        self.max_segment_sec = max_segment_sec
        self._pre_roll_max = int(self.SAMPLE_RATE * pre_roll_sec)

        self._pre_roll: deque[np.ndarray] = deque()
        self._pre_roll_samples = 0

        self._in_speech = False
        self._chunks: List[np.ndarray] = []
        self._total_samples = 0
        self._speech_samples = 0
        self._silence_samples = 0

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pre_roll_samples = 0
        self._in_speech = False
        self._chunks.clear()
        self._total_samples = 0
        self._speech_samples = 0
        self._silence_samples = 0

    def feed(self, pcm_i16: np.ndarray, rms: float) -> Optional[bytes]:
        n = int(pcm_i16.size)
        if n <= 0:
            return None

        is_voice = rms >= self.rms_threshold

        if not self._in_speech:
            if is_voice:
                self._in_speech = True
                self._chunks = list(self._pre_roll)
                self._total_samples = self._pre_roll_samples
                self._pre_roll.clear()
                self._pre_roll_samples = 0
                self._chunks.append(pcm_i16)
                self._total_samples += n
                self._speech_samples = n
                self._silence_samples = 0
            else:
                self._pre_roll.append(pcm_i16)
                self._pre_roll_samples += n
                while self._pre_roll and self._pre_roll_samples > self._pre_roll_max:
                    dropped = self._pre_roll.popleft()
                    self._pre_roll_samples -= int(dropped.size)
            return None

        self._chunks.append(pcm_i16)
        self._total_samples += n
        if is_voice:
            self._speech_samples += n
            self._silence_samples = 0
        else:
            self._silence_samples += n

        silence_dur = self._silence_samples / self.SAMPLE_RATE
        total_dur = self._total_samples / self.SAMPLE_RATE

        if silence_dur >= self.silence_sec:
            return self._flush(min_speech=self.min_speech_sec)

        if (total_dur >= self.max_segment_sec - 1.5 and silence_dur >= 0.25) or (
            total_dur >= self.max_segment_sec
        ):
            return self._flush(min_speech=self.min_speech_sec)

        return None

    def flush_pending(self) -> Optional[bytes]:
        if not self._in_speech:
            return None
        return self._flush(min_speech=0.35)

    def _flush(self, min_speech: float) -> Optional[bytes]:
        speech_dur = self._speech_samples / self.SAMPLE_RATE
        chunks = self._chunks
        self._in_speech = False
        self._chunks = []
        self._total_samples = 0
        self._speech_samples = 0
        self._silence_samples = 0

        if speech_dur < min_speech or not chunks:
            return None
        return np.concatenate(chunks).tobytes()


# ==================== 多引擎语音识别（ASR） ====================


def _pcm16k_to_wav_bytes(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm)
    return buf.getvalue()


class SpeechRecognizerManager:
    """统一封装三种语音识别引擎：免费在线 / 本地 Faster-Whisper / OpenAI 兼容语音 API。"""

    def __init__(self, config: TranslatorConfig) -> None:
        self.config = config
        self._whisper_model = None
        self._whisper_model_name = ""
        self._whisper_lock = threading.Lock()
        self.last_asr_used: str = ""

    def recognize(self, pcm_16k: bytes) -> str:
        engine = self.config.asr_engine
        if engine == "whisper_local":
            return self._recognize_whisper_local(pcm_16k)
        if engine == "openai_api":
            return self._recognize_openai_api(pcm_16k)
        return self._recognize_free_google(pcm_16k)

    def _recognize_free_google(self, pcm_16k: bytes) -> str:
        try:
            import speech_recognition as sr
        except ImportError as exc:
            raise RuntimeError(
                "缺少 SpeechRecognition 包，请执行：pip install SpeechRecognition"
            ) from exc

        lang = self.config.asr_source_lang
        if not lang or lang == "auto":
            lang = "en-US"

        self.last_asr_used = f"免费在线ASR({lang})"
        rec = sr.Recognizer()
        audio_data = sr.AudioData(pcm_16k, 16000, 2)
        try:
            text = rec.recognize_google(audio_data, language=lang)
            return str(text).strip()
        except sr.UnknownValueError:
            return ""
        except sr.RequestError as exc:
            raise RuntimeError(f"免费在线语音识别请求失败：{exc}") from exc

    def _recognize_whisper_local(self, pcm_16k: bytes) -> str:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError(
                "未安装 faster-whisper，请执行：pip install faster-whisper"
            ) from exc

        model_name = self.config.asr_whisper_model.strip() or "base"
        with self._whisper_lock:
            if self._whisper_model is None or self._whisper_model_name != model_name:
                self._whisper_model = WhisperModel(
                    model_name, device="auto", compute_type="int8"
                )
                self._whisper_model_name = model_name

        self.last_asr_used = f"本地Whisper({model_name})"
        audio_f32 = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32) / 32768.0
        lang_code = ASR_SOURCE_LANGUAGES.get(self.config.asr_source_lang, {}).get("whisper", "")
        segments, _info = self._whisper_model.transcribe(
            audio_f32,
            language=lang_code or None,
            beam_size=1,
            vad_filter=True,
        )
        parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
        return " ".join(parts).strip()

    def _recognize_openai_api(self, pcm_16k: bytes) -> str:
        base_url = (self.config.asr_api_base_url or self.config.openai_base_url).strip().rstrip("/")
        api_key = (self.config.asr_api_key or self.config.openai_api_key).strip()
        model = self.config.asr_api_model.strip() or "whisper-1"

        if not base_url:
            raise RuntimeError("请先在“语音/翻译设置”中填写语音 API 的 Base URL。")

        endpoint = base_url if base_url.endswith("/audio/transcriptions") else f"{base_url}/audio/transcriptions"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        wav_bytes = _pcm16k_to_wav_bytes(pcm_16k)
        form_data = {"model": model}
        lang_code = ASR_SOURCE_LANGUAGES.get(self.config.asr_source_lang, {}).get("api", "")
        if lang_code:
            form_data["language"] = lang_code

        self.last_asr_used = f"语音API({model})"
        resp = requests.post(
            endpoint,
            headers=headers,
            data=form_data,
            files={"file": ("segment.wav", wav_bytes, "audio/wav")},
            timeout=25.0,
        )
        resp.raise_for_status()
        payload = resp.json()
        return str(payload.get("text", "")).strip()


# ==================== 实时双语字幕流水线 ====================


@dataclass
class SubtitleItem:
    timestamp: str
    source_text: str
    translated_text: str
    asr_ms: float = 0.0
    trans_ms: float = 0.0
    asr_provider: str = ""
    trans_provider: str = ""


class LiveAudioTranslator:
    """支持全设备自动拾音的 WASAPI 音频捕获 -> VAD 断句 -> ASR -> 翻译流水线。"""

    def __init__(
        self,
        translator: TranslatorManager,
        on_subtitle: Callable[[SubtitleItem], None],
        on_level: Optional[Callable[[float], None]] = None,
        on_status: Optional[Callable[[str, bool], None]] = None,
    ) -> None:
        self.translator = translator
        self.recognizer = SpeechRecognizerManager(translator.config)
        self.on_subtitle = on_subtitle
        self.on_level = on_level
        self.on_status = on_status

        self._stop_event = threading.Event()
        self._capture_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._seg_queue: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=8)
        self.running = False
        self.device_id: str = AUTO_ALL_OUTPUTS_ID
        self.is_loopback: bool = True

    def update_config(self, config: TranslatorConfig) -> None:
        self.recognizer.config = config

    def start(self, device_id: str = AUTO_ALL_OUTPUTS_ID, is_loopback: bool = True) -> None:
        if self.running:
            return
        self.device_id = device_id or AUTO_ALL_OUTPUTS_ID
        self.is_loopback = is_loopback
        self._stop_event.clear()
        while not self._seg_queue.empty():
            try:
                self._seg_queue.get_nowait()
            except queue.Empty:
                break

        self.running = True
        self._worker_thread = threading.Thread(target=self._asr_worker_loop, daemon=True)
        self._capture_thread = threading.Thread(target=self._wasapi_capture_loop, daemon=True)
        self._worker_thread.start()
        self._capture_thread.start()

    def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        self._stop_event.set()
        try:
            self._seg_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._capture_thread is not None:
            self._capture_thread.join(timeout=2.0)
            self._capture_thread = None
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=2.0)
            self._worker_thread = None
        if self.on_level:
            try:
                self.on_level(0.0)
            except Exception:
                pass

    def _emit_status(self, msg: str, is_error: bool = False) -> None:
        if self.on_status:
            try:
                self.on_status(msg, is_error)
            except Exception:
                pass

    def _enqueue_segment(self, pcm: bytes) -> None:
        try:
            self._seg_queue.put_nowait(pcm)
        except queue.Full:
            try:
                self._seg_queue.get_nowait()
                self._seg_queue.put_nowait(pcm)
            except Exception:
                pass

    def _wasapi_capture_loop(self) -> None:
        hr_init = ole32.CoInitializeEx(None, 0)
        need_uninit = hr_init in (0, 1)

        enum_ptr = ctypes.c_void_p()
        streams: List[_WasapiStreamHandle] = []

        segmenter = SpeechSegmenter(
            rms_threshold=max(0.002, float(self.translator.config.asr_vad_threshold)),
            silence_sec=0.70,
            min_speech_sec=0.45,
            max_segment_sec=6.8,
        )

        try:
            hr = ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                23,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enum_ptr),
            )
            if hr != 0:
                raise RuntimeError(f"初始化 WASAPI 枚举器失败 (0x{hr & 0xFFFFFFFF:x})")

            if self.device_id == AUTO_ALL_OUTPUTS_ID:
                # 1. 优先加入 Windows 内核级进程环回（绕过 Citrix/RDP 虚拟声卡设备级 Loopback 限制）
                try:
                    pl = _ProcessLoopbackHandle(
                        os.getpid(), exclude_tree=True, name="内核进程环回(全进程)"
                    )
                    pl.open()
                    streams.append(pl)  # type: ignore[arg-type]
                except Exception:
                    pass

                # 2. 同时并发打开本机所有活跃音频输出设备的设备级 Loopback
                endpoints = _enum_endpoints_raw(enum_ptr, E_RENDER)
                for dev_id, name in endpoints:
                    handle = _WasapiStreamHandle(dev_id, name, is_loopback=True)
                    try:
                        handle.open(enum_ptr)
                        streams.append(handle)
                    except Exception:
                        handle.close()
                if not streams:
                    fallback = _WasapiStreamHandle(DEFAULT_CONSOLE_OUTPUT_ID, "默认输出", is_loopback=True)
                    fallback.open(enum_ptr)
                    streams.append(fallback)
                self._emit_status(f"已并发监听 {len(streams)} 路通道（含内核环回），自动拾音中...", False)
            elif self.device_id == PROCESS_LOOPBACK_ALL_ID:
                pl = _ProcessLoopbackHandle(
                    os.getpid(), exclude_tree=True, name="内核进程环回(全进程)"
                )
                pl.open()
                streams.append(pl)  # type: ignore[arg-type]
                self._emit_status("已开启内核进程环回（截获全系统进程音频）...", False)
            elif self.device_id == PROCESS_LOOPBACK_TEAMS_ID:
                teams_pid = _find_teams_pid()
                if teams_pid is None:
                    raise RuntimeError("未检测到运行中的 Microsoft Teams 进程，请改用“全系统进程”或“自动拾音”。")
                pl = _ProcessLoopbackHandle(
                    teams_pid, exclude_tree=False, name=f"内核进程环回(Teams PID={teams_pid})"
                )
                pl.open()
                streams.append(pl)  # type: ignore[arg-type]
                self._emit_status(f"已锁定 Teams 进程 (PID={teams_pid}) 内核音频流...", False)
            else:
                handle = _WasapiStreamHandle(self.device_id, "", is_loopback=self.is_loopback)
                handle.open(enum_ptr)
                streams.append(handle)
                mode_str = "环回输出" if self.is_loopback else "音频输入"
                self._emit_status(f"正在监听{mode_str}：{handle.name}", False)

            silent_chunk_16k = np.zeros(int(16000 * 0.04), dtype=np.int16)
            last_level_emit = 0.0
            active_source_name = ""
            started_at = time.time()
            ever_heard_audio = False
            warned_silent = False

            while not self._stop_event.is_set():
                best_pcm: Optional[np.ndarray] = None
                best_rms = 0.0
                best_name = ""
                alive_streams: List[_WasapiStreamHandle] = []

                for st in streams:
                    pcm_16k, rms, alive = st.drain_packets()
                    if not alive:
                        st.close()
                        continue
                    alive_streams.append(st)
                    if pcm_16k is not None and pcm_16k.size > 0:
                        if best_pcm is None or rms > best_rms:
                            best_pcm = pcm_16k
                            best_rms = rms
                            best_name = st.name

                streams = alive_streams
                if not streams:
                    raise RuntimeError("音频设备已全部断开或切换，请点刷新后重新开启监听。")

                if best_pcm is not None and best_rms >= 0.002:
                    ever_heard_audio = True
                    if best_name and best_name != active_source_name and len(streams) > 1:
                        active_source_name = best_name
                        self._emit_status(f"自动拾音中：{active_source_name}", False)

                if best_pcm is not None:
                    seg = segmenter.feed(best_pcm, best_rms)
                else:
                    # 全部输出端当前无数据包（静默期），补入 40ms 静音以触发句尾断句
                    seg = segmenter.feed(silent_chunk_16k, 0.0)
                if seg is not None:
                    self._enqueue_segment(seg)

                now = time.time()
                if self.on_level and now - last_level_emit >= 0.08:
                    last_level_emit = now
                    try:
                        self.on_level(best_rms)
                    except Exception:
                        pass

                # 若连续 8 秒完全 0 音量，提示用户点击“音频诊断”确认 Citrix 是否启用了 HDX 媒体卸载
                if not ever_heard_audio and not warned_silent and (now - started_at) >= 8.0:
                    warned_silent = True
                    self._emit_status(
                        "暂未收到音频：请点右侧“音频诊断”（若 Citrix 开启 HDX 卸载，可开 Teams 字幕+屏幕画框 0.2s 秒翻）",
                        False,
                    )

                time.sleep(0.04)

            tail = segmenter.flush_pending()
            if tail is not None:
                self._enqueue_segment(tail)

        except Exception as exc:
            self.running = False
            self._emit_status(f"音频监听异常：{exc}", True)
        finally:
            for st in streams:
                st.close()
            _com_release(enum_ptr)
            if need_uninit:
                ole32.CoUninitialize()

    def _asr_worker_loop(self) -> None:
        while not self._stop_event.is_set() or not self._seg_queue.empty():
            try:
                pcm = self._seg_queue.get(timeout=0.3)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue

            if pcm is None:
                break

            try:
                t0 = time.perf_counter()
                src_text = self.recognizer.recognize(pcm)
                asr_ms = (time.perf_counter() - t0) * 1000.0
                if not src_text:
                    continue

                t1 = time.perf_counter()
                if should_skip_translation(
                    src_text,
                    self.translator.config.target_lang,
                    skip_same_lang=self.translator.config.skip_same_lang,
                ):
                    dst_text = src_text
                    trans_provider = "同语种保留"
                else:
                    translated_list, _hits = self.translator.translate_texts([src_text])
                    dst_text = translated_list[0] if translated_list else src_text
                    trans_provider = self.translator.last_provider_used or "缓存命中"
                trans_ms = (time.perf_counter() - t1) * 1000.0

                item = SubtitleItem(
                    timestamp=time.strftime("%H:%M:%S"),
                    source_text=src_text,
                    translated_text=dst_text,
                    asr_ms=asr_ms,
                    trans_ms=trans_ms,
                    asr_provider=self.recognizer.last_asr_used,
                    trans_provider=trans_provider,
                )
                self.on_subtitle(item)
            except Exception as exc:
                self._emit_status(f"语音转写/翻译失败：{exc}", True)
