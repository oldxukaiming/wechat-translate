# Teams 实时截图与音频翻译（微信 OCR DLL 绿色便携版）

将 **Microsoft Teams** 窗口画面与系统音频输出同步截获：
- **画面翻译**：通过内置绿色便携版 **微信 4.x 离线 OCR 动态库**（`ocr_runtime/`）识别文字与像素坐标，原位覆盖或双语列表呈现；
- **音频输出双语字幕**：通过纯 Python 原生 **Windows WASAPI Loopback** 实时捕获扬声器/耳机中播放的 Teams 会议声音，自动断句转写并在**窗口底部实时滚动显示双语字幕对照**。

## 绿色便携特性

- **无需打开、无需登录微信，也无需目标电脑安装微信**：本项目 `ocr_runtime/` 已打包全部最小独立运行库（`Weixin.exe` + `mmmojo_64.dll` + `wxocr.dll` + 离线 `.xnet` 模型，总计约 55 MB）。
- **整目录随拷随用**：将整个文件夹复制到另一台 64 位 Windows 电脑，安装一次依赖 `pip install -r requirements.txt` 后直接双击 `start.bat` 即可运行，配置 `config.json` 也保存在本目录内。

## 核心功能

1. **离线高精度本地 OCR（绿色便携）**
   - 默认优先加载本目录 `ocr_runtime/` 下的独立运行库，不依赖系统微信安装路径。
   - 常驻子进程，离线高速识别中/英/日/韩等混排文本及精准像素坐标。
2. **Microsoft Teams / Citrix 窗口智能截获与屏幕画框**
   - 自动优先锁定 `ms-teams.exe` / `Teams.exe` 或标题含 `Microsoft Teams` 的窗口，支持多显示器异构 DPI（`[屏1]`/`[屏2]`/`[跨屏]`）。
   - 支持 **`屏幕画框 (Ctrl+Alt+S)`**（类微信截图）：跨多显示器全屏直接拖拽画框选取 Citrix 远程桌面内部或任意区域的聊天/字幕区，支持 **`0.2s` 高频串行监控**（仅在画面变化时触发 OCR 与翻译）。
   - 支持后台抓图（`PrintWindow`）、跨屏直抓与 `图内框选` 随时切换。
3. **双视图一键切换**
   - **原位译文图**（类似微信截图翻译）：自动采样 Teams 深色/浅色聊天气泡背景色，把译文精准排版覆盖到原文位置，点击任意译文块即可查看对照并复制。
   - **双语对照列表**：按段落列出原文与译文，支持关键词搜索与一键复制全部译文/双语对照。
   - **原文截图**：随时切回原始画面核对。
4. **实时音频输出双语字幕（窗口底部对照栏 · 适配 Citrix 远端）**
   - 原生 Windows WASAPI 全通道自动拾音 + **内核级进程环回（`Process Loopback`）**：可绕过 Citrix/RDP 虚拟声卡设备级 Loopback 限制，直接按进程截取音频，并内置一键 **`音频诊断`** 弹窗实时检测 Citrix 音频重定向与 HDX 卸载状态。
   - 内置能量 VAD 智能断句与实时音量电平条，说话停顿即自动转写并经翻译引擎在窗口底部双语对照上屏（支持拖动上下分隔条调高、折叠/展开、一键复制双语会议纪要）。
   - 支持 3 种语音识别引擎一键切换：**免费在线识别（默认免 Key 开箱即用）**、**本地离线 Faster-Whisper**、**OpenAI 兼容语音 API**（内置 Groq Whisper / 硅基流动 SenseVoice / OpenAI Whisper 预设）。
5. **多翻译引擎 + 缓存**
   - **默认免 Key 免费在线翻译**：开箱即用（默认 **Bing 免费翻译**，国内直连稳定、支持中英混排自动纠偏，失败时自动兜底 Google / MyMemory）。
   - **OpenAI 兼容 API**：在“翻译设置”中支持一键填入 DeepSeek、OpenAI、通义千问、本地 Ollama 等预设配置。
   - 内置 5000 条 LRU 本地缓存，聊天滚动时已有消息毫秒命中。
5. **全局热键**
   - 焦点在 Teams 窗口时，直接按 `Ctrl+Alt+T` 即可触发一次截获并更新译文窗口（译文窗口内也可按 `F5` 刷新）。

## 启动方式

双击 [start.bat](start.bat) 或在终端执行：

```powershell
python app.py
```

首次在新电脑上运行前，请先安装 Python 依赖（64 位 Python 3.10+）：

```powershell
pip install -r requirements.txt
```

## 目录结构

- `ocr_runtime/`：绿色便携独立 OCR 运行库（`Weixin.exe`、`mmmojo_64.dll`、`wxocr.dll` 及 `.xnet` 离线模型，约 55 MB）
- `app.py`：独立译文窗口主界面（上方截图翻译 + 底部音频输出双语字幕面板）、全局热键与自动监控调度
- `audio_subtitle.py`：原生 Windows WASAPI Loopback 音频输出捕获、VAD 智能断句与多引擎 ASR 识别
- `wechat_ocr_engine.py`：绿色便携优先的微信 OCR DLL 封装与 Protobuf 协议层
- `window_capture.py`：高 DPI 感知窗口枚举、后台抓图、ROI 裁剪与帧变化检测
- `translator.py`：智能段落合并、噪声与同语种过滤、多翻译引擎与缓存
- `overlay_renderer.py`：原位背景采样与自适应字号折行渲染器
- `requirements.txt`：Python 运行依赖列表
- `start.bat`：一键启动脚本
- `config.json`：运行设置持久化文件（修改设置后自动保存在同目录）
