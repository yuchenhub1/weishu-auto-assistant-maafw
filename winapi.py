"""Windows 相关后端：截图、鼠标、窗口枚举、全局按键监听。

只使用 Python 标准库 ctypes + Pillow + numpy，不依赖 pyautogui / pywin32。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
from PIL import ImageGrab

user32 = ctypes.WinDLL("user32", use_last_error=True)

# ---------------------------------------------------------------------------
# DPI
# ---------------------------------------------------------------------------


def enable_dpi_awareness() -> None:
    """让本进程使用物理像素坐标（高分屏下坐标、截图、鼠标才一致）。

    必须在创建 Tk 窗口之前调用。
    """
    try:
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def get_dpi() -> int:
    try:
        return int(user32.GetDpiForSystem())
    except Exception:
        return 96


# ---------------------------------------------------------------------------
# 屏幕尺寸
# ---------------------------------------------------------------------------

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


def get_primary_screen_rect() -> tuple[int, int, int, int]:
    """返回主屏的 (left, top, width, height)。"""
    return 0, 0, int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))


def get_virtual_screen_rect() -> tuple[int, int, int, int]:
    """返回所有显示器拼起来的虚拟桌面 (left, top, width, height)。"""
    left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if width <= 0 or height <= 0:
        return get_primary_screen_rect()
    return left, top, width, height


# ---------------------------------------------------------------------------
# 鼠标
# ---------------------------------------------------------------------------

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int)
user32.SendInput.restype = wt.UINT
user32.SetCursorPos.argtypes = (ctypes.c_int, ctypes.c_int)
user32.SetCursorPos.restype = wt.BOOL
user32.GetCursorPos.argtypes = (ctypes.POINTER(wt.POINT),)
user32.GetCursorPos.restype = wt.BOOL


def get_cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    if not user32.GetCursorPos(ctypes.byref(pt)):
        return (0, 0)
    return int(pt.x), int(pt.y)


def _mouse_input(flags: int) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_MOUSE
    inp.mi.dx = 0
    inp.mi.dy = 0
    inp.mi.mouseData = 0
    inp.mi.dwFlags = flags
    inp.mi.time = 0
    inp.mi.dwExtraInfo = 0
    return inp


def _send_mouse_move_absolute(x: int, y: int) -> None:
    """发送真正的绝对鼠标移动输入（而不只是 SetCursorPos 改位置）。

    鼠标按住拖拽时，游戏需要收到的是 MOUSEEVENTF_MOVE 输入事件才会更新
    “当前悬停目标”。只改 cursor 位置时有些界面不把它当成拖拽移动。
    """
    left, top, width, height = get_virtual_screen_rect()
    if width <= 1 or height <= 1:
        return
    nx = int(round((int(x) - left) * 65535.0 / (width - 1)))
    ny = int(round((int(y) - top) * 65535.0 / (height - 1)))
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    inp = _mouse_input(flags)
    inp.mi.dx = nx
    inp.mi.dy = ny
    sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
    if sent != 1:
        user32.mouse_event(flags, nx, ny, 0, 0)


def send_left_click(x: int, y: int, hold_ms: float = 12.0, settle_ms: float = 4.0) -> None:
    """把鼠标移到 (x, y) 并按一次鼠标左键。

    对按键间隔很敏感的游戏，先 SetCursorPos 等几毫秒再把 down/up 交给
    SendInput，比 pyautogui 默认的“瞬间移动+点击”更容易被游戏识别。
    """
    x = int(round(x))
    y = int(round(y))
    user32.SetCursorPos(x, y)
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
    down = _mouse_input(MOUSEEVENTF_LEFTDOWN)
    up = _mouse_input(MOUSEEVENTF_LEFTUP)
    sent = user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
    if sent != 1:
        # 极少数情况下 SendInput 被桌面安全策略拦截；退回到旧接口再试一次。
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    try:
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
    finally:
        # 松开必须无条件成功：旧代码只检查了 down 的返回值，若 down 成功而
        # SendInput(up) 失败就再也不发 mouse_event(up)，左键会一直按着，
        # 后面的 SetCursorPos 就会变成拖动，可能拖到游戏窗口边缘改掉窗口大小。
        # 现在无论 SendInput 是否成功，都用两套接口各补一次UP，extra UP无害。
        user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def send_left_drag(x1: int, y1: int, x2: int, y2: int, hold_ms: float = 120.0,
                   steps: int = 12, step_ms: float = 20.0, settle_ms: float = 60.0,
                   adjust_target: Optional[Callable[[], tuple[int, int]]] = None,
                   release_hold_ms: float = 150.0) -> None:
    """按住左键从 (x1,y1) 拖到 (x2,y2) 再松开。

    给“把装备槽里的金币拖到干员身上”用。按下后先停一下让游戏进入拖拽状态，
    然后分步移动（每步之间留时间），最后在目标处稍停再松开。
    """
    x1, y1, x2, y2 = int(round(x1)), int(round(y1)), int(round(x2)), int(round(y2))
    steps = max(1, int(steps))
    user32.SetCursorPos(x1, y1)
    # 不只改光标位置：真正发一个 MOVE 事件，让游戏先识别到“鼠标悬停在这个干员上”，
    # 再按下左键。之前只等 4ms 就按下，偶尔会拖不起来（时好时坏）。
    _send_mouse_move_absolute(x1, y1)
    if settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
    down = _mouse_input(MOUSEEVENTF_LEFTDOWN)
    up = _mouse_input(MOUSEEVENTF_LEFTUP)
    sent = user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
    if sent != 1:
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    try:
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        # 先把鼠标向拖动前算出的干员位置移动：真正开始“拖”之后，游戏才会
        # 放大/平移现场。若在移动前就识别，画面还没变，会拿到旧落点。
        for i in range(1, steps + 1):
            x = int(round(x1 + (x2 - x1) * i / steps))
            y = int(round(y1 + (y2 - y1) * i / steps))
            _send_mouse_move_absolute(x, y)
            if step_ms > 0:
                time.sleep(step_ms / 1000.0)
        if adjust_target is not None:
            # 画面已经放大后，重新算一次真正的落点，再把鼠标移过去。
            nx, ny = adjust_target()
            nx, ny = int(round(nx)), int(round(ny))
            if nx != x2 or ny != y2:
                for i in range(1, steps + 1):
                    x = int(round(x2 + (nx - x2) * i / steps))
                    y = int(round(y2 + (ny - y2) * i / steps))
                    _send_mouse_move_absolute(x, y)
                    if step_ms > 0:
                        time.sleep(step_ms / 1000.0)
            x2, y2 = nx, ny
        if settle_ms > 0:
            time.sleep(settle_ms / 1000.0)
        # 到目标后停一下，让游戏识别“悬停在干员身上”再松开。
        if release_hold_ms > 0:
            time.sleep(release_hold_ms / 1000.0)
    except BaseException:
        # 重新识别/移动过程中出错时，把鼠标移回金币起点再松开，取消这次拖拽，
        # 避免松在错误的地方。
        user32.SetCursorPos(x1, y1)
        raise
    finally:
        # 即使取景/重新识别出错，也必须松开左键；两套接口都无条件补发UP，
        # 不能因为最初down的返回值就漏掉真正的松开。
        user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def _keyboard_input(vk: int, keyup: bool = False) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = int(vk)
    try:
        inp.ki.wScan = int(user32.MapVirtualKeyW(int(vk), 0))
    except Exception:
        inp.ki.wScan = 0
    inp.ki.dwFlags = KEYEVENTF_KEYUP if keyup else 0
    inp.ki.time = 0
    inp.ki.dwExtraInfo = 0
    return inp


def send_key_tap(vk: int, hold_ms: float = 60.0) -> None:
    """用 SendInput 发送一个普通按键（按下 -> 等待 -> 抬起）。

    用于游戏里选中干员后按 X 出售。没有对文本输入框做保护；
    调用方需要自己确认当前前台窗口。
    """
    down = _keyboard_input(int(vk), False)
    up = _keyboard_input(int(vk), True)
    sent = user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(_INPUT))
    if sent != 1:
        user32.keybd_event(int(vk), 0, 0, 0)
    try:
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
    finally:
        # 同鼠标：抬起无条件走两套兼容接口，避免键卡住（ESC/X尤其危险）。
        user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(_INPUT))
        user32.keybd_event(int(vk), 0, KEYEVENTF_KEYUP, 0)


# ---------------------------------------------------------------------------
# 窗口枚举
# ---------------------------------------------------------------------------

_WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.GetWindowTextLengthW.argtypes = (wt.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetForegroundWindow.restype = wt.HWND
user32.GetForegroundWindow.argtypes = ()
user32.IsWindowVisible.argtypes = (wt.HWND,)
user32.IsWindowVisible.restype = wt.BOOL
user32.IsIconic.argtypes = (wt.HWND,)
user32.IsIconic.restype = wt.BOOL
user32.ClientToScreen.argtypes = (wt.HWND, ctypes.POINTER(wt.POINT))
user32.ClientToScreen.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = (wt.HWND, ctypes.POINTER(wt.DWORD))
user32.GetWindowThreadProcessId.restype = wt.DWORD


def _window_title(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    user32.GetWindowTextW(hwnd, buf, n + 2)
    return buf.value.strip()


def enum_visible_windows() -> list[tuple[int, str]]:
    """枚举当前可见、有标题的顶层窗口（按 Z 顺序，越靠前越先列入）。"""
    found: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()

    @_WNDENUMPROC
    def _cb(hwnd, _lparam):
        try:
            if user32.IsWindowVisible(hwnd):
                title = _window_title(hwnd)
                if title:
                    key = (int(hwnd), title)
                    if key not in seen:
                        seen.add(key)
                        found.append(key)
        except Exception:
            pass
        return True

    user32.EnumWindows(_cb, 0)
    return found


def window_titles() -> list[str]:
    """去重后的可见窗口标题列表（用于目标窗口下拉框）。"""
    result: list[str] = []
    seen: set[str] = set()
    for _hwnd, title in enum_visible_windows():
        if title not in seen:
            seen.add(title)
            result.append(title)
    return result


def find_window(title_substring: str) -> Optional[int]:
    """根据标题（先找完全相等，再找包含）查找窗口句柄。"""
    wanted = (title_substring or "").strip().lower()
    if not wanted:
        return None
    windows = enum_visible_windows()
    for hwnd, title in windows:
        if title.strip().lower() == wanted:
            return hwnd
    for hwnd, title in windows:
        if wanted in title.lower():
            return hwnd
    return None


def get_client_origin(title_substring: str) -> Optional[tuple[int, int]]:
    """目标窗口客户区左上角的屏幕坐标；窗口不存在或最小化时返回 None。"""
    hwnd = find_window(title_substring)
    if hwnd is None or user32.IsIconic(hwnd):
        return None
    pt = wt.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def get_client_size(title_substring: str) -> Optional[tuple[int, int]]:
    """目标窗口客户区的 (宽, 高)，物理像素；窗口不存在或最小化时返回 None。"""
    hwnd = find_window(title_substring)
    if hwnd is None or user32.IsIconic(hwnd):
        return None
    rect = wt.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return None
    return width, height


def get_foreground_title() -> str:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    return _window_title(int(hwnd))


def is_foreground(title_substring: str) -> bool:
    wanted = (title_substring or "").strip().lower()
    if not wanted:
        return False
    return wanted in get_foreground_title().lower()


def foreground_pid() -> int:
    hwnd = user32.GetForegroundWindow()
    pid = wt.DWORD(0)
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


# ---------------------------------------------------------------------------
# 权限 / UIPI（同步自正式稳定版 v2.11.3 的启动热修）
# ---------------------------------------------------------------------------

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = (wt.HANDLE,)
kernel32.CloseHandle.restype = wt.BOOL
advapi32.OpenProcessToken.argtypes = (wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.GetTokenInformation.argtypes = (
    wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
)
advapi32.GetTokenInformation.restype = wt.BOOL
shell32.ShellExecuteW.argtypes = (
    wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int,
)
shell32.ShellExecuteW.restype = ctypes.c_void_p


class _TokenElevation(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wt.DWORD)]


def window_process_id(title_substring: str) -> Optional[int]:
    """标题匹配到的顶层窗口所属进程 PID；找不到窗口返回 None。"""
    hwnd = find_window(title_substring)
    if hwnd is None:
        return None
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value) if int(pid.value) > 0 else None


def is_process_elevated(pid: Optional[int] = None) -> Optional[bool]:
    """进程是否以提升的（管理员/UAC elevated）令牌运行。

    返回 None 表示读不到令牌。普通权限进程读取已经提升的进程令牌时，
    Windows 常直接返回 ERROR_ACCESS_DENIED；调用方可以据此判断权限可能不一致。
    """
    target_pid = os.getpid() if pid is None else int(pid)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, target_pid)
    if not handle:
        return None
    token = wt.HANDLE()
    try:
        if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            elevation = _TokenElevation()
            needed = wt.DWORD(0)
            if not advapi32.GetTokenInformation(
                    token, TOKEN_ELEVATION_CLASS, ctypes.byref(elevation),
                    ctypes.sizeof(elevation), ctypes.byref(needed)):
                return None
            return bool(elevation.TokenIsElevated)
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(handle)


def is_current_process_elevated() -> bool:
    """当前进程是否管理员令牌；识别失败按否处理。"""
    return is_process_elevated() is True


def target_requires_elevation(title_substring: str) -> bool:
    """目标窗口很可能比当前进程权限高，Windows UIPI 会拦截模拟输入。

    自己已是管理员时直接返回 False。目标不是管理员时返回 False。
    普通权限进程读不到目标进程令牌（典型为 ERROR_ACCESS_DENIED）时返回 True：
    这是管理员目标的常见表现，交给界面提示并让用户确认是否用 UAC 重启。
    """
    title = (title_substring or "").strip()
    if not title or is_current_process_elevated():
        return False
    pid = window_process_id(title)
    if pid is None:
        return False
    target = is_process_elevated(pid)
    return target is not False


def shell_execute_runas(executable: str, parameters: str = "", cwd: Optional[str] = None) -> bool:
    """通过 UAC 请求重新启动当前程序；用户同意且 ShellExecute 成功返回 True。"""
    try:
        result = shell32.ShellExecuteW(
            None, "runas", str(executable), parameters, str(cwd or os.getcwd()), 1,
        )
        return bool(result and int(result) > 32)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 热键：解析、格式化、全局监听
# ---------------------------------------------------------------------------

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_LWIN = 0x5B

_MOD_VKS = {
    "ctrl": (VK_CONTROL, 0xA2, 0xA3),
    "alt": (VK_MENU, 0xA4, 0xA5),
    "shift": (VK_SHIFT, 0xA0, 0xA1),
    "win": (VK_LWIN, 0x5C),
}

_NAMED_VKS: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": VK_LWIN,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "volumemute": 0xAD,
    "plus": 0xBB,
    "minus": 0xBD,
    "comma": 0xBC,
    "period": 0xBE,
    "slash": 0xBF,
    "semicolon": 0xBA,
    "quote": 0xDE,
    "backquote": 0xC0,
    "bracketleft": 0xDB,
    "bracketright": 0xDD,
    "backslash": 0xDC,
}
for _i in range(1, 25):
    _NAMED_VKS[f"f{_i}"] = 0x6F + _i

_VK_TO_NAME = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "CapsLock",
    0x1B: "Esc", 0x20: "Space", 0x21: "PageUp", 0x22: "PageDown", 0x23: "End",
    0x24: "Home", 0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down",
    0x2D: "Insert", 0x2E: "Delete", 0x90: "NumLock", 0x91: "ScrollLock",
    0xAF: "VolumeUp", 0xAE: "VolumeDown", 0xAD: "VolumeMute",
    0xBB: "Plus", 0xBD: "Minus", 0xBC: "Comma", 0xBE: "Period", 0xBF: "Slash",
    0xBA: "Semicolon", 0xDE: "Quote", 0xC0: "Backquote",
    0xDB: "BracketLeft", 0xDD: "BracketRight", 0xDC: "Backslash",
}
for _i in range(1, 25):
    _VK_TO_NAME[0x6F + _i] = f"F{_i}"

_MOD_ORDER = ("ctrl", "alt", "shift", "win")


@dataclass(frozen=True)
class HotkeySpec:
    vk: int
    mods: frozenset = frozenset()


def vk_to_name(vk: int) -> str:
    if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
        return chr(vk)
    if vk in _VK_TO_NAME:
        return _VK_TO_NAME[vk]
    return f"VK_{vk:02X}"


def _token_to_vk(token: str) -> int:
    t = token.strip().lower()
    if not t:
        raise ValueError("热键为空")
    if t in _NAMED_VKS:
        return _NAMED_VKS[t]
    if len(t) == 1 and t.isascii() and t.isalnum():
        return ord(t.upper())
    if t.startswith("vk_") or t.startswith("vk:"):
        return int(t[3:], 16 if any(c in t[3:] for c in "abcdefABCDEF") else 10)
    raise ValueError(f"不认识的按键：{token}")


def parse_hotkey(text: str) -> HotkeySpec:
    """把 'F8' / 'Ctrl+Shift+E' / 'Space' 解析成 HotkeySpec。"""
    raw = (text or "").strip().replace(" ", "")
    if not raw:
        raise ValueError("热键为空")
    parts = [p for p in raw.split("+") if p]
    if not parts:
        raise ValueError("热键为空")
    mods: set[str] = set()
    for p in parts[:-1]:
        low = p.lower()
        if low in ("ctrl", "control"):
            mods.add("ctrl")
        elif low == "alt":
            mods.add("alt")
        elif low == "shift":
            mods.add("shift")
        elif low in ("win", "super", "meta"):
            mods.add("win")
        else:
            raise ValueError(f"不能识别的修饰键：{p}")
    vk = _token_to_vk(parts[-1])
    if vk in (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
        raise ValueError("热键的主键不能是修饰键")
    return HotkeySpec(vk=int(vk), mods=frozenset(mods))


def format_hotkey(spec: HotkeySpec) -> str:
    parts = [m.capitalize() if m != "ctrl" else "Ctrl" for m in _MOD_ORDER if m in spec.mods]
    return "+".join(parts + [vk_to_name(spec.vk)])


def normalize_hotkey_text(text: str) -> str:
    """尽量把用户文本规范成好看的写法；无法解析时原样返回。"""
    try:
        return format_hotkey(parse_hotkey(text))
    except Exception:
        return (text or "").strip()


def hotkey_from_vk(vk: int, mods: set[str] | frozenset[str]) -> str:
    return format_hotkey(HotkeySpec(int(vk), frozenset(mods)))


def is_key_down(vk: int) -> bool:
    try:
        return bool(user32.GetAsyncKeyState(int(vk)) & 0x8000)
    except Exception:
        return False


def current_modifiers() -> set[str]:
    mods: set[str] = set()
    for name, vks in _MOD_VKS.items():
        if any(is_key_down(v) for v in vks):
            mods.add(name)
    return mods


class HotkeyMonitor(threading.Thread):
    """用 GetAsyncKeyState 轮询全局热键（不拦截按键，不装钩子）。

    dispatch(kind) 会在监控线程中被调用，kind 为 "start" 或 "stop"。
    """

    def __init__(self, dispatch: Callable[[str], None]):
        super().__init__(name="hotkey-monitor", daemon=True)
        self.dispatch = dispatch
        self._lock = threading.Lock()
        self._specs: dict[str, Optional[HotkeySpec]] = {"start": None, "stop": None}
        self._stop = threading.Event()
        self.enabled = True
        self.app_pid = os.getpid()

    def set_hotkeys(self, start_text: str, stop_text: str) -> tuple[HotkeySpec, HotkeySpec]:
        start = parse_hotkey(start_text)
        stop = parse_hotkey(stop_text)
        with self._lock:
            self._specs = {"start": start, "stop": stop}
        return start, stop

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _is_down(spec: HotkeySpec) -> bool:
        if not is_key_down(spec.vk):
            return False
        for mod in spec.mods:
            if not any(is_key_down(v) for v in _MOD_VKS[mod]):
                return False
        return True

    def run(self) -> None:
        prev = {"start": False, "stop": False}
        while not self._stop.wait(0.012):
            if not self.enabled:
                prev = {"start": False, "stop": False}
                continue
            with self._lock:
                specs = dict(self._specs)
            own_foreground = foreground_pid() == self.app_pid
            for kind in ("start", "stop"):
                spec = specs.get(kind)
                if spec is None:
                    prev[kind] = False
                    continue
                try:
                    down = self._is_down(spec)
                except Exception:
                    down = False
                if down and not prev[kind]:
                    # 本程序在前台时，不带修饰键的普通字符键（输入框里打字）不触发热键。
                    # F1~F24 不受此限制。
                    if own_foreground and not spec.mods and spec.vk < 0x70:
                        pass
                    else:
                        try:
                            self.dispatch(kind)
                        except Exception:
                            pass
                prev[kind] = down


# ---------------------------------------------------------------------------
# 截图后端
# ---------------------------------------------------------------------------


class WindowsBackend:
    """Engine 实际使用的 Windows 后端。"""

    def grab(self, bbox: tuple[int, int, int, int]) -> np.ndarray:
        left, top, width, height = (int(v) for v in bbox)
        img = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
        arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
        return np.ascontiguousarray(arr)

    def click(self, x: int, y: int) -> None:
        send_left_click(int(x), int(y))

    def drag(self, x1: int, y1: int, x2: int, y2: int, **options) -> None:
        send_left_drag(int(x1), int(y1), int(x2), int(y2), **options)

    def key_tap(self, vk: int) -> None:
        send_key_tap(int(vk))

    def cursor_pos(self) -> tuple[int, int]:
        return get_cursor_pos()

    def client_origin(self, title_substring: str) -> Optional[tuple[int, int]]:
        return get_client_origin(title_substring)

    def client_size(self, title_substring: str) -> Optional[tuple[int, int]]:
        return get_client_size(title_substring)

    def is_foreground(self, title_substring: str) -> bool:
        return is_foreground(title_substring)
