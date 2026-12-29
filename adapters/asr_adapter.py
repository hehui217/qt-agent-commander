"""ASR 适配器 —— 本地 whisper.cpp 识别 + sounddevice 录音。

移植自 E:\AI-Assistant\ai_assistant.py 的 Listener/Recorder：
- whisper-cli.exe + ggml-base.bin，本地推理，零 Key 零云依赖；
- 中文强制简体 prompt：「以下是普通话的句子，请用简体中文输出。」
- 录音 16kHz mono 16bit，前置底噪校准 + 静音自动断句 + PTT 按住说话；
- whisper 幻觉过滤（静音重复字/「谢谢观看」类幻听）+ 同音字纠偏。
找不到 exe/模型时诚实报不可用，不瞎猜。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
import wave
from typing import Callable, Optional, Tuple

from ..core.config import ASRConfig

log = logging.getLogger(__name__)

ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "assets")

# ---------------------------------------------------------------- 同音字纠偏（本管家领域）
ASR_FIX = {
    "音亮": "音量", "因量": "音量", "银量": "音量", "印亮": "音量", "音露": "音量",
    "题醒": "提醒", "提性": "提醒", "体醒": "提醒",
    "阅览器": "浏览器", "柳浏览器": "浏览器", "流览器": "浏览器",
    "索屏": "锁屏", "所屏": "锁屏", "锁平": "锁屏", "索平": "锁屏",
    "接图": "截图", "结图": "截图", "介图": "截图",
}


def _fix_asr_text(text: str) -> str:
    t = text or ""
    for bad, good in ASR_FIX.items():
        t = t.replace(bad, good)
    return t


def _drop_hallucination(text: str) -> str:
    """过滤 whisper 在静音/噪声上产生的重复幻觉（如「蝶蝶蝶蝶」「谢谢观看」）。"""
    if not text:
        return ""
    t = text.strip()
    core = re.sub(r"[^\w]", "", t)
    if len(core) >= 3 and len(set(core)) <= max(2, len(core) // 4):
        return ""
    junk = ("谢谢观看", "感谢观看", "字幕由", "请不吝点赞", "订阅", "明镜与点点")
    if any(j in t for j in junk) and len(core) < 12:
        return ""
    return t


class WhisperASR:
    """对外接口：available() / listen_once(on_level, should_stop, ptt)。"""

    def __init__(self, cfg: ASRConfig) -> None:
        self.cfg = cfg
        self.last_error = ""

    # ------------------------------------------------------------------
    def available(self) -> Tuple[bool, str]:
        if (self.cfg.engine or "whisper").lower() == "text":
            return False, "文本输入模式（未启用语音识别）"
        if not os.path.exists(self.cfg.exe):
            return False, "找不到 whisper-cli.exe"
        if not os.path.exists(self.cfg.model):
            return False, "找不到 ggml-base.bin"
        try:
            import sounddevice  # noqa: F401
        except Exception as e:
            return False, f"缺少 sounddevice（录音不可用）：{str(e)[:60]}"
        return True, "whisper.cpp 本地识别"

    # ------------------------------------------------------------------ 录音
    def record(self, out_wav: str, on_level: Optional[Callable[[float], None]] = None,
               should_stop: Optional[threading.Event] = None,
               ptt: bool = False) -> Tuple[bool, float, str]:
        """录一段语音到 out_wav(16k mono 16bit)。返回 (是否成功, 时长, 说明)。

        ptt=True：按住说话——跳过底噪校准（避免吞掉第一个字），
        不做静音自动断句，松开（should_stop 置位）即结束。
        """
        try:
            import numpy as np
            import sounddevice as sd
        except Exception as e:
            return False, 0.0, f"录音不可用（缺少 sounddevice）：{e}"

        a = self.cfg
        rate = int(a.sample_rate or 16000)
        max_s = float(a.max_seconds or 12.0)
        sil_s = float(a.silence_seconds or 1.1)
        gain = max(1.0, float(a.mic_gain or 1.0))
        base_thr = float(a.silence_threshold or 0.008)

        # 设备解析：配置关键字 > 默认设备
        dev = None
        try:
            devices = sd.query_devices()
            keyword = (a.input_device or "").strip().lower()
            if keyword:
                for i, d in enumerate(devices):
                    if int(d.get("max_input_channels", 0)) > 0 and keyword in str(d.get("name", "")).lower():
                        dev = i
                        break
            if dev is None:
                dev = sd.default.device[0]
        except Exception:
            dev = None
        if dev is None:
            return False, 0.0, "没有可用的录音设备（检查麦克风是否被禁用）"

        # 前置底噪校准（PTT 跳过，避免吞掉第一个字）
        noise_floor = 0.0
        try:
            if not ptt:
                cal = sd.rec(int(0.45 * rate), samplerate=rate, channels=1,
                             dtype="int16", device=dev)
                sd.wait()
                noise_floor = float(abs(cal).max()) / 32768.0 * gain
        except Exception as e:
            log.debug("麦克风校准失败：%s", e)
        thr = max(base_thr, min(0.12, noise_floor * 1.4 + 0.006))
        log.info("麦克风底噪 %.4f（增益 %.1f），判定阈值 %.4f", noise_floor, gain, thr)

        os.makedirs(os.path.dirname(os.path.abspath(out_wav)) or ".", exist_ok=True)
        frames = []
        silent_run = 0.0
        spoke = False
        t_start = time.time()
        last_scan = 0

        def callback(indata, nframes, time_info, status):
            frames.append(indata.copy())

        try:
            with sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                device=dev, callback=callback, blocksize=1024):
                while True:
                    time.sleep(0.05)
                    if len(frames) > last_scan:
                        new = np.concatenate(frames[last_scan:], axis=0).astype("float32") / 32768.0
                        last_scan = len(frames)
                        blk_peak = float(abs(new).max())
                        if on_level:
                            on_level(blk_peak)
                        if blk_peak > thr:
                            spoke = True
                            silent_run = 0.0
                        elif spoke:
                            silent_run += 0.05
                    dur = time.time() - t_start
                    if should_stop is not None and should_stop.is_set():
                        break
                    if dur >= max_s:
                        break
                    if not ptt and spoke and silent_run >= sil_s:
                        break
        except Exception as e:
            return False, 0.0, f"录音失败：{e}"

        if not frames:
            return False, 0.0, "没录到任何声音"
        if not spoke and not ptt:
            return False, 0.0, "没听到声音（可以调大 mic_gain）"
        data = np.concatenate(frames, axis=0)
        if gain > 1.0:
            data = (data.astype("float32") * gain).clip(-32768, 32767).astype("int16")
        with wave.open(out_wav, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(data.tobytes())
        dur = len(data) / float(rate)
        if dur < 0.3:
            return False, dur, "说话太短了"
        return True, dur, "ok"

    # ------------------------------------------------------------------ 识别
    def transcribe(self, wav_path: str) -> Tuple[str, str]:
        """whisper.cpp 本地识别；返回 (text, err)。"""
        exe, model = self.cfg.exe, self.cfg.model
        cmd = [exe, "-m", model, "-f", wav_path, "-l", self.cfg.language or "zh",
               "-nt", "-np", "-t", str(self.cfg.threads or 4)]
        if self.cfg.prompt:
            cmd += ["--prompt", self.cfg.prompt]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, cwd=os.path.dirname(exe), capture_output=True,
                               timeout=float(self.cfg.timeout or 180),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            return "", f"识别失败：{e}"
        out = (p.stdout or b"").decode("utf-8", "ignore")
        lines = []
        for ln in out.splitlines():
            s = ln.strip()
            if not s or s.startswith("whisper_"):
                continue
            if s.startswith("[") and "]" in s:
                s = s.split("]", 1)[1].strip()
            if s:
                lines.append(s)
        text = " ".join(lines).strip()
        text = re.sub(r"\[.*?\]", "", text).strip()
        text = _drop_hallucination(text)
        text = _fix_asr_text(text)
        log.info("语音识别 %.1fs：%s", time.time() - t0, text[:40])
        if p.returncode != 0 and not text:
            return "", f"whisper 返回 {p.returncode}"
        return text, ("ok" if text else "没听清，再说一次吧")

    # ------------------------------------------------------------------ 一次完整聆听
    def listen_once(self, on_level: Optional[Callable[[float], None]] = None,
                    should_stop: Optional[threading.Event] = None,
                    ptt: bool = False) -> Tuple[str, str]:
        """录音 + 识别，返回 (text, err)。"""
        ok, msg = self.available()
        if not ok:
            return "", f"语音识别不可用：{msg}"
        os.makedirs(ASSETS_DIR, exist_ok=True)
        wav = os.path.join(ASSETS_DIR, "mic_input.wav")
        ok, dur, why = self.record(wav, on_level=on_level,
                                   should_stop=should_stop, ptt=ptt)
        if not ok:
            return "", why
        text, err = self.transcribe(wav)
        if not text:
            return "", err if err != "ok" else "没听清，再说一次吧"
        return text, "ok"
