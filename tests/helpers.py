"""测试公共设施：路径引导 + 构造器。不依赖 pytest（stdlib 即可跑）。"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.agent import Agent                      # noqa: E402
from core.memory import Memory                    # noqa: E402
from core.tools import register_builtin_tools     # noqa: E402


def make_memory(tmp_dir: str = None) -> Memory:
    # 沙箱禁止写 C 盘临时目录：测试临时文件一律放工作区内
    base = tmp_dir or os.path.join(ROOT, ".test-tmp")
    os.makedirs(base, exist_ok=True)
    import tempfile
    d = tempfile.mkdtemp(prefix="mem-", dir=base)
    return Memory(os.path.join(d, "agent.db"))


def make_agent(memory: Memory = None, llm=None, registry=None, data_dir: str = None) -> Agent:
    base = os.path.join(ROOT, ".test-tmp")
    os.makedirs(base, exist_ok=True)
    import tempfile
    data_dir = data_dir or tempfile.mkdtemp(prefix="agent-", dir=base)
    return Agent(
        registry=registry or register_builtin_tools(dry_run=True),
        memory=memory or Memory(os.path.join(data_dir, "agent.db")),
        llm=llm, tts=None, asr=None, data_dir=data_dir,
    )


class BadLLM:
    """配置了但永远输出坏 JSON 的假 LLM（测代码校验兜底）。"""
    mode = "fake"

    def is_configured(self):
        return True

    def chat(self, system, user, json_mode=False, max_tokens=None):
        return "这不是JSON输出"


class FakeRegistryWrapper:
    """占位：测试需要自定义工具时继承 ToolRegistry 自行组装。"""
