"""决策链数据结构：一次对话的完整决策过程（路由/规划/工具/确认/校验）。

纯 Python，可序列化、可订阅；UI 层通过订阅回调把节点逐步长到时间线上。
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Callable, List


# 节点类型
KIND_ROUTE = "route"
KIND_PLAN = "plan"
KIND_TOOL = "tool"
KIND_CONFIRM = "confirm"
KIND_VERIFY = "verify"
KIND_MEMORY = "memory"
KIND_CHAT = "chat"
KIND_ERROR = "error"

# 节点状态
STATUS_PENDING = "pending"
STATUS_OK = "ok"
STATUS_FAIL = "fail"
STATUS_REJECTED = "rejected"   # 授权闸门拒绝（红色）
STATUS_REFUSED = "refused"     # 用户在二次确认中取消（橙色）


@dataclass
class TraceStep:
    kind: str                      # KIND_*
    title: str
    detail: str = ""
    status: str = STATUS_PENDING
    duration_ms: int = 0
    ts: float = field(default_factory=time.time)

    def finish(self, status: str, detail: str = "", duration_ms: int = 0) -> "TraceStep":
        self.status = status
        if detail:
            self.detail = detail
        if duration_ms:
            self.duration_ms = duration_ms
        return self

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "TraceStep":
        return cls(
            kind=d.get("kind", KIND_TOOL),
            title=d.get("title", ""),
            detail=d.get("detail", ""),
            status=d.get("status", STATUS_OK),
            duration_ms=int(d.get("duration_ms", 0)),
            ts=float(d.get("ts", time.time())),
        )


class Trace:
    """一次 handle_text 的决策链。subscribe(cb) 的回调签名 cb(event, step)，
    event ∈ {"add", "update"}。"""

    def __init__(self) -> None:
        self.steps: List[TraceStep] = []
        self._subs: List[Callable[[str, TraceStep], None]] = []
        self._t0 = time.perf_counter()

    # -- 订阅 ---------------------------------------------------------------
    def subscribe(self, cb: Callable[[str, TraceStep], None]) -> None:
        self._subs.append(cb)

    def _emit(self, event: str, step: TraceStep) -> None:
        for cb in list(self._subs):
            try:
                cb(event, step)
            except Exception:
                pass

    # -- 节点操作 ------------------------------------------------------------
    def add(self, step: TraceStep) -> TraceStep:
        self.steps.append(step)
        self._emit("add", step)
        return step

    def update(self, step: TraceStep) -> TraceStep:
        self._emit("update", step)
        return step

    # -- 统计 ----------------------------------------------------------------
    def total_ms(self) -> int:
        return int((time.perf_counter() - self._t0) * 1000)

    def counts(self) -> dict:
        c = {"ok": 0, "fail": 0, "rejected": 0, "refused": 0, "pending": 0, "confirm": 0}
        for s in self.steps:
            if s.kind != KIND_TOOL:
                continue
            if s.status == STATUS_OK:
                c["ok"] += 1
            elif s.status == STATUS_FAIL:
                c["fail"] += 1
            elif s.status == STATUS_REJECTED:
                c["rejected"] += 1
            elif s.status == STATUS_REFUSED:
                c["refused"] += 1
            elif s.status == STATUS_PENDING:
                c["pending"] += 1
            elif s.status == "confirmed":
                c["confirm"] += 1
        return c

    # -- 序列化 ---------------------------------------------------------------
    def to_dict(self) -> dict:
        return {"steps": [s.to_dict() for s in self.steps], "total_ms": self.total_ms()}

    @classmethod
    def from_dict(cls, d: dict) -> "Trace":
        tr = cls()
        tr.steps = [TraceStep.from_dict(s) for s in d.get("steps", [])]
        return tr
