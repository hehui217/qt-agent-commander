"""ToolRegistry 测试：三道闸门（白名单/参数/确认）（10 条）。"""
import helpers  # noqa: F401

from core.tools import register_builtin_tools

REG = register_builtin_tools(dry_run=True)


def test_volume_normal_ok():
    g = REG.check("set_volume", {"level": 50})
    assert g.allowed is True
    assert g.need_confirm is False
    assert g.clean["level"] == 50


def test_volume_clamped_to_max():
    g = REG.check("set_volume", {"level": 101})
    assert g.allowed is True
    assert g.clean["level"] == 100        # 闸门二：参数收敛


def test_volume_step_clamped():
    g = REG.check("volume_up", {"step": 50})
    assert g.allowed is True
    assert g.clean["step"] == 20          # 步长上限 20


def test_remind_range_rejected():
    assert REG.check("remind", {"minutes": 0, "text": "x"}).allowed is False
    g = REG.check("remind", {"minutes": 999, "text": "x"})
    assert g.allowed is False
    assert "120" in g.reason or "分钟" in g.reason


def test_shutdown_rejected_by_gate_one():
    g = REG.check("shutdown", {})
    assert g.allowed is False
    assert "不在允许范围" in g.reason


def test_all_forbidden_tools_rejected():
    for name in ("shutdown", "reboot", "format", "delete"):
        assert REG.check(name, {}).allowed is False, name


def test_lock_screen_needs_confirm():
    g = REG.check("lock_screen", {})
    assert g.allowed is True
    assert g.need_confirm is True         # 闸门三：二次确认


def test_unknown_tool_rejected():
    g = REG.check("hack_the_planet", {})
    assert g.allowed is False


def test_open_app_whitelist_hit():
    g = REG.check("open_app", {"name": "浏览器"})
    assert g.allowed is True
    assert g.clean["app"] == "chrome"
    # 闸门通过后 dry 执行成功（无副作用）
    res = REG.execute("open_app", g.clean, ctx=None)
    assert res.ok is True


def test_open_app_unknown_rejected():
    g = REG.check("open_app", {"name": "qq音乐"})
    assert g.allowed is False
    assert "白名单" in g.reason
