"""stdlib 测试运行器：发现 tests/test_*.py 里的 test_* 函数并逐个执行。

与 pytest 结果一致（函数名即用例，assert 即断言）；exit 1 表示有失败。
"""
import importlib.util
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))


def main() -> int:
    tests_dir = os.path.join(ROOT, "tests")
    modules = sorted(f for f in os.listdir(tests_dir)
                     if f.startswith("test_") and f.endswith(".py"))
    total = passed = failed = 0
    failures = []
    for mod_name in modules:
        path = os.path.join(tests_dir, mod_name)
        spec = importlib.util.spec_from_file_location(mod_name[:-3], path)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            failed += 1
            failures.append((mod_name, "<import>", traceback.format_exc()))
            continue
        fns = [(n, f) for n, f in vars(module).items()
               if n.startswith("test_") and callable(f)]
        print(f"\n== {mod_name} ({len(fns)} cases) ==")
        for name, fn in fns:
            total += 1
            try:
                fn()
                passed += 1
                print(f"  PASS {name}")
            except Exception:
                failed += 1
                tb = traceback.format_exc()
                failures.append((mod_name, name, tb))
                print(f"  FAIL {name}")
    print("\n" + "=" * 56)
    print(f"TOTAL {total}  PASSED {passed}  FAILED {failed}")
    if failures:
        print("\n---- failure details ----")
        for mod, name, tb in failures:
            print(f"\n[{mod}] {name}\n{tb}")
        return 1
    print("ALL GREEN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
