"""pytest 兼容入口：把项目根与 tests 目录加入 sys.path。

没有 pytest 时可直接 `python run_tests.py`（stdlib 运行器），结果一致。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)
