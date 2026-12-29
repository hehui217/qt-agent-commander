# qt-agent-commander

语音指令管家 —— Windows 桌面 Agent 核心层 + 本地语音（ASR/LLM/TTS）适配层。

输入一句话（文字或语音），Agent 走完 **路由 → 规划 → 执行 → 校验 → 记忆** 全链路，
把每一步决策实时画在时间线上，并用语音播报结果。

```text
「音量调到 30，然后打开记事本，五分钟后提醒我休息」
   └─ Router: task（多步） ─ Plan: 3 步 ─ Executor: 三道闸门逐个执行
      └─ Verifier: 用工具返回的真实数据拼回复 ─ Memory: 落库 ─ TTS: 播报
```

## 特性

- **四条铁律**（见 `core/__init__.py`）
  1. Router 只分类不执行；
  2. Planner 输出任务列表，LLM 只提议、代码校验；
  3. ToolRegistry 白名单 + 参数校验 + 二次确认，三道闸门；
  4. Verifier 校验执行结果，兜底结果不入历史。
- **零依赖核心**：`core/`、`tests/`、`run_tests.py` 全部使用 Python 标准库，装完 Python 就能跑。
- **危险操作绝对红线**：`shutdown / reboot / format / delete` 在闸门一直接拒绝，规则优先于 LLM。
- **可解释**：每次对话生成一条 `Trace`（路由/规划/工具/确认/校验节点 + 耗时），UI 只负责渲染。
- **降级兜底**：LLM / ASR / TTS 任一不可用时，自动退回规则解析与离线话术，不崩、不编造。

## 架构

```text
                    ┌─────────────────────────────────────────┐
  text ───────────► │ core/agent.py  Agent.handle_text()      │
                    └─────────────────────────────────────────┘
                          │
        ┌─────────────────┼──────────────────┬───────────────┐
        ▼                 ▼                  ▼               ▼
   core/router.py    core/planner.py   core/tools.py    core/executor.py
   意图四分类         多步任务拆解       ToolRegistry      按计划逐条执行
   chat/task/query   规则兜底+LLM提议   三道闸门          产出 StepOutcome
   reject                                                    │
        └─────────────────┬──────────────────┴───────────────┘
                          ▼
                    core/verifier.py ──► core/memory.py（偏好/历史/Trace）
                          │
                          ▼
                    adapters/  asr | llm | tts（可插拔，缺失即降级）
```

### 目录结构

```text
qt-agent-commander/
├── core/                  Agent 核心层（纯 Python，无 Qt 依赖）
│   ├── agent.py           门面：handle_text + 八状态机 + UI 回调
│   ├── router.py          意图分类（规则优先，低置信度才问 LLM）
│   ├── planner.py         多步拆解（中文数字、子句切分、LLM JSON 提议校验）
│   ├── tools.py           ToolRegistry 三道闸门 + 11 个内置工具 + 危险工具黑名单
│   ├── executor.py        按计划执行，失败不中断，产出 StepOutcome
│   ├── verifier.py        用工具返回的真实数据校正回复（数字以 data 为准）
│   ├── memory.py          偏好 / 提醒 / 历史，JSON 文件 + 锁，可换 sqlite
│   ├── trace.py           决策链数据结构（可序列化，UI 逐节点渲染）
│   └── config.py          白名单、参数边界、危险名单、可插拔服务配置
├── adapters/              本机语音链路（移植自 E:\AI-Assistant 真实链路）
│   ├── asr_adapter.py     whisper.cpp 识别 + sounddevice 录音（静音自动断句）
│   ├── llm_adapter.py     llama-server（OpenAI 兼容）→ Ollama 兜底 → None
│   └── tts_adapter.py     MiMo 在线 → Edge TTS → Piper 本地 → Windows SAPI
├── tests/                 41 个用例，stdlib 即可运行（不依赖 pytest）
├── run_tests.py           测试运行器
└── requirements.txt       仅 adapters / 系统工具的可选依赖
```

### 内置工具

