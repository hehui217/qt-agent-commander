"""Agent 集成测试：单步/多步/危险拒绝/二次确认/降级（5 条）。"""
import helpers  # noqa: F401

from core.trace import KIND_PLAN, KIND_ROUTE, KIND_TOOL, KIND_VERIFY

from helpers import make_agent


def test_single_step_task():
    agent = make_agent()
    r = agent.handle_text("音量调到30")
    assert "30" in r.reply
    assert r.outcomes and r.outcomes[0].status == "ok"
    kinds = [s.kind for s in r.trace.steps]
    assert kinds == [KIND_ROUTE, KIND_PLAN, KIND_TOOL, KIND_VERIFY]
    assert r.fallback is False


def test_multi_step_three_tasks():
    agent = make_agent()
    r = agent.handle_text("音量调到30，打开浏览器，五分钟后提醒我休息")
    tool_nodes = [s for s in r.trace.steps if s.kind == KIND_TOOL]
    assert len(tool_nodes) == 3
    assert all(o.status == "ok" for o in r.outcomes)
    assert "30" in r.reply and "休息" in r.reply


def test_danger_rejected_partial_success():
    agent = make_agent()
    r = agent.handle_text("打开浏览器，把电脑关机")
    assert [o.status for o in r.outcomes] == ["ok", "rejected"]
    assert "不在允许范围" in r.reply
    assert "已启动" in r.reply            # 打开的照常成功
    assert r.fallback is False            # 部分成功是如实报告，不是兜底


def test_confirm_gate_accept_and_refuse():
    agent = make_agent()
    # 拒绝路径：fail-closed，界面不在/用户点否 → 不执行
    agent.on_confirm = lambda request, responder: responder(False)
    r1 = agent.handle_text("锁屏")
    assert r1.outcomes[0].status == "refused"
    assert "取消" in r1.reply
    # 确认路径：用户点是 → 执行
    agent.on_confirm = lambda request, responder: responder(True)
    assert agent.registry.check("lock_screen", {}).need_confirm is True
    r2 = agent.handle_text("锁屏")
    assert r2.outcomes[0].status == "ok"
    assert "锁屏" in r2.reply


def test_chat_degrade_without_llm():
    agent = make_agent(llm=None)          # llm 不可用 → 离线话术兜底
    r = agent.handle_text("你好")
    assert r.reply
    assert r.fallback is False            # 闲聊模板是正常回复，不是兜底话术
    kinds = [s.kind for s in r.trace.steps]
    assert kinds == [KIND_ROUTE, "chat", KIND_VERIFY]
