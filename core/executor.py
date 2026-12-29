"""Executor —— 按计划逐个过闸门并执行，产出 StepOutcome 与决策链工具节点。

失败不中断：每一步独立判定，为"部分成功如实报告"提供数据。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from .planner import Plan, PlanStep
from .tools import GateResult, ToolRegistry, ToolResult
from .trace import KIND_CONFIRM, KIND_TOOL, STATUS_FAIL, STATUS_OK, STATUS_PENDING, \
    STATUS_REJECTED, STATUS_REFUSED, Trace, TraceStep


@dataclass
class StepOutcome:
    step: PlanStep
    status: str                 # ok | fail | rejected | refused
    message: str = ""
    data: dict = field(default_factory=dict)
    error: str = ""
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def refused(self) -> bool:
        return self.status == "refused"

    @property
    def rejected(self) -> bool:
        return self.status == "rejected"


class Executor:
    """confirm_cb(step, clean_params) -> bool：由 UI 层弹二次确认框回答。"""

    def __init__(self, registry: ToolRegistry,
                 confirm_cb: Optional[Callable[[PlanStep, dict], bool]] = None,
                 trace: Optional[Trace] = None) -> None:
        self.registry = registry
        self.confirm_cb = confirm_cb
        self.trace = trace
        self.aborted = False

    def run(self, plan: Plan, ctx) -> List[StepOutcome]:
        outcomes: List[StepOutcome] = []
        for step in plan.steps:
            if self.aborted:
                outcomes.append(StepOutcome(step=step, status="refused",
                                            message="任务已中止"))
                continue
            outcomes.append(self._run_step(step, ctx))
        return outcomes

    # ------------------------------------------------------------------
    def _run_step(self, step: PlanStep, ctx) -> StepOutcome:
        t0 = time.perf_counter()
        node = None
        if self.trace is not None:
            node = self.trace.add(TraceStep(KIND_TOOL, f"工具 {step.tool}",
                                            step.clause or step.note, STATUS_PENDING))

        # ---- 闸门（授权+参数）----
        gate = self.registry.check(step.tool, step.params)
        if not gate.allowed:
            ms = int((time.perf_counter() - t0) * 1000)
            if node is not None:
                self.trace.update(node.finish(STATUS_REJECTED, gate.reason, ms))
            return StepOutcome(step=step, status="rejected",
                               error=gate.reason, duration_ms=ms)

        # ---- 闸门三：二次确认 ----
        if gate.need_confirm:
            cnode = None
            if self.trace is not None:
                cnode = self.trace.add(TraceStep(KIND_CONFIRM, f"确认 {step.tool}",
                                                 f"{gate.tool.description} 需要你确认", "confirm"))
            allowed = bool(self.confirm_cb(step, gate.clean)) if self.confirm_cb else False
            ms = int((time.perf_counter() - t0) * 1000)
            if not allowed:
                if cnode is not None:
                    self.trace.update(cnode.finish(STATUS_REFUSED, "用户取消了该操作", ms))
                if node is not None:
                    self.trace.update(node.finish(STATUS_REFUSED, f"{gate.tool.description}需要确认，你取消了", ms))
                return StepOutcome(step=step, status="refused",
                                   message=f"{gate.tool.description}需要确认，你取消了",
                                   error="用户取消", duration_ms=ms)
            if cnode is not None:
                self.trace.update(cnode.finish(STATUS_OK, "用户已确认", ms))

        # ---- 执行 ----
        try:
            result: ToolResult = self.registry.execute(step.tool, gate.clean, ctx)
        except Exception as e:  # 工具内部异常不拖垮整轮
            result = ToolResult(False, error=f"工具异常：{e}")
        ms = int((time.perf_counter() - t0) * 1000)
        if result.ok:
            if node is not None:
                self.trace.update(node.finish(STATUS_OK, result.message, ms))
            return StepOutcome(step=step, status="ok", message=result.message,
                               data=result.data, duration_ms=ms)
        if node is not None:
            self.trace.update(node.finish(STATUS_FAIL, result.error or "执行失败", ms))
        return StepOutcome(step=step, status="fail",
                           error=result.error or "执行失败", duration_ms=ms)