| 工具 | 说明 | 风险 | 闸门 |
| --- | --- | --- | --- |
| `set_volume` / `volume_up` / `volume_down` | 系统音量（0~100，步长 ≤20） | low | 参数收敛 |
| `open_app` / `close_app` | 打开/关闭**白名单**应用 | low / medium | 白名单 |
| `remind` | 定时提醒（1~120 分钟） | low | 范围校验 |
| `screenshot` | 截取屏幕 | low | — |
| `cancel_task` | 取消提醒/专注任务 | low | ID 或关键词 |
| `lock_screen` | 锁屏 | medium | **二次确认** |
| `play_pause` | 播放/暂停媒体 | low | — |
| `set_preference` | 记住偏好（如专注时长） | low | 键值白名单 |
| `shutdown` / `reboot` / `format` / `delete` | 危险操作 | high | **闸门一永久拒绝** |

## 快速开始

### 跑测试（零依赖）

```powershell
cd qt-agent-commander
python run_tests.py
```

预期输出：`TOTAL 41  PASSED 41  FAILED 0` / `ALL GREEN`。
（装了 pytest 的话 `pytest tests/` 结果一致。）

### 在代码里用

```python
from core.agent import Agent
from core.tools import register_builtin_tools

agent = Agent(registry=register_builtin_tools(dry_run=True), data_dir="data")
agent.on_state = print                      # IDLE/LISTENING/ROUTING/... 八状态
agent.on_step = lambda ev, step: print(ev, step)   # 时间线节点增改
agent.on_confirm = lambda req, reply: reply(True)  # 二次确认（不接=默认拒绝）

result = agent.handle_text("音量调到 30，然后打开记事本")
print(result.reply)                         # 回复里的数字全部来自工具返回
for s in result.trace.steps:                # 完整决策链
    print(s.kind, s.title, s.detail, f"{s.duration_ms}ms")
agent.close()
```

`dry_run=True` 时不碰真实系统，只回显"已把音量调到 30"，便于测试与联调。

### 可选依赖（启用语音/系统工具时）

```powershell
pip install -r requirements.txt
```

| 能力 | 依赖 | 说明 |
| --- | --- | --- |
| 录音 / 播放 | `numpy` `sounddevice` | 16kHz mono 录音、WAV 播放 |
| 在线 TTS | `edge-tts` `miniaudio` | 零 Key |
| 本地 TTS | `piper-tts` | `zh_CN-huayan-medium.onnx` |
| 音量控制 | `pycaw` `comtypes` | 无依赖时回退 `nircmd`/注册表 |
| 截图 | `Pillow` | |
| SAPI 兜底 | `pywin32` | |

## 配置

`core/config.py` 提供默认值，`AppConfig.save()/load()` 走 JSON（UI 层可用 QSettings 持久化）。

| 段 | 关键默认值 |
| --- | --- |
| `llm` | `backend=auto`，llama-server 端口 `18089`（扫描 +10），Ollama `127.0.0.1:11434` / `qwen2.5:1.5b` |
| `asr` | `whisper-cli.exe` + `ggml-base.bin`，16kHz、静音 1.1s 断句、最长 12s |
| `tts` | `mimo` → `edge` → `piper` → `sapi` 四级降级，Edge 音色 `zh-CN-liaoning-XiaobeiNeural` |
| 通用 | `theme=dark`，`hotkey=ctrl+alt+v`，`PLAN_MAX_STEPS=8` |

本机模型路径默认指向 `E:\AI-Assistant\models\...`，按实际环境改 `AppConfig` 即可；
**全部服务缺失也能跑**（规则解析 + 离线话术兜底）。

## 安全设计

- **fail-closed 二次确认**：未接入 UI 或超时 180s，`Agent._confirm` 返回 `False`。
- **白名单**：应用名必须命中 `APP_WHITELIST`，模糊匹配也只在白名单内。
- **参数收敛**：音量越界自动夹到 `[0,100]` 并在回复里注明"已收敛"。
- **数字不许编**：回复中的数字只认工具返回的 `data`，与话术冲突时以 `data` 为准（`verifier.py`）。
- **兜底不入历史**：`fallback=True` 的对话不写入记忆，避免污染后续查询。

## 界面层

本仓库是**纯 Python 核心 + 语音适配层**，不含 Qt 代码；`Agent` 通过
`on_state / on_trace / on_step / on_confirm / on_reminder / on_card` 六个回调对接任意 UI
（回调可能在 worker 线程触发，Qt 侧请用信号转发）。
对应的 Qt/C++ 界面实现见同级目录 `agent-commander-cpp`。

## 许可

暂未声明许可证；如需开源发布请补充 `LICENSE`。
