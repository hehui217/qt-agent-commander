"""Planner 测试：单步/多步/中文数字/偏好/越界/截断/JSON失败兜底（8 条）。"""
import helpers  # noqa: F401

from core.config import PREF_FOCUS_MINUTES
from core.planner import Planner
from core.tools import register_builtin_tools

from helpers import BadLLM, make_memory


def make_planner(memory=None, llm=None) -> Planner:
    return Planner(registry=register_builtin_tools(dry_run=True),
                   memory=memory, llm=llm)


def test_single_step_volume():
    plan = make_planner().plan("音量调到30")
    assert len(plan.steps) == 1
    assert plan.steps[0].tool == "set_volume"
    assert plan.steps[0].params["level"] == 30
    assert plan.unparsed == []


def test_multi_step_three_tasks():
    plan = make_planner().plan("音量调到30，打开浏览器，五分钟后提醒我休息")
    assert [s.tool for s in plan.steps] == ["set_volume", "open_app", "remind"]
    remind = plan.steps[2]
    assert remind.params["minutes"] == 5
    assert "休息" in remind.params["text"]


def test_chinese_number_remind():
    plan = make_planner().plan("十五分钟后提醒我喝水")
    assert plan.steps[0].tool == "remind"
    assert plan.steps[0].params["minutes"] == 15
    assert "喝水" in plan.steps[0].params["text"]


def test_preference_extraction():
    plan = make_planner().plan("我习惯25分钟专注")
    assert plan.steps[0].tool == "set_preference"
    assert plan.steps[0].params["key"] == PREF_FOCUS_MINUTES
    assert plan.steps[0].params["value"] == 25


def test_focus_uses_memory_preference():
    mem = make_memory()
    mem.set_preference(PREF_FOCUS_MINUTES, "25")
    plan = make_planner(memory=mem).plan("开始专注")
    assert plan.steps[0].tool == "remind"
    assert plan.steps[0].params["minutes"] == 25


def test_volume_clamped_with_note():
    plan = make_planner().plan("音量调到500")
    assert plan.steps[0].params["level"] == 100
    assert "上限" in plan.steps[0].note


def test_overlong_plan_truncated():
    plan = make_planner().plan("打开记事本，" * 10)
    assert len(plan.steps) <= 8            # PLAN_MAX_STEPS
    assert plan.truncated is True


def test_llm_bad_json_falls_back_to_rules():
    plan = make_planner(llm=BadLLM()).plan("音量调到30")
    # LLM 只对规则听不懂的子句生效；规则已解析 → 坏 JSON 不影响结果
    assert len(plan.steps) == 1
    assert plan.steps[0].tool == "set_volume"
    assert plan.steps[0].source == "rule"
