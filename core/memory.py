"""Memory —— 文件型持久记忆：偏好 / 任务 / 历史。

用 JSON 文件而非 sqlite（沙箱环境拦 sqlite 底层文件操作；且零依赖更好打包）。
add_history(fallback=True) 直接丢弃（兜底不入历史，铁律四）。
线程安全：进程内锁 + 整文件重写（数据量小，足够）。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import List, Optional


class Memory:
    """db_path 仅用于兼容旧签名：取其所在目录存放 prefs/tasks/history 三个 JSON。"""

    def __init__(self, db_path: str) -> None:
        self._dir = os.path.dirname(db_path) or "."
        os.makedirs(self._dir, exist_ok=True)
        self._lock = threading.Lock()
        self._prefs = self._load("prefs.json", {})
        self._tasks = self._load("tasks.json", [])
        self._history = self._load("history.json", [])

    # ------------------------------------------------------------------ io
    def _path(self, name: str) -> str:
        return os.path.join(self._dir, name)

    def _load(self, name: str, default):
        try:
            with open(self._path(name), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    def _save(self, name: str, data) -> None:
        try:
            with open(self._path(name), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except Exception:
            pass

    # ------------------------------------------------------------------ 偏好
    def set_preference(self, key: str, value: str) -> None:
        with self._lock:
            self._prefs[key] = str(value)
            self._save("prefs.json", self._prefs)

    def get_preference(self, key: str, default: str = "") -> str:
        with self._lock:
            return self._prefs.get(key, default)

    def all_preferences(self) -> dict:
        with self._lock:
            return dict(self._prefs)

    # ------------------------------------------------------------------ 任务
    def add_task(self, record: dict) -> None:
        with self._lock:
            self._tasks.append({
                "id": record["id"], "tool": record.get("tool", ""),
                "params": record.get("params", {}), "text": record.get("text", ""),
                "status": record.get("status", "active"), "created_at": time.time(),
            })
            self._save("tasks.json", self._tasks)

    def update_task_status(self, task_id: str, status: str) -> None:
        with self._lock:
            for t in self._tasks:
                if t["id"] == task_id:
                    t["status"] = status
            self._save("tasks.json", self._tasks)

    def find_task(self, query: str, active_only: bool = True) -> Optional[dict]:
        q = (query or "").strip()
        with self._lock:
            cands = [t for t in self._tasks if (t["status"] == "active" or not active_only)]
            for t in reversed(cands):  # 优先最新
                blob = json.dumps(t, ensure_ascii=False)
                if q and q in blob:
                    return t
            return None

    def active_tasks(self) -> List[dict]:
        with self._lock:
            return [t for t in self._tasks if t["status"] == "active"]

    # ------------------------------------------------------------------ 历史
    def add_history(self, user_text: str, reply: str, trace_dict: dict = None,
                    fallback: bool = False) -> Optional[int]:
        """写入对话历史；fallback=True 时丢弃（兜底不入历史）。"""
        if fallback:
            return None
        with self._lock:
            self._history.append({
                "id": len(self._history) + 1, "ts": time.time(),
                "user_text": user_text, "reply": reply,
                "trace": trace_dict or {}, "fallback": 0,
            })
            self._save("history.json", self._history)
            return len(self._history)

    def search_history(self, keyword: str, limit: int = 50) -> List[dict]:
        kw = (keyword or "").strip()
        with self._lock:
            hits = [h for h in self._history
                    if kw in h["user_text"] or kw in h["reply"]]
            return list(reversed(hits[-limit:]))

    def recent_history(self, limit: int = 50) -> List[dict]:
        with self._lock:
            return list(reversed(self._history[-limit:]))

    def history_count(self) -> int:
        with self._lock:
            return len(self._history)

    def close(self) -> None:
        pass
