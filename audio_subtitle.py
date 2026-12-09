"""系统/Teams 音频输出实时捕获（原生 Windows WASAPI Loopback）与多引擎语音转写翻译模块。

特性：
1. 纯 Python ctypes 调用 Windows 原生 WASAPI Loopback（无需虚拟声卡、无需编译 C 扩展，完美兼容绿色便携版）；
2. 支持枚举并切换系统所有音频输出设备（扬声器/蓝牙耳机/显示器音频/默认设备）；
3. 内置静音补帧机制（解决 WASAPI 静音停包导致最后一句迟迟不断句的问题）+ 能量门限 VAD 智能断句；
4. 支持三种语音识别引擎：
   - free：默认免 Key 开箱即用（Google Web Speech 免费在线识别）
   - whisper_local：本地离线 Faster-Whisper（安装 faster-whisper 后即可零联网识别）
   - openai_api：OpenAI 兼容 /v1/audio/transcriptions（支持 OpenAI / Groq / 硅基流动 SenseVoice 等）
5. 复用 TranslatorManager（默认 Bing 免费翻译或用户配置的 OpenAI 兼容 API），实时输出双语字幕条目。
"""

from __future__ import annotations

import ctypes
import io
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

# PKEY_Device_FriendlyName = {a45c254e-df1c-4efd-8020-67d146a850e0}, 14
PKEY_Device_FriendlyName = _PROPERTYKEY(
    _make_guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 14
)

# WAVEFORMATEXTENSIBLE SubFormat GUIDs
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = uuid.UUID("00000003-0000-0010-8000-00aa00389b71").bytes_le
KSDATAFORMAT_SUBTYPE_PCM = uuid.UUID("00000001-0000-0010-8000-00aa00389b71").bytes_le

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
DEVICE_STATE_ACTIVE = 0x00000001
E_RENDER = 0
E_CONSOLE = 0
STGM_READ = 0
VT_LPWSTR = 31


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


@dataclass
class AudioOutputDevice:
    device_id: str  # "" 表示系统默认音频输出
    name: str


def list_audio_output_devices() -> List[AudioOutputDevice]:
    """枚举当前 Windows 上所有可用的音频输出设备（扬声器/耳机等）。"""
    devices: List[AudioOutputDevice] = [
        AudioOutputDevice(device_id="", name="默认音频输出（自动跟随当前扬声器/耳机）")
    ]
    hr_init = ole32.CoInitializeEx(None, 0)
    need_uninit = hr_init in (0, 1)

    enum_ptr = ctypes.c_void_p()
    coll_ptr = ctypes.c_void_p()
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

        # EnumAudioEndpoints(eRender=0, DEVICE_STATE_ACTIVE=1, &coll) -> vtable idx 3
        hr = _com_call(
            enum_ptr,
            3,
            ctypes.c_long,
            [ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            E_RENDER,
            DEVICE_STATE_ACTIVE,
            ctypes.byref(coll_ptr),
        )
        if hr != 0:
            return devices

        count = wintypes.UINT(0)
        # IMMDeviceCollection::GetCount -> idx 3
        if _com_call(coll_ptr, 3, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(count)) != 0:
            return devices

        for i in range(count.value):
            dev_ptr = ctypes.c_void_p()
            prop_ptr = ctypes.c_void_p()
            try:
                # IMMDeviceCollection::Item -> idx 4
                if _com_call(
                    coll_ptr, 4, ctypes.c_long, [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)], i, ctypes.byref(dev_ptr)
                ) != 0:
                    continue

                # IMMDevice::GetId -> idx 5
                id_ptr = ctypes.c_wchar_p()
                if _com_call(
                    dev_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_wchar_p)], ctypes.byref(id_ptr)
                ) != 0:
                    continue
                dev_id = id_ptr.value or ""
                ole32.CoTaskMemFree(ctypes.cast(id_ptr, ctypes.c_void_p))

                friendly_name = dev_id
                # IMMDevice::OpenPropertyStore -> idx 4
                if _com_call(
                    dev_ptr, 4, ctypes.c_long, [wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)], STGM_READ, ctypes.byref(prop_ptr)
                ) == 0:
                    pv = _PROPVARIANT()
                    # IPropertyStore::GetValue -> idx 5
                    if _com_call(
                        prop_ptr, 5, ctypes.c_long, [ctypes.POINTER(_PROPERTYKEY), ctypes.POINTER(_PROPVARIANT)], ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv)
                    ) == 0:
                        if pv.vt == VT_LPWSTR and pv.pwszVal:
                            friendly_name = ctypes.wstring_at(pv.pwszVal)
                        ole32.PropVariantClear(ctypes.byref(pv))

                if dev_id:
                    devices.append(AudioOutputDevice(device_id=dev_id, name=friendly_name))
            finally:
                _com_release(prop_ptr)
                _com_release(dev_ptr)
    except Exception:
        pass
    finally:
        _com_release(coll_ptr)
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
    """将 WASAPI 混音帧转为 16kHz 单声道 int16 数组，同时返回归一化 RMS 音量 (0~1)。"""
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


