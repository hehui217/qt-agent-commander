"""Verifier —— 校验执行结果并汇总回复（铁律四：兜底不入历史）。

关键规则：回复里的数字只允许来自工具返回的 data 字段；
发现消息数字与 data 不一致时以 data 为准（数字纠偏）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List

from .executor import StepOutcome

_NUM_RE = re.compile(r"\d+")


@dataclass
class VerifyResult:
    reply: str
    ok: bool = False                # 是否存在实质成功
    fallback: bool = False          # True=兜底话术，不入历史
    details: List[dict] = field(default_factory=list)


# 工具返回 data -> 回复短语（数字只从 data 取）
def _phrase(outcome: StepOutcome) -> str:
    d = outcome.data or {}
    tool = outcome.step.tool
    if tool == "set_volume":
        s = f"音量已调到 {d.get('level')}"
        if d.get("note"):
            s += f"（{d['note']}）"
        return s
    if tool in ("volume_up", "volume_down"):
        return f"音量已{'调大' if tool == 'volume_up' else '调小'} {d.get('step', '')}".strip()
    if tool == "open_app":
        return f"{d.get('label', '应用')} 已启动"
    if tool == "close_app":
        return f"{d.get('label', '应用')} 已关闭"
    if tool == "remind":
        return f"{d.get('minutes')} 分钟后提醒：{d.get('text', '')}".strip()
    if tool == "cancel_task":
        return f"提醒 {d.get('task_id', '')} 已取消".strip()
    if tool == "screenshot":
        return "截图已保存"
    if tool == "lock_screen":
        return "已锁屏"
    if tool == "play_pause":
        return "已切换播放/暂停"
    if tool == "set_preference":
        if d.get("key") == "focus_minutes":
            return f"已记住你的习惯：专注 {d.get('value', '')} 分钟"
        return f"已记住：{d.get('key', '')} = {d.get('value', '')}"
    return outcome.message or f"{tool} 完成"


class Verifier:
    """校验每一步，聚合为一句如实回复 + 是否兜底。"""

    def verify(self, outcomes: List[StepOutcome], unparsed: List[str] = None) -> VerifyResult:
        unparsed = unparsed or []
        details = [self._check(o) for o in outcomes]

        ok_list = [o for o in outcomes if o.status == "ok"]
        fail_list = [o for o in outcomes if o.status == "fail"]
        rejected_list = [o for o in outcomes if o.status == "rejected"]
        refused_list = [o for o in outcomes if o.status == "refused"]

        # ---- 全部被拒绝：安全拒绝话术（不算兜底）----
        if outcomes and not ok_list and len(rejected_list) == len(outcomes):
            reply = "已拒绝：" + "；".join(o.error for o in rejected_list) + "。"
            return VerifyResult(reply=reply, ok=False, fallback=False, details=details)

        # ---- 全部在确认中被取消：如实告知（不算兜底）----
        if outcomes and not ok_list and not fail_list and len(refused_list) == len(outcomes):
            reply = ("已按你的要求取消：" +
                     "；".join(o.message for o in refused_list) + "。")
            return VerifyResult(reply=reply, ok=False, fallback=False, details=details)

        # ---- 全部失败（执行错误/全取消）→ 兜底 ----
        if outcomes and not ok_list and not rejected_list:
            reasons = "；".join(
                [f"『{o.step.tool}』{o.error}" for o in fail_list]
                + [f"『{o.step.tool}』你取消了" for o in refused_list]
            )
            reply = (f"抱歉，这几件事都没办成：{reasons}。"
                     "你可以试试：「音量调到 50」「打开记事本」「十分钟后提醒我喝水」。")
            return VerifyResult(reply=reply, ok=False, fallback=True, details=details)

        # ---- 部分成功 / 全部成功 ----
        ok_parts = [_phrase(o) for o in ok_list]
        bad_parts = []
        for o in fail_list:
            bad_parts.append(f"『{o.step.tool}』没做成——{o.error}")
        for o in rejected_list:
            bad_parts.append(f"『{o.step.tool}』没做——{o.error}")
        for o in refused_list:
            bad_parts.append(o.message or f"『{o.step.tool}』你取消了")

        if len(ok_list) == len(outcomes):
            reply = "都办好了：" + "；".join(ok_parts) + "。"
        else:
            reply = "部分成功：" + "；".join(ok_parts) + "。" + "另外，" + "；".join(bad_parts) + "。"

        if unparsed:
            reply += "另外，" + "、".join(f"『{u}』这句我没听懂" for u in unparsed) + "。"
        return VerifyResult(reply=reply, ok=bool(ok_list), fallback=False, details=details)

    # ------------------------------------------------------------------
    def _check(self, o: StepOutcome) -> dict:
        """单步校验：状态、数字一致性（以工具返回 data 为准）。"""
        item = {"tool": o.step.tool, "status": o.status, "verified": True, "note": ""}
        if o.status != "ok":
            return item
        claimed = {int(x) for x in _NUM_RE.findall(o.message or "")}
        allowed = set()
        for v in (o.data or {}).values():
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                allowed.add(int(v))
            elif isinstance(v, str) and _NUM_RE.fullmatch(v.strip()):
                allowed.add(int(v.strip()))
        bad = claimed - allowed
        if bad:
            item["verified"] = False
            item["note"] = f"数字纠偏：消息中 {sorted(bad)} 与工具返回不符，以返回为准"
        return item
