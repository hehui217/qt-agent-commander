"""全局配置：应用白名单、参数边界、危险名单、可插拔服务配置。

纯 Python，无 Qt 依赖；UI 层通过 QSettings 持久化，核心层只读写 JSON。
服务端点默认值与 E:\AI-Assistant 真实链路保持一致（llama-server 18089 /
Ollama 11434 / whisper.cpp / MiMo TTS）。
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from typing import Dict, Optional, Tuple

# ---------------------------------------------------------------- 应用白名单
# 别名/标签 -> 候选启动路径（依次尝试，命中即启动）
APP_WHITELIST: Dict[str, dict] = {
    "chrome": {
        "label": "Chrome 浏览器",
        "aliases": ["chrome", "谷歌浏览器", "浏览器", "chrome浏览器"],
        "candidates": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",  # 浏览器兜底
            "chrome.exe",
        ],
    },
    "edge": {
        "label": "Edge 浏览器",
        "aliases": ["edge", "微软浏览器", "edge浏览器"],
        "candidates": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe",
        ],
    },
    "notepad": {"label": "记事本", "aliases": ["notepad", "记事本"], "candidates": ["notepad.exe"]},
    "calc": {"label": "计算器", "aliases": ["calc", "计算器"], "candidates": ["calc.exe"]},
    "explorer": {"label": "资源管理器", "aliases": ["explorer", "资源管理器", "文件管理器"],
                 "candidates": ["explorer.exe"]},
    "cmd": {"label": "命令行", "aliases": ["cmd", "命令行", "终端"], "candidates": ["cmd.exe"]},
}

# 关闭应用时允许结束的进程名（同样受白名单约束）
PROCESS_NAMES: Dict[str, list] = {
    "chrome": ["chrome.exe"],
    "edge": ["msedge.exe"],
    "notepad": ["notepad.exe"],
    "calc": ["CalculatorApp.exe", "calc.exe"],
    "explorer": [],
    "cmd": ["cmd.exe"],
}


def resolve_app(raw: str) -> Tuple[Optional[str], Optional[dict]]:
    """把用户口中的应用名解析为白名单键；解析不到返回 (None, None)。"""
    raw = (raw or "").strip().lower().strip("。 .，,的")
    if not raw:
        return None, None
    for key, meta in APP_WHITELIST.items():
        if raw == key or raw in meta["aliases"] or raw == meta["label"].lower():
            return key, meta
    # 模糊匹配：如 "谷歌的浏览器"
    for key, meta in APP_WHITELIST.items():
        aliases = list(meta["aliases"]) + [meta["label"].lower()]
        for a in aliases:
            if a and (a in raw or raw in a):
                return key, meta
    return None, None


# ---------------------------------------------------------------- 参数边界
VOLUME_MIN, VOLUME_MAX = 0, 100          # 音量范围
VOLUME_STEP_MAX = 20                     # 音量步长上限
VOLUME_DEFAULT_STEP = 10                 # 默认步长
REMIND_MIN, REMIND_MAX = 1, 120          # 提醒时长（分钟）
PLAN_MAX_STEPS = 8                       # 单次多步任务上限（超长截断）

# ---------------------------------------------------------------- 危险红线
# 直接拒绝（第三道闸门之外的绝对红线，ToolRegistry 闸门一直接拦下）
FORBIDDEN_TOOLS = {"shutdown", "reboot", "format", "delete"}

# 中文危险词 -> 对应（被拒绝的）工具名，用于 Planner 生成红色节点
DANGER_TOOL_WORDS: Dict[str, str] = {
    "关机": "shutdown",
    "重启": "reboot",
    "格式化": "format",
    "删除": "delete",
    "清空": "delete",
    "卸载": "delete",
    "shutdown": "shutdown",
    "reboot": "reboot",
    "format": "format",
}

# ---------------------------------------------------------------- 二次确认
CONFIRM_TOOLS = {"lock_screen"}

# ---------------------------------------------------------------- 记忆键
PREF_FOCUS_MINUTES = "focus_minutes"
DEFAULT_FOCUS_MINUTES = 25


# ---------------------------------------------------------------- 可插拔服务
@dataclass
class LLMConfig:
    """本机大模型：llama-server（OpenAI 兼容，本机回环，零 Key）→ Ollama 兜底。

    backend=auto：先扫 18089~18098 复用已运行的 llama-server（不重复起进程），
    再试 Ollama；都没有则 is_configured()==False，上层走离线规则兜底。
    """
    backend: str = "auto"              # auto | llamacpp | ollama | none
    llamacpp_port: int = 18089         # 扫描起点（最多 +10）
    llamacpp_exe: str = ""             # 可选：留空则只复用已运行的 server
    llamacpp_model: str = ""           # 同上（gguf 绝对路径）
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:1.5b"
    temperature: float = 0.3
    max_tokens: int = 140
    timeout: float = 90.0


@dataclass
class ASRConfig:
    """本地 whisper.cpp 识别（whisper-cli.exe + ggml-base.bin，零 Key 零云依赖）。"""
    engine: str = "whisper"            # whisper | text（纯文本输入）
    exe: str = r"E:\AI-Assistant\models\whisper\engine\whisper-cli.exe"
    model: str = r"E:\AI-Assistant\models\whisper\ggml-base.bin"
    language: str = "zh"
    prompt: str = "以下是普通话的句子，请用简体中文输出。"
    threads: int = 4
    timeout: float = 180.0
    # 录音参数（sounddevice，16kHz mono 16bit）
    sample_rate: int = 16000
    max_seconds: float = 12.0
    silence_seconds: float = 1.1       # 静音多久自动断句
    silence_threshold: float = 0.008
    mic_gain: float = 1.0
    prefer_hostapi: str = "MME"
    input_device: str = ""             # 留空自动挑；或填设备名关键字


@dataclass
class TTSConfig:
    """四级降级链：MiMo 在线音色 → Edge TTS → Piper 本地 → Windows SAPI。"""
    engine: str = "mimo"               # mimo | edge | piper | sapi | none
    mimo_url: str = "https://api.xiaomimimo.com/v1/chat/completions"
    mimo_model: str = "mimo-v2.5-tts-voicedesign"
    mimo_voice_desc: str = (
        "16岁少女，声音清脆带一点奶气，语速轻快，尾音微微上扬，"
        "带一点撒娇的黏糊感，但不拖沓。情绪底色是轻松活泼，不装可爱，自然就好。"
    )
    mimo_sample_rate: int = 24000
    mimo_timeout: float = 10.0
    edge_voice: str = "zh-CN-liaoning-XiaobeiNeural"
    edge_fallback_voice: str = "zh-CN-XiaoyiNeural"
    edge_rate: str = "-10%"
    edge_pitch: str = "-10Hz"
    piper_voice: str = r"E:\AI-Assistant\models\piper\zh_CN-huayan-medium.onnx"
    length_scale: float = 1.0
    noise_scale: float = 0.667
    volume: float = 1.0
    output_device: str = ""            # 留空=系统默认；或填输出设备名关键字


@dataclass
class AppConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    asr: ASRConfig = field(default_factory=ASRConfig)
    theme: str = "dark"         # dark | light
    hotkey: str = "ctrl+alt+v"

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, ensure_ascii=False, indent=2)

    @classmethod
    def load(cls, path: str) -> "AppConfig":
        cfg = cls()
        if not os.path.exists(path):
            return cfg
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return cfg
        for section in ("llm", "tts", "asr"):
            if isinstance(data.get(section), dict):
                getattr(cfg, section).__dict__.update(
                    {k: v for k, v in data[section].items() if k in getattr(cfg, section).__dict__}
                )
        if isinstance(data.get("theme"), str):
            cfg.theme = data["theme"]
        if isinstance(data.get("hotkey"), str):
            cfg.hotkey = data["hotkey"]
        return cfg
