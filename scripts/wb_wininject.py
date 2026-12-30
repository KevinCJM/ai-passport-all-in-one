# -*- coding: utf-8 -*-
"""Windows 窗口定位 / 前置（纯 ctypes，无第三方依赖）。

给"WorkBuddy 自带语音"链路用：先把目标窗口抢到前台，再注入快捷键，
否则字会打进用户当前那个窗口——比不投递更糟。

抢前台的三种手段按成功率递进：
  ① SetForegroundWindow 直接抢（进程刚接收过用户输入时有效）
  ② AttachThreadInput 附加到当前前台线程的输入队列后再抢
  ③ 先注入一个 F24（无可见副作用），取得"我刚接收过输入"的资格再抢
第 ③ 步不用 Alt 是因为 Alt 会把前台窗口的菜单栏点出来。
"""
import ctypes
import ctypes.wintypes as w
import os

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def process_name(pid: int) -> str:
    """PID → 进程可执行文件名（小写），拿不到返回空串。"""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = w.DWORD(512)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        _kernel32.CloseHandle(h)


def window_title(hwnd: int) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    _user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value


def find_window(process_names, prefer_title: str = "") -> int:
    """按进程名找可见顶层窗口；prefer_title 命中（忽略大小写）的排最前。"""
    want = {n.lower() for n in process_names}
    prefer = prefer_title.strip().lower()
    found = []
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, w.HWND, w.LPARAM)

    def cb(hwnd, _):
        pid = w.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if process_name(pid.value) not in want:
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        title = window_title(hwnd).strip()
        if not title:
            return True
        found.append((title.lower() == prefer, hwnd))
        return True

    _user32.EnumWindows(CB(cb), 0)
    if not found:
        return 0
    found.sort(reverse=True)
    return found[0][1]


def bring_to_front(hwnd: int, nudge_key: str = "f24") -> bool:
    """把窗口抢到前台，成功返回 True。nudge_key 为空则不使用第 ③ 步。"""
    if not hwnd:
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)      # SW_RESTORE
    _user32.SetForegroundWindow(hwnd)
    if _user32.GetForegroundWindow() == hwnd:
        return True

    fg = _user32.GetForegroundWindow()
    tid = _user32.GetWindowThreadProcessId(fg, None)
    me = _kernel32.GetCurrentThreadId()
    attached = False
    if tid and tid != me:
        attached = bool(_user32.AttachThreadInput(tid, me, True))
    _user32.BringWindowToTop(hwnd)
    _user32.SetForegroundWindow(hwnd)
    if attached:
        _user32.AttachThreadInput(tid, me, False)
    if _user32.GetForegroundWindow() == hwnd:
        return True

    if nudge_key:
        try:
            # 延迟导入：宿主模块会 import 本模块，模块级 import 会成环。
            # 内嵌在 AI Passport Assistant 里时宿主叫 passport_workbuddy，独立控制台仍是 wb_app。
            try:
                import passport_workbuddy as A
            except Exception:
                import wb_app as A
            A.press_hotkey(nudge_key, hold_s=0.02)
        except Exception:
            pass
        _user32.SetForegroundWindow(hwnd)
    return _user32.GetForegroundWindow() == hwnd


def foreground_title() -> str:
    return window_title(_user32.GetForegroundWindow())
