"""多引擎翻译模块（默认免 Key 免费在线翻译 + OpenAI 兼容 API）与智能段落合并。

特性：
1. 默认免 Key 免费在线翻译：内置 Microsoft Edge 免费翻译（国内直连稳定、支持原生批量）与 Google 翻译自动故障切换；
2. 支持切换 OpenAI 兼容 API（DeepSeek / OpenAI / 通义千问 / 本地 Ollama 等），单次批量翻译整屏段落；
3. 智能 OCR 段落合并（避免多行聊天内容断句翻译）与噪声过滤（自动跳过纯时间戳、纯数字及已是目标语言的文本）；
4. 内置 LRU 翻译缓存，聊天滚动时已翻译内容毫秒级命中；
5. 自动读写本地 config.json 持久化设置。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from wechat_ocr_engine import OCRLine, get_app_dir

CONFIG_PATH = get_app_dir() / "config.json"

SUPPORTED_LANGUAGES: Dict[str, Dict[str, str]] = {
    "zh-CN": {"label": "简体中文", "bing": "zh-Hans", "google": "zh-CN", "llm": "Simplified Chinese"},
    "zh-TW": {"label": "繁體中文", "bing": "zh-Hant", "google": "zh-TW", "llm": "Traditional Chinese"},
    "en": {"label": "English", "bing": "en", "google": "en", "llm": "English"},
    "ja": {"label": "日本語", "bing": "ja", "google": "ja", "llm": "Japanese"},
    "ko": {"label": "한국어", "bing": "ko", "google": "ko", "llm": "Korean"},
}


@dataclass
class TranslatorConfig:
    """翻译与界面持久化配置。"""

    engine: str = "free"  # "free" 或 "openai"
    free_provider: str = "bing"  # "bing" / "auto" (Bing优先->Google) / "google" / "mymemory"
    target_lang: str = "zh-CN"
    merge_paragraphs: bool = True
    skip_same_lang: bool = True
    overlay_opacity: float = 0.95
    refresh_interval: float = 1.5
    capture_mode: str = "auto"  # "auto" / "screen" / "printwindow"
    hotkey: str = "Ctrl+Alt+T"
    # OpenAI 兼容 API 配置
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    # 可选自定义微信路径（留空自动探测）
    weixin_exe: str = ""
    wechat_ver_dir: str = ""
    # 音频输出实时双语字幕设置
    asr_engine: str = "free"  # "free" / "whisper_local" / "openai_api"
    asr_source_lang: str = "en-US"
    asr_whisper_model: str = "base"
    asr_api_base_url: str = ""
    asr_api_key: str = ""
    asr_api_model: str = "whisper-1"
    asr_vad_threshold: float = 0.010
    audio_panel_visible: bool = True

    def save(self, path: Path = CONFIG_PATH) -> None:
        data = self.__dict__.copy()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "TranslatorConfig":
        cfg = cls()
        if path.is_file():
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                for key, value in raw.items():
                    if hasattr(cfg, key):
                        setattr(cfg, key, value)
            except Exception:
                pass
        return cfg


@dataclass
class TextBlock:
    """合并后的语义文本块（用于翻译和原位覆盖渲染）。"""

    text: str
    left: float
    top: float
    right: float
    bottom: float
    translated: str = ""
    skipped: bool = False
    from_cache: bool = False
    lines: List[OCRLine] = field(default_factory=list)

    @property
    def width(self) -> float:
        return max(1.0, self.right - self.left)

    @property
    def height(self) -> float:
        return max(1.0, self.bottom - self.top)


# ==================== 文本合并与过滤 ====================

_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_RE_JP_KANA = re.compile(r"[\u3040-\u30ff]")
_RE_KO_HANGUL = re.compile(r"[\uac00-\ud7af]")
_RE_NOISE_ONLY = re.compile(
    r"^[\s\d\W_:./\-+()%$@#!?\[\]{}<>|\\~`'\"]+$"
)
_RE_TIMESTAMP = re.compile(
    r"^(\d{1,2}:\d{2}(\s?[APap][Mm])?|\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2})$"
)


def should_skip_translation(text: str, target_lang: str, skip_same_lang: bool = True) -> bool:
    """过滤纯符号/纯数字/时间戳以及已经是目标语言的短文本，避免无意义翻译。"""
    s = text.strip()
    if not s or len(s) <= 1:
        return True
    if _RE_TIMESTAMP.match(s) or _RE_NOISE_ONLY.match(s):
        return True
    if not skip_same_lang:
        return False

    cjk_count = len(_RE_CJK.findall(s))
    latin_words = _RE_LATIN_WORD.findall(s)
    kana_count = len(_RE_JP_KANA.findall(s))
    hangul_count = len(_RE_KO_HANGUL.findall(s))
    non_space = max(1, len(re.sub(r"\s+", "", s)))

    if target_lang in ("zh-CN", "zh-TW"):
        # 如果已主要是中文，且没有成句英文（允许极少数专业缩写如 API/Teams），则跳过
        if cjk_count >= 2 and kana_count == 0 and hangul_count == 0:
            latin_chars = sum(len(w) for w in latin_words)
            if cjk_count / non_space >= 0.45 and latin_chars <= max(6, cjk_count):
                return True
    elif target_lang == "en":
        if cjk_count == 0 and kana_count == 0 and hangul_count == 0 and len(latin_words) >= 1:
            return True
    return False


def _join_lines_text(lines: List[OCRLine]) -> str:
    """按中英文习惯拼接合并后的多行文本。"""
    parts: List[str] = []
    for line in lines:
        t = line.text.strip()
        if not t:
            continue
        if not parts:
            parts.append(t)
        else:
            prev = parts[-1]
            # 上一行末尾或本行开头是 CJK 时直接无缝拼接，否则补空格
            if _RE_CJK.search(prev[-1]) or _RE_CJK.search(t[0]):
                parts.append(t)
            elif prev.endswith("-"):
                parts[-1] = prev[:-1] + t
            else:
                parts.append(" " + t)
    return "".join(parts)


def merge_ocr_lines(lines: List[OCRLine], merge_paragraphs: bool = True) -> List[TextBlock]:
    """将微信 OCR 返回的行结果智能聚合成语义块，避免同一段聊天被拆碎。"""
    if not lines:
        return []

    if not merge_paragraphs:
        return [
            TextBlock(
                text=ln.text.strip(),
                left=ln.left,
                top=ln.top,
                right=ln.right,
                bottom=ln.bottom,
                lines=[ln],
            )
            for ln in lines
            if ln.text.strip()
        ]

    # 按 y 坐标为主排序
    sorted_lines = sorted(lines, key=lambda item: (item.top, item.left))
    groups: List[List[OCRLine]] = []

    for ln in sorted_lines:
        if not ln.text.strip():
            continue
        best_group: Optional[List[OCRLine]] = None
        best_gap = 1e9

        for grp in groups:
            last = grp[-1]
            # 行高相似性检查
            h_min = min(last.height, ln.height)
            h_max = max(last.height, ln.height)
            if h_max / max(1.0, h_min) > 1.55:
                continue

            # 垂直间距检查（同一段落换行间距通常在 0 ~ 0.52 倍行高之间）
            v_gap = ln.top - last.bottom
            if v_gap < -h_min * 0.35 or v_gap > h_max * 0.52:
                continue

            # 若微信 OCR 给出了不同的段落标识且垂直存在明显空隙，则保持分段
            if (
                last.paragraph_id != ln.paragraph_id
                and v_gap > h_max * 0.25
            ):
                continue

            # 水平对齐或重叠检查（防止左右不同栏位被错拼）
            grp_left = min(x.left for x in grp)
            grp_right = max(x.right for x in grp)
            overlap_x = min(grp_right, ln.right) - max(grp_left, ln.left)
            min_w = min(grp_right - grp_left, ln.width)
            left_aligned = abs(ln.left - grp_left) <= max(28.0, h_max * 2.2)

            if not left_aligned and overlap_x < min_w * 0.35:
                continue
            # 防止极宽标题与窄侧栏误合，或单行过短的右侧时间戳合并
            if ln.left > grp_right - 4.0 or ln.right < grp_left + 4.0:
                continue

            if abs(v_gap) < best_gap:
                best_gap = abs(v_gap)
                best_group = grp

        if best_group is not None:
            best_group.append(ln)
        else:
            groups.append([ln])

    blocks: List[TextBlock] = []
    for grp in groups:
        grp.sort(key=lambda item: (item.top, item.left))
        blocks.append(
            TextBlock(
                text=_join_lines_text(grp),
                left=min(x.left for x in grp),
                top=min(x.top for x in grp),
                right=max(x.right for x in grp),
                bottom=max(x.bottom for x in grp),
                lines=grp,
            )
        )

    blocks.sort(key=lambda b: (round(b.top / 20.0), b.left))
    return blocks


# ==================== 翻译客户端实现 ====================


class _BingFreeTranslator:
    """Bing 免费翻译接口（cn.bing.com 直连，支持自动刷新 token、分块批量与中英混排纠偏）。"""

    HOSTS = ("https://cn.bing.com", "https://www.bing.com")
    SEP = "\n<<<SEP_9182>>>\n"
    MAX_CHUNK_CHARS = 900  # Bing 网页翻译单次上限约 1000 字符

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        self._lock = threading.Lock()
        self._base_url: str = ""
        self._ig: str = ""
        self._key: str = ""
        self._token: str = ""
        self._iid: str = "translator.5023"
        self._req_seq: int = 0
        self._expire_at: float = 0.0

    def _ensure_credentials(self, force: bool = False, timeout: float = 10.0) -> Tuple[str, str, str, str, str]:
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._expire_at:
                self._req_seq += 1
                return self._base_url, self._ig, self._key, self._token, f"{self._iid}.{self._req_seq}"

            last_err: Optional[Exception] = None
            for host in self.HOSTS:
                try:
                    resp = self._session.get(f"{host}/translator", timeout=timeout)
                    resp.raise_for_status()
                    html = resp.text
                    m_ig = re.search(r'IG:"([0-9A-Fa-f]+)"', html)
                    m_ap = re.search(
                        r'params_AbusePreventionHelper\s*=\s*\[(\d+),\s*"([^"]+)",\s*(\d+)\]',
                        html,
                    )
                    if not m_ig or not m_ap:
                        raise RuntimeError("未能从 Bing 翻译页解析鉴权参数。")
                    m_iid = re.search(r'data-iid="(translator\.\d+)"', html)

                    base = resp.url.split("/translator")[0].rstrip("/")
                    self._base_url = base
                    self._ig = m_ig.group(1)
                    self._key = m_ap.group(1)
                    self._token = m_ap.group(2)
                    exp_sec = max(120.0, int(m_ap.group(3)) / 1000.0 - 60.0)
                    self._expire_at = time.time() + min(exp_sec, 1800.0)
                    self._iid = m_iid.group(1) if m_iid else "translator.5023"
                    self._req_seq = 1
                    return self._base_url, self._ig, self._key, self._token, f"{self._iid}.{self._req_seq}"
                except Exception as exc:
                    last_err = exc
                    continue
            raise RuntimeError(f"获取 Bing 翻译凭证失败：{last_err}")

    def _request_one(
        self, text: str, from_lang: str, bing_to: str, timeout: float = 12.0, retry: bool = True
    ) -> str:
        base, ig, key, token, iid = self._ensure_credentials(force=False, timeout=timeout)
        resp = self._session.post(
            f"{base}/ttranslatev3",
            params={"isVertical": "1", "IG": ig, "IID": iid},
            data={
                "fromLang": from_lang,
                "text": text,
                "to": bing_to,
                "token": token,
                "key": key,
                "tryFetchingGenderDebiasedTranslations": "true",
            },
            headers={"Referer": f"{base}/translator", "Origin": base},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()

        # 若返回错误对象（如 205 Token 过期），强制刷新凭证后重试一次
        if isinstance(data, dict) and data.get("statusCode"):
            if retry:
                self._ensure_credentials(force=True, timeout=timeout)
                return self._request_one(text, from_lang, bing_to, timeout=timeout, retry=False)
            raise RuntimeError(f"Bing 翻译返回错误：{data}")

        if isinstance(data, list) and data:
            trans = data[0].get("translations", [])
            if trans and trans[0].get("text") is not None:
                return str(trans[0]["text"])
        return text

    def _translate_one(self, text: str, bing_to: str, timeout: float = 12.0) -> str:
        res = self._request_one(text, "auto-detect", bing_to, timeout=timeout)
        if (
            bing_to in ("zh-Hans", "zh-Hant")
            and res.strip() == text.strip()
            and len(_RE_LATIN_WORD.findall(text)) >= 2
        ):
            res = self._request_one(text, "en", bing_to, timeout=timeout)
        return res

    def _translate_chunk(self, items: List[str], bing_to: str, timeout: float = 12.0) -> List[str]:
        if len(items) == 1:
            return [self._translate_one(items[0], bing_to, timeout=timeout)]

        joined = self.SEP.join(items)
        merged = self._request_one(joined, "auto-detect", bing_to, timeout=timeout)
        parts = [p.strip() for p in re.split(r"\s*<<<\s*SEP_9182\s*>>>\s*", merged)]
        if len(parts) == len(items):
            fixed: List[str] = []
            for src, dst in zip(items, parts):
                if (
                    bing_to in ("zh-Hans", "zh-Hant")
                    and dst.strip() == src.strip()
                    and len(_RE_LATIN_WORD.findall(src)) >= 2
                ):
                    fixed.append(self._request_one(src, "en", bing_to, timeout=timeout))
                else:
                    fixed.append(dst)
            return fixed
        return [self._translate_one(t, bing_to, timeout=timeout) for t in items]

    def translate_batch(self, texts: List[str], target_lang: str, timeout: float = 12.0) -> List[str]:
        if not texts:
            return []
        bing_to = SUPPORTED_LANGUAGES.get(target_lang, {}).get("bing", "zh-Hans")
        results: List[str] = []
        chunk: List[str] = []
        chunk_len = 0
        sep_len = len(self.SEP)

        for t in texts:
            add_len = len(t) + (sep_len if chunk else 0)
            if chunk and chunk_len + add_len > self.MAX_CHUNK_CHARS:
                results.extend(self._translate_chunk(chunk, bing_to, timeout=timeout))
                chunk = []
                chunk_len = 0
            chunk.append(t)
            chunk_len += len(t) + (sep_len if len(chunk) > 1 else 0)
        if chunk:
            results.extend(self._translate_chunk(chunk, bing_to, timeout=timeout))
        return results


class _MyMemoryFreeTranslator:
    """MyMemory 免密钥公共翻译接口（作为 Google 线路不可用时的兜底）。"""

    URL = "https://api.mymemory.translated.net/get"

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "WeChatTeamsTranslator/1.0"})

    def _translate_one(self, text: str, target_lang: str, timeout: float = 10.0) -> str:
        # MyMemory 不支持 auto，根据文本特征推测源语言
        if _RE_JP_KANA.search(text):
            src = "ja"
        elif _RE_KO_HANGUL.search(text):
            src = "ko"
        elif len(_RE_CJK.findall(text)) > len(_RE_LATIN_WORD.findall(text)) * 2:
            src = "zh-CN"
        else:
            src = "en"
        dst = SUPPORTED_LANGUAGES.get(target_lang, {}).get("google", target_lang)
        if src == dst:
            return text
        resp = self._session.get(
            self.URL,
            params={"q": text[:480], "langpair": f"{src}|{dst}"},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        translated = data.get("responseData", {}).get("translatedText")
        return str(translated).strip() if translated else text

    def translate_batch(self, texts: List[str], target_lang: str, timeout: float = 12.0) -> List[str]:
        return [self._translate_one(t, target_lang, timeout=timeout) for t in texts]


class _GoogleFreeTranslator:
    """Google Translate 免密钥 Web 接口（速度快、支持批量打包与中英混排自动纠偏）。"""

    URL = "https://translate.googleapis.com/translate_a/single"
    SEP = "\n<<<SEP_9182>>>\n"

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/130.0.0.0 Safari/537.36"
                )
            }
        )

    def _request_one(self, text: str, src_lang: str, google_lang: str, timeout: float = 10.0) -> str:
        resp = self._session.get(
            self.URL,
            params={
                "client": "gtx",
                "sl": src_lang,
                "tl": google_lang,
                "dt": "t",
                "q": text,
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data or not isinstance(data[0], list):
            return text
        return "".join(seg[0] for seg in data[0] if seg and seg[0])

    def _translate_one(self, text: str, google_lang: str, timeout: float = 10.0) -> str:
        res = self._request_one(text, "auto", google_lang, timeout)
        # 若目标是中文且原文含较多英文词，但 sl=auto 误判为中文导致原样返回，则强制以 en 重试
        if (
            google_lang in ("zh-CN", "zh-TW")
            and res.strip() == text.strip()
            and len(_RE_LATIN_WORD.findall(text)) >= 2
        ):
            res = self._request_one(text, "en", google_lang, timeout)
        return res

    def translate_batch(self, texts: List[str], target_lang: str, timeout: float = 12.0) -> List[str]:
        if not texts:
            return []
        google_lang = SUPPORTED_LANGUAGES.get(target_lang, {}).get("google", "zh-CN")
        if len(texts) == 1:
            return [self._translate_one(texts[0], google_lang, timeout)]

        # 优先合并打包请求，减少网络往返耗时
        joined = self.SEP.join(texts)
        if len(joined) <= 3500:
            merged = self._request_one(joined, "auto", google_lang, timeout)
            parts = [p.strip() for p in re.split(r"\s*<<<\s*SEP_9182\s*>>>\s*", merged)]
            if len(parts) == len(texts):
                # 对中英混排未被翻译的单条自动纠偏
                fixed: List[str] = []
                for src, dst in zip(texts, parts):
                    if (
                        google_lang in ("zh-CN", "zh-TW")
                        and dst.strip() == src.strip()
                        and len(_RE_LATIN_WORD.findall(src)) >= 2
                    ):
                        fixed.append(self._request_one(src, "en", google_lang, timeout))
                    else:
                        fixed.append(dst)
                return fixed

        return [self._translate_one(t, google_lang, timeout) for t in texts]


class _OpenAICompatTranslator:
    """OpenAI 兼容 Chat Completions API 批量翻译器（支持 DeepSeek / GPT / Ollama 等）。"""

    def translate_batch(
        self,
        texts: List[str],
        target_lang: str,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 30.0,
    ) -> List[str]:
        if not texts:
            return []
        lang_name = SUPPORTED_LANGUAGES.get(target_lang, {}).get("llm", target_lang)
        endpoint = base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = endpoint + "/chat/completions"

        headers = {"Content-Type": "application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        system_prompt = (
            f"You are a professional real-time translator for Microsoft Teams chats and meetings. "
            f"Translate each string in the input JSON array into natural, accurate {lang_name}. "
            f"Return ONLY a valid JSON array of strings with the EXACT same length and order as the input. "
            f"Do not wrap in markdown code fences or add explanations. Preserve names, code identifiers, and URLs."
        )
        user_payload = json.dumps(texts, ensure_ascii=False)

        resp = requests.post(
            endpoint,
            headers=headers,
            json={
                "model": model.strip() or "gpt-4o-mini",
                "temperature": 0.1,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_payload},
                ],
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"].strip()

        # 去掉可能附带的 ```json ... ``` 包裹
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*", "", content)
            content = re.sub(r"\s*```$", "", content)

        parsed = json.loads(content)
        if isinstance(parsed, list) and len(parsed) == len(texts):
            return [str(x) for x in parsed]
        raise ValueError(f"大模型返回条数不匹配（期望 {len(texts)}，实际 {type(parsed).__name__}）。")


# ==================== 统一翻译管理器 ====================


class TranslatorManager:
    """管理多翻译引擎、故障兜底及 LRU 本地缓存。"""

    def __init__(self, config: Optional[TranslatorConfig] = None, max_cache: int = 5000) -> None:
        self.config = config or TranslatorConfig.load()
        self._bing = _BingFreeTranslator()
        self._google = _GoogleFreeTranslator()
        self._mymemory = _MyMemoryFreeTranslator()
        self._openai = _OpenAICompatTranslator()
        self._cache: "OrderedDict[Tuple[str, str, str], str]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._max_cache = max_cache
        self.last_provider_used: str = ""

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _cache_key(self, text: str) -> Tuple[str, str, str]:
        eng = (
            f"openai:{self.config.openai_model}"
            if self.config.engine == "openai"
            else f"free:{self.config.free_provider}"
        )
        return (eng, self.config.target_lang, text)

    def _get_cached(self, text: str) -> Optional[str]:
        key = self._cache_key(text)
        with self._cache_lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
            return val

    def _put_cached(self, text: str, translated: str) -> None:
        key = self._cache_key(text)
        with self._cache_lock:
            self._cache[key] = translated
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)

    def translate_texts(self, texts: List[str]) -> Tuple[List[str], int]:
        """批量翻译文本列表，返回 (译文列表, 缓存命中数)。"""
        if not texts:
            return [], 0

        output: List[Optional[str]] = [None] * len(texts)
        to_query_indices: List[int] = []
        to_query_texts: List[str] = []
        cache_hits = 0

        for idx, text in enumerate(texts):
            cached = self._get_cached(text)
            if cached is not None:
                output[idx] = cached
                cache_hits += 1
            else:
                to_query_indices.append(idx)
                to_query_texts.append(text)

        if to_query_texts:
            translated_batch = self._call_backend(to_query_texts)
            for idx, src, dst in zip(to_query_indices, to_query_texts, translated_batch):
                output[idx] = dst
                self._put_cached(src, dst)

        return [x if x is not None else texts[i] for i, x in enumerate(output)], cache_hits

    def _call_backend(self, texts: List[str]) -> List[str]:
        target = self.config.target_lang
        if self.config.engine == "openai":
            self.last_provider_used = f"API ({self.config.openai_model})"
            return self._openai.translate_batch(
                texts,
                target_lang=target,
                base_url=self.config.openai_base_url,
                api_key=self.config.openai_api_key,
                model=self.config.openai_model,
            )

        # 免费在线翻译模式：默认 Bing，并支持自动兜底或切换 Google / MyMemory
        provider = self.config.free_provider
        errors: List[str] = []
        if provider == "google":
            order = [("google", self._google), ("bing", self._bing), ("mymemory", self._mymemory)]
        elif provider == "mymemory":
            order = [("mymemory", self._mymemory), ("bing", self._bing), ("google", self._google)]
        else:
            # "bing" 与 "auto" 均优先使用 Bing
            order = [("bing", self._bing), ("google", self._google), ("mymemory", self._mymemory)]

        labels = {
            "bing": "免费在线(Bing)",
            "google": "免费在线(Google)",
            "mymemory": "免费在线(MyMemory)",
        }
        for name, client in order:
            try:
                res = client.translate_batch(texts, target_lang=target)
                self.last_provider_used = labels[name]
                return res
            except Exception as exc:
                errors.append(f"{name}: {exc}")
                continue
        raise RuntimeError("免费翻译线路均不可用：" + " | ".join(errors))

    def translate_blocks(self, blocks: List[TextBlock]) -> Tuple[List[TextBlock], int, float]:
        """对合并后的 OCR 文本块执行过滤、批量翻译与回填。"""
        t0 = time.perf_counter()
        active_indices: List[int] = []
        active_texts: List[str] = []

        for idx, blk in enumerate(blocks):
            if should_skip_translation(
                blk.text,
                self.config.target_lang,
                skip_same_lang=self.config.skip_same_lang,
            ):
                blk.skipped = True
                blk.translated = blk.text
            else:
                blk.skipped = False
                active_indices.append(idx)
                active_texts.append(blk.text)

        cache_hits = 0
        if active_texts:
            translated_list, cache_hits = self.translate_texts(active_texts)
            for idx, dst in zip(active_indices, translated_list):
                blocks[idx].translated = dst

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return blocks, cache_hits, elapsed_ms
