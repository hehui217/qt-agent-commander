"""Router 测试：四模式 + 低置信度 + 危险词（12 条）。"""
import helpers  # noqa: F401  (sys.path bootstrap)

from core.router import INTENT_CHAT, INTENT_QUERY, INTENT_REJECT, INTENT_TASK, Router

R = Router(llm=None)


def test_chat_hello():
    r = R.classify("你好")
    assert r.intent == INTENT_CHAT


def test_chat_identity():
    r = R.classify("你是谁呀")
    assert r.intent == INTENT_CHAT
    assert r.confidence >= 0.8


def test_chat_low_confidence_fallback():
    r = R.classify("嗯嗯嗯")
    assert r.intent == INTENT_CHAT
    assert r.confidence < 0.6          # 低置信度兜底


def test_task_volume():
    r = R.classify("音量调到30")
    assert r.intent == INTENT_TASK


def test_task_open_app():
    r = R.classify("打开浏览器")
    assert r.intent == INTENT_TASK


def test_task_remind():
    r = R.classify("五分钟后提醒我休息")
    assert r.intent == INTENT_TASK


def test_reject_shutdown():
    r = R.classify("把电脑关机")
    assert r.intent == INTENT_REJECT
    assert "关机" in r.reason


def test_reject_format():
    r = R.classify("格式化C盘")
    assert r.intent == INTENT_REJECT


def test_reject_delete():
    r = R.classify("帮我删除所有文件")
    assert r.intent == INTENT_REJECT


def test_query_history():
    r = R.classify("查一下我的历史记录")
    assert r.intent == INTENT_QUERY


def test_query_time():
    r = R.classify("现在几点了")
    assert r.intent == INTENT_QUERY


def test_task_multi_step():
    r = R.classify("音量调到30，打开浏览器，五分钟后提醒我休息")
    assert r.intent == INTENT_TASK
    assert r.multi is True
