"""Teams 窗口微信 DLL 实时截图翻译工具（独立译文窗口主程序）。

功能亮点：
- 底层采用本机微信 4.x 本地离线 OCR 动态库（mmmojo_64.dll + wxocr.dll）提取文字与像素坐标；
- 支持后台/遮挡截获 Microsoft Teams（及任意桌面窗口）画面，支持按比例框选局部监控区域（如聊天区/会议字幕区）；
- 支持自动实时定时截屏翻译（内置画面变化检测，画面未变不重复请求）与全局快捷键（Ctrl+Alt+T）一键触发；
- 支持双视图一键切换：原位图片覆盖译文视图（类似微信截图翻译）+ 双语文本列表视图（方便阅读与复制）+ 原文对照视图；
- 默认免 Key 免费在线翻译开箱即用，同时支持在设置中一键切换 DeepSeek / OpenAI / 本地 Ollama 等 OpenAI 兼容 API。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable, List, Optional, Tuple

from PIL import Image, ImageTk

from audio_subtitle import (
    ASR_SOURCE_LANGUAGES,
    AUTO_ALL_OUTPUTS_ID,
    AudioOutputDevice,
    LiveAudioTranslator,
    SubtitleItem,
    diagnose_citrix_audio,
    list_audio_output_devices,
)
from overlay_renderer import RenderedRegion, render_translated_overlay
from screen_snipper import ScreenRegionSnipper
from translator import (
    SUPPORTED_LANGUAGES,
    TextBlock,
    TranslatorConfig,
    TranslatorManager,
    merge_ocr_lines,
)
from wechat_ocr_engine import WeChatOCREngine
from window_capture import (
    FrameChangeDetector,
    WindowInfo,
    capture_screen_rect,
    capture_window,
    enable_dpi_awareness,
    list_windows,
)

# 尽量在创建任何 Tk 窗口之前开启高 DPI 感知
enable_dpi_awareness()


# ==================== Windows 原生全局热键监听器 ====================

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012


class GlobalHotkeyListener:
    """基于 Win32 RegisterHotKey 的轻量全局热键线程，支持同时监听多个热键。"""

    def __init__(self, bindings: List[Tuple[int, int, Callable[[], None]]]) -> None:
        self.bindings = bindings
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self.registered_ids: List[int] = []

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()
        callbacks: dict[int, Callable[[], None]] = {}
        self.registered_ids = []
        for idx, (mods, vk, cb) in enumerate(self.bindings, start=1):
            if user32.RegisterHotKey(None, idx, mods | MOD_NOREPEAT, vk):
                callbacks[idx] = cb
                self.registered_ids.append(idx)
        if not callbacks:
            return
        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam in callbacks:
                    try:
                        callbacks[msg.wParam]()
                    except Exception:
                        pass
        finally:
            for hid in self.registered_ids:
                user32.UnregisterHotKey(None, hid)
            self.registered_ids = []

    def stop(self) -> None:
        if self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass


# ==================== 深色现代配色方案 ====================

COLORS = {
    "bg": "#181A1F",
    "panel": "#22252C",
    "panel_alt": "#2A2E37",
    "border": "#343946",
    "fg": "#ECEFF4",
    "muted": "#9AA3B2",
    "accent": "#5B65F5",
    "accent_hover": "#6F78FF",
    "success": "#2ECC71",
    "warning": "#F39C12",
    "danger": "#E74C3C",
    "canvas_bg": "#121418",
    "card_bg": "#21242B",
}


# ==================== 翻译设置弹窗 ====================


class SettingsDialog(tk.Toplevel):
    """翻译引擎、API 与微信路径设置对话框。"""

    def __init__(
        self,
        parent: tk.Tk,
        config: TranslatorConfig,
        translator: TranslatorManager,
        on_save: Callable[[TranslatorConfig], None],
    ) -> None:
        super().__init__(parent)
        self.title("翻译与引擎设置")
        self.configure(bg=COLORS["panel"])
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self.config_obj = config
        self.translator = translator
        self.on_save = on_save

        self.var_engine = tk.StringVar(value=config.engine)
        self.var_free_provider = tk.StringVar(value=config.free_provider)
        self.var_base_url = tk.StringVar(value=config.openai_base_url)
        self.var_api_key = tk.StringVar(value=config.openai_api_key)
        self.var_model = tk.StringVar(value=config.openai_model)
        self.var_opacity = tk.DoubleVar(value=config.overlay_opacity)
        self.var_weixin_exe = tk.StringVar(value=config.weixin_exe)
        self.var_wechat_ver_dir = tk.StringVar(value=config.wechat_ver_dir)
        # 语音识别设置
        self.var_asr_engine = tk.StringVar(value=config.asr_engine)
        self.var_asr_whisper_model = tk.StringVar(value=config.asr_whisper_model)
        self.var_asr_api_url = tk.StringVar(value=config.asr_api_base_url)
        self.var_asr_api_key = tk.StringVar(value=config.asr_api_key)
        self.var_asr_api_model = tk.StringVar(value=config.asr_api_model)
        self.var_vad_threshold = tk.DoubleVar(value=config.asr_vad_threshold)

        self._build_ui()
        self._toggle_engine_fields()
        self._toggle_asr_fields()
        self.update_idletasks()
        # 居中显示于主窗口
        px = parent.winfo_rootx() + max(20, (parent.winfo_width() - self.winfo_width()) // 2)
        py = parent.winfo_rooty() + max(20, (parent.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{px}+{py}")

    def _build_ui(self) -> None:
        pad = {"padx": 14, "pady": 6}
        container = tk.Frame(self, bg=COLORS["panel"])
        container.pack(fill="both", expand=True, padx=16, pady=14)

        # 引擎选择
        tk.Label(
            container,
            text="翻译引擎模式",
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            font=("Microsoft YaHei UI", 10, "bold"),
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        eng_row = tk.Frame(container, bg=COLORS["panel"])
        eng_row.grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))
        tk.Radiobutton(
            eng_row,
            text="免费在线翻译（免 API Key，开箱即用）",
            variable=self.var_engine,
            value="free",
            command=self._toggle_engine_fields,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(0, 16))
        tk.Radiobutton(
            eng_row,
            text="OpenAI 兼容 API（DeepSeek / GPT / Ollama）",
            variable=self.var_engine,
            value="openai",
            command=self._toggle_engine_fields,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")

        # 免费线路选项
        self.free_frame = tk.LabelFrame(
            container,
            text=" 免费在线翻译线路 ",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
            bd=1,
            relief="groove",
        )
        self.free_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        tk.Label(
            self.free_frame, text="优先线路：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=10, pady=8)
        ttk.Combobox(
            self.free_frame,
            textvariable=self.var_free_provider,
            values=["bing", "auto", "google", "mymemory"],
            state="readonly",
            width=18,
        ).pack(side="left", padx=4, pady=8)
        tk.Label(
            self.free_frame,
            text="（默认 bing：国内直连稳定，失败时自动兜底 Google / MyMemory）",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 8),
        ).pack(side="left", padx=6)

        # OpenAI 兼容 API 配置
        self.api_frame = tk.LabelFrame(
            container,
            text=" OpenAI 兼容 API 配置 ",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
            bd=1,
            relief="groove",
        )
        self.api_frame.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        preset_row = tk.Frame(self.api_frame, bg=COLORS["panel"])
        preset_row.grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4))
        tk.Label(
            preset_row, text="快速填入预设：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)
        ).pack(side="left")
        for label, url, mdl in [
            ("DeepSeek", "https://api.deepseek.com/v1", "deepseek-chat"),
            ("OpenAI", "https://api.openai.com/v1", "gpt-4o-mini"),
            ("通义千问", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
            ("本地 Ollama", "http://127.0.0.1:11434/v1", "qwen2.5:7b"),
        ]:
            tk.Button(
                preset_row,
                text=label,
                command=lambda u=url, m=mdl: self._apply_preset(u, m),
                bg=COLORS["panel_alt"],
                fg=COLORS["fg"],
                relief="flat",
                padx=8,
                pady=2,
                cursor="hand2",
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=4)

        self.api_entries: List[tk.Entry] = []
        fields = [
            ("Base URL：", self.var_base_url, False),
            ("API Key：", self.var_api_key, True),
            ("Model 名称：", self.var_model, False),
        ]
        for idx, (lbl, var, is_secret) in enumerate(fields, start=1):
            tk.Label(
                self.api_frame, text=lbl, bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
            ).grid(row=idx, column=0, sticky="w", padx=10, pady=5)
            ent = tk.Entry(
                self.api_frame,
                textvariable=var,
                width=46,
                bg=COLORS["panel_alt"],
                fg=COLORS["fg"],
                insertbackground=COLORS["fg"],
                relief="flat",
                show="*" if is_secret else "",
                font=("Consolas", 9),
            )
            ent.grid(row=idx, column=1, sticky="ew", padx=(0, 10), pady=5, ipady=4)
            self.api_entries.append(ent)

        # 语音识别（音频输出转双语字幕）设置
        asr_frame = tk.LabelFrame(
            container,
            text=" 语音识别引擎（实时捕获音频输出转底部双语字幕） ",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
            bd=1,
            relief="groove",
        )
        asr_frame.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 10))

        asr_mode_row = tk.Frame(asr_frame, bg=COLORS["panel"])
        asr_mode_row.grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(6, 4))
        for val, lbl in [
            ("free", "免费在线识别（免 Key）"),
            ("whisper_local", "本地离线 Whisper"),
            ("openai_api", "OpenAI 兼容语音 API"),
        ]:
            tk.Radiobutton(
                asr_mode_row,
                text=lbl,
                variable=self.var_asr_engine,
                value=val,
                command=self._toggle_asr_fields,
                bg=COLORS["panel"],
                fg=COLORS["fg"],
                selectcolor=COLORS["panel_alt"],
                activebackground=COLORS["panel"],
                activeforeground=COLORS["fg"],
                font=("Microsoft YaHei UI", 9),
            ).pack(side="left", padx=(0, 10))

        # 本地 Whisper 与静音门限行
        asr_opt_row = tk.Frame(asr_frame, bg=COLORS["panel"])
        asr_opt_row.grid(row=1, column=0, columnspan=2, sticky="w", padx=10, pady=3)
        tk.Label(
            asr_opt_row, text="Whisper 模型：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        self.cmb_whisper = ttk.Combobox(
            asr_opt_row,
            textvariable=self.var_asr_whisper_model,
            values=["tiny", "base", "small", "medium"],
            state="readonly",
            width=10,
        )
        self.cmb_whisper.pack(side="left", padx=(2, 14))
        tk.Label(
            asr_opt_row, text="收音门限：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        tk.Scale(
            asr_opt_row,
            variable=self.var_vad_threshold,
            from_=0.004,
            to=0.050,
            resolution=0.002,
            orient="horizontal",
            length=150,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            highlightthickness=0,
            troughcolor=COLORS["panel_alt"],
        ).pack(side="left", padx=4)

        # 语音 API 预设
        asr_preset_row = tk.Frame(asr_frame, bg=COLORS["panel"])
        asr_preset_row.grid(row=2, column=0, columnspan=2, sticky="w", padx=10, pady=(2, 4))
        tk.Label(
            asr_preset_row, text="语音 API 预设：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)
        ).pack(side="left")
        for label, url, mdl in [
            ("Groq Whisper", "https://api.groq.com/openai/v1", "whisper-large-v3-turbo"),
            ("硅基流动 SenseVoice", "https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall"),
            ("OpenAI Whisper", "https://api.openai.com/v1", "whisper-1"),
        ]:
            tk.Button(
                asr_preset_row,
                text=label,
                command=lambda u=url, m=mdl: self._apply_asr_preset(u, m),
                bg=COLORS["panel_alt"],
                fg=COLORS["fg"],
                relief="flat",
                padx=8,
                pady=2,
                cursor="hand2",
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=4)

        self.asr_api_entries: List[tk.Entry] = []
        for idx, (lbl, var, is_secret) in enumerate(
            [
                ("语音 Base URL：", self.var_asr_api_url, False),
                ("语音 API Key：", self.var_asr_api_key, True),
                ("语音 Model：", self.var_asr_api_model, False),
            ],
            start=3,
        ):
            tk.Label(
                asr_frame, text=lbl, bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
            ).grid(row=idx, column=0, sticky="w", padx=10, pady=3)
            ent = tk.Entry(
                asr_frame,
                textvariable=var,
                width=44,
                bg=COLORS["panel_alt"],
                fg=COLORS["fg"],
                insertbackground=COLORS["fg"],
                relief="flat",
                show="*" if is_secret else "",
                font=("Consolas", 8),
            )
            ent.grid(row=idx, column=1, sticky="ew", padx=(0, 10), pady=3, ipady=3)
            self.asr_api_entries.append(ent)

        # 显示与微信路径
        misc_frame = tk.LabelFrame(
            container,
            text=" 渲染与 OCR 路径（默认使用本地 ocr_runtime 绿色便携库，通常无需填写） ",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
            bd=1,
            relief="groove",
        )
        misc_frame.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 12))

        tk.Label(
            misc_frame, text="原位背景不透明度：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).grid(row=0, column=0, sticky="w", padx=10, pady=6)
        tk.Scale(
            misc_frame,
            variable=self.var_opacity,
            from_=0.65,
            to=1.0,
            resolution=0.05,
            orient="horizontal",
            length=220,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            highlightthickness=0,
            troughcolor=COLORS["panel_alt"],
        ).grid(row=0, column=1, sticky="w", padx=6, pady=2)

        tk.Label(
            misc_frame, text="Weixin.exe 路径：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).grid(row=1, column=0, sticky="w", padx=10, pady=4)
        tk.Entry(
            misc_frame,
            textvariable=self.var_weixin_exe,
            width=44,
            bg=COLORS["panel_alt"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 8),
        ).grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=4, ipady=3)

        tk.Label(
            misc_frame, text="微信版本目录：", bg=COLORS["panel"], fg=COLORS["fg"], font=("Microsoft YaHei UI", 9)
        ).grid(row=2, column=0, sticky="w", padx=10, pady=(4, 8))
        tk.Entry(
            misc_frame,
            textvariable=self.var_wechat_ver_dir,
            width=44,
            bg=COLORS["panel_alt"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Consolas", 8),
        ).grid(row=2, column=1, sticky="ew", padx=(0, 10), pady=(4, 8), ipady=3)

        # 底部按钮行
        btn_row = tk.Frame(container, bg=COLORS["panel"])
        btn_row.grid(row=6, column=0, columnspan=2, sticky="ew")

        tk.Button(
            btn_row,
            text="测试当前翻译配置",
            command=self._test_connection,
            bg=COLORS["panel_alt"],
            fg=COLORS["fg"],
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left")

        tk.Button(
            btn_row,
            text="清空翻译缓存",
            command=self._clear_cache,
            bg=COLORS["panel_alt"],
            fg=COLORS["muted"],
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=8)

        tk.Button(
            btn_row,
            text="取消",
            command=self.destroy,
            bg=COLORS["panel_alt"],
            fg=COLORS["fg"],
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="right")

        tk.Button(
            btn_row,
            text="保存设置",
            command=self._save,
            bg=COLORS["accent"],
            fg="#FFFFFF",
            relief="flat",
            padx=16,
            pady=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="right", padx=(0, 8))

    def _apply_preset(self, base_url: str, model: str) -> None:
        self.var_engine.set("openai")
        self.var_base_url.set(base_url)
        self.var_model.set(model)
        self._toggle_engine_fields()

    def _apply_asr_preset(self, base_url: str, model: str) -> None:
        self.var_asr_engine.set("openai_api")
        self.var_asr_api_url.set(base_url)
        self.var_asr_api_model.set(model)
        self._toggle_asr_fields()

    def _toggle_engine_fields(self) -> None:
        state = "normal" if self.var_engine.get() == "openai" else "disabled"
        for ent in self.api_entries:
            ent.configure(state=state)

    def _toggle_asr_fields(self) -> None:
        mode = self.var_asr_engine.get()
        api_state = "normal" if mode == "openai_api" else "disabled"
        for ent in self.asr_api_entries:
            ent.configure(state=api_state)
        self.cmb_whisper.configure(state="readonly" if mode == "whisper_local" else "disabled")

    def _build_temp_config(self) -> TranslatorConfig:
        cfg = TranslatorConfig(**self.config_obj.__dict__)
        cfg.engine = self.var_engine.get()
        cfg.free_provider = self.var_free_provider.get()
        cfg.openai_base_url = self.var_base_url.get().strip()
        cfg.openai_api_key = self.var_api_key.get().strip()
        cfg.openai_model = self.var_model.get().strip()
        cfg.overlay_opacity = float(self.var_opacity.get())
        cfg.weixin_exe = self.var_weixin_exe.get().strip()
        cfg.wechat_ver_dir = self.var_wechat_ver_dir.get().strip()
        cfg.asr_engine = self.var_asr_engine.get()
        cfg.asr_whisper_model = self.var_asr_whisper_model.get().strip() or "base"
        cfg.asr_api_base_url = self.var_asr_api_url.get().strip()
        cfg.asr_api_key = self.var_asr_api_key.get().strip()
        cfg.asr_api_model = self.var_asr_api_model.get().strip() or "whisper-1"
        cfg.asr_vad_threshold = float(self.var_vad_threshold.get())
        return cfg

    def _clear_cache(self) -> None:
        self.translator.clear_cache()
        messagebox.showinfo("提示", "已清空翻译结果缓存。", parent=self)

    def _test_connection(self) -> None:
        tmp_cfg = self._build_temp_config()
        tester = TranslatorManager(tmp_cfg)
        try:
            res, _ = tester.translate_texts(["Hello Microsoft Teams! Translation connection test succeeded."])
            messagebox.showinfo(
                "测试成功",
                f"线路：{tester.last_provider_used}\n\n原文：Hello Microsoft Teams! Translation connection test succeeded.\n译文：{res[0]}",
                parent=self,
            )
        except Exception as exc:
            messagebox.showerror("测试失败", f"翻译请求出错：\n{exc}", parent=self)

    def _save(self) -> None:
        new_cfg = self._build_temp_config()
        new_cfg.save()
        self.on_save(new_cfg)
        self.destroy()


# ==================== 主应用窗口 ====================


class TeamsWeChatTranslatorApp:
    """Teams 窗口微信 DLL 截图翻译独立窗口。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Teams 实时截图与音频翻译（微信 OCR DLL 绿色便携版）")
        self.root.geometry("1080x820")
        self.root.minsize(820, 580)
        self.root.configure(bg=COLORS["bg"])

        self.config = TranslatorConfig.load()
        self.translator = TranslatorManager(self.config)
        self.ocr_engine: Optional[WeChatOCREngine] = None
        self.change_detector = FrameChangeDetector()

        self.windows: List[WindowInfo] = []
        self.selected_hwnd: Optional[int] = None
        self.roi_norm: Optional[Tuple[float, float, float, float]] = None
        self.screen_region: Optional[Tuple[int, int, int, int]] = None  # 全屏画框物理坐标 (l,t,r,b)
        self._active_snipper: Optional[ScreenRegionSnipper] = None

        # 实时音频输出双语字幕控制器
        self.audio_devices: List[AudioOutputDevice] = []
        self.subtitle_items: List[SubtitleItem] = []
        self.audio_translator = LiveAudioTranslator(
            translator=self.translator,
            on_subtitle=lambda item: self._post_ui(lambda i=item: self._append_subtitle(i)),
            on_level=lambda lvl: self._post_ui(lambda v=lvl: self._update_audio_meter(v)),
            on_status=lambda msg, err: self._post_ui(lambda m=msg, e=err: self._on_audio_status(m, e)),
        )
        self.var_audio_device = tk.StringVar(value="")
        self.var_asr_lang = tk.StringVar(
            value=ASR_SOURCE_LANGUAGES.get(self.config.asr_source_lang, {}).get("label", "英语 (English)")
        )
        self.var_show_audio_panel = tk.BooleanVar(value=self.config.audio_panel_visible)

        # 运行状态
        self.monitoring = False
        self._monitor_after_id: Optional[str] = None
        self.busy = False
        self.selecting_roi = False
        self._closing = False
        self._ui_queue: "queue.Queue[Callable[[], None]]" = queue.Queue()

        # 当前视图数据
        self.current_view = tk.StringVar(value="overlay")  # overlay / bilingual / original
        self.var_window = tk.StringVar(value="")
        self.var_lang = tk.StringVar(
            value=SUPPORTED_LANGUAGES.get(self.config.target_lang, {}).get("label", "简体中文")
        )
        self._capture_mode_labels = {
            "auto": "智能抓图",
            "screen": "跨屏直抓",
            "printwindow": "后台抓图",
        }
        self.var_capture_mode = tk.StringVar(
            value=self._capture_mode_labels.get(self.config.capture_mode, "智能抓图")
        )
        self.var_interval = tk.StringVar(value=f"{self.config.refresh_interval:.1f}s")
        self.var_topmost = tk.BooleanVar(value=False)
        self.var_merge = tk.BooleanVar(value=self.config.merge_paragraphs)
        self.var_skip_same = tk.BooleanVar(value=self.config.skip_same_lang)
        self.var_search = tk.StringVar(value="")

        self.last_raw_image: Optional[Image.Image] = None
        self.last_overlay_image: Optional[Image.Image] = None
        self.last_blocks: List[TextBlock] = []
        self.last_regions: List[RenderedRegion] = []
        self.selected_block: Optional[TextBlock] = None

        # 画布显示与交互参数
        self._photo_ref: Optional[ImageTk.PhotoImage] = None
        self._zoom_mode = "fit"  # "fit" 或 "manual"
        self._scale = 1.0
        self._img_offset = (0, 0)
        self._drag_start: Optional[Tuple[int, int]] = None
        self._roi_rect_id: Optional[int] = None

        self._configure_ttk_styles()
        self._build_ui()

        # 全局热键：Ctrl+Alt+T (0x54) 立即截图翻译，Ctrl+Alt+S (0x53) 全屏画框选区
        self.hotkey_listener = GlobalHotkeyListener(
            [
                (MOD_CONTROL | MOD_ALT, 0x54, lambda: self._post_ui(self.trigger_manual_capture)),
                (MOD_CONTROL | MOD_ALT, 0x53, lambda: self._post_ui(self.start_screen_snip)),
            ]
        )
        self.hotkey_listener.start()

        # 启动后异步初始化微信 OCR DLL 引擎并刷新窗口列表
        self.root.after(150, self._on_startup)
        self.root.after(50, self._drain_ui_queue)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=COLORS["panel_alt"],
            background=COLORS["panel_alt"],
            foreground=COLORS["fg"],
            arrowcolor=COLORS["fg"],
            bordercolor=COLORS["border"],
            lightcolor=COLORS["border"],
            darkcolor=COLORS["border"],
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", COLORS["panel_alt"])],
            foreground=[("readonly", COLORS["fg"])],
            selectbackground=[("readonly", COLORS["accent"])],
            selectforeground=[("readonly", "#FFFFFF")],
        )

    def _build_ui(self) -> None:
        # ---------- 顶部工具栏 1：窗口捕获与监控 ----------
        bar1 = tk.Frame(self.root, bg=COLORS["panel"], pady=7, padx=10)
        bar1.pack(fill="x")

        tk.Label(
            bar1, text="目标窗口：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")

        self.cmb_window = ttk.Combobox(
            bar1,
            textvariable=self.var_window,
            state="readonly",
            width=36,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_window.pack(side="left", padx=(2, 6))
        self.cmb_window.bind("<<ComboboxSelected>>", self._on_window_selected)

        self._make_btn(bar1, "刷新", self.refresh_windows, bg=COLORS["panel_alt"]).pack(side="left", padx=(0, 10))

        self.btn_capture = self._make_btn(
            bar1,
            "立即截图翻译 (Ctrl+Alt+T)",
            self.trigger_manual_capture,
            bg=COLORS["accent"],
            fg="#FFFFFF",
            bold=True,
        )
        self.btn_capture.pack(side="left", padx=(0, 8))

        self.btn_monitor = self._make_btn(
            bar1, "开启自动监控", self.toggle_monitoring, bg="#256D4A", fg="#FFFFFF", bold=True
        )
        self.btn_monitor.pack(side="left", padx=(0, 6))

        self.cmb_interval = ttk.Combobox(
            bar1,
            textvariable=self.var_interval,
            values=["0.2s", "0.5s", "1.0s", "1.5s", "2.0s", "3.0s"],
            state="readonly",
            width=5,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_interval.pack(side="left", padx=(0, 8))
        self.cmb_interval.bind("<<ComboboxSelected>>", self._on_interval_changed)

        self.btn_snip = self._make_btn(
            bar1, "屏幕画框 (Ctrl+Alt+S)", self.start_screen_snip, bg="#2B5B84", fg="#FFFFFF", bold=True
        )
        self.btn_snip.pack(side="left", padx=(0, 4))

        self.btn_roi = self._make_btn(bar1, "图内框选", self.start_roi_selection, bg=COLORS["panel_alt"])
        self.btn_roi.pack(side="left", padx=(0, 4))

        self.btn_clear_roi = self._make_btn(
            bar1, "全窗口", self.clear_roi_selection, bg=COLORS["panel_alt"], fg=COLORS["muted"]
        )
        self.btn_clear_roi.pack(side="left", padx=(0, 8))

        tk.Checkbutton(
            bar1,
            text="窗口置顶",
            variable=self.var_topmost,
            command=self._toggle_topmost,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="right")

        # 分隔线
        tk.Frame(self.root, bg=COLORS["border"], height=1).pack(fill="x")

        # ---------- 顶部工具栏 2：视图切换、语言与设置 ----------
        bar2 = tk.Frame(self.root, bg=COLORS["panel"], pady=6, padx=10)
        bar2.pack(fill="x")

        tk.Label(
            bar2, text="视图：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")

        self.view_buttons: dict[str, tk.Button] = {}
        for key, label in [
            ("overlay", "原位译文图"),
            ("bilingual", "双语对照列表"),
            ("original", "原文截图"),
        ]:
            btn = self._make_btn(
                bar2,
                label,
                lambda k=key: self.switch_view(k),
                bg=COLORS["panel_alt"],
            )
            btn.pack(side="left", padx=2)
            self.view_buttons[key] = btn

        tk.Label(
            bar2, text="  译为：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=(8, 0))

        lang_labels = [v["label"] for v in SUPPORTED_LANGUAGES.values()]
        self.cmb_lang = ttk.Combobox(
            bar2,
            textvariable=self.var_lang,
            values=lang_labels,
            state="readonly",
            width=9,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_lang.pack(side="left", padx=4)
        self.cmb_lang.bind("<<ComboboxSelected>>", self._on_lang_changed)

        tk.Label(
            bar2, text=" 抓图：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left", padx=(6, 0))
        self.cmb_capture_mode = ttk.Combobox(
            bar2,
            textvariable=self.var_capture_mode,
            values=list(self._capture_mode_labels.values()),
            state="readonly",
            width=9,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_capture_mode.pack(side="left", padx=4)
        self.cmb_capture_mode.bind("<<ComboboxSelected>>", self._on_capture_mode_changed)

        tk.Checkbutton(
            bar2,
            text="合并段落",
            variable=self.var_merge,
            command=self._on_option_toggled,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(8, 4))

        tk.Checkbutton(
            bar2,
            text="跳过同语种",
            variable=self.var_skip_same,
            command=self._on_option_toggled,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=(0, 8))

        self._make_btn(bar2, "翻译/语音设置", self.open_settings, bg=COLORS["panel_alt"]).pack(side="right")
        self._make_btn(bar2, "复制全部译文", self.copy_all_translated, bg=COLORS["panel_alt"]).pack(
            side="right", padx=(0, 6)
        )
        self._make_btn(bar2, "适应窗口", self._reset_zoom_fit, bg=COLORS["panel_alt"], fg=COLORS["muted"]).pack(
            side="right", padx=(0, 6)
        )
        tk.Checkbutton(
            bar2,
            text="底部音频字幕",
            variable=self.var_show_audio_panel,
            command=self._toggle_audio_panel,
            bg=COLORS["panel"],
            fg=COLORS["fg"],
            selectcolor=COLORS["panel_alt"],
            activebackground=COLORS["panel"],
            activeforeground=COLORS["fg"],
            font=("Microsoft YaHei UI", 9),
        ).pack(side="right", padx=(0, 8))

        tk.Frame(self.root, bg=COLORS["border"], height=1).pack(fill="x")

        # ---------- 主内容上下分屏容器（上方截图翻译 + 底部音频输出双语字幕） ----------
        self.paned = tk.PanedWindow(
            self.root,
            orient="vertical",
            bg=COLORS["border"],
            sashwidth=5,
            sashrelief="flat",
            bd=0,
        )
        self.paned.pack(fill="both", expand=True)

        self.main_area = tk.Frame(self.paned, bg=COLORS["canvas_bg"])
        self.paned.add(self.main_area, minsize=260, stretch="always")

        # 视图 1 & 3：图像画布（原位译文图 / 原文截图）
        self.image_frame = tk.Frame(self.main_area, bg=COLORS["canvas_bg"])
        self.canvas = tk.Canvas(
            self.image_frame,
            bg=COLORS["canvas_bg"],
            highlightthickness=0,
            cursor="arrow",
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._redraw_canvas())
        self.canvas.bind("<ButtonPress-1>", self._on_canvas_mouse_down)
        self.canvas.bind("<B1-Motion>", self._on_canvas_mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_mouse_up)
        self.canvas.bind("<Control-MouseWheel>", self._on_canvas_wheel_zoom)

        # 点击译文块后的快捷详情栏
        self.inspector_bar = tk.Frame(self.image_frame, bg=COLORS["panel"], pady=5, padx=10)
        self.inspector_bar.pack(fill="x", side="bottom")
        self.lbl_inspector = tk.Label(
            self.inspector_bar,
            text="提示：点击图上任意译文块可查看对照并一键复制；按 Ctrl+滚轮 可缩放画面。",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            anchor="w",
            justify="left",
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_inspector.pack(side="left", fill="x", expand=True)
        self._make_btn(
            self.inspector_bar, "复制该段译文", self._copy_selected_translated, bg=COLORS["panel_alt"]
        ).pack(side="right", padx=(6, 0))
        self._make_btn(
            self.inspector_bar, "复制该段原文", self._copy_selected_source, bg=COLORS["panel_alt"], fg=COLORS["muted"]
        ).pack(side="right")

        # 视图 2：双语对照文本列表
        self.bilingual_frame = tk.Frame(self.main_area, bg=COLORS["bg"])
        bi_top = tk.Frame(self.bilingual_frame, bg=COLORS["panel"], pady=6, padx=10)
        bi_top.pack(fill="x")
        tk.Label(
            bi_top, text="筛选关键词：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        ent_search = tk.Entry(
            bi_top,
            textvariable=self.var_search,
            width=30,
            bg=COLORS["panel_alt"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            font=("Microsoft YaHei UI", 9),
        )
        ent_search.pack(side="left", padx=6, ipady=3)
        self.var_search.trace_add("write", lambda *_: self._refresh_bilingual_text())

        self._make_btn(bi_top, "复制双语对照", self.copy_all_bilingual, bg=COLORS["panel_alt"]).pack(side="right")

        text_wrap = tk.Frame(self.bilingual_frame, bg=COLORS["bg"])
        text_wrap.pack(fill="both", expand=True, padx=10, pady=8)
        self.txt_bilingual = tk.Text(
            text_wrap,
            bg=COLORS["card_bg"],
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            wrap="word",
            padx=14,
            pady=12,
            spacing1=3,
            spacing3=4,
            font=("Microsoft YaHei UI", 10),
        )
        scroll = ttk.Scrollbar(text_wrap, orient="vertical", command=self.txt_bilingual.yview)
        self.txt_bilingual.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.txt_bilingual.pack(side="left", fill="both", expand=True)

        self.txt_bilingual.tag_configure("idx", foreground=COLORS["accent"], font=("Consolas", 9, "bold"))
        self.txt_bilingual.tag_configure("src", foreground=COLORS["muted"], font=("Microsoft YaHei UI", 9))
        self.txt_bilingual.tag_configure("dst", foreground="#FFFFFF", font=("Microsoft YaHei UI", 11, "bold"))
        self.txt_bilingual.tag_configure("sep", foreground=COLORS["border"], font=("Consolas", 8))

        # ---------- 窗口底部：实时音频输出双语字幕对照面板 ----------
        self.audio_panel = tk.Frame(self.paned, bg=COLORS["bg"])
        audio_bar = tk.Frame(self.audio_panel, bg=COLORS["panel"], pady=5, padx=10)
        audio_bar.pack(fill="x")

        self.btn_audio_toggle = self._make_btn(
            audio_bar, "开启音频输出字幕", self.toggle_audio_capture, bg="#1F6F8B", fg="#FFFFFF", bold=True
        )
        self.btn_audio_toggle.pack(side="left", padx=(0, 8))

        tk.Label(
            audio_bar, text="输出设备：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        self.cmb_audio_device = ttk.Combobox(
            audio_bar,
            textvariable=self.var_audio_device,
            state="readonly",
            width=30,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_audio_device.pack(side="left", padx=(2, 4))
        self._make_btn(audio_bar, "刷新", self.refresh_audio_devices, bg=COLORS["panel_alt"]).pack(
            side="left", padx=(0, 8)
        )

        tk.Label(
            audio_bar, text="语音语种：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 9)
        ).pack(side="left")
        self.cmb_asr_lang = ttk.Combobox(
            audio_bar,
            textvariable=self.var_asr_lang,
            values=[v["label"] for v in ASR_SOURCE_LANGUAGES.values()],
            state="readonly",
            width=15,
            style="Dark.TCombobox",
            font=("Microsoft YaHei UI", 9),
        )
        self.cmb_asr_lang.pack(side="left", padx=(2, 10))
        self.cmb_asr_lang.bind("<<ComboboxSelected>>", self._on_asr_lang_changed)

        # 实时收音电平指示条
        tk.Label(
            audio_bar, text="音量：", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)
        ).pack(side="left")
        self.audio_meter = tk.Canvas(
            audio_bar, width=74, height=12, bg=COLORS["canvas_bg"], highlightthickness=1, highlightbackground=COLORS["border"]
        )
        self.audio_meter.pack(side="left", padx=(2, 8))
        self._meter_bar_id = self.audio_meter.create_rectangle(1, 1, 1, 11, fill=COLORS["success"], width=0)

        self._make_btn(audio_bar, "清空", self.clear_subtitles, bg=COLORS["panel_alt"], fg=COLORS["muted"]).pack(
            side="right"
        )
        self._make_btn(audio_bar, "复制双语字幕", self.copy_all_subtitles, bg=COLORS["panel_alt"]).pack(
            side="right", padx=(0, 6)
        )
        self._make_btn(audio_bar, "音频诊断", self.run_audio_diagnostics, bg="#3B4252").pack(
            side="right", padx=(0, 6)
        )

        self.lbl_audio_tip = tk.Label(
            audio_bar, text="待机", bg=COLORS["panel"], fg=COLORS["muted"], font=("Microsoft YaHei UI", 8)
        )
        self.lbl_audio_tip.pack(side="right", padx=(0, 10))

        sub_wrap = tk.Frame(self.audio_panel, bg=COLORS["bg"])
        sub_wrap.pack(fill="both", expand=True, padx=10, pady=(4, 6))
        self.txt_subtitle = tk.Text(
            sub_wrap,
            bg="#14161B",
            fg=COLORS["fg"],
            insertbackground=COLORS["fg"],
            relief="flat",
            wrap="word",
            padx=12,
            pady=8,
            spacing1=2,
            spacing3=3,
            height=8,
            font=("Microsoft YaHei UI", 10),
        )
        sub_scroll = ttk.Scrollbar(sub_wrap, orient="vertical", command=self.txt_subtitle.yview)
        self.txt_subtitle.configure(yscrollcommand=sub_scroll.set)
        sub_scroll.pack(side="right", fill="y")
        self.txt_subtitle.pack(side="left", fill="both", expand=True)

        self.txt_subtitle.tag_configure("ts", foreground="#6F78FF", font=("Consolas", 9, "bold"))
        self.txt_subtitle.tag_configure("src", foreground="#B8C0CC", font=("Microsoft YaHei UI", 10))
        self.txt_subtitle.tag_configure("dst", foreground="#FFFFFF", font=("Microsoft YaHei UI", 12, "bold"))
        self.txt_subtitle.tag_configure("meta", foreground="#5B6373", font=("Consolas", 8))
        self.txt_subtitle.tag_configure("sep", foreground="#282C36", font=("Consolas", 7))
        self.txt_subtitle.insert(
            "end",
            "点击上方“开启音频输出字幕”，即可实时捕获 Teams / 电脑扬声器声音，并在此处滚动显示双语字幕对照。\n",
            "src",
        )
        self.txt_subtitle.configure(state="disabled")

        if self.config.audio_panel_visible:
            self.paned.add(self.audio_panel, minsize=145, height=220, stretch="never")

        # ---------- 底部状态栏 ----------
        tk.Frame(self.root, bg=COLORS["border"], height=1).pack(fill="x")
        status_bar = tk.Frame(self.root, bg=COLORS["panel"], pady=5, padx=10)
        status_bar.pack(fill="x", side="bottom")

        self.lbl_ocr_status = tk.Label(
            status_bar,
            text="● 微信 OCR DLL 初始化中...",
            bg=COLORS["panel"],
            fg=COLORS["warning"],
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_ocr_status.pack(side="left")

        self.lbl_status = tk.Label(
            status_bar,
            text="准备就绪 | 按 Ctrl+Alt+T 或点击“立即截图翻译”",
            bg=COLORS["panel"],
            fg=COLORS["muted"],
            font=("Microsoft YaHei UI", 9),
        )
        self.lbl_status.pack(side="right")

        # 绑定窗口内快捷键 F5
        self.root.bind("<F5>", lambda _e: self.trigger_manual_capture())
        self.switch_view("overlay")

    def _make_btn(
        self,
        parent: tk.Widget,
        text: str,
        command: Callable[[], None],
        bg: str = COLORS["panel_alt"],
        fg: str = COLORS["fg"],
        bold: bool = False,
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=COLORS["accent_hover"],
            activeforeground="#FFFFFF",
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold" if bold else "normal"),
        )

    # ==================== 线程安全 UI 调度 ====================

    def _post_ui(self, fn: Callable[[], None]) -> None:
        if not self._closing:
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                fn()
        except queue.Empty:
            pass
        self.root.after(40, self._drain_ui_queue)

    # ==================== 初始化与窗口选择 ====================

    def _on_startup(self) -> None:
        self.refresh_windows()
        self.refresh_audio_devices()
        self._init_ocr_engine_async()

    def _init_ocr_engine_async(self) -> None:
        self.lbl_ocr_status.configure(text="● 正在启动微信 4.x 本地 OCR DLL...", fg=COLORS["warning"])

        def worker() -> None:
            try:
                if self.ocr_engine is not None:
                    self.ocr_engine.stop()
                eng = WeChatOCREngine(
                    weixin_exe=self.config.weixin_exe or None,
                    wechat_ver_dir=self.config.wechat_ver_dir or None,
                )
                eng.start(timeout=12.0)
                self.ocr_engine = eng
                mode_label = eng.mode_label
                self._post_ui(
                    lambda: self.lbl_ocr_status.configure(
                        text=f"● 微信 OCR DLL 已就绪（{mode_label}）", fg=COLORS["success"]
                    )
                )
            except Exception as exc:
                msg = str(exc)
                self._post_ui(
                    lambda: self.lbl_ocr_status.configure(
                        text=f"● 微信 OCR 启动失败：{msg[:48]}", fg=COLORS["danger"]
                    )
                )

        threading.Thread(target=worker, daemon=True).start()

    def refresh_windows(self) -> None:
        my_hwnds = {self.root.winfo_id()}
        try:
            u32 = ctypes.windll.user32
            parent_hwnd = u32.GetParent(self.root.winfo_id())
            if parent_hwnd:
                my_hwnds.add(parent_hwnd)
            root_hwnd = u32.GetAncestor(self.root.winfo_id(), 2)
            if root_hwnd:
                my_hwnds.add(root_hwnd)
        except Exception:
            pass

        self.windows = list_windows(exclude_hwnds=my_hwnds)
        labels = [w.display_label() for w in self.windows]
        self.cmb_window["values"] = labels

        if not self.windows:
            self.selected_hwnd = None
            self.var_window.set("（未检测到可见窗口，请打开 Teams 后点刷新）")
            return

        # 尽量保持之前选中的句柄，否则优先选第一个 Teams 窗口
        keep_idx = None
        if self.selected_hwnd is not None:
            for idx, w in enumerate(self.windows):
                if w.hwnd == self.selected_hwnd:
                    keep_idx = idx
                    break
        if keep_idx is None:
            keep_idx = 0

        self.cmb_window.current(keep_idx)
        self.selected_hwnd = self.windows[keep_idx].hwnd
        if self.windows[keep_idx].is_teams:
            self.lbl_status.configure(text=f"已自动锁定 Teams 窗口：{self.windows[keep_idx].title}")
        else:
            self.lbl_status.configure(text=f"当前目标窗口：{self.windows[keep_idx].title}（打开 Teams 后点刷新可自动匹配）")

    def _on_window_selected(self, _event: object = None) -> None:
        idx = self.cmb_window.current()
        if 0 <= idx < len(self.windows):
            self.selected_hwnd = self.windows[idx].hwnd
            self.roi_norm = None
            self.screen_region = None
            self.change_detector.reset()
            self._update_roi_button_text()
            self.lbl_status.configure(text=f"已切换目标窗口：{self.windows[idx].title}")

    # ==================== 视图与选项切换 ====================

    def switch_view(self, view_name: str) -> None:
        self.current_view.set(view_name)
        for key, btn in self.view_buttons.items():
            if key == view_name:
                btn.configure(bg=COLORS["accent"], fg="#FFFFFF")
            else:
                btn.configure(bg=COLORS["panel_alt"], fg=COLORS["fg"])

        self.image_frame.pack_forget()
        self.bilingual_frame.pack_forget()

        if view_name in ("overlay", "original"):
            self.image_frame.pack(fill="both", expand=True)
            self._redraw_canvas()
        else:
            self.bilingual_frame.pack(fill="both", expand=True)
            self._refresh_bilingual_text()

    def _toggle_topmost(self) -> None:
        self.root.attributes("-topmost", bool(self.var_topmost.get()))

    def _on_interval_changed(self, _event: object = None) -> None:
        try:
            val = float(self.var_interval.get().rstrip("s"))
            self.config.refresh_interval = max(0.2, val)
            self.config.save()
            if self.monitoring:
                self._cancel_monitor_timer()
                self._schedule_next_monitor_tick()
        except ValueError:
            pass

    def _on_lang_changed(self, _event: object = None) -> None:
        chosen_label = self.var_lang.get()
        for code, info in SUPPORTED_LANGUAGES.items():
            if info["label"] == chosen_label:
                self.config.target_lang = code
                self.config.save()
                self.change_detector.reset()
                if self.last_raw_image is not None:
                    self.trigger_manual_capture()
                break

    def _on_capture_mode_changed(self, _event: object = None) -> None:
        chosen = self.var_capture_mode.get()
        for code, label in self._capture_mode_labels.items():
            if label == chosen:
                self.config.capture_mode = code
                self.config.save()
                self.change_detector.reset()
                self.lbl_status.configure(text=f"抓图模式已切换为：{chosen}")
                if self.last_raw_image is not None:
                    self.trigger_manual_capture()
                break

    def _on_option_toggled(self) -> None:
        self.config.merge_paragraphs = bool(self.var_merge.get())
        self.config.skip_same_lang = bool(self.var_skip_same.get())
        self.config.save()
        self.change_detector.reset()

    def open_settings(self) -> None:
        def on_saved(new_cfg: TranslatorConfig) -> None:
            old_wx = (self.config.weixin_exe, self.config.wechat_ver_dir)
            self.config = new_cfg
            self.translator.config = new_cfg
            self.audio_translator.update_config(new_cfg)
            self.change_detector.reset()
            if (new_cfg.weixin_exe, new_cfg.wechat_ver_dir) != old_wx:
                self._init_ocr_engine_async()
            self.lbl_status.configure(text="设置已保存并生效。")

        SettingsDialog(self.root, self.config, self.translator, on_saved)

    # ==================== 实时音频输出双语字幕控制 ====================

    def _toggle_audio_panel(self) -> None:
        show = bool(self.var_show_audio_panel.get())
        self.config.audio_panel_visible = show
        self.config.save()
        panes = [str(p) for p in self.paned.panes()]
        if show and str(self.audio_panel) not in panes:
            self.paned.add(self.audio_panel, minsize=145, height=220, stretch="never")
        elif not show and str(self.audio_panel) in panes:
            self.paned.forget(self.audio_panel)
        self.root.after(50, self._redraw_canvas)

    def refresh_audio_devices(self) -> None:
        self.audio_devices = list_audio_output_devices()
        names = [d.name for d in self.audio_devices]
        self.cmb_audio_device["values"] = names
        if names:
            cur = self.var_audio_device.get()
            if cur in names:
                self.cmb_audio_device.current(names.index(cur))
            else:
                self.cmb_audio_device.current(0)

    def _on_asr_lang_changed(self, _event: object = None) -> None:
        chosen = self.var_asr_lang.get()
        for code, info in ASR_SOURCE_LANGUAGES.items():
            if info["label"] == chosen:
                self.config.asr_source_lang = code
                self.config.save()
                self.audio_translator.update_config(self.config)
                self.lbl_audio_tip.configure(text=f"源语种：{chosen}", fg=COLORS["muted"])
                break

    def toggle_audio_capture(self) -> None:
        if self.audio_translator.running:
            self.audio_translator.stop()
            self.btn_audio_toggle.configure(text="开启音频输出字幕", bg="#1F6F8B")
            self.lbl_audio_tip.configure(text="已停止监听", fg=COLORS["muted"])
            self._update_audio_meter(0.0)
            return

        if not self.audio_devices:
            self.refresh_audio_devices()
        idx = self.cmb_audio_device.current()
        if 0 <= idx < len(self.audio_devices):
            dev = self.audio_devices[idx]
            dev_id = dev.device_id
            is_loopback = dev.is_loopback
        else:
            dev_id = AUTO_ALL_OUTPUTS_ID
            is_loopback = True

        if not self.subtitle_items:
            self.txt_subtitle.configure(state="normal")
            self.txt_subtitle.delete("1.0", "end")
            self.txt_subtitle.configure(state="disabled")

        self.audio_translator.update_config(self.config)
        self.audio_translator.start(device_id=dev_id, is_loopback=is_loopback)
        self.btn_audio_toggle.configure(text="停止音频输出字幕", bg=COLORS["danger"])
        self.lbl_audio_tip.configure(text="正在启动音频监听...", fg=COLORS["warning"])

    def _update_audio_meter(self, rms: float) -> None:
        # 对人声 RMS 做视觉放大映射到 0~72px
        width = min(72, max(1, int(rms * 420)))
        color = COLORS["success"] if rms >= self.config.asr_vad_threshold else "#4B5563"
        self.audio_meter.coords(self._meter_bar_id, 1, 1, width, 11)
        self.audio_meter.itemconfigure(self._meter_bar_id, fill=color)

    def _on_audio_status(self, msg: str, is_error: bool) -> None:
        color = COLORS["danger"] if is_error else COLORS["success"]
        short_msg = msg if len(msg) <= 42 else msg[:39] + "..."
        self.lbl_audio_tip.configure(text=short_msg, fg=color)
        if is_error:
            self.lbl_status.configure(text=msg[:95])
            if not self.audio_translator.running:
                self.btn_audio_toggle.configure(text="开启音频输出字幕", bg="#1F6F8B")

    def _append_subtitle(self, item: SubtitleItem) -> None:
        self.subtitle_items.append(item)
        if len(self.subtitle_items) > 300:
            self.subtitle_items = self.subtitle_items[-300:]

        self.txt_subtitle.configure(state="normal")
        if len(self.subtitle_items) == 1:
            self.txt_subtitle.delete("1.0", "end")

        self.txt_subtitle.insert("end", f"[{item.timestamp}] ", "ts")
        self.txt_subtitle.insert("end", f"{item.source_text}\n", "src")
        if item.translated_text and item.translated_text.strip() != item.source_text.strip():
            self.txt_subtitle.insert("end", f"  {item.translated_text}\n", "dst")
        self.txt_subtitle.insert(
            "end",
            f"  ── {item.asr_provider} {item.asr_ms:.0f}ms | {item.trans_provider} {item.trans_ms:.0f}ms\n",
            "meta",
        )
        self.txt_subtitle.see("end")
        self.txt_subtitle.configure(state="disabled")
        self.lbl_audio_tip.configure(
            text=f"共 {len(self.subtitle_items)} 句 | {item.asr_ms:.0f}+{item.trans_ms:.0f}ms",
            fg=COLORS["success"],
        )

    def clear_subtitles(self) -> None:
        self.subtitle_items.clear()
        self.txt_subtitle.configure(state="normal")
        self.txt_subtitle.delete("1.0", "end")
        self.txt_subtitle.configure(state="disabled")
        self.lbl_audio_tip.configure(text="字幕已清空", fg=COLORS["muted"])

    def copy_all_subtitles(self) -> None:
        if not self.subtitle_items:
            self.lbl_status.configure(text="当前没有可复制的音频双语字幕。")
            return
        lines = []
        for it in self.subtitle_items:
            if it.translated_text.strip() != it.source_text.strip():
                lines.append(f"[{it.timestamp}] {it.source_text}\n{it.translated_text}")
            else:
                lines.append(f"[{it.timestamp}] {it.source_text}")
        self._set_clipboard("\n\n".join(lines), f"已复制全部 {len(self.subtitle_items)} 条音频双语字幕。")

    def run_audio_diagnostics(self) -> None:
        """在后台采样 1 秒并弹出 Citrix/远端音频诊断报告，帮助定位音频重定向模式。"""
        self.lbl_audio_tip.configure(text="正在采样 1 秒执行音频诊断...", fg=COLORS["warning"])

        def worker() -> None:
            try:
                report = diagnose_citrix_audio(sample_sec=1.0)
            except Exception as exc:
                report = f"诊断执行出错：{exc}"
            self._post_ui(lambda: self._show_diagnostics_report(report))

        threading.Thread(target=worker, daemon=True).start()

    def _show_diagnostics_report(self, report: str) -> None:
        self.lbl_audio_tip.configure(text="诊断完成", fg=COLORS["muted"])
        messagebox.showinfo("音频与 Citrix 重定向诊断报告", report, parent=self)

    # ==================== 区域框选（屏幕直接画框 + 图内框选） ====================

    def _update_roi_button_text(self) -> None:
        if self.screen_region is not None:
            l, t, r, b = self.screen_region
            self.btn_snip.configure(text=f"重画屏幕框 ({r-l}x{b-t})", bg="#0E7490", fg="#FFFFFF")
            self.btn_roi.configure(text="图内框选", bg=COLORS["panel_alt"], fg=COLORS["fg"])
            self.btn_clear_roi.configure(fg=COLORS["fg"])
        elif self.roi_norm is not None:
            self.btn_snip.configure(text="屏幕画框 (Ctrl+Alt+S)", bg="#2B5B84", fg="#FFFFFF")
            self.btn_roi.configure(text="重选图内框", bg="#2B5B84", fg="#FFFFFF")
            self.btn_clear_roi.configure(fg=COLORS["fg"])
        else:
            self.btn_snip.configure(text="屏幕画框 (Ctrl+Alt+S)", bg="#2B5B84", fg="#FFFFFF")
            self.btn_roi.configure(text="图内框选", bg=COLORS["panel_alt"], fg=COLORS["fg"])
            self.btn_clear_roi.configure(fg=COLORS["muted"])

    def start_screen_snip(self) -> None:
        """全屏跨多显示器直接画框（类微信截图，完美适配 Citrix 远程桌面内部窗口）。"""
        if self._active_snipper is not None:
            return
        self._cancel_monitor_timer()
        was_monitoring = self.monitoring
        self.selecting_roi = True

        # 先暂时隐藏本译文窗口，避免遮挡屏幕上的 Citrix / Teams 画面
        self.root.withdraw()
        self.root.update_idletasks()

        def _launch() -> None:
            def _on_selected(rect: Tuple[int, int, int, int]) -> None:
                self._active_snipper = None
                self.selecting_roi = False
                self.root.deiconify()
                self.root.lift()
                self.screen_region = rect
                self.roi_norm = None
                self.change_detector.reset()
                self._update_roi_button_text()
                self.switch_view("overlay")
                self.trigger_manual_capture()
                if was_monitoring and self.monitoring:
                    self._schedule_next_monitor_tick()

            def _on_cancel() -> None:
                self._active_snipper = None
                self.selecting_roi = False
                self.root.deiconify()
                self.lbl_status.configure(text="已取消屏幕画框。")
                if was_monitoring and self.monitoring:
                    self._schedule_next_monitor_tick()

            try:
                self._active_snipper = ScreenRegionSnipper(
                    self.root, on_selected=_on_selected, on_cancel=_on_cancel
                )
            except Exception as exc:
                self._active_snipper = None
                self.selecting_roi = False
                self.root.deiconify()
                messagebox.showerror("屏幕画框失败", str(exc), parent=self)
                if was_monitoring and self.monitoring:
                    self._schedule_next_monitor_tick()

        # 等待窗口退场后再冻结桌面画面
        self.root.after(140, _launch)

    def start_roi_selection(self) -> None:
        if self.selected_hwnd is None:
            self.refresh_windows()
        if self.selected_hwnd is None:
            messagebox.showwarning("提示", "请先打开 Microsoft Teams 窗口并点击“刷新”，或直接使用“屏幕画框”。", parent=self)
            return

        # 框选需要在完整窗口画布上进行：先暂停后台监控避免重绘冲掉画框
        self._cancel_monitor_timer()
        try:
            full_img = capture_window(
                self.selected_hwnd, roi_norm=None, capture_mode=self.config.capture_mode
            )
        except Exception as exc:
            messagebox.showerror("无法截获窗口", str(exc), parent=self)
            return

        self.screen_region = None
        self.roi_norm = None
        self.last_raw_image = full_img
        self.last_overlay_image = full_img
        self.last_regions = []
        self.selecting_roi = True
        self._zoom_mode = "fit"
        self.switch_view("original")
        self.canvas.configure(cursor="crosshair")
        self.lbl_inspector.configure(
            text="【图内框选模式】请在上方预览画面中按住鼠标左键拖拽画框（也可直接用顶部“屏幕画框”在桌面上画）...",
            fg=COLORS["warning"],
        )
        self._redraw_canvas()

    def clear_roi_selection(self) -> None:
        self.roi_norm = None
        self.screen_region = None
        self.selecting_roi = False
        self.canvas.configure(cursor="arrow")
        self.change_detector.reset()
        self._update_roi_button_text()
        self.lbl_status.configure(text="已恢复为全窗口截获。")
        if self.selected_hwnd is not None:
            self.trigger_manual_capture()
        if self.monitoring:
            self._schedule_next_monitor_tick()

    # ==================== 核心截获 -> 微信 OCR -> 翻译流水线 ====================

    def trigger_manual_capture(self) -> None:
        self._run_capture_pipeline(force=True)

    def _cancel_monitor_timer(self) -> None:
        if self._monitor_after_id is not None:
            try:
                self.root.after_cancel(self._monitor_after_id)
            except Exception:
                pass
            self._monitor_after_id = None

    def _schedule_next_monitor_tick(self) -> None:
        self._cancel_monitor_timer()
        if not self.monitoring or self._closing or self.selecting_roi:
            return
        delay_ms = max(200, int(round(self.config.refresh_interval * 1000)))
        self._monitor_after_id = self.root.after(delay_ms, self._on_monitor_tick)

    def _on_monitor_tick(self) -> None:
        self._monitor_after_id = None
        if not self.monitoring or self._closing or self.selecting_roi:
            return
        if self.busy:
            self._schedule_next_monitor_tick()
            return
        self._run_capture_pipeline(force=False)

    def toggle_monitoring(self) -> None:
        if self.monitoring:
            self.monitoring = False
            self._cancel_monitor_timer()
            self.btn_monitor.configure(text="开启自动监控", bg="#256D4A")
            self.lbl_status.configure(text="自动监控已暂停。")
        else:
            if self.screen_region is None and self.selected_hwnd is None:
                self.refresh_windows()
            if self.screen_region is None and self.selected_hwnd is None:
                messagebox.showwarning("提示", "请先选择目标窗口或点击“屏幕画框”框选要监控的区域。", parent=self)
                return
            self.monitoring = True
            self.change_detector.reset()
            self.btn_monitor.configure(text="停止自动监控", bg=COLORS["danger"])
            self.lbl_status.configure(
                text=f"已开启自动实时监控（每 {self.config.refresh_interval:.1f}s 检测画面变化）..."
            )
            self._on_monitor_tick()

    def _run_capture_pipeline(self, force: bool = True) -> None:
        if self.busy or self.selecting_roi:
            return
        if self.screen_region is None and self.selected_hwnd is None:
            if force:
                self.refresh_windows()
            if self.selected_hwnd is None:
                self.lbl_status.configure(text="未选中目标窗口，请先打开 Teams 刷新或点击“屏幕画框”。")
                return
        if self.ocr_engine is None:
            if force:
                self.lbl_status.configure(text="微信 OCR DLL 尚未就绪，请稍候...")
            if self.monitoring:
                self._schedule_next_monitor_tick()
            return

        hwnd = self.selected_hwnd
        roi = self.roi_norm
        screen_rect = self.screen_region
        cap_mode = self.config.capture_mode
        self.busy = True
        if force:
            self.lbl_status.configure(text="正在截获画面并调用微信本地 OCR DLL...")

        def worker() -> None:
            try:
                if screen_rect is not None:
                    img = capture_screen_rect(*screen_rect)
                else:
                    img = capture_window(hwnd, roi_norm=roi, capture_mode=cap_mode)  # type: ignore[arg-type]

                if not force and not self.change_detector.has_changed(img):
                    self._post_ui(lambda: self._finish_busy_nochange())
                    return
                if force:
                    # 手动触发也同步更新变化检测基准
                    self.change_detector.has_changed(img)

                ocr_res = self.ocr_engine.ocr_image(img)  # type: ignore[union-attr]
                blocks = merge_ocr_lines(
                    ocr_res.lines, merge_paragraphs=self.config.merge_paragraphs
                )
                blocks, cache_hits, trans_ms = self.translator.translate_blocks(blocks)
                overlay_img, regions = render_translated_overlay(
                    img, blocks, opacity=self.config.overlay_opacity
                )
                provider = self.translator.last_provider_used or "缓存命中"

                self._post_ui(
                    lambda: self._apply_pipeline_result(
                        img,
                        overlay_img,
                        blocks,
                        regions,
                        ocr_res.elapsed_ms,
                        trans_ms,
                        cache_hits,
                        provider,
                    )
                )
            except Exception as exc:
                err_msg = str(exc)
                self._post_ui(lambda: self._handle_pipeline_error(err_msg, force))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_busy_nochange(self) -> None:
        self.busy = False
        if self.monitoring:
            self._schedule_next_monitor_tick()

    def _handle_pipeline_error(self, err_msg: str, force: bool) -> None:
        self.busy = False
        self.lbl_status.configure(text=f"出错：{err_msg[:90]}")
        if force and ("不存在" in err_msg or "已关闭" in err_msg):
            self.refresh_windows()
        if self.monitoring:
            self._schedule_next_monitor_tick()

    def _apply_pipeline_result(
        self,
        raw_img: Image.Image,
        overlay_img: Image.Image,
        blocks: List[TextBlock],
        regions: List[RenderedRegion],
        ocr_ms: float,
        trans_ms: float,
        cache_hits: int,
        provider: str,
    ) -> None:
        self.busy = False
        if self.selecting_roi:
            # 正在画框选区时丢弃过期的后台识别帧，避免把选框冲掉
            return
        self.last_raw_image = raw_img
        self.last_overlay_image = overlay_img
        self.last_blocks = blocks
        self.last_regions = regions

        if self.screen_region is not None:
            roi_tag = "屏幕画框"
        elif self.roi_norm is not None:
            roi_tag = "图内选区"
        else:
            roi_tag = "全窗口"
        translated_cnt = sum(1 for b in blocks if not b.skipped)
        self.lbl_status.configure(
            text=(
                f"[{roi_tag}] {raw_img.width}x{raw_img.height} | "
                f"识别 {len(blocks)} 块 (翻译 {translated_cnt} 块, 缓存命中 {cache_hits}) | "
                f"微信OCR {ocr_ms:.0f}ms + {provider} {trans_ms:.0f}ms"
            )
        )
        if self.current_view.get() in ("overlay", "original"):
            self._redraw_canvas()
        else:
            self._refresh_bilingual_text()
        if self.monitoring:
            self._schedule_next_monitor_tick()

    # ==================== 画布渲染与交互 ====================

    def _active_canvas_image(self) -> Optional[Image.Image]:
        if self.current_view.get() == "original":
            return self.last_raw_image
        return self.last_overlay_image or self.last_raw_image

    def _reset_zoom_fit(self) -> None:
        self._zoom_mode = "fit"
        self._redraw_canvas()

    def _redraw_canvas(self) -> None:
        if self.selecting_roi and self._drag_start is not None:
            return
        self.canvas.delete("all")
        img = self._active_canvas_image()
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())

        if img is None:
            self.canvas.create_text(
                cw // 2,
                ch // 2 - 14,
                text="请选择 Microsoft Teams 窗口，点击“立即截图翻译”或按 Ctrl+Alt+T",
                fill=COLORS["muted"],
                font=("Microsoft YaHei UI", 12),
            )
            self.canvas.create_text(
                cw // 2,
                ch // 2 + 18,
                text="支持后台/遮挡截获 · 微信 4.x 本地离线 OCR DLL · 原位覆盖 & 双语列表双视图",
                fill="#6A7385",
                font=("Microsoft YaHei UI", 9),
            )
            return

        if self._zoom_mode == "fit":
            scale = min(cw / img.width, ch / img.height, 1.5)
            self._scale = max(0.15, scale)

        disp_w = max(1, int(round(img.width * self._scale)))
        disp_h = max(1, int(round(img.height * self._scale)))
        resized = img.resize((disp_w, disp_h), Image.Resampling.LANCZOS)
        self._photo_ref = ImageTk.PhotoImage(resized)

        ox = max(0, (cw - disp_w) // 2)
        oy = max(0, (ch - disp_h) // 2)
        self._img_offset = (ox, oy)
        self.canvas.create_image(ox, oy, anchor="nw", image=self._photo_ref)

        # 若有选中的译文块，在原位图上绘制浅紫色高亮框
        if self.selected_block is not None and self.current_view.get() == "overlay" and not self.selecting_roi:
            for reg in self.last_regions:
                if reg.block is self.selected_block:
                    x1, y1, x2, y2 = reg.rect
                    self.canvas.create_rectangle(
                        ox + x1 * self._scale,
                        oy + y1 * self._scale,
                        ox + x2 * self._scale,
                        oy + y2 * self._scale,
                        outline="#7C85FF",
                        width=2,
                    )
                    break

    def _on_canvas_wheel_zoom(self, event: tk.Event) -> None:
        if self._active_canvas_image() is None:
            return
        self._zoom_mode = "manual"
        factor = 1.12 if event.delta > 0 else 0.88
        self._scale = max(0.2, min(3.5, self._scale * factor))
        self._redraw_canvas()

    def _on_canvas_mouse_down(self, event: tk.Event) -> None:
        img = self._active_canvas_image()
        if img is None:
            return

        if self.selecting_roi:
            self._drag_start = (event.x, event.y)
            if self._roi_rect_id is not None:
                self.canvas.delete(self._roi_rect_id)
            self._roi_rect_id = self.canvas.create_rectangle(
                event.x,
                event.y,
                event.x,
                event.y,
                outline="#00D2FF",
                width=2,
                dash=(6, 4),
            )
            return

        # 非框选模式：检测是否点中了某个译文块
        if self.current_view.get() == "overlay" and self.last_regions:
            ox, oy = self._img_offset
            ix = (event.x - ox) / self._scale
            iy = (event.y - oy) / self._scale
            for reg in self.last_regions:
                x1, y1, x2, y2 = reg.rect
                if x1 <= ix <= x2 and y1 <= iy <= y2:
                    self.selected_block = reg.block
                    src_short = reg.block.text.replace("\n", " ")
                    dst_short = reg.block.translated.replace("\n", " ")
                    self.lbl_inspector.configure(
                        text=f"原文：{src_short[:65]}   |   译文：{dst_short[:80]}",
                        fg=COLORS["fg"],
                    )
                    self._redraw_canvas()
                    return

    def _on_canvas_mouse_drag(self, event: tk.Event) -> None:
        if self.selecting_roi and self._drag_start is not None and self._roi_rect_id is not None:
            x0, y0 = self._drag_start
            self.canvas.coords(self._roi_rect_id, x0, y0, event.x, event.y)

    def _on_canvas_mouse_up(self, event: tk.Event) -> None:
        if not self.selecting_roi or self._drag_start is None:
            return
        x0, y0 = self._drag_start
        x1, y1 = event.x, event.y
        self._drag_start = None
        if self._roi_rect_id is not None:
            self.canvas.delete(self._roi_rect_id)
            self._roi_rect_id = None

        self.selecting_roi = False
        self.canvas.configure(cursor="arrow")
        self.lbl_inspector.configure(
            text="提示：点击图上任意译文块可查看对照并一键复制；按 Ctrl+滚轮 可缩放画面。",
            fg=COLORS["muted"],
        )

        img = self.last_raw_image
        if img is None or abs(x1 - x0) < 15 or abs(y1 - y0) < 15:
            self.lbl_status.configure(text="选区过小，已取消框选。")
            self.switch_view("overlay")
            return

        ox, oy = self._img_offset
        disp_w = img.width * self._scale
        disp_h = img.height * self._scale
        rx1 = max(0.0, min(1.0, (min(x0, x1) - ox) / max(1.0, disp_w)))
        ry1 = max(0.0, min(1.0, (min(y0, y1) - oy) / max(1.0, disp_h)))
        rx2 = max(0.0, min(1.0, (max(x0, x1) - ox) / max(1.0, disp_w)))
        ry2 = max(0.0, min(1.0, (max(y0, y1) - oy) / max(1.0, disp_h)))

        if rx2 - rx1 < 0.03 or ry2 - ry1 < 0.03:
            self.lbl_status.configure(text="选区无效，请重新在画面范围内框选。")
            self.switch_view("overlay")
            return

        self.roi_norm = (rx1, ry1, rx2, ry2)
        self.change_detector.reset()
        self._update_roi_button_text()
        self.switch_view("overlay")
        self.trigger_manual_capture()
        if self.monitoring:
            self._schedule_next_monitor_tick()

    # ==================== 双语列表与剪贴板 ====================

    def _refresh_bilingual_text(self) -> None:
        keyword = self.var_search.get().strip().lower()
        self.txt_bilingual.configure(state="normal")
        self.txt_bilingual.delete("1.0", "end")

        if not self.last_blocks:
            self.txt_bilingual.insert("end", "暂无识别内容。请先点击“立即截图翻译”或开启自动监控。", "src")
            self.txt_bilingual.configure(state="disabled")
            return

        shown = 0
        for blk in self.last_blocks:
            if keyword and keyword not in blk.text.lower() and keyword not in blk.translated.lower():
                continue
            shown += 1
            badge = "[保留原文]" if blk.skipped else f"[{shown:02d}]"
            self.txt_bilingual.insert("end", f"{badge} ", "idx")
            self.txt_bilingual.insert("end", f"{blk.text}\n", "src")
            if not blk.skipped and blk.translated and blk.translated.strip() != blk.text.strip():
                self.txt_bilingual.insert("end", f"     {blk.translated}\n", "dst")
            self.txt_bilingual.insert("end", "─" * 76 + "\n", "sep")

        if shown == 0:
            self.txt_bilingual.insert("end", f"未找到包含“{keyword}”的记录。", "src")

        self.txt_bilingual.configure(state="disabled")

    def _set_clipboard(self, text: str, tip: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.lbl_status.configure(text=tip)

    def _copy_selected_translated(self) -> None:
        if self.selected_block is None:
            self.lbl_status.configure(text="请先在原位图上点击一个译文块。")
            return
        self._set_clipboard(self.selected_block.translated, "已复制选中段落译文到剪贴板。")

    def _copy_selected_source(self) -> None:
        if self.selected_block is None:
            self.lbl_status.configure(text="请先在原位图上点击一个译文块。")
            return
        self._set_clipboard(self.selected_block.text, "已复制选中段落原文到剪贴板。")

    def copy_all_translated(self) -> None:
        if not self.last_blocks:
            self.lbl_status.configure(text="当前没有可复制的译文。")
            return
        lines = [b.translated for b in self.last_blocks if b.translated.strip()]
        self._set_clipboard("\n".join(lines), f"已复制全部 {len(lines)} 段译文到剪贴板。")

    def copy_all_bilingual(self) -> None:
        if not self.last_blocks:
            self.lbl_status.configure(text="当前没有可复制的双语内容。")
            return
        parts = []
        for b in self.last_blocks:
            if b.skipped or b.translated.strip() == b.text.strip():
                parts.append(b.text)
            else:
                parts.append(f"{b.text}\n{b.translated}")
        self._set_clipboard("\n\n".join(parts), f"已复制全部 {len(parts)} 段双语对照到剪贴板。")

    # ==================== 退出清理 ====================

    def _on_close(self) -> None:
        self._closing = True
        self.monitoring = False
        self._cancel_monitor_timer()
        if self._active_snipper is not None:
            try:
                self._active_snipper._close_all()
            except Exception:
                pass
            self._active_snipper = None
        try:
            self.audio_translator.stop()
        except Exception:
            pass
        try:
            self.hotkey_listener.stop()
        except Exception:
            pass
        if self.ocr_engine is not None:
            try:
                self.ocr_engine.stop()
            except Exception:
                pass
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    TeamsWeChatTranslatorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
