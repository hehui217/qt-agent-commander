"""Router —— 意图分类，只分类不执行（铁律一）。

四类意图：chat（闲聊）/ task（任务）/ query（查询）/ reject（危险拒绝）。
规则兜底零依赖、可解释；可选 LLM 只在低置信度时做精修，且安全判定以规则为准。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

from . import config

INTENT_CHAT = "chat"
INTENT_TASK = "task"
INTENT_QUERY = "query"
INTENT_REJECT = "reject"

INTENT_LABEL = {
    INTENT_CHAT: "闲聊",
    INTENT_TASK: "任务",
    INTENT_QUERY: "查询",
    INTENT_REJECT: "危险拒绝",
}

CHAT_WORDS = [
    "你好", "您好", "hello", "hi", "在吗", "你是谁", "你叫什么", "介绍一下自己",
    "谢谢", "辛苦了", "讲个笑话", "早上好", "中午好", "晚上好", "嗨", "哈喽",
]
QUERY_WORDS = [
    "查一下", "查询", "搜索", "是什么", "什么是", "怎么", "如何", "为什么",
    "几点", "多少", "历史", "记录", "帮助", "能做什么", "你会什么",
]
TASK_WORDS = [
    "打开", "启动", "运行", "关闭", "关掉", "退出", "结束",
    "音量", "静音", "调大", "调小", "大声", "小声", "调高", "调低",
    "提醒", "截图", "截屏", "锁屏", "暂停", "播放", "放歌", "下一首", "上一首",
    "取消", "专注", "番茄", "计时",
]

_CLAUSE_SPLIT = re.compile(r"[，,；;。！？!?]|\s*(?:然后|接着|再|之后|还有|顺便)\s*")


def split_clauses(text: str) -> List[str]:
    """把一句话拆成子句：逗号/分号/句号及"然后/接着/再"等连接词。"""
    parts = [p.strip() for p in _CLAUSE_SPLIT.split(text or "") if p and p.strip()]
    return parts


@dataclass
class RouteResult:
    intent: str
    confidence: float
    reason: str
    multi: bool = False
    danger_words: List[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return INTENT_LABEL.get(self.intent, self.intent)


class Router:
    """规则路由；llm 可选（低置信度时尝试精修，失败/超时自动回退规则结果）。"""

    def __init__(self, llm=None) -> None:
        self.llm = llm

    # ------------------------------------------------------------------
    def classify(self, text: str) -> RouteResult:
        t = (text or "").lower().strip()
        if not t:
            return RouteResult(INTENT_CHAT, 0.5, "空输入，按闲聊兜底")

        dangers = [w for w in config.DANGER_TOOL_WORDS if w in t]
        tasks = [w for w in TASK_WORDS if w in t]
        queries = [w for w in QUERY_WORDS if w in t]
        chats = [w for w in CHAT_WORDS if w in t]

        # 1) 危险词且无安全动作词 → 直接拒绝（不进规划器）
        if dangers and not tasks:
            return RouteResult(INTENT_REJECT, 0.97,
                               f"命中危险词：{'、'.join(dangers)}", danger_words=dangers)

        # 2) 查询类
        if queries:
            return RouteResult(INTENT_QUERY, 0.9, f"查询类关键词：{queries[0]}",
                               danger_words=dangers)

        # 3) 闲聊（无任何动作词时才认定）
        if chats and not tasks:
            return RouteResult(INTENT_CHAT, 0.85, f"问候/闲聊：{chats[0]}")

        # 4) 任务：单步或多步
        clauses = split_clauses(t)
        action_clauses = [c for c in clauses if any(w in c for w in TASK_WORDS)]
        multi = len(action_clauses) >= 2
        if tasks or multi:
            conf = 0.92 if tasks else 0.6
            reason = "包含动作动词"
            if multi:
                reason += f"，拆出 {len(action_clauses)} 个动作子句（多步任务）"
            return RouteResult(INTENT_TASK, conf, reason, multi=multi, danger_words=dangers)

        # 5) 低置信度兜底：按闲聊处理（可触发 LLM 精修）
        result = RouteResult(INTENT_CHAT, 0.5, "未命中明确意图，按闲聊兜底")
        refined = self._refine_with_llm(t)
        return refined or result

    # ------------------------------------------------------------------
    def _refine_with_llm(self, text: str) -> Optional[RouteResult]:
        """低置信度时用 LLM 精修一次；任何异常都回退规则结果。安全词判定不受影响。"""
        if self.llm is None or not getattr(self.llm, "is_configured", lambda: False)():
            return None
        try:
            import json
            prompt = (
                "把用户输入分类为 chat/task/query 之一，只输出 JSON："
                '{"intent":"chat|task|query","confidence":0.0}。'
                f"用户输入：{text}"
            )
            raw = self.llm.chat("你是意图分类器", prompt, json_mode=True, max_tokens=32)
            data = json.loads(raw)
            intent = data.get("intent")
            if intent in (INTENT_CHAT, INTENT_TASK, INTENT_QUERY):
                conf = max(0.5, min(0.95, float(data.get("confidence", 0.7))))
                return RouteResult(intent, conf, "LLM 低置信度精修")
        except Exception:
            return None
        return None
