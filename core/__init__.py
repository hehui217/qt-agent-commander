"""核心 Agent 层：Router -> Planner -> ToolRegistry -> Executor -> Verifier -> Memory。

四条铁律：
1. Router 只分类不执行；
2. Planner 输出任务列表，LLM 只提议，代码校验；
3. ToolRegistry 白名单 + 参数校验 + 二次确认，三道闸门；
4. Verifier 校验执行结果，兜底不入历史。
"""
