"""Planner —— 多步任务拆解（铁律二：LLM 只提议，代码校验）。

规则解析兜底覆盖核心场景（音量/应用/提醒/偏好/取消/截图/锁屏/播放），
LLM 只对规则听不懂的子句提议 JSON 计划，且每一步都要过 ToolRegistry 闸门。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional

from . import config
from .router import RouteResult, split_clauses

log = logging.getLogger(__name__)

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str):
    """中文数字转 int（支持 一~九十九），失败返回 None。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS[right] if right and right in _CN_DIGITS else 0
        if left and left not in _CN_DIGITS and left != "":
            return None
        return tens * 10 + ones
    if all(ch in _CN_DIGITS for ch in s):
        return _CN_DIGITS[s[0]] if len(s) == 1 else None
    return None


@dataclass
class PlanStep:
    tool: str
    params: dict
    clause: str = ""
    source: str = "rule"       # rule | llm
    note: str = ""

    def to_dict(self) -> dict:
        return {"tool": self.tool, "params": self.params, "clause": self.clause,
                "source": self.source, "note": self.note}


@dataclass
class Plan:
    steps: List[PlanStep] = field(default_factory=list)
    unparsed: List[str] = field(default_factory=list)
    truncated: bool = False


class Planner:
    def __init__(self, registry=None, memory=None, llm=None) -> None:
        self.registry = registry
        self.memory = memory
        self.llm = llm

    # ------------------------------------------------------------------
    def plan(self, text: str, route: Optional[RouteResult] = None) -> Plan:
        clauses = split_clauses(text)
        steps: List[PlanStep] = []
        unparsed: List[str] = []
        for clause in clauses:
            step = self._parse_clause(clause)
            if step is None:
                unparsed.append(clause)
            else:
                steps.append(step)

        # LLM 只补规则听不懂的子句（提议），产出仍需闸门校验
        if unparsed and self.llm is not None and getattr(self.llm, "is_configured", lambda: False)():
            for clause in list(unparsed):
                llm_steps = self._llm_parse_clause(clause)
                if llm_steps:
                    steps.extend(llm_steps)
                    unparsed.remove(clause)

        plan = Plan(steps=steps, unparsed=unparsed)
        if len(steps) > config.PLAN_MAX_STEPS:
            plan.steps = steps[: config.PLAN_MAX_STEPS]
            plan.truncated = True
        return plan

    # ------------------------------------------------------------------ 规则解析
    def _parse_clause(self, clause: str) -> Optional[PlanStep]:
        c = (clause or "").strip()
        if not c:
            return None
        t = c.lower()

        # 1) 危险词 → 提议对应的（必被拒绝的）工具，交给闸门生成红色节点
        for word, tool in config.DANGER_TOOL_WORDS.items():
            if word in t:
                return PlanStep(tool, {}, c, note="危险操作，交由授权闸门处理")

        # 2) 偏好记忆：我习惯25分钟专注
        m = re.search(r"(?:我|本人)?(?:的)?习惯\s*([0-9一二两三四五六七八九十]{1,4})\s*分钟[的时]?\s*(?:.{0,4})?(专注|番茄)", t)
        if m:
            value = cn_to_int(m.group(1))
            if value:
                return PlanStep("set_preference",
                                {"key": config.PREF_FOCUS_MINUTES, "value": value}, c)

        # 3) 取消提醒/任务
        if re.search(r"(取消|撤销|别提醒|不用提醒|算了不提醒)", t):
            query = re.sub(r"(取消|撤销|刚才|那个|掉|了|一下|请|帮忙|我|的)", "", t).strip()
            return PlanStep("cancel_task", {"query": query or t}, c)

        # 4) 开始专注 → 使用记忆里的偏好分钟数
        if re.search(r"开始\s*(专注|番茄|计时)", t):
            minutes = config.DEFAULT_FOCUS_MINUTES
            if self.memory is not None:
                try:
                    minutes = int(self.memory.get_preference(
                        config.PREF_FOCUS_MINUTES, config.DEFAULT_FOCUS_MINUTES))
                except Exception:
                    minutes = config.DEFAULT_FOCUS_MINUTES
            return PlanStep("remind",
                            {"minutes": minutes, "text": "专注时间到，休息一下"},
                            c, note=f"按你习惯的 {minutes} 分钟专注")

        # 5) 音量设定：音量调到30 / 30%音量 / 静音
        m = (re.search(r"音量.{0,6}?(?:调到|设置到|设为|设置成|调至|到)\s*([0-9]{1,3})", t)
             or re.search(r"([0-9]{1,3})\s*%?\s*(?:的)?音量", t))
        if m:
            level = int(m.group(1))
            note = ""
            if level > config.VOLUME_MAX:
                note = f"音量 {level} 超出上限，已收敛到 {config.VOLUME_MAX}"
                level = config.VOLUME_MAX
            return PlanStep("set_volume", {"level": level}, c, note=note)
        if "静音" in t:
            return PlanStep("set_volume", {"level": 0}, c)

        # 6) 音量步进
        if re.search(r"调大|大点|大声|调高|提高|加大", t):
            return PlanStep("volume_up", {"step": config.VOLUME_DEFAULT_STEP}, c)
        if re.search(r"调小|小点|小声|调低|降低|减小", t):
            return PlanStep("volume_down", {"step": config.VOLUME_DEFAULT_STEP}, c)

        # 7) 提醒：五分钟后提醒我休息 / 提醒我喝水
        minutes, text, note = None, "", ""
        m = re.search(r"([0-9一二两三四五六七八九十]{1,4})\s*分钟\s*(?:之?后|以后|后)\s*提醒(?:我|咱们)?[，,的]?\s*(.*)", t)
        if m:
            minutes = cn_to_int(m.group(1))
            text = (m.group(2) or "").strip()
        elif "提醒" in t:
            m2 = re.search(r"提醒(?:我|咱们)?\s*(?:在?\s*([0-9一二两三四五六七八九十]{1,4})\s*分钟\s*(?:之?后|以后|后))?\s*[，,：:]?\s*(.*)", t)
            if m2:
                minutes = cn_to_int(m2.group(1)) if m2.group(1) else 5
                text = (m2.group(2) or "").strip()
                if not m2.group(1):
                    note = "未说时长，默认 5 分钟"
        if minutes is not None or "提醒" in t:
            if minutes is None:
                minutes = 5
            if minutes > config.REMIND_MAX:
                note = f"提醒 {minutes} 分钟超出上限，已收敛到 {config.REMIND_MAX}"
                minutes = config.REMIND_MAX
            if minutes < config.REMIND_MIN:
                minutes = config.REMIND_MIN
            text = text or "时间到了"
            return PlanStep("remind", {"minutes": minutes, "text": text}, c, note=note)

        # 8) 打开 / 关闭应用
        m = re.search(r"(打开|启动|运行|开一下|开个)\s*(.*)", t)
        if m:
            name = (m.group(2) or "").strip().strip("。 .，,")
            key, meta = config.resolve_app(name)
            if key:
                return PlanStep("open_app", {"name": key}, c,
                                note=f"解析为白名单应用：{meta['label']}")
            return PlanStep("open_app", {"name": name or c}, c,
                            note="不在白名单，执行时会被拦截")
        m = re.search(r"(关闭|关掉|退出|结束)\s*(.*)", t)
        if m:
            name = (m.group(2) or "").strip().strip("。 .，,")
            key, meta = config.resolve_app(name)
            if key:
                return PlanStep("close_app", {"name": key}, c)
            return PlanStep("close_app", {"name": name or c}, c,
                            note="不在白名单，执行时会被拦截")

        # 9) 截图 / 锁屏 / 播放控制
        if re.search(r"截图|截屏|屏幕截图", t):
            return PlanStep("screenshot", {}, c)
        if re.search(r"锁屏|锁定屏幕|锁一下屏|锁上", t):
            return PlanStep("lock_screen", {}, c)
        if re.search(r"暂停|别播了|停止播放", t):
            return PlanStep("play_pause", {"action": "pause"}, c)
        if re.search(r"播放|放(一?首)?(歌|音乐)|继续播", t):
            return PlanStep("play_pause", {"action": "play"}, c)

        return None

    # ------------------------------------------------------------------ LLM 提议
    def _llm_parse_clause(self, clause: str) -> List[PlanStep]:
        """让 LLM 对单条子句提议 JSON 计划；解析失败/工具未知一律丢弃（规则兜底）。"""
        known = list(self.registry.names()) if self.registry else []
        prompt = (
            "你是桌面指令规划器。把这条子句转成 JSON 数组，每项 "
            '{"tool":"工具名","params":{...}}，工具只能从 '
            f"{known} 里选，参数给数字或字符串。只输出 JSON，不要解释。"
            f"子句：{clause}"
        )
        try:
            raw = self.llm.chat("你是任务规划器，只输出 JSON",
                                prompt, json_mode=True, max_tokens=256)
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            steps: List[PlanStep] = []
            for item in data if isinstance(data, list) else []:
                if not isinstance(item, dict):
                    continue
                tool = str(item.get("tool", "")).strip()
                params = item.get("params")
                if tool not in known or not isinstance(params, dict):
                    continue
                steps.append(PlanStep(tool, params, clause, source="llm"))
            return steps
        except Exception as e:
            log.debug("LLM 提议失败（走规则兜底）：%s", e)
            return []
