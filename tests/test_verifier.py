"""Verifier 测试：汇总/部分成功/拒绝/数字纠偏/兜底不入历史（6 条）。"""
import helpers  # noqa: F401

from core.executor import StepOutcome
from core.planner import PlanStep
from core.verifier import Verifier

from helpers import make_memory

V = Verifier()


def outcome(tool, status, message="", data=None, params=None) -> StepOutcome:
    return StepOutcome(step=PlanStep(tool, params or {}, ""),
                       status=status, message=message, data=data or {})


def test_all_ok_summary():
    outs = [
        outcome("set_volume", "ok", "音量已调到 30", {"level": 30, "note": ""}),
        outcome("remind", "ok", "5 分钟后提醒：休息",
                {"minutes": 5, "text": "休息", "task_id": "t1"}),
    ]
    r = V.verify(outs)
    assert r.ok is True and r.fallback is False
    assert "都办好了" in r.reply
    assert "30" in r.reply and "5 分钟后提醒：休息" in r.reply


def test_partial_success_report():
    outs = [
        outcome("open_app", "ok", "Chrome 浏览器 已启动",
                {"app": "chrome", "label": "Chrome 浏览器"}),
        outcome("shutdown", "rejected", "", {}, {}),
    ]
    outs[1].error = "『关机』不在允许范围"
    r = V.verify(outs)
    assert r.ok is True and r.fallback is False
    assert "部分成功" in r.reply
    assert "已启动" in r.reply
    assert "不在允许范围" in r.reply


def test_all_rejected_refusal():
    outs = [outcome("shutdown", "rejected", "", {}, {})]
    outs[0].error = "『关机』不在允许范围"
    r = V.verify(outs)
    assert r.ok is False
    assert r.fallback is False            # 明确拒绝不是兜底
    assert "已拒绝" in r.reply


def test_number_correction_from_tool_data():
    # 工具消息说 80，返回数据是 100 → 以返回为准（数字纠偏）
    outs = [outcome("set_volume", "ok", "音量已调到 80",
                    {"level": 100, "note": ""})]
    r = V.verify(outs)
    assert "100" in r.reply
    assert "80" not in r.reply
    assert r.details[0]["verified"] is False
    assert "纠偏" in r.details[0]["note"]


def test_all_fail_is_fallback():
    outs = [outcome("set_volume", "fail", "", {}, {})]
    outs[0].error = "执行失败"
    r = V.verify(outs)
    assert r.fallback is True
    assert "抱歉" in r.reply


def test_fallback_not_in_history():
    mem = make_memory()
    outs = [outcome("set_volume", "fail", "", {}, {})]
    outs[0].error = "执行失败"
    v = V.verify(outs)
    assert v.fallback is True
    assert mem.add_history("q", v.reply, {}, fallback=v.fallback) is None  # 兜底不入历史
    assert mem.add_history("q2", "正常回复", {}, fallback=False) is not None
    assert mem.history_count() == 1