class SpeechSegmenter:
    """基于能量门限的实时语音断句器（带前置缓冲、静音断句与最长句强制切分）。"""

    SAMPLE_RATE = 16000

    def __init__(
        self,
        rms_threshold: float = 0.010,
        silence_sec: float = 0.75,
        min_speech_sec: float = 0.45,
        max_segment_sec: float = 7.0,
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
        """喂入一段 16kHz int16 音频，若切出完整话语则返回 PCM bytes。"""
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

        # 正在说话状态中
        self._chunks.append(pcm_i16)
        self._total_samples += n
        if is_voice:
            self._speech_samples += n
            self._silence_samples = 0
        else:
            self._silence_samples += n

        silence_dur = self._silence_samples / self.SAMPLE_RATE
        speech_dur = self._speech_samples / self.SAMPLE_RATE
        total_dur = self._total_samples / self.SAMPLE_RATE

        # 1. 说话后出现足够长停顿 -> 断句输出
        if silence_dur >= self.silence_sec:
            return self._flush(min_speech=self.min_speech_sec)

        # 2. 说话超过 5.5 秒且遇到短暂换气停顿 (>= 0.25s)，或达到最大时长 -> 切句保证实时性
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
        merged = np.concatenate(chunks)
        return merged.tobytes()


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
    """WASAPI Loopback 实时音频捕获 -> VAD 断句 -> ASR 转写 -> 翻译 -> 回调输出双语字幕。"""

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
        self.device_id: str = ""

    def update_config(self, config: TranslatorConfig) -> None:
        self.recognizer.config = config

    def start(self, device_id: str = "") -> None:
        if self.running:
            return
        self.device_id = device_id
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
            # 队列满时丢弃最旧未识别片段，保持实时性
            try:
                self._seg_queue.get_nowait()
                self._seg_queue.put_nowait(pcm)
            except Exception:
                pass

    def _wasapi_capture_loop(self) -> None:
        hr_init = ole32.CoInitializeEx(None, 0)
        need_uninit = hr_init in (0, 1)

        enum_ptr = ctypes.c_void_p()
        dev_ptr = ctypes.c_void_p()
        client_ptr = ctypes.c_void_p()
        cap_ptr = ctypes.c_void_p()
        wfex_ptr = ctypes.c_void_p()
        started = False

        segmenter = SpeechSegmenter(
            rms_threshold=max(0.003, float(self.translator.config.asr_vad_threshold)),
            silence_sec=0.75,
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

            if self.device_id:
                # IMMDeviceEnumerator::GetDevice(pwstrId, &dev) -> idx 5
                hr = _com_call(
                    enum_ptr,
                    5,
                    ctypes.c_long,
                    [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)],
                    self.device_id,
                    ctypes.byref(dev_ptr),
                )
            else:
                # GetDefaultAudioEndpoint(eRender, eConsole, &dev) -> idx 4
                hr = _com_call(
                    enum_ptr,
                    4,
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                    E_RENDER,
                    E_CONSOLE,
                    ctypes.byref(dev_ptr),
                )
            if hr != 0:
                raise RuntimeError(f"打开音频输出设备失败 (0x{hr & 0xFFFFFFFF:x})，请检查扬声器/耳机是否已连接。")

            # IMMDevice::Activate -> idx 3
            hr = _com_call(
                dev_ptr,
                3,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(IID_IAudioClient),
                23,
                None,
                ctypes.byref(client_ptr),
            )
            if hr != 0:
                raise RuntimeError(f"激活 IAudioClient 失败 (0x{hr & 0xFFFFFFFF:x})")

            # GetMixFormat -> idx 8
            hr = _com_call(client_ptr, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(wfex_ptr))
            if hr != 0:
                raise RuntimeError(f"获取音频混音格式失败 (0x{hr & 0xFFFFFFFF:x})")

            fmt_hdr = ctypes.string_at(wfex_ptr, 18)
            wFormatTag, nChannels, nSamplesPerSec, _avg, nBlockAlign, wBitsPerSample, cbSize = struct.unpack(
                "<HHIIHHH", fmt_hdr
            )
            is_float = wFormatTag == 3  # WAVE_FORMAT_IEEE_FLOAT
            if wFormatTag == 0xFFFE and cbSize >= 22:
                ext_bytes = ctypes.string_at(wfex_ptr, 40)
                subformat = ext_bytes[24:40]
                is_float = subformat == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT

            # Initialize(SHARED, LOOPBACK, 1s buffer) -> idx 3
            hr = _com_call(
                client_ptr,
                3,
                ctypes.c_long,
                [ctypes.c_int, wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_void_p, ctypes.c_void_p],
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_LOOPBACK,
                10_000_000,
                0,
                wfex_ptr,
                None,
            )
            if hr != 0:
                raise RuntimeError(f"初始化 WASAPI 环回监听失败 (0x{hr & 0xFFFFFFFF:x})")

            # GetService(IID_IAudioCaptureClient) -> idx 14
            hr = _com_call(
                client_ptr,
                14,
                ctypes.c_long,
                [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(IID_IAudioCaptureClient),
                ctypes.byref(cap_ptr),
            )
            if hr != 0:
                raise RuntimeError(f"获取音频捕获客户端失败 (0x{hr & 0xFFFFFFFF:x})")

            # Start -> idx 10
            hr = _com_call(client_ptr, 10, ctypes.c_long, [])
            if hr != 0:
                raise RuntimeError(f"启动音频捕获失败 (0x{hr & 0xFFFFFFFF:x})")
            started = True

            self._emit_status(
                f"正在监听系统音频输出（{nSamplesPerSec}Hz {nChannels}ch）→ 实时双语字幕...", False
            )

            silent_chunk_16k = np.zeros(int(16000 * 0.04), dtype=np.int16)
            last_level_emit = 0.0

            while not self._stop_event.is_set():
                pkt_frames = wintypes.UINT(0)
                hr = _com_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
                if hr != 0:
                    raise RuntimeError("音频输出设备已断开或发生切换，请重新开启监听。")

                got_any = False
                peak_rms = 0.0

                while pkt_frames.value > 0 and not self._stop_event.is_set():
                    got_any = True
                    data_ptr = ctypes.c_void_p()
                    num_frames = wintypes.UINT(0)
                    flags = wintypes.DWORD(0)

                    # GetBuffer(&pData, &numFrames, &flags, NULL, NULL) -> idx 3
                    hr = _com_call(
                        cap_ptr,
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
                        frames_cnt = num_frames.value
                        if frames_cnt > 0:
                            if flags.value & AUDCLNT_BUFFERFLAGS_SILENT or not data_ptr.value:
                                out_len = max(1, int(round(frames_cnt * 16000.0 / nSamplesPerSec)))
                                pcm_16k = np.zeros(out_len, dtype=np.int16)
                                rms = 0.0
                            else:
                                byte_len = frames_cnt * nBlockAlign
                                raw_bytes = ctypes.string_at(data_ptr, byte_len)
                                pcm_16k, rms = _resample_to_16k_mono_i16(
                                    raw_bytes,
                                    frames_cnt,
                                    nChannels,
                                    nSamplesPerSec,
                                    wBitsPerSample,
                                    is_float,
                                )
                            peak_rms = max(peak_rms, rms)
                            seg = segmenter.feed(pcm_16k, rms)
                            if seg is not None:
                                self._enqueue_segment(seg)
                    finally:
                        # ReleaseBuffer(numFrames) -> idx 4
                        _com_call(cap_ptr, 4, ctypes.c_long, [wintypes.UINT], num_frames.value)

                    hr = _com_call(cap_ptr, 5, ctypes.c_long, [ctypes.POINTER(wintypes.UINT)], ctypes.byref(pkt_frames))
                    if hr != 0:
                        break

                # 若系统当前无音频播放，WASAPI Loopback 不会发包；补入 40ms 静音以触发句尾断句
                if not got_any:
                    seg = segmenter.feed(silent_chunk_16k, 0.0)
                    if seg is not None:
                        self._enqueue_segment(seg)

                now = time.time()
                if self.on_level and now - last_level_emit >= 0.08:
                    last_level_emit = now
                    try:
                        self.on_level(peak_rms)
                    except Exception:
                        pass

                time.sleep(0.04)

            # 停止时把残留未输出的话语冲刷出来
            tail = segmenter.flush_pending()
            if tail is not None:
                self._enqueue_segment(tail)

        except Exception as exc:
            self.running = False
            self._emit_status(f"音频监听异常：{exc}", True)
        finally:
            if started and client_ptr.value:
                try:
                    _com_call(client_ptr, 11, ctypes.c_long, [])
                except Exception:
                    pass
            if wfex_ptr.value:
                ole32.CoTaskMemFree(wfex_ptr)
            _com_release(cap_ptr)
            _com_release(client_ptr)
            _com_release(dev_ptr)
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
