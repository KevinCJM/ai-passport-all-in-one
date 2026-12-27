#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wb_app.py —— WorkBuddy 控制台（单一入口，daemon + 本地 Web UI）。

运行 `python wb_app.py` 即完成：
  * 拉起 daemon：BLE 连接 FoloPassport + 状态推流 + 周期积分 + 审批遥控内核（TCP IPC :48765）
  * 启动内置 Web UI：浏览器打开 http://127.0.0.1:8000
       - 设备连接状态 + daemon 启停按钮
       - 数据看板（会话列表 + 积分余额/使用率）
       - 实时日志面板

整合自 wb_daemon.py / wb_status.py / wb_balance.py，功能等价，单一入口，自包含，不依赖外部脚本。

用法：
  python wb_app.py                    # 启动 daemon + Web UI（默认）
  python wb_app.py --mac CC:..:E6     # 指定设备地址（否则扫描）
  python wb_app.py --web-port 8080    # 覆盖 Web 端口（默认 8000）
  python wb_app.py --credit-interval 0# 禁用周期积分
  python wb_app.py --no-daemon        # 只起 Web UI，不自动启动 daemon
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
# 子进程调用时隐藏控制台窗口（Windows）：netstat/pip 等每次调用默认会闪一个
# 黑色 cmd 框，尤其 ACP 发现循环每 10s 跑一次 netstat，不隐藏会持续弹窗。
SUB_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
import base64
import wave

from collections import deque
import array
import ctypes
import queue
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Bundled for the embedded WorkBuddy console (see passport_workbuddy_bridge.py). Imported statically so the
# Windows build's PyInstaller analysis carries them; on other platforms the Windows-only helper is skipped.
try:
    import wb_credential  # noqa: F401
except Exception:
    pass
try:
    import wb_wininject  # noqa: F401
except Exception:
    pass
try:
    import winreg
except ImportError:  # pragma: no cover - 非 Windows 环境
    winreg = None

try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
    HAS_TRAY = True
except ImportError:
    pystray = None
    HAS_TRAY = False

# ===================== 常量 =====================

SERVICE_UUID = "4fafc201-1fb5-459e-8fcc-c5c9c331914b"
CHAR_UUID = "beb5483e-36e1-4688-b7f5-ea07361b26a8"
DEVICE_NAME = "FoloPassport"
CONNECT_TIMEOUT = 15.0
# 单帧写 BLE 必须在此限内完成。Windows BLE 栈在链路异常时会让写调用
# 永久挂起（不返回、不报错、连接仍显示已连），必须靠 wait_for 兜底，
# 否则 status/credit 推流循环会静默僵死。
WRITE_TIMEOUT = 8.0
# 断开重连时给 disconnect 的兜底超时，防止其本身也挂起。
DISCONNECT_TIMEOUT = 5.0
SCAN_TIMEOUT = 20.0
IPC_PORT = 48765
STATUS_INTERVAL = 2.0
CREDIT_INTERVAL = 60.0
MAX_LINE_BYTES = 64 * 1024
LOG_MAX = 200

# ---- 设备语音录入（阶段 3）----
# 设备只在收到 {"voice":"poll"} 时才回一行语音数据；按下录音键后有 2 秒窗口，
# 窗口内没被 poll 到这次按键就作废，所以空闲也得按 0.25s 一直问。
VOICE_POLL_FRAME = b'{"voice":"poll"}\n'
VOICE_IDLE_INTERVAL = 0.25
VOICE_ACTIVE_INTERVAL = 0.10
VOICE_FRAME_BYTES = 163          # 3 字节头 + 320/2 个 nibble
VOICE_FRAME_SAMPLES = 320
VOICE_SAMPLE_RATE = 16000
VOICE_DIR = os.path.expanduser("~/.workbuddy/voice")
# IPC 与 BLE 解耦后：daemon 启动即监听 IPC，设备由后台看护循环发现/重连。
# 尚无设备地址时，扫描失败后间隔多久再扫（扫描本身占用蓝牙，不宜过频）。
RESCAN_INTERVAL = 25.0
# 已有地址时，看护循环检查连接状态的周期。
WATCH_INTERVAL = 5.0
# WiFi 链路没有固定 IP 时先做局域网发现（UDP 广播 + 扫本机 /24 的 8266，通常 1~2 秒）。
# 给 WebUI 进度条一个总时长；没找到设备后的重试间隔同样用于显示倒计时。
WIFI_SCAN_TIMEOUT = 5.0
WIFI_RESCAN_INTERVAL = 5.0
# Notification(permission_prompt) / Stop(提问) 事件提醒去重窗口。
EVENT_DEDUP_TTL = 30.0

# ---- wb_status 数据源 ----
DB = os.path.expanduser("~/.workbuddy/workbuddy.db")
PROJECTS = os.path.expanduser("~/.workbuddy/projects")
MSG_MAX = 120
MODEL_MAX = 30
TRANS_TAIL_BYTES = 20000
# 转录尾部还停在“未收尾”状态时，超过这个时长就按空闲报（10 分钟）。
# 真实长任务通常有未闭合的工具调用兜底；这里只防程序退出后的僵尸尾部。
STALE_RUNNING_MS = 10 * 60 * 1000
# 设备提问页（ask 帧）的协议容量，须与固件 main/wb_parse.h 一致。
# 超容量的 text/tool 会让整帧被设备拒收（extract_string 返回 false），
# 所以必须在 PC 端按 UTF-8 边界预截断；opts 超长会被设备宽容截断。
ASK_TOOL_MAX = 24
ASK_TEXT_MAX = 120
ASK_OPT_LEN = 31
ASK_OPT_MAX = 6
# 提问页保活重推间隔（秒）：设备端提问页 90 秒无操作会自动退出且不通知 PC
# （固件 demo_workbuddy.c: WB_ASK_TIMEOUT_MS=90000），按此间隔原样重发同一
# ask 帧可让设备重新进入提问页并重置其本机计时器（固件对重复帧幂等）。
# 必须小于 90，留 30 秒余量抗 BLE/调度抖动。
ASK_KEEPALIVE_SEC = 60.0
# 设备接收缓冲 512B（固件 main/demo_workbuddy.c: WB_MAX_JSON_LEN）。超长帧会被
# ATT 层直接拒收（write_gatt_char 报 Invalid Attribute Value Length），故留余量自检。
BLE_FRAME_MAX = 480

# ---- 本地 ACP（设备端直接作答通道）----
# 桌面端 worker 为 loopback 自动化免网关密码：仅需安全头 + 连接 id。
ACP_SEC_HDR = {"x-codebuddy-request": "1"}
ACP_CONNECT_PATH = "/api/v1/acp/connect"
ACP_PATH_STR = "/api/v1/acp"
ACP_DISCOVER_INTERVAL = 10.0
# 长订阅的 socket 读超时（秒）。服务端 GET 订阅每 30s 发一次
# ": heartbeat"，90s 是 3 倍余量；仍保留重连兜底以防服务端重启/连接失效。
ACP_STREAM_IDLE = 90.0
# session/load 的 POST 是一次性回放（实测约 74KB 后 EOF），给足读取时间。
ACP_LOAD_TIMEOUT = 60.0
# 长流断开后的重连退避：base * n，上限 ACP_REMOUNT_MAX。
ACP_REMOUNT_BASE = 3.0
ACP_REMOUNT_MAX = 30.0
CONSOLE_CFG = os.path.expanduser("~/.workbuddy/wb-console.json")
# 设备提示音音量（0..100，0 = 静音）。缺省 100，与固件端 WB_BEEP_VOLUME_DEFAULT
# 一致——老配置文件里没有 beep_vol 键时，行为与升级前完全相同。
BEEP_VOL_DEFAULT = 100
# 用户主动跳过的提问 cid 名单（持久化）：重启后仍不重推，防止幽灵提问回潮。
SKIP_FILE = os.path.expanduser("~/.workbuddy/wb-skip.json")
SKIP_MAX_STORE = 500

# ---- wb_balance ----
BAL_API_URL = "https://copilot.tencent.com/v2/billing/meter/get-user-resource"
BAL_PRODUCT_CODE = "p_tcaca"
BAL_RANGE_BEGIN = "2024-12-01 21:25:00"
# 无凭据时的重试间隔：WorkBuddy 登录态为加密信封时靠它等用户补一次 login 后自愈，
# 不用 60s 空转刷日志。
CREDIT_AUTH_RETRY = 300.0
# 同一积分错误的最短重复打印间隔（其余合并计数），避免信封态每 60s 刷屏。
CREDIT_ERR_REPEAT = 1800.0

# ===================== 共享状态 =====================

class AppState:
    """daemon 与 Web 线程共享的运行状态 + 日志。"""
    def __init__(self, log_max: int = LOG_MAX):
        self._lock = threading.Lock()
        self.running = False
        self.connected = False
        self.address = ""
        self.sessions: list[dict] = []
        self.credit: dict | None = None
        # 积分不可用的可读原因（无凭据 / token 失效 / 登录态为加密信封等），
        # 由 daemon 维护，UI 在积分卡片内直接展示，避免用户翻日志。
        self.credit_reason: str = ""
        self.battery: int | None = None
        # 一键登录状态：idle / running / done / error，及结果文案（前端轮询展示）。
        self.login_state: str = "idle"
        self.login_msg: str = ""
        self._logs: deque = deque(maxlen=log_max)
        # 单调递增的日志序号。环形缓冲写满后 recent_logs() 长度恒为 log_max，
        # 前端用「长度是否变化」判增量会永久失效（日志面板冻结），故额外给序号。
        self._log_seq: int = 0
        # 设备扫描状态：scanning 表示正在扫，scan_since 为本轮起始 monotonic 秒，
        # 供前端显示「正在搜索设备…」与倒计时（无地址时最坏需
        # SCAN_TIMEOUT + RESCAN_INTERVAL ≈ 45s，不能让用户干等）。
        self.scanning: bool = False
        self.scan_since: float = 0.0
        self.scan_total: float = SCAN_TIMEOUT
        # 重扫等待：find_device 未命中后 sleep(RESCAN_INTERVAL) 期间，
        # 记录本轮等待的起始时刻与总时长，snapshot 时实时算剩余秒数，
        # 供前端显示「未找到设备，N 秒后重试」——否则这 25s 是空白。
        self.rescan_since: float = 0.0
        self.rescan_total: float = 0.0
        # 暂停自动搜索/自动连接：设备连不上时可临时暂停找设备，
        # 保留积分推送、IPC 审批、状态推流等其它功能。纯运行时状态，
        # 不持久化 —— 重启后自动恢复搜索，避免设备开机后反而连不上。
        self.search_paused: bool = False

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        with self._lock:
            self._logs.append(line)
            self._log_seq += 1

    def begin_scan(self, total: float = SCAN_TIMEOUT) -> None:
        with self._lock:
            self.scanning = True
            self.scan_since = time.monotonic()
            self.scan_total = float(total)

    def end_scan(self) -> None:
        with self._lock:
            self.scanning = False
            self.scan_since = 0.0

    def begin_rescan(self, total: float) -> None:
        with self._lock:
            self.rescan_since = time.monotonic()
            self.rescan_total = total

    def end_rescan(self) -> None:
        with self._lock:
            self.rescan_since = 0.0
            self.rescan_total = 0.0

    def snapshot(self) -> dict:
        with self._lock:
            addr = self.address
            # 控制台配置只读一次：本函数每 2s 被前端轮询一次，逐键各读一遍
            # 会重复打开文件。
            cfg = console_cfg_load()
            # 首次配对判定（前端据此弹「首次连接」引导）：
            #   有地址：按「该地址是否记录过」判 —— 换新设备仍会提示。
            #   无地址：daemon 刚启动、还没扫描到设备，此时不能一律当成首次，
            #     否则每次启动都会误弹（设备明明连过）；只有这台机器从未成功
            #     连接过任何设备（known_devices.json 为空）才算首次。
            fp = (not is_known(addr)) if addr else (not _known_load())
            return {
                "running": self.running,
                "connected": self.connected,
                "address": addr,
                "sessions": list(self.sessions),
                "credit": self.credit,
                "credit_reason": self.credit_reason,
                "battery": self.battery,
                "login_state": self.login_state,
                "login_msg": self.login_msg,
                "first_pair": fp,
                # 扫描进度：供前端显示「正在搜索设备…+ 倒计时」。
                "scanning": self.scanning,
                "scan_elapsed": (round(time.monotonic() - self.scan_since, 1)
                                 if self.scanning and self.scan_since else 0.0),
                "scan_total": self.scan_total,
                # 重扫倒计时：扫描未命中后的等待剩余秒数（无等待时为 0）。
                "rescan_remaining": (round(max(0.0, self.rescan_total - (time.monotonic() - self.rescan_since)), 1)
                                     if self.rescan_since else 0.0),
                "rescan_total": self.rescan_total,
                # 是否暂停自动搜索/自动连接（前端开关）。
                "search_paused": self.search_paused,
                "log_seq": self._log_seq,
                "autostart": autostart_status() == "开启",
                "device_answer": bool(cfg.get("device_answer", True)),
                # 提示音音量（0..100，0 = 静音）。真源是本地配置文件，
                # 设备端不落 NVS，前端滑块据此回显。
                "beep_vol": beep_vol_get(cfg),
                # 语音链路：ime（输入法听写+取字投递）/ workbuddy（WorkBuddy 自带语音）。
                # 真源同样是配置文件，前端开关按它回显。
                "link_mode": _link_mode_norm(cfg.get("link_mode")),
                "voice_mode": _voice_mode_norm(cfg.get("voice_mode")),
                "voice_wb_hold": bool(cfg.get("voice_wb_hold")),
            }

    def recent_logs(self) -> list:
        with self._lock:
            return list(self._logs)

    def log_bundle(self) -> dict:
        """/api/log 的响应体：序号 + 行。

        前端必须按 seq 判增量而非 len(lines) —— 环形缓冲满载后长度恒定。
        """
        with self._lock:
            return {"seq": self._log_seq, "lines": list(self._logs)}

    def set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, k, v)

# ===================== wb_status 内联 =====================

def encode_cwd(path: str) -> str:
    """把 Windows 路径编码成 projects 下的目录名。"""
    if not path:
        return ""
    p = path.replace("\\", "/")
    drive = p[0].lower() if p else ""
    rest = p[2:].replace("/", "-").strip("-")
    return f"{drive}-{rest}"

def map_state(status: str) -> str:
    """库里 status 的兜底映射。**active 不是“正在跑”**，见 derive_state。"""
    s = (status or "").strip().lower()
    if s in ("completed", "done", "success", "finished"):
        return "COMPLETED"
    if s in ("running", "working", "executing", "in_progress"):
        return "RUNNING"
    # active 只代表“会话开着、没归档”，不该换算成 RUNNING；
    # 有转录时由 derive_state 判真实进度，没有转录就按空闲报。
    if s in ("idle", "waiting", "paused", "stale", "none", "pending", "active"):
        return "IDLE"
    if s in ("error", "failed", "crashed"):
        return "ERROR"
    if s in ("needs_input", "awaiting_input", "question", "asking"):
        return "NEED_ANSWER"
    if s in ("needs_approval", "awaiting_approval", "pending_approval"):
        return "NEED_APPROVAL"
    return "RUNNING"

def to_display_text(text, maxlen: int) -> str:
    out = []
    for ch in text or "":
        o = ord(ch)
        if ch == " " or (o < 128 and ch.isprintable()):
            out.append(ch)
        elif 0x4E00 <= o <= 0x9FFF:
            out.append(ch)
    s = " ".join("".join(out).split())
    if len(s) > maxlen:
        s = s[:maxlen]
    return s

def _one_question(q: dict, idx: int) -> dict | None:
    """把 questions[] 里的一项归一化成设备提问页可直接用的结构。

    返回 {"qid", "hint", "options", "multi", "answerable"}；qid 优先取题目自带的
    id（ACP schema 里形如 "q_0"），缺失时按序号补 "q_<idx>"——**必须与
    resolveInterruption 的 answers 键一致**，否则服务端映射不回问题原文。
    """
    if not isinstance(q, dict):
        return None
    header = str(q.get("header") or "").strip()
    text = str(q.get("question") or "").strip()
    hint = f"{header}：{text}" if header else text
    options = []
    for opt in q.get("options") or []:
        label = str(opt.get("label") if isinstance(opt, dict) else opt or "").strip()
        if label:
            options.append(label)
    multi = q.get("multiSelect") is True
    qid = str(q.get("id") or "").strip() or f"q_{idx}"
    # 可作答门槛：1~6 个选项。多选同样可答——设备用勾选态（multi=1），
    # 旧固件不认multi 键时会退化成单选（见 _push_ask_item 的兼容处理）。
    return {"qid": qid, "hint": hint[:MSG_MAX], "options": options,
            "multi": multi,
            "answerable": 1 <= len(options) <= ASK_OPT_MAX}


def _question_info(arguments) -> dict:
    """从 AskUserQuestion 的 arguments 取出设备提问页所需信息。

    arguments 在转录里是 JSON 字符串（也兼容已是 dict）。只取标题/问题与选项
    label，不取 description——设备屏小、字库有限。

    返回 {"hint", "options", "answerable", "count", "multi", "qlist"}：
    · hint/options/answerable 是**第0 题**的视图（保持既有调用方语义不变）
    · qlist 是全部题目的归一化列表，供"多题串行化"逐题下发现场使用
      （设备一次只能显示一题，见 UnifiedDaemon._ask_queue）
    · answerable 仍要求单题：多题由队列逐题推送，每题各自判定
    """
    empty = {"hint": "", "options": [], "answerable": False,
             "count": 0, "multi": True, "qlist": []}
    try:
        args = json.loads(arguments) if isinstance(arguments, str) else arguments
        questions = args.get("questions") if isinstance(args, dict) else None
        if not isinstance(questions, list) or not questions:
            return dict(empty)
        qlist = []
        for i, q in enumerate(questions):
            one = _one_question(q, i)
            if one and one["options"]:
                qlist.append(one)
        if not qlist:
            return dict(empty)
        first = qlist[0]
        return {"hint": first["hint"], "options": first["options"],
                "answerable": (len(qlist) == 1 and first["answerable"]),
                "count": len(qlist), "multi": first["multi"], "qlist": qlist}
    except (ValueError, TypeError, AttributeError):
        return dict(empty)

def trunc_utf8(s: str, limit: int) -> str:
    """按 UTF-8 字节数截断字符串，绝不切碎多字节字符。

    设备端 extract_string() 在字符串放不进缓冲时会让整个 ask 帧解析失败，
    因此 text/tool 必须在这里就截到协议容量以内。
    """
    data = s.encode("utf-8")
    if len(data) <= limit:
        return s
    return data[:limit].decode("utf-8", errors="ignore")

def _sse_json_objects(text: str) -> list:
    """从 SSE 文本里解析出所有 JSON 对象（逐行取 data: 后的内容）。

    POST /api/v1/acp 的响应体是 SSE 形状（":ok" 注释行、"event: message"、
    "data: {...}"），不能对整段做 json.loads——那样永远解析失败（实测）。
    """
    out: list = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    if not out:
        # 兜底：整段就是一个 JSON（无 SSE 包装，如部分 HTTP 错误体）。
        s = (text or "").strip()
        if s.startswith("{"):
            try:
                obj = json.loads(s)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                out.append(obj)
    return out

def read_transcript(cwd: str, session_id: str):
    if not cwd or not session_id:
        return None
    path = os.path.join(PROJECTS, encode_cwd(cwd), session_id + ".jsonl")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TRANS_TAIL_BYTES))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [ln for ln in data.splitlines() if ln.strip()]
    if not lines:
        return None
    open_tools = set()
    open_calls: dict[str, dict] = {}
    has_reasoning = False
    for line in lines[-60:]:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type")
        if t == "reasoning":
            has_reasoning = True
        elif t == "function_call":
            cid = str(ev.get("callId") or ev.get("id") or ev.get("timestamp") or line)
            name = str(ev.get("name") or "")
            open_tools.add(cid)
            # 未闭合的 AskUserQuestion = 用户还没回答，记下问题与选项供设备提醒。
            if name.strip().lower() == "askuserquestion":
                # 这里的 cid 是转录 callId，与服务工作端中断的 toolCallId 同值，
                # 设备作答时用它投递 _codebuddy.ai/resolveInterruption。
                open_calls[cid] = {"cid": cid, "tool": name,
                                   **_question_info(ev.get("arguments"))}
        elif t == "function_call_result":
            cid = str(ev.get("callId") or ev.get("id") or "")
            if cid:
                open_tools.discard(cid)
                open_calls.pop(cid, None)
    # 尾部语义事件：WorkBuddy 只在**一轮结束时**追加 acp-terminal-state
    # （stopReason=end_turn/cancelled/...），其后才是 context-usage 之类的
    # 元数据。倒序跳过元数据，第一个语义事件就能回答“这轮跑完没有”，
    # 比 sessions.status 可靠——后者对未归档会话一律写 active。
    tail = {"tail_kind": "", "tail_role": "", "tail_stop": "", "tail_ts": 0}
    for line in reversed(lines[-60:]):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        t = ev.get("type") or ""
        if t not in ("acp-terminal-state", "message", "function_call",
                     "function_call_result", "reasoning"):
            continue
        tail["tail_ts"] = int(ev.get("timestamp") or 0)
        if t == "acp-terminal-state":
            tail["tail_kind"] = "terminal"
            tail["tail_stop"] = str(ev.get("stopReason") or ev.get("stop_reason") or "")
        else:
            tail["tail_kind"] = t
            tail["tail_role"] = str(ev.get("role") or "")
        break
    return {"active_tools": len(open_tools), "has_reasoning": has_reasoning,
            "pending": list(open_calls.values()), **tail}

def derive_state(db_status: str, tr: dict | None, now_ms: int | None = None) -> str:
    """按转录判真实进度，库里的 status 只做兜底。

    2026-12-10 实测 WorkBuddy 5.12.3：sessions.status 的真实取值只有
    completed(473) / active(30) / error(8) / working(5，且都在已删会话上)。
    **active 的语义是“会话开着、没归档”，不是“正在执行”**：抽查 4 条 active
    会话的转录尾部全部是 acp-terminal-state + stopReason=end_turn。
    早期版本把 active 归进 RUNNING 组，于是每个点开过的会话都永远显示
    “正在执行”，WebUI 与设备一起误报。
    """
    if not tr:
        return map_state(db_status)
    if tr.get("pending"):
        return "NEED_ANSWER"
    if tr.get("active_tools"):
        return "RUNNING"
    kind = tr.get("tail_kind") or ""
    if kind == "terminal":
        stop = (tr.get("tail_stop") or "").strip().lower()
        if stop in ("error", "failed", "crash"):
            return "ERROR"
        return "COMPLETED"
    if kind:
        # 尾部是 user/assistant/工具事件：这一轮还没收尾。但最后一次活动
        # 久远（程序被关、会话挂着不写尾）时按 IDLE 报，不谎报在跑。
        ts = int(tr.get("tail_ts") or 0)
        if now_ms and ts and now_ms - ts > STALE_RUNNING_MS:
            return "IDLE"
        return "RUNNING"
    return map_state(db_status)

def get_usage_tokens(session_id: str) -> int:
    if not session_id:
        return 0
    try:
        con = sqlite3_connect_ro(DB)
        row = con.execute(
            "SELECT used FROM session_usage WHERE session_id=?",
            (session_id,)).fetchone()
        con.close()
        return int(row[0]) if row else 0
    except Exception:
        return 0

def get_usage_credit(session_id: str) -> float:
    """会话消耗积分：解析 session_usage.credit_json（JSON {账户id:金额}）求和。"""
    if not session_id:
        return 0.0
    try:
        con = sqlite3_connect_ro(DB)
        row = con.execute(
            "SELECT credit_json FROM session_usage WHERE session_id=?",
            (session_id,)).fetchone()
        con.close()
        if not row or not row[0]:
            return 0.0
        import json as _json
        d = _json.loads(row[0])
        return float(sum(d.values())) if isinstance(d, dict) else 0.0
    except Exception:
        return 0.0

def get_status_list(limit: int = 3, hide_cids: set | None = None) -> dict:
    """汇总最近会话状态。hide_cids：已作答的提问 cid（转录尚未落 result
    时也要从 pending 里剔除，避免会话被误标 NEED_ANSWER）。"""
    tasks: list[dict] = []
    try:
        con = sqlite3_connect_ro(DB)
        rows = con.execute(
            "SELECT id,cwd,title,custom_title,status,model "
            "FROM sessions WHERE deleted_at IS NULL "
            "ORDER BY last_activity_at DESC LIMIT ?",
            (int(limit),)).fetchall()
        con.close()
        now_ms = int(time.time() * 1000)
        for s in rows:
            tr = read_transcript(s["cwd"] or "", s["id"] or "")
            pending = (tr or {}).get("pending") or []
            if hide_cids and pending:
                pending = [q for q in pending
                           if str(q.get("cid") or "") not in hide_cids]
                # 只改副本：tr 是同一次调用内的新对象，但保持改动最小
                tr = dict(tr or {})
                tr["pending"] = pending
            state = derive_state(s["status"], tr, now_ms)
            name = to_display_text(s["custom_title"] or s["title"] or "", MSG_MAX) or "task"
            model = to_display_text(s["model"] or "", MODEL_MAX)
            credit = get_usage_credit(s["id"])
            # 有未闭合的 AskUserQuestion：库里状态往往仍是 IDLE/COMPLETED，
            # 这里按转录纠正为 NEED_ANSWER，并把问题摘要带出来。
            msg = ""
            if pending:
                state = "NEED_ANSWER"
                msg = to_display_text(pending[0].get("hint") or "", MSG_MAX)
            tasks.append({"state": state, "model": model, "name": name,
                          "credit": credit, "msg": msg, "questions": pending,
                          "sid": s["id"], "cwd": s["cwd"] or ""})
    except Exception:
        tasks = []
    return {"type": "status_list", "count": len(tasks), "tasks": tasks}

def sqlite3_connect_ro(path: str):
    """只读连接 sqlite（按需导入 sqlite3，避免顶层依赖影响其它路径）。"""
    import sqlite3
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
    con.row_factory = sqlite3.Row
    return con

# ===================== 控制台本地配置 =====================

def console_cfg_load() -> dict:
    try:
        with open(CONSOLE_CFG, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def console_cfg_save(d: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(CONSOLE_CFG) or ".", exist_ok=True)
        with open(CONSOLE_CFG, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        return True
    except Exception:
        return False

def beep_vol_clamp(v) -> int:
    """把提示音音量夹到 0..100（容忍字符串/浮点/越界；坏值退回缺省）。"""
    try:
        iv = int(float(v))
    except (TypeError, ValueError):
        return BEEP_VOL_DEFAULT
    return max(0, min(100, iv))

def beep_vol_get(cfg: dict | None = None) -> int:
    """取提示音音量（缺键或坏值走缺省 100，与固件默认值对齐）。"""
    if cfg is None:
        cfg = console_cfg_load()
    return beep_vol_clamp(cfg.get("beep_vol", BEEP_VOL_DEFAULT))

# ---- 设备发消息：新任务默认参数（只存 PC 端，随控制台配置落盘） ----
# 键名 wb_job_cwd / wb_job_agent / wb_job_model；空串表示不传（走 WorkBuddy 默认）。
WB_JOB_CFG_KEYS = ("cwd", "agent", "model")
# 默认工作目录：WorkBuddy 派发后台任务时的 cwd，缺省取当前工作区。
WB_JOB_CWD_DEFAULT = ""   # 留空走 WorkBuddy 默认工作目录，不能写开发机路径


def wb_job_cfg_get(cfg: dict | None = None) -> dict:
    """取新任务默认参数（cwd/agent/model），缺键走缺省，坏值忽略。"""
    if cfg is None:
        cfg = console_cfg_load()
    out = {"cwd": WB_JOB_CWD_DEFAULT, "agent": "", "model": ""}
    for k in WB_JOB_CFG_KEYS:
        v = cfg.get(f"wb_job_{k}")
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


def wb_job_cfg_set(patch: dict) -> bool:
    """写入新任务默认参数（只认 cwd/agent/model 三个键，其余忽略）。"""
    cfg = console_cfg_load()
    changed = False
    for k in WB_JOB_CFG_KEYS:
        if isinstance(patch.get(k), str):
            cfg[f"wb_job_{k}"] = patch[k].strip()
            changed = True
    return console_cfg_save(cfg) if changed else True

# ---- 提问"不再重推"名单（持久化） ----
# 两类入账：① 用户主动跳过（长按 DOWN）；② 已成功受理（resolved=true，
# 防转录不落 result 时重启回潮）。自动判定的失效不落盘——那是启发式，
# 重启后应给它一次翻盘机会（可能是时序问题造成的误判）。

def skip_list_load() -> list:
    try:
        with open(SKIP_FILE, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("skipped") if isinstance(d, dict) else None
        return [c for c in items if isinstance(c, str)] if isinstance(items, list) else []
    except Exception:
        return []

def skip_list_save(items: list) -> bool:
    try:
        os.makedirs(os.path.dirname(SKIP_FILE), exist_ok=True)
        with open(SKIP_FILE, "w", encoding="utf-8") as f:
            json.dump({"skipped": items[-SKIP_MAX_STORE:]}, f, ensure_ascii=False)
        return True
    except Exception:
        return False

def skip_list_add(cid: str) -> None:
    items = skip_list_load()
    if cid in items:
        items.remove(cid)
    items.append(cid)
    skip_list_save(items)

# ===================== 本地 ACP worker 发现 =====================

def _process_image_name(pid: int) -> str:
    """经 QueryFullProcessImageNameW 取进程映像完整路径（只读，失败返回 ''）。"""
    import ctypes
    from ctypes import wintypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
    finally:
        k32.CloseHandle(h)
    return ""

def _workbuddy_pid_ports() -> list[tuple[int, int]]:
    """枚举 127.0.0.1 上属于 WorkBuddy.exe 的监听端口，返回 (pid, port)。

    解析 netstat -ano（系统自带，零依赖），再按进程映像名过滤。
    保留 pid 是给投递层用的：桌面端把网关密码经环境变量注入 worker 进程，
    密码不落盘，只有拿到 pid 才能从它的 PEB 环境块里读出来。
    """
    try:
        # netstat 在中文 Windows 上输出 GBK（表头是「活动连接」），而 Python
        # 3.15 起 text=True 默认按 UTF-8 解码，遇到 0xbb 直接抛
        # UnicodeDecodeError，异常从 subprocess 的 reader 线程冒出后这个调用
        # 返回空 → ACP 发现每轮报 'NoneType' object has no attribute
        # 'splitlines'。这里显式按 GBK 解，errors=replace 兜住编码漂移。
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"],
                             capture_output=True, text=True, timeout=8,
                             encoding="gbk", errors="replace",
                             creationflags=SUB_NO_WINDOW).stdout
    except Exception:
        return []
    port_pid: dict[int, int] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        local = parts[1]
        if not local.startswith("127.0.0.1:"):
            continue
        if parts[3].upper() != "LISTENING":
            continue
        try:
            port_pid[int(local.rsplit(":", 1)[1])] = int(parts[4])
        except ValueError:
            continue
    result = []
    for port, pid in port_pid.items():
        img = _process_image_name(pid) or ""
        base = os.path.basename(img).lower()
        if base in _WB_WORKER_IMAGES:
            result.append((pid, port))
            continue
        # 本地网关 worker 也可能是 WorkBuddy 自带的 node 运行时跑起来的
        # （codebuddy --serve）。只认名字里带 workbuddy/codebuddy 的 node，
        # 免得把无关的 node 服务也当成候选去连。
        if base.startswith("node") and ("workbuddy" in img.lower()
                                        or "codebuddy" in img.lower()):
            result.append((pid, port))
    return sorted(set(result))

_WB_WORKER_IMAGES = {"workbuddy.exe", "codebuddy.exe", "cbc.exe", "cbc-prewarm.exe"}

def _list_workbuddy_ports() -> list[int]:
    """枚举 127.0.0.1 上属于 WorkBuddy.exe 的监听 TCP 端口（仅端口号）。"""
    return sorted({port for _pid, port in _workbuddy_pid_ports()})

# ===================== WorkBuddy 投递层（设备发消息的出口） =====================
# 与 ACP 完全无关：一律走 REST，绝不碰 ACP writer —— session/load 会抢会话的
# agent connection（写者角色），导致模型续跑事件流向本连接、桌面 UI 断流
# （2026-09-30 教训）。POST /api/v1/sessions/{id}/reply 的规格原文即「向当前
# 活会话投递回复（不占用 ACP writer）」，实测 delivered:true 且 writerOccupied
# 保持 true；ACP 那套继续只做「端口哨兵」（发现 + 状态）。
#
# 鉴权：--serve 默认 --auth password。密码由桌面端每次启动随机生成（32B
# base64url），只经环境变量注入 worker 进程（CODEBUDDY_GATEWAY_AUTH /
# CODEBUDDY_GATEWAY_PASSWORD），不落盘、settings.json 里也没有，所以只能从
# worker 进程的 PEB 环境块读（纯读操作，不写目标进程任何内存）。
#
# 实测（2026-10-09）：GET /api/v1/sessions/live、POST /sessions/{id}/reply、
# POST /api/v1/jobs 三个端点在本机 worker 上全部可用。

WB_SECRET_TTL = 60.0        # 网关密钥缓存（桌面重启即换密钥，过期重读）
WB_LIVE_TTL = 3.0           # 活会话探测缓存（别被前端轮询打爆 worker）
WB_HTTP_TIMEOUT = 8.0
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
PEB_PROCESS_PARAMETERS_OFFSET = 0x20
PARAMS_ENVIRONMENT_OFFSET = 0x80
ENV_READ_SIZE = 0x8000

_wb_lock = threading.Lock()
_wb_cache: dict = {"secret": "", "secret_at": 0.0, "live": [], "live_at": 0.0}


def _wb_read_process_env(pid: int) -> dict:
    """读目标进程的环境块（PEB → ProcessParameters → Environment）。

    Windows 没有公开 API 能枚举「别的进程」的环境，只能按 PEB 结构取；
    这里只读内存，不注入、不写、不挂起目标进程。
    """
    import ctypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class _PBI(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_void_p),
                    ("PebBaseAddress", ctypes.c_void_p),
                    ("Reserved2", ctypes.c_void_p * 2),
                    ("UniqueProcessId", ctypes.c_void_p),
                    ("Reserved3", ctypes.c_void_p)]

    handle = k32.OpenProcess(PROCESS_QUERY_INFORMATION
                             | PROCESS_QUERY_LIMITED_INFORMATION
                             | PROCESS_VM_READ, False, int(pid))
    if not handle:
        raise OSError(f"OpenProcess({pid}) 失败: {ctypes.get_last_error()}")

    def _read(addr: int, size: int) -> bytes:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not k32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf,
                                     ctypes.c_size_t(size), ctypes.byref(got)):
            raise OSError(f"ReadProcessMemory 失败: {ctypes.get_last_error()}")
        return buf.raw[:got.value]

    try:
        pbi = _PBI()
        ret = ctypes.c_ulong(0)
        st = ntdll.NtQueryInformationProcess(ctypes.c_void_p(handle), 0,
                                             ctypes.byref(pbi), ctypes.sizeof(pbi),
                                             ctypes.byref(ret))
        if st != 0 or not pbi.PebBaseAddress:
            raise OSError(f"NtQueryInformationProcess 失败: 0x{st & 0xffffffff:x}")
        params = int.from_bytes(_read(int(pbi.PebBaseAddress)
                                      + PEB_PROCESS_PARAMETERS_OFFSET, 8), "little")
        if not params:
            raise OSError("ProcessParameters 为空")
        env_ptr = int.from_bytes(_read(params + PARAMS_ENVIRONMENT_OFFSET, 8), "little")
        if not env_ptr:
            raise OSError("Environment 指针为空")
        raw = _read(env_ptr, ENV_READ_SIZE)
    finally:
        k32.CloseHandle(handle)

    text = raw.decode("utf-16-le", "replace")
    end = text.find("\x00\x00")
    if end != -1:
        text = text[:end]
    out: dict = {}
    for item in text.split("\x00"):
        if "=" in item:
            k, _, v = item.partition("=")
            out[k] = v
    return out


def wb_gateway_secret(force: bool = False) -> str:
    """取网关密钥（密码明文）：本进程环境 → settings.json → worker 进程环境。

    实测密码只在 worker 进程环境里，前两处只是兜底（自建 --serve 的场景）。
    """
    with _wb_lock:
        now = time.monotonic()
        if not force and now - _wb_cache["secret_at"] < WB_SECRET_TTL:
            return _wb_cache["secret"]
    secret = os.environ.get("CODEBUDDY_GATEWAY_PASSWORD") or ""
    if not secret:
        for path in (os.path.expanduser("~/.codebuddy/settings.json"),
                     os.path.expanduser("~/.workbuddy/settings.json")):
            try:
                with open(path, encoding="utf-8") as f:
                    pw = (json.load(f) or {}).get("gateway", {}).get("password")
                if pw:
                    secret = str(pw)
                    break
            except Exception:
                continue
    if not secret:
        for pid, _port in _workbuddy_pid_ports():
            try:
                env = _wb_read_process_env(pid)
            except OSError:
                continue
            if (env.get("CODEBUDDY_GATEWAY_AUTH") == "password"
                    and env.get("CODEBUDDY_GATEWAY_PASSWORD")):
                secret = env["CODEBUDDY_GATEWAY_PASSWORD"]
                break
    with _wb_lock:
        _wb_cache["secret"] = secret
        # 只在**取到**时才记时间戳：取不到就让它保持过期，下次调用立刻重试。
        # 否则一次瞬时失败（worker 换代的窗口期）会被缓存成整整 60 秒的
        # 「网关未运行」，把一两秒的抖动放大成一分钟。
        _wb_cache["secret_at"] = time.monotonic() if secret else 0.0
    return secret


def wb_rest(port: int, path: str, secret: str, method: str = "GET",
            body: dict | None = None, timeout: float = WB_HTTP_TIMEOUT):
    """向本机 worker 发一次 REST 请求，返回 (status, text)；网络异常 status 为 None。"""
    data = None
    headers = {"Authorization": f"Bearer {secret}", "x-codebuddy-request": "1"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return None, str(e)


def wb_live_sessions(force: bool = False) -> list[dict]:
    """遍历 worker 端口问 /api/v1/sessions/live，返回活会话列表。

    每项 {pid, port, sessionId, writerOccupied}。多个活会话时按
    「writerOccupied 优先 + 端口升序」稳定排序 —— REST 面不给活跃时间，
    这是当前能拿到的最稳的启发式（桌面交互会话通常 writerOccupied=true）。
    """
    with _wb_lock:
        if not force and time.monotonic() - _wb_cache["live_at"] < WB_LIVE_TTL:
            return list(_wb_cache["live"])
    secret = wb_gateway_secret()
    out: list[dict] = []
    if secret:
        for pid, port in _workbuddy_pid_ports():
            code, text = wb_rest(port, "/api/v1/sessions/live", secret, timeout=4.0)
            if code != 200:
                continue
            try:
                d = json.loads(text).get("data") or {}
            except Exception:
                continue
            sid = str(d.get("sessionId") or "")
            if sid:
                out.append({"pid": pid, "port": port, "sessionId": sid,
                            "writerOccupied": bool(d.get("writerOccupied"))})
    out.sort(key=lambda s: (not s["writerOccupied"], s["port"]))
    with _wb_lock:
        _wb_cache["live"] = out
        _wb_cache["live_at"] = time.monotonic()
    return list(out)


def wb_reply_live(text: str, session: dict | None = None) -> dict:
    """把一句话投进当前活会话（不占用 ACP writer）。"""
    secret = wb_gateway_secret()
    if not secret:
        return {"ok": False, "kind": "reply",
                "err": "未取到 WorkBuddy 网关密钥（WorkBuddy 桌面端未在运行？）"}
    live = wb_live_sessions(force=True)
    if not live:
        return {"ok": False, "kind": "reply",
                "err": "当前没有活会话（WorkBuddy 里没有正在进行的对话）"}
    tgt = session or live[0]
    code, body = wb_rest(tgt["port"], f"/api/v1/sessions/{tgt['sessionId']}/reply",
                         secret, method="POST", body={"text": text}, timeout=15.0)
    if code == 200:
        return {"ok": True, "kind": "reply", "port": tgt["port"],
                "sessionId": tgt["sessionId"], "detail": "已投递到活会话"}
    if code == 409:
        return {"ok": False, "kind": "reply",
                "err": "该会话已不是活会话（SESSION_FOLLOW_NOT_LIVE），可改用新建任务"}
    return {"ok": False, "kind": "reply", "err": f"HTTP {code}: {body[:200]}"}


# -------------------------------------------------------------------- ACP 投递
# 为什么需要这条通道：REST `POST /api/v1/sessions/{id}/reply` 只在「该会话仍是
# 当前活会话」时才收（canDeliverFollowReply），会话空闲被 worker 回收后
# `/api/v1/sessions/live` 返回 null，这条路就只剩 409。
# ACP `session/prompt` 不要求会话是活的（实测 live=null 时照样投递成功），
# 代价是要先 `session/resume`（带 cwd）把会话 hydrate 起来。
# clientInfo.name 必须挂 "codebuddy-web-ui"：服务端有「外部 writer 抢占」拦截
# （foreignWriterBlocked），但请求方与持有方同为 webUi 客户端时该拦截不生效，
# 挂别的名字会被 -32000 writer_occupied 直接拒掉。
WB_ACP_CLIENT_NAME = "codebuddy-web-ui"
ACP_DELIVER_TIMEOUT = 180.0


def _wb_http(port: int, path: str, secret: str, method: str = "GET",
             body: dict | None = None, headers: dict | None = None,
             timeout: float = 15.0) -> tuple[int | None, str]:
    """带自定义 header 的一次性 REST 调用（ACP 要 acp-connection-id，wb_rest 不支持）。"""
    h = {"Authorization": f"Bearer {secret}", "x-codebuddy-request": "1"}
    if headers:
        h.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data,
                                 headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return None, str(e)


def _wb_acp_rpc(port: int, secret: str, cid: str, rid: int, method: str,
                params: dict, timeout: float = 60.0,
                abort_after: int = 0) -> tuple[dict | None, dict]:
    """发一条 ACP JSON-RPC，返回 (响应对象, 通知类型计数)。

    响应流是 SSE/NDJSON（一行一个 JSON），本条 rid 的 Response 出现即视为结束。
    abort_after>0 时收到这么多条通知就停读返回（不等 Response）——
    实测 prompt 被接受后 `session_info_update` 约 0.1s 就到，而**提前断开连接
    不会掉断正在生成的回答**（模型照常跑完并落库），所以投递不必干等整轮跑完。
    """
    body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
    data = json.dumps(body).encode("utf-8")
    headers = {"Authorization": f"Bearer {secret}", "x-codebuddy-request": "1",
               "Content-Type": "application/json", "acp-connection-id": cid,
               "Accept": "application/json, text/event-stream"}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/v1/acp", data=data,
                                 headers=headers, method="POST")
    resp_obj, notes = None, {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                s = raw.decode("utf-8", "replace").strip()
                if not s:
                    continue
                if s.startswith("data:"):
                    s = s[5:].strip()
                if not s.startswith("{"):
                    continue
                try:
                    obj = json.loads(s)
                except ValueError:
                    continue
                if obj.get("id") == rid and ("result" in obj or "error" in obj):
                    resp_obj = obj
                    break
                k = ((obj.get("params") or {}).get("update") or {}).get("sessionUpdate")
                if k:
                    notes[k] = notes.get(k, 0) + 1
                    if abort_after and sum(notes.values()) >= abort_after:
                        break
    except urllib.error.HTTPError as e:
        return ({"error": {"code": e.code,
                          "message": e.read().decode("utf-8", "replace")[:200]}}, notes)
    except Exception as e:
        return {"error": {"code": None, "message": str(e)}}, notes
    return resp_obj, notes


def _wb_sessions_db() -> str:
    return os.path.join(os.path.expanduser("~"), ".workbuddy", "workbuddy.db")


def _wb_session_row(session_id: str = "") -> dict | None:
    """从 workbuddy.db 取一个会话行（指定 id / 最近活动的那条）。

    只 SELECT 不写；读不到（DB 不存在 / 被锁）就返回 None，交给上层回退。
    """
    p = _wb_sessions_db()
    if not os.path.isfile(p):
        return None
    try:
        con = sqlite3.connect(p, timeout=2.0)
        con.row_factory = sqlite3.Row
        try:
            if session_id:
                row = con.execute(
                    "SELECT id, cwd, title FROM sessions "
                    "WHERE id = ? AND deleted_at IS NULL", (session_id,)).fetchone()
            else:
                row = con.execute(
                    "SELECT id, cwd, title FROM sessions "
                    "WHERE deleted_at IS NULL "
                    "ORDER BY COALESCE(last_activity_at, updated_at, created_at) DESC "
                    "LIMIT 1").fetchone()
        finally:
            con.close()
        return dict(row) if row else None
    except Exception:
        return None


def _wb_session_target() -> dict | None:
    """投递目标：优先活会话；一个活的都没有就取 DB 里最近活动的那个会话。

    返回 {sessionId, cwd, title, port(可空), src}；一个都找不到返回 None。
    """
    live = wb_live_sessions(force=True)
    if live:
        s = live[0]
        row = _wb_session_row(s["sessionId"]) or {}
        return {"sessionId": s["sessionId"], "cwd": str(row.get("cwd") or ""),
                "title": str(row.get("title") or ""), "port": s["port"],
                "src": "live"}
    row = _wb_session_row()
    if not row or not row.get("id"):
        return None
    return {"sessionId": str(row["id"]), "cwd": str(row.get("cwd") or ""),
            "title": str(row.get("title") or ""), "port": None, "src": "db"}


def _wb_port_for_cwd(cwd: str) -> int | None:
    """找一个 cwd 与该会话一致的 worker 端口（resume 要带 cwd，得投给对的人）。"""
    if not cwd:
        return None
    secret = wb_gateway_secret()
    if not secret:
        return None
    want = os.path.normcase(os.path.normpath(cwd.replace("/", os.sep)))
    for _pid, port in _workbuddy_pid_ports():
        code, text = wb_rest(port, "/api/v1/info", secret, timeout=4.0)
        if code != 200:
            continue
        try:
            got = str((json.loads(text).get("data") or {}).get("cwd") or "")
        except Exception:
            continue
        if got and os.path.normcase(os.path.normpath(got.replace("/", os.sep))) == want:
            return port
    return None


def _wb_worker_api_port() -> int | None:
    """返回第一个真正响应 worker API 的端口。

    `_list_workbuddy_ports()` 会把 WorkBuddy 所有进程的监听端口都算进来
    （主进程、渲染进程、更新服务、IPC…），其中只有 worker 那一个认
    `/api/v1/*`。拿 `ports[0]` 当兜底等于赌"端口号最小的是 worker"——
    本机实测 18488 排第一，它回的是
    `404 {"ok":false,"error":"Not Found"}`，表现就是「ACP connect 失败」。
    """
    secret = wb_gateway_secret()
    if not secret:
        return None
    for _pid, port in _workbuddy_pid_ports():
        code, _text = wb_rest(port, "/api/v1/info", secret, timeout=2.0)
        if code == 200:
            return port
    return None


def wb_acp_deliver(text: str, session: dict | None = None) -> dict:
    """走 ACP `session/prompt` 把一句话投进会话（不要求该会话是活会话）。

    与 REST reply 的差别：REST 是静默注入（要求活会话、不广播）；ACP 是桌面
    界面自己在用的通道，落库记录的 providerData 带 startsNewUserRequest=true，
    与界面手打的消息同构。

    注意：WorkBuddy 5.8.2 起，界面只在「自己刷新会话时」读会话数据（worker 以
    acp=false 运行，界面侧不持有 ACP 连接），所以消息落库后要切一下会话才可见。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "kind": "reply", "err": "内容为空"}
    secret = wb_gateway_secret()
    if not secret:
        return {"ok": False, "kind": "reply",
                "err": "未取到 WorkBuddy 网关密钥（WorkBuddy 桌面端未在运行？）"}
    tgt = session or _wb_session_target()
    if not tgt or not tgt.get("sessionId"):
        return {"ok": False, "kind": "reply",
                "err": "找不到可投递的会话（WorkBuddy 里还没有任何对话）"}
    sid, cwd = tgt["sessionId"], tgt.get("cwd") or ""
    port = tgt.get("port") or _wb_port_for_cwd(cwd)
    if not port:
        port = _wb_worker_api_port()
    if not port:
        return {"ok": False, "kind": "reply", "err": "没有可用的 WorkBuddy worker 端口"}

    code, body = _wb_http(port, "/api/v1/acp/connect", secret, method="POST",
                          timeout=8.0)
    if code != 200:
        return {"ok": False, "kind": "reply", "port": port,
                "err": f"ACP connect 失败：HTTP {code} {body[:120]}"}
    try:
        cid = json.loads(body).get("connectionId") or ""
    except Exception:
        cid = ""
    if not cid:
        return {"ok": False, "kind": "reply", "port": port,
                "err": "ACP connect 没返回 connectionId"}
    try:
        _wb_acp_rpc(port, secret, cid, 1, "initialize",
                    {"protocolVersion": 1, "capabilities": {},
                     "clientInfo": {"name": WB_ACP_CLIENT_NAME, "version": "1.0"}},
                    timeout=20.0)
        if cwd:
            _wb_acp_rpc(port, secret, cid, 2, "session/resume",
                        {"sessionId": sid, "cwd": cwd}, timeout=40.0)
        resp, notes = _wb_acp_rpc(port, secret, cid, 3, "session/prompt",
                                  {"sessionId": sid,
                                   "prompt": [{"type": "text", "text": text}]},
                                  timeout=ACP_DELIVER_TIMEOUT, abort_after=1)
    finally:
        _wb_http(port, "/api/v1/acp", secret, method="DELETE",
                 headers={"acp-connection-id": cid}, timeout=5.0)

    err = (resp or {}).get("error")
    if err:
        return {"ok": False, "kind": "reply", "port": port, "sessionId": sid,
                "err": f"ACP prompt 被拒：{err.get('code')} {str(err.get('message'))[:120]}"}
    if not resp and not notes:
        # 既没收到响应、也没收到任何轮次通知，说明服务端根本没认领这次 prompt
        return {"ok": False, "kind": "reply", "port": port, "sessionId": sid,
                "err": "ACP prompt 没有响应（超时）"}
    # notes 非空 = 服务端已开始这一轮（接受了 prompt）；提前断开不影响它跑完
    return {"ok": True, "kind": "reply", "port": port, "sessionId": sid,
            "via": "acp", "accepted": bool(notes), "events": notes,
            "detail": "已投递到会话（在 WorkBuddy 里切一下会话即可看到）"}


def wb_cli_path() -> str:
    """WorkBuddy CLI 入口：返回**能直接交给 node 跑**的那个 js/mjs 文件。

    别死认 `bin/codebuddy`：它只是个薄包装，内部 require('../dist/codebuddy')，
    而 WorkBuddy 2026-10-14 更新后 dist 里只剩 `codebuddy-lite-wb.mjs`
    （改版换名），照旧路径跑只会得到 "Cannot find module '../dist/codebuddy'"。
    这里按打包形态从"完整包"到"精简包"再到"老包装"依次探测，谁在就用谁。
    """
    la = os.environ.get("LOCALAPPDATA") or ""
    if not la:
        return ""
    cli = os.path.join(la, "Programs", "WorkBuddy", "resources",
                       "app.asar.unpacked", "cli")
    for rel in (("dist", "codebuddy.js"),
                ("dist", "codebuddy-headless.js"),
                ("dist", "codebuddy-lite-wb.mjs"),
                ("bin", "codebuddy")):
        p = os.path.join(cli, *rel)
        if os.path.isfile(p):
            return p
    return ""


def wb_cli_new_job(text: str, cwd: str | None = None) -> dict:
    """CLI 回退：没有活的 serve 实例时，直接起一个 headless 会话（每次独立会话）。"""
    cli = wb_cli_path()
    if not cli:
        return {"ok": False, "kind": "job",
                "err": "没有可用的 worker 端口，也没找到 WorkBuddy CLI"}
    node = shutil.which("node") or "node"
    try:
        # encoding 必须显式给 utf-8：系统默认是 GBK，会把子进程输出里的中文解成乱码
        # （报错信息里的用户名 忘尘 → 蹇樺皹，之前排查时被这个误导过）。
        r = subprocess.run([node, cli, "-p", text], cwd=cwd or None,
                           capture_output=True, text=True, timeout=180,
                           encoding="utf-8", errors="replace",
                           creationflags=SUB_NO_WINDOW)
    except Exception as e:
        return {"ok": False, "kind": "job", "err": f"CLI 调用失败：{e}"}
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()
        return {"ok": False, "kind": "job",
                "err": f"CLI 退出码 {r.returncode}：{tail[:200]}"}
    return {"ok": True, "kind": "job", "detail": "已通过 CLI 新建任务（无网关 worker）",
            "text": (r.stdout or "").strip()[:200]}


def wb_new_job(text: str, cwd: str | None = None, name: str | None = None) -> dict:
    """派发一个新任务：优先 REST POST /api/v1/jobs，无可用 worker 时回退 CLI。"""
    cfg = wb_job_cfg_get()
    cwd = (cwd or cfg.get("cwd") or "").strip()
    name = (name or "").strip() or text.strip()[:24] or "设备语音任务"
    secret = wb_gateway_secret()
    if secret:
        cands = [s["port"] for s in wb_live_sessions()]
        for p in _list_workbuddy_ports():
            if p not in cands:
                cands.append(p)
        job: dict = {"prompt": text, "name": name}
        if cwd:
            job["cwd"] = cwd
        for k in ("agent", "model"):
            if cfg.get(k):
                job[k] = cfg[k]
        err = "没有可用的 WorkBuddy worker 端口"
        for port in cands:
            code, body = wb_rest(port, "/api/v1/jobs", secret, method="POST",
                                 body=job, timeout=30.0)
            if code == 200:
                try:
                    data = json.loads(body).get("data") or {}
                except Exception:
                    data = {}
                return {"ok": True, "kind": "job", "port": port,
                        "jobId": data.get("id"), "sessionId": data.get("sessionId"),
                        "detail": "已派发新任务"}
            if code == 404:
                continue            # 该端口不是 REST worker，换下一个
            if code in (401, 403):
                with _wb_lock:      # 密钥可能因桌面重启换了，清缓存下次重取
                    _wb_cache["secret"] = ""
                    _wb_cache["secret_at"] = 0.0
                return {"ok": False, "kind": "job",
                        "err": f"网关鉴权失败（HTTP {code}），请稍后重试"}
            err = f"HTTP {code}: {body[:160]}"
        if cands:
            return {"ok": False, "kind": "job", "err": err}
    return _wb_cli_fallback(text, cwd or None)

def _wb_fallback_hint(raw: str) -> str:
    """把回退失败翻译成"缺什么 + 下一步做什么"。这句话会原样进设备回执。"""
    if not wb_gateway_secret(force=True):
        return ("WorkBuddy 本地网关没在运行（取不到网关密钥）："
                "请在 WorkBuddy 里打开或跑一个会话后重试")
    if not wb_cli_path():
        return "没有可用的投递通道：网关不在线，也没找到 WorkBuddy CLI"
    if "Authentication required" in raw or "/login" in raw:
        return "CLI 回退不可用（需先在终端 /login 一次），且没有可用的网关端口"
    if "Cannot find module" in raw:
        return "WorkBuddy CLI 入口已变更（升级后换名），CLI 回退不可用"
    return "投递失败：" + (raw[:80] or "未知原因")

def _wb_cli_fallback(text: str, cwd: str | None) -> dict:
    """没有网关 worker 时的兜底：起一个 headless CLI 会话。

    失败一律换成可执行的提示（见 _wb_fallback_hint），原始错误塞进 detail ——
    设备屏幕只有一行字，node 的堆栈放上去等于没说。
    """
    res = wb_cli_new_job(text, cwd)
    if res.get("ok"):
        return res
    raw = str(res.get("err") or "")
    res["detail"] = raw
    res["err"] = _wb_fallback_hint(raw)
    return res


def wb_deliver(text: str, target: str = "reply") -> dict:
    """统一投递入口。target: reply=回复当前会话 / job=新建任务。

    reply 走 ACP 优先（不要求会话是活的），失败再回退 REST reply ——
    桌面端没打开会话时只有 ACP 这条路能进。
    """
    text = (text or "").strip()
    if not text:
        return {"ok": False, "kind": target, "err": "内容为空"}
    if target == "job":
        return wb_new_job(text)
    res = wb_acp_deliver(text)
    if res.get("ok"):
        return res
    res2 = wb_reply_live(text)
    if res2.get("ok"):
        res2["via"] = "rest"
        res2["detail"] = str(res2.get("detail") or "") + "（ACP 未成功，已回退 REST）"
        res2["acp_err"] = res.get("err")
        return res2
    res["rest_err"] = res2.get("err")
    return res


def wb_status_report() -> None:
    """把投递层现状一次性打出来：候选端口 → 是否 ACP worker → 是否 REST → 密钥/活会话。

    「投递失败」九成是因为没有本地网关 worker（没有它就拿不到密钥，REST 走不了，
    会一路回退到 CLI）。这个报告就是用来一眼分清"是 worker 没起"还是别的问题。
    """
    print("=" * 68)
    print("  WorkBuddy 投递层自检")
    print("=" * 68)
    pairs = _workbuddy_pid_ports()
    print("[1] 候选监听端口（WorkBuddy / node 相关进程）: %d 个" % len(pairs))
    for pid, port in pairs:
        print("     :%-6d pid=%-6d %s" % (port, pid, _process_image_name(pid) or "?"))
    if not pairs:
        print("     ** 一个都没有：WorkBuddy 桌面可能没在运行 **")
    workers = []
    for pid, port in pairs:
        cid = probe_worker(port)
        mark = "ACP worker" if cid else "-"
        code_live, _b = wb_rest(port, "/api/v1/sessions/live", "", timeout=4.0)
        code_jobs, _b2 = wb_rest(port, "/api/v1/jobs", "", method="POST",
                                 body={}, timeout=4.0)
        is_rest = code_live in (200, 401, 403)
        if cid:
            workers.append(port)
        print("     :%-6d %-10s REST(live)=%-5s REST(jobs)=%-5s %s"
              % (port, mark, code_live, code_jobs,
                 "← REST 网关" if is_rest else ""))
    print("[2] 网关密钥：%s" % ("已拿到（长度 %d）" % len(wb_gateway_secret(force=True))
                                if wb_gateway_secret(force=True) else "**没拿到**"))
    if not wb_gateway_secret(force=True):
        print("     密钥来自 worker 进程的环境块（CODEBUDDY_GATEWAY_AUTH=password + "
              "CODEBUDDY_GATEWAY_PASSWORD）；没有 --serve worker 就没有它。")
    print("[3] 活会话：%s" % (json.dumps(wb_live_sessions(force=True), ensure_ascii=False)
                              if wb_gateway_secret() else "（无密钥，跳过）"))
    print("[4] CLI 回退入口：%s" % (wb_cli_path() or "**没找到**"))
    print("[5] 新任务默认参数：%s" % json.dumps(wb_job_cfg_get(), ensure_ascii=False))
    print("=" * 68)

def wb_gateway_state() -> dict:
    """投递层现状：候选端口 / 有没有网关密钥 / 网关算不算在线。

    网关密钥只在有 `--serve` worker 时才读得到（它由桌面端随机生成后经环境变量
    注入 worker 进程），所以"拿得到密钥"就等于"本地网关在线"。没有它，REST
    投递（回复活会话 / 新建任务）全都走不了，只能退到 CLI。
    """
    ports = _list_workbuddy_ports()
    secret = bool(wb_gateway_secret())
    return {"ports": ports, "count": len(ports), "secret": secret,
            "online": secret, "cli": bool(wb_cli_path())}

def wb_live_overview() -> dict:
    """前端用的一次性概览：网关状态 + 密钥/CLI 可用性 + 活会话 + 新任务默认参数。"""
    gateway = wb_gateway_state()
    live = wb_live_sessions(force=True) if gateway["secret"] else []
    return {"ok": True, "secret": gateway["secret"], "gateway": gateway,
            "cli": gateway["cli"], "sessions": live, "job": wb_job_cfg_get()}


# ===================== 本地 ACP 客户端 =====================

def probe_worker(port: int):
    """探测端口是否为 ACP worker：POST connect。

    返回 connectionId（并立即 DELETE 释放）；非 worker（404 等）返回 None。
    """
    base = f"http://127.0.0.1:{port}"
    cid = None
    try:
        req = urllib.request.Request(
            base + ACP_CONNECT_PATH, data=b"",
            headers=ACP_SEC_HDR, method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            d = json.loads(r.read().decode("utf-8"))
        cid = str(d.get("connectionId") or "") or None
    except Exception:
        return None
    if cid:
        try:
            req = urllib.request.Request(
                base + ACP_PATH_STR,
                headers={**ACP_SEC_HDR, "acp-connection-id": cid},
                method="DELETE")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass
    return cid


class AcpConnection:
    """单 worker + 单会话的 ACP 连接（线程化，按需创建）。

    流程：connect → initialize（POST）→ session/load（POST，一次性回放该会话
    已有事件后 EOF）→ GET standalone SSE 长开订阅（30s 心跳）。服务端把
    notification 与服务端扩展请求（如 _codebuddy.ai/question）都推到该订阅上。

    设备作答走另一条官方通道：任何连接都能用 post_request 发
    _codebuddy.ai/resolveInterruption（服务端 handleResolveInterruption 只按
    sessionId 查会话，不校验连接归属），因此不必成为会话 owner、也不与桌面端
    抢连接。详见设计文档「十二、作答通道修正」。
    """

    def __init__(self, port: int, session_id: str, cwd: str,
                 on_event, loop) -> None:
        self._base = f"http://127.0.0.1:{port}"
        self._port = port
        self._sid = session_id
        self._cwd = cwd
        self._on_event = on_event
        self._loop = loop
        self._cid = ""
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._ok = False
        self._thread: threading.Thread | None = None
        self._rpc_seq = 0
        self._req_seq = 0          # post_request 的请求 id 自增（形如 ans-1）

    @property
    def port(self) -> int:
        return self._port

    @property
    def session_id(self) -> str:
        return self._sid

    @property
    def alive(self) -> bool:
        """长流是否仍在（daemon 据此决定复用还是重建）。"""
        return (self._ok and not self._stop.is_set()
                and self._thread is not None and self._thread.is_alive())

    def start(self) -> bool:
        self._thread = threading.Thread(
            target=self._run,
            name=f"acp-{self._port}-{self._sid[:8] or 'sentry'}", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=25.0)
        return self._ok

    def _release(self) -> None:
        """尽力 DELETE 释放服务端连接（幂等，失败忽略）。"""
        if not self._cid:
            return
        try:
            req = urllib.request.Request(
                self._base + ACP_PATH_STR,
                headers={**ACP_SEC_HDR, "acp-connection-id": self._cid},
                method="DELETE")
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        self._ready.set()   # 避免 start() 空等到超时
        self._release()

    def post_result(self, rpc_id, result: dict) -> None:
        """向 worker 回 JSON-RPC result（独立短连接 + 线程）。"""
        body = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
        threading.Thread(target=self._post_result_blocking,
                         args=(body,), daemon=True).start()

    def post_request(self, method: str, params: dict, tag: str = "req") -> None:
        """向 worker 发一条客户端→服务端的 JSON-RPC 请求（短连接 + 线程）。

        设备作答走这里：method="_codebuddy.ai/resolveInterruption"，params=
        {sessionId, toolCallId, decision, answers}。请求 id 用 "<tag>-N" 字符串，
        daemon 在 _acp_post 事件里按前缀识别这条响应用途。
        服务端只按 sessionId 查会话，不要求我们把该会话挂载在自己名下。
        """
        self._req_seq += 1
        body = {"jsonrpc": "2.0", "id": f"{tag}-{self._req_seq}",
                "method": method, "params": params}
        threading.Thread(target=self._post_result_blocking,
                         args=(body,), daemon=True).start()

    # ---- 内部实现 ----

    def _emit(self, event: dict) -> None:
        # 标记来源端口/会话，daemon 据此找到投递答案的连接
        try:
            event["_src_port"] = self._port
            event["_src_sid"] = self._sid
        except (TypeError, AttributeError):
            pass
        try:
            self._loop.call_soon_threadsafe(self._safe_emit, event)
        except RuntimeError:
            pass

    def _safe_emit(self, event: dict) -> None:
        try:
            r = self._on_event(event)
            if asyncio.iscoroutine(r):
                asyncio.ensure_future(r)
        except Exception:
            pass

    def _post_result_blocking(self, body: dict) -> None:
        headers = {**ACP_SEC_HDR, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "acp-connection-id": self._cid}
        req = urllib.request.Request(
            self._base + ACP_PATH_STR,
            data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        resp = b""
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                resp = r.read()
        except urllib.error.HTTPError as exc:
            # 4xx/5xx 的正文里才是 JSON-RPC 错误（如 writer_occupied），读出来
            try:
                resp = exc.read() or b""
            except Exception:
                resp = b""
            if not resp:
                self._emit({"_acp_error": f"HTTP {exc.code} {exc.reason}"})
                return
        except Exception as exc:
            self._emit({"_acp_error": str(exc)})
            return
        self._emit({"_acp_post": {"id": body.get("id"),
                                  "resp": resp.decode("utf-8", errors="replace")}})

    def _do_connect(self) -> bool:
        req = urllib.request.Request(
            self._base + ACP_CONNECT_PATH, data=b"",
            headers=ACP_SEC_HDR, method="POST")
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8"))
        self._cid = str(d.get("connectionId") or "")
        return bool(self._cid)

    def _short_post(self, message: dict, timeout: float = 15.0):
        """短连接 POST 一条 JSON-RPC，取同 id 响应后返回。"""
        data = json.dumps(message).encode("utf-8")
        headers = {**ACP_SEC_HDR, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "acp-connection-id": self._cid}
        req = urllib.request.Request(
            self._base + ACP_PATH_STR, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                obj = self._parse_line(raw)
                if obj and obj.get("id") == message["id"]:
                    return obj
        return None

    @staticmethod
    def _parse_line(raw: bytes):
        s = raw.decode("utf-8", errors="replace").strip()
        if not s:
            return None
        if s.startswith("data:"):
            s = s[5:].strip()
        if not s.startswith("{"):
            return None
        try:
            return json.loads(s)
        except ValueError:
            return None

    def _mount(self) -> None:
        """connect → initialize → session/load（含该会话的一次性回放）。

        走到这里的三步都是 POST（请求-响应），服务端按 acp-connection-id 关联
        连接状态（实测：同 id 的新连接可直接发请求，不会报未初始化）。
        真正的推送通道是 GET standalone SSE，见 _subscribe（load 的 POST 响应
        实测约 74KB 回放后即 EOF，不能当长连接用）。
        """
        if not self._do_connect():
            raise RuntimeError("connect failed")
        self._rpc_seq += 1
        resp = self._short_post(
            {"jsonrpc": "2.0", "id": self._rpc_seq, "method": "initialize",
             "params": {"protocolVersion": 1, "capabilities": {},
                        "clientInfo": {"name": "wb-console", "version": "1.0"}}})
        if not resp or "result" not in resp:
            raise RuntimeError("initialize failed")

        if not self._sid:
            return   # 端口哨兵：无会话，initialize 后直接去订阅（保持连接存活）

        # session/load：响应流里会回放该会话已有事件，读完即结束。
        self._rpc_seq += 1
        load_req = urllib.request.Request(
            self._base + ACP_PATH_STR,
            data=json.dumps(
                {"jsonrpc": "2.0", "id": self._rpc_seq, "method": "session/load",
                 "params": {"sessionId": self._sid, "cwd": self._cwd,
                            "mcpServers": []}}).encode("utf-8"),
            headers={**ACP_SEC_HDR, "Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     "acp-connection-id": self._cid}, method="POST")
        with urllib.request.urlopen(load_req, timeout=ACP_LOAD_TIMEOUT) as r:
            for raw in r:
                if self._stop.is_set():
                    break
                obj = self._parse_line(raw)
                if obj:
                    self._emit(obj)

    def _subscribe(self):
        """GET standalone SSE：服务端→客户端的推送通道（30s 一次心跳）。

        必须带 Accept: text/event-stream，否则服务端 406；同一 connectionId
        只允许一条订阅（重复 GET 会 409）。
        """
        req = urllib.request.Request(
            self._base + ACP_PATH_STR,
            headers={**ACP_SEC_HDR, "Accept": "text/event-stream",
                     "acp-connection-id": self._cid}, method="GET")
        return urllib.request.urlopen(req, timeout=ACP_STREAM_IDLE)

    def _run(self) -> None:
        """挂载（connect→initialize→load→GET 订阅）；断线后整体重挂载。

        首次挂载失败直接退出（daemon 下一轮会再试）；已挂载过则自行退避重挂载，
        否则服务端重启/连接失效后该会话永久收不到提问。
        """
        delay = ACP_REMOUNT_BASE
        attached = False
        while not self._stop.is_set():
            try:
                self._mount()
                r = self._subscribe()
            except Exception as exc:
                self._ok = False
                self._ready.set()
                if not attached:
                    self._emit({"_acp_error": f"startup: {exc}"})
                    return
                self._emit({"_acp_error":
                            f"remount 失败: {exc}（{delay:.0f}s 后重试）"})
                if self._stop.wait(delay):
                    break
                delay = min(delay * 2, ACP_REMOUNT_MAX)
                continue
            self._ok = True
            self._ready.set()
            if attached:
                self._emit({"_acp_info": f"已重连 :{self._port} {self._sid[:8]}"})
            attached = True
            delay = ACP_REMOUNT_BASE
            try:
                with r:
                    for raw in r:
                        if self._stop.is_set():
                            break
                        obj = self._parse_line(raw)
                        if obj:
                            self._emit(obj)
                reason = "服务端关闭订阅流"
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
            self._ok = False
            if self._stop.is_set():
                break
            self._emit({"_acp_error":
                        f"sub: {reason}（{delay:.0f}s 后重挂载）"})
            self._release()   # 旧 cid 已失效，释放后整体重建
            if self._stop.wait(delay):
                break
        self._ready.set()

# ===================== wb_balance 内联 =====================

# 凭据读取已迁到 wb_credential.py（官方 OAuth 明文凭据 + 自动刷新）：
# 原先在此直读 workbuddy-desktop.info 的 find_auth_path / load_auth 已删除——
# WorkBuddy 5.6 起该文件的 accessToken 变成 $wbEncrypted 加密信封，读出来
# 也只是个 dict，无法再当 Bearer 用。

def _system_proxy() -> str | None:
    if winreg is None:
        return None
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
        winreg.CloseKey(key)
    except OSError:
        return None
    if enable and server:
        return server
    return None

def _origin_of(url: str) -> str:
    """取 URL 的 scheme://host，用于拼与请求 host 一致的 Origin/Referer。"""
    try:
        scheme, rest = url.split("://", 1)
        return f"{scheme}://{rest.split('/', 1)[0]}"
    except ValueError:
        return "https://copilot.tencent.com"

def fetch_balance(auth: dict, timeout: float = 15.0) -> tuple[float, float]:
    token = auth["access_token"]
    uid = auth["uid"]
    if isinstance(token, dict) and token.get("$wbEncrypted"):
        raise RuntimeError(
            "WorkBuddy 登录态已加密（$wbEncrypted 信封），密钥运行时下发、磁盘不可得；"
            "请执行 python wb_credential.py login 让 AIWK 持有自己的明文凭据")
    if not token or not uid:
        raise RuntimeError("WorkBuddy 登录信息不可用（accessToken/uid 缺失）")

    # 官方桌面端调 billing 接口会带浏览器形态的 Origin/Referer 与客户端标识；
    # 缺失时网关的一致性校验会拒（返回 HTML 错误页而非 JSON）。
    origin = _origin_of(BAL_API_URL)
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Go-http-client/1.1",
        "Authorization": f"Bearer {token}",
        "X-User-Id": str(uid),
        "X-Client-Platform": "web",
        "Origin": origin,
        "Referer": f"{origin}/profile/plans-usage",
    }
    if auth.get("domain"):
        headers["X-Domain"] = auth["domain"]
    if auth.get("enterprise_id"):
        headers["X-Enterprise-Id"] = str(auth["enterprise_id"])
        headers["X-Tenant-Id"] = str(auth["enterprise_id"])

    body = {
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": BAL_PRODUCT_CODE,
        "Status": [0, 3],
        "PackageStartTimeRangeBegin": BAL_RANGE_BEGIN,
        "PackageStartTimeRangeEnd": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    req = urllib.request.Request(
        BAL_API_URL, data=json.dumps(body).encode("utf-8"),
        headers=headers, method="POST")
    proxy = _system_proxy()
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"WorkBuddy 余额接口返回 {resp.status}")
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"WorkBuddy 余额接口返回 {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"WorkBuddy 接口请求失败: {exc.reason}") from exc

    try:
        accounts = payload["data"]["Response"]["Data"]["Accounts"]
    except (KeyError, TypeError):
        raise RuntimeError("WorkBuddy 余额格式无法识别（平台可能改版）")

    remaining = 0.0
    total = 0.0
    for account in accounts or []:
        remaining += float(account.get("CycleCapacityRemainPrecise") or 0.0)
        total += float(account.get("CycleCapacitySizePrecise") or 0.0)
    return remaining, total

def _load_credit_auth() -> tuple[dict | None, str]:
    """解析周期积分所需凭据，返回 (auth, reason)。

    凭据优先取 AIWK 自有副本（wb_credential.py，走官方 OAuth 拿明文 token）。
    WorkBuddy 桌面端 5.6 起把 workbuddy-desktop.info 的 accessToken 改成
    ``$wbEncrypted`` 加密信封（AES-256-GCM，密钥运行时由原生模块下发、磁盘
    不可得），因此该文件不再作为凭据来源，只用于给出可读的失败原因。
    """
    try:
        import wb_credential
    except Exception as exc:  # 模块缺失 / 语法错误都不该拖垮 daemon
        return None, f"wb_credential 模块不可用: {exc}"
    try:
        auth, reason = wb_credential.resolve()
    except Exception as exc:
        return None, f"凭据解析失败: {exc}"
    return auth, (reason or "")

# ===================== daemon 核心 =====================


# ===================== 设备语音的文字链路 =====================
# 设备录到的音频 → 虚拟声卡（VB-CABLE）播放端 → 微信输入法听写 → 本进程取字
# → 按设备上选的目标投递（reply / job / manual）。
#
# 三个基础件全部只用标准库 + ctypes：
#   _CableWriter  WinMM(MME) 流式播放，把 16k 单声道 PCM 写进 CABLE Input
#   _press_hotkey SendInput 敲一下输入法的语音快捷键（默认 Ctrl+Alt+V）
#   _RelayWindow  原生 EDIT 窗口，抢焦点接输入法打出来的字，供桥读走
#
# 参考实现（zhongdan110/ai-passport-workbuddy）用 sounddevice 播音频，但
# PortAudio 初始化会把线程的 COM 单元模型钉成 STA，而 bleak 的 WinRT 后端要求
# MTA —— 两者同进程会互相破坏（参考实现得在 import sounddevice 之前
# CoInitializeEx(MTA)）。我们和 bleak 同进程，就不引这个隐患了。

# 虚拟声卡播放端名里包含的字符串。
# ⚠ 必须短：WinMM 的设备名上限是 32 个字符，完整名
# "CABLE Input (VB-Audio Virtual Cable)" 会被截成 "CABLE Input (VB-Audio Virtual C"，
# 拿完整长串去搜永远搜不到（第一次就是这么踩的）。
CABLE_HINT = "CABLE Input"              # 标准版播放端（内部环回到 CABLE Output）
CABLE_HINT_ALT = "VB-Audio"             # 兜底：任何 VB-Audio 播放端
CABLE_HINT_SKIP = "16ch"                # 多声道变体，写进去 CABLE Output 收不到
CABLE_RATE = 16000                      # 设备采样率；MME 接受 16k，由系统重采样
CABLE_CHANNELS = 2                      # 统一立体声：单声道直接塞进去会"音调全错"
CABLE_BUF_SECONDS = 2.0                 # 缓冲上限；超了丢最旧（说话时新鲜度优先）
CABLE_PERIOD_MS = 100                   # 每个 WinMM 缓冲块的时长
CABLE_QUEUE_BLOCKS = 4                  # 在途块数（4×100ms ≈ 400ms 余量）
# 文字链路总开关：关掉后行为退回"只存 WAV + 回执已存录音"。
# 自检/单元测试必须置 False —— 传动流程会抢焦点、弹中转窗口、注入组合键，
# 在测试里做这些动作会打扰用户桌面。
VOICE_ASR_ENABLED = True
# 输入法语音输入的唤起快捷键（可用控制台配置 voice_hotkey 覆盖）。
#
#   微信输入法（WeType 2.1.4.6，2026-10-14 装的那版）：ctrl+win（当前默认）
#       「语音输入」页里有两个快捷键：
#         启动语音输入（免按）= Ctrl + Win + Shift —— 按一次开始、再按一次或 Enter 结束
#         按住说话          = Ctrl + Win       —— 整段按住，松手结束
#       两个都能用程序唤起（都验过），但**选"按住说话"那个**：它只有一次按下/松开，
#       不用关心"这一轮到底是谁开的听写"，也不会因为第二次注入失败而一直开着麦。
#       麦克风要在同一个页面里显式选成 CABLE Output。
#       **还必须确认当前生效输入法就是微信输入法**（见 ime_ensure）——
#       否则它会把识别结果丢进剪贴板，永远不进输入框。
#   豆包输入法：**不能用**（2026-10-14 实测结论，别再试了）
#       - 物理按「右Alt+空格」（免按模式）或按住「右Alt」（长按模式）都正常，
#         豆包会听写并把字打进焦点控件；
#       - 但**任何程序注入的按键都唤不起它的语音输入**：同时按下/拟人时序
#         （Alt 先按 350ms 再敲空格）/长按 2 秒/只给硬件扫描码，四组全无反应，
#         状态栏麦克风图标用 PostMessage、SendMessage、真鼠标点击也点不动；
#       - 对照组证明不是"注入被整体过滤"：注入一次 Shift，它状态栏的「中」照样
#         变成「英」。所以它只对"语音快捷键"这一条路做了拒绝（大概率是特意挡
#         自动化开麦）。
#       结论：豆包这条路走不通，默认值换成微信输入法。
VOICE_HOTKEY_DEFAULT = "ctrl+win"

# ---- 两条语音链路 ----
#   ime       ：设备音频 → CABLE Input → 微信输入法听写 → 中转窗口取字 → ACP/REST 投递
#   workbuddy ：设备音频 → CABLE Input → WorkBuddy 自带语音（快捷键 Alt）→ 直接进对话框 → 回车发送
#
# 后者借鉴 g9n9n/remote-workbuddy-voice 的思路：不取字、不投递，让目标软件自己转写。
# 好处是绕开 ACP 写入不共享、积分过期、worker 端口消失这一堆问题；代价是必须
# 把 WorkBuddy 抢到前台（字会打在焦点控件里，抢不到就不能动手）。
# WorkBuddy 5.12.3 打包代码里的默认值：
#   {id:`toggle-voice-recording`, defaultWin:`Alt`, voiceModifierOnly:!0}
#   {id:`toggle-voice-recording-combo`, defaultWin:`Ctrl+D`}
# 两者都挂着 requireFlags:['voiceInputEnabled']，设置里没开「语音输入」按了没反应。
VOICE_MODE_DEFAULT = "ime"


def _link_mode_norm(value) -> str:
    """把 link_mode 规范成 ble/wifi 两个合法值。"""
    v = str(value or "").strip().lower()
    if v in ("wifi", "wi-fi", "tcp", "lan"):
        return "wifi"
    return "ble"


def _voice_mode_norm(value) -> str:
    """把配置里的 voice_mode 规范成两个合法值之一。

    配置是人手改的，也可能被旧版本写成空串：统一在这里归一，
    避免 daemon 与前端各自判一套。
    """
    v = str(value or "").strip().lower()
    if v in ("workbuddy", "wb", "builtin", "native"):
        return "workbuddy"
    if v in ("ime", "input", "wechat"):
        return "ime"
    return VOICE_MODE_DEFAULT
VOICE_WB_HOTKEY = "lalt"      # 也可在控制台配置里用 voice_mode/voice_wb_hotkey 覆盖
VOICE_WB_ENTER_DELAY = 1.5    # 兑底：没等到转写日志时，松开后固定等这么久再回车
VOICE_WB_TEXT_WAIT_S = 15.0   # 等 WorkBuddy 转写上屏的上限（长录音 + 慢模型留足）
VOICE_WB_PROC = ("workbuddy-app.exe", "workbuddy.exe")
VOICE_WB_TITLE = "WorkBuddy"
RELAY_QUIET_S = 1.0                     # 文字静默多久算"说完了"
# 等字上限刻意小于设备的 20 秒等回执上限：宁可回一条"没听清"，也别让设备先超时
# 弹"未收到回执"，那样用户会以为链路坏了。
RELAY_MAX_WAIT_S = 12.0
MIN_INJECT_GAP = 0.3

# 虚拟声卡侧的自动增益：设备麦克风电平偏低，直接喂给输入法容易被 VAD 当静音。
# 目标峰值按"正常说话"来定，最大放大倍数留个上限，免得把底噪一起吹起来。
VOICE_AGC = True
VOICE_TARGET_PEAK = 15000
VOICE_MAX_GAIN = 8.0
VOICE_CABLE_GAIN = 1.0        # 关掉 AGC 时用的固定倍数
VOICE_AGC_FLOOR = 150         # 一块的峰值低于这个数就认为没人在说话，不参与估增益
VOICE_HOLD_TAIL_S = 0.25      # 松手前再留一点：参考实现用 250ms，别把尾音剪掉
VOICE_HPF_HZ = 120.0          # 写入前的高通截止：去掉设备录音里的低频隆隆声
VOICE_RELEASE_GUARD_S = 5.0   # 录音结束后多久还没松手就强制松开（兜底，不是收尾计时）
VOICE_HOLD_MAX_S = 135.0      # 按住的硬上限：设备单次录音 120 秒封顶，留点余量                    # 两次热键注入的最小间隔（防抖）
RELAY_TITLE = "WorkBuddy 语音中转（请勿关闭）"

# 中转窗口的观感：右下角一小块 + 半透明。原来是个 520×150 的大窗压在屏幕底部正中，
# 录音时很挡视线；窗口只在取字期间露一下（用完即收），所以做小做淡就够。
RELAY_WIN_W = 340          # 宽：够放下两三行听写文字
RELAY_WIN_H = 120          # 高
RELAY_WIN_MARGIN = 24      # 距工作区右边/下边
RELAY_WIN_ALPHA = 210      # 不透明度 0-255（210≈82%：字看得清，又不挡底下内容）


# ---- WinMM 常量与结构 ----
_WAVE_FORMAT_PCM = 1
_CALLBACK_NULL = 0
_WAVE_MAPPER = -1
_WHDR_DONE = 0x00000001
_MMSYSERR_NOERROR = 0
_MAXPNAMELEN = 32


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1          # C 里是 18 字节（自然对齐会补成 20；偏移本来就一致）
    _fields_ = [
        ("wFormatTag", ctypes.c_ushort),
        ("nChannels", ctypes.c_ushort),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_ushort),
        ("wBitsPerSample", ctypes.c_ushort),
        ("cbSize", ctypes.c_ushort),
    ]


class _WAVEOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", ctypes.c_ushort),
        ("wPid", ctypes.c_ushort),
        ("vDriverVersion", ctypes.c_uint32),
        ("szPname", ctypes.c_wchar * _MAXPNAMELEN),
        ("dwFormats", ctypes.c_uint32),
        ("wChannels", ctypes.c_ushort),
        ("wReserved1", ctypes.c_ushort),
        ("dwSupport", ctypes.c_uint32),
    ]


class _WAVEHDR(ctypes.Structure):
    pass


_WAVEHDR._fields_ = [
    ("lpData", ctypes.c_void_p),
    ("dwBufferLength", ctypes.c_uint32),
    ("dwBytesRecorded", ctypes.c_uint32),
    ("dwUser", ctypes.c_void_p),
    ("dwFlags", ctypes.c_uint32),
    ("dwLoops", ctypes.c_uint32),
    ("lpNext", ctypes.POINTER(_WAVEHDR)),
    ("reserved", ctypes.c_void_p),
]

if sys.platform == "win32":
    _winmm = ctypes.WinDLL("winmm", use_last_error=True)
    _winmm.waveOutGetNumDevs.restype = ctypes.c_uint
    _winmm.waveOutGetDevCapsW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_WAVEOUTCAPSW),
                                          ctypes.c_uint)
    _winmm.waveOutOpen.argtypes = (ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                   ctypes.POINTER(_WAVEFORMATEX), ctypes.c_void_p,
                                   ctypes.c_void_p, ctypes.c_uint)
    _winmm.waveOutPrepareHeader.argtypes = (ctypes.c_void_p, ctypes.POINTER(_WAVEHDR),
                                            ctypes.c_uint)
    _winmm.waveOutWrite.argtypes = (ctypes.c_void_p, ctypes.POINTER(_WAVEHDR),
                                    ctypes.c_uint)
    _winmm.waveOutUnprepareHeader.argtypes = (ctypes.c_void_p, ctypes.POINTER(_WAVEHDR),
                                              ctypes.c_uint)
    _winmm.waveOutClose.argtypes = (ctypes.c_void_p,)
    _winmm.waveOutReset.argtypes = (ctypes.c_void_p,)
else:  # pragma: no cover - 只为让非 Windows 上能 import
    _winmm = None


def _mono_to_stereo(pcm: bytes) -> bytes:
    """单声道 → 立体声（L=R）。

    设备回传的是单声道，而虚拟声卡的流是立体声。**必须显式复制**：
    直接把单声道样本塞进去，每两个样本会被当成一对 (L,R)，波形被拆到两个声道、
    等效速率减半 —— 表现是"有声音但音调全错"。参考实现踩过这个坑，单测抓不到。
    """
    if not pcm:
        return b""
    src = array.array("h")
    src.frombytes(pcm)
    out = array.array("h")
    for value in src:
        out.extend((value, value))
    return out.tobytes()


def find_cable_device(hint: str = "") -> tuple[int, str]:
    """按名字找虚拟声卡的播放端，返回 (设备号, 设备名)；找不到回 (-1, "")。

    只枚举、不打开 —— 单独提供出来是为了让自检和日志能说清"到底看到了什么设备"。
    优先级：hint（默认 "CABLE Input"）→ 任何 VB-Audio 播放端；一律跳过 16ch 变体。
    """
    if _winmm is None:
        return -1, ""
    primary = (hint or CABLE_HINT).lower()
    caps = _WAVEOUTCAPSW()
    fallback: tuple[int, str] = (-1, "")
    for dev in range(_winmm.waveOutGetNumDevs()):
        if _winmm.waveOutGetDevCapsW(dev, ctypes.byref(caps), ctypes.sizeof(caps)) != _MMSYSERR_NOERROR:
            continue
        name = caps.szPname or ""
        low = name.lower()
        if CABLE_HINT_SKIP in low:
            continue
        if primary in low:
            return dev, name
        if fallback[0] < 0 and CABLE_HINT_ALT.lower() in low:
            fallback = (dev, name)
    return fallback


def _clip16(v: float) -> int:
    if v > 32767:
        return 32767
    if v < -32768:
        return -32768
    return int(v)

def _apply_gain(pcm_mono: bytes, gain: float) -> bytes:
    """整块乘一个倍数（带硬限幅）。只用于写虚拟声卡的那份，不动存档的 WAV。"""
    if gain == 1.0 or not pcm_mono:
        return pcm_mono
    src = array.array("h")
    src.frombytes(pcm_mono[:len(pcm_mono) // 2 * 2])
    return array.array("h", (_clip16(x * gain) for x in src)).tobytes()

class _HighPass:
    """单路二阶巴特沃斯高通（Direct Form I），按块调用、状态跨块保留。

    为什么要有它：真机录音的 0–150Hz 占了约 11% 的能量（干净语音样本是 0%），
    放大之后这段隆隆声会先把 AGC 的峰值占掉，语音反而没被抬起来。先砍掉再放大。
    """

    def __init__(self, rate: int, cutoff: float) -> None:
        import math as _m
        w = 2.0 * _m.pi * cutoff / rate
        cw, sw = _m.cos(w), _m.sin(w)
        q = 1.0 / _m.sqrt(2.0)              # Butterworth 的 Q
        alpha = sw / (2.0 * q)
        b0, b1, b2 = (1 + cw) / 2, -(1 + cw), (1 + cw) / 2
        a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
        self._b = (b0 / a0, b1 / a0, b2 / a0)
        self._a = (a1 / a0, a2 / a0)
        self._x1 = self._x2 = self._y1 = self._y2 = 0.0

    def reset(self) -> None:
        self._x1 = self._x2 = self._y1 = self._y2 = 0.0

    def process(self, pcm_mono: bytes) -> bytes:
        if not pcm_mono:
            return pcm_mono
        src = array.array("h")
        src.frombytes(pcm_mono[: len(pcm_mono) // 2 * 2])
        b0, b1, b2 = self._b
        a1, a2 = self._a
        out = array.array("h", bytes(len(src) * 2))
        for i, x in enumerate(src):
            y = (b0 * x + b1 * self._x1 + b2 * self._x2
                 - a1 * self._y1 - a2 * self._y2)
            self._x2, self._x1 = self._x1, x
            self._y2, self._y1 = self._y1, y
            out[i] = 32767 if y > 32767 else (-32768 if y < -32768 else int(y))
        return out.tobytes()


class _CableWriter:
    """把 16kHz 单声道 PCM 持续写进虚拟声卡的播放端（WinMM/MME，流式）。

    输入法是实时听麦克风的流，不是读文件 —— 所以必须收到就写。缓冲上限 2 秒，
    超了**丢最旧的**：说话场景里"最新"比"完整"重要，宁可漏字也不能越积越延迟。
    没数据时补静音，保持流不中断（否则输入法会因为输入流停摆而中止听写）。
    """

    def __init__(self, hint: str = CABLE_HINT, enabled: bool = True) -> None:
        self._hint = hint
        self._enabled = enabled
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._handle = None
        self._device_name = ""
        self._device_id = -1
        self._in_flight: list[tuple[_WAVEHDR, ctypes.Array]] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._failed = False
        self._open_err = ""            # 上次打开失败的原因（日志里带出来，方便定位偶发失败）
        self._max_bytes = int(CABLE_BUF_SECONDS * CABLE_RATE) * CABLE_CHANNELS * 2
        self._block_bytes = (CABLE_PERIOD_MS * CABLE_RATE // 1000) * CABLE_CHANNELS * 2
        self.bytes_written = 0
        self.blocks_dropped = 0
        self.agc = VOICE_AGC
        self.gain = VOICE_CABLE_GAIN
        self.hpf = _HighPass(CABLE_RATE, VOICE_HPF_HZ)
        self._peak = 0.0
        self._gain_now = 1.0

    # --- 状态 ---
    @property
    def enabled(self) -> bool:
        return self._enabled and _winmm is not None

    @property
    def is_open(self) -> bool:
        return self._handle is not None

    def stats(self) -> dict:
        with self._lock:
            buffered = len(self._buffer)
        return {
            "enabled": self.enabled, "open": self.is_open, "device": self._device_name,
            "bytes_written": self.bytes_written, "blocks_dropped": self.blocks_dropped,
            "buffered_bytes": buffered, "pending_blocks": len(self._in_flight),
            "gain": round(self._gain_now, 2),
        }

    def wait_drained(self, timeout: float) -> bool:
        """等缓冲里的**真实音频**都交给 WinMM 了（不含在途块的播放时间）。

        停听写之前要留这段时间：热键一按输入法就收尾，缓冲里还没播出去的
        尾巴会被剪掉。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if not self._buffer:
                    return True
            time.sleep(0.05)
        return False

    def open(self) -> bool:
        """显式打开输出流（正常链路不需要：write() 会在第一帧自动开）。

        自检要先单独确认"声卡打得开"，才能把"声卡打不开"和"输入法不出字"分开报。
        """
        if self._handle is not None:
            return True
        return self._open()

    def retry(self) -> None:
        """清掉"永久失败"标记，下次写入时重新尝试打开。

        一次暂时性失败（设备被占用 / 驱动刚装好还没就绪）不该让语音永远哑掉。
        """
        self._failed = False

    # --- 写入 ---
    def write(self, pcm_mono: bytes) -> bool:
        if not self.enabled or not pcm_mono:
            return False
        if self._handle is None and not self._open():
            return False
        pcm_mono = self.hpf.process(pcm_mono)      # 先去掉低频隆隆声，再谈增益
        if self.agc:
            pcm_mono = self._apply_agc(pcm_mono)
        elif self.gain != 1.0:
            pcm_mono = _apply_gain(pcm_mono, self.gain)
        pcm = _mono_to_stereo(pcm_mono)
        with self._lock:
            self._buffer.extend(pcm)
            if len(self._buffer) > self._max_bytes:
                excess = len(self._buffer) - self._max_bytes
                del self._buffer[:excess]
                self.blocks_dropped += 1
        return True

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        for hdr, _buf in self._in_flight:
            try:
                _winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            except Exception:
                pass
        self._in_flight.clear()
        if self._handle is not None:
            try:
                _winmm.waveOutReset(self._handle)
                _winmm.waveOutClose(self._handle)
            except Exception:
                pass
            self._handle = None
        with self._lock:
            self._buffer.clear()
        self.hpf.reset()
        self._stop = threading.Event()

    def _apply_agc(self, pcm_mono: bytes) -> bytes:
        """按块估增益：涨得快、落得慢，避免一块一块地跳。

        峰值太低（安静的间隙）时不更新估计 —— 否则会把底噪吹成"说话"。
        """
        src = array.array("h")
        src.frombytes(pcm_mono[:len(pcm_mono) // 2 * 2])
        if not len(src):
            return pcm_mono
        peak = max(max(src), -min(src))
        if peak >= VOICE_AGC_FLOOR:
            if peak > self._peak:
                self._peak = float(peak)
            else:
                self._peak = self._peak * 0.7 + peak * 0.3
        gain = 1.0
        if self._peak > VOICE_AGC_FLOOR:
            gain = min(VOICE_MAX_GAIN, VOICE_TARGET_PEAK / self._peak)
        # 平滑一下增益本身，避免音量忽大忽小（识别对突变的包络不友好）
        self._gain_now = self._gain_now * 0.6 + gain * 0.4
        self._gain_now = max(1.0, min(VOICE_MAX_GAIN, self._gain_now))
        if self._gain_now <= 1.02:
            return pcm_mono
        return array.array("h", (_clip16(x * self._gain_now) for x in src)).tobytes()

    # --- 内部 ---
    def _open(self) -> bool:
        if self._failed or _winmm is None:
            return False
        dev, name = find_cable_device(self._hint)
        if dev < 0:
            self._failed = True   # 只报一次，不刷日志
            self._open_err = "未找到 CABLE 设备"
            return False
        handle = ctypes.c_void_p()
        fmt = _WAVEFORMATEX(
            wFormatTag=_WAVE_FORMAT_PCM,
            nChannels=CABLE_CHANNELS,
            nSamplesPerSec=CABLE_RATE,
            nAvgBytesPerSec=CABLE_RATE * CABLE_CHANNELS * 2,
            nBlockAlign=CABLE_CHANNELS * 2,
            wBitsPerSample=16,
            cbSize=0,
        )
        rc = _winmm.waveOutOpen(ctypes.byref(handle), ctypes.c_void_p(dev),
                                ctypes.byref(fmt), None, None, _CALLBACK_NULL)
        if rc != _MMSYSERR_NOERROR:
            self._failed = True
            self._open_err = f"waveOutOpen rc={rc}"
            return False
        self._open_err = ""
        self._handle = handle
        self._device_id = dev
        self._device_name = name
        self._stop.clear()
        self._thread = threading.Thread(target=self._pump, name="wb-cable", daemon=True)
        self._thread.start()
        return True

    def _pump(self) -> None:
        """WinMM 喂数据线程：回收播完的块、从缓冲取数据补静音填满在途块。"""
        while not self._stop.is_set():
            try:
                # 1) 回收已播完的块
                for item in list(self._in_flight):
                    hdr = item[0]
                    if hdr.dwFlags & _WHDR_DONE:
                        try:
                            _winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr),
                                                          ctypes.sizeof(hdr))
                        except Exception:
                            pass
                        self._in_flight.remove(item)
                # 2) 补满在途块
                while len(self._in_flight) < CABLE_QUEUE_BLOCKS and not self._stop.is_set():
                    with self._lock:
                        take = min(self._block_bytes, len(self._buffer))
                        chunk = bytes(self._buffer[:take]) if take else b""
                        del self._buffer[:take]
                    if len(chunk) < self._block_bytes:
                        chunk += b"\x00" * (self._block_bytes - len(chunk))
                    buf = ctypes.create_string_buffer(chunk, len(chunk))
                    hdr = _WAVEHDR()
                    hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
                    hdr.dwBufferLength = len(chunk)
                    if _winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr),
                                                   ctypes.sizeof(hdr)) != _MMSYSERR_NOERROR:
                        break
                    if _winmm.waveOutWrite(self._handle, ctypes.byref(hdr),
                                           ctypes.sizeof(hdr)) != _MMSYSERR_NOERROR:
                        _winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr),
                                                      ctypes.sizeof(hdr))
                        break
                    # buf 必须跟着 hdr 一起保活，否则被 GC 后 WinMM 读到野内存
                    self._in_flight.append((hdr, buf))
                    self.bytes_written += len(chunk)
            except Exception:
                pass
            time.sleep(0.02)

# ---- SendInput 注入快捷键 ----
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002

# 修饰键 → (虚拟键码, 附加标志)。带 0x0001 的是"扩展键"标志。
#
# 通用码（ctrl=0x11 / alt=0x12 / shift=0x10）注入时系统会解析成**左侧**那个键，
# 这是标准做法（参考实现实测：微信输入法的快捷键捕获框把注入结果识别成
# 「左Ctrl + 左Alt + V」）。左右变体则直接用专用虚拟键码，不走扩展标志 —— 少一层
# 不确定性。豆包输入法的「右 Alt」对应的就是 ralt。
_KEYEVENTF_EXTENDEDKEY = 0x0001
_MAPVK_VK_TO_VSC = 0
_E = _KEYEVENTF_EXTENDEDKEY
_MODIFIERS = {
    "ctrl": (0x11, 0), "control": (0x11, 0),
    "lctrl": (0xA2, 0), "rctrl": (0xA3, _E),
    "alt": (0x12, 0), "lalt": (0xA4, 0), "ralt": (0xA5, _E),
    "shift": (0x10, 0), "lshift": (0xA0, 0), "rshift": (0xA1, 0),
    "win": (0x5B, 0), "lwin": (0x5B, 0), "rwin": (0x5C, _E),
}

# 扩展键集合：注入时必须带 0x0001，否则会被钩子当成左侧键。
_EXT_VKS = frozenset((
    0xA3, 0xA5,            # 右 Ctrl / 右 Alt
    0x5B, 0x5C, 0x5D,      # 左 Win / 右 Win / 菜单键
    0x2D, 0x2E,            # Insert / Delete
    0x24, 0x23, 0x21, 0x22,  # Home / End / PageUp / PageDown
    0x25, 0x26, 0x27, 0x28,  # 方向键
    0x90, 0x2C,            # NumLock / PrintScreen
))
_NAMED_KEYS = {
    "space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B,
    "escape": 0x1B, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}
for _i in range(1, 25):
    _NAMED_KEYS["f%d" % _i] = 0x70 + _i - 1

if sys.platform == "win32":
    _ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                    ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32),
                    ("dwExtraInfo", _ULONG_PTR)]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
                    ("time", ctypes.c_uint32), ("dwExtraInfo", _ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_ushort),
                    ("wParamH", ctypes.c_ushort)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_uint32), ("u", _INPUTUNION)]

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.SendInput.argtypes = (ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int)
    _user32.SendInput.restype = ctypes.c_uint
else:  # pragma: no cover
    _INPUT = None
    _user32 = None


def parse_hotkey(spec: str) -> tuple[list[tuple[int, int]], int]:
    """把 "ctrl+win" 解析成（[(修饰键虚拟码, 标志), ...], 主键）。解析失败抛 ValueError。

    示例（豆包输入法的三种唤起方式）：
        "ralt"            → 长按模式下的右 Alt（免提模式下按一次即可）
        "ralt+space"      → 右 Alt + 空格
        "ctrl+win"        → 左 Ctrl + Win（推荐：两个都是标准码，注入最稳）
    """
    parts = [p.strip().lower() for p in (spec or "").replace(" ", "").split("+") if p.strip()]
    if not parts:
        raise ValueError("快捷键为空")
    modifiers: list[tuple[int, int]] = []
    keys: list[str] = []
    for part in parts:
        if part in _MODIFIERS:
            item = _MODIFIERS[part]
            if item not in modifiers:
                modifiers.append(item)
        else:
            keys.append(part)
    # 主键最多一个；没有主键时必须是纯修饰键组合（豆包的「Ctrl+Win」「右 Alt」）。
    if len(keys) > 1:
        raise ValueError("快捷键最多只能有一个主键：%r" % spec)
    if not keys:
        return modifiers, 0
    name = keys[0]
    if len(name) == 1 and ("a" <= name <= "z" or "0" <= name <= "9"):
        return modifiers, ord(name.upper())
    if name in _NAMED_KEYS:
        return modifiers, _NAMED_KEYS[name]
    raise ValueError("不认识的按键：%r" % name)


_SCAN_CACHE: dict = {}

def _scan_code(vk: int) -> int:
    """虚拟键码 → 硬件扫描码（MapVirtualKey）。查不到就回 0，让系统自己填。"""
    if vk in _SCAN_CACHE:
        return _SCAN_CACHE[vk]
    code = 0
    if _user32 is not None:
        try:
            _user32.MapVirtualKeyW.argtypes = (ctypes.c_uint, ctypes.c_uint)
            _user32.MapVirtualKeyW.restype = ctypes.c_uint
            code = int(_user32.MapVirtualKeyW(vk, _MAPVK_VK_TO_VSC)) & 0xFF
        except Exception:
            code = 0
    _SCAN_CACHE[vk] = code
    return code

def _hotkey_events(spec: str) -> tuple:
    """把快捷键解析成（按下事件, 松开事件）。

    无主键（纯修饰键组合）时不发主键事件；有主键时修饰键先按、主键最后按，
    松开顺序完全相反 —— 部分 IME 在钩子里按顺序判定，乱序会被当成单个按键。
    """
    modifiers, key = parse_hotkey(spec)

    def ev(vk: int, up: bool, extra_flags: int = 0) -> "_INPUT":
        flags = extra_flags | (_KEYEVENTF_EXTENDEDKEY if vk in _EXT_VKS else 0) \
            | (_KEYEVENTF_KEYUP if up else 0)
        return _INPUT(type=_INPUT_KEYBOARD,
                      u=_INPUTUNION(ki=_KEYBDINPUT(wVk=vk, wScan=_scan_code(vk),
                                                   dwFlags=flags, time=0, dwExtraInfo=0)))

    down = [ev(vk, False, flags) for vk, flags in modifiers]
    up: list = []
    if key:
        down.append(ev(key, False))
        up.append(ev(key, True))
    up += [ev(vk, True, flags) for vk, flags in reversed(modifiers)]
    return down, up

def _send_inputs(events: list) -> bool:
    if _user32 is None or not events:
        return False
    arr = (_INPUT * len(events))(*events)
    return _user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)) == len(events)

def hotkey_down(spec: str) -> bool:
    """只按下、不松开 —— 微信输入法「按住说话」要的就是这个。

    用 SendInput 而不是 keyboard/pyautogui：后者要装全局键盘钩子（杀软会拦，
    对 IME 的兼容性反而更差）。SendInput 是官方 API，不需要管理员、不装钩子。

    注意：这里按下的是 **Win 键**，会一直保持按下状态到 hotkey_up。所以调用方
    必须保证一定配得上一次 hotkey_up（见 _asr_release_guard）。
    """
    if _user32 is None:
        return False
    try:
        down, _up = _hotkey_events(spec)
    except ValueError:
        return False
    return _send_inputs(down)

def hotkey_up(spec: str) -> bool:
    """松开之前按下的组合键。"""
    if _user32 is None:
        return False
    try:
        _down, up = _hotkey_events(spec)
    except ValueError:
        return False
    return _send_inputs(up)

def press_hotkey(spec: str, hold_s: float = 0.04) -> bool:
    """敲一下组合键（修饰键先按、主键最后按，松开顺序相反）。"""
    if _user32 is None:
        return False
    try:
        down, up = _hotkey_events(spec)
    except ValueError:
        return False
    if not _send_inputs(down):
        return False
    if hold_s > 0:
        time.sleep(hold_s)      # 太短时少数 IME 会漏掉组合判定
    return _send_inputs(up)

# ---- 当前生效输入法（TSF）----
# 微信输入法的语音识别结果，**只有在它自己是"当前生效输入法"时才会打进输入框，
# 否则只放进剪贴板**（参考实现 inputegg 的 ime 模块把这条写在文档里）。中文输入法
# 共用同一个键盘布局 0804，ActivateKeyboardLayout 那种办法分不开，必须按输入法
# CLSID + profile GUID 调 ITfInputProcessorProfileMgr::ActivateProfile，且它作用于
# 整个桌面会话。
#
# 不引 comtypes：桥要保持"无第三方依赖"，所以这里手写 vtable 调用（纯 ctypes）。
_ole32 = None
if sys.platform == "win32":
    _ole32 = ctypes.WinDLL("ole32")
    _ole32.CoInitializeEx.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    _ole32.CoInitializeEx.restype = ctypes.c_long

_LANG_ZH_CN = 0x0804
_TF_PROFILETYPE_INPUTPROCESSOR = 1
_TF_IPPMF_FORSESSION = 0x20000000
_TF_IPPMF_DONTCARECURRENTINPUTLANGUAGE = 0x00000004
_CLSID_TF_InputProcessorProfiles = "{33C53A50-F456-4884-B049-85FD643ECFED}"
_IID_ITfInputProcessorProfileMgr = "{71C6E74C-0F28-11D8-A82A-00065B84435C}"
_GUID_TFCAT_TIP_KEYBOARD = "{34745C63-B2F0-4784-8B67-5E12C8701A31}"
# 语音引擎 → 输入法 CLSID。微信输入法这一个是本机注册表里读出来的。
IME_ENGINE_TIPS = {"wechat": "{86598FB9-66A2-463E-B9C2-AEB906D477AD}"}

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str = "") -> None:
        super().__init__()
        if not text:
            return
        p = text.strip().strip("{}").split("-")
        self.Data1 = int(p[0], 16)
        self.Data2 = int(p[1], 16)
        self.Data3 = int(p[2], 16)
        rest = p[3] + p[4]
        for i in range(8):
            self.Data4[i] = int(rest[i * 2:i * 2 + 2], 16)

    def text(self) -> str:
        return "{%08X-%04X-%04X-%s-%s}" % (
            self.Data1, self.Data2, self.Data3,
            "".join("%02X" % self.Data4[i] for i in range(2)),
            "".join("%02X" % self.Data4[i] for i in range(2, 8)))

class _TF_INPUTPROCESSORPROFILE(ctypes.Structure):
    _fields_ = [("dwProfileType", ctypes.c_uint32), ("langid", ctypes.c_uint16),
                ("clsid", _GUID), ("guidProfile", _GUID), ("catid", _GUID),
                ("hklSubstitute", ctypes.c_void_p), ("dwCaps", ctypes.c_uint32),
                ("hkl", ctypes.c_void_p), ("dwFlags", ctypes.c_uint32)]

if sys.platform == "win32":
    _ole32.CoCreateInstance.argtypes = (ctypes.POINTER(_GUID), ctypes.c_void_p,
                                        ctypes.c_uint32, ctypes.POINTER(_GUID),
                                        ctypes.POINTER(ctypes.c_void_p))
    _ole32.CoCreateInstance.restype = ctypes.c_long

_ime_mgr_ptr = None

def _ime_mgr():
    """拿到 ITfInputProcessorProfileMgr；失败返回 None（调用方一律"失败就不管"）。"""
    global _ime_mgr_ptr
    if _ime_mgr_ptr is not None:
        return _ime_mgr_ptr
    if _ole32 is None:
        return None
    try:
        hr = _ole32.CoInitializeEx(None, 0x2)      # APARTMENTTHREADED
        # S_OK / S_FALSE / RPC_E_CHANGED_MODE 三种都能继续用
        if hr not in (0, 1, -2147417850):
            return None
        ptr = ctypes.c_void_p()
        hr = _ole32.CoCreateInstance(
            ctypes.byref(_GUID(_CLSID_TF_InputProcessorProfiles)), None, 0x1,
            ctypes.byref(_GUID(_IID_ITfInputProcessorProfileMgr)), ctypes.byref(ptr))
        if hr != 0 or not ptr:
            return None
        _ime_mgr_ptr = ptr
        return ptr
    except Exception:
        return None

def _ime_vtbl(ptr, index: int, restype, *argtypes):
    """按下标取 vtable 里的函数指针，包成可直接调用的 ctypes 函数。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])

def ime_profile_guid(clsid: str) -> str:
    """某输入法在中文（0804）下注册的第一个 profile GUID。读不到返回空串。"""
    path = r"SOFTWARE\Microsoft\CTF\TIP\%s\LanguageProfile\0x00000804" % clsid
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            for i in range(winreg.QueryInfoKey(key)[0]):
                return winreg.EnumKey(key, i)
    except OSError:
        return ""
    return ""

def ime_active_tip() -> str:
    """当前生效的键盘类输入法 CLSID；读不到返回空串。"""
    mgr = _ime_mgr()
    if mgr is None:
        return ""
    try:
        prof = _TF_INPUTPROCESSORPROFILE()
        fn = _ime_vtbl(mgr, 10, ctypes.c_long,      # GetActiveProfile
                       ctypes.POINTER(_GUID), ctypes.POINTER(_TF_INPUTPROCESSORPROFILE))
        if fn(mgr, ctypes.byref(_GUID(_GUID_TFCAT_TIP_KEYBOARD)), ctypes.byref(prof)) != 0:
            return ""
        return prof.clsid.text()
    except Exception:
        return ""

def ime_ensure(engine: str = "wechat") -> bool:
    """确保当前生效输入法就是语音引擎那个；已经对了返回 True，切换成功也返回 True。

    失败一律返回 False，调用方只记日志、不中断流程 —— 切换失败时语音输入仍然
    能开麦，只是识别结果会进剪贴板（等于取不到字，日志里能看出来）。
    """
    clsid = IME_ENGINE_TIPS.get(engine)
    if not clsid:
        return False
    cur = ime_active_tip()
    if cur.upper() == clsid.upper():
        return True
    mgr = _ime_mgr()
    if mgr is None:
        return False
    prof = ime_profile_guid(clsid)
    if not prof:
        return False
    try:
        fn = _ime_vtbl(mgr, 3, ctypes.c_long,       # ActivateProfile
                       ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_GUID),
                       ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32)
        hr = fn(mgr, _TF_PROFILETYPE_INPUTPROCESSOR, _LANG_ZH_CN,
                ctypes.byref(_GUID(clsid)), ctypes.byref(_GUID(prof)), None,
                _TF_IPPMF_FORSESSION | _TF_IPPMF_DONTCARECURRENTINPUTLANGUAGE)
        return hr == 0
    except Exception:
        return False

# ---- 抢前台 ----
_VK_F24 = 0x87

def _force_foreground(u32, k32, hwnd) -> bool:
    """把窗口抢到前台并**如实返回**结果。

    背景：SetForegroundWindow 有一道"前台锁"——只有当前前台进程、或刚接收过
    用户输入事件的进程才能抢成功。托盘守护进程两条都不满足，直接调它等于没调。
    所以按三段来：
      ① 直接抢（用户主动跑自检、进程本来就在前台时，这一步就够）
      ② 附加到前台线程再抢（借它的输入队列资格）
      ③ 先敲一下无害的 F24 —— 注入事件同样算"我接收过输入"，借此拿到许可
    第③步用 F24 而不是 Alt：Alt 会把前台窗口的菜单栏点出来，F24 在 Windows 上
    基本没人用，没有可见副作用。
    """
    u32.GetForegroundWindow.restype = ctypes.c_void_p
    u32.SetForegroundWindow(ctypes.c_void_p(hwnd))
    if u32.GetForegroundWindow() == hwnd:
        return True

    fg = u32.GetForegroundWindow()
    if fg:
        me = k32.GetCurrentThreadId()
        u32.GetWindowThreadProcessId.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        u32.GetWindowThreadProcessId.restype = ctypes.c_uint32
        tid = u32.GetWindowThreadProcessId(ctypes.c_void_p(fg), None)
        if tid and tid != me:
            u32.AttachThreadInput.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int)
            u32.AttachThreadInput(tid, me, True)
            u32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            u32.AttachThreadInput(tid, me, False)
            if u32.GetForegroundWindow() == hwnd:
                return True

    press_hotkey("f24")
    u32.SetForegroundWindow(ctypes.c_void_p(hwnd))
    return u32.GetForegroundWindow() == hwnd

# ---- 中转窗口（取字）----
class _RelayWindow:
    """一个原生 EDIT 窗口：录音期间抢焦点，接住输入法打出来的字，供桥读走。

    为什么需要：我们的方案是"桥自己取字 + REST 投递"，而不是像参考实现那样让
    输入法直接把字打进前台应用。代价是这个窗口在录音期间会抢焦点 —— 反过来说
    也省掉了"必须让 WorkBuddy 输入框在前台"的限制。

    用原生 EDIT 而不是 Tk：编辑器控件是输入法最熟的落点（参考实现的目标应用就是
    各类标准控件），兼容性最好。

    所有 Win32 调用都走 SendMessageW，跨线程是同步的；窗口线程只负责泵消息。
    """

    def __init__(self, title: str = RELAY_TITLE) -> None:
        self._title = title
        self._hwnd = None
        self._edit = None            # 子 EDIT 控件：真正的取字/落字窗口
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._failed = False
        self._commands: "queue.Queue[tuple[str, object]]" = queue.Queue()

    @property
    def available(self) -> bool:
        return self._hwnd is not None

    def start(self) -> bool:
        if self._hwnd is not None:
            return True
        if self._failed or sys.platform != "win32":
            return False
        self._thread = threading.Thread(target=self._run, name="wb-relay", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd is not None

    def stop(self) -> None:
        if self._hwnd is not None:
            self._commands.put(("quit", None))
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._hwnd = None

    # --- 对外动作 ---
    def focus(self) -> bool:
        """显示并抢焦点 —— 必须在下发快捷键之前完成，否则字会打到别处。

        返回值是**真的抢到了没有**（用 GetForegroundWindow 核对过）：托盘里的
        守护进程属于后台程序，Windows 前台锁会拦下它，所以必须确认到位再注入
        快捷键，否则输入法的字会打进用户当前那个窗口。
        """
        result: list = []
        if self._call(("focus", result), timeout=2.5) and result:
            return bool(result[0])
        return False

    def hide(self) -> bool:
        """收起来（不销毁）：窗口只在取字时需要，空闲时不该一直占着桌面。

        manual 档是例外 —— 那一档的语义就是把字留在窗口里给人看/复制。
        窗口不带 WS_VISIBLE，下次 focus() 会重新显示，所以收了不丢状态。
        """
        return self._call(("hide", None))

    def clear(self) -> bool:
        return self._call(("clear", None))

    def text(self) -> str:
        result: list[str] = []
        if self._call(("get", result), timeout=2.0):
            return result[0] if result else ""
        return ""

    # --- 内部 ---
    def _call(self, cmd: tuple[str, object], timeout: float = 3.0):
        if self._hwnd is None and not self.start():
            return False
        self._commands.put(cmd)
        if cmd[0] in ("get", "focus") and timeout:
            # 按"是否已回填"判断，不能按内容真值 —— 确实没有字时也要立刻返回。
            placeholder = cmd[1]
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if isinstance(placeholder, list) and placeholder:
                    return True
                time.sleep(0.02)
            return False
        return True

    def _run(self) -> None:
        """窗口线程：建窗口 → 泵消息 → 处理命令。"""
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            g32 = ctypes.WinDLL("gdi32", use_last_error=True)
            hinst = k32.GetModuleHandleW(None)
            u32.CreateWindowExW.restype = ctypes.c_void_p
            _WS_EX_TOPMOST = 0x00000008
            _WS_EX_TOOLWINDOW = 0x00000080
            _WS_EX_LAYERED = 0x00080000
            _LWA_ALPHA = 0x00000002
            _WS_POPUP = 0x80000000
            _WS_VISIBLE = 0x10000000
            _WS_BORDER = 0x00800000
            _WS_VSCROLL = 0x00200000
            _ES_MULTILINE = 0x0004
            _ES_AUTOVSCROLL = 0x0040
            _EM_SETSEL = 0x00B1
            _WM_SETTEXT = 0x000C
            _WM_GETTEXT = 0x000D
            _WM_GETTEXTLENGTH = 0x000E
            _WM_SETFONT = 0x0030
            _SW_SHOW = 5
            _SW_HIDE = 0
            _HWND_TOPMOST = -1
            _SWP_NOSIZE = 0x0001
            _SWP_NOMOVE = 0x0002

            # 刻意不带 WS_VISIBLE：窗口由 focus() 按需显示，空闲时不占屏幕。
            _WS_CHILD = 0x40000000
            # 右下角一小块：按**工作区**（而不是全屏）定位，免得到压在任务栏下面。
            sw = u32.GetSystemMetrics(0)
            sh = u32.GetSystemMetrics(1)
            win_w, win_h = min(RELAY_WIN_W, max(200, sw - 80)), RELAY_WIN_H

            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            work = _RECT()
            _SPI_GETWORKAREA = 0x0030
            if u32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(work), 0):
                right, bottom = work.right, work.bottom
            else:
                right, bottom = sw, sh
            win_x = max(0, right - win_w - RELAY_WIN_MARGIN)
            win_y = max(0, bottom - win_h - RELAY_WIN_MARGIN)
            # 容器（STATIC，用来显示标题）+ 子 EDIT（真正接字的地方）。
            # EDIT 的"窗口文本"就是编辑内容，所以标题必须留在容器上。
            hwnd = u32.CreateWindowExW(
                _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW | _WS_EX_LAYERED, "STATIC", self._title,
                _WS_POPUP | _WS_BORDER, win_x, win_y, win_w, win_h, None, None, hinst, None)
            if not hwnd:
                self._failed = True
                self._ready.set()
                return
            # 分层窗口必须设一次透明度，否则可能整块不显示。
            u32.SetLayeredWindowAttributes(ctypes.c_void_p(hwnd), 0, RELAY_WIN_ALPHA, _LWA_ALPHA)
            edit = u32.CreateWindowExW(
                0, "EDIT", "",
                _WS_CHILD | _WS_VISIBLE | _WS_VSCROLL | _ES_MULTILINE | _ES_AUTOVSCROLL,
                10, 28, win_w - 20, win_h - 38, ctypes.c_void_p(hwnd), None, hinst, None)
            if not edit:
                u32.DestroyWindow(ctypes.c_void_p(hwnd))
                self._failed = True
                self._ready.set()
                return
            font = g32.CreateFontW(-16, 0, 0, 0, 400, 0, 0, 0, 134, 0, 0, 0, 0, "Microsoft YaHei")
            u32.SendMessageW(ctypes.c_void_p(edit), _WM_SETFONT, ctypes.c_void_p(font), 1)
            self._hwnd = hwnd
            self._edit = edit
            self._ready.set()

            msg = ctypes.create_string_buffer(64)   # MSG 结构够大即可
            while True:
                try:
                    kind, payload = self._commands.get_nowait()
                except queue.Empty:
                    kind = ""
                    payload = None
                if kind == "quit":
                    break
                if kind == "focus":
                    u32.ShowWindow(ctypes.c_void_p(hwnd), _SW_SHOW)
                    u32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(_HWND_TOPMOST),
                                     0, 0, 0, 0, _SWP_NOSIZE | _SWP_NOMOVE)
                    u32.BringWindowToTop(ctypes.c_void_p(hwnd))
                    grabbed = _force_foreground(u32, k32, hwnd)
                    # 焦点必须落在子 EDIT 上：输入法只往有焦点的控件里落字。
                    u32.SetFocus(ctypes.c_void_p(edit))
                    if isinstance(payload, list):
                        payload.append(bool(grabbed))
                elif kind == "hide":
                    u32.ShowWindow(ctypes.c_void_p(hwnd), _SW_HIDE)
                elif kind == "clear":
                    u32.SendMessageW(ctypes.c_void_p(edit), _WM_SETTEXT, None, "")
                elif kind == "get":
                    length = u32.SendMessageW(ctypes.c_void_p(edit), _WM_GETTEXTLENGTH, 0, 0)
                    buf = ctypes.create_unicode_buffer(int(length) + 4)
                    u32.SendMessageW(ctypes.c_void_p(edit), _WM_GETTEXT,
                                     ctypes.c_void_p(len(buf)), buf)
                    if isinstance(payload, list):
                        payload.append(buf.value.strip())
                # 泵一轮消息：拖动/重绘都靠它
                while u32.PeekMessageW(msg, None, 0, 0, 1):
                    u32.TranslateMessage(msg)
                    u32.DispatchMessageW(msg)
                time.sleep(0.02)

            u32.DestroyWindow(ctypes.c_void_p(hwnd))   # 子控件随父窗口一起销毁
            self._hwnd = None
            self._edit = None
        except Exception:
            self._failed = True
            self._ready.set()

# ---- 自检与取字共用的小工具 ----
def list_output_devices() -> list[str]:
    """把系统里所有播放设备列出来（诊断用：装完 VB-CABLE 到底认没认出来）。"""
    if _winmm is None:
        return []
    caps = _WAVEOUTCAPSW()
    names: list[str] = []
    for dev in range(_winmm.waveOutGetNumDevs()):
        if _winmm.waveOutGetDevCapsW(dev, ctypes.byref(caps), ctypes.sizeof(caps)) != _MMSYSERR_NOERROR:
            continue
        names.append(f"[{dev}] {caps.szPname}")
    return names


def _resample_linear_mono(samples, src_rate: int, dst_rate: int):
    """线性插值重采样（只用于自检灌音，不进设备主链路）。"""
    if src_rate == dst_rate or len(samples) < 2:
        return samples
    out_len = max(1, int(len(samples) * dst_rate / src_rate))
    step = (src_rate << 16) // dst_rate
    out = array.array("h", bytes(out_len * 2))
    for i in range(out_len):
        pos = i * step
        idx = pos >> 16
        if idx >= len(samples) - 1:
            idx, frac = len(samples) - 1, 0
        else:
            frac = (pos & 0xFFFF) >> 8
        nxt = idx + 1 if idx + 1 < len(samples) else idx
        a, b = samples[idx], samples[nxt]
        out[i] = a + (((b - a) * frac) >> 8)
    return out


def read_wav_mono16k(path: str) -> tuple[bytes, int, float]:
    """读 WAV → (16kHz 单声道 int16 PCM, 原始采样率, 时长秒)。

    多声道只取第一路；非 16kHz 用线性插值转过去（自检用的输入文件什么格式都有）。
    """
    import wave as _wave
    with _wave.open(path, "rb") as w:
        channels, width, rate, frames = (w.getnchannels(), w.getsampwidth(),
                                         w.getframerate(), w.getnframes())
        raw = w.readframes(frames)
    if width != 2:
        raise ValueError(f"只支持 16bit PCM 的 WAV（当前 {width * 8}bit）")
    src = array.array("h")
    src.frombytes(raw)
    if channels > 1:
        src = array.array("h", (src[i] for i in range(0, len(src), channels)))
    if rate != CABLE_RATE:
        src = _resample_linear_mono(src, rate, CABLE_RATE)
    return src.tobytes(), rate, len(src) / CABLE_RATE


def collect_relay_text(relay: "_RelayWindow", quiet_s: float = RELAY_QUIET_S,
                       timeout_s: float = RELAY_MAX_WAIT_S) -> str:
    """等输入法把字打完：文字静默 quiet_s 秒即认为说完了。"""
    deadline = time.monotonic() + timeout_s
    text = ""
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        now = relay.text()
        if now != text:
            text, last_change = now, time.monotonic()
        elif text and (time.monotonic() - last_change) >= quiet_s:
            return text
        time.sleep(0.1)
    return text


def voice_selftest(wav_path: str, hotkey: str = "", deliver: str = "none",
                   manual: bool = False, manual_seconds: float = 40.0) -> int:
    """文字链路自检：WAV → 虚拟声卡 → 输入法听写 → 取字 →（可选）投递。

    **不碰设备**。设备、声卡、输入法三个变量里只验后两个：出字说明链路通，
    不出字就能直接判定问题在"声卡/输入法/焦点"这一侧。
    """
    spec = hotkey or VOICE_HOTKEY_DEFAULT
    print("=" * 62)
    print("  文字链路自检（不接设备）")
    print("=" * 62)

    try:
        pcm, src_rate, seconds = read_wav_mono16k(wav_path)
    except Exception as exc:
        print(f"[x] 读 WAV 失败：{exc}")
        return 1
    print(f"[1/6] 音频 {wav_path}：{seconds:.1f}s，原始 {src_rate}Hz → 16kHz 单声道")

    dev, name = find_cable_device()
    if dev < 0:
        print(f"[x] 没找到含 {CABLE_HINT!r} 的播放设备 —— 需要先装 VB-CABLE（管理员 + 重启）")
        print("    当前枚举到的播放设备：")
        for item in list_output_devices():
            print(f"      {item}")
        return 2
    print(f"[2/6] 虚拟声卡就绪：[{dev}] {name}")

    relay = _RelayWindow()
    if not relay.start():
        print("[x] 中转窗口创建失败")
        return 3
    relay.clear()
    if not relay.focus():
        print("[3/6] 中转窗口抢焦点失败 —— 就停在这里，不往下注入")
        print("      抢不到焦点还敲快捷键，听写的字会打进用户当前那个窗口，宁可不出字。")
        print("      常见原因：前台是全屏独占程序（游戏/投屏），或另一个提权窗口在顶层。")
        relay.stop()
        return 3
    print(f"[3/6] 中转窗口已就绪，且核实抢到了前台焦点（当前输入法 {ime_active_tip() or '读不到'}）")
    print(f"      音频通路：高通 {VOICE_HPF_HZ:.0f}Hz → "
          + ("AGC 目标峰值 %d（上限 %.1f×）" % (VOICE_TARGET_PEAK, VOICE_MAX_GAIN)
             if VOICE_AGC else "固定增益 %.1f×" % VOICE_CABLE_GAIN))

    writer = _CableWriter()
    if not writer.open():
        print("[x] 虚拟声卡打开失败")
        relay.stop()
        return 4
    chunk = CABLE_PERIOD_MS * CABLE_RATE // 1000 * 2      # 100ms 的单声道字节数

    if manual:
        print("[4/6] 手动模式：开始循环灌音（你不用说话，话在音频里）")
        print(f"      请在这 {manual_seconds:.0f} 秒内，到屏幕上那个小窗口里按一下你的语音快捷键")
        print("      （豆包设置里当前生效模式的快捷键；按一次开始，再按一次结束）")
        deadline = time.monotonic() + manual_seconds
        while time.monotonic() < deadline:
            sent = 0
            while sent < len(pcm) and time.monotonic() < deadline:
                writer.write(pcm[sent:sent + chunk])
                sent += chunk
                time.sleep(CABLE_PERIOD_MS / 1000.0)     # 按真实速度喂，循环续播
        print("[5/6] 手动窗口结束")
    else:
        print(f"[4/6] 按住 {spec} 开始听写，并按实时速度灌音（{seconds:.1f}s）…")
        ime_ensure("wechat")
        hotkey_down(spec)
        sent = 0
        try:
            while sent < len(pcm):
                writer.write(pcm[sent:sent + chunk])
                sent += chunk
                time.sleep(CABLE_PERIOD_MS / 1000.0)     # 按真实速度喂，别一口气灌完
            writer.wait_drained(1.0)
        except KeyboardInterrupt:
            print("\n[!] 被中断，直接收尾")
        print(f"[5/6] 灌音结束，松开 {spec} 停止听写")
        time.sleep(VOICE_HOLD_TAIL_S)
        hotkey_up(spec)

    text = collect_relay_text(relay)
    print(f"[6/6] 取到文字 {len(text)} 个：")
    print("      " + (text if text else "（空 —— 输入法没出字）"))

    if text and deliver in ("reply", "job"):
        print(f"      投递 {deliver}：{wb_deliver(text, deliver)}")
    writer.close()
    relay.stop()
    print("=" * 62)
    if not text:
        print("没出字时按顺序查：①VB-CABLE 装了吗、微信输入法的麦克风是否选了 CABLE Output")
        print("②当前生效输入法是不是微信输入法（不是的话识别结果只进剪贴板）")
        print("③中转窗口是否抢到了焦点（锁屏 / 全屏独占时抢不到）")
        print("④音频是不是太弱：设备录音电平低、底噪大时，输入法的 VAD 会整段丢掉")
    return 0 if text else 5


# ===================== 设备语音录入（阶段 3）=====================
# 设备每收到一次 poll 回一行 JSON，行里带若干 163 字节的 IMA ADPCM 帧：
#   {"voice":1,"session":N,"recording":bool,"sequence":N,"pending":N,"peak":N,
#    "dropped":N,"stop_reason":N,"clipped":N,"samples":N,"adpcm":"<base64>"}
# 帧格式：3 字节头（int16 predictor + int8 step_index，都是**编码前**的状态快照）
# + 160 字节 nibble（低半字节在前）。解码器与固件 main/wb_adpcm.c、参考实现
# wbb/adpcm.py 逐字节一致（已用 40 组随机帧交叉验证）。
#
# 这里负责：攒音频 → 停录后落 WAV → 给设备回执。文字那一步（虚拟声卡灌音 +
# 输入法听写 + 中转窗口取字）还没接，接口留在 _voice_deliver。

_ADPCM_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41,
    45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209,
    230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876,
    963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024,
    3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493,
    10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086,
    29794, 32767,
)
_ADPCM_INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)

VOICE_STOP_REASONS = {
    0: "未停止", 1: "正常松开", 2: "主机停止轮询", 3: "达到120秒上限", 4: "链路已断开",
}


def _adpcm_decode(frame: bytes) -> bytes:
    """解一帧（含 3 字节头）。每帧都从帧头重建解码器状态，丢帧不污染后续音频。"""
    if len(frame) < 3:
        return b""
    predictor = int.from_bytes(frame[0:2], "little", signed=True)
    index = frame[2] if frame[2] < 128 else frame[2] - 256
    index = max(0, min(88, index))
    out = bytearray()
    for byte in frame[3:]:
        for nib in (byte & 0x0F, byte >> 4):
            step = _ADPCM_STEP_TABLE[index]
            diff = step >> 3
            if nib & 1:
                diff += step >> 2
            if nib & 2:
                diff += step >> 1
            if nib & 4:
                diff += step
            predictor += -diff if nib & 8 else diff
            predictor = max(-32768, min(32767, predictor))
            index = max(0, min(88, index + _ADPCM_INDEX_TABLE[nib]))
            out += predictor.to_bytes(2, "little", signed=True)
    return bytes(out)


class VoiceSession:
    """一次录音会话的收流状态与统计。"""

    def __init__(self, session_id: int, target: str) -> None:
        self.session_id = session_id
        self.target = target          # reply / job / manual，来自设备的 msg_target 帧
        self.pcm = bytearray()
        self.frames = 0
        self.samples = 0
        self.peak = 0
        self.dropped = 0
        self.clipped = 0
        self.stop_reason = 0
        self.seq_expect: int | None = None
        self.seq_gap = 0
        # 缺口分布：[(起始帧号, 缺多少帧)]。连续缺一大段 = 链路被卡住（TCP 重传），
        # 散着缺一两帧 = 采集端自己掉拍。两者修法完全不同，所以必须分开看。
        self.gap_runs: list[tuple[int, int]] = []
        self.started = time.time()
        self.first_line_at = 0.0
        self.last = self.started

    def add(self, obj: dict) -> None:
        """把一帧数据解码后累加进 self.pcm。**不返回数据**：调用方要用增量的话，
        自己记 len(self.pcm) 的前后差（别指望返回值，这里曾经因此把整条音频链路写哑）。"""
        now = time.time()
        self.last = now
        if not self.first_line_at:
            self.first_line_at = now

        raw = obj.get("adpcm") or ""
        blobs = base64.b64decode(raw) if raw else b""
        count = len(blobs) // VOICE_FRAME_BYTES

        # sequence 是"本批首帧的序号"：上一批首帧 + 上一批帧数 应等于本批首帧，
        # 不等就是链路上丢了批（设备不会多发）。
        seq = _as_int(obj.get("sequence"))
        if self.seq_expect is None:
            self.seq_expect = seq
        if seq > self.seq_expect:
            miss = seq - self.seq_expect
            self.seq_gap += miss
            if len(self.gap_runs) < 40:
                self.gap_runs.append((self.seq_expect, miss))
        self.seq_expect = seq + count

        for i in range(count):
            self.pcm += _adpcm_decode(blobs[i * VOICE_FRAME_BYTES:(i + 1) * VOICE_FRAME_BYTES])
        self.frames += count
        self.peak = max(self.peak, _as_int(obj.get("peak")))
        self.dropped = max(self.dropped, _as_int(obj.get("dropped")))
        self.clipped = max(self.clipped, _as_int(obj.get("clipped")))
        self.samples = max(self.samples, _as_int(obj.get("samples")))
        self.stop_reason = _as_int(obj.get("stop_reason"))

    @property
    def seconds(self) -> float:
        return len(self.pcm) / 2 / VOICE_SAMPLE_RATE

    @property
    def wall_seconds(self) -> float:
        base = self.first_line_at or self.started
        return max(1e-6, self.last - base)

    @property
    def lost(self) -> int:
        return self.seq_gap + self.dropped


def _ble_alive(ble) -> bool:
    """链路是否还活着。

    bleak 的 is_connected 在连接被关掉后返回 False，属性本身也可能抛异常，
    统一收口，别让"判断动作"自己变成异常源。
    """
    try:
        return bool(ble is not None and ble.is_connected)
    except Exception:
        return False


def _file_size(path: str) -> int:
    """文件大小；读不到返回 -1（用来给日志起读位置）。"""
    try:
        return os.path.getsize(path)
    except OSError:
        return -1

def _as_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class TcpLink:
    """把设备的 TCP 服务端包装成与 BleakClient 同形的接口。

    设备侧是服务端（8266），PC 主动连；这样 PC 只做出站连接，
    不用在 Windows 防火墙上开入站 TCP。
    """

    def __init__(self, host: str, port: int, on_data) -> None:
        self.host = host
        self.port = port
        self._on_data = on_data
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=CONNECT_TIMEOUT)
        self._connected = True
        self._task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                chunk = await self._reader.read(4096)
                if not chunk:
                    break
                self._on_data(None, bytearray(chunk))
        except Exception:
            pass
        finally:
            self._connected = False

    async def write_gatt_char(self, _uuid, data, response: bool = True) -> None:
        # 与 BleakClient 同形：调用方传 characteristics 与 response 占位。
        del _uuid, response
        if not self._connected or self._writer is None:
            raise OSError("tcp link closed")
        # GATT 自带帧边界，TCP 没有：调用方（_write 的 json.dumps）不补换行，
        # 原样写进流里设备就永远等不到行尾，把连续的 4~5 帧粘成一行，
        # 行缓冲 2048B 撑满后整行丢弃——现象是"PC 发了、设备毫无反应"，
        # 串口只留一条「超长行，丢弃 2047 字节」。这里统一补，已带则不动。
        payload = bytes(data)
        if not payload.endswith(b"\n"):
            payload += b"\n"
        self._writer.write(payload)
        await self._writer.drain()

    async def disconnect(self) -> None:
        self._connected = False
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = None
        self._writer = None


def _local_ipv4() -> list[str]:
    """枚举本机所有 IPv4（Windows 的 getaddrinfo 常只回一个网卡）。"""
    out: set[str] = set()
    try:
        out.update(socket.gethostbyname_ex(socket.gethostname())[2])
    except Exception:
        pass
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family == socket.AF_INET:
                    out.add(addr.address)
    except Exception:
        pass
    return [ip for ip in out if not ip.startswith(("127.", "169.254."))]


def discover_wifi_host(timeout: float = 1.5) -> str:
    """UDP 广播发现设备：发 discover，读回 {"wb":"device","ip":...}。"""
    import socket

    # Windows 上 255.255.255.255 只走默认路由（常是有线网卡），
    # 设备在 WiFi 网段时收不到，必须再补一条各网卡的定向广播。
    targets = {"255.255.255.255"}
    for ip in _local_ipv4():
        targets.add(ip.rsplit(".", 1)[0] + ".255")

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(timeout)

    try:
        for target in targets:
            try:
                sock.sendto(b'{"wb":"discover"}', (target, 8267))
            except OSError:
                continue

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, _peer = sock.recvfrom(512)
            except socket.timeout:
                break
            try:
                obj = json.loads(data.decode("utf-8", "replace").strip())
            except ValueError:
                continue
            if obj.get("wb") == "device" and obj.get("ip"):
                return str(obj["ip"])
    except Exception:
        return ""
    finally:
        sock.close()
    return ""


async def discover_wifi_host_async(port: int = 8266, timeout: float = 0.25) -> str:
    """先 UDP 广播（快），失败再并发扫本机各 /24 网段的 8266 端口。

    Windows 对"广播请求 + 单播应答"经常直接丢包（AP 也会拦），
    所以必须有扫描兜底；并发 254 条 SYN 在局域网里约 1 秒内完成。
    """
    host = await asyncio.get_running_loop().run_in_executor(
        None, discover_wifi_host, 1.0)
    if host:
        return host

    nets = {ip.rsplit(".", 1)[0] for ip in _local_ipv4()}
    if not nets:
        return ""

    async def probe(ip: str) -> str:
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port), timeout=timeout)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return ip
        except Exception:
            return ""

    tasks = [asyncio.create_task(probe(f"{n}.{i}")) for n in nets for i in range(1, 255)]
    try:
        for coro in asyncio.as_completed(tasks):
            found = await coro
            if found:
                return found
    finally:
        for task in tasks:
            task.cancel()
    return ""


class UnifiedDaemon:
    """状态推流 + 周期积分 + 审批遥控，共享单条 BLE 连接，状态回写 AppState。"""

    def __init__(self, st: AppState, address: str, port: int = IPC_PORT,
                 status_interval: float = STATUS_INTERVAL,
                 credit_interval: float = CREDIT_INTERVAL) -> None:
        self._st = st
        self._address = address or ""
        self._port = port
        self._status_interval = status_interval
        self._credit_interval = credit_interval
        # 状态推流日志降噪：只在状态串变化时打印，避免每 2s 刷屏。
        self._last_states: str | None = None
        # 最近一次"压到极限仍超长"的状态帧尺寸：尺寸不变时不再重复打日志。
        self._last_oversize = 0

        # ---- 链路选择：ble（默认）/ wifi ----
        _cfg = console_cfg_load()
        self._link_mode = str(_cfg.get("link_mode") or "ble").lower()
        self._wifi_host = str(_cfg.get("wifi_host") or "").strip()
        try:
            self._wifi_port = int(_cfg.get("wifi_port") or 8266)
        except (TypeError, ValueError):
            self._wifi_port = 8266

        self._ble = None
        self._write_lock = asyncio.Lock()
        # 语音上行按行拼装：语音行带音频、会长过单次 notify 载荷（MTU 512
        # → 509B），逐 notify 解析会在语音一开始就整帧失败。
        self._rx_buf = bytearray()
        self._voice_sess: VoiceSession | None = None
        self._voice_target = "reply"      # 设备菜单里选的目标，由 msg_target 帧更新
        # 语音解码线程：读取线程只管切行入队，这里做 base64 + ADPCM 解码与落盘。
        self._voice_q: queue.SimpleQueue = queue.SimpleQueue()
        self._voice_q_peak = 0
        # 事件循环引用：语音解码跑在独立线程里，交付/回执任务要线程安全地投回来
        # （decouple 之前 _voice_on_line 在循环线程里，直接 get_running_loop 就行）。
        self._loop: asyncio.AbstractEventLoop | None = None
        threading.Thread(target=self._voice_worker, name="voice-decode",
                         daemon=True).start()
        # 语音起停动作串行队列：start/stop 必须严格按设备给的顺序执行。以前各自
        # 开线程，秒停秒录时后提交的 start 可能先跑、stop 后跑把新一轮的键松掉。
        self._asr_q: queue.SimpleQueue = queue.SimpleQueue()
        threading.Thread(target=self._asr_worker, name="wb-asr",
                         daemon=True).start()
        self._voice_write_warned = False  # 轮询写失败只报一次，避免 4Hz 刷屏
        # 文字链路：虚拟声卡写入 + 中转窗口取字。设备/输入法不在时逐级降级，
        # 最差也就是回到"只存 WAV + 回执已存录音"的老行为。
        self._cable = _CableWriter()
        self._relay = _RelayWindow()
        # 语音链路：ime（输入法听写+取字投递）/ workbuddy（WorkBuddy 自带语音）
        self._voice_mode = _voice_mode_norm(_cfg.get("voice_mode"))
        self._wb_hotkey = str(_cfg.get("voice_wb_hotkey") or VOICE_WB_HOTKEY).strip() or VOICE_WB_HOTKEY
        # 语音快捷键是"按住"还是"点一下切换"：不同版本/不同软件不一样，配置里定。
        self._wb_hold = bool(_cfg.get("voice_wb_hold") or False)
        self._wb_hwnd = 0
        # 本轮是否真的把音频送进了 WorkBuddy（决定给设备回“已送入”还是“没送到”）
        self._wb_injected = False
        self._asr_last_inject = 0.0
        self._asr_active = False     # 本轮是不是我们启动的听写（开始/结束必须配对）
        self._wb_round = 0           # WorkBuddy 录音轮次号：快速连录时作废旧轮次的收尾/回车
        self._wb_enter_lock = threading.Lock()  # 串行化 WorkBuddy 的起/停/回车注入
        # 连接建立过程的互斥：看护循环与审批路径可能同时触发 _ensure_ble。
        self._conn_lock = asyncio.Lock()
        self._notify_events: dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._start_time = time.time()
        self._server: asyncio.AbstractServer | None = None
        self._stop = asyncio.Event()
        # 正在阻塞等待按键的审批项（session|kind|tool），提醒事件不重复推送。
        self._active_approvals: set[str] = set()
        # 设备提问页状态：一次只显示一个提问，用 id 关联 ask_end 与设备回传。
        self._ask_shown_cid: str | None = None
        self._ask_shown_id = -1
        # 已下发到设备的提问上下文（toolCallId / 会话 / 完整选项）；设备作答时
        # 用它反查完整 label（设备只回序号，绝不能回截断文案）。
        self._ask_shown: dict | None = None
        # 保活重推：最近一次下发时刻（monotonic）与完整载荷；设备端提问页 90 秒
        # 无操作会自动退出且不发任何帧，到间隔就原样重发让提问页保持可见。
        self._ask_shown_at: float = 0.0
        self._ask_shown_payload: dict | None = None
        # 多题串行化队列：一次 AskUserQuestion 含 N 题时，设备一次只能显示一题，
        # 故把归一化后的 qlist 拆成队列逐题下发。元素结构见 _build_ask_queue。
        # 队列内已按"可作答优先"排好序（只读题在末尾），队首是当前显示的那一题。
        self._ask_queue: list[dict] = []
        # 队列所属的提问（cid）；空表示无排队。用于转录闭合/跳过时整体清空。
        self._ask_queue_cid: str | None = None
        # 多题累积答案：cid -> {qid: [label, ...]}。中间题只累积，队列排空时
        # 一次性投递（resolveInterruption 发一次即视为整个中断已解决）。
        self._ask_accum: dict[str, dict] = {}
        # 用户已在设备上长按跳过的提问：电脑端回答前不再重复推送。
        self._ask_skipped: set[str] = set(skip_list_load())
        # 事件提醒去重：key -> monotonic 过期时刻。
        self._event_dedup: dict[str, float] = {}
        # 连接建立后需要把提示音音量补推给设备（设备不落 NVS，重启即回固件默认）。
        # 只在连接成功处置位、由看护循环消费——不能在 _conn_lock 内直接写帧，
        # 那会在锁内重入 _ensure_ble 造成死锁。
        self._cfg_needs_push: bool = False
        # 旧固件对 cfg 帧回 ERR_JSON：只提示一次，避免每次重连补推都刷日志。
        self._cfg_unsupported_logged: bool = False

        # ---- 本地 ACP（设备直接作答）----
        # 会话级订阅已于 2026-09-30 删除（writer 抢占问题，见 _process_questions
        # 内注释）；作答投递统一走端口哨兵 _acp_sentries（从未 session/load，
        # 不抢会话写者角色）。
        self._acp_questions: dict[str, dict] = {}
        # 已作答/已闭合的 toolCallId：重连后服务端会重放会话事件，
        # 避免旧提问再次弹到设备上。
        self._answered_cids: set[str] = set()
        # 设备作答的确认窗口：cid -> {"expect": 投递连接数, "fail": 未受理数}。
        # 全部连接都回 resolved=false 说明服务端已无该提问的活跃中断（多为
        # 转录里的残留提问），标记失效、停止重推，否则会每 2s 重推一次。
        self._ans_watch: dict[str, dict] = {}
        # 端口哨兵：每个发现的 worker 端口维持一条"无会话"轻连接，是设备
        # 作答的**唯一**投递通道——哨兵从未 session/load，不抢会话写者角色，
        # 模型续跑事件得以流向桌面 UI（2026-09-30 实测：会话挂载端口可能
        # "能 load 但不是活跃 runtime"，且 load 本身就会抢占 agent connection）。
        self._acp_sentries: dict[int, AcpConnection] = {}
        self._sentry_flight: set[int] = set()
        self._worker_ports: set[int] = set()
        self._nonworker_ports: set[int] = set()
        self._device_answer_enabled: bool = bool(
            console_cfg_load().get("device_answer", True))

        self._auth, self._auth_reason = _load_credit_auth()
        # 积分错误降噪：记录上次打印的错误文本与时刻，重复错误合并计数。
        self._credit_err: str = ""
        self._credit_err_at: float = 0.0
        self._credit_err_count: int = 0
        self._st.set(credit_reason=self._auth_reason if not self._auth else "")
        if not self._auth:
            self._st.log(
                f"[daemon] 周期积分禁用：{self._auth_reason or '无可用凭据'}；"
                "如需启用请执行 python wb_credential.py login")

    def _log(self, msg: str) -> None:
        self._st.log(msg)

    def request_stop(self) -> None:
        self._stop.set()

    # ---- BLE ----

    def _handle_ack_text(self, text: str) -> None:
        """处理设备回传的裸文本 ACK（非 JSON）。

        只有两类值得留下痕迹：
          OK_CFG:<vol> —— 设备确认音量配置，回显夹取后的实际生效值；
          ERR_JSON     —— 设备不认识该帧，多半是旧固件不支持 cfg。
        其余（OK_ASK / OK_STATUS / OK_APPROVAL …）是既有流程的常规应答，
        逐条打印只会淹没日志，一律静默。
        """
        if text.startswith("OK_CFG:"):
            try:
                vol = int(text.split(":", 1)[1])
            except ValueError:
                self._log(f"[daemon] 设备音量回执无法解析: {text}")
                return
            self._log(f"[daemon] 设备已确认提示音音量 {vol}")
            return
        if text == "ERR_JSON":
            if not self._cfg_unsupported_logged:
                self._cfg_unsupported_logged = True
                self._log("[daemon] 设备回 ERR_JSON：固件不认识该帧（常见于旧固件不支持提示音音量配置），"
                          "烧录新版固件后重连即可生效")
            return

    def _on_notify(self, _sender: int, data: bytearray) -> None:
        # 固件侧上行帧一律以 '\n' 收尾（这轮已统一补），但语音帧带音频、
        # 会长过单次 notify 的载荷上限，必须按行拼装后逐行解析。
        self._rx_buf.extend(data)
        while True:
            cut = self._rx_buf.find(b"\n")
            if cut < 0:
                break
            raw = bytes(self._rx_buf[:cut])
            del self._rx_buf[:cut + 1]
            if raw.strip():
                self._dispatch_line(raw)
        if len(self._rx_buf) > MAX_LINE_BYTES:
            self._rx_buf.clear()
        elif self._rx_buf:
            # 兼容没有换行的旧固件：攒不出换行但缓冲本身已是合法 JSON，就当一帧。
            # （语音长行的前几片必然是半截 JSON，走不到这里。）
            text = self._rx_buf.decode("utf-8", errors="replace").strip()
            try:
                obj = json.loads(text)
            except (ValueError, UnicodeDecodeError):
                return
            self._rx_buf.clear()
            if isinstance(obj, dict):
                self._dispatch_obj(obj)

    def _dispatch_line(self, raw: bytes) -> None:
        """一行完整上行：JSON 帧走 JSON，裸文本 ACK 走 _handle_ack_text。

        设备应答有两种形态：JSON 帧（key / ask_answer / battery / voice）与裸
        文本 ACK（OK_ASK / OK_CFG:<vol> / ERR_JSON）。后者 json.loads 必然失败，
        早期版本直接 return —— 于是 ACK 被整段丢弃（OK_CFG 的回显就收不到了）。
        """
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return
        try:
            obj = json.loads(text)
        except (ValueError, UnicodeDecodeError):
            self._handle_ack_text(text)
            return
        if isinstance(obj, dict):
            self._dispatch_obj(obj)

    def _dispatch_obj(self, obj: dict) -> None:
        # 语音行没有 "type" 键（字段与参考实现逐字对齐），先单独认。
        if obj.get("voice") == 1:
            # 收包与解码必须解耦：这一行可能有 8 帧 ADPCM，纯 Python 解一帧要几
            # 毫秒，而设备是 4 倍速补发（25 行/秒）。在上层读取线程里解，读取就
            # 跟不上，设备 20KB 发送环（约 1.35 秒）被顶穿——实测 5 秒录音丢 75
            # 帧，缺口形态 90+9 / 111+66。这里只入队，解码交给 _voice_worker。
            self._voice_q.put(obj)
            return
        t = obj.get("type")
        if t == "msg_target":
            tgt = obj.get("target")
            if tgt in ("reply", "job", "manual"):
                self._voice_target = tgt
                self._log(f"[voice] 设备选定目标 {tgt}")
            return
        if t == "key":
            aid = obj.get("approval_id")
            # 设备长按 DOWN 跳过提问：设备已自行回状态页，这里只需抑制重复推送。
            if obj.get("key") == "skip":
                if isinstance(aid, int) and aid == self._ask_shown_id:
                    if self._ask_shown_cid is not None:
                        self._ask_skipped.add(self._ask_shown_cid)
                        skip_list_add(self._ask_shown_cid)
                    # 多题序列整队作废：跳过一题不该让后面的题继续冒出来。
                    self._ask_queue.clear()
                    self._ask_queue_cid = None
                    self._ask_accum.clear()
                    self._clear_ask_shown()
                    self._log(f"[daemon] 用户在设备上跳过提问 #{aid}（已持久化），不再重复推送")
                return
            fut = self._notify_events.get(aid) if isinstance(aid, int) else None
            if fut is not None and not fut.done():
                fut.set_result(obj.get("key"))
        elif t == "ask_answer":
            self._handle_ask_answer(obj)
        elif t == "ack":
            pass
        elif t == "battery":
            soc = obj.get("soc")
            if isinstance(soc, int):
                self._st.set(battery=soc)

    # ---- 语音录入（阶段 3）----

    async def _write_raw(self, data: bytes) -> bool:
        """原样写一段字节（语音轮询用：它不是 JSON 对象）。

        刻意不在这里触发连接：连接归 _device_watch_loop 管，否则设备不在时
        4Hz 的轮询循环会把"连接失败"刷满日志。
        """
        ble = self._ble
        if ble is None or not ble.is_connected:
            return False
        try:
            async with self._write_lock:
                await asyncio.wait_for(
                    ble.write_gatt_char(CHAR_UUID, data, response=True),
                    timeout=WRITE_TIMEOUT)
            self._voice_write_warned = False
            return True
        except asyncio.TimeoutError:
            self._log("[voice] 轮询写超时，判定链路僵死，主动断开重连")
            await self._force_reset_ble()
            return False
        except Exception as exc:
            # 4Hz 的循环：失败要报，但只报一次，别把日志刷满。
            if not self._voice_write_warned:
                self._voice_write_warned = True
                self._log(f"[voice] 轮询写失败: {exc}")
            return False

    async def _voice_loop(self) -> None:
        """持续轮询设备语音状态。

        设备按下录音键后只有 2 秒窗口，窗口内必须被主机 poll 到这次按键才生效
        （参考实现的硬约束），所以空闲时也要按 0.25s 一直问；录音中 0.10s，
        跟设备 100ms 一批的出帧节奏对齐。
        """
        if self._link_mode == "wifi":
            # WiFi 链路：设备按 40ms 一拍主动推语音行，PC 不再轮询，
            # 否则同一段音频会被 poll 和推送各取一次。
            return

        while True:
            if self._stop.is_set():
                return
            t0 = time.monotonic()
            if not await self._write_raw(VOICE_POLL_FRAME):
                await asyncio.sleep(0.5)
                continue
            interval = (VOICE_ACTIVE_INTERVAL if self._voice_sess is not None
                        else VOICE_IDLE_INTERVAL)
            delay = interval - (time.monotonic() - t0)
            if delay > 0:
                await asyncio.sleep(delay)

    def _voice_worker(self) -> None:
        """按到达顺序解码语音行。队列积压说明解码跟不上，只记录不阻塞。"""
        while True:
            obj = self._voice_q.get()
            try:
                depth = self._voice_q.qsize()
                if depth > self._voice_q_peak:
                    self._voice_q_peak = depth
                    if depth % 50 == 0:
                        self._log(f"[voice] 解码队列积压 {depth} 行（读取未受阻）")
                self._voice_on_line(obj)
            except Exception as exc:      # 单行异常不能带走整条录音
                self._log(f"[voice] 解码异常: {exc}")

    def _voice_on_line(self, obj: dict) -> None:
        """收一行语音数据。

        recording 的下降沿是唯一可靠的"收完"信号：设备停录后若环形缓冲里还有
        帧没发完，仍会报 recording=true，直到排空才转为 false。
        """
        sid = _as_int(obj.get("session"))
        rec = bool(obj.get("recording"))
        sess = self._voice_sess
        if sess is not None and sess.session_id != sid:
            # 上一轮没等到下降沿（掉线/漏帧）就换了会话：先把上一轮收掉。
            self._voice_finish(sess)
            sess = None
        seq = _as_int(obj.get("sequence"))
        if sess is not None and rec and sess.frames > 0 and seq == 0:
            # 设备每次新会话的 sequence 都从 0 起（wb_voice 会话开始时清零）。
            # 已收过帧的会话又收到 sequence=0 的 recording=true ⇒ 新的一轮：
            # 断链/设备重启后 session 号又从 1 起，单看 session 号分不开。
            # 不要按“静默 >2s”判：固件背压、Wi-Fi 停顿时本来就会暂停发语音行，
            # 恢复后的第一行会被误当新一轮（已收 PCM 丢掉、还会再按一次热键）。
            self._voice_abort("收到 sequence=0（新一轮开始）")
            sess = None
        if rec and sess is None:
            sess = VoiceSession(sid, self._voice_target)
            self._voice_sess = sess
            self._log(f"[voice] 开始录音 session={sid} target={self._voice_target}")
            # 起听写要抢焦点 + 敲热键，都是阻塞动作：丢线程，别卡住 BLE 回调。
            self._spawn(self._asr_start)
        if sess is None:
            return
        # add() 只往 sess.pcm 累加、不返回数据（签名就是 -> None），所以这里取增量。
        # 之前写成 `pcm = sess.add(obj)` 再 `if pcm:` —— 恒为 None，声卡一次都没写过。
        before = len(sess.pcm)
        sess.add(obj)
        if len(sess.pcm) > before:
            # 边收边写：文字链路是实时听麦克风的流，不是读文件。
            # 但**绝不能在这里触发 _open()**：这段跑在 TCP 读取回调里，WinMM 开设备
            # 可能要几百毫秒甚至几秒（VB-Cable 被别处占着时会重试），一阻塞就反压
            # 回设备，lwIP 的 2880 字节发送缓冲瞬间填满，设备只好丢帧。
            # 实测过一次：3 秒录音丢了 160 帧（实时率 0.45），转写只剩半句话。
            if self._cable.is_open:
                self._cable.write(bytes(sess.pcm[before:]))
        if not rec:
            # 先等音频放完再敲"结束"，否则尾巴会被剪掉（_asr_stop 内部会
            # wait_drained）。这里不能再加 `and sess.frames` 当门槛：空录音
            # （没人说话、adpcm 全空）时 frames 恒为 0，条件不成立就永远
            # 收不了尾——_voice_sess 不清空、快捷键一直按着、设备状态机也
            # 等不到下一拍，表现是"第二次录音打不开"。
            self._spawn(self._asr_stop)
            self._voice_finish(sess)

    def _voice_abort(self, why: str) -> None:
        """连接断了/设备重启：丢弃没收完的录音，别让它粘到下一轮上。

        不走 _voice_finish：那一套会落盘、回执、投递，断链残留的记录不该去投。
        正在注入的听写也要一起收：不然快捷键一直按着等 135s 硬上限保险才松
        （实测断链后 LAlt 悬空了两分多钟，WorkBuddy 一直停在录音态）。
        """
        sess = self._voice_sess
        if sess is not None:
            self._voice_sess = None
            self._log(f"[voice] 丢弃未完成录音 session={sess.session_id} "
                      f"帧={sess.frames} 丢帧={sess.lost}（{why}）")
        if self._asr_active:
            self._asr_active = False
            self._wb_round += 1          # 作废这一轮还在等的兜底回车
            spec = (self._wb_hotkey if self._voice_mode == "workbuddy"
                    else self._asr_hotkey())
            try:
                ok = hotkey_up(spec)
            except Exception as exc:
                ok = False
                self._log(f"[voice] 中断后松开快捷键异常: {exc}")
            self._log("[voice] 链路中断，%s %s"
                      % ("已松开" if ok else "松开失败", spec))

    def _voice_finish(self, sess: VoiceSession) -> None:
        self._voice_sess = None
        path = ""
        if sess.pcm:
            name = time.strftime("voice-%Y%m%d-%H%M%S") + f"-{sess.session_id}.wav"
            path = os.path.join(VOICE_DIR, name)
            try:
                os.makedirs(VOICE_DIR, exist_ok=True)
                with wave.open(path, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(VOICE_SAMPLE_RATE)
                    w.writeframes(bytes(sess.pcm))
            except (OSError, wave.Error) as exc:
                self._log(f"[voice] 落盘失败: {exc}")
                path = ""
        reason = VOICE_STOP_REASONS.get(sess.stop_reason, sess.stop_reason)
        self._log(f"[voice] 录音结束 target={sess.target} {sess.seconds:.1f}s "
                  f"帧={sess.frames} 丢帧={sess.lost} 削顶={sess.clipped} "
                  f"实时率={sess.seconds / sess.wall_seconds:.3f} 停止={reason}"
                  + (f" -> {path}" if path else "（无音频）"))
        # 丢帧归因：设备自报 dropped（它自己的环形缓冲溢出）vs 传输 seq 缺口。
        # 前者得改固件缓冲，后者得看 WiFi；不拆开就只能猜。
        if sess.lost:
            runs = sess.gap_runs
            shape = "、".join("%d+%d" % (pos, n) for pos, n in runs[:8]) or "无"
            self._log("[voice] 丢帧拆解：传输缺 %d，设备自报丢 %d；缺口形态 %s%s"
                      % (sess.seq_gap, sess.dropped, shape,
                         "（共 %d 处）" % len(runs) if len(runs) >= 8 else ""))
        # 录音已经结束，这时候才起"松手兜底"计时：正常路径几百毫秒内就松了，
        # 走到这里还没松说明是异常路径。
        if self._asr_active:
            self._asr_guard_start(VOICE_RELEASE_GUARD_S, "录音已结束仍未松手")
        # 交付＝听写取字 + REST 投递，可能好几秒：放后台任务，别卡住 BLE 回调。
        # 这里在 voice-decode 线程（不是循环线程）里跑，必须 run_coroutine_threadsafe；
        # 用 get_running_loop() 会抛 RuntimeError，交付和回执都会静默丢掉。
        try:
            asyncio.get_running_loop().create_task(self._voice_deliver_task(sess, path))
        except RuntimeError:
            loop = self._loop
            if loop is not None and not loop.is_closed():
                asyncio.run_coroutine_threadsafe(
                    self._voice_deliver_task(sess, path), loop)
            else:
                self._log("[voice] 事件循环不可用，交付流程未启动")

    # ---- 文字链路：虚拟声卡灌音 + 输入法听写 + 中转窗口取字 ----

    def _asr_worker(self) -> None:
        while True:
            fn, args = self._asr_q.get()
            try:
                fn(*args)
            except Exception as exc:
                self._log(f"[voice] 后台动作异常：{exc}")

    def _spawn(self, fn, *args) -> None:
        """把阻塞动作丢给单线程的语音动作队列，按提交顺序串行执行。

        BLE 通知回调与事件循环都不能被按住：热键注入要按住 40ms、等音频放完
        要几百毫秒、等输入法出字要好几秒、REST 投递是同步 urllib。
        串行是必须的：start/stop 各自开线程时，秒停秒录的场景下后提交的 start
        可能先跑、stop 后跑，把新一轮刚按下的快捷键松掉。
        """
        self._asr_q.put((fn, args))

    def _asr_hotkey(self) -> str:
        """输入法语音快捷键；允许用控制台配置 voice_hotkey 覆盖。

        默认 ctrl+win = 微信输入法「按住说话」：按下开始录音、松手结束。
        控制台那份配置优先级更高，改了配置就按配置走（比如临时换回免按模式）。
        """
        try:
            cfg = console_cfg_load() or {}
            spec = str(cfg.get("voice_hotkey") or "").strip()
        except Exception:
            spec = ""
        return spec or VOICE_HOTKEY_DEFAULT

    def _asr_link_ready(self) -> bool:
        """文字链路是否可以参与：总开关 + 虚拟声卡存在。

        虚拟声卡不存在就完全不参与（不抢焦点、不注入按键）—— 它同时是"前置
        装好了没"的判断：没装 VB-CABLE 时那次录音只是多抢一次焦点、多敲一次
        无用的组合键，收益为零还打扰人。
        """
        return bool(VOICE_ASR_ENABLED) and find_cable_device()[0] >= 0

    def _asr_start(self) -> None:
        """设备开始收音：中转窗口抢焦点 → 敲热键开始听写。

        顺序不能反：字是打到**焦点控件**里的，先敲热键而窗口还没在前台，
        这一轮的字就丢了。
        """
        if self._voice_sess is None:
            # 动作排进串行队列之后链路断了/会话已被作废：别再启动听写，
            # 否则键按下去没人松，要等 135s 硬上限保险。
            return
        if self._voice_mode == "workbuddy":
            self._wb_voice_start()
            return
        if not self._asr_link_ready():
            self._log("[voice] 文字链路未就绪（缺虚拟声卡），本轮只存 WAV")
            return
        self._cable.retry()          # 每次开录都给音频设备一次重来的机会
        # 先把流拉起来（内部会持续写静音），这样输入法开麦时 CABLE Output 上
        # 已经是一条活流；等第一帧音频到了再开，会白白多一段"死流"。
        if not self._cable.open():
            self._log("[voice] 虚拟声卡打不开（%s），本轮取不到字" % self._cable._open_err)
            return
        if not self._relay.start():
            self._log("[voice] 中转窗口不可用，本轮取不到字")
            return
        self._relay.clear()
        if not self._relay.focus():
            # 抢不到焦点就**不注入**：字会打进用户当前那个窗口，比取不到字更糟。
            self._log("[voice] 中转窗口抢焦点失败，本轮不启动听写（免得把字打到别的窗口）")
            self._relay.hide()   # focus 里已经 ShowWindow 过了，抢不到焦点也要收掉
            return
        # 微信语音的结果只在"微信输入法是当前生效输入法"时进输入框，否则进剪贴板。
        # 这一步失败不致命（可能本来就是它），失败时日志里能看出取不到字的原因。
        if not ime_ensure("wechat"):
            self._log("[voice] 没能确认/切换当前输入法为微信输入法（取字可能落空）")
        self._asr_active = self._asr_inject("按住开始说话", hold=True)
        if self._asr_active:
            # 录音期间只挂"硬上限"，**绝不能用固定短计时**：整段说话都要按着，
            # 早松一秒输入法就只听到半句话（这里踩过一次，7.7 秒的录音第 3 秒被松开）。
            self._asr_guard_start(VOICE_HOLD_MAX_S, "按住超过硬上限")

    def _asr_stop(self) -> None:
        """设备停录：等音频放完 → 敲热键结束听写。

        只在**开始注入成功过**的前提下才注入结束 —— 免按模式下按一次是"开始
        说话"，开始没轮到我们按、结束却按了，等于在用户当前窗口凭空开一次听写。
        """
        if self._voice_mode == "workbuddy":
            self._wb_voice_stop()
            return
        if not self._asr_active:
            return
        self._asr_active = False
        if not self._asr_link_ready():
            return
        if not self._cable.wait_drained(0.6):
            self._log("[voice] 音频缓冲未排空就收尾（可能有尾巴被剪）")
        time.sleep(VOICE_HOLD_TAIL_S)     # 松手前留一点，别把尾音剪掉
        self._asr_inject("松开结束说话", hold=False)

    # ---- 链路 B：WorkBuddy 自带语音（不取字、不投递）----

    def _wb_voice_start(self) -> None:
        """设备开始收音：把 WorkBuddy 抢到前台 → 开虚拟声卡 → 敲语音快捷键。

        抢不到前台就**不注入**：语音结果只会打进当前焦点控件，闪到别的窗口
        比不投递更糟（g9n9n 那套方案里也是同一个前提）。
        """
        with self._wb_enter_lock:
            self._wb_injected = False
            # 新一轮开始：轮次号 +1。上一轮还在等转写的 _enter 线程看到轮次变了
            # 就自行作废 —— 不然它到点按的那下回车会打断这一轮录音（WorkBuddy 记
            # "altHotkey combo while holding -> stop"，两轮一起报废，实测踩过）。
            self._wb_round += 1
            try:
                import wb_wininject as WI
            except ImportError:
                self._log("[voice] 缺 wb_wininject 模块，WorkBuddy 语音不可用")
                return
            if not self._asr_link_ready():
                self._log("[voice] 文字链路未就绪（缺虚拟声卡），本轮只存 WAV")
                return
            # 顺序有讲究：先把声卡打开。它可能要几百毫秒，而这期间设备已经在推音频，
            # 开得越早，能实时灌进麦克风的音频越多（正在播放的最重要，历史缓存的下面补灌）。
            self._cable.retry()
            if not self._cable.open():
                self._log("[voice] 虚拟声卡打不开（%s），本轮投递不了" % self._cable._open_err)
                return
            hwnd = WI.find_window(VOICE_WB_PROC, VOICE_WB_TITLE)
            if not hwnd:
                self._log("[voice] 没找到 WorkBuddy 窗口，本轮只存 WAV")
                self._cable.close()
                return
            if not WI.bring_to_front(hwnd):
                self._log("[voice] WorkBuddy 抢前台失败（前台=%r），本轮不注入"
                          % WI.foreground_title())
                self._cable.close()
                return
            self._wb_hwnd = hwnd
            # 开声卡这段时间收到的音频还没进过麦克风，这里一次性补上（设备刚开机那
            # 几百毫秒的话不会白说）。
            sess = self._voice_sess
            if sess is not None and sess.pcm:
                self._cable.write(bytes(sess.pcm))
            if self._wb_hold:
                ok = hotkey_down(self._wb_hotkey)
            else:
                ok = press_hotkey(self._wb_hotkey, hold_s=0.06)
            if not ok:
                self._log("[voice] 注入 %s 失败" % self._wb_hotkey)
                return
            self._asr_active = True
            self._wb_injected = True
            self._log("[voice] 已切到 WorkBuddy，%s %s（开始语音）"
                      % ("按住" if self._wb_hold else "点按", self._wb_hotkey))
            self._asr_guard_start(VOICE_HOLD_MAX_S, "按住超过硬上限")

    def _wb_voice_stop(self) -> None:
        """设备停录：等音频放完 → 结束语音 → 等文字上屏 → 回车发送。"""
        with self._wb_enter_lock:
            if not self._asr_active:
                return
            self._asr_active = False
            rid = self._wb_round
        if not self._cable.wait_drained(1.2):
            self._log("[voice] 音频缓冲未排空就收尾（可能有尾巴被剪）")
        st = self._cable.stats()
        self._log("[voice] 声卡写入 %d 字节，丢块 %d，增益 %.2f×"
                  % (st["bytes_written"], st["blocks_dropped"], st["gain"]))
        time.sleep(VOICE_HOLD_TAIL_S)
        with self._wb_enter_lock:
            if self._wb_round != rid:
                # 还没松手新一轮就开始了：按住态本来就不用松，别替新一轮松开。
                self._log("[voice] 上一轮收尾被新一轮取代，未松开 %s" % self._wb_hotkey)
                return
            try:
                ok = hotkey_up(self._wb_hotkey) if self._wb_hold else press_hotkey(self._wb_hotkey, hold_s=0.06)
            except ValueError:
                ok = False
            self._log("[voice] %s %s（结束语音）"
                      % ("已松开" if self._wb_hold else "已再按一次", self._wb_hotkey))
            if not ok:
                self._log("[voice] 结束语音注入失败，WorkBuddy 可能还在录音")

        # 回车必须等转写真的上屏。固定 1.5 秒不够可靠：12 秒的录音里，
        # WorkBuddy 的 final text 是 16:48:41.118 才到的，而回车正好发在 41 秒 ——
        # 抢在文字落进输入框之前把空内容发出去了，于是什么都发不出去。
        # 所以改成盯它自己的渲染日志（[voice-diag] final text length=N），
        # 等到了再按；等不到就按旧套路兑底。
        # 起点就在松开快捷键这一刻：转写可能松手瞬间就到，等 _enter 线程起来再取
        # 文件位置会把它漏掉（那轮就只能白等 15 秒兜底）。
        pos = _file_size(os.path.join(os.path.expanduser("~/.workbuddy/logs"),
                                      "renderer.log"))

        def _enter() -> None:
            got = self._wb_wait_text(VOICE_WB_TEXT_WAIT_S, rid, pos)
            if got is None:
                self._log("[voice] 上一轮的回车已作废（新一轮录音已开始）")
                return
            if got:
                time.sleep(0.45)          # 让 React 把文字真正写进输入框
                self._log("[voice] 转写已上屏，准备发送")
            else:
                time.sleep(VOICE_WB_ENTER_DELAY)
                self._log("[voice] 没等到转写日志，按固定延迟兑底发送")
            with self._wb_enter_lock:
                if self._wb_round != rid:
                    self._log("[voice] 上一轮的回车已作废（新一轮录音已开始）")
                    return
                sent = press_hotkey("return", hold_s=0.03)
            self._log("[voice] 回车发送%s" % ("成功" if sent else "失败"))

        threading.Thread(target=_enter, name="wb-enter", daemon=True).start()

    def _wb_wait_text(self, timeout: float, rid: int | None = None,
                      pos: int | None = None):
        """盯 WorkBuddy 渲染进程日志，等到本轮转写结果真正上屏。

        返回 True=等到非空转写；False=超时没等到；None=新一轮已开始，本轮作废。

        renderer.log 里有现成的诊断行：
            [voice-diag] stream final received length=45
            [voice-diag] final text length=45 streaming=true
        比“定个 1.5 秒”可靠得多 —— 慢模型 / 长录音时那 1.5 秒根本不够。
        """
        path = os.path.join(os.path.expanduser("~/.workbuddy/logs"), "renderer.log")
        if pos is None:
            pos = _file_size(path)
        if pos < 0:
            return False
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if rid is not None and rid != self._wb_round:
                return None
            time.sleep(0.15)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    # WorkBuddy 重启会把 renderer.log 轮转成新文件：pos 越界就从头读，
                    # 否则 seek 到 EOF 之外永远读不到新内容，白等满 15s 走兜底回车。
                    if pos > os.fstat(f.fileno()).st_size:
                        pos = 0
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
            except OSError:
                continue
            for m in re.finditer(r"final text length=(\d+)", chunk):
                if int(m.group(1)) > 0:
                    return True
        return False

    def _asr_guard_start(self, delay_s: float, why: str) -> None:
        """保险丝：按下的是 Win 键，万一没人来松手，到点强制释放。

        delay_s 必须**大于**它要覆盖的那一段的正常时长 —— 这是兜底，不是收尾计时。
        正常收尾由 _asr_stop 在"缓冲排空 + 留尾"之后松手；这里只兜
        "录音中途掉线/异常导致没人来松手"。
        """
        rid = self._wb_round

        def _fire() -> None:
            # 旧轮次的保险丝不能去松新一轮的按键：轮次变了就直接作废。
            if self._asr_active and rid == self._wb_round:
                self._asr_active = False
                # 两种模式按的不是同一个键：workbuddy 模式按的是 _wb_hotkey（默认
                # lalt），ime 模式才是 _asr_hotkey（默认 ctrl+win）。以前混用会去松
                # 一个根本没按着的键，等于没兜底。
                spec = (self._wb_hotkey if self._voice_mode == "workbuddy"
                        else self._asr_hotkey())
                if hotkey_up(spec):
                    self._log(f"[voice] 热键 {spec} 未正常松开，已强制释放（{why}）")
        timer = threading.Timer(delay_s, _fire)
        timer.daemon = True
        timer.start()

    def _asr_inject(self, why: str, hold: bool = False) -> bool:
        spec = self._asr_hotkey()
        now = time.monotonic()
        if now - self._asr_last_inject < MIN_INJECT_GAP:
            self._log(f"[voice] 注入太密，跳过（{why}）")
            return False
        self._asr_last_inject = now
        ok = hotkey_down(spec) if hold else hotkey_up(spec)
        if ok:
            self._log(f"[voice] 已{'按下' if hold else '松开'}快捷键 {spec}（{why}）")
            return True
        self._log(f"[voice] 快捷键注入失败：{spec}（{why}）")
        return False

    def _asr_collect(self) -> str:
        """等输入法把字打完（实现见模块级 collect_relay_text，自检模式共用）。"""
        return collect_relay_text(self._relay)

    async def _voice_deliver_task(self, sess: VoiceSession, path: str) -> None:
        """交付一轮录音：先取字、再按目标投递，最后把结果回给设备。"""
        # 落盘只是留档，不是交付的前置条件：WAV 写不进去（目录只读、磁盘满、
        # 文件被占用）时 sess.pcm 里照样有完整音频，取字照跑不误。判断要看
        # pcm，别让一次写盘失败把整轮语音吞掉——下游 _asr_deliver_impl 根本
        # 不用 path，它只出现在日志里。
        if not sess.pcm:
            await self._send_voice_receipt(False, "没有录到音频")
            return
        if sess.seconds < 0.3:
            await self._send_voice_receipt(False, "录音太短")
            return
        if self._voice_mode == "workbuddy":
            # 文字由 WorkBuddy 自己打进对话框，控台这边没有可回传的文本，
            # 只回一条状态。注入没成功过就不能说“已送入”——设备那头会以为是通的。
            if self._wb_injected:
                await self._send_voice_receipt(True, "已送入 WorkBuddy")
            else:
                await self._send_voice_receipt(False, "WorkBuddy 未就绪")
            return
        text, ok = await asyncio.to_thread(self._asr_deliver, sess, path)
        await self._send_voice_receipt(ok, text)

    def _asr_deliver(self, sess: VoiceSession, path: str) -> tuple[str, bool]:
        """取字 → 投递（在工作线程里跑）。

        目标语义（设备菜单里选的）：
          reply  -> ACP session/prompt 投进会话（不要求会话是活的；失败回退 REST reply）
          job    -> POST /api/v1/jobs（新建任务）
          manual -> 只把字留在中转窗口，不投递
        """
        try:
            return self._asr_deliver_impl(sess, path)
        finally:
            # 中转窗口在开录时就亮出来了（抢焦点接字），除 manual 档外用完即收 ——
            # 它抢过焦点、又占着屏幕底部，不该一直挂在桌面上。
            if sess.target != "manual":
                self._relay.hide()

    def _asr_deliver_impl(self, sess: VoiceSession, path: str) -> tuple[str, bool]:
        """取字与投递的实现；收窗口的收尾由 _asr_deliver 统一负责。"""
        if not self._asr_link_ready():
            self._log("[voice] 文字链路未就绪（缺虚拟声卡或总开关关了），本轮只存 WAV")
            return (f"已存录音 {sess.seconds:.0f}s", True)
        text = self._asr_collect()
        stats = self._cable.stats()
        self._log(f"[voice] 取字 {len(text)} 个：{text[:60] or '（空）'}"
                  f"｜声卡 open={stats['open']} 写入={stats['bytes_written']}B "
                  f"增益={stats['gain']} 丢块={stats['blocks_dropped']}")
        if not text:
            note = "" if stats["open"] else "，虚拟声卡未就绪"
            return (f"未听清（已存 {sess.seconds:.0f}s{note}）", False)
        if sess.target == "manual":
            self._log(f"[voice] 手动模式，未投递：{text[:60]}")
            return (f"已听写 {len(text)} 字", True)
        res = wb_deliver(text, sess.target)
        if res.get("ok"):
            # 端口/会话一定打出来：worker 是按会话临时起的，端口每次都不一样，
            # 排"投到哪去了"的问题全靠这两个字段。
            where = " ".join(str(x) for x in (
                ("端口 " + str(res.get("port"))) if res.get("port") else "",
                ("会话 " + str(res.get("sessionId"))[:8]) if res.get("sessionId") else "",
            ) if x)
            self._log(f"[voice] 已投递 {sess.target}：{text[:60]}"
                      f"（{res.get('detail') or '已投递'}{' ' + where if where else ''}）")
            return (text[:44], True)
        raw = res.get("detail")
        self._log(f"[voice] 投递失败 {sess.target}：{res.get('err') or res}"
                  + (f"｜原始：{str(raw)[:160]}" if raw else ""))
        return (f"投递失败：{res.get('err') or res}", False)

    async def _send_voice_receipt(self, ok: bool, text: str) -> None:
        await self._write({"type": "msg", "ok": 1 if ok else 0, "text": text[:48]})

    async def _ensure_ble(self) -> bool:
        if self._link_mode == "wifi":
            return await self._ensure_wifi()
        if self._ble is not None and self._ble.is_connected:
            return True
        async with self._conn_lock:
            if self._ble is not None:
                if self._ble.is_connected:
                    return True
                try:
                    await self._ble.disconnect()
                except Exception:
                    pass
                self._ble = None
            # 地址未知时扫描由 _device_watch_loop 负责，这里安静失败，
            # 避免状态循环每 2s 用空地址连接并刷错误日志。
            if not self._address:
                return False
            try:
                from bleak import BleakClient
                client = BleakClient(self._address, timeout=CONNECT_TIMEOUT)
                await client.connect()
                await client.start_notify(CHAR_UUID, self._on_notify)
                self._ble = client
                self._st.set(connected=True, address=self._address)
                mark_known(self._address)  # 记录该地址已成功连接，之后不再视为首次
                self._log(f"[daemon] BLE 已连接 {self._address}")
                # 音量只在 PC 侧持久化，设备一断电就回固件默认值：
                # 每次连接成功都必须补推一次。
                self._cfg_needs_push = True
                return True
            except Exception as exc:
                self._ble = None
                self._st.set(connected=False)
                self._log(f"[daemon] BLE 连接失败: {exc}")
                return False

    async def _ensure_wifi(self) -> bool:
        """WiFi 链路：设备作 TCP 服务端，PC 主动连。"""
        if self._ble is not None and self._ble.is_connected:
            return True
        async with self._conn_lock:
            if self._ble is not None:
                if self._ble.is_connected:
                    return True
                try:
                    await self._ble.disconnect()
                except Exception:
                    pass
                self._ble = None

            host = self._wifi_host
            if not host:
                # 局域网发现：UDP 广播 + 扫本机 /24 的 8266，期间上报扫描状态供 WebUI 显示进度
                self._st.begin_scan(WIFI_SCAN_TIMEOUT)
                try:
                    host = await discover_wifi_host_async(self._wifi_port)
                finally:
                    self._st.end_scan()
                if host:
                    self._wifi_host = host
                    cfg = console_cfg_load()
                    cfg["wifi_host"] = host
                    console_cfg_save(cfg)
                    self._log(f"[daemon] 发现 WiFi 设备 {host}")
            if not host:
                return False

            try:
                addr = f"{host}:{self._wifi_port}"
                link = TcpLink(host, self._wifi_port, self._on_notify)
                await link.connect()
                self._ble = link
                self._st.set(connected=True, address=addr)
                mark_known(addr)  # 记录 ip:port，重连/重启后不再反复弹「首次连接」
                self._log(f"[daemon] WiFi 已连接 {addr}")
                self._cfg_needs_push = True
                return True
            except Exception as exc:
                self._ble = None
                self._st.set(connected=False)
                # asyncio.TimeoutError 的 str() 是空的，只打 exc 会得到
                # 「WiFi 连接失败: 」这种没信息量的日志——连是超时还是被拒绝
                # 都看不出来。补上异常类型。
                self._log(
                    f"[daemon] WiFi 连接失败: {type(exc).__name__}: {exc}"
                )
                # DHCP 续租换 IP 是常态（实测 .109 漂到 .208），抱着旧地址
                # 不放会让设备「明明在线却永远连不上」。这里把缓存清掉，
                # 下一轮 _ensure_wifi 会重新走 UDP 广播发现。
                if str(host) == str(self._wifi_host):
                    self._wifi_host = ""
                    cfg = console_cfg_load()
                    if str(cfg.get("wifi_host") or "").strip() == str(host):
                        cfg["wifi_host"] = ""
                        console_cfg_save(cfg)
                return False

    async def _write(self, payload: dict) -> bool:
        if not await self._ensure_ble():
            return False
        # 取本地引用：这里到真正写之间还有一个 await（拿写锁），期间看门狗或
        # 语音轮询的写超时会调 _force_reset_ble() 把 self._ble 置空。老写法在
        # 锁后继续用 self._ble，会炸成 NoneType 属性错误，盖掉真正的失败原因。
        ble = self._ble
        if ble is None:
            return False
        data = json.dumps(payload, ensure_ascii=False).encode()
        # 超长帧会被设备 ATT 层拒收，这里提前定位是哪类帧（否则只能看到
        # Invalid Attribute Value Length，不知起因）。
        if len(data) > BLE_FRAME_MAX:
            self._log(f"[daemon] 帧超长 {len(data)}B > {BLE_FRAME_MAX}B "
                      f"type={payload.get('type')}，会被设备拒收")
        try:
            async with self._write_lock:
                await asyncio.wait_for(
                    ble.write_gatt_char(CHAR_UUID, data, response=True),
                    timeout=WRITE_TIMEOUT)
            return True
        except asyncio.TimeoutError:
            self._log(f"[daemon] 写帧超时（>= {WRITE_TIMEOUT}s），判定链路僵死，主动断开重连")
            await self._force_reset_ble()
            return False
        except Exception as exc:
            if not _ble_alive(ble):
                # 链路已在别处被重置，不是这一帧的问题，别当异常刷出来
                self._log("[daemon] 写帧放弃：链路已被重置")
                return False
            self._log(f"[daemon] 写帧失败: {exc}")
            return False

    async def _force_reset_ble(self) -> None:
        """写超时后主动断开并清空 BLE 句柄，避免后续复用假活的连接。

        先置 self._ble = None，即使 disconnect 本身也挂起（有 wait_for 兜底），
        也不影响下次 _ensure_ble 重新建立连接。
        """
        self._voice_abort("链路重置")
        ble = self._ble
        self._ble = None
        self._st.set(connected=False)
        if ble is not None:
            try:
                await asyncio.wait_for(ble.disconnect(), timeout=DISCONNECT_TIMEOUT)
            except Exception:
                pass

    # ---- 设备看护（IPC 与 BLE 解耦的核心） ----

    async def _device_watch_loop(self) -> None:
        """后台保证设备连接：无地址则周期扫描发现，有地址则保持/重连。

        IPC server 已先行启动，所以即使设备迟迟不开机，WorkBuddy 的审批 hook
        也能连上本 daemon（设备不在线时审批 fail-open）；设备一旦开机广播，
        下一轮扫描即可发现并自动连接，无需重启程序。
        """
        while not self._stop.is_set():
            # 新连上的设备要先补推提示音音量。放在暂停判定之前：已连接的设备
            # 即便用户暂停了自动连接，也应收到配置。未连接时不主动发起连接
            # （交给下面的常规分支按自己的节奏重连），避免 1s 一次的空连。
            if self._cfg_needs_push:
                ble = self._ble
                if ble is not None and ble.is_connected:
                    if await self._push_beep_cfg():
                        self._cfg_needs_push = False
            if self._st.search_paused:
                # 暂停自动搜索/自动连接：只轮询等待恢复，不做任何连接动作。
                # 已建立的 BLE 连接保持，断线后不自动重连；扫描/重扫一并停。
                await asyncio.sleep(1.0)
                continue
            try:
                if self._link_mode == "wifi":
                    ble = self._ble
                    if ble is None or not ble.is_connected:
                        self._voice_abort("链路断开")
                        ok = await self._ensure_wifi()
                        if not ok and not self._wifi_host:
                            # 没发现设备（或缓存 IP 失效已清空）：等待重试期间让 WebUI 显示倒计时
                            self._st.begin_rescan(WIFI_RESCAN_INTERVAL)
                            try:
                                await asyncio.sleep(WIFI_RESCAN_INTERVAL)
                            finally:
                                self._st.end_rescan()
                            continue
                    await asyncio.sleep(WATCH_INTERVAL)
                    continue
                if self._address:
                    ble = self._ble
                    if ble is None or not ble.is_connected:
                        self._voice_abort("链路断开")
                        await self._ensure_ble()
                    await asyncio.sleep(WATCH_INTERVAL)
                else:
                    self._log("[daemon] 未配置设备地址，扫描设备…")
                    # 标记扫描中：前端据此显示「正在搜索设备…」+ 倒计时，
                    # 避免用户面对 20s 扫描 + 25s 重扫的空窗（约 45s）干等。
                    self._st.begin_scan()
                    try:
                        addr = await find_device()
                    except RuntimeError:
                        addr = ""
                    finally:
                        self._st.end_scan()
                    if addr:
                        if self._st.search_paused:
                            # 扫描进行中用户点了暂停：本次已发现的设备不连接，
                            # 交回循环顶部的暂停分支，等用户恢复后再连。
                            self._log(f"[daemon] 已暂停自动连接，本次发现的设备暂不连接: {addr}")
                        else:
                            self._address = addr
                            self._st.set(address=addr)
                            await self._ensure_ble()
                    else:
                        # 重扫等待：扫描未命中，前端显示「未找到设备，N 秒后重试」。
                        self._st.begin_rescan(RESCAN_INTERVAL)
                        try:
                            await asyncio.sleep(RESCAN_INTERVAL)
                        finally:
                            self._st.end_rescan()
            except Exception as exc:
                self._log(f"[daemon] 设备看护出错: {exc}")
                await asyncio.sleep(RESCAN_INTERVAL)

    async def _push_beep_cfg(self) -> bool:
        """把提示音音量下发给设备。

        音量真源在 PC 的 wb-console.json（设备不落 NVS——合并镜像烧录会清 NVS，
        "设备自持"不可靠），所以每次连接建立后都要补推，否则设备重启即回默认。
        """
        vol = beep_vol_get(console_cfg_load())
        return await self._write({"type": "cfg", "beep_vol": vol})

    # ---- 状态推流 ----

    async def _push_status(self) -> None:
        # hide_cids：本进程内已确认作答的提问——转录可能长期不落 result
        # （resolveInterruption 路径的已知服务端行为），不剔除会让会话
        # 一直显示 NEED_ANSWER，造成"作答未送达"的误判。
        st = get_status_list(hide_cids=self._answered_cids)
        tasks = st.get("tasks", [])
        await self._process_questions(tasks)
        # sid/cwd/questions 只在本机用于 ACP 订阅与提醒，不上设备：
        # 它们会让每 2s 一次的状态帧超过设备 512B 上限而被整帧拒收。
        for t in tasks:
            t.pop("questions", None)
            t.pop("sid", None)
            t.pop("cwd", None)
        # ts 必须在自检之前写入：它是实发帧的一部分。早期版本 ts 写在自检之后，
        # 缩水闸门量的帧比实发帧少 11~13B，470~480B 的"合规"帧实发 481~493B
        # 越线，日志每 2s 刷一条「帧超长」而缩水逻辑形同虚设（2026-09-30 修复）。
        st["ts"] = int(time.time() - self._start_time)
        oversize = self._shrink_status(st)
        if oversize > BLE_FRAME_MAX:
            # 压到极限仍超长：整帧跳过，避免每 2s 一次注定被设备拒收的写。
            # 尺寸不变时只记一条，防止刷爆 LOG_MAX 环形日志。
            if oversize != self._last_oversize:
                self._log(f"[daemon] 状态帧压到极限仍超长 {oversize}B，本帧跳过"
                          f"（{len(tasks)} 条会话）")
                self._last_oversize = oversize
            return
        self._last_oversize = 0
        if await self._write(st):
            # 会话→worker 端口映射随会话级 ACP 挂载一并移除（2026-09-30），
            # 无法再精确到"某会话跑在哪个端口"；改为展示当前发现的 worker
            # 端口总数（前端显示 "worker ×N"），用于排查 worker 是否异常增减。
            n_workers = len(self._worker_ports)
            for t in tasks:
                t["worker"] = n_workers
            self._st.set(sessions=tasks)
            states = "/".join(t["state"] for t in tasks) or "none"
            # 降噪：状态串不变时不打印，只在变化时留一条（RUNNING/NEED_ANSWER
            # 出现或切换、会话数增减等关键节点仍会记录）。
            if states != self._last_states:
                self._log(f"[daemon] 会话 {st['count']} 条: {states}")
                self._last_states = states

    @staticmethod
    def _shrink_status(payload: dict) -> int:
        """把状态帧压进设备接收缓冲，返回压缩后的实发字节数。

        自检对象必须是**整帧**（含 ts）：只量 {"type","count","tasks"} 会漏算
        ", \"ts\": N" 的 11~13B，闸门放行后实发越线（见 _push_status 注释）。
        返回值 > BLE_FRAME_MAX 表示压到极限仍超长，调用方应跳过发送。
        """
        tasks = payload.get("tasks") or []

        def size() -> int:
            return len(json.dumps(payload, ensure_ascii=False).encode())

        def trim(text: str, limit: int) -> str:
            # 按 UTF-8 字节边界截断：中文 3B/字，按字符截会超出约 3 倍。
            return (text or "").encode()[:limit].decode("utf-8", "ignore")

        n = size()
        if n <= BLE_FRAME_MAX:
            return n
        for t in tasks:
            t["msg"] = ""
        n = size()
        if n <= BLE_FRAME_MAX:
            return n
        for limit in (24, 12, 6):
            for t in tasks:
                t["name"] = trim(t.get("name"), limit)
            n = size()
            if n <= BLE_FRAME_MAX:
                return n
        return n

    # ---- 会话级 ACP 订阅已于 2026-09-30 删除（writer 抢占问题，见
    # _process_questions 内注释）；作答投递统一走端口哨兵。 ----

    def _ensure_sentry_bg(self, port: int) -> None:
        """后台建立/重建端口哨兵连接（只 connect + initialize + 订阅）。"""
        if port in self._sentry_flight:
            return
        self._sentry_flight.add(port)

        async def run() -> None:
            try:
                # 哨兵复用 _on_acp_event：设备作答 resolveInterruption 的响应
                # 以 _acp_post 回来，必须走 _note_ans_result 销账，否则应答
                # 会一直挂账、会话持续显示 NEED_ANSWER。哨兵 sid 为空，_mount
                # 里不会 session/load（不抢写者），故不会污染会话状态。
                conn = AcpConnection(port, "", "", self._on_acp_event,
                                     asyncio.get_running_loop())
                try:
                    ok = await asyncio.wait_for(
                        asyncio.to_thread(conn.start), timeout=22.0)
                except Exception:
                    ok = False
                if ok:
                    self._acp_sentries[port] = conn
                    self._log(f"[daemon] 端口哨兵已建立 :{port}")
                else:
                    conn.stop()
                    self._log(f"[daemon] 端口哨兵建立失败 :{port}（下轮重试）")
            finally:
                self._sentry_flight.discard(port)

        asyncio.create_task(run())

    async def _process_questions(self, tasks: list[dict]) -> None:
        """把「等待用户回答的问题」推给设备的专用提问页（ask / ask_end）。

        提问信息合并两个来源：转录 pending + ACP 扩展请求（后者带 answerable
        判定与 rpc_id）。满足「单问题+单选+1~6 项」时 ask 帧置 ans=1，设备可
        OK 直接作答；否则页面维持只展示。一次只显示一个提问。
        设备离线时直接跳过，不影响其它通道。
        """
        current: dict[str, dict] = {}
        for t in tasks:
            sid = str(t.get("sid") or "")
            for q in (t.get("questions") or []):
                cid = str(q.get("cid") or "")
                if cid:
                    current[cid] = dict(q)   # 拷贝，补字段不污染共享状态
                    current[cid]["sid"] = sid

        # 不再按会话挂载 ACP 订阅（2026-09-30 15:30 复盘删除）。两个实测依据：
        # ① _codebuddy.ai/question 从不推给侧挂连接——全天日志零命中，连发起
        #    prompt 的连接也收不到，提问检测实际全部依赖转录扫描；
        # ② session/load 会把该会话的 agent connection（写者角色）抢到本
        #    daemon：设备作答后模型的续跑事件流入本 daemon 的盲订阅，桌面 UI
        #    收不到，用户看到的就是"作答没返回 WorkBuddy、提问卡片一直等待"
        #    （worker 日志证据：answer consumed → ToolManager OK → 模型恢复，
        #    但转录无 result、UI 无续跑）。作答投递由端口哨兵全端口覆盖
        #    （_answer_targets），哨兵从未 load 会话、不抢写者。
        # 合并 ACP 通道的 answerable 等完整信息
        for cid, pend in self._acp_questions.items():
            if cid in current:
                current[cid]["answerable"] = pend["answerable"]
            else:
                # 转录 pending 缺失（尾扫窗口/时序差）：ACP 信息也能驱动提问页
                current[cid] = {**pend, "answerable": pend["answerable"]}
        # 转录已闭合的提问：移出待答表。
        closed_acp = [c for c in self._acp_questions if c not in current]
        for c in closed_acp:
            self._acp_questions.pop(c, None)
            self._mark_answered(c)
        # 电脑端已作答（转录闭合）的提问：清掉其跳过标记，避免长期累积。
        self._ask_skipped &= set(current)
        # 确认窗口清理：已不在待答列表（转录闭合）的不必再等响应。
        for c in list(self._ans_watch):
            if c not in current:
                self._ans_watch.pop(c, None)

        if self._ble is None or not self._ble.is_connected:
            return

        # 1) 显示中的提问已被回答（转录里 function_call 闭合）→ 收回提问页。
        if self._ask_shown_cid is not None and self._ask_shown_cid not in current:
            closed_id = self._ask_shown_id
            self._clear_ask_shown()
            await self._write({"type": "ask_end", "id": closed_id})
            self._log(f"[daemon] 提问已作答，下发 ask_end #{closed_id}")
        # 1b) 排队的多题序列所属提问已闭合/被跳过 → 整队丢弃，设备上残留的
        #     那一页也要收回，否则会一直停在旧问题上（转录闭合不会逐题通知）。
        if (self._ask_queue and
                self._ask_queue_cid not in (None,) + tuple(current)):
            gone_cid = self._ask_queue_cid
            self._ask_queue.clear()
            self._ask_queue_cid = None
            self._ask_accum.pop(gone_cid, None)
            if self._ask_shown_cid is not None:
                stale_id = self._ask_shown_id
                self._clear_ask_shown()
                await self._write({"type": "ask_end", "id": stale_id})
                self._log(f"[daemon] 多题队列随提问闭合而丢弃，下发 ask_end #{stale_id}")

        # 2a) 显示中：设备端 90 秒无操作会自动退出提问页且不通知 PC（固件
        #     fail-open），按间隔原样重发一次，让提问页在设备上保持可见；
        #     顺带覆盖设备掉线重连后的恢复。重发会重置设备端光标与计时器。
        if self._ask_shown_cid is not None:
            now = time.monotonic()
            if (self._ask_shown_payload is not None
                    and now - self._ask_shown_at >= ASK_KEEPALIVE_SEC):
                ok = await self._write(self._ask_shown_payload)
                self._ask_shown_at = now
                self._log(f"[daemon] 提问页 #{self._ask_shown_id} 保活重推"
                          f"（{'成功' if ok else '写帧失败'}）")
            return
        # 2b) 设备空闲 → 先消耗已排队的多题序列（多题串行化）。
        if self._ask_queue:
            await self._push_ask_item(self._ask_queue[0], current,
                                      queued=True)
            return
        # 2c) 设备空闲且有新的待答问题 → 建队列并推第一题。
        for cid, q in current.items():
            # 已跳过（长按）或已处理过（设备作答/转录已闭合）的提问不再重推：
            # 失效提问的转录永远不闭合，缺这层拦截会每轮重推、无限循环。
            if cid in self._ask_skipped or cid in self._answered_cids:
                continue
            # 多题 → 拆成队列逐题下发；单题 → 队列长度 1，行为与原来一致。
            items = self._build_ask_queue(cid, q)
            if not items:
                continue
            self._ask_queue = items
            self._ask_queue_cid = cid
            await self._push_ask_item(items[0], current, queued=True)
            return

    # ---- 多题串行化 ----

    def _build_ask_queue(self, cid: str, q: dict) -> list[dict]:
        """把一个待答提问拆成"每题一项"的推送队列。

        设备一次只能显示一题（ask 帧只有一个 text + opts），故N 题的
        AskUserQuestion 必须拆成 N 次 ask。队列元素按**可作答优先**排序：
        单选且选项数合规的排前面，多选/超限的排到 _ask_deferred（只读展示），
        这样"能答的题"不会被"只能去电脑答的题"挡在后面。

        每一项都带上 cid/sid/qid：作答投递与闭合判定都依赖它们。
        """
        sid = str(q.get("sid") or "")
        tool = str(q.get("tool") or "AskUserQuestion")
        qlist = q.get("qlist") or []
        if not qlist:
            # 无 qlist（老结构/异常数据）：退回第 0 题的单题视图。
            qlist = [{"qid": str(q.get("qid") or "q_0"),
                      "hint": q.get("hint") or "",
                      "options": list(q.get("options") or []),
                      "multi": bool(q.get("multi")),
                      "answerable": bool(q.get("answerable"))}]
        ready, deferred = [], []
        for one in qlist:
            item = {"cid": cid, "sid": sid, "tool": tool,
                    "qid": str(one.get("qid") or "q_0"),
                    "hint": one.get("hint") or "",
                    "options": list(one.get("options") or []),
                    "multi": bool(one.get("multi")),
                    "answerable": bool(one.get("answerable"))}
            (ready if item["answerable"] else deferred).append(item)
        # 只读题排末尾：它们ans=0 只能去电脑答，不该挡住前面能答的题。
        items = ready + deferred
        if len(items) > 1:
            self._log(f"[daemon] 提问 {cid[:24]}… 拆为 {len(ready)} 可答 / "
                      f"{len(deferred)} 只读，逐题下发")
        return items

    async def _push_ask_item(self, item: dict, current: dict,
                             queued: bool = False) -> None:
        """下发一题到设备提问页，并把显示态登记到 _ask_shown*。

        item 来自 _build_ask_queue。queued=True 表示它属于多题序列，登记时
        额外记下 qid 与剩余题数，作答投递与日志要靠它定位。
        """
        cid = item["cid"]
        ask_id = self._next_id
        self._next_id += 1
        opts = [trunc_utf8(o, ASK_OPT_LEN)
                for o in (item.get("options") or [])][:ASK_OPT_MAX]
        answerable = bool(item.get("answerable")) and self._device_answer_enabled
        multi = bool(item.get("multi"))
        payload = {"type": "ask", "id": ask_id,
                   "tool": trunc_utf8(str(item.get("tool") or ""), ASK_TOOL_MAX),
                   "text": trunc_utf8(item.get("hint") or "", ASK_TEXT_MAX),
                   "opts": opts, "ans": 1 if answerable else 0,
                   # multi=1 → 设备进勾选态，OK 切换选中、回传 mask 位图。
                   # 旧固件不认该键，只按 ans=1 走单选路径（提交一个序号），
                   # 语义退化为单选但不报错，属可接受的向前兼容。
                   "multi": 1 if multi else 0}
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # 设备接收缓冲 512 字节，超了会被整帧丢弃（ERR_LEN），故提前告警。
        warn = "（帧偏大，注意设备 512 字节上限）" if len(raw) > 480 else ""
        ok = await self._write(payload)
        self._ask_shown_cid = cid
        self._ask_shown_id = ask_id
        self._ask_shown = {"cid": cid, "sid": str(item.get("sid") or ""),
                           "qid": str(item.get("qid") or "q_0"),
                           "options": list(item.get("options") or []),
                           "multi": bool(item.get("multi"))}
        self._ask_shown_at = time.monotonic()
        self._ask_shown_payload = payload
        remain = max(0, len(self._ask_queue) - 1) if queued else 0
        pos = f" 第 {len(self._ask_queue) - remain}/{len(self._ask_queue)} 题" if queued else ""
        self._log(f"[daemon] 提问页 #{ask_id} 已下发{pos} "
                  f"tool={payload['tool']} qid={item.get('qid')} "
                  f"选项={len(opts)} 设备可答={answerable} "
                  f"({len(raw)}B)（{'成功' if ok else '写帧失败'}）{warn}")

    def _advance_ask_queue(self) -> list[dict] | None:
        """弹出当前题，返回下一题（没有则 None 并清空队列归属）。

        由 _handle_ask_answer（设备答完当前题）与 skip（用户长按跳过整题）调用。
        只弹不推——推送交给下一轮 _process_questions，避免在 BLE 回调栈里
        再次写帧（Windows 下写调用会静默挂起，见 _write 注释）。
        """
        if not self._ask_queue:
            self._ask_queue_cid = None
            return None
        self._ask_queue.pop(0)
        if not self._ask_queue:
            self._ask_queue_cid = None
            return None
        return self._ask_queue[0]

    # ---- 设备作答（ask_answer 帧）----

    def _answer_targets(self, sid: str) -> list:
        """作答投递目标：每个已知 worker 端口的哨兵连接各发一条（按端口去重）。

        会话级连接已删除（writer 抢占问题），唯一来源是端口哨兵——
        哨兵从未 session/load，不抢会话写者，模型续跑事件流向桌面 UI。
        多 worker 场景仍全端口覆盖：发错端口只回 resolved=false，无副作用。
        """
        by_port: dict[int, AcpConnection] = {
            c.port: c for c in self._acp_sentries.values() if c.alive}
        return list(by_port.values())

    def _handle_ask_answer(self, obj: dict) -> None:
        """设备作答回传：发 _codebuddy.ai/resolveInterruption 提交答案。

        这是产品内 API 文档公开的扩展方法（POST /api/v1/acp 的 method 枚举里
        就有它），也是桌面端自己的作答通道：会话在等 AskUserQuestion 时，
        params={sessionId, toolCallId, decision:"allow", answers:{...}} 即可把
        选项回给 Agent。answers 的键写问题 id（"q_0"/"q_1"…，服务端会映射回
        问题原文）。

        **多题必须累积后一次投递**：resolveInterruption 一旦发出，整个提问中断
        即视为已解决，剩余问题不会再有机会回传。所以只有队列排空（本题是最后
        一题）才真正投递；中间题只累积到 _ask_accum。
        """
        aid = obj.get("id")
        index = obj.get("index")
        mask = obj.get("mask")
        if not (isinstance(aid, int) and aid == self._ask_shown_id):
            return
        shown = dict(self._ask_shown or {})
        cid = self._ask_shown_cid or shown.get("cid")
        sid = str(shown.get("sid") or "")
        qid = str(shown.get("qid") or "q_0")
        is_multi = bool(shown.get("multi"))
        options = list(shown.get("options") or [])
        pend = self._acp_questions.get(cid) if cid else None
        if not options and pend:
            options = list(pend.get("options") or [])
            sid = sid or str(pend.get("sid") or "")

        # 先解码再改状态：答案无效时必须原样保留当前显示态与队列，
        # 否则会"队列前进了但答案没投出去"——用户平白丢一题，且没有
        # 任何路径能重答（设备已乐观退出提问页）。
        picks = self._decode_ask_picks(mask, index, len(options), is_multi)
        if cid is None or not picks:
            self._log(f"[daemon] 设备作答 #{aid} 未给出有效选项"
                      f"（cid={cid} picks={picks}），保留当前提问页")
            return
        labels = [options[i] for i in picks]
        # 至此答案有效，才推进状态：设备已乐观退出提问页，先清显示态
        # （停掉保活重推，防止提交后被再次推回）。
        self._clear_ask_shown()
        # 队列里还有后面的题 → 只累积，不投递。
        nxt = self._advance_ask_queue()
        # 中间题只累积，不需要 sid / ACP 通道：即使此刻通道不可用也能先把
        # 答案存住，等最后一题再一起投（避免白白丢掉用户已做的选择）。
        if nxt is not None:
            self._ask_accum[cid] = self._ask_accum.get(cid, {})
            self._ask_accum[cid][qid] = labels
            self._log(f"[daemon] 设备作答 #{aid} 第 {qid} 题已记："
                      f"{'、'.join(l[:16] for l in labels)}"
                      f"（待答剩余 {len(self._ask_queue)} 题，暂不投递）")
            return
        # 最后一题：合并此前累积的答案，一次性投递。
        answers = dict(self._ask_accum.pop(cid, {}))
        answers[qid] = labels
        if not sid:
            self._log(f"[daemon] 设备作答 #{aid} 缺会话 id，未投递")
            return
        targets = self._answer_targets(sid)
        if not targets:
            self._log(f"[daemon] 设备作答 #{aid} 时 ACP 通道不在，未投递")
            return
        # 建确认账：请求 id 用 "ans-<cid>-<seq>"，响应回来时能对上号；
        # 全部连接都未受理 → 该提问失效、不再重推（见 _note_ans_result）。
        self._ans_watch[cid] = {"expect": len(targets), "fail": 0}
        for conn in targets:
            conn.post_request(
                "_codebuddy.ai/resolveInterruption",
                {"sessionId": sid, "toolCallId": cid, "decision": "allow",
                 "answers": self._encode_answers(answers)},
                tag=f"ans-{cid}")
        # 不再回 JSON-RPC result（走 callAskUserQuestion 原生应答）：我们
        # 已放弃成为会话 owner（不 session/load），resolveInterruption 是
        # 唯一官方通道；回 result 需要持有该提问的 rpc_id，而会话级连接已删。
        self._mark_answered(cid)
        self._log(f"[daemon] 设备作答 #{aid} 已投递："
                  f"{'；'.join(q + '=' + '、'.join(l[:16] for l in ls) for q, ls in answers.items())}"
                  f"（{len(targets)} 条连接）")

    @staticmethod
    def _decode_ask_picks(mask, index, n_opts: int, is_multi: bool) -> list[int]:
        """把设备回传的作答解码成选项序号列表（升序、去重、越界丢弃）。

        · 多选：新固件回 "mask"（位 i 对应第 i 个选项），可多位置位
        · 单选：回 "index"（单个序号）
        · 兼容：标了 multi 但设备只回了 index → 按单选处理（退化为选一项）
        """
        if isinstance(mask, int) and mask > 0:
            return [i for i in range(min(n_opts, 32)) if mask & (1 << i)]
        if isinstance(index, int) and 0 <= index < n_opts:
            return [index]
        return []

    @staticmethod
    def _encode_answers(answers: dict) -> dict:
        """把 {qid: [label, ...]} 规整成 resolveInterruption 的 answers 值。

        单选题直接给字符串（最常见的形态，服务端一定认）；多选题给
        逗号连接的字符串——服务端按 label 文本回填问题原文，逗号连接能让
        一次回传多个选项。若后续实测发现服务端接受数组，改这里即可。
        """
        out = {}
        for qid, labels in answers.items():
            out[qid] = labels[0] if len(labels) == 1 else ",".join(labels)
        return out

    def _mark_answered(self, cid: str) -> None:
        """记住已处理的提问（重连重放时用来跳过）。"""
        if not cid:
            return
        self._answered_cids.add(cid)
        if len(self._answered_cids) > 200:
            for k in list(self._answered_cids)[:100]:
                self._answered_cids.discard(k)

    def _note_ans_result(self, cid: str, ok: bool) -> None:
        """设备作答的响应到达时入账；全部未受理 → 标记提问失效、不再重推。

        投递时按目标连接数建账（expect=N）；任一条回 resolved=true 即销账，
        并写入"不再重推"名单（防转录不落 result 时的重启回潮）。
        累计 N 条都未受理且无一成功，说明服务端已无该提问的活跃中断（多见
        于转录里未闭合的残留提问）：记入跳过名单并留日志——否则提问页会
        每隔约 2s 重推一次，无限循环。
        """
        w = self._ans_watch.get(cid)
        if w is None:
            return
        if ok:
            self._ans_watch.pop(cid, None)
            # 成功受理 → 持久化销账：服务端转录偶发不落 result（实测两次：
            # 14:09、14:34），若不记盘，重启后该提问会被当待答重推（幽灵）。
            # 与"用户跳过"共用同一名单（语义：不再重推的提问）。
            skip_list_add(cid)
            # 已确认送达的提问立即记为已答：转录迟迟不落 result 期间，
            # 状态推流不再把该会话显示成 NEED_ANSWER（否则用户会误以为
            # 作答没送达、"WorkBuddy 一直在等待"）。
            self._mark_answered(cid)
            return
        w["fail"] += 1
        if w["fail"] >= w["expect"]:
            self._ans_watch.pop(cid, None)
            self._ask_skipped.add(cid)
            # 提问已失效：正在排队的后续题一并作废，否则会继续往设备上推
            # 残页（每轮 2s 一次，永远答不完）。
            if self._ask_queue_cid == cid:
                self._ask_queue.clear()
                self._ask_queue_cid = None
            self._ask_accum.pop(cid, None)
            self._log(f"[daemon] 提问 {cid[:24]}… 所有连接均无活跃中断，"
                      f"标记失效、不再重推")

    def _clear_ask_shown(self) -> None:
        """收起提问页显示状态（作答/跳过/闭合共用，顺带停掉保活重推）。"""
        self._ask_shown_cid = None
        self._ask_shown_id = -1
        self._ask_shown = None
        self._ask_shown_at = 0.0
        self._ask_shown_payload = None

    # ---- ACP 事件（来自 AcpConnection 线程）----

    async def _on_acp_event(self, ev: dict) -> None:
        if "_acp_info" in ev:
            self._log(f"[daemon] ACP: {ev['_acp_info']}")
            return
        if "_acp_error" in ev:
            self._log(f"[daemon] ACP 通道异常: {ev['_acp_error']}")
            return
        if "_acp_post" in ev:
            # 短 POST 的响应：id 为 "ans-<cid>-<seq>" 的是设备作答
            # （resolveInterruption）的结果。响应体是 SSE 形状，须逐行解析
            # （":ok" + "event: message" + "data: {...}"），不能整段 json.loads。
            post = ev["_acp_post"] or {}
            rid = post.get("id")
            port = ev.get("_src_port")
            resp = post.get("resp") or ""
            objs = _sse_json_objects(resp)
            if isinstance(rid, str) and rid.startswith("ans-"):
                cid = rid[4:].rsplit("-", 1)[0]
                obj = next((o for o in objs if o.get("id") == rid), None)
                if obj is None and len(objs) == 1:
                    obj = objs[0]   # 兜底：单条响应当作本请求的结果
                if not isinstance(obj, dict):
                    self._log(f"[daemon] :{port} 作答响应无法解析：{resp[:120]}")
                    self._note_ans_result(cid, ok=False)
                elif obj.get("error"):
                    self._log(f"[daemon] :{port} 作答未被受理：{obj['error']}")
                    self._note_ans_result(cid, ok=False)
                else:
                    res = obj.get("result") or {}
                    if res.get("resolved"):
                        self._log(f"[daemon] 作答已送达 worker :{port}"
                                  f"（resolved=true）")
                        self._note_ans_result(cid, ok=True)
                    else:
                        self._log(f"[daemon] :{port} 无匹配中断，未受理"
                                  f"（resolved=false）")
                        self._note_ans_result(cid, ok=False)
                return
            if any(o.get("error") for o in objs):
                err = next(o["error"] for o in objs if o.get("error"))
                self._log(f"[daemon] 设备作答未被接受（可能已在别处作答）：{err}")
            return
        # 诊断：服务端→客户端的请求（带 id 且有 method）全部留痕，
        # 用于确认 AskUserQuestion 是否真的会被推给我们。
        if ev.get("method") and "id" in ev:
            self._log(f"[daemon] ACP 请求 {ev.get('method')} id={ev.get('id')}")
        if ev.get("method") == "_codebuddy.ai/question":
            pend = self._build_acp_pending(ev.get("id"), ev.get("params") or {})
            if pend and pend["cid"] in self._answered_cids:
                return   # 重连后重放的旧提问：已处理过，不再上屏
            if pend:
                pend["port"] = ev.get("_src_port")
                pend["sid"] = ev.get("_src_sid") or pend.get("sid") or ""
                self._acp_questions[pend["cid"]] = pend
                self._log(f"[daemon] 收到 ACP 提问 {pend['cid'][:24]} "
                          f"设备可答={pend['answerable']}")

    @staticmethod
    def _build_acp_pending(rpc_id, params: dict) -> dict | None:
        """把 _codebuddy.ai/question 请求归一化为内部 pending 结构。"""
        try:
            schema = params.get("schema") or {}
            qlist = schema.get("questions") or []
            if not isinstance(qlist, list) or not qlist:
                return None
            tool_call_id = str(params.get("toolCallId") or "")
            if not tool_call_id:
                return None
            # 逐题归一化，复用转录通道的同一套规则（qid/label/单选取舍一致）。
            ones = []
            for i, q in enumerate(qlist):
                one = _one_question(q, i)
                if one and one["options"]:
                    ones.append(one)
            if not ones:
                return None
            first = ones[0]
            return {
                "cid": tool_call_id,
                "tool": "AskUserQuestion",
                "hint": first["hint"],
                "options": first["options"],
                # 设备作答门槛：单题 + 单选 + 1~6 个选项（多题走队列逐题下发）。
                "answerable": (len(ones) == 1 and first["answerable"]),
                "rpc_id": rpc_id,
                "port": None,   # 由 _on_acp_event 用 _src_port 覆盖
                "sid": "",      # 由 _on_acp_event 用 _src_sid 覆盖
                "qid": first["qid"],
                "qlist": ones,
                "session_id": str(params.get("sessionId") or ""),
            }
        except (AttributeError, TypeError):
            return None

    # ---- ACP worker 发现循环 ----

    async def _acp_discover_loop(self) -> None:
        """周期发现本地 WorkBuddy worker（只维护名单；会话连接按需建立）。

        connect 返回 200 的端口为 worker；其它 WorkBuddy 内部端口（404）
        加入忽略名单，端口消失后自动清除。
        """
        while not self._stop.is_set():
            try:
                ports = await asyncio.to_thread(_list_workbuddy_ports)
                port_set = set(ports)
                # 端口消失：清理 worker/忽略名单及其端口哨兵
                for p in (self._worker_ports | self._nonworker_ports) - port_set:
                    self._worker_ports.discard(p)
                    self._nonworker_ports.discard(p)
                    sent = self._acp_sentries.pop(p, None)
                    if sent:
                        sent.stop()
                for port in ports:
                    if port in self._worker_ports or port in self._nonworker_ports:
                        continue
                    cid = await asyncio.to_thread(probe_worker, port)
                    if cid:
                        self._worker_ports.add(port)
                        self._log(f"[daemon] 发现 ACP worker :{port}")
                        self._ensure_sentry_bg(port)
                    else:
                        self._nonworker_ports.add(port)
                # 哨兵例行维护：每个已知 worker 至少一条连接（作答投递的兜底
                # 覆盖；建失败或断线时每轮自动重建）。
                for port in list(self._worker_ports):
                    sent = self._acp_sentries.get(port)
                    if sent is not None and sent.alive:
                        continue
                    if sent is not None:
                        self._acp_sentries.pop(port, None)
                        sent.stop()
                    self._ensure_sentry_bg(port)
            except Exception as exc:
                self._log(f"[daemon] ACP 发现出错: {exc}")
            await asyncio.sleep(ACP_DISCOVER_INTERVAL)


    async def _status_loop(self) -> None:
        await self._push_status()
        while True:
            await asyncio.sleep(self._status_interval)
            try:
                await self._push_status()
            except Exception as exc:
                self._log(f"[daemon] 状态推流出错: {exc}")

    # ---- 周期积分 ----

    async def _push_credit(self) -> None:
        if not self._auth:
            return
        remain, total = fetch_balance(self._auth)
        ok = await self._write({"remain": remain, "total": total})
        # 积分已取到：清空错误态，并把「一键登录」状态复位为 idle ——
        # 否则 done 会一直挂着，将来凭据失效时前端按钮被隐藏、提示区被旧文案占住。
        self._st.set(credit={"remain": remain, "total": total}, credit_reason="",
                     login_state="idle", login_msg="")
        # 成功即清空错误态，让下一次失败能重新完整打印。
        self._credit_err, self._credit_err_count = "", 0
        if ok:
            self._log(f"[daemon] 积分已推 remain={remain:g} total={total:g}")
        else:
            self._log("[daemon] 积分已查询，设备未连接（下一周期再推）")

    def _reload_credit_auth(self) -> bool:
        """重新解析凭据，返回是否可用；仅在状态变化时打日志。"""
        auth, reason = _load_credit_auth()
        changed = (reason or "") != self._auth_reason
        self._auth, self._auth_reason = auth, (reason or "")
        self._st.set(credit_reason=self._auth_reason if not auth else "")
        if changed:
            if auth:
                self._log("[daemon] 已检测到 AIWK 凭据，周期积分恢复")
            else:
                self._log(f"[daemon] 周期积分不可用：{self._auth_reason}；"
                          "如需启用请执行 python wb_credential.py login")
        return bool(auth)

    def _note_credit_error(self, exc: Exception) -> None:
        """积分错误降噪：同一错误按 CREDIT_ERR_REPEAT 合并，避免每周期刷屏。"""
        text = str(exc)
        now = time.monotonic()
        if text != self._credit_err:
            self._credit_err, self._credit_err_at, self._credit_err_count = text, now, 1
            self._log(f"[daemon] 积分查询失败（下一周期再试）: {text}")
            self._st.set(credit_reason=text)
            return
        self._credit_err_count += 1
        if now - self._credit_err_at >= CREDIT_ERR_REPEAT:
            self._log(f"[daemon] 积分查询仍失败（已重试 {self._credit_err_count} 次）: {text}")
            self._credit_err_at, self._credit_err_count = now, 0

    async def _credit_loop(self) -> None:
        if self._credit_interval <= 0:
            self._log(f"[daemon] 周期积分禁用（interval={self._credit_interval}）")
            return
        while not self._stop.is_set():
            if not self._auth and not self._reload_credit_auth():
                # 无凭据时按较长间隔重试：用户补一次 wb_credential.py login 即可
                # 自愈，不必重启 daemon。
                await asyncio.sleep(CREDIT_AUTH_RETRY)
                continue
            try:
                await self._push_credit()
            except Exception as exc:
                self._note_credit_error(exc)
                # token 失效时丢掉缓存凭据，下一轮重新解析会触发刷新。
                if "401" in str(exc) or "403" in str(exc):
                    self._auth = None
            await asyncio.sleep(self._credit_interval)

    # ---- 审批遥控 ----

    async def _on_approval(self, tool: str, hint: str, timeout: float,
                          session_id: str = "") -> str | None:
        # AskUserQuestion 由专用提问页呈现，不走设备审批闸门：走审批会切到审批页
        # 并强制关掉提问页。hook 侧已过滤，这里是配置未更新时的兜底（fail-open）。
        if (tool or "").strip().lower() == "askuserquestion":
            self._log("[daemon] 提问不走设备审批，交由提问页（fail-open）")
            return None
        if not await self._ensure_ble():
            return None
        approval_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._notify_events[approval_id] = fut
        active_key = f"{session_id}|permission|{tool}"
        self._active_approvals.add(active_key)
        try:
            ok = await self._write(
                {"type": "approval", "id": approval_id, "tool": tool, "hint": hint})
            if not ok:
                self._notify_events.pop(approval_id, None)
                return None
        except Exception:
            self._notify_events.pop(approval_id, None)
            return None
        self._log(f"[daemon] 审批 #{approval_id} 已下发 tool={tool} hint=…{hint[:24]}，等待按键")
        try:
            key = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._log(f"[daemon] 审批 #{approval_id} 超时，fail-open")
            return None
        finally:
            self._notify_events.pop(approval_id, None)
            self._active_approvals.discard(active_key)
        self._log(f"[daemon] 审批 #{approval_id} 按键={key}")
        if key == "ok":
            return "allow"
        if key == "down":
            return "deny"
        return None

    @staticmethod
    def _session_waiting_question(p: dict) -> bool:
        """该会话此刻是否已有未作答的 AskUserQuestion。

        status_hook 的 Notification 载荷带 session_id / cwd，直接读该会话
        转录尾部即可判断，无需等 2s 的状态轮询。
        """
        sid = str(p.get("session_id") or "")
        cwd = str(p.get("cwd") or "")
        if not sid or not cwd:
            return False
        try:
            tr = read_transcript(cwd, sid)
        except Exception:
            return False
        return bool((tr or {}).get("pending"))

    async def _on_event(self, ev: str, p: dict) -> None:
        """处理 status_hook 上报的生命周期事件，向设备推送提醒（不阻塞、不回决）。

        覆盖两类现有阻塞式审批之外的场景：
          * Notification / permission_prompt：WorkBuddy 弹出权限确认框
          * Stop / ends_with_question：助手以问题收尾、等待用户回答
        status_hook 仅给 2s 超时，故设备不在线时直接跳过、绝不触发连接尝试。
        """
        sid = str(p.get("session_id") or "")
        tool = str(p.get("tool_name") or "")
        ntype = str(p.get("notification_type") or "")
        kind = ""
        if ev == "Notification" and ntype == "permission_prompt":
            kind = "permission"
        elif ev == "Stop" and bool(p.get("ends_with_question")):
            kind = "question"
        if not kind:
            return
        if self._ble is None or not self._ble.is_connected:
            return
        # 提问页正在显示、或该会话已有未作答的提问时，都不再推审批提醒：
        # 提醒会切到审批页并把提问页顶掉。
        # 现场读转录是必要的——提问写入转录（10:51:24）早于 WorkBuddy 的
        # permission_prompt 通知（10:51:25），而状态循环每 2s 才轮询一次，
        # 只靠 _ask_shown_cid 会晚一步、先闪出审批页。
        if self._ask_shown_cid is not None or self._session_waiting_question(p):
            self._log(f"[daemon] 该会话正在等待提问作答，跳过 {kind} 提醒（避免顶掉提问页）")
            return
        key = f"{sid}|{kind}|{tool}"
        # 同一审批项已在阻塞等待按键（PreToolUse 路径），不再重复提醒。
        if key in self._active_approvals:
            return
        now = time.monotonic()
        for k in [k for k, exp in self._event_dedup.items() if exp <= now]:
            self._event_dedup.pop(k, None)
        if self._event_dedup.get(key, 0.0) > now:
            return
        self._event_dedup[key] = now + EVENT_DEDUP_TTL
        approval_id = self._next_id
        self._next_id += 1
        ok = await self._write({
            "type": "approval", "id": approval_id,
            "tool": tool or kind, "hint": ntype or kind})
        self._log(f"[daemon] {kind} 提醒已推送 tool={tool or kind}"
                  f"（{'成功' if ok else '写帧失败'}）")

    # ---- TCP server（审批 IPC） ----

    async def _dispatch(self, request: dict) -> dict:
        cmd = request.get("cmd")
        if cmd == "ping":
            return {"ok": True}
        if cmd == "approval":
            tool = str(request.get("tool") or "")
            hint = str(request.get("hint") or "")
            timeout = float(request.get("timeout") or 90.0)
            session_id = str(request.get("session_id") or "")
            decision = await self._on_approval(tool, hint, timeout, session_id)
            return {"ok": True, "decision": decision}
        if cmd == "event":
            ev = str(request.get("event") or "")
            payload = request.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            await self._on_event(ev, payload)
            return {"ok": True}
        if cmd == "status":
            st = {
                "type": "status_list",
                "count": 1,
                "tasks": [{
                    "state": str(request.get("state") or "RUNNING"),
                    "model": str(request.get("model") or "test-model"),
                    "name": str(request.get("msg") or "manual status push"),
                    "credit": float(request.get("credit") or 0.0),
                }],
                "ts": int(time.time() - self._start_time),
            }
            ok = await self._write(st)
            self._log(f"[daemon] 手动会话已推 {st['tasks'][0]['state']} {st['tasks'][0]['name'][:30]}")
            return {"ok": ok}
        return {"ok": False, "error": f"unknown cmd: {cmd}"}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw or len(raw) > MAX_LINE_BYTES:
                return
            try:
                request = json.loads(raw.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                await self._reply(writer, {"ok": False, "error": "malformed json"})
                return
            if not isinstance(request, dict):
                await self._reply(writer, {"ok": False, "error": "expected object"})
                return
            await self._reply(writer, await self._dispatch(request))
        except (asyncio.TimeoutError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                await self._reply(writer, {"ok": False, "error": str(exc)[:200]})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, payload: dict) -> None:
        writer.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()

    # ---- 生命周期 ----

    async def run(self) -> None:
        self._stop = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self._port)
        await self._server.start_serving()
        target = self._address or "待扫描"
        self._log(f"[daemon] IPC 已监听 127.0.0.1:{self._port}，设备={target}")
        tasks = [
            asyncio.create_task(self._status_loop(), name="status"),
            asyncio.create_task(self._credit_loop(), name="credit"),
            asyncio.create_task(self._device_watch_loop(), name="watch"),
            asyncio.create_task(self._acp_discover_loop(), name="acp"),
            asyncio.create_task(self._voice_loop(), name="voice"),
        ]
        try:
            await self._stop.wait()
        finally:
            for t in tasks:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
            for conn in list(self._acp_sentries.values()):
                conn.stop()
            self._acp_sentries.clear()
            await self._shutdown_ble()
            if self._server is not None:
                self._server.close()
                try:
                    await self._server.wait_closed()
                except Exception:
                    pass
                self._server = None
            self._st.set(connected=False)
            self._log("[daemon] 已停止")

    async def _shutdown_ble(self) -> None:
        if self._ble is not None:
            try:
                await self._ble.disconnect()
            except Exception:
                pass
            self._ble = None

# ===================== daemon 生命周期控制 =====================

class DaemonController:
    """在独立线程跑 daemon 的 asyncio loop，支持 Web 线程启停。"""

    def __init__(self, st: AppState, address: str | None, port: int = IPC_PORT,
                 credit_interval: float = CREDIT_INTERVAL) -> None:
        self._st = st
        self._address = address
        self._port = port
        self._credit_interval = credit_interval
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._daemon: UnifiedDaemon | None = None
        self._login_thread: threading.Thread | None = None

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> bool:
        if self.is_alive():
            return False
        if self._address:
            self._st.set(address=self._address)  # 启动即暴露目标地址，供前端首次配对判定
        self._thread = threading.Thread(target=self._run, daemon=True, name="wb-daemon")
        self._st.set(running=True)
        self._thread.start()
        return True

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._amain())
        except Exception as exc:
            self._st.log(f"[daemon] 异常退出: {exc}")
        finally:
            self._st.set(running=False)
            self._loop.close()
            self._loop = None
            self._daemon = None

    async def _amain(self) -> None:
        # IPC 与 BLE 解耦：无论此刻能否发现设备，daemon 都立即启动并监听 IPC；
        # 设备扫描/重连由 UnifiedDaemon 的看护循环在后台持续进行。
        self._daemon = UnifiedDaemon(
            self._st, self._address or "", port=self._port,
            status_interval=STATUS_INTERVAL, credit_interval=self._credit_interval)
        try:
            await self._daemon.run()
        except asyncio.CancelledError:
            pass

    def stop(self) -> bool:
        if not self.is_alive():
            self._st.set(running=False)
            return True
        loop = self._loop
        daemon = self._daemon
        if loop is not None and daemon is not None:
            loop.call_soon_threadsafe(daemon.request_stop)
        return True

    # 调试用：通过当前 BLE 连接发一条伪造审批帧（长命令 + 多类关键词）。
    # 在 daemon 事件循环线程内执行写帧，等待结果，超时即视为失败。
    def send_test_approval(self) -> bool:
        loop = self._loop
        daemon = self._daemon
        if loop is None or daemon is None:
            return False
        payload = {
            "type": "approval",
            "id": 9001,
            "tool": "bash",
            "hint": ("sudo rm -rf /tmp/wb-test/cache-dir --verbose "
                     "--preserve-permissions # cleanup old build artifacts"),
        }
        fut = asyncio.run_coroutine_threadsafe(daemon._write(payload), loop)
        try:
            return bool(fut.result(timeout=3))
        except Exception:
            return False

    def send_test_voice_rec(self) -> bool:
        """触发设备录音（等价按一次 DOWN 键），用于验证语音上行链路。

        设备侧按 strstr 匹配 "\"voice\":\"rec\""，所以必须原样发字节：
        json.dumps 默认在冒号后加空格（{"voice": "rec"}），匹配不上。
        正式链路不会发这一帧，它是固件里留的验收钩子。
        """
        loop = self._loop
        daemon = self._daemon
        if loop is None or daemon is None:
            return False
        fut = asyncio.run_coroutine_threadsafe(
            daemon._write_raw(b'{"voice":"rec"}\n'), loop)
        try:
            return bool(fut.result(timeout=3))
        except Exception:
            return False

    # 设置提示音音量（0..100，0 = 静音）：持久化到本地配置并立即下发设备。
    # test=True 时顺带让设备试听一声（调音量不用等真事件）。
    # 返回 False 表示帧没写出去（设备未连接/写超时），配置仍已保存，
    # 连上后由看护循环补推。
    def set_beep_vol(self, vol: int, test: bool = False) -> bool:
        vol = beep_vol_clamp(vol)
        cfg = console_cfg_load()
        cfg["beep_vol"] = vol
        console_cfg_save(cfg)
        return self._send_beep_cfg(vol, test)

    # 试听：只发一帧带 beep_test 的 cfg，不改音量。
    def test_beep(self) -> bool:
        return self._send_beep_cfg(beep_vol_get(), True)

    def _send_beep_cfg(self, vol: int, test: bool) -> bool:
        """在 daemon 事件循环线程内写一帧 cfg，超时即视为失败。"""
        loop = self._loop
        daemon = self._daemon
        if loop is None or daemon is None:
            return False
        payload: dict = {"type": "cfg", "beep_vol": vol}
        if test:
            payload["beep_test"] = 1
        fut = asyncio.run_coroutine_threadsafe(daemon._write(payload), loop)
        try:
            return bool(fut.result(timeout=3))
        except Exception:
            return False

    # 切换设备链路（蓝牙 / WiFi）：写配置并重启 daemon。
    # 两条链路的 transport（BLE GATT / TCP）汾全不同，没法热切，只能重建。
    def set_link_mode(self, mode: str) -> dict:
        mode = _link_mode_norm(mode)
        if mode == "ble":
            # 蓝牙链路靠 bleak；WiFi 分支不装它。缺了就别让用户白等一次重启。
            import importlib.util
            if importlib.util.find_spec("bleak") is None:
                return {"ok": False, "mode": "ble",
                        "err": "未安装 bleak（蓝牙依赖），请先 pip install bleak"}
        cfg = console_cfg_load()
        old = _link_mode_norm(cfg.get("link_mode"))
        cfg["link_mode"] = mode
        console_cfg_save(cfg)
        if mode == old:
            return {"ok": True, "mode": mode, "restarted": False}
        name = "WiFi" if mode == "wifi" else "蓝牙"

        # 先清掉旧地址：蓝牙是 MAC（CC:11:AE:…），WiFi 是 IP:端口，两套命名
        # 不能互相顶替。不清的话切完还显示着上一条链路的地址，看着像“地址还在、
        # 只是没连上”，反而干扰判断。
        self._st.set(address="", connected=False)

        if not self.is_alive():
            # 本来就没跑：直接按新配置起，不算重启。
            self.start()
            self._st.log("[console] 链路切到 %s（接收端未运行，已直接启动）" % name)
            return {"ok": True, "mode": mode, "restarted": True}

        def _bounce() -> None:
            self.stop()
            for _ in range(120):                # 最多等 30 秒
                if not self.is_alive():
                    break
                time.sleep(0.25)
            self.start()
            self._st.log("[console] 链路切到 %s，接收端已重启" % name)

        threading.Thread(target=_bounce, daemon=True, name="wb-link-switch").start()
        return {"ok": True, "mode": mode, "restarted": True}

    # 切换语音链路：持久化到本地配置，并同步运行中的 daemon（无需重启）。
    def set_voice_mode(self, mode: str, hold=None) -> dict:
        """mode: ime / workbuddy；hold: workbuddy 下是“按住”还是“点按切换”。

        两个值都写回配置文件，daemon 在线时同时改内存里的开关：
        下一次按键就按新链路走，不用重启控制台，也不影响正在录的那一轮。
        """
        mode = _voice_mode_norm(mode)
        cfg = console_cfg_load()
        cfg["voice_mode"] = mode
        if hold is not None:
            cfg["voice_wb_hold"] = bool(hold)
        console_cfg_save(cfg)

        daemon, loop = self._daemon, self._loop
        if daemon is not None and loop is not None:
            def apply():
                daemon._voice_mode = mode
                if hold is not None:
                    daemon._wb_hold = bool(hold)
                daemon._log("[voice] 链路切到 %s"
                            % ("WorkBuddy 自带语音" if mode == "workbuddy" else "输入法听写"))
            loop.call_soon_threadsafe(apply)
        return {"mode": mode, "hold": bool(cfg.get("voice_wb_hold"))}

    # 切换「允许设备端作答」：持久化到本地配置，并同步运行中的 daemon。
    def set_device_answer(self, on: bool) -> bool:
        cfg = console_cfg_load()
        cfg["device_answer"] = bool(on)
        console_cfg_save(cfg)
        daemon = self._daemon
        loop = self._loop
        if daemon is not None and loop is not None:
            def apply():
                daemon._device_answer_enabled = bool(on)
            loop.call_soon_threadsafe(apply)
        return True

    def trigger_login(self) -> bool:
        """后台执行 wb_credential.login()（自动打开浏览器授权）。

        完成后把结果写回 AppState，并通知 daemon 重新加载凭据 + 立即推一次积分。
        登录进行中重复调用返回 False（防重入）。
        """
        if self._login_thread is not None and self._login_thread.is_alive():
            return False
        self._st.set(login_state="running",
                     login_msg="已打开浏览器，请在浏览器中完成登录授权…")

        def _worker():
            try:
                import wb_credential
                auth = wb_credential.login(open_browser=True)
                who = (auth.get("email") or auth.get("nickname")
                       or auth.get("uid") or "已登录")
                self._st.set(login_state="done",
                             login_msg=f"登录成功：{who}，积分即将刷新")
                self._st.log(f"[app] 一键登录成功：{who}")
                self._notify_login_done()
            except Exception as exc:
                self._st.set(login_state="error", login_msg=f"登录失败：{exc}")
                self._st.log(f"[app] 一键登录失败：{exc}")

        self._login_thread = threading.Thread(
            target=_worker, daemon=True, name="wb-login")
        self._login_thread.start()
        return True

    def _notify_login_done(self) -> None:
        """登录成功后，让 daemon 重新解析凭据并立即推一次积分。"""
        loop, daemon = self._loop, self._daemon
        if loop is None or daemon is None:
            return

        def _apply():
            async def _do():
                try:
                    if daemon._reload_credit_auth():
                        await daemon._push_credit()
                except Exception as exc:
                    daemon._note_credit_error(exc)
            asyncio.ensure_future(_do())

        try:
            loop.call_soon_threadsafe(_apply)
        except Exception:
            pass

async def find_device() -> str:
    from bleak import BleakScanner
    print(f"扫描 {DEVICE_NAME} ...", flush=True)
    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
    for d in devices:
        if (d.name or "").strip() == DEVICE_NAME or DEVICE_NAME in (d.name or ""):
            print(f"  找到 {d.name} @ {d.address}", flush=True)
            return d.address
    raise RuntimeError(f"未找到设备 {DEVICE_NAME}（请确认设备已开机并停留在主页面：积分 / 会话 / 运行页）")

# ===================== Web UI 前端 =====================

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="graphite">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WORKBUDDY 控制台 · AIWK 本地服务</title>
<style>
/* ============================================================
   设计令牌
   主题通过 html[data-theme] 切换，全部为本地 CSS 变量，
   不依赖任何外部 CDN；断网时页面与图标照常可用。
   ============================================================ */
:root{
  --bg:#0b0e13; --bg2:#0e1116; --panel:#11151c; --panel2:#0b0d11;
  --line:#1e2734; --line2:#2a3546;
  --txt:#e8eef7; --muted:#93a2b8; --dim:#64748b;
  --accent:#22d3ee; --accent2:#67e8f9; --accent-ink:#04222a;
  --ok:#34d399; --warn:#fbbf24; --err:#fb7185; --info:#818cf8;
  --ok-bg:rgba(52,211,153,.12); --warn-bg:rgba(251,191,36,.12);
  --err-bg:rgba(251,113,133,.12); --accent-bg:rgba(34,211,238,.12);
  --info-bg:rgba(129,140,248,.12);
  --shadow:0 18px 40px -24px rgba(0,0,0,.9);
  --mono:"JetBrains Mono","Fira Code",ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace;
  --sans:Inter,system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  --r:14px; --r-sm:10px;
}
html[data-theme="nord"]{
  --bg:#0d1218; --bg2:#101820; --panel:#141d27; --panel2:#0a0f15;
  --line:#1e2b38; --line2:#2b3c4d;
  --txt:#e5eef8; --muted:#93a7bd; --dim:#6b7f95;
  --accent:#7dd3fc; --accent2:#bae6fd; --accent-ink:#04202e;
  --ok:#5eead4; --warn:#fcd34d; --err:#fda4af; --info:#a5b4fc;
  --ok-bg:rgba(94,234,212,.12); --warn-bg:rgba(252,211,77,.12);
  --err-bg:rgba(253,164,175,.12); --accent-bg:rgba(125,211,252,.12);
  --info-bg:rgba(165,180,252,.12);
}
html[data-theme="warm"]{
  --bg:#12100d; --bg2:#17130f; --panel:#1c1712; --panel2:#100d0a;
  --line:#2b241c; --line2:#3a3026;
  --txt:#f4ece0; --muted:#b9a892; --dim:#8a7b68;
  --accent:#f0b862; --accent2:#fbd38d; --accent-ink:#241703;
  --ok:#a3c98a; --warn:#e8b25a; --err:#e08a7a; --info:#c2a7e0;
  --ok-bg:rgba(163,201,138,.12); --warn-bg:rgba(232,178,90,.12);
  --err-bg:rgba(224,138,122,.12); --accent-bg:rgba(240,184,98,.13);
  --info-bg:rgba(194,167,224,.12);
}
html[data-theme="sage"]{
  --bg:#0c1210; --bg2:#101714; --panel:#141d19; --panel2:#0a100e;
  --line:#1e2b25; --line2:#2a3b33;
  --txt:#e6f1ea; --muted:#93ab9c; --dim:#6b8274;
  --accent:#4ade80; --accent2:#86efac; --accent-ink:#03210f;
  --ok:#4ade80; --warn:#d9c46b; --err:#f08c8c; --info:#8fd3c7;
  --ok-bg:rgba(74,222,128,.12); --warn-bg:rgba(217,196,107,.12);
  --err-bg:rgba(240,140,140,.12); --accent-bg:rgba(74,222,128,.12);
  --info-bg:rgba(143,211,199,.12);
}
html[data-theme="light"]{
  --bg:#f4f6fa; --bg2:#ffffff; --panel:#ffffff; --panel2:#f0f3f8;
  --line:#e2e8f0; --line2:#cbd5e1;
  --txt:#0f1a2b; --muted:#526176; --dim:#7b8a9e;
  --accent:#0891b2; --accent2:#0e7490; --accent-ink:#ffffff;
  --ok:#059669; --warn:#b45309; --err:#e11d48; --info:#4f46e5;
  --ok-bg:rgba(5,150,105,.10); --warn-bg:rgba(180,83,9,.10);
  --err-bg:rgba(225,29,72,.10); --accent-bg:rgba(8,145,178,.10);
  --info-bg:rgba(79,70,229,.10);
  --shadow:0 10px 26px -20px rgba(15,26,43,.5);
}

*{box-sizing:border-box;margin:0;padding:0}
html,body{height:100%}
body{
  background:var(--bg) fixed; color:var(--txt);
  font-family:var(--sans); font-size:14px; line-height:1.5;
  -webkit-font-smoothing:antialiased; min-height:100vh;
  display:flex; flex-direction:column;
  background-image:
    radial-gradient(900px 420px at 12% -8%, color-mix(in srgb, var(--accent) 12%, transparent), transparent 70%),
    radial-gradient(760px 380px at 92% 0%, color-mix(in srgb, var(--info) 10%, transparent), transparent 72%),
    repeating-linear-gradient(0deg, transparent 0 31px, color-mix(in srgb, var(--line) 34%, transparent) 31px 32px),
    repeating-linear-gradient(90deg, transparent 0 31px, color-mix(in srgb, var(--line) 26%, transparent) 31px 32px);
  background-attachment:fixed;
}
::selection{background:color-mix(in srgb, var(--accent) 34%, transparent); color:var(--txt)}
.i{width:15px;height:15px;flex:0 0 auto;fill:none;stroke:currentColor;stroke-width:1.9;stroke-linecap:round;stroke-linejoin:round}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
a{color:inherit}

/* ---------------- 头部 ---------------- */
header{
  position:sticky; top:0; z-index:40;
  background:color-mix(in srgb, var(--bg2) 92%, transparent);
  backdrop-filter:blur(14px) saturate(140%);
  border-bottom:1px solid var(--line);
}
.hd{max-width:1440px;margin:0 auto;padding:9px 20px 8px;display:flex;flex-direction:column;gap:8px}
.hd-top{display:flex;align-items:center;gap:16px;flex-wrap:wrap;width:100%}
.hd-bot{display:flex;align-items:center;gap:8px;flex-wrap:wrap;width:100%;padding-top:8px;border-top:1px solid color-mix(in srgb,var(--line) 80%, transparent)}
.hd-bot .grow{flex:1 1 auto}
.brand{display:flex;align-items:center;gap:11px;min-width:0}
.mark{
  width:36px;height:36px;border-radius:11px;display:grid;place-items:center;cursor:pointer;
  background:linear-gradient(160deg, color-mix(in srgb,var(--accent) 22%, var(--panel)), var(--panel));
  border:1px solid var(--line2); color:var(--accent); position:relative; transition:.18s;
}
.mark:hover{border-color:color-mix(in srgb,var(--accent) 55%, var(--line2)); transform:translateY(-1px)}
.mark .dotlive{position:absolute;right:-2px;bottom:-2px;width:9px;height:9px;border-radius:50%;background:var(--dim);box-shadow:0 0 0 2.5px var(--bg2);transition:.2s}
.mark .dotlive.on{background:var(--ok);box-shadow:0 0 0 2.5px var(--bg2),0 0 10px var(--ok)}
.btitle{display:flex;align-items:center;gap:8px}
.btitle h1{font-size:15px;letter-spacing:.06em;font-weight:800}
.tag-mini{font-family:var(--mono);font-size:10px;letter-spacing:.1em;padding:2px 6px;border-radius:6px;background:var(--panel);border:1px solid var(--line2);color:var(--muted)}
.bmeta{display:flex;align-items:center;gap:7px;font-family:var(--mono);font-size:11px;color:var(--muted)}
.bmeta .sep{color:var(--line2)}
.bmeta strong{color:var(--txt);font-weight:600}
.copyable{cursor:pointer;transition:.15s;display:inline-flex;align-items:center;gap:4px}
.copyable:hover{color:var(--accent2)}

.telemetry{display:flex;align-items:center;gap:6px;padding-left:14px;border-left:1px solid var(--line)}
.tm{display:flex;align-items:center;gap:6px;padding:4px 9px;border-radius:9px;font-size:11px;font-family:var(--mono);
    background:color-mix(in srgb,var(--panel) 86%, transparent);border:1px solid var(--line);color:var(--muted);white-space:nowrap}
.tm strong{color:var(--txt);font-weight:600}
.tm.ok{color:var(--ok)} .tm.ac{color:var(--accent)} .tm.iv{color:var(--info)}

.hd-right{margin-left:auto;display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
.hd-bot .seg{margin-left:0}
.kbd{font-family:var(--mono);font-size:10px;padding:1px 5px;border-radius:5px;background:var(--panel);border:1px solid var(--line2);color:var(--muted)}

.seg{display:flex;align-items:center;gap:2px;padding:3px;border-radius:11px;background:color-mix(in srgb,var(--panel) 80%, transparent);border:1px solid var(--line)}
.seg button{
  border:0;background:transparent;color:var(--muted);font:inherit;font-size:11px;font-weight:600;
  padding:3px 9px;border-radius:8px;cursor:pointer;transition:.16s;white-space:nowrap;
}
.seg button:hover{color:var(--txt)}
.seg button.act{background:color-mix(in srgb,var(--accent) 18%, var(--panel));color:var(--accent2);
  box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--accent) 40%, transparent)}

.badge{
  display:inline-flex;align-items:center;gap:7px;padding:6px 12px;border-radius:999px;
  font-size:12px;font-weight:600;border:1px solid var(--line2);background:var(--panel);color:var(--muted);
  transition:.2s;white-space:nowrap;
}
.badge .bd{width:7px;height:7px;border-radius:50%;background:var(--dim)}
.badge.on{color:var(--ok);background:var(--ok-bg);border-color:color-mix(in srgb,var(--ok) 38%, transparent)}
.badge.on .bd{background:var(--ok);box-shadow:0 0 0 0 var(--ok);animation:pulse 2.4s infinite}
.badge.mid{color:var(--warn);background:var(--warn-bg);border-color:color-mix(in srgb,var(--warn) 38%, transparent)}
.badge.mid .bd{background:var(--warn)}
.badge.off{color:var(--err);background:var(--err-bg);border-color:color-mix(in srgb,var(--err) 34%, transparent)}
.badge.off .bd{background:var(--err)}
@keyframes pulse{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--ok) 60%, transparent)}70%{box-shadow:0 0 0 7px transparent}100%{box-shadow:0 0 0 0 transparent}}

.sw{display:inline-flex;align-items:center;gap:7px;padding:5px 10px;border-radius:10px;cursor:pointer;
    background:color-mix(in srgb,var(--panel) 86%, transparent);border:1px solid var(--line);transition:.16s;user-select:none}
.sw:hover{border-color:color-mix(in srgb,var(--accent) 42%, var(--line2))}
.sw span.lbl{font-size:11.5px;color:var(--muted);white-space:nowrap}
.sw input{position:absolute;opacity:0;pointer-events:none}
.sw .track{width:30px;height:16px;border-radius:99px;background:var(--line2);position:relative;transition:.2s;flex:0 0 auto}
.sw .track::after{content:"";position:absolute;top:2px;left:2px;width:12px;height:12px;border-radius:50%;background:#fff;transition:.2s;box-shadow:0 1px 3px rgba(0,0,0,.4)}
.sw input:checked + .track{background:var(--accent)}
.sw input:checked + .track::after{transform:translateX(14px)}
.sw input:focus-visible + .track{outline:2px solid color-mix(in srgb,var(--accent) 60%, transparent);outline-offset:2px}

.btn{
  display:inline-flex;align-items:center;gap:6px;padding:7px 13px;border-radius:10px;border:1px solid var(--line2);
  background:var(--panel);color:var(--txt);font:inherit;font-size:12.5px;font-weight:600;cursor:pointer;
  transition:.16s;white-space:nowrap;
}
.btn:hover{background:color-mix(in srgb,var(--panel) 70%, var(--line));transform:translateY(-1px)}
.btn:active{transform:translateY(0)}
.btn:disabled{opacity:.5;cursor:not-allowed;transform:none}
.btn.pri{background:linear-gradient(180deg, color-mix(in srgb,var(--accent) 88%, #fff 6%), var(--accent));color:var(--accent-ink);border-color:transparent}
.btn.pri:hover{filter:brightness(1.07)}
.btn.stop{background:var(--err-bg);color:var(--err);border-color:color-mix(in srgb,var(--err) 34%, transparent)}
.btn.start{background:var(--ok-bg);color:var(--ok);border-color:color-mix(in srgb,var(--ok) 34%, transparent)}
.btn.ghost{background:transparent;color:var(--muted)}
.btn.ghost:hover{color:var(--txt);background:color-mix(in srgb,var(--panel) 80%, transparent)}
.btn.ico{padding:6px}
.btn.sm{padding:4px 9px;font-size:11.5px;border-radius:8px}

/* ---------------- 主体 ---------------- */
main{max-width:1440px;width:100%;margin:0 auto;padding:18px 20px 26px;flex:1;display:flex;flex-direction:column;gap:16px}
.card{
  background:linear-gradient(180deg, color-mix(in srgb,var(--panel) 96%, transparent), var(--panel));
  border:1px solid var(--line); border-radius:var(--r); box-shadow:var(--shadow);
  position:relative; overflow:hidden;
}
.card::before{content:"";position:absolute;inset:0 0 auto;height:1px;background:linear-gradient(90deg,transparent,color-mix(in srgb,var(--accent) 34%, transparent),transparent);opacity:.75}
.card-hd{display:flex;align-items:center;gap:10px;padding:12px 15px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.card-hd h2{font-size:13px;font-weight:700;letter-spacing:.02em}
.card-hd .spacer{margin-left:auto}
.ibox{width:28px;height:28px;border-radius:9px;display:grid;place-items:center;flex:0 0 auto;
      background:var(--accent-bg);border:1px solid color-mix(in srgb,var(--accent) 32%, transparent);color:var(--accent)}
.ibox.iv{background:var(--info-bg);border-color:color-mix(in srgb,var(--info) 32%, transparent);color:var(--info)}
.ibox.ok{background:var(--ok-bg);border-color:color-mix(in srgb,var(--ok) 32%, transparent);color:var(--ok)}
.ibox.wn{background:var(--warn-bg);border-color:color-mix(in srgb,var(--warn) 32%, transparent);color:var(--warn)}

/* 指标卡 */
.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
.metric{padding:13px 14px 12px;display:flex;flex-direction:column;gap:8px;min-height:150px}
.metric-hd{display:flex;align-items:center;gap:9px}
.metric-hd .t{font-size:12.5px;font-weight:700}
.metric-hd .r{margin-left:auto;display:flex;align-items:center;gap:5px}
.metric .big{font-size:24px;font-weight:800;letter-spacing:-.02em;font-family:var(--mono);line-height:1.1}
.metric .unit{font-size:12px;color:var(--muted);font-weight:600;margin-left:2px}
.kv{display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:12px;color:var(--muted)}
.kv b{color:var(--txt);font-weight:600;font-family:var(--mono);font-size:12px;max-width:62%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.metric-ft{margin-top:auto;padding-top:9px;border-top:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11.5px;color:var(--muted)}
.chipst{display:inline-flex;align-items:center;gap:5px;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;
        background:var(--panel2);border:1px solid var(--line2);color:var(--muted);font-family:var(--mono)}
.chipst.ok{color:var(--ok);background:var(--ok-bg);border-color:color-mix(in srgb,var(--ok) 34%, transparent)}
.chipst.wn{color:var(--warn);background:var(--warn-bg);border-color:color-mix(in srgb,var(--warn) 34%, transparent)}
.chipst.er{color:var(--err);background:var(--err-bg);border-color:color-mix(in srgb,var(--err) 34%, transparent)}
.chipst .d{width:6px;height:6px;border-radius:50%;background:currentColor}

.bar{height:6px;border-radius:99px;background:var(--panel2);border:1px solid var(--line);overflow:hidden}
.bar > i{display:block;height:100%;width:0;border-radius:99px;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .5s ease}
.bar.wn > i{background:linear-gradient(90deg,var(--warn),#fcd34d)}
.bar.er > i{background:linear-gradient(90deg,var(--err),#fda4af)}

input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:5px;border-radius:99px;background:var(--panel2);border:1px solid var(--line);outline:none;cursor:pointer}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:15px;height:15px;border-radius:50%;background:var(--accent);border:2px solid var(--bg2);box-shadow:0 0 0 1px var(--accent),0 2px 6px rgba(0,0,0,.4)}
input[type=range]::-moz-range-thumb{width:13px;height:13px;border-radius:50%;background:var(--accent);border:2px solid var(--bg2)}

.ports{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}
.port{padding:6px 8px;border-radius:9px;background:var(--panel2);border:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;gap:6px}
.port .p{font-family:var(--mono);font-size:12px;font-weight:700;color:var(--accent2)}
.port .s{width:6px;height:6px;border-radius:50%;background:var(--ok);box-shadow:0 0 6px var(--ok)}
.port.empty{grid-column:1/-1;justify-content:center;color:var(--dim);font-size:11px;font-family:var(--mono);
              background:transparent;border:0;padding:0;height:14px}
.port .s.off{background:var(--dim);box-shadow:none}

/* 工作区双栏 */
.workspace{display:grid;grid-template-columns:minmax(0,7fr) minmax(0,5fr);gap:16px;align-items:start}
.col{display:flex;flex-direction:column;gap:16px;min-width:0}

/* 会话表 */
.tw{overflow-x:auto}
table{width:100%;border-collapse:collapse;text-align:left}
thead th{font-size:10.5px;letter-spacing:.06em;color:var(--dim);font-weight:700;
         padding:8px 10px;background:color-mix(in srgb,var(--panel2) 70%, transparent);border-bottom:1px solid var(--line);white-space:nowrap}
tbody td{padding:9px 10px;border-bottom:1px solid color-mix(in srgb,var(--line) 65%, transparent);font-size:12.5px;vertical-align:middle}
tbody tr{transition:.14s}
tbody tr:hover{background:color-mix(in srgb,var(--accent) 5%, transparent)}
tbody tr:last-child td{border-bottom:0}
.idc{display:flex;align-items:center;gap:8px;min-width:170px}
.led{width:7px;height:7px;border-radius:50%;flex:0 0 auto;box-shadow:0 0 8px currentColor}
.sid{font-family:var(--mono);font-size:10px;color:var(--dim)}
.sname{font-size:12.5px;font-weight:600;color:var(--txt);max-width:210px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chip{display:inline-block;padding:2px 8px;border-radius:7px;background:var(--panel2);border:1px solid var(--line2);
      font-family:var(--mono);font-size:11px;color:var(--muted);max-width:145px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.st{display:inline-flex;align-items:center;gap:6px;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;
    border:1px solid transparent;white-space:nowrap}
.st .d{width:5px;height:5px;border-radius:50%;background:currentColor}
.st.live .d{animation:pulse 1.8s infinite}
.mono-cell{font-family:var(--mono);font-size:12px;color:var(--muted);white-space:nowrap}
.empty-state{padding:34px 20px;text-align:center;color:var(--muted)}
.empty-state .ico2{width:42px;height:42px;border-radius:12px;margin:0 auto 10px;display:grid;place-items:center;background:var(--panel2);border:1px solid var(--line);color:var(--dim)}
.empty-state h4{font-size:13px;color:var(--txt);margin-bottom:4px}
.empty-state p{font-size:12px;color:var(--muted);max-width:340px;margin:0 auto}

/* 投递卡 */
.deliver{padding:14px 15px 15px;display:flex;flex-direction:column;gap:11px}
.tpl-row{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.tpl{font-size:11px;padding:4px 9px;border-radius:8px;background:var(--panel2);border:1px solid var(--line);
     color:var(--muted);cursor:pointer;transition:.15s;font:inherit;font-size:11px}
.tpl:hover{color:var(--accent2);border-color:color-mix(in srgb,var(--accent) 42%, var(--line))}
.ta-wrap{position:relative}
textarea#wbText{
  width:100%;min-height:92px;resize:vertical;padding:12px 13px 26px;border-radius:11px;
  background:var(--panel2);border:1px solid var(--line);color:var(--txt);font:inherit;font-size:13px;
  line-height:1.6;outline:none;transition:.16s;
}
textarea#wbText::placeholder{color:var(--dim)}
textarea#wbText:focus{border-color:color-mix(in srgb,var(--accent) 55%, var(--line));box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 13%, transparent)}
.ta-foot{position:absolute;right:10px;bottom:8px;display:flex;align-items:center;gap:7px;font-family:var(--mono);font-size:10.5px;color:var(--dim);pointer-events:none}
.deliver-row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.field{display:flex;align-items:center;gap:8px;padding:0 10px;border-radius:10px;background:var(--panel2);border:1px solid var(--line);transition:.16s}
.field:focus-within{border-color:color-mix(in srgb,var(--accent) 55%, var(--line))}
.field label{font-size:11.5px;color:var(--muted);white-space:nowrap}
.field select,.field input{flex:1;min-width:0;background:transparent;border:0;outline:none;color:var(--txt);
  font:inherit;font-size:12.5px;padding:8px 0;font-family:var(--mono)}
.field select option{background:var(--panel);color:var(--txt)}
.hint{font-size:12px;color:var(--muted);min-height:18px}
.hint.warn{color:var(--warn)} .hint.err{color:var(--err)} .hint.ok{color:var(--ok)}
.deliver-actions{display:grid;grid-template-columns:1fr 1fr auto;gap:10px;align-items:center}

/* 日志终端 */
.term{background:var(--panel2);border-radius:var(--r);border:1px solid var(--line);overflow:hidden;display:flex;flex-direction:column}
.term-hd{padding:10px 12px;background:color-mix(in srgb,var(--panel) 92%, transparent);border-bottom:1px solid var(--line);display:flex;flex-direction:column;gap:9px}
.term-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.dots{display:flex;gap:5px}
.dots i{width:9px;height:9px;border-radius:50%;display:block}
.dots i:nth-child(1){background:color-mix(in srgb,var(--err) 85%, transparent)}
.dots i:nth-child(2){background:color-mix(in srgb,var(--warn) 85%, transparent)}
.dots i:nth-child(3){background:color-mix(in srgb,var(--ok) 85%, transparent)}
.term-title{display:flex;align-items:center;gap:6px;font-size:12px;font-weight:700;color:var(--txt)}
.vr{width:1px;height:14px;background:var(--line2)}
.cnt-badge{font-family:var(--mono);font-size:10.5px;padding:1px 7px;border-radius:6px;background:var(--panel);border:1px solid var(--line2);color:var(--muted)}
.fpills{display:flex;gap:2px;padding:2.5px;border-radius:8px;background:var(--panel);border:1px solid var(--line)}
.fpill{border:0;background:transparent;color:var(--muted);font:inherit;font-family:var(--mono);font-size:10.5px;
  padding:2px 7px;border-radius:6px;cursor:pointer;transition:.15s}
.fpill:hover{color:var(--txt)}
.fpill.act{background:color-mix(in srgb,var(--accent) 20%, var(--panel));color:var(--accent2);font-weight:700}
.search{display:flex;align-items:center;gap:6px;padding:4px 8px;border-radius:8px;background:var(--panel);border:1px solid var(--line);transition:.15s}
.search:focus-within{border-color:color-mix(in srgb,var(--accent) 50%, var(--line))}
.search input{background:transparent;border:0;outline:none;color:var(--txt);font:inherit;font-family:var(--mono);font-size:11.5px;width:100%}
.search input::placeholder{color:var(--dim)}
select.mini{background:var(--panel);border:1px solid var(--line);color:var(--muted);border-radius:8px;
  font:inherit;font-family:var(--mono);font-size:11px;padding:4px 6px;outline:none;cursor:pointer}
select.mini option{background:var(--panel);color:var(--txt)}
.term-body{height:430px;overflow-y:auto;padding:10px 12px;font-family:var(--mono);font-size:11.5px;line-height:1.75;scrollbar-width:thin}
.term-body::-webkit-scrollbar{width:9px}
.term-body::-webkit-scrollbar-thumb{background:var(--line2);border-radius:9px;border:2px solid var(--panel2)}
.lg{display:flex;gap:7px;align-items:flex-start;padding:1px 0;border-radius:4px}
.lg:hover{background:color-mix(in srgb,var(--txt) 3%, transparent)}
.lg-t{color:var(--dim);flex:0 0 auto}
.lg-tag{flex:0 0 auto;padding:0 5px;border-radius:4px;font-size:10px;line-height:1.6;
  background:var(--panel);border:1px solid var(--line2);color:var(--muted)}
.lg-tag.web{color:var(--accent2);border-color:color-mix(in srgb,var(--accent) 34%, transparent);background:var(--accent-bg)}
.lg-tag.daemon{color:var(--info);border-color:color-mix(in srgb,var(--info) 34%, transparent);background:var(--info-bg)}
.lg-tag.app{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 34%, transparent);background:var(--ok-bg)}
.lg-tag.tray{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 34%, transparent);background:var(--warn-bg)}
.lg-m{color:var(--muted);word-break:break-word;flex:1 1 auto}
.lg-m.err{color:var(--err)} .lg-m.warn{color:var(--warn)}
.term-empty{padding:26px 12px;text-align:center;color:var(--dim);font-size:12px}
.term-ft{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:7px 12px;
  border-top:1px solid var(--line);background:color-mix(in srgb,var(--panel) 92%, transparent);
  font-family:var(--mono);font-size:10.5px;color:var(--dim);flex-wrap:wrap}
.term-ft .g{display:flex;align-items:center;gap:8px}
.live-dot{width:6px;height:6px;border-radius:50%;background:var(--ok);animation:pulse 2.2s infinite}

/* 扫描提示 */
.scan{display:none;padding:8px 14px 10px;border-bottom:1px solid var(--line);background:color-mix(in srgb,var(--warn) 5%, transparent)}
.scan.show{display:block}
.scan-top{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--warn);margin-bottom:6px}
.scan-top .t{margin-left:auto;font-family:var(--mono);font-size:11px;color:var(--muted)}
.scan .bar{height:4px}
.scan .sub{font-size:11px;color:var(--dim);margin-top:5px}

/* 页脚 */
footer{max-width:1440px;width:100%;margin:0 auto;padding:12px 20px 18px;border-top:1px solid var(--line);
  display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;font-size:11.5px;color:var(--dim)}
footer .g{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
footer .sep{color:var(--line2)}

/* Toast */
.toasts{position:fixed;right:18px;bottom:18px;z-index:90;display:flex;flex-direction:column;gap:8px;max-width:340px}

/* 首次配对提示：做成顶部条，不遮页面。原来用模态弹窗，切链路时会盖住设备卡片，
   用户看不到下面正在显示的“等待设备上线/固件不匹配”提示。 */
.pairbar{display:none;align-items:center;gap:10px;margin:10px 18px 0;padding:9px 12px;
  border:1px solid color-mix(in srgb,var(--accent) 34%, transparent);
  background:color-mix(in srgb,var(--accent) 10%, var(--panel));
  border-radius:10px;font-size:12px;line-height:1.45}
.pairbar.show{display:flex}
.pairbar .pb-t{font-weight:600;color:var(--txt);white-space:nowrap}
.pairbar .pb-addr{font-family:ui-monospace,Consolas,monospace;color:var(--accent);white-space:nowrap}
.pairbar .pb-h{color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pairbar .pb-actions{margin-left:auto;display:flex;gap:6px;flex:0 0 auto}
@media (max-width:900px){.pairbar .pb-h{display:none}}
body.modal-open{overflow:hidden}
.toast{display:flex;align-items:flex-start;gap:8px;padding:10px 12px;border-radius:11px;font-size:12.5px;
  background:color-mix(in srgb,var(--panel) 96%, transparent);border:1px solid var(--line2);color:var(--txt);
  box-shadow:0 12px 30px -14px rgba(0,0,0,.8);opacity:0;transform:translateY(8px);transition:.22s}
.toast.show{opacity:1;transform:none}
.toast.ok{border-color:color-mix(in srgb,var(--ok) 42%, transparent)} .toast.ok .ti{color:var(--ok)}
.toast.err{border-color:color-mix(in srgb,var(--err) 42%, transparent)} .toast.err .ti{color:var(--err)}
.toast.warn{border-color:color-mix(in srgb,var(--warn) 42%, transparent)} .toast.warn .ti{color:var(--warn)}
.toast .ti{color:var(--accent);flex:0 0 auto}

/* Modal（页内确认弹窗，替代浏览器原生 confirm/alert）*/
.modal{position:fixed;inset:0;z-index:80;display:none;align-items:center;justify-content:center;padding:20px;
  background:color-mix(in srgb,#000 62%, transparent);backdrop-filter:blur(3px)}
.modal.show{display:flex;animation:mFade .16s ease-out}
@keyframes mFade{from{opacity:0}to{opacity:1}}
.modal-card{width:min(430px,100%);max-height:84vh;overflow-y:auto;border-radius:16px;background:var(--panel);
  border:1px solid var(--line2);box-shadow:0 30px 70px -30px #000;padding:20px;display:flex;
  flex-direction:column;gap:12px;animation:mPop .18s cubic-bezier(.2,.85,.3,1)}
@keyframes mPop{from{opacity:0;transform:translateY(8px) scale(.99)}to{opacity:1;transform:none}}
.modal-ico{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;background:var(--accent-bg);
  border:1px solid color-mix(in srgb,var(--accent) 34%, transparent);color:var(--accent)}
.modal-ico.warn{background:var(--warn-bg);color:var(--warn);border-color:color-mix(in srgb,var(--warn) 34%, transparent)}
.modal-ico.err{background:var(--err-bg);color:var(--err);border-color:color-mix(in srgb,var(--err) 34%, transparent)}
.modal-ico.ok{background:var(--ok-bg);color:var(--ok);border-color:color-mix(in srgb,var(--ok) 34%, transparent)}
.modal-card h3{font-size:15px;color:var(--txt)}
.modal-card p{font-size:12.5px;color:var(--muted);line-height:1.65}
.modal-card p.mh{margin-top:-4px;font-size:12px;line-height:1.55}
.modal-body p,.modal-body li{text-wrap:pretty}
.modal-body ol,.modal-body ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px;
  font-size:12.5px;color:var(--muted);line-height:1.65}
.modal-body li::marker{color:var(--accent)}
.modal-body b,.modal-body strong{color:var(--txt);font-weight:600}
.modal-body p{margin:10px 0 0}
.modal-body code{font-family:var(--mono);font-size:11.5px;color:var(--accent);background:var(--accent-bg);
  border-radius:5px;padding:1px 5px}
.modal-addr{font-family:var(--mono);font-size:12px;padding:8px 10px;border-radius:9px;background:var(--panel2);
  border:1px solid var(--line);color:var(--accent2)}
.modal-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:4px}

/* 命令面板 */
.palette{position:fixed;inset:0;z-index:85;display:none;padding:12vh 16px 16px;justify-content:center;
  background:color-mix(in srgb,#000 55%, transparent);backdrop-filter:blur(3px)}
.palette.show{display:flex}
.palette-card{width:min(560px,100%);max-height:70vh;background:var(--panel);border:1px solid var(--line2);
  border-radius:14px;box-shadow:0 30px 70px -30px #000;display:flex;flex-direction:column;overflow:hidden}
.palette-in{display:flex;align-items:center;gap:9px;padding:12px 14px;border-bottom:1px solid var(--line)}
.palette-in input{flex:1;background:transparent;border:0;outline:none;color:var(--txt);font:inherit;font-size:14px}
.palette-in input::placeholder{color:var(--dim)}
.palette-list{overflow-y:auto;padding:6px}
.pitem{display:flex;align-items:center;gap:10px;padding:9px 11px;border-radius:9px;cursor:pointer;font-size:13px}
.pitem:hover,.pitem.act{background:color-mix(in srgb,var(--accent) 12%, transparent);color:var(--accent2)}
.pitem .hint-k{margin-left:auto;font-family:var(--mono);font-size:10.5px;color:var(--dim)}
.palette-ft{padding:8px 14px;border-top:1px solid var(--line);font-size:11px;color:var(--dim);display:flex;gap:12px;flex-wrap:wrap}

/* 响应式 */
@media (max-width:1180px){
  .metrics{grid-template-columns:repeat(2,minmax(0,1fr))}
  .workspace{grid-template-columns:minmax(0,1fr)}
  .telemetry{display:none}
}
@media (max-width:720px){
  .hd{padding:8px 12px;gap:10px}
  main{padding:12px}
  .metrics{grid-template-columns:minmax(0,1fr)}
  .deliver-row,.deliver-actions{grid-template-columns:1fr}
  .term-body{height:340px}
  .bmeta .hide-sm{display:none}
  /* 窄屏只保留「会话 / 状态 / 待办」，模型与积分靠点开桌面端看，避免表格横向滚动 */
  table th:nth-child(2),table td:nth-child(2),
  table th:nth-child(3),table td:nth-child(3){display:none}
  .sname{max-width:230px}
  .hd-right{gap:6px}
}
@media (prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
</style>
</head>
<body>
<!-- 内联图标精灵：全部本地绘制，不引图标字体 -->
<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <defs>
    <symbol id="i-cpu" viewBox="0 0 24 24"><rect x="5" y="5" width="14" height="14" rx="2"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/></symbol>
    <symbol id="i-globe" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/></symbol>
    <symbol id="i-pulse" viewBox="0 0 24 24"><path d="M3 12h4l2-7 4 14 2-7h6"/></symbol>
    <symbol id="i-batt" viewBox="0 0 24 24"><rect x="2" y="7" width="17" height="10" rx="2.5"/><path d="M22 11v2"/><rect x="5" y="10" width="8" height="4" rx="1" fill="currentColor" stroke="none"/></symbol>
    <symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
    <symbol id="i-bt" viewBox="0 0 24 24"><path d="m7 7 10 10-5 4V3l5 4L7 17"/></symbol>
    <symbol id="i-net" viewBox="0 0 24 24"><rect x="9" y="2" width="6" height="6" rx="1.5"/><rect x="2" y="16" width="6" height="6" rx="1.5"/><rect x="16" y="16" width="6" height="6" rx="1.5"/><path d="M12 8v4M5 16v-4h14v4"/></symbol>
    <symbol id="i-spk" viewBox="0 0 24 24"><path d="M11 5 6 9H3v6h3l5 4z"/><path d="M15 9a4 4 0 0 1 0 6M18 6a8 8 0 0 1 0 12"/></symbol>
    <symbol id="i-coin" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v10M9.5 9.5h4a1.8 1.8 0 0 1 0 3.6h-3a1.8 1.8 0 0 0 0 3.6h4"/></symbol>
    <symbol id="i-chat" viewBox="0 0 24 24"><path d="M21 12a8 8 0 0 1-8 8H7l-4 3V12a8 8 0 0 1 8-8h2a8 8 0 0 1 8 8z"/><path d="M9 11h6M9 15h4"/></symbol>
    <symbol id="i-send" viewBox="0 0 24 24"><path d="M21 3 3 10.5l6 2.5L21 3z"/><path d="M9 13v6l3-4 4-3"/><path d="M21 3 9 19"/></symbol>
    <symbol id="i-term" viewBox="0 0 24 24"><rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="m7 10 3 2.5L7 15M13 15h4"/></symbol>
    <symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-4.2-4.2"/></symbol>
    <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15V5a2 2 0 0 1 2-2h10"/></symbol>
    <symbol id="i-refresh" viewBox="0 0 24 24"><path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 21v-5h5"/></symbol>
    <symbol id="i-power" viewBox="0 0 24 24"><path d="M12 3v9"/><path d="M7 6a8 8 0 1 0 10 0"/></symbol>
    <symbol id="i-dl" viewBox="0 0 24 24"><path d="M12 3v11"/><path d="m7 10 5 5 5-5"/><path d="M4 20h16"/></symbol>
    <symbol id="i-check" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></symbol>
    <symbol id="i-alert" viewBox="0 0 24 24"><path d="M12 3 2.5 20h19z"/><path d="M12 9v5M12 17h.01"/></symbol>
    <symbol id="i-info" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></symbol>
    <symbol id="i-folder" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V18a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></symbol>
    <symbol id="i-cmd" viewBox="0 0 24 24"><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 9H7a2 2 0 1 1 2-2zM15 9h2a2 2 0 1 0-2-2zM9 15H7a2 2 0 1 0 2 2zM15 15h2a2 2 0 1 1-2 2z"/></symbol>
    <symbol id="i-palette" viewBox="0 0 24 24"><path d="M12 3a9 9 0 1 0 0 18h1.5a2 2 0 0 0 0-4H13a2 2 0 0 1 0-4h5a3 3 0 0 0 3-3c0-4-4-7-9-7z"/><circle cx="7.5" cy="10.5" r="1"/><circle cx="10" cy="6.8" r="1"/><circle cx="15" cy="7.5" r="1"/></symbol>
    <symbol id="i-wifi-off" viewBox="0 0 24 24"><path d="M2 8.8a15 15 0 0 1 6-3.4M14 5.2a15 15 0 0 1 8 3.6"/><path d="M5 12.4a11 11 0 0 1 4-2.2M15 10.2a11 11 0 0 1 4 2.2"/><path d="M8.5 16a6 6 0 0 1 7 0"/><path d="M12 19.5h.01"/><path d="m2 3 19 18"/></symbol>
    <symbol id="i-trash" viewBox="0 0 24 24"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></symbol>
    <symbol id="i-login" viewBox="0 0 24 24"><path d="M14 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><path d="M10 8l4 4-4 4"/><path d="M14 12H3"/></symbol>
  </defs>
</svg>

<header>
  <div class="hd">
   <div class="hd-top">
    <div class="brand">
      <div class="mark" onclick="openPalette()" title="打开命令面板 (Ctrl+K)">
        <svg class="i" style="width:19px;height:19px"><use href="#i-cpu"/></svg>
        <span class="dotlive" id="markDot"></span>
      </div>
      <div>
        <div class="btitle">
          <h1>WORKBUDDY</h1>
          <span class="tag-mini">CONSOLE</span>
        </div>
        <div class="bmeta">
          <span class="copyable" onclick="copyText(location.host || '127.0.0.1', '控制台地址已复制')">
            <svg class="i" style="width:12px;height:12px"><use href="#i-globe"/></svg>
            <span id="hostLine">127.0.0.1</span>
          </span>
          <span class="sep hide-sm">|</span>
          <span class="hide-sm">IPC <strong>__IPC_PORT__</strong></span>
        </div>
      </div>
    </div>

    <div class="telemetry">
      <div class="tm ok"><svg class="i" style="width:12px;height:12px"><use href="#i-pulse"/></svg>轮询 <strong id="pingVal">--</strong></div>
      <div class="tm ac"><svg class="i" style="width:12px;height:12px"><use href="#i-batt"/></svg>电量 <strong id="battTop">--</strong></div>
      <div class="tm iv"><svg class="i" style="width:12px;height:12px"><use href="#i-clock"/></svg>已连接 <strong id="uptimeVal">00:00:00</strong></div>
    </div>

    <div class="hd-right">
      <div class="badge off" id="badge"><span class="bd" id="dot"></span><span id="btext">服务未启动</span></div>
      <button class="btn stop" id="btnToggle" onclick="toggle()">
        <svg class="i" style="width:13px;height:13px"><use href="#i-power"/></svg>
        <span id="btnToggleText">停止服务</span>
      </button>
    </div>
   </div>

   <div class="hd-bot">
      <button class="btn ghost sm" onclick="openPalette()" title="命令面板 Ctrl+K">
        <svg class="i" style="width:13px;height:13px"><use href="#i-cmd"/></svg>
        <span>快捷指令</span>
        <kbd class="kbd">Ctrl K</kbd>
      </button>

      <div class="seg" id="themeSeg" role="group" aria-label="主题切换">
        <button data-theme="graphite" class="act" onclick="setTheme('graphite')" title="石墨深灰">石墨</button>
        <button data-theme="nord" onclick="setTheme('nord')" title="极地冰蓝">冰蓝</button>
        <button data-theme="warm" onclick="setTheme('warm')" title="暖砂低蓝光">暖砂</button>
        <button data-theme="sage" onclick="setTheme('sage')" title="松林护眼">松林</button>
        <button data-theme="light" onclick="setTheme('light')" title="素雅浅色">浅色</button>
      </div>

      <span class="grow"></span>

      <label class="sw" title="开机自启">
        <span class="lbl">开机自启</span>
        <input type="checkbox" id="autostart" onchange="toggleAutostart()">
        <span class="track"></span>
      </label>
      <!-- 设备作答靠 ACP 端口哨兵把答案递回去；当前 WorkBuddy 版本没有 ACP 通道，
           哨兵从未建立成功过，开关留着只会让人以为是自己配错了。-->
      <label class="sw" title="当前 WorkBuddy 版本不提供 ACP 通道，设备作答不可用" style="opacity:.45">
        <span class="lbl">设备作答</span>
        <input type="checkbox" id="devAnswer" onchange="toggleDeviceAnswer()" disabled>
        <span class="track"></span>
      </label>
      <label class="sw" title="暂停自动搜索/自动连接设备">
        <span class="lbl">暂停搜索</span>
        <input type="checkbox" id="searchPause" onchange="toggleSearchPause()">
        <span class="track"></span>
      </label>
      <span style="width:1px;height:18px;background:var(--line);margin:0 2px"></span>
      <div style="display:flex;gap:4px" title="切换接收端链路（会重启接收端，约 2~5 秒）">
        <button class="btn sm pri" id="btnLinkBle" onclick="setLinkMode('ble')">蓝牙</button>
        <button class="btn sm ghost" id="btnLinkWifi" onclick="setLinkMode('wifi')">WiFi</button>
      </div>
   </div>
  </div>
</header>

<!-- 首次配对提示：顶部条，不遮页面（原模态框会盖住设备卡片） -->
<div id="pairBar" class="pairbar" role="status" aria-live="polite">
  <svg class="i" style="width:15px;height:15px;color:var(--accent)"><use id="pairIconUse" href="#i-net"/></svg>
  <span class="pb-t">首次连接这台设备</span>
  <span class="pb-addr" id="fpAddr">未识别地址</span>
  <span class="pb-h" id="pairHint">控制台会在同一个 WiFi 下自动发现并连接设备，请确认设备已开机并完成配网（主页面长按 UP 可重新配网）。</span>
  <div class="pb-actions">
    <button class="btn sm ghost" onclick="dismissPairBar()">稍后再说</button>
    <button class="btn sm pri" onclick="confirmConnect()">立即连接</button>
  </div>
</div>

<main>
  <!-- 第一层：四张指标卡 -->
  <section class="metrics">
    <!-- 1 设备终端 -->
    <div class="card metric">
      <div class="metric-hd">
        <div class="ibox"><svg class="i"><use id="devIconUse" href="#i-bt"/></svg></div>
        <span class="t" id="devCardTitle">BLE 设备终端</span>
        <span class="r"><span class="chipst" id="conn"><span class="d"></span>--</span></span>
      </div>
      <div class="scan" id="scanBox">
        <div class="scan-top">
          <svg class="i" style="width:13px;height:13px"><use href="#i-wifi-off"/></svg>
          <span id="scanLabel">正在搜索设备…</span>
          <span class="t" id="scanTime"></span>
        </div>
        <div class="bar"><i id="scanBar"></i></div>
        <div class="sub" id="scanSub"></div>
      </div>
      <div class="kv"><span>电量</span><b id="batt">--%</b></div>
      <div class="kv"><span>设备地址</span><b id="addr">--</b></div>
      <div class="kv"><span id="scanRowLabel">扫描</span><b id="scanState">--</b></div>
      <div class="hint" id="linkHint" style="display:none;font-size:10.5px;line-height:1.5;margin-top:4px"></div>
      <div class="metric-ft">
        <span class="mono" style="color:var(--dim)">AI Passport · ESP32-C3</span>
        <span class="chipst" id="connFoot">--</span>
      </div>
    </div>

    <!-- 2 ACP 网关：当前 WorkBuddy 版本不提供 ACP 通道，卡片降级为说明
         （实测：发现一个端口，但直接发 ACP initialize 只回 HTTP/1.1 400 Bad Request）-->
    <div class="card metric">
      <div class="metric-hd">
        <div class="ibox"><svg class="i"><use href="#i-info"/></svg></div>
        <span class="t">ACP 网关</span>
        <span class="r"><span class="chipst er" id="gwState">未提供</span></span>
      </div>
      <div class="kv"><span>设备作答</span><b style="color:var(--muted)">不可用</b></div>
      <div class="hint" style="margin:6px 0 2px;font-size:11px;line-height:1.55">
        当前 WorkBuddy 版本没有 ACP 通道（端口存在但只回 HTTP 400）。
        语音已改走 WorkBuddy 自带识别，不再依赖它。
      </div>
      <div class="metric-ft">
        <span class="mono" id="secretState">密钥 ✗</span>
        <span class="mono" id="cliState">CLI ✗</span>
      </div>
    </div>

    <!-- 3 提示音 -->
    <div class="card metric">
      <div class="metric-hd">
        <div class="ibox ok"><svg class="i"><use href="#i-spk"/></svg></div>
        <span class="t">提示音音量</span>
        <span class="r">
          <button class="btn sm ghost" onclick="setQuickVolume(0)">静音</button>
          <button class="btn sm" onclick="saveBeepVol()">应用</button>
        </span>
      </div>
      <div class="kv"><span>增益</span><b><span id="beepVolVal">--</span>%</b></div>
      <input id="beepVol" type="range" min="0" max="100" value="100" oninput="onBeepVolInput()" aria-label="提示音音量">
      <div class="metric-ft">
        <button class="btn sm" id="btnBeepTest" onclick="testBeep()">
          <svg class="i" style="width:12px;height:12px"><use href="#i-spk"/></svg>试听
        </button>
        <span class="mono" style="font-size:10.5px">存本机 · 重连自动下发</span>
      </div>
    </div>

    <!-- 3.5 语音链路 -->
    <div class="card metric">
      <div class="metric-hd">
        <div class="ibox ok"><svg class="i"><use href="#i-chat"/></svg></div>
        <span class="t">语音链路</span>
        <span class="r"><span class="chipst" id="vmState">--</span></span>
      </div>
      <div class="kv"><span>当前</span><b id="vmNow">--</b></div>
      <div style="display:flex;gap:6px;margin:8px 0 2px">
        <button class="btn sm ghost" id="btnModeIme" onclick="setVoiceMode('ime')" style="flex:1">输入法听写</button>
        <button class="btn sm ghost" id="btnModeWb" onclick="setVoiceMode('workbuddy')" style="flex:1">WorkBuddy 自带</button>
      </div>
      <label class="sw" style="margin-top:4px" title="语音快捷键是按住不放，还是点一下开始再点一下结束">
        <span class="lbl">长按触发</span>
        <input type="checkbox" id="vmHold" onchange="setVoiceHold()">
        <span class="track"></span>
      </label>
      <div class="metric-ft">
        <span class="mono" id="vmHint" style="font-size:10.5px">--</span>
      </div>
    </div>

    <!-- 4 积分 -->
    <div class="card metric">
      <div class="metric-hd">
        <div class="ibox"><svg class="i"><use href="#i-coin"/></svg></div>
        <span class="t">WorkBuddy 积分</span>
        <span class="r"><span class="chipst" id="creditState">--</span></span>
      </div>
      <div class="kv" style="align-items:flex-end">
        <span>剩余 / 总额</span>
        <b style="font-size:15px;color:var(--txt)"><span id="remain">--</span> <span style="color:var(--dim)">/</span> <span id="total" style="color:var(--muted)">--</span></b>
      </div>
      <div class="bar" id="usageWrap"><i id="usagebar"></i></div>
      <div class="kv" style="font-size:11px"><span id="usedPct">已消耗 --</span><span id="creditHint" class="hint" style="min-height:0"></span></div>
      <div class="metric-ft">
        <span class="mono" style="font-size:10.5px">每 2s 刷新</span>
        <button class="btn sm" id="btnLogin" onclick="doLogin()" style="display:none">
          <svg class="i" style="width:12px;height:12px"><use href="#i-login"/></svg>
          <span id="btnLoginText">一键登录</span>
        </button>
      </div>
    </div>
  </section>

  <!-- 第二层：双栏工作区 -->
  <div class="workspace">
    <div class="col">
      <!-- 会话列表 -->
      <section class="card">
        <div class="card-hd">
          <div class="ibox"><svg class="i"><use href="#i-chat"/></svg></div>
          <h2>会话列表</h2>
          <span class="cnt-badge" id="sessBadge">共 0 项</span>
          <div class="spacer"></div>
          <div class="seg" id="sessSeg" role="group" aria-label="会话筛选">
            <button data-f="ALL" class="act" onclick="filterSessions('ALL')">全部</button>
            <button data-f="RUNNING" onclick="filterSessions('RUNNING')">运行中</button>
            <button data-f="COMPLETED" onclick="filterSessions('COMPLETED')">已完成</button>
          </div>
        </div>
        <div id="sessions"></div>
        <div class="term-ft">
          <div class="g">
            <span>会话 <strong class="mono" id="cnt" style="color:var(--txt)">0</strong></span>
            <span class="vr"></span>
            <span>待答 <strong class="mono" id="ansCount" style="color:var(--accent2)">0</strong></span>
          </div>
          <div class="g"><span>服务进程 <strong class="mono" id="workerSum" style="color:var(--accent2)">--</strong></span></div>
        </div>
      </section>

      <!-- 设备发消息 -->
      <section class="card">
        <div class="card-hd">
          <div class="ibox"><svg class="i"><use href="#i-send"/></svg></div>
          <h2>设备发消息 · 投递</h2>
          <span class="chipst" id="wbLiveBadge">检测中…</span>
          <div class="spacer"></div>
          <button class="btn ghost sm" onclick="refreshWbLive()">
            <svg class="i" style="width:12px;height:12px"><use href="#i-refresh"/></svg>刷新焦点
          </button>
        </div>
        <div class="deliver">
          <div class="tpl-row">
            <span style="font-size:11px;color:var(--muted)">预设：</span>
            <button class="tpl" onclick="fillQuickPrompt('检查当前仓库未提交的代码改动并生成总结报告')">代码改动审查</button>
            <button class="tpl" onclick="fillQuickPrompt('分析最近一次构建日志中的异常堆栈并给出修复建议')">排查异常堆栈</button>
            <button class="tpl" onclick="fillQuickPrompt('为当前改动补充单元测试并跑通')">补单元测试</button>
            <span style="margin-left:auto;font-size:11px;color:var(--dim)" class="mono" id="wbCliTip"></span>
          </div>
          <div class="ta-wrap">
            <textarea id="wbText" placeholder="要投递给 WorkBuddy 的话（设备语音录入后会自动填入，这里可手工试验）" aria-label="投递内容"></textarea>
            <div class="ta-foot"><span id="charCount">0 字</span><span>·</span><span>Ctrl + Enter 投递</span></div>
          </div>
          <div class="deliver-actions">
            <div class="field">
              <label for="wbTarget">投递到</label>
              <select id="wbTarget" aria-label="投递目标">
                <option value="reply">回复当前活会话</option>
                <option value="job">新建任务</option>
              </select>
            </div>
            <div class="field">
              <svg class="i" style="width:13px;height:13px;color:var(--dim)"><use href="#i-folder"/></svg>
              <input type="text" id="wbJobCwd" placeholder="新任务目录（留空用默认）" onchange="onWbCwdChange()" aria-label="新任务工作目录">
            </div>
            <button class="btn pri" id="btnWbSend" onclick="wbSend()">
              <svg class="i" style="width:13px;height:13px"><use href="#i-send"/></svg>
              <span id="btnWbSendText">投递</span>
            </button>
          </div>
          <div id="wbResult" class="hint"></div>
        </div>
      </section>
    </div>

    <div class="col">
      <!-- 日志终端 -->
      <section class="card">
        <div class="term-hd">
          <div class="term-row">
            <div class="dots"><i></i><i></i><i></i></div>
            <div class="vr"></div>
            <div class="term-title">
              <svg class="i" style="width:13px;height:13px;color:var(--accent)"><use href="#i-term"/></svg>
              运行日志
              <span class="cnt-badge" id="logCount">--</span>
            </div>
            <div style="margin-left:auto;display:flex;align-items:center;gap:6px">
              <label class="sw" style="padding:3px 8px" title="新日志到达时自动滚动到底部">
                <span class="lbl">自动滚动</span>
                <input type="checkbox" id="autoScroll" checked onchange="renderLog()">
                <span class="track"></span>
              </label>
              <button class="btn ico ghost" onclick="copyLog()" title="复制全部日志" aria-label="复制全部日志">
                <svg class="i" style="width:13px;height:13px"><use href="#i-copy"/></svg>
              </button>
              <button class="btn ico ghost" onclick="exportLog()" title="导出日志文件" aria-label="导出日志">
                <svg class="i" style="width:13px;height:13px"><use href="#i-dl"/></svg>
              </button>
            </div>
          </div>
          <div class="term-row">
            <div class="fpills" role="group" aria-label="日志分类筛选">
              <button class="fpill act" data-filter="ALL" onclick="setLogFilter('ALL')">ALL</button>
              <button class="fpill" data-filter="web" onclick="setLogFilter('web')">WEB</button>
              <button class="fpill" data-filter="daemon" onclick="setLogFilter('daemon')">DAEMON</button>
              <button class="fpill" data-filter="app" onclick="setLogFilter('app')">APP</button>
            </div>
            <select class="mini" id="logLevel" onchange="renderLog()" aria-label="日志级别筛选">
              <option value="ALL">全部级别</option>
              <option value="warn">警告以上</option>
              <option value="err">仅错误</option>
            </select>
            <span class="search" style="flex:1;min-width:110px">
              <svg class="i" style="width:12px;height:12px;color:var(--dim)"><use href="#i-search"/></svg>
              <input type="text" id="logSearch" oninput="onLogSearch(this.value)" placeholder="过滤关键词…" aria-label="搜索日志内容">
            </span>
          </div>
        </div>
        <div class="term-body" id="log" tabindex="0" role="log" aria-live="off" aria-label="运行日志"></div>
        <div class="term-ft">
          <div class="g"><span class="live-dot"></span><span>IPC 通道 127.0.0.1:__IPC_PORT__</span></div>
          <div class="g"><span id="logTotal">缓冲 0 行</span><span class="sep">|</span><span>UTF-8</span></div>
        </div>
      </section>
    </div>
  </div>
</main>

<footer>
  <div class="g">
    <svg class="i" style="width:12px;height:12px"><use href="#i-cpu"/></svg>
    <span>WorkBuddy 控制台 · AIWK 本地服务</span>
    <span class="sep">|</span>
    <span class="mono">本地 / 无外网依赖</span>
  </div>
  <div class="g"><span id="footState">等待服务启动</span></div>
</footer>

<div id="toasts" class="toasts" role="status" aria-live="polite"></div>

<!-- 页内确认弹窗（统一样式，避免浏览器原生 confirm） -->
<div id="modal" class="modal" aria-hidden="true">
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="modalTitle" aria-describedby="modalBody">
    <div class="modal-ico" id="modalIco"><svg class="i" style="width:18px;height:18px"><use href="#i-info"/></svg></div>
    <h3 id="modalTitle"></h3>
    <p class="mh" id="modalSub"></p>
    <div class="modal-body" id="modalBody"></div>
    <div class="modal-actions">
      <button class="btn ghost" id="modalCancel" type="button">取消</button>
      <button class="btn pri" id="modalOk" type="button">确定</button>
    </div>
  </div>
</div>

<!-- 命令面板 -->
<div id="palette" class="palette" role="dialog" aria-modal="true" aria-label="命令面板">
  <div class="palette-card">
    <div class="palette-in">
      <svg class="i" style="width:15px;height:15px;color:var(--accent)"><use href="#i-search"/></svg>
      <input id="paletteInput" type="text" placeholder="输入指令或关键词…" oninput="renderPalette(this.value)" autocomplete="off">
      <kbd class="kbd">ESC</kbd>
    </div>
    <div class="palette-list" id="paletteList"></div>
    <div class="palette-ft"><span>↑↓ 选择</span><span>Enter 执行</span><span>Ctrl K 开关面板</span></div>
  </div>
</div>
<script>
"use strict";
const $ = id => document.getElementById(id);
const $$ = sel => Array.from(document.querySelectorAll(sel));

// 日志增量判据：后端 /api/log 返回 {seq, lines}，seq 单调递增。
// 不能用 lines.length —— 环形缓冲(deque maxlen)写满后长度恒定不变，会永久冻结。
let lastLogSeq = -1;
let lastLogLines = [];
let daemonRunning = false;
let firstPairDismissed = false;
const SCAN_TIMEOUT_SEC = 20;
const RESCAN_INTERVAL_SEC = 25;

const ST_COLOR = {RUNNING:'#22d3ee', COMPLETED:'#34d399', IDLE:'#94a3b8',
                  ERROR:'#fb7185', NEED_APPROVAL:'#fbbf24', NEED_ANSWER:'#818cf8'};
const ST_LABEL = {RUNNING:'正在执行', COMPLETED:'已完成', IDLE:'空闲',
                  ERROR:'出错', NEED_APPROVAL:'待审批', NEED_ANSWER:'待回答'};
const TAG_CLASS = {web:'web', daemon:'daemon', app:'app', tray:'tray'};

let lastSessions = [];
let sessionFilter = 'ALL';
let connectedSince = 0;      // 本次「已连接」起始时刻（ms），断开清零
let pingMs = null;

function fmtCredit(v){ const x = Number(v||0); return x.toLocaleString('zh-CN',{maximumFractionDigits:2}); }
function esc(s){
  const m={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
  return String(s==null?'':s).replace(/[&<>"']/g, c=>m[c]||c);
}
function svg(id, size){
  const s = size || 15;
  return '<svg class="i" style="width:'+s+'px;height:'+s+'px"><use href="#'+id+'"/></svg>';
}

/* ---------------- 主题 ---------------- */
const THEMES = ['graphite','nord','warm','sage','light'];
function setTheme(name){
  if(THEMES.indexOf(name) < 0) name = 'graphite';
  document.documentElement.setAttribute('data-theme', name);
  try{ localStorage.setItem('aiwk-theme', name); }catch(e){}
  $$('#themeSeg button').forEach(b=>b.classList.toggle('act', b.getAttribute('data-theme') === name));
}
function initTheme(){
  let name = 'graphite';
  try{ name = localStorage.getItem('aiwk-theme') || 'graphite'; }catch(e){}
  setTheme(name);
}

/* ---------------- Toast ---------------- */
function toast(msg, type){
  const box = $('toasts');
  if(!box) return;
  while(box.children.length >= 3) box.removeChild(box.firstChild);
  const el = document.createElement('div');
  el.className = 'toast' + (type ? ' ' + type : '');
  const icon = type === 'ok' ? 'i-check' : (type === 'err' ? 'i-alert' : (type === 'warn' ? 'i-alert' : 'i-info'));
  el.innerHTML = '<span class="ti">' + svg(icon, 15) + '</span><span>' + esc(msg) + '</span>';
  box.appendChild(el);
  requestAnimationFrame(()=>el.classList.add('show'));
  setTimeout(()=>{
    el.classList.remove('show');
    setTimeout(()=>{ if(el.parentNode) el.parentNode.removeChild(el); }, 300);
  }, 3000);
}

/* ---------------- 页内弹窗 ----------------
   切换链路原本用 confirm()，弹出来的标题是「127.0.0.1:8080 显示」，跟深色页面
   完全两套观感。这里换成 Promise 化的单弹窗：
     if(!(await modalOpen({title:'…', body:'<ol>…</ol>', kind:'warn'}))) return;
   支持 Esc 取消、Enter 确认、点遮罩取消、Tab 在两键间循环。 */
let _modalResolve = null, _modalPrevFocus = null;
function modalOpen(opt){
  const o = Object.assign({title:'', sub:'', body:'', okText:'确定', cancelText:'取消',
    kind:'', icon:'i-info', cancel:true, danger:false, okIsDefault:true}, opt || {});
  return new Promise(resolve=>{
    const box = $('modal');
    if(!box){ resolve(window.confirm(o.title + (o.body ? '\n\n' + o.body.replace(/<[^>]+>/g, '') : ''))); return; }
    if(_modalResolve) { const r = _modalResolve; _modalResolve = null; r(false); }
    _modalResolve = resolve;
    _modalPrevFocus = document.activeElement;

    $('modalTitle').textContent = o.title;
    const sub = $('modalSub');
    sub.textContent = o.sub || '';
    sub.style.display = o.sub ? '' : 'none';
    $('modalIco').className = 'modal-ico' + (o.kind ? ' ' + o.kind : '');
    $('modalIco').innerHTML = svg(o.icon || 'i-info', 18);
    $('modalBody').innerHTML = o.body || '';
    $('modalBody').style.display = o.body ? '' : 'none';

    const ok = $('modalOk'), cc = $('modalCancel');
    ok.textContent = o.okText || '确定';
    ok.className = 'btn ' + (o.danger ? 'stop' : 'pri');
    cc.textContent = o.cancelText || '取消';
    cc.style.display = o.cancel ? '' : 'none';

    box.classList.add('show');
    box.setAttribute('aria-hidden', 'false');
    document.body.classList.add('modal-open');
    setTimeout(()=>{ try{ ok.focus(); }catch(e){} }, 40);
  });
}
function modalClose(v){
  const box = $('modal');
  if(!box || !box.classList.contains('show')) return;
  box.classList.remove('show');
  box.setAttribute('aria-hidden', 'true');
  document.body.classList.remove('modal-open');
  if(_modalPrevFocus && _modalPrevFocus.focus) { try{ _modalPrevFocus.focus(); }catch(e){} }
  _modalPrevFocus = null;
  const r = _modalResolve; _modalResolve = null;
  if(r) r(!!v);
}

/* ---------------- 剪贴板（局域网 http 下 clipboard API 不可用，需回退） ---------------- */
async function copyText(text, okMsg){
  try{
    if(navigator.clipboard && navigator.clipboard.writeText && window.isSecureContext){
      await navigator.clipboard.writeText(text);
    }else{
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
    }
    toast(okMsg || '已复制', 'ok');
  }catch(e){ toast('复制失败，请手动选中复制', 'err'); }
}

/* ---------------- 日志 ---------------- */
let logFilter = 'ALL';
let logQuery = '';

function parseLog(line){
  const s = String(line == null ? '' : line);
  let m = s.match(/^\[(\d{2}:\d{2}:\d{2})\]\s*\[([A-Za-z]+)\]\s*([\s\S]*)$/);
  if(m) return {time:m[1], tag:m[2].toLowerCase(), text:m[3]};
  m = s.match(/^\[(\d{2}:\d{2}:\d{2})\]\s*([\s\S]*)$/);
  if(m) return {time:m[1], tag:'', text:m[2]};
  return {time:'', tag:'', text:s};
}
function levelOf(text){
  if(/失败|错误|异常|超时|断开|error|failed|timeout|exception/i.test(text)) return 'err';
  if(/警告|重试|未找到|未配置|暂停|warn/i.test(text)) return 'warn';
  return '';
}

function renderLog(){
  const box = $('log');
  if(!box) return;
  const levelSel = $('logLevel') ? $('logLevel').value : 'ALL';
  const all = lastLogLines.map(parseLog);
  const items = all.filter(x=>{
    const okTag = (logFilter === 'ALL') || (x.tag === logFilter.toLowerCase());
    const okQ = !logQuery || x.text.toLowerCase().includes(logQuery) || x.tag.includes(logQuery);
    const lv = levelOf(x.text);
    const okLv = levelSel === 'ALL'
      || (levelSel === 'warn' && (lv === 'warn' || lv === 'err'))
      || (levelSel === 'err' && lv === 'err');
    return okTag && okQ && okLv;
  });
  if($('logCount')) $('logCount').textContent = items.length + ' 条';
  if($('logTotal')) $('logTotal').textContent = '缓冲 ' + all.length + ' 行 · 显示 ' + items.length;

  if(items.length === 0){
    box.innerHTML = '<div class="term-empty">'
      + (all.length === 0 ? '暂无日志输出' : '暂无符合筛选条件的日志')
      + '</div>';
    return;
  }
  box.innerHTML = items.map(x=>{
    const cls = levelOf(x.text);
    const tc = TAG_CLASS[x.tag] || '';
    const tagHtml = x.tag ? '<span class="lg-tag ' + tc + '">' + esc(x.tag) + '</span>' : '';
    return '<div class="lg">'
      + '<span class="lg-t">' + (x.time ? '[' + esc(x.time) + ']' : '') + '</span>'
      + tagHtml
      + '<span class="lg-m' + (cls ? ' ' + cls : '') + '">' + esc(x.text) + '</span>'
      + '</div>';
  }).join('');
  const auto = $('autoScroll');
  if(!auto || auto.checked) box.scrollTop = box.scrollHeight;
}

function setLogFilter(f){
  logFilter = f;
  $$('.fpill').forEach(b=>b.classList.toggle('act', b.getAttribute('data-filter') === f));
  renderLog();
}
function onLogSearch(v){ logQuery = String(v||'').trim().toLowerCase(); renderLog(); }

async function copyLog(){
  if(!lastLogLines.length){ toast('暂无日志可复制'); return; }
  await copyText(lastLogLines.join('\n'), '已复制 ' + lastLogLines.length + ' 行日志');
}

function exportLog(){
  if(!lastLogLines.length){ toast('暂无日志可导出', 'warn'); return; }
  const d = new Date();
  const pad = n => String(n).padStart(2,'0');
  const name = 'workbuddy-log-' + d.getFullYear() + pad(d.getMonth()+1) + pad(d.getDate())
             + '-' + pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds()) + '.txt';
  const blob = new Blob([lastLogLines.join('\n')], {type:'text/plain;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a); a.click();
  setTimeout(()=>{ URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  toast('已导出 ' + name, 'ok');
}

/* ---------------- 会话 ---------------- */
function filterSessions(f){
  sessionFilter = f;
  $$('#sessSeg button').forEach(b=>b.classList.toggle('act', b.getAttribute('data-f') === f));
  renderSessions(lastSessions);
}

function renderSessions(list){
  lastSessions = Array.isArray(list) ? list : [];
  const box = $('sessions');
  if(!box) return;
  const n = lastSessions.length;
  if($('sessBadge')) $('sessBadge').textContent = '共 ' + n + ' 项';
  if($('cnt')) $('cnt').textContent = n;
  if($('ansCount')) $('ansCount').textContent = lastSessions.filter(t=>t.msg).length;
  // daemon 给每条会话写的 worker 都是「当前发现的 worker 端口总数」（同一个值），
  // 相加会把 2 个端口 ×3 条会话算成 ×6，取最大值才是真实端口数。
  if($('workerSum')) $('workerSum').textContent = n
    ? '×' + lastSessions.reduce((s,t)=>Math.max(s, Number(t.worker)||0), 0)
    : '--';

  const shown = lastSessions.filter(t=> sessionFilter === 'ALL' || t.state === sessionFilter);

  if(n === 0){
    box.innerHTML = '<div class="empty-state">'
      + '<div class="ico2">' + svg('i-chat', 22) + '</div>'
      + '<h4>暂无活动会话</h4>'
      + '<p>当前没有正由 WorkBuddy 调度的任务。在桌面端发起任务后会在这里自动出现。</p>'
      + '</div>';
    return;
  }
  if(shown.length === 0){
    box.innerHTML = '<div class="empty-state"><h4>没有符合条件的会话</h4>'
      + '<p>换个筛选条件试试，或选「全部」。</p></div>';
    return;
  }

  let rows = '';
  shown.forEach((t,i)=>{
    // 颜色只从白名单取，其余字段一律转义 —— 它们来自转录文本，不可信。
    const c = ST_COLOR[t.state] || '#22d3ee';
    const label = ST_LABEL[t.state] || t.state || '--';
    const w = Number(t.worker) || 0;
    rows += '<tr>'
      + '<td><div class="idc">'
      +   '<span class="led" style="background:' + c + ';color:' + c + '"></span>'
      +   '<div><div class="sid">#' + String(i+1).padStart(2,'0') + '</div>'
      +   '<div class="sname" title="' + esc(t.name || 'task') + '">' + esc(t.name || 'task') + '</div></div>'
      + '</div></td>'
      + '<td><span class="chip">' + esc(t.model || '--') + '</span></td>'
      + '<td class="mono-cell">' + fmtCredit(t.credit) + '</td>'
      + '<td><span class="st' + (t.state === 'RUNNING' ? ' live' : '') + '" style="color:' + c
      +   ';background:' + c + '1f;border-color:' + c + '4d"><span class="d"></span>' + esc(label) + '</span></td>'
      + '<td class="mono-cell" style="color:' + (t.msg ? '#22d3ee' : 'var(--dim)') + '">'
      +   '<span title="' + (t.msg ? esc(t.msg) : '') + '">' + (t.msg ? '待答' : '—') + '</span></td>'
      + '</tr>';
  });
  box.innerHTML = '<div class="tw"><table><thead><tr>'
    + '<th>会话 / 任务</th><th>模型</th><th>积分</th><th>状态</th><th>待办</th>'
    + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
}

/* ---------------- 顶部状态 ---------------- */
function renderTopState(d){
  const on = !!d.running;
  const conn = on && d.connected === true;
  daemonRunning = on;

  const badge = $('badge');
  badge.className = 'badge ' + (on ? (conn ? 'on' : 'mid') : 'off');
  $('btext').textContent = on
    ? (conn ? '设备已连接' : '服务运行中 · 设备未连接')
    : '服务未启动';
  const md = $('markDot');
  if(md) md.classList.toggle('on', conn);

  const btn = $('btnToggle');
  btn.className = 'btn ' + (on ? 'stop' : 'start');
  $('btnToggleText').textContent = on ? '停止服务' : '启动服务';

  const cs = $('conn');
  cs.className = 'chipst ' + (conn ? 'ok' : 'er');
  cs.innerHTML = '<span class="d"></span>' + (conn ? '在线' : '离线');

  const cf = $('connFoot');
  if(cf){
    cf.className = 'chipst ' + (conn ? 'ok' : (on ? 'wn' : ''));
    cf.textContent = conn ? '链路正常' : (on ? '等待设备' : '服务未启动');
  }
  if($('footState')) $('footState').textContent = on
    ? (conn ? '设备已连接 · 运行中' : '服务运行中 · 设备未连接')
    : '等待服务启动';
  if($('liveTag')){
    $('liveTag').textContent = conn ? '链路正常' : (on ? '等待设备' : '未启动');
    $('liveTag').style.color = conn ? 'var(--ok)' : (on ? 'var(--warn)' : 'var(--dim)');
  }

  // 已连接时长：连接态开始计时，断开清零
  if(conn){
    if(!connectedSince) connectedSince = Date.now();
  }else{
    connectedSince = 0;
    if($('uptimeVal')) $('uptimeVal').textContent = '00:00:00';
  }
}

function tickUptime(){
  if(!connectedSince || !$('uptimeVal')) return;
  const s = Math.max(0, Math.floor((Date.now() - connectedSince)/1000));
  const pad = n => String(n).padStart(2,'0');
  $('uptimeVal').textContent = pad(Math.floor(s/3600)) + ':' + pad(Math.floor(s%3600/60)) + ':' + pad(s%60);
}

function renderScan(d){
  const box = $('scanBox');
  if(!box) return;
  const wifiMode = currentLinkMode === 'wifi';
  const scanning = d.scanning === true;
  const rescanRemain = Number(d.rescan_remaining) || 0;
  const scanTotal = Number(d.scan_total) || SCAN_TIMEOUT_SEC;
  const rescanTotal = Number(d.rescan_total) || RESCAN_INTERVAL_SEC;
  const paused = d.search_paused === true;
  const show = !!d.running && !d.connected && (scanning || rescanRemain > 0 || paused);
  box.classList.toggle('show', show);
  // 卡片里的「扫描」行始终反映真实状态，不必展开提示区才能看到
  if($('scanState')){
    $('scanState').textContent = d.connected ? '已连接'
      : (paused ? '已暂停' : (scanning ? '搜索中 ' + Math.round(Number(d.scan_elapsed)||0) + 's'
      : (rescanRemain > 0 ? '等待重试 ' + Math.ceil(rescanRemain) + 's' : '空闲')));
  }
  if(!show) return;
  const label = $('scanLabel'), timeEl = $('scanTime'), bar = $('scanBar'), sub = $('scanSub');
  if(paused){
    label.textContent = '已暂停自动连接';
    timeEl.textContent = '';
    bar.style.width = '0%';
    sub.textContent = '设备不会被自动连接；关闭顶部「暂停搜索」可恢复。';
  }else if(scanning){
    const el = Number(d.scan_elapsed) || 0;
    label.textContent = wifiMode ? '正在搜索同一 WiFi 下的设备…' : '正在搜索设备…';
    timeEl.textContent = Math.round(el) + 's';
    bar.style.width = Math.min(100, Math.round(el/scanTotal*100)) + '%';
    sub.textContent = wifiMode
      ? '请确认设备已配网并与电脑在同一个 WiFi（主页面长按 UP 可重新配网）。'
      : '请确认设备已开机并停留在主页面（积分 / 会话 / 运行页）。';
  }else if(rescanRemain > 0){
    const wait = Math.ceil(rescanRemain);
    label.textContent = '未找到设备，准备重试';
    timeEl.textContent = wait + 's';
    bar.style.width = Math.max(0, Math.min(100, Math.round(rescanRemain/rescanTotal*100))) + '%';
    sub.textContent = wifiMode
      ? '将自动重试；确认设备已配网、与电脑在同一 WiFi，且路由器未开 AP 隔离。'
      : '将自动重试；确认设备已开机、蓝牙可用。';
  }
}

// 弱网下一轮 2s 可能还没回来，重入会让早发出的旧响应覆盖新状态。
let statusBusy = false;
let logBusy = false;

async function refreshStatus(){
  if(statusBusy) return;
  statusBusy = true;
  const t0 = performance.now();
  try{
    const r = await fetch('/api/status');
    const d = await r.json();
    pingMs = Math.max(0, Math.round(performance.now() - t0));
    if($('pingVal')) $('pingVal').textContent = pingMs + 'ms';

    renderTopState(d);
    if($('addr')) $('addr').textContent = d.address || '--';
    if($('batt')) $('batt').textContent = (d.battery != null) ? d.battery + '%' : '--%';
    if($('battTop')) $('battTop').textContent = (d.battery != null) ? d.battery + '%' : '--';

    // ---- 积分 ----
    const c = d.credit;
    const hint = $('creditHint');
    if(c && c.total){
      $('remain').textContent = Math.round(c.remain).toLocaleString();
      $('total').textContent = Math.round(c.total).toLocaleString();
      const used = Math.max(0, c.total - c.remain);
      const pct = c.total > 0 ? Math.round(used/c.total*100) : 0;
      $('usagebar').style.width = Math.min(100, pct) + '%';
      if($('usageWrap')) $('usageWrap').className = 'bar' + (pct >= 80 ? ' er' : (pct >= 55 ? ' wn' : ''));
      if($('usedPct')) $('usedPct').textContent = '已消耗 ' + pct + '%';
      const cst = $('creditState');
      if(cst){
        const left = 100 - pct;
        cst.className = 'chipst ' + (left >= 50 ? 'ok' : (left >= 20 ? 'wn' : 'er'));
        cst.textContent = left >= 50 ? '储备充足' : (left >= 20 ? '注意余额' : '余额偏低');
      }
      if(hint){ hint.className = 'hint'; hint.textContent = ''; }
    }else{
      $('remain').textContent='--'; $('total').textContent='--'; $('usagebar').style.width='0%';
      if($('usageWrap')) $('usageWrap').className = 'bar';
      if($('usedPct')) $('usedPct').textContent = '已消耗 --';
      if($('creditState')){ $('creditState').className = 'chipst'; $('creditState').textContent = '未同步'; }
      if(hint){
        if(d.login_state === 'running' && d.login_msg){
          hint.textContent = d.login_msg; hint.className = 'hint warn';
        }else if(d.login_state === 'error' && d.login_msg){
          hint.textContent = d.login_msg; hint.className = 'hint err';
        }else{
          hint.textContent = d.credit_reason || '';
          hint.className = 'hint' + (d.credit_reason ? ' warn' : '');
        }
      }
    }
    updateLoginBtn(d);

    // ---- 开关与音量 ----
    $('autostart').checked = !!d.autostart;
    $('devAnswer').checked = d.device_answer !== false;
    renderLinkMode(d.link_mode || 'ble');
    updateLinkHint(d);
    renderVoiceMode(d.voice_mode || 'ime', !!d.voice_wb_hold);
    $('searchPause').checked = !!d.search_paused;
    // 滑块：拖动/保存后 2.5s 内不用轮询值回写，否则拖到一半会被打回原值。
    if(Date.now() - beepVolHold > 2500){
      const bv = (d.beep_vol == null) ? 100 : d.beep_vol;
      $('beepVol').value = bv;
      $('beepVolVal').textContent = bv;
    }
    $('btnBeepTest').disabled = !d.connected;

    renderSessions(d.sessions);
    renderScan(d);

    // 首次连接引导：服务在跑、设备没连、且这台设备没记录过 → 顶部提示条一次
    if(d.connected){
      hidePairBar();
    }else if(!firstPairDismissed && d.running && d.first_pair === true){
      showPairBar(d.address);
    }
  }catch(e){
    if($('pingVal')) $('pingVal').textContent = '超时';
  }finally{
    statusBusy = false;
  }
}

async function refreshLog(){
  if(logBusy) return;
  logBusy = true;
  try{
    const r = await fetch('/api/log');
    const d = await r.json();
    if(d.seq === lastLogSeq) return;     // 环形缓冲满载后长度恒定，只能按 seq 判增量
    lastLogSeq = d.seq;
    lastLogLines = Array.isArray(d.lines) ? d.lines : [];
    renderLog();
  }catch(e){}finally{
    logBusy = false;
  }
}

/* ---------------- 服务控制 ---------------- */
function doStartStop(running){
  const btn = $('btnToggle');
  btn.disabled = true;
  fetch('/api/' + (running ? 'stop' : 'start'), {method:'POST'})
    .then(r=>r.json()).catch(()=>{})
    .finally(()=>{ btn.disabled = false; setTimeout(refreshStatus, 300); });
}

async function toggle(){
  const running = daemonRunning;      // 用状态变量，不用按钮文案反推
  if(!running){
    try{
      const d = await (await fetch('/api/status')).json();
      if(!firstPairDismissed && d.first_pair === true){
        showPairBar(d.address);
        return;
      }
    }catch(e){}
  }
  doStartStop(running);
}

function showPairBar(addr){
  const el = $('pairBar');
  if(!el) return;
  $('fpAddr').textContent = addr || '未识别地址';
  el.classList.add('show');
}
function hidePairBar(){ const el = $('pairBar'); if(el) el.classList.remove('show'); }
function dismissPairBar(){ firstPairDismissed = true; hidePairBar(); }

async function confirmConnect(){
  firstPairDismissed = true;
  hidePairBar();
  try{
    const d = await (await fetch('/api/status')).json();
    if(d.running){ return; }           // 默认自动启动时服务已在跑，不重复 start
  }catch(e){}
  doStartStop(false);
}

async function toggleAutostart(){
  const on = $('autostart').checked;
  try{
    await fetch('/api/autostart', {method:'POST', body:JSON.stringify({on:on})});
    toast(on ? '已开启开机自启' : '已关闭开机自启', 'ok');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
}

function updateLoginBtn(d){
  const btn = $('btnLogin');
  if(!btn) return;
  const txt = $('btnLoginText');
  const needLogin = !(d.credit && d.credit.total);
  if(d.login_state === 'running'){
    btn.style.display = ''; btn.disabled = true;
    if(txt) txt.textContent = '登录中…请在浏览器完成授权';
  }else if(needLogin){
    btn.style.display = ''; btn.disabled = false;
    if(txt) txt.textContent = d.login_state === 'done' ? '重新登录' : '一键登录';
  }else{
    btn.style.display = 'none';
  }
}

async function doLogin(){
  const btn = $('btnLogin');
  btn.disabled = true;
  const txt = $('btnLoginText'); if(txt) txt.textContent = '登录中…';
  try{
    const r = await fetch('/api/login', {method:'POST'});
    const d = await r.json();
    if(d.ok === false) toast('登录已在进行中，请先完成浏览器授权', 'warn');
  }catch(e){
    toast('无法发起登录，请稍后重试', 'err');
  }
}

// ---- 设备链路：蓝牙 / WiFi ----
let currentLinkMode = 'ble';

function renderLinkMode(mode){
  currentLinkMode = (mode === 'wifi') ? 'wifi' : 'ble';
  const wifi = currentLinkMode === 'wifi';
  if($('devCardTitle')) $('devCardTitle').textContent = wifi ? 'WiFi 设备终端' : 'BLE 设备终端';
  const use = document.getElementById('devIconUse');
  if(use) use.setAttribute('href', wifi ? '#i-net' : '#i-bt');
  // 蓝牙下这一行是“扫描进度”，WiFi 下是局域网发现进度
  if($('scanRowLabel')) $('scanRowLabel').textContent = wifi ? '发现' : '扫描';
  // 首次连接提示条按链路给出对应指引（WiFi 没有 WorkBuddy 页面，也不依赖蓝牙）
  const pi = document.getElementById('pairIconUse');
  if(pi) pi.setAttribute('href', wifi ? '#i-net' : '#i-bt');
  if($('pairHint')) $('pairHint').textContent = wifi
    ? '控制台会在同一个 WiFi 下自动发现并连接设备，请确认设备已开机并完成配网（主页面长按 UP 可重新配网）。'
    : '控制台会在后台扫描并连接，请确认设备已开机并停留在主页面（积分 / 会话 / 运行页）。';
  const b = $('btnLinkBle'), w = $('btnLinkWifi');
  if(b) b.className = 'btn sm' + (wifi ? ' ghost' : ' pri');
  if(w) w.className = 'btn sm' + (wifi ? ' pri' : ' ghost');
}

// 切换后的等待窗口：期间卡片下方显示「正在重启接收端」，超时则提示固件可能不匹配
let linkSwitchAt = 0;
let linkSwitchMode = '';

function linkHintShow(text, kind){
  const h = $('linkHint');
  if(!h) return;
  if(!text){ h.style.display = 'none'; h.textContent = ''; return; }
  h.style.display = '';
  h.className = 'hint' + (kind ? ' ' + kind : '');
  h.textContent = text;
}

// 提示要能从服务端状态推出来，不能只依赖“刚点过按钮”那个瞬间：
// 页面刷新一次 linkSwitchAt 就没了，而用户恰恰是刷新后才来查原因的。
let discSince = 0;   // 从什么时候开始一直连不上

function updateLinkHint(d){
  const name = (currentLinkMode === 'wifi') ? 'WiFi' : '蓝牙';
  if(d.connected){
    discSince = 0; linkSwitchAt = 0; linkHintShow('', ''); return;
  }
  if(!d.running){ discSince = 0; linkHintShow('', ''); return; }
  if(!discSince) discSince = Date.now();
  const since = Date.now() - discSince;

  // 刚切过链路：先把“重启中 → 等待上线”的进度说清楚（最多 35 秒）
  if(linkSwitchAt && (Date.now() - linkSwitchAt) < 35000){
    const t = Date.now() - linkSwitchAt;
    if(t < 8000) linkHintShow('正在重启接收端并切换到' + name + '链路…', 'warn');
    else linkHintShow('接收端已重启，正在等待设备上线（' + Math.round(t/1000) + 's）…', 'warn');
    return;
  }

  // 不管是不是刚切的，只要长时间连不上就按链路给出排查指引（发布包用户没有 ai-passport 目录）
  const wifiMode = (currentLinkMode === 'wifi');
  if(since > 20000){
    if(wifiMode){
      linkHintShow('设备一直没上线：确认设备已开机、已配网，并且和电脑在同一个 WiFi（主页面长按 UP 可重新配网）；电脑开着 VPN/代理或路由器开了 AP 隔离也会连不上。', 'err');
    }else{
      linkHintShow('设备一直没上线：先确认它已上电，再确认烧的是「蓝牙版」固件——两套固件不能混用；可切回 WiFi 链路，或按使用说明重新烧录蓝牙版固件。', 'err');
    }
  }else if(since > 3000){
    linkHintShow(wifiMode ? '正在局域网内寻找设备…' : '正在等待设备上线…', 'warn');
  }else{
    linkHintShow('', '');
  }
}

async function setLinkMode(mode){
  if(mode === currentLinkMode) return;
  const name = (mode === 'wifi') ? 'WiFi' : '蓝牙';
  const fw = (mode === 'wifi') ? 'WiFi 版' : '蓝牙版';
  const ok = await modalOpen({
    title: '切到' + name + '链路？',
    sub: '接收端会重启一次，设备短暂离线后自动重连',
    kind: 'warn', icon: mode === 'wifi' ? 'i-net' : 'i-bt',
    body: '<ol>' +
            '<li>接收端重启约 <b>2~5 秒</b>，设备会短暂离线后自动重连；</li>' +
            '<li>设备必须已烧录 <b>「' + fw + '」固件</b>，否则会一直显示搜索中；</li>' +
            '<li>' + (mode === 'wifi'
              ? 'WiFi 链路还需要设备已配网，并且与电脑在同一个局域网（设备主页面长按 UP 可进入配网）。'
              : '蓝牙链路请确认电脑蓝牙可用，且设备没有被其他电脑或程序占用。') + '</li>' +
          '</ol>' +
          '<p>两套固件的烧录与配网步骤见随包的使用说明；若长时间连不上，请先核对固件版本与链路是否匹配。</p>',
    okText: '切换', cancelText: '先不切'
  });
  if(!ok) return;

  // 切换期间把按钮置灰，避免连点；同时卡片里给出可见的进度提示。
  const b = $('btnLinkBle'), w = $('btnLinkWifi');
  if(b) b.disabled = true;
  if(w) w.disabled = true;
  linkSwitchAt = Date.now();
  linkSwitchMode = mode;
  linkHintShow('正在重启接收端并切换到' + name + '链路…', 'warn');

  try{
    const r = await fetch('/api/link-mode', {method:'POST', body: JSON.stringify({mode: mode})});
    const d = await r.json();
    if(!d.ok){
      linkSwitchAt = 0;
      linkHintShow('', '');
      toast(d.err || '切换失败', 'err');
      return;
    }
    renderLinkMode(d.mode);
    toast('已切到' + name + '链路' + (d.restarted ? '，正在重启接收端…' : ''), 'ok');
  }catch(e){
    linkSwitchAt = 0;
    linkHintShow('切换失败：' + e, 'err');
    toast('切换失败，请稍后重试', 'err');
  }finally{
    if(b) b.disabled = false;
    if(w) w.disabled = false;
  }
}

// ---- 语音链路：输入法听写 / WorkBuddy 自带语音 ----
let currentVoiceMode = 'ime';
let vmHoldGuard = 0;   // 刚改过长按开关的 2.5 秒内不回显，否则轮询会把刚点的一下抹掉

function renderVoiceMode(mode, hold){
  currentVoiceMode = mode || 'ime';
  const wb = (mode === 'workbuddy');
  if(Date.now() - vmHoldGuard > 2500 && $('vmHold')) $('vmHold').checked = !!hold;
  const now = $('vmNow'), st = $('vmState');
  if(now) now.textContent = wb ? 'WorkBuddy 自带语音' : '输入法听写';
  if(st){
    st.className = 'chipst ' + (wb ? 'ok' : '');
    st.textContent = wb ? '自带语音' : '输入法';
  }
  const bi = $('btnModeIme'), bw = $('btnModeWb');
  // 选中态用主按钮（渐变填充），未选态用 ghost，一眼能看出当前走哪条链路。
  if(bi) bi.className = 'btn sm' + (wb ? ' ghost' : ' pri');
  if(bw) bw.className = 'btn sm' + (wb ? ' pri' : ' ghost');
  const h = $('vmHint');
  if(h){
    h.textContent = wb
      ? (hold ? '长按 Alt 触发 · 需默认麦克风 = CABLE Output' : '点按 Alt 切换 · 需默认麦克风 = CABLE Output')
      : 'Ctrl+Win 按住说话 · 取字后投递到会话';
  }
}

async function setVoiceHold(){
  if(!$('vmHold')) return;
  const hold = $('vmHold').checked;
  vmHoldGuard = Date.now();
  try{
    const r = await fetch('/api/voice-mode', {method:'POST', body: JSON.stringify({mode: currentVoiceMode, hold: hold})});
    const d = await r.json();
    if(!d.ok){ toast(d.err || '设置失败', 'err'); return; }
    renderVoiceMode(d.mode, !!d.hold);
    toast(hold ? '已改为长按触发' : '已改为点按切换', 'ok');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
}

async function setVoiceMode(mode){
  try{
    const r = await fetch('/api/voice-mode', {method:'POST', body: JSON.stringify({mode: mode})});
    const d = await r.json();
    if(!d.ok){ toast(d.err || '切换失败', 'err'); return; }
    renderVoiceMode(d.mode, !!d.hold);
    toast(d.mode === 'workbuddy' ? '已切到 WorkBuddy 自带语音' : '已切到输入法听写', 'ok');
  }catch(e){ toast('切换失败，请稍后重试', 'err'); }
}

async function toggleDeviceAnswer(){
  const on = $('devAnswer').checked;
  try{
    await fetch('/api/device-answer', {method:'POST', body:JSON.stringify({on:on})});
    toast(on ? '已允许设备端作答' : '已关闭设备端作答', 'ok');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
}

/* ---------------- 提示音 ---------------- */
let beepVolHold = 0;

function onBeepVolInput(){
  beepVolHold = Date.now();
  $('beepVolVal').textContent = $('beepVol').value;
}

function setQuickVolume(v){
  $('beepVol').value = v;
  beepVolHold = Date.now();
  $('beepVolVal').textContent = v;
  saveBeepVol();
}

async function saveBeepVol(){
  const vol = parseInt($('beepVol').value, 10) || 0;
  beepVolHold = Date.now();
  $('beepVolVal').textContent = vol;
  try{
    const r = await fetch('/api/beep-volume', {method:'POST', body:JSON.stringify({vol:vol})});
    const d = await r.json();
    if(!d.ok) toast('设备未连接，音量已保存，连上后自动生效', 'warn');
    else toast(vol === 0 ? '提示音已静音' : '提示音音量 ' + d.vol, 'ok');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
}

async function testBeep(){
  if((parseInt($('beepVol').value, 10) || 0) === 0){
    toast('当前音量为 0（静音），试听不会出声', 'warn'); return;
  }
  try{
    const r = await fetch('/api/test-beep', {method:'POST'});
    const d = await r.json();
    toast(d.ok ? '已发送试听，请留意设备' : '设备未连接，无法试听', d.ok ? 'ok' : 'err');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
}

async function toggleSearchPause(){
  const on = $('searchPause').checked;
  try{
    await fetch('/api/search-pause', {method:'POST', body:JSON.stringify({on:on})});
    toast(on ? '已暂停自动连接' : '已恢复自动连接', 'ok');
  }catch(e){ toast('设置失败，请稍后重试', 'err'); }
  setTimeout(refreshStatus, 300);
}

/* ---------------- 投递 ---------------- */
let wbLive = [];

function wbLiveText(){
  if(!wbLive.length) return '网关在线 · 无活会话';
  const s = wbLive[0];
  return '活会话 ' + String(s.sessionId||'').slice(0,8) + ' · 端口 ' + s.port;
}

function renderPorts(gw, liveCount){
  // ACP 卡片已降级为说明（当前 WorkBuddy 版本没有 ACP 通道），
  // 端口列表和活会话数不再展示；元素不在时这里不能报错。
  const box = $('portList');
  if(!box) return;
  if($('liveCount')) $('liveCount').textContent = (typeof liveCount === 'number') ? (liveCount + ' 个') : '--';
  const ports = (gw && gw.ports) || [];
  if(!ports.length){
    box.innerHTML = '<div class="port empty">未发现 WorkBuddy 端口</div>';
  }else{
    const shown = ports.slice(0, 4);
    const online = !!(gw && gw.online);
    let html = shown.map(p=>'<div class="port"><span class="p">:' + esc(p) + '</span>'
      + '<span class="s' + (online ? '' : ' off') + '" title="' + (online ? '监听中' : '网关未运行') + '"></span></div>').join('');
    if(ports.length > shown.length){
      html += '<div class="port empty">另有 ' + (ports.length - shown.length) + ' 个端口未列出</div>';
    }
    box.innerHTML = html;
  }
  const st = $('gwState');
  if(st){
    const online = !!(gw && gw.online);
    st.className = 'chipst ' + (online ? 'ok' : 'er');
    st.textContent = online ? '网关在线' : '网关未运行';
  }
  if($('secretState')) $('secretState').textContent = (gw && gw.secret) ? '密钥 ✓' : '密钥 ✗';
  if($('cliState')) $('cliState').textContent = (gw && gw.cli) ? 'CLI ✓' : 'CLI ✗';
}

async function refreshWbLive(){
  try{
    const d = await (await fetch('/api/wb-live')).json();
    wbLive = d.sessions || [];
    const gw = d.gateway || {};
    renderPorts(gw, wbLive.length);

    const el = $('wbLiveBadge');
    if(!gw.online){
      el.className = 'chipst er';
      el.textContent = '网关未运行' + (gw.count ? '（' + gw.count + ' 个端口无密钥）' : '') + ' · 投不出去';
    }else if(wbLive.length){
      el.className = 'chipst ok';
      el.textContent = wbLiveText();
    }else{
      el.className = 'chipst wn';
      el.textContent = '网关在线 · 无活会话';
    }
    const cwd = $('wbJobCwd');
    if(cwd && !cwd.value){
      let local = '';
      try{ local = localStorage.getItem('aiwk-job-cwd') || ''; }catch(e){}
      const v = local || (d.job && d.job.cwd) || '';
      if(v) cwd.value = v;
    }
    if($('wbCliTip')) $('wbCliTip').textContent = !d.cli ? '未找到 WorkBuddy CLI'
      : (gw.online ? '网关在线' : 'CLI 兜底需登录');
    // 手工投递也走 ACP：网关不通时直接置灰，否则用户点下去只会等到一句
    // 「未取到 WorkBuddy 网关密钥」，还以为是自己的问题。
    const sendBtn = $('btnWbSend');
    if(sendBtn){
      const usable = !!gw.online;
      sendBtn.disabled = !usable;
      // 光靠 :disabled 的 opacity 仍是一块亮青色，看着像能点；
      // 不可用时直接拿掉 pri 配色，退回普通描边按钮。
      sendBtn.className = usable ? 'btn pri' : 'btn';
      sendBtn.title = usable ? '' : '当前 WorkBuddy 版本没有 ACP 通道，手工投递不可用；发消息请用「语音链路」的 WorkBuddy 自带识别';
      if($('btnWbSendText')) $('btnWbSendText').textContent = usable ? '投递' : '不可用';
    }
  }catch(e){}
}

function wbShow(res){
  const el = $('wbResult');
  el.className = 'hint' + (res.ok ? ' ok' : ' err');
  const bits = [res.kind === 'job' ? '新建任务' : '回复活会话', res.ok ? '成功' : '失败'];
  if(res.ok){
    if(res.sessionId) bits.push('会话 ' + String(res.sessionId).slice(0,8));
    if(res.jobId) bits.push('任务 ' + res.jobId);
    if(res.port) bits.push('端口 ' + res.port);
  }else{
    bits.push(res.err || '未知错误');
  }
  el.textContent = bits.join(' · ');
}

// 目录只在本地记住，不单独发请求：/api/wb-deliver 的 target=job 分支会先存目录再派发，
// 为了「存目录」去打一次会把占位文字真的当任务提交（review 修复）。
// 真正投递时 cwd 随 body 一起走，后端 target=job 时顺带把它记进配置。
function onWbCwdChange(){
  const v = $('wbJobCwd').value.trim();
  try{
    if(v) localStorage.setItem('aiwk-job-cwd', v);
    else localStorage.removeItem('aiwk-job-cwd');
    toast(v ? '新任务目录已记住，下次投递生效' : '已改为使用后端默认目录', 'ok');
  }catch(e){}
}

async function wbSend(){
  const text = $('wbText').value.trim();
  if(!text){ toast('先输入要投递的内容', 'err'); return; }
  const btn = $('btnWbSend');
  btn.disabled = true; $('btnWbSendText').textContent = '投递中…';
  try{
    const r = await fetch('/api/wb-deliver', {method:'POST', body:JSON.stringify({
      text:text, target:$('wbTarget').value, cwd:$('wbJobCwd').value.trim()})});
    const d = await r.json();
    wbShow(d);
    toast(d.ok ? '投递成功' : ('投递失败：' + (d.err || '')), d.ok ? 'ok' : 'err');
    refreshWbLive();
  }catch(e){
    wbShow({ok:false, err:'请求失败，请确认控制台服务在运行'});
    toast('投递失败', 'err');
  }finally{
    btn.disabled = false; $('btnWbSendText').textContent = '投递';
  }
}

function fillQuickPrompt(text){
  $('wbText').value = text;
  updateCharCount();
  $('wbText').focus();
}

function updateCharCount(){
  const n = ($('wbText').value || '').length;
  if($('charCount')) $('charCount').textContent = n + ' 字';
}

/* ---------------- 命令面板 ---------------- */
let paletteItems = [];
let paletteActive = 0;

function consoleCommands(){
  return [
    {title: daemonRunning ? '停止服务' : '启动服务', tag:'服务', run: ()=>toggle()},
    {title:'一键登录 WorkBuddy', tag:'账号', run: ()=>doLogin()},
    {title:'刷新活会话与端口', tag:'设备', run: ()=>refreshWbLive()},
    {title:'立即刷新状态', tag:'数据', run: ()=>{ refreshStatus(); refreshLog(); }},
    {title:( $('autostart').checked ? '关闭' : '开启') + '开机自启', tag:'设备', run: ()=>{ $('autostart').checked = !$('autostart').checked; toggleAutostart(); }},
    {title:'提示音静音', tag:'设备', run: ()=>setQuickVolume(0)},
    {title:'试听提示音', tag:'设备', run: ()=>testBeep()},
    {title:'跳到日志搜索', tag:'日志', run: ()=>{ closePalette(); $('logSearch').focus(); }},
    {title:'复制全部日志', tag:'日志', run: ()=>copyLog()},
    {title:'导出日志文件', tag:'日志', run: ()=>exportLog()},
    {title:'重置日志筛选', tag:'日志', run: ()=>{ setLogFilter('ALL'); $('logSearch').value=''; onLogSearch(''); $('logLevel').value='ALL'; renderLog(); }},
    {title:'主题：石墨深灰', tag:'外观', run: ()=>setTheme('graphite')},
    {title:'主题：极地冰蓝', tag:'外观', run: ()=>setTheme('nord')},
    {title:'主题：暖砂低蓝光', tag:'外观', run: ()=>setTheme('warm')},
    {title:'主题：松林护眼', tag:'外观', run: ()=>setTheme('sage')},
    {title:'主题：素雅浅色', tag:'外观', run: ()=>setTheme('light')}
  ];
}

function openPalette(){
  $('palette').classList.add('show');
  const inp = $('paletteInput');
  inp.value = ''; paletteActive = 0;
  renderPalette('');
  setTimeout(()=>inp.focus(), 10);
}
function closePalette(){ $('palette').classList.remove('show'); }

function renderPalette(q){
  const kw = String(q||'').trim().toLowerCase();
  paletteItems = consoleCommands().filter(c=>
    !kw || c.title.toLowerCase().includes(kw) || c.tag.toLowerCase().includes(kw));
  if(paletteActive >= paletteItems.length) paletteActive = 0;
  const box = $('paletteList');
  if(!paletteItems.length){
    box.innerHTML = '<div class="term-empty">没有匹配的指令</div>';
    return;
  }
  box.innerHTML = paletteItems.map((c,i)=>
    '<div class="pitem' + (i === paletteActive ? ' act' : '') + '" onclick="runPalette(' + i + ')"'
    + ' onmouseenter="paletteActive=' + i + '">'
    + '<span style="font-size:10px;color:var(--dim);font-family:var(--mono);width:34px">' + esc(c.tag) + '</span>'
    + '<span>' + esc(c.title) + '</span>'
    + '<span class="hint-k">Enter</span></div>').join('');
}

function runPalette(i){
  const c = paletteItems[i];
  closePalette();
  if(c) setTimeout(()=>c.run(), 30);
}

/* ---------------- 快捷键 ---------------- */
document.addEventListener('keydown', e=>{
  // 弹窗打开时吃掉所有快捷键，只管确认/取消/焦点循环
  if($('modal').classList.contains('show')){
    if(e.key === 'Escape'){ e.preventDefault(); modalClose(false); return; }
    if(e.key === 'Tab'){
      const b1 = $('modalCancel'), b2 = $('modalOk');
      const list = (b1.style.display === 'none') ? [b2] : [b1, b2];
      e.preventDefault();
      const i = list.indexOf(document.activeElement);
      const next = list[(i + (e.shiftKey ? list.length - 1 : 1)) % list.length];
      if(next) next.focus();
      return;
    }
    if(e.key === 'Enter' && !e.isComposing){
      const onBtn = document.activeElement === $('modalCancel');
      e.preventDefault(); modalClose(!onBtn); return;
    }
    return;
  }
  const paletteOpen = $('palette').classList.contains('show');
  if((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')){
    e.preventDefault();
    if(paletteOpen) closePalette(); else openPalette();
    return;
  }
  if(paletteOpen){
    if(e.key === 'Escape'){ e.preventDefault(); closePalette(); }
    else if(e.key === 'ArrowDown'){
      e.preventDefault();
      paletteActive = Math.min(paletteItems.length - 1, paletteActive + 1);
      renderPalette($('paletteInput').value);
    }else if(e.key === 'ArrowUp'){
      e.preventDefault();
      paletteActive = Math.max(0, paletteActive - 1);
      renderPalette($('paletteInput').value);
    }else if(e.key === 'Enter'){
      e.preventDefault();
      runPalette(paletteActive);
    }
    return;
  }
  if(e.key === 'Escape') hidePairBar();
  if((e.ctrlKey || e.metaKey) && e.key === 'Enter' && document.activeElement === $('wbText')){
    e.preventDefault(); wbSend();
  }
});

/* ---------------- 初始化 ---------------- */
initTheme();
$('palette').addEventListener('click', e=>{ if(e.target === $('palette')) closePalette(); });
// 弹窗：点遮罩/取消走 false，点确定走 true
$('modal').addEventListener('click', e=>{ if(e.target === $('modal')) modalClose(false); });
$('modalOk').addEventListener('click', ()=>modalClose(true));
$('modalCancel').addEventListener('click', ()=>modalClose(false));
$('wbText').addEventListener('input', updateCharCount);
if($('hostLine')) $('hostLine').textContent = location.host || '127.0.0.1';

refreshStatus(); refreshLog(); refreshWbLive();
renderLog();
setInterval(refreshStatus, 2000);
setInterval(refreshLog, 2000);
setInterval(tickUptime, 1000);
</script>
</body>
</html>
"""

# ===================== Web Server =====================

class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 关闭默认请求日志
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            # 页面里的 IPC 端口占位在发送时替换，避免把端口写死在静态字符串里。
            page = PAGE_HTML.replace("__IPC_PORT__", str(IPC_PORT))
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path == "/api/status":
            self._send(200, json.dumps(self.server.app_state.snapshot(),
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/log":
            self._send(200, json.dumps(self.server.app_state.log_bundle(),
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/autostart":
            self._send(200, json.dumps({"on": autostart_status() == "开启"}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/device-answer":
            on = bool(self.server.app_state.snapshot().get("device_answer", True))
            self._send(200, json.dumps({"on": on}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/link-mode":
            snap = self.server.app_state.snapshot()
            self._send(200, json.dumps({"mode": snap.get("link_mode", "ble")},
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/voice-mode":
            snap = self.server.app_state.snapshot()
            self._send(200, json.dumps({"mode": snap.get("voice_mode", "ime"),
                                        "hold": bool(snap.get("voice_wb_hold"))},
                                       ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/wb-live":
            # 活会话概览：前端「设备发消息」卡片据此显示当前能投递到哪。
            self._send(200, json.dumps(wb_live_overview(), ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        if self.path == "/api/login":
            ok = self.server.controller.trigger_login()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/start":
            ok = self.server.controller.start()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/stop":
            ok = self.server.controller.stop()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/test-approval":
            ok = self.server.controller.send_test_approval()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/test-voice":
            # 验收钩子：让设备进录音态，PC 侧会打 [voice] 开始录音 session=...
            ok = self.server.controller.send_test_voice_rec()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/beep-volume":
            # body: {"vol": 0..100, "test": 0/1}。vol 缺失时按缺省处理，
            # 越界由 beep_vol_clamp 统一夹取，前端不必自己夹。
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body 不是对象")
            except Exception:
                self._send(400, json.dumps({"ok": False, "err": "bad body"}).encode("utf-8"),
                           "application/json; charset=utf-8")
                return
            vol = beep_vol_clamp(body.get("vol", BEEP_VOL_DEFAULT))
            ok = self.server.controller.set_beep_vol(vol, test=bool(body.get("test")))
            self._send(200, json.dumps({"ok": ok, "vol": vol}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/test-beep":
            ok = self.server.controller.test_beep()
            self._send(200, json.dumps({"ok": ok}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/autostart":
            try:
                length = int(self.headers.get("Content-Length", 0))
                on = json.loads(self.rfile.read(length) or b"{}").get("on", False)
            except Exception:
                on = False
            ok = autostart_enable() if on else autostart_disable()
            self._send(200, json.dumps({"ok": ok, "on": on}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/link-mode":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body 不是对象")
            except Exception:
                self._send(400, json.dumps({"ok": False, "err": "bad body"}).encode("utf-8"),
                           "application/json; charset=utf-8")
                return
            res = self.server.controller.set_link_mode(str(body.get("mode") or "ble"))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/voice-mode":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body 不是对象")
            except Exception:
                self._send(400, json.dumps({"ok": False, "err": "bad body"}).encode("utf-8"),
                           "application/json; charset=utf-8")
                return
            hold = body.get("hold")
            res = self.server.controller.set_voice_mode(
                str(body.get("mode") or "ime"), None if hold is None else bool(hold))
            self._send(200, json.dumps({"ok": True, **res}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/device-answer":
            try:
                length = int(self.headers.get("Content-Length", 0))
                on = bool(json.loads(self.rfile.read(length) or b"{}").get("on", False))
            except Exception:
                on = False
            ok = self.server.controller.set_device_answer(on)
            self._send(200, json.dumps({"ok": ok, "on": on}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/wb-deliver":
            # body: {"text": "...", "target": "reply"|"job", "cwd": "..."(可选)}
            # 阶段 1 供人工手工触发；阶段 2 起由设备语音链路直接调用同一函数。
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body 不是对象")
            except Exception:
                self._send(400, json.dumps({"ok": False, "err": "bad body"}).encode("utf-8"),
                           "application/json; charset=utf-8")
                return
            target = "job" if str(body.get("target")) == "job" else "reply"
            if target == "job" and isinstance(body.get("cwd"), str):
                wb_job_cfg_set({"cwd": body["cwd"]})   # 顺带记住工作目录
            res = wb_deliver(str(body.get("text") or ""), target)
            self.server.app_state.log(f"[deliver] {target} -> {res}")
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        if self.path == "/api/search-pause":
            try:
                length = int(self.headers.get("Content-Length", 0))
                on = bool(json.loads(self.rfile.read(length) or b"{}").get("on", False))
            except Exception:
                on = False
            # 纯运行时状态，watch loop 每轮读 _st.search_paused，无需通知 daemon。
            self.server.app_state.set(search_paused=on)
            self._send(200, json.dumps({"ok": True, "on": on}).encode("utf-8"),
                       "application/json; charset=utf-8")
            return
        self._send(404, b"not found", "text/plain")


class WebServer:
    def __init__(self, st: AppState, controller: DaemonController,
                 host: str = "127.0.0.1", port: int = 8000) -> None:
        self._st = st
        self._controller = controller
        self._host = host
        self._port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        class S(ThreadingHTTPServer):
            app_state = None
            controller = None
        S.app_state = self._st
        S.controller = self._controller
        self._httpd = S((self._host, self._port), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        daemon=True, name="wb-web")
        self._thread.start()
        self._st.log(f"[web] UI 已启动: http://{self._host}:{self._port}")

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd = None


# ===================== 开机自启 =====================

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "WorkBuddy"


def _pythonw_path() -> str:
    """返回 pythonw.exe 绝对路径（无控制台窗口的 Python 解释器）。"""
    return os.path.join(os.path.dirname(sys.executable), "pythonw.exe")


def autostart_command() -> str:
    """开机自启时运行的完整命令行（pythonw + 本脚本 --tray）。"""
    script = os.path.abspath(__file__)
    return f'"{_pythonw_path()}" "{script}" --tray'


def autostart_enable() -> bool:
    if winreg is None:
        print("当前环境不支持 Windows 注册表开机自启")
        return False
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        return True
    except OSError as exc:
        print(f"写入开机自启注册表失败: {exc}")
        return False


def autostart_disable() -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)
        return True
    except FileNotFoundError:
        return True  # 原本就没开
    except OSError as exc:
        print(f"删除开机自启注册表失败: {exc}")
        return False


def autostart_status() -> str:
    if winreg is None:
        return "不支持"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_NAME)
        return "开启"
    except (FileNotFoundError, OSError):
        return "关闭"


# ===================== 已知设备（首次配对判定） =====================

KNOWN_FILE = os.path.join(os.path.expanduser("~"), ".workbuddy", "known_devices.json")


def _known_load() -> set:
    try:
        with open(KNOWN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data.get("devices", []))
    except Exception:
        return set()


def is_known(addr: str) -> bool:
    """该地址是否曾成功连接过（非首次）。"""
    return addr.upper() in _known_load()


def mark_known(addr: str) -> None:
    """记录该地址已成功连接过，之后不再视为首次。"""
    devs = _known_load()
    devs.add(addr.upper())
    try:
        os.makedirs(os.path.dirname(KNOWN_FILE), exist_ok=True)
        with open(KNOWN_FILE, "w", encoding="utf-8") as f:
            json.dump({"devices": sorted(devs)}, f, ensure_ascii=False)
    except OSError:
        pass


# ===================== 托盘 =====================

def _ensure_pystray() -> bool:
    """需要托盘但缺 pystray 时尝试自动安装（首次运行）。"""
    global HAS_TRAY, pystray, Image, ImageDraw, ImageFont
    if HAS_TRAY:
        return True
    print("缺少 pystray，正在自动安装（仅首次需要）...")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pystray"],
                       check=True, capture_output=True,
                       creationflags=SUB_NO_WINDOW)
    except Exception as exc:
        print(f"自动安装 pystray 失败，请手动执行 pip install pystray（{exc}）")
        return False
    try:
        import pystray
        from PIL import Image, ImageDraw, ImageFont
        HAS_TRAY = True
        return True
    except ImportError:
        print("pystray 已安装但导入失败，请重启程序")
        return False


def _make_tray_icon():
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([4, 4, 60, 60], radius=14, fill=(9, 13, 20, 255),
                        outline=(34, 211, 238, 255), width=3)
    try:
        font = ImageFont.truetype("seguisym.ttf", 30)
    except Exception:
        font = ImageFont.load_default()
    d.text((20, 12), "W", fill=(34, 211, 238, 255), font=font)
    return img


def run_tray(st, controller, web_port: int, no_daemon: bool) -> None:
    """在主线程运行系统托盘图标（阻塞直到用户选择退出）。"""
    def _open_web():
        webbrowser.open(f"http://127.0.0.1:{web_port}")

    def _start_daemon(_icon, _item):
        if controller.start():
            st.log("[tray] 启动 daemon")
        else:
            st.log("[tray] daemon 已在运行")

    def _stop_daemon(_icon, _item):
        controller.stop()
        st.log("[tray] 停止 daemon")

    def _toggle_autostart(_icon, _item):
        if autostart_status() == "开启":
            autostart_disable()
        else:
            autostart_enable()
        _icon.update_menu()

    def _quit(_icon, _item):
        _icon.stop()
        controller.stop()
        st.log("[app] 已从托盘退出")

    menu = pystray.Menu(
        pystray.MenuItem("打开控制台", _open_web, default=True),
        pystray.MenuItem("启动 daemon", _start_daemon,
                         enabled=lambda _i: not no_daemon and not controller.is_alive()),
        pystray.MenuItem("停止 daemon", _stop_daemon,
                         enabled=lambda _i: not no_daemon and controller.is_alive()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("开机自启", _toggle_autostart,
                         checked=lambda _i: autostart_status() == "开启"),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", _quit),
    )
    icon = pystray.Icon("WorkBuddy", _make_tray_icon(), "WorkBuddy 控制台", menu)
    icon.run()


# ===================== 入口 =====================

def main() -> int:
    parser = argparse.ArgumentParser(description="WorkBuddy 控制台（daemon + 本地 Web UI）")
    parser.add_argument("--mac", help="设备 BLE 地址（否则扫描）")
    parser.add_argument("--link", choices=("ble", "wifi"),
                        help="链路类型（默认读配置，缺省 ble）")
    parser.add_argument("--wifi-host", help="设备 WiFi IP（不填则 UDP 自动发现）")
    parser.add_argument("--wifi-port", type=int, help="设备 TCP 端口（默认 8266）")
    parser.add_argument("--port", type=int, default=IPC_PORT, help="IPC 审批端口（默认 48765）")
    parser.add_argument("--web-port", type=int, default=8000, help="Web UI 端口（默认 8000）")
    parser.add_argument("--credit-interval", type=float, default=CREDIT_INTERVAL,
                        help="周期积分推送秒数（0=禁用）")
    parser.add_argument("--no-daemon", action="store_true", help="只起 Web UI，不自动启动 daemon")
    parser.add_argument("--tray", action="store_true", help="最小化到系统托盘运行")
    parser.add_argument("--open-browser", action="store_true", help="启动后自动打开 Web UI 浏览器")
    parser.add_argument("--autostart-on", action="store_true", help="开启开机自启（写入注册表）")
    parser.add_argument("--autostart-off", action="store_true", help="关闭开机自启（删除注册表）")
    parser.add_argument("--autostart-status", action="store_true", help="查询开机自启状态")
    parser.add_argument("--voice-selftest", metavar="WAV",
                        help="文字链路自检：把 WAV 灌进虚拟声卡并取回听写文字（不接设备）")
    parser.add_argument("--voice-deliver", default="none",
                        choices=("none", "reply", "job", "manual"),
                        help="自检取到字后是否顺手投递（默认 none，只看字）")
    parser.add_argument("--voice-hotkey", default="",
                        help=f"自检用的语音快捷键（默认 {VOICE_HOTKEY_DEFAULT}）")
    parser.add_argument("--voice-manual", action="store_true",
                        help="自检改为手动模式：只循环灌音，热键由你手按（用来分离注入与输入法）")
    parser.add_argument("--voice-manual-seconds", type=float, default=40.0,
                        help="手动模式的灌音时长（默认 40 秒）")
    parser.add_argument("--wb-status", action="store_true",
                        help="打印 WorkBuddy 投递层现状（worker 端口/密钥/活会话）后退出")
    args = parser.parse_args()

    if args.wb_status:
        wb_status_report()
        return 0

    if args.voice_selftest:
        return voice_selftest(args.voice_selftest, args.voice_hotkey, args.voice_deliver,
                              manual=args.voice_manual,
                              manual_seconds=args.voice_manual_seconds)

    if args.autostart_on or args.autostart_off or args.autostart_status:
        if args.autostart_on:
            print("开机自启：", "已开启" if autostart_enable() else "开启失败")
        elif args.autostart_off:
            print("开机自启：", "已关闭" if autostart_disable() else "关闭失败")
        else:
            print("开机自启状态：", autostart_status())
        return 0

    if args.link or args.wifi_host or args.wifi_port:
        cfg = console_cfg_load()
        if args.link:
            cfg["link_mode"] = args.link
        if args.wifi_host:
            cfg["wifi_host"] = args.wifi_host
        if args.wifi_port:
            cfg["wifi_port"] = args.wifi_port
        console_cfg_save(cfg)

    st = AppState()
    controller = DaemonController(st, address=args.mac, port=args.port,
                                  credit_interval=args.credit_interval)

    try:
        web = WebServer(st, controller, port=args.web_port)
        web.start()
    except OSError as exc:
        print(f"Web UI 启动失败（端口 {args.web_port} 可能被占用）: {exc}", file=sys.stderr)
        return 1

    if args.open_browser:
        # 等 Web 服务端口就绪后自动打开浏览器
        def _open_later():
            try:
                webbrowser.open(f"http://127.0.0.1:{args.web_port}")
                st.log(f"[app] 已在浏览器打开 http://127.0.0.1:{args.web_port}")
            except Exception:
                pass
        threading.Timer(0.6, _open_later).start()

    if not args.no_daemon:
        if controller.start():
            st.log("[app] daemon 已启动")
        else:
            st.log("[app] daemon 已在运行")

    st.log(f"[app] 浏览器打开 http://127.0.0.1:{args.web_port} 查看控制台")

    if args.tray:
        if not _ensure_pystray():
            print("托盘不可用，退回控制台模式运行")
            return 1
        try:
            run_tray(st, controller, args.web_port, args.no_daemon)
        finally:
            controller.stop()
        return 0

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[app] 退出中...")
    finally:
        controller.stop()
        web.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
