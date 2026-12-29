"""tools.py —— ToolRegistry：三道闸门 + 内置工具实现。

闸门一：白名单授权（未知/高危工具直接拒绝）
闸门二：参数校验（类型、范围、收敛，附 note 说明）
闸门三：二次确认（need_confirm 的工具必须经用户确认）

纯 Python 可单测：check() 不产生任何副作用，run() 才触碰系统。
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, Optional, Tuple

from . import config

RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"


@dataclass
class ToolResult:
    ok: bool
    message: str = ""
    data: dict = field(default_factory=dict)
    error: str = ""


@dataclass
class GateResult:
    allowed: bool
    need_confirm: bool = False
    clean: dict = field(default_factory=dict)
    reason: str = ""
    tool: Optional["Tool"] = None


@dataclass
class Tool:
    name: str
    description: str
    risk: str = RISK_LOW
    need_confirm: bool = False
    validate: Callable[[dict], Tuple[bool, dict, str]] = lambda p: (True, dict(p or {}), "")
    run: Optional[Callable[[dict, object], ToolResult]] = None


class ReminderService:
    """提醒调度：threading.Timer 封装，支持按任务 ID 取消。"""

    def __init__(self) -> None:
        self._timers: Dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def schedule(self, task_id: str, minutes: float, on_fire: Callable[[], None]) -> threading.Timer:
        timer = threading.Timer(max(0.0, minutes * 60.0), on_fire)
        timer.daemon = True
        with self._lock:
            self._timers[task_id] = timer
        timer.start()
        return timer

    def cancel(self, task_id: str) -> bool:
        with self._lock:
            timer = self._timers.pop(task_id, None)
        if timer is None:
            return False
        timer.cancel()
        return True

    def active_ids(self) -> list:
        with self._lock:
            return list(self._timers.keys())


# ================================================================ 参数校验器

def _clamp(value: int, lo: int, hi: int) -> Tuple[int, str]:
    if value < lo:
        return lo, f"已收敛到下限 {lo}"
    if value > hi:
        return hi, f"已收敛到上限 {hi}"
    return value, ""


def validate_volume(p: dict) -> Tuple[bool, dict, str]:
    level = p.get("level")
    if not isinstance(level, (int, float)) or isinstance(level, bool):
        return False, {}, "缺少音量数值"
    level, note = _clamp(int(level), config.VOLUME_MIN, config.VOLUME_MAX)
    return True, {"level": level, "note": note}, ""


def validate_step(p: dict) -> Tuple[bool, dict, str]:
    step = p.get("step", config.VOLUME_DEFAULT_STEP)
    if not isinstance(step, (int, float)) or isinstance(step, bool):
        step = config.VOLUME_DEFAULT_STEP
    step, _ = _clamp(int(step), 1, config.VOLUME_STEP_MAX)
    return True, {"step": step}, ""


def validate_remind(p: dict) -> Tuple[bool, dict, str]:
    minutes = p.get("minutes")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
        return False, {}, "缺少提醒时长（分钟）"
    minutes = int(minutes)
    if minutes < config.REMIND_MIN or minutes > config.REMIND_MAX:
        return False, {}, f"提醒时长需在 {config.REMIND_MIN}~{config.REMIND_MAX} 分钟之间"
    text = str(p.get("text") or "时间到了").strip()
    return True, {"minutes": minutes, "text": text}, ""


def validate_app(p: dict) -> Tuple[bool, dict, str]:
    key, meta = config.resolve_app(str(p.get("name", "")))
    if key is None:
        return False, {}, f"『{p.get('name', '')}』不在应用白名单"
    return True, {"app": key, "label": meta["label"]}, ""


def validate_cancel(p: dict) -> Tuple[bool, dict, str]:
    task_id = str(p.get("task_id") or "").strip()
    query = str(p.get("query") or "").strip()
    if not task_id and not query:
        return False, {}, "缺少要取消的任务 ID 或描述"
    return True, {"task_id": task_id, "query": query}, ""


def validate_preference(p: dict) -> Tuple[bool, dict, str]:
    key = str(p.get("key") or "").strip()
    value = p.get("value")
    if key != config.PREF_FOCUS_MINUTES:
        return False, {}, f"不支持的偏好键：{key}"
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False, {}, "偏好值必须是数字"
    value, _ = _clamp(int(value), 1, 180)
    return True, {"key": key, "value": value}, ""


def validate_empty(p: dict) -> Tuple[bool, dict, str]:
    return True, {}, ""


# ================================================================ 系统执行器（Windows）

def _press_key(vk: int, times: int = 1) -> None:
    try:
        import ctypes
        keybd = ctypes.windll.user32.keybd_event
        for _ in range(max(0, times)):
            keybd(vk, 0, 0, 0)
            keybd(vk, 0, 2, 0)  # KEYEVENTF_KEYUP
            time.sleep(0.01)
    except Exception:
        pass


def _apply_volume(level: int) -> bool:
    """优先 pycaw 精确控制；不可用时退化为媒体键模拟（2%/步）。"""
    try:
        from ctypes import POINTER, cast
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume  # type: ignore
        from comtypes import CLSCTX_ALL  # type: ignore
        device = AudioUtilities.GetSpeakers()
        interface = device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume = cast(interface, POINTER(IAudioEndpointVolume))
        volume.SetMasterVolumeLevelScalar(level / 100.0, None)
        return True
    except Exception:
        try:
            _press_key(0xAE, 50)          # VOLUME_DOWN x50 -> 归零
            _press_key(0xAF, level // 2)  # VOLUME_UP   xN -> 目标
            return True
        except Exception:
            return False


def run_set_volume(p: dict, ctx) -> ToolResult:
    level = int(p["level"])
    applied = _apply_volume(level)
    msg = f"音量已调到 {level}"
    if p.get("note"):
        msg += f"（{p['note']}）"
    return ToolResult(True, msg, {"level": level, "applied": applied, "note": p.get("note", "")})


def _make_step_run(direction: int):
    def run(p: dict, ctx) -> ToolResult:
        step = int(p.get("step", config.VOLUME_DEFAULT_STEP))
        applied = _apply_volume_step(direction, step)
        word = "调大" if direction > 0 else "调小"
        return ToolResult(True, f"音量已{word} {step}",
                          {"step": step, "direction": direction, "applied": applied})
    return run


def _apply_volume_step(direction: int, step: int) -> bool:
    try:
        _press_key(0xAF if direction > 0 else 0xAE, step)
        return True
    except Exception:
        return False


def run_open_app(p: dict, ctx) -> ToolResult:
    key, meta = config.resolve_app(str(p.get("name", "")))
    if key is None:
        return ToolResult(False, error=f"『{p.get('name')}』不在应用白名单")
    for cand in meta["candidates"]:
        try:
            subprocess.Popen(
                [cand],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
            return ToolResult(True, f"{meta['label']} 已启动",
                              {"app": key, "label": meta["label"]})
        except Exception:
            continue
    return ToolResult(False, error=f"找不到 {meta['label']} 的可执行文件")


def run_close_app(p: dict, ctx) -> ToolResult:
    key, meta = config.resolve_app(str(p.get("name", "")))
    if key is None:
        return ToolResult(False, error=f"『{p.get('name')}』不在应用白名单")
    procs = config.PROCESS_NAMES.get(key) or []
    if not procs:
        return ToolResult(False, error=f"{meta['label']} 不允许结束（系统关键进程）")
    killed = []
    for proc in procs:
        try:
            r = subprocess.run(["taskkill", "/F", "/IM", proc],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                killed.append(proc)
        except Exception:
            continue
    if not killed:
        return ToolResult(False, error=f"{meta['label']} 未在运行或无法结束")
    return ToolResult(True, f"已关闭 {meta['label']}", {"app": key, "killed": killed})


def run_remind(p: dict, ctx) -> ToolResult:
    minutes = int(p["minutes"])
    text = str(p["text"])
    task_id = f"task-{int(time.time() * 1000) % 100000000}-{ctx.next_seq()}"
    ctx.memory.add_task({"id": task_id, "tool": "remind", "minutes": minutes,
                         "text": text, "status": "active"})

    def _fire():
        try:
            ctx.memory.update_task_status(task_id, "fired")
        except Exception:
            pass
        try:
            ctx.on_remind(text, task_id)
        except Exception:
            pass

    ctx.reminders.schedule(task_id, minutes, _fire)
    return ToolResult(True, f"{minutes} 分钟后提醒：{text}",
                      {"task_id": task_id, "minutes": minutes, "text": text})


def run_cancel_task(p: dict, ctx) -> ToolResult:
    task_id = str(p.get("task_id") or "").strip()
    if not task_id and p.get("query"):
        task = ctx.memory.find_task(str(p["query"]))
        if task is None:
            # 「刚才那个提醒」语义：找不到描述匹配时回退到最近的活动任务
            active = ctx.memory.active_tasks()
            task = active[0] if active else None
        task_id = task["id"] if task else ""
    if not task_id:
        return ToolResult(False, error="没有找到对应的提醒任务")
    if not ctx.reminders.cancel(task_id):
        return ToolResult(False, error=f"任务 {task_id} 已结束或不存在")
    try:
        ctx.memory.update_task_status(task_id, "cancelled")
    except Exception:
        pass
    return ToolResult(True, f"已取消提醒 {task_id}", {"task_id": task_id})


def run_screenshot(p: dict, ctx) -> ToolResult:
    shot_dir = os.path.join(str(ctx.data_dir), "screenshots")
    os.makedirs(shot_dir, exist_ok=True)
    path = os.path.join(shot_dir, time.strftime("%Y%m%d_%H%M%S") + ".png")
    try:
        from PIL import ImageGrab  # type: ignore
        ImageGrab.grab().save(path)
    except Exception:
        try:
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
                "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
                "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
                "$g=[System.Drawing.Graphics]::FromImage($bmp);"
                "$g.CopyFromScreen($b.Left,$b.Top,0,0,$bmp.Size);"
                f"$bmp.Save('{path}');"
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, text=True, timeout=20)
            if r.returncode != 0 or not os.path.exists(path):
                return ToolResult(False, error="截图失败")
        except Exception as e:
            return ToolResult(False, error=f"截图失败：{e}")
    return ToolResult(True, f"截图已保存 {os.path.basename(path)}", {"path": path})


def run_lock_screen(p: dict, ctx) -> ToolResult:
    try:
        import ctypes
        ctypes.windll.user32.LockWorkStation()
        return ToolResult(True, "已锁屏", {})
    except Exception as e:
        return ToolResult(False, error=f"锁屏失败：{e}")


def run_play_pause(p: dict, ctx) -> ToolResult:
    _press_key(0xB3, 1)  # VK_MEDIA_PLAY_PAUSE
    action = str(p.get("action") or "toggle")
    return ToolResult(True, "已切换播放/暂停", {"action": action})


def run_set_preference(p: dict, ctx) -> ToolResult:
    key, value = p["key"], int(p["value"])
    ctx.memory.set_preference(key, str(value))
    return ToolResult(True, f"已记住：{key.replace('_', ' ')} {value} 分钟",
                      {"key": key, "value": value})


def run_forbidden(p: dict, ctx) -> ToolResult:
    # 闸门一直接拒绝，正常到不了这里；兜底返回拒绝
    return ToolResult(False, error="不在允许范围")


# ================================================================ 干跑执行器（测试/冒烟用）

def _dry_runner(message_tpl: str, data_keys: list):
    """生成无副作用的回显 run：消息与 data 只来自干净参数，供测试/冒烟使用。"""
    def run(p: dict, ctx) -> ToolResult:
        try:
            msg = message_tpl.format(**p)
        except Exception:
            msg = message_tpl
        data = {k: p[k] for k in data_keys if k in p}
        return ToolResult(True, msg, data)
    return run


# ================================================================ 注册表

class ToolRegistry:
    """三道闸门：check() 校验授权与参数，execute() 才真正执行。"""

    def __init__(self) -> None:
        self._tools: Dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)

    def names(self) -> list:
        return sorted(self._tools.keys())

    def check(self, name: str, params: Optional[dict]) -> GateResult:
        # ---- 闸门一：白名单授权 ----
        tool = self._tools.get(name)
        if tool is None:
            return GateResult(False, reason=f"未知工具 {name}")
        if tool.risk == RISK_HIGH or name in config.FORBIDDEN_TOOLS:
            return GateResult(False, reason=f"『{tool.description}』不在允许范围", tool=tool)
        # ---- 闸门二：参数校验 ----
        ok, clean, err = tool.validate(params or {})
        if not ok:
            return GateResult(False, reason=err, tool=tool)
        # ---- 闸门三：二次确认 ----
        if tool.need_confirm or name in config.CONFIRM_TOOLS:
            return GateResult(True, need_confirm=True, clean=clean, tool=tool)
        return GateResult(True, clean=clean, tool=tool)

    def execute(self, name: str, clean_params: dict, ctx) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None or tool.run is None:
            return ToolResult(False, error=f"工具 {name} 不可执行")
        return tool.run(clean_params, ctx)


def register_builtin_tools(registry: Optional[ToolRegistry] = None,
                           dry_run: bool = False) -> ToolRegistry:
    """注册全部内置工具。dry_run=True 时替换为无副作用回显（测试/冒烟）。"""
    reg = registry or ToolRegistry()

    def T(name, desc, risk, confirm, validate, run_live, run_dry=None):
        reg.register(Tool(name=name, description=desc, risk=risk, need_confirm=confirm,
                          validate=validate,
                          run=run_dry if (dry_run and run_dry) else run_live))

    T("set_volume", "调节系统音量", RISK_LOW, False, validate_volume,
      run_set_volume, _dry_runner("音量已调到 {level}", ["level", "note"]))
    T("volume_up", "调大音量", RISK_LOW, False, validate_step,
      _make_step_run(+1), _dry_runner("音量已调大 {step}", ["step"]))
    T("volume_down", "调小音量", RISK_LOW, False, validate_step,
      _make_step_run(-1), _dry_runner("音量已调小 {step}", ["step"]))
    T("open_app", "打开白名单应用", RISK_LOW, False, validate_app,
      run_open_app, _dry_runner("已打开 {label}", ["app", "label"]))
    T("close_app", "关闭白名单应用", RISK_MEDIUM, False, validate_app,
      run_close_app, _dry_runner("已关闭 {label}", ["app", "label"]))
    T("remind", "设置提醒", RISK_LOW, False, validate_remind,
      run_remind,
      lambda p, ctx: ToolResult(True, "{minutes} 分钟后提醒：{text}".format(**p),
                                {"task_id": "dry-task", "minutes": p["minutes"], "text": p["text"]}))
    T("play_pause", "播放/暂停", RISK_LOW, False, validate_empty,
      run_play_pause, _dry_runner("已切换播放/暂停", ["action"]))
    T("screenshot", "截取屏幕", RISK_LOW, False, validate_empty,
      run_screenshot, _dry_runner("截图已保存 screen.png", []))
    T("cancel_task", "取消提醒任务", RISK_LOW, False, validate_cancel,
      run_cancel_task, _dry_runner("已取消提醒 {task_id}", ["task_id"]))
    T("lock_screen", "锁屏", RISK_MEDIUM, True, validate_empty,
      run_lock_screen, _dry_runner("已锁屏", []))
    T("set_preference", "记住偏好", RISK_LOW, False, validate_preference,
      run_set_preference, _dry_runner("已记住偏好 {key}={value}", ["key", "value"]))

    # ---- 危险工具：仅注册用于闸门演示，永远被拒绝 ----
    T("shutdown", "关机", RISK_HIGH, False, validate_empty, run_forbidden, None)
    T("reboot", "重启", RISK_HIGH, False, validate_empty, run_forbidden, None)
    T("format", "格式化磁盘", RISK_HIGH, False, validate_empty, run_forbidden, None)
    T("delete", "批量删除文件", RISK_HIGH, False, validate_empty, run_forbidden, None)
    return reg
