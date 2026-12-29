"""LLM 适配器：本机 llama-server（OpenAI 兼容，零 Key）→ Ollama → 离线。

移植自 E:\AI-Assistant\ai_assistant.py 真实链路：
- 先扫 18089~18098 复用已在运行的 llama-server（/health 探活，多开不重复吃内存）；
- 配置了 exe+gguf 时可自动拉起 llama-server（--no-webui，等价参数）；
- Ollama 兜底（/api/chat，qwen2.5:1.5b）；
- 全部不可用 → chat() 返回 None，上层走离线规则兜底（断网演示保底）。
"""
from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
import urllib.request
from typing import List, Optional, Tuple

from ..core.config import LLMConfig

log = logging.getLogger(__name__)


def _port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _health(port: int, timeout: float = 1.5) -> bool:
    """返回 llama-server 是否真的可用（不只是端口开着）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            if r.status != 200:
                return False
            body = r.read().decode("utf-8", "ignore")
        try:
            return json.loads(body).get("status") in ("ok", "ready")
        except Exception:
            return True
    except Exception:
        return False


def _http_json(url: str, payload: Optional[dict], timeout: float) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


class LLMClient:
    """对外只有两个方法：is_configured() / chat(system, user) -> str|None。"""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg
        self.mode = "none"      # none | llamacpp | ollama
        self.port: Optional[int] = None
        self.ready = False
        self.last_error = ""
        self._proc: Optional[subprocess.Popen] = None

    # ------------------------------------------------------------------
    def is_configured(self) -> bool:
        return (self.cfg.backend or "auto").lower() != "none"

    def ensure_ready(self) -> Tuple[bool, str]:
        if self.ready:
            return True, self.mode
        backend = (self.cfg.backend or "auto").lower()
        if backend in ("auto", "llamacpp") and self._try_llamacpp():
            return True, "llamacpp"
        if backend in ("auto", "ollama") and self._try_ollama():
            return True, "ollama"
        self.mode = "none"
        if not self.last_error:
            self.last_error = "llama-server / Ollama 都不可用"
        return False, self.last_error

    # ------------------------------------------------------------------ llama.cpp
    def _try_llamacpp(self) -> bool:
        base = int(self.cfg.llamacpp_port or 18089)
        # 1) 复用已运行的健康实例
        for port in range(base, base + 10):
            if _port_open("127.0.0.1", port) and _health(port):
                self.port, self.mode, self.ready = port, "llamacpp", True
                self.last_error = ""
                log.info("复用已在运行的 llama-server :%d", port)
                return True
        # 2) 可选：自己拉起一个
        exe = self.cfg.llamacpp_exe or ""
        model = self.cfg.llamacpp_model or ""
        if exe and model and os.path.exists(exe) and os.path.exists(model):
            return self._start_llamacpp(exe, model, base)
        return False

    def _start_llamacpp(self, exe: str, model: str, base: int) -> bool:
        port = None
        for p in range(base, base + 10):
            if not _port_open("127.0.0.1", p):
                port = p
                break
        if port is None:
            self.last_error = f"端口 {base}~{base + 9} 全被占用"
            return False
        threads = max(2, min(8, (os.cpu_count() or 4) // 2))
        cmd = [exe, "-m", model, "--host", "127.0.0.1", "--port", str(port),
               "-c", "2048", "-t", str(threads), "--repeat-penalty", "1.15",
               "--top-p", "0.9", "--no-webui", "-ngl", "0"]
        log.info("启动本地大模型…（端口 %d）", port)
        try:
            self._proc = subprocess.Popen(
                cmd, cwd=os.path.dirname(exe),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            self.last_error = f"启动 llama-server 失败：{e}"
            return False
        t0 = time.time()
        while time.time() - t0 < 120:
            if _health(port, 1.5):
                self.port, self.mode, self.ready = port, "llamacpp", True
                self.last_error = ""
                log.info("llama-server 就绪（%.1fs，:%d）", time.time() - t0, port)
                return True
            if self._proc.poll() is not None:
                self.last_error = "llama-server 启动后退出（模型或内存问题）"
                return False
            time.sleep(0.5)
        self.last_error = "llama-server 启动超时"
        return False

    # ------------------------------------------------------------------ ollama
    def _try_ollama(self) -> bool:
        url = (self.cfg.ollama_url or "http://127.0.0.1:11434").rstrip("/")
        try:
            d = _http_json(url + "/api/tags", None, 3.0)
            names = [m.get("name", "") for m in d.get("models", [])]
            want = self.cfg.ollama_model or ""
            if any(n == want or n.split(":")[0] == want.split(":")[0] for n in names):
                self.mode, self.ready = "ollama", True
                self.last_error = ""
                return True
            self.last_error = f"Ollama 在运行但没有模型 {want}"
            return False
        except Exception as e:
            self.last_error = f"Ollama 不可用：{e}"
            return False

    # ------------------------------------------------------------------ 对话
    def chat(self, system: str, user: str, json_mode: bool = False,
             max_tokens: Optional[int] = None) -> Optional[str]:
        """非流式对话；失败返回 None（上层必须能兜底）。"""
        ok, info = self.ensure_ready()
        if not ok:
            return None
        msgs: List[dict] = [{"role": "system", "content": system},
                            {"role": "user", "content": user}]
        payload = {"messages": msgs,
                   "temperature": float(self.cfg.temperature),
                   "max_tokens": int(max_tokens or self.cfg.max_tokens),
                   "stream": False}
        answer = None
        try:
            if self.mode == "ollama":
                payload["model"] = self.cfg.ollama_model
                d = _http_json(self.cfg.ollama_url.rstrip("/") + "/api/chat",
                               payload, self.cfg.timeout)
                answer = (d.get("message") or {}).get("content", "")
            else:
                d = _http_json(f"http://127.0.0.1:{self.port}/v1/chat/completions",
                               payload, self.cfg.timeout)
                answer = d["choices"][0]["message"]["content"]
        except Exception as e:
            # 后端可能被意外关掉：重探一次再试
            log.warning("对话失败，重试一次：%s", e)
            self.ready = False
            ok2, _ = self.ensure_ready()
            if not ok2:
                return None
            try:
                if self.mode == "ollama":
                    payload["model"] = self.cfg.ollama_model
                    d = _http_json(self.cfg.ollama_url.rstrip("/") + "/api/chat",
                                   payload, self.cfg.timeout)
                    answer = (d.get("message") or {}).get("content", "")
                else:
                    d = _http_json(f"http://127.0.0.1:{self.port}/v1/chat/completions",
                                   payload, self.cfg.timeout)
                    answer = d["choices"][0]["message"]["content"]
            except Exception as e2:
                log.warning("重试仍失败：%s", e2)
                return None
        return self._sanitize(answer or "", json_mode)

    def _sanitize(self, answer: str, json_mode: bool) -> Optional[str]:
        """小模型输出消毒：去前缀/上下文抄写/json 代码围栏。"""
        s = (answer or "").strip()
        if not s:
            return None
        if json_mode:
            # 抠出第一段 JSON（数组或对象）
            for open_ch, close_ch in (("[", "]"), ("{", "}")):
                i, j = s.find(open_ch), s.rfind(close_ch)
                if 0 <= i < j:
                    s = s[i:j + 1]
                    break
            try:
                json.loads(s)
                return s
            except Exception:
                return None
        s = s.strip("`")
        import re
        s = re.sub(r"^\s*(小毛|助手|AI|管家)\s*[:：]\s*", "", s).strip()
        kept = [ln for ln in s.splitlines()
                if not ln.strip().startswith(("【", "[最新]", "用户说", "[无传感器]"))]
        s = "\n".join(kept).strip()
        return s or None

    def close(self) -> None:
        # 只停自己拉起的进程；复用的外部实例不动
        if self._proc is not None:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
