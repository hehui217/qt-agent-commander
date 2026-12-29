"""TTS 四级降级链 —— 移植自 E:\AI-Assistant\ai_assistant.py 的 Speaker。

链路：MiMo 在线音色（流式 PCM16 分片，首片即播，24kHz）
      → Edge TTS 在线（辽宁小贝，-10% 语速；mp3 → miniaudio → wav）
      → Piper 本地（zh_CN-huayan-medium，SynthesisConfig）
      → Windows SAPI 本地女声（Huihui/中文），播放兜底 winsound。

Key 策略与原工程一致：环境变量 MIMO_API_KEY 优先（存在但为空视为未配置），
内置默认值兜底（全工程仅此一处）。断网时自动降级到本地 Piper/SAPI。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.request
import wave

from ..core.config import TTSConfig

log = logging.getLogger(__name__)

ASSETS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "assets")

# 内置默认 Key：全工程仅此一处；环境变量 MIMO_API_KEY 可覆盖
_DEFAULT_MIMO_KEY = "sk-cy38016wam0ngwxnikucrfl5lac4bq2n0ss9yov3cg1shwrj"


# ================================================================ TTS 文本规范化

_CN_NUM = {"0": "零", "1": "一", "2": "二", "3": "三", "4": "四",
           "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}


def _int_to_cn(n: int) -> str:
    if n < 0:
        return "负" + _int_to_cn(-n)
    if n < 10:
        return _CN_NUM[str(n)]
    if n < 20:
        return "十" + (_CN_NUM[str(n % 10)] if n % 10 else "")
    if n < 100:
        return _CN_NUM[str(n // 10)] + "十" + (_CN_NUM[str(n % 10)] if n % 10 else "")
    digits = str(n)
    return "".join(_CN_NUM[d] for d in digits)


def number_to_cn(text: str) -> str:
    """把阿拉伯数字转成中文读法（含小数点）。"""

    def repl(m: "re.Match[str]") -> str:
        raw = m.group(0)
        if "." in raw:
            left, _, right = raw.partition(".")
            try:
                return _int_to_cn(int(left)) + "点" + "".join(_CN_NUM[d] for d in right)
            except Exception:
                return raw
        try:
            n = int(raw)
            if n > 99999999:
                return raw          # 过长保持原样
            return _int_to_cn(n)
        except Exception:
            return raw

    return re.sub(r"\d+(?:\.\d+)?", repl, text or "")


def normalize_for_tts(text: str) -> str:
    """让 TTS 念得自然：去 Markdown/emoji，符号换中文读法，数字转中文。"""
    if not text:
        return ""
    s = text
    s = re.sub(r"```.*?```", "", s, flags=re.S)
    s = re.sub(r"[*_`#>|\[\]]+", "", s)
    s = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]", "", s)  # emoji
    s = s.replace("℃", "摄氏度").replace("°C", "摄氏度")
    s = s.replace("ADC", "").replace("&", "和")
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"百分之\1", s)   # 必须在数字转中文之前
    s = s.replace("%", "百分之")
    s = s.replace("~", "，")
    s = number_to_cn(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    s = re.sub(r"([，。！？；：、])\1+", r"\1", s)
    return s.strip()


# ================================================================ 播放辅助

def _play_wav(wav_path: str, wait_playback: bool = False) -> bool:
    """优先 sounddevice 直推；失败再用 winsound（只认 wav）。"""
    try:
        import numpy as np
        import sounddevice as sd
        with wave.open(wav_path, "rb") as w:
            rate = w.getframerate()
            ch = w.getnchannels()
            data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        if ch > 1:
            data = data.reshape(-1, ch)
        sd.play(data, samplerate=rate)
        dur = len(data) / float(rate * ch)
        if wait_playback or (dur and dur < 3.0):
            sd.wait()
        else:
            time.sleep(0.05)
        return True
    except Exception as e:
        log.debug("sounddevice 播放失败：%s", e)
    try:
        import winsound
        winsound.PlaySound(wav_path, winsound.SND_FILENAME)
        return True
    except Exception as e:
        log.warning("winsound 播放也失败：%s", e)
        return False


def _pcm_to_wav(pcm: bytes, out_wav: str, sample_rate: int) -> str:
    os.makedirs(os.path.dirname(out_wav) or ".", exist_ok=True)
    with wave.open(out_wav, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return out_wav


# ================================================================ Speaker

class Speaker:
    """四级降级链；主流程只调 speak()。last_engine 记录实际用到的引擎。"""

    def __init__(self, cfg: TTSConfig) -> None:
        self.cfg = cfg
        self.last_engine = ""
        self.last_error = ""
        self.stop_event = threading.Event()
        self._piper_voice = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    def available(self):
        engine = (self.cfg.engine or "mimo").lower()
        if engine == "none":
            return False, "已关闭"
        if engine == "mimo":
            if not self._mimo_key():
                return False, "未配置 MIMO_API_KEY"
            return True, "mimo（在线音色设计，失败自动降级 edge/piper/SAPI）"
        if engine == "edge":
            try:
                import edge_tts  # noqa: F401
                return True, "edge（在线神经网络女声）"
            except Exception as e:
                return False, f"缺少 edge-tts：{str(e)[:60]}"
        if engine == "piper":
            try:
                import piper  # noqa: F401
                if not os.path.exists(self.cfg.piper_voice):
                    return False, "缺少语音模型 zh_CN-huayan-medium.onnx"
                return True, "piper"
            except Exception as e:
                return False, f"缺少 piper 包：{str(e)[:60]}"
        if engine == "sapi":
            return True, "sapi"
        return False, "未启用"

    def _mimo_key(self) -> str:
        """API Key：环境变量 MIMO_API_KEY 优先（空串视为未配置）；内置默认兜底。"""
        return (os.environ.get("MIMO_API_KEY") or _DEFAULT_MIMO_KEY).strip()

    # ------------------------------------------------------------------
    def speak(self, text: str, wait_playback: bool = False) -> bool:
        """同步播报：MiMo 流式 → 失败/超时降级 edge → piper → SAPI。

        MiMo 只尝试一次不重试；降级在本函数内部完成并记录原因。
        """
        clean = normalize_for_tts(text)
        if not clean:
            return False
        engine = (self.cfg.engine or "mimo").lower()
        if engine == "none":
            return False
        if engine == "sapi":
            return self._sapi_speak(clean)
        if engine in ("mimo", "edge"):
            # mimo/edge 都先走 MiMo 主链路（在线音色最好）
            if self._mimo_key():
                try:
                    if self._mimo_speak(clean, wait_playback):
                        self.last_engine = "mimo"
                        return True
                except Exception as e:
                    log.info("TTS 降级：MiMo 失败（%s: %s）→ edge-tts",
                             type(e).__name__, str(e)[:70])
            else:
                log.info("TTS 降级：未配置 MiMo key → edge-tts")
            # 降级 edge（在线）
            try:
                voice = self.cfg.edge_fallback_voice or self.cfg.edge_voice
                self._edge_speak(clean, voice, wait_playback)
                self.last_engine = "edge"
                return True
            except Exception as e:
                self.last_error = str(e)
                log.info("edge-tts 也失败（%s）→ piper/SAPI", str(e)[:70])
            engine = "piper"          # 继续向本地降级
        if engine == "edge":
            try:
                self._edge_speak(clean, self.cfg.edge_voice, wait_playback)
                self.last_engine = "edge"
                return True
            except Exception as e:
                self.last_error = str(e)
                engine = "piper"
        if engine == "piper":
            if self._piper_speak(clean, wait_playback):
                self.last_engine = "piper"
                return True
        return self._sapi_speak(clean)

    # ------------------------------------------------------------------ MiMo
    def _mimo_speak(self, text: str, wait_playback: bool) -> bool:
        """MiMo voicedesign 流式：合成线程产 PCM 分片，首片到达即开播。"""
        sr = int(self.cfg.mimo_sample_rate or 24000)
        try:
            import numpy as np
            import sounddevice as sd
            stream_mode = True
        except Exception:
            stream_mode = False

        if stream_mode:
            chunks: "queue.Queue" = queue.Queue(maxsize=16)
            err = {"e": None}

            def produce():
                try:
                    self._mimo_pcm_stream(text, stop_event=self.stop_event,
                                          on_chunk=lambda c: chunks.put(c))
                    chunks.put(None)
                except Exception as e:
                    err["e"] = e
                    try:
                        chunks.put(None)
                    except Exception:
                        pass

            threading.Thread(target=produce, daemon=True).start()
            stream = sd.OutputStream(samplerate=sr, channels=1, dtype="int16")
            stream.start()
            played = 0
            try:
                while True:
                    if self.stop_event.is_set():
                        break
                    try:
                        chunk = chunks.get(timeout=12.0)
                    except queue.Empty:
                        raise RuntimeError("MiMo 合成分片超时")
                    if chunk is None:
                        break
                    data = np.frombuffer(chunk, dtype=np.int16)
                    played += len(data)
                    stream.write(data)
                if wait_playback:
                    import time as _t
                    _t.sleep(0.35)
            finally:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
            if err["e"]:
                raise err["e"]
            if played <= 0:
                raise RuntimeError("MiMo 没有返回音频分片")
            return True

        # 无 sounddevice：整体合成落 wav 再 winsound 播
        pcm = self._mimo_pcm_stream(text)
        if not pcm:
            raise RuntimeError("MiMo 没有返回音频分片")
        wav = _pcm_to_wav(pcm, os.path.join(ASSETS_DIR, "tts_reply.wav"), sr)
        return _play_wav(wav, wait_playback)

    def _mimo_pcm_stream(self, text: str, stop_event=None, on_chunk=None) -> bytes:
        """调 MiMo voicedesign（OpenAI 兼容 /chat/completions 流式）。

        文本放 role=assistant，音色描述放 role=user（描述不会被念出来）；
        收 base64 PCM16 分片逐段回调。
        """
        payload = {
            "model": self.cfg.mimo_model or "mimo-v2.5-tts-voicedesign",
            "messages": [
                {"role": "user", "content": self.cfg.mimo_voice_desc or ""},
                {"role": "assistant", "content": text},
            ],
            "stream": True,
            "audio": {"format": "pcm16"},
        }
        req = urllib.request.Request(
            self.cfg.mimo_url or "https://api.xiaomimimo.com/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self._mimo_key()},
            method="POST")
        pcm = bytearray()
        with urllib.request.urlopen(req, timeout=float(self.cfg.mimo_timeout or 10)) as resp:
            for raw in resp:
                if stop_event is not None and stop_event.is_set():
                    break
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                ch = (obj.get("choices") or [{}])[0]
                aud = (ch.get("delta") or {}).get("audio")
                b64 = aud.get("data", "") if isinstance(aud, dict) else (aud or "")
                if not b64:
                    continue
                piece = base64.b64decode(b64)
                pcm.extend(piece)
                if on_chunk:
                    on_chunk(bytes(piece))
        if not pcm:
            raise RuntimeError("MiMo 没有返回音频分片")
        return bytes(pcm)

    # ------------------------------------------------------------------ Edge
    def _edge_speak(self, text: str, voice: str, wait_playback: bool = False) -> None:
        """在线合成：mp3 -> wav（winsound 只认 wav）。失败抛异常由上层降级。"""
        import asyncio

        import edge_tts

        os.makedirs(ASSETS_DIR, exist_ok=True)
        mp3_path = os.path.join(ASSETS_DIR, "tts_reply.mp3")
        rate = self.cfg.edge_rate or "+0%"
        pitch = self.cfg.edge_pitch or "+0Hz"

        async def run():
            comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
            await comm.save(mp3_path)

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(run())
        finally:
            loop.close()
        if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) < 500:
            raise RuntimeError("edge-tts 没有返回音频")

        import miniaudio
        dec = miniaudio.decode_file(mp3_path)
        wav_path = os.path.join(ASSETS_DIR, "tts_reply.wav")
        with wave.open(wav_path, "wb") as w:
            w.setnchannels(dec.nchannels)
            w.setsampwidth(2)
            w.setframerate(dec.sample_rate)
            w.writeframes(dec.samples.tobytes())
        if not _play_wav(wav_path, wait_playback):
            raise RuntimeError("edge 音频播放失败")

    # ------------------------------------------------------------------ Piper
    def _load_piper(self):
        if self._piper_voice is not None:
            return self._piper_voice
        from piper import PiperVoice
        self._piper_voice = PiperVoice.load(self.cfg.piper_voice)
        return self._piper_voice

    def _piper_speak(self, text: str, wait_playback: bool = False) -> bool:
        """Piper 本地合成（SynthesisConfig 带参 → 默认参数兜底）→ SAPI。"""
        wav_path = os.path.join(ASSETS_DIR, "tts_reply.wav")
        try:
            from piper import SynthesisConfig
            with self._lock:
                voice = self._load_piper()
            syn = SynthesisConfig(
                length_scale=float(self.cfg.length_scale or 1.0),
                noise_scale=float(self.cfg.noise_scale or 0.667),
                volume=float(self.cfg.volume or 1.0),
            )
            with wave.open(wav_path, "wb") as w:
                voice.synthesize_wav(text, w, syn_config=syn)
            return _play_wav(wav_path, wait_playback)
        except Exception as e:
            log.debug("Piper 带参合成失败，改用默认参数：%s", e)
        try:
            with self._lock:
                voice = self._load_piper()
            with wave.open(wav_path, "wb") as w:
                voice.synthesize_wav(text, w)
            return _play_wav(wav_path, wait_playback)
        except Exception as e:
            self.last_error = str(e)
            log.info("Piper 合成失败：%s", e)
            return False

    # ------------------------------------------------------------------ SAPI
    def _sapi_speak(self, text: str) -> bool:
        try:
            import win32com.client  # type: ignore
            speaker = win32com.client.Dispatch("SAPI.SpVoice")
            for v in speaker.GetVoices():
                desc = v.GetDescription()
                if "Huihui" in desc or "慧慧" in desc or "Chinese" in desc:
                    speaker.Voice = v
                    break
            speaker.Rate = 1
            speaker.Volume = int(100 * float(self.cfg.volume or 1.0))
            speaker.Speak(text)
            self.last_engine = "sapi"
            return True
        except Exception as e:
            self.last_error = str(e)
            log.warning("SAPI 朗读失败：%s", e)
            return False
