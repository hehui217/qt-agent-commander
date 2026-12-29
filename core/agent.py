"""Agent 门面：Router → Planner → ToolRegistry（三道闸门）→ Executor → Verifier → Memory。

对外只有一个入口 handle_text(text)，以及一组 UI 回调：
    on_state(str)                  # 八状态：IDLE/LISTENING/ROUTING/PLANNING/EXECUTING/VERIFYING/SPEAKING/ERROR
    on_trace(trace)                # 新一轮决策链创建（UI 重置时间线）
    on_step(event, step_dict)      # 决策链节点 add/update（跨线程安全：传快照 dict）
    on_confirm(request, responder) # 二次确认：UI 弹框后调 responder(True/False)
    on_reminder(text, task_id)     # 提醒到点回调
    on_card(payload)               # 工具结果卡片（追加到对话面板）

在 worker 线程里运行；所有回调都可能在非 UI 线程触发，UI 层用信号转发。
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from . import config
from .config import AppConfig
from .executor import Executor, StepOutcome
from .memory import Memory
from .planner import Plan, Planner
from .router import INTENT_LABEL, INTENT_CHAT, INTENT_QUERY, INTENT_REJECT, \
    INTENT_TASK, RouteResult, Router
from .tools import ReminderService, ToolRegistry, register_builtin_tools
from .trace import KIND_CHAT, KIND_ERROR, KIND_ROUTE, KIND_VERIFY, STATUS_FAIL, \
    STATUS_OK, Trace, TraceStep
from .verifier import Verifier

# 八状态（与 UI 的 QStateMachine 一一对应）
STATE_IDLE = "IDLE"
STATE_LISTENING = "LISTENING"
STATE_ROUTING = "ROUTING"
STATE_PLANNING = "PLANNING"
STATE_EXECUTING = "EXECUTING"
STATE_VERIFYING = "VERIFYING"
STATE_SPEAKING = "SPEAKING"
STATE_ERROR = "ERROR"

# 管家对话人格（本地 3B 模型也能稳住）
PERSONA = (
    "你是「语音指令管家」，用户电脑上的桌面助手，负责执行指令：调音量、开关应用、"
    "设提醒、锁屏、截图、记住偏好。硬规则：回答简短口语化，1~2 句；"
    "不编造没执行过的操作，不报具体数字（执行结果由程序注入）；"
    "用户提到危险操作（关机/格式化/删除）时明确说这不在允许范围。"
)


@dataclass
class AgentContext:
    """工具执行上下文：Executor 把它传给每个 Tool.run。"""
    memory: Memory
    reminders: ReminderService
    data_dir: str
    on_remind: Callable[[str, str], None] = lambda text, tid: None
    _seq: int = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq


@dataclass
class AgentResult:
    reply: str
    trace: Trace
    route: Optional[RouteResult] = None
    plan: Optional[Plan] = None
    outcomes: List[StepOutcome] = field(default_factory=list)
    fallback: bool = False
    intent: str = ""


def _offline_chat_reply(text: str) -> str:
    t = (text or "").lower()
    if any(k in t for k in ("你好", "您好", "hello", "hi", "嗨", "哈喽", "在吗")):
        return "你好！我是语音指令管家，可以试试：音量调到30、打开记事本、五分钟后提醒我休息。"
    if "你是谁" in t or "介绍一下" in t or "叫什么" in t:
        return ("我是你的语音指令管家：能调音量、开关应用、设提醒、截图锁屏，"
                "还会记住你的习惯。决策过程都显示在右边时间线里。")
    if "谢谢" in t or "辛苦" in t:
        return "不客气，随时吩咐。"
    if "笑话" in t:
        return "讲个短的：为什么程序员分不清万圣节和圣诞节？因为 Oct 31 == Dec 25。"
    return "我在呢。可以试试：音量调到30、打开浏览器、五分钟后提醒我休息。"


class Agent:
    """串起全部核心组件；对 UI 只暴露 handle_text + 回调。"""

    def __init__(self, cfg: Optional[AppConfig] = None,
                 registry: Optional[ToolRegistry] = None,
                 memory: Optional[Memory] = None,
                 llm=None, tts=None, asr=None,
                 data_dir: str = "data") -> None:
        self.cfg = cfg or AppConfig()
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.registry = registry or register_builtin_tools()
        self.memory = memory or Memory(os.path.join(data_dir, "agent.db"))
        self.reminders = ReminderService()
        self.ctx = AgentContext(memory=self.memory, reminders=self.reminders,
                                data_dir=data_dir, on_remind=self._on_remind)
        self.llm = llm
        self.tts = tts
        self.asr = asr
        self.router = Router(llm=llm)
        self.planner = Planner(registry=self.registry, memory=self.memory, llm=llm)
        self.verifier = Verifier()

        # ---- UI 回调（默认安全空实现）----
        self.on_state: Callable[[str], None] = lambda s: None
        self.on_trace: Callable[[Trace], None] = lambda tr: None
        self.on_step: Callable[[str, dict], None] = lambda ev, sd: None
        self.on_confirm: Optional[Callable[[dict, Callable[[bool], None]], None]] = None
        self.on_reminder: Callable[[str, str], None] = lambda text, tid: None
        self.on_card: Callable[[dict], None] = lambda payload: None

    # ------------------------------------------------------------------
    def _set_state(self, s: str) -> None:
        try:
            self.on_state(s)
        except Exception:
            pass

    def speak(self, text: str, wait: bool = False) -> bool:
        if self.tts is None:
            return False
        try:
            return bool(self.tts.speak(text, wait_playback=wait))
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning("TTS 失败：%s", e)
            return False

    # ------------------------------------------------------------------ 主入口
    def handle_text(self, text: str) -> AgentResult:
        text = (text or "").strip()
        trace = Trace()
        self.on_trace(trace)
        trace.subscribe(lambda ev, step: self.on_step(ev, step.to_dict()))
        if not text:
            return AgentResult("请说话或输入指令", trace, fallback=True, intent="empty")
        try:
            self._set_state(STATE_ROUTING)
            t0 = time.perf_counter()
            route = self.router.classify(text)
            ms = int((time.perf_counter() - t0) * 1000)
            label = INTENT_LABEL.get(route.intent, route.intent)
            detail = f"意图：{label}" + ("（多步任务）" if route.multi else "")
            if route.intent == INTENT_REJECT:
                detail += f"，{route.reason}"
            trace.add(TraceStep(KIND_ROUTE, "路由", detail, STATUS_OK, ms))

            if route.intent == INTENT_CHAT:
                return self._chat(text, trace, route)
            if route.intent == INTENT_QUERY:
                return self._query(text, trace, route)
            return self._task(text, trace, route)
        except Exception as e:  # 任何异常都不让 worker 线程死掉
            trace.add(TraceStep(KIND_ERROR, "出错了", str(e), STATUS_FAIL))
            self._set_state(STATE_ERROR)
            return AgentResult(f"出错了：{e}", trace, fallback=True)

    # ------------------------------------------------------------------ 任务流
    def _task(self, text: str, trace: Trace, route: RouteResult) -> AgentResult:
        self._set_state(STATE_PLANNING)
        t0 = time.perf_counter()
        plan = self.planner.plan(text, route)
        ms = int((time.perf_counter() - t0) * 1000)
        if plan.steps:
            detail = f"拆出 {len(plan.steps)} 个任务"
            if plan.truncated:
                detail += f"（超长截断到 {config.PLAN_MAX_STEPS} 步）"
            if plan.unparsed:
                detail += f"，{len(plan.unparsed)} 句没听懂"
            trace.add(TraceStep("plan", "规划", detail, STATUS_OK, ms))
        else:
            trace.add(TraceStep("plan", "规划", "没拆出可执行任务", STATUS_FAIL, ms))

        if not plan.steps:
            reply = ("我没听懂这句话。你可以试试：「音量调到 50」「打开记事本」"
                     "「十分钟后提醒我喝水」。")
            trace.add(TraceStep(KIND_VERIFY, "校验", "无任务可执行，兜底话术", STATUS_FAIL, 0))
            self._set_state(STATE_SPEAKING)
            self.speak(reply)
            self._set_state(STATE_IDLE)
            return AgentResult(reply, trace, route, plan, fallback=True, intent=route.intent)

        self._set_state(STATE_EXECUTING)
        executor = Executor(self.registry, confirm_cb=self._confirm, trace=trace)
        outcomes = executor.run(plan, self.ctx)
        for o in outcomes:
            self.on_card({"kind": "tool", "tool": o.step.tool,
                          "status": o.status, "message": o.message or o.error,
                          "duration_ms": o.duration_ms})

        self._set_state(STATE_VERIFYING)
        t0 = time.perf_counter()
        vresult = self.verifier.verify(outcomes, unparsed=plan.unparsed)
        ms = int((time.perf_counter() - t0) * 1000)
        c = trace.counts()
        detail = (f"{c['ok']} 成功 / {c['fail']} 失败 / {c['rejected']} 拒绝 / "
                  f"{c['refused']} 取消；数字全部来自工具返回")
        trace.add(TraceStep(KIND_VERIFY, "校验", detail,
                            STATUS_OK if vresult.ok or not vresult.fallback else STATUS_FAIL, ms))

        reply = vresult.reply
        self.memory.add_history(text, reply, trace.to_dict(), fallback=vresult.fallback)
        self._set_state(STATE_SPEAKING)
        self.speak(reply)
        self._set_state(STATE_IDLE)
        return AgentResult(reply, trace, route, plan, outcomes,
                           fallback=vresult.fallback, intent=route.intent)

    # ------------------------------------------------------------------ 闲聊
    def _chat(self, text: str, trace: Trace, route: RouteResult) -> AgentResult:
        t0 = time.perf_counter()
        reply = None
        if self.llm is not None and getattr(self.llm, "is_configured", lambda: False)():
            reply = self.llm.chat(PERSONA, text, max_tokens=140)
        ms = int((time.perf_counter() - t0) * 1000)
        if reply is None:
            t1 = time.perf_counter()
            reply = _offline_chat_reply(text)
            ms = int((time.perf_counter() - t1) * 1000)
            src = "离线话术兜底"
        else:
            src = f"本机大模型（{getattr(self.llm, 'mode', 'llm')}）"
        trace.add(TraceStep(KIND_CHAT, "闲聊直答", src, STATUS_OK, ms))
        trace.add(TraceStep(KIND_VERIFY, "校验", "闲聊无需工具校验", STATUS_OK, 0))
        self.memory.add_history(text, reply, trace.to_dict(), fallback=False)
        self._set_state(STATE_SPEAKING)
        self.speak(reply)
        self._set_state(STATE_IDLE)
        return AgentResult(reply, trace, route, intent=route.intent)

    # ------------------------------------------------------------------ 查询
    def _query(self, text: str, trace: Trace, route: RouteResult) -> AgentResult:
        t0 = time.perf_counter()
        t = text
        for w in ("查一下", "查询", "搜索", "帮我", "我的", "历史", "记录", "是什么",
                  "怎么", "几点", "现在", "今天", "刚才"):
            t = t.replace(w, " ")
        kw = t.strip(" ？?。，,的了")
        prefs = self.memory.all_preferences()
        hist = self.memory.search_history(kw, 5) if kw else self.memory.recent_history(5)

        parts = []
        if "几点" in text:
            parts.append(f"现在是 {time.strftime('%H:%M')}。")
        if prefs.get(config.PREF_FOCUS_MINUTES):
            parts.append(f"你的习惯：专注 {prefs[config.PREF_FOCUS_MINUTES]} 分钟。")
        if hist:
            last = hist[0]
            parts.append(f"找到 {len(hist)} 条相关记录，最近一条："
                         f"「{last['user_text']}」→「{last['reply']}」。")
        elif "几点" not in text and not prefs:
            parts.append("没找到相关记录。")
        reply = "".join(parts) if parts else "没找到相关记录。"
        ms = int((time.perf_counter() - t0) * 1000)
        trace.add(TraceStep(KIND_VERIFY, "查询记忆", f"关键词：{kw or '（最近）'}，"
                                                f"命中 {len(hist)} 条", STATUS_OK, ms))
        self.memory.add_history(text, reply, trace.to_dict(), fallback=False)
        self._set_state(STATE_SPEAKING)
        self.speak(reply)
        self._set_state(STATE_IDLE)
        return AgentResult(reply, trace, route, intent=route.intent)

    # ------------------------------------------------------------------ 二次确认（fail-closed）
    def _confirm(self, step, clean: dict) -> bool:
        """无界面时默认拒绝；有界面时弹框等用户回答（Event 阻塞 worker 线程）。"""
        if self.on_confirm is None:
            return False
        ev = threading.Event()
        holder = {"ok": False}

        def responder(ok: bool) -> None:
            holder["ok"] = bool(ok)
            ev.set()

        tool = self.registry.get(step.tool)
        request = {"tool": step.tool, "params": dict(clean or {}),
                   "description": tool.description if tool else step.tool}
        try:
            self.on_confirm(request, responder)
        except Exception:
            return False
        return ev.wait(timeout=180) and holder["ok"]

    # ------------------------------------------------------------------ 提醒到点
    def _on_remind(self, text: str, task_id: str) -> None:
        try:
            self.on_reminder(text, task_id)
        except Exception:
            pass
        self.speak(f"提醒：{text}")

    # ------------------------------------------------------------------
    def close(self) -> None:
        """退出前取消全部活动提醒，停掉自己拉起的 LLM 进程。"""
        for tid in self.reminders.active_ids():
            self.reminders.cancel(tid)
        if self.llm is not None:
            try:
                self.llm.close()
            except Exception:
                pass
