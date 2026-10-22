"""Best-effort, transient Windows notice. The durable upgrade state is authoritative."""

import ctypes
import os
import threading
from collections.abc import Callable
from ctypes import wintypes as w

_busy = threading.Lock()


def notify(title: str, text: str, on_click: Callable[[], None] | None = None) -> None:
    if os.name != "nt" or not _busy.acquire(blocking=False):
        return

    def run() -> None:
        try:
            _show(title, text, on_click)
        except Exception:
            pass  # A suppressed/unavailable desktop notice must not affect task delivery policy.
        finally:
            _busy.release()

    threading.Thread(target=run, name="ach-upgrade-notice", daemon=True).start()


def _show(title: str, text: str, on_click: Callable[[], None] | None) -> None:
    user = ctypes.WinDLL("user32", use_last_error=True)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", w.UINT),
            ("proc", proc_type),
            ("class_extra", ctypes.c_int),
            ("window_extra", ctypes.c_int),
            ("instance", w.HANDLE),
            ("icon", w.HANDLE),
            ("cursor", w.HANDLE),
            ("background", w.HANDLE),
            ("menu", w.LPCWSTR),
            ("name", w.LPCWSTR),
        ]

    class Notice(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD),
            ("window", w.HWND),
            ("id", w.UINT),
            ("flags", w.UINT),
            ("callback", w.UINT),
            ("icon", w.HANDLE),
            ("tip", w.WCHAR * 128),
            ("state", w.DWORD),
            ("state_mask", w.DWORD),
            ("info", w.WCHAR * 256),
            ("timeout", w.UINT),
            ("title", w.WCHAR * 64),
            ("info_flags", w.DWORD),
            ("guid", ctypes.c_byte * 16),
            ("balloon_icon", w.HANDLE),
        ]

    kernel.GetModuleHandleW.argtypes = [w.LPCWSTR]
    kernel.GetModuleHandleW.restype = w.HANDLE
    user.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    user.DefWindowProcW.restype = ctypes.c_ssize_t
    user.DestroyWindow.argtypes = [w.HWND]
    user.PostQuitMessage.argtypes = [ctypes.c_int]
    user.RegisterClassW.argtypes = [ctypes.POINTER(WindowClass)]
    user.RegisterClassW.restype = w.WORD
    user.UnregisterClassW.argtypes = [w.LPCWSTR, w.HANDLE]
    user.CreateWindowExW.argtypes = [
        w.DWORD,
        w.LPCWSTR,
        w.LPCWSTR,
        w.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        w.HWND,
        w.HANDLE,
        w.HANDLE,
        ctypes.c_void_p,
    ]
    user.CreateWindowExW.restype = w.HWND
    user.LoadIconW.argtypes = [w.HANDLE, ctypes.c_void_p]
    user.LoadIconW.restype = w.HANDLE
    user.SetTimer.argtypes = [w.HWND, ctypes.c_size_t, w.UINT, ctypes.c_void_p]
    user.SetTimer.restype = ctypes.c_size_t
    user.GetMessageW.argtypes = [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
    user.GetMessageW.restype = ctypes.c_int
    user.DispatchMessageW.argtypes = [ctypes.POINTER(w.MSG)]
    user.TranslateMessage.argtypes = [ctypes.POINTER(w.MSG)]
    shell.Shell_NotifyIconW.argtypes = [w.DWORD, ctypes.POINTER(Notice)]
    shell.Shell_NotifyIconW.restype = w.BOOL

    def callback(hwnd: int, message: int, wp: int, lp: int) -> int:
        if message == 0x8001 and (lp & 0xFFFF) in (0x405, 0x202):
            if on_click:
                threading.Thread(target=on_click, daemon=True).start()
            user.DestroyWindow(hwnd)
            return 0
        if message == 0x113:
            user.DestroyWindow(hwnd)
            return 0
        if message == 2:
            user.PostQuitMessage(0)
            return 0
        return int(user.DefWindowProcW(hwnd, message, wp, lp))

    instance = kernel.GetModuleHandleW(None)
    name = "AgentContextHubNotice-" + str(os.getpid())
    callback_handle = proc_type(callback)
    cls = WindowClass(proc=callback_handle, instance=instance, name=name)
    if not user.RegisterClassW(ctypes.byref(cls)):
        return
    hwnd = user.CreateWindowExW(0, name, "", 0, 0, 0, 0, 0, w.HWND(-3), None, instance, None)
    notice = Notice(
        size=ctypes.sizeof(Notice),
        window=hwnd,
        id=1,
        flags=0x17,
        callback=0x8001,
        icon=user.LoadIconW(None, ctypes.c_void_p(32516)),
        tip="Agent Context Hub",
        info=text[:250],
        title=title[:63],
        info_flags=0x91,
    )
    try:
        if not hwnd or not shell.Shell_NotifyIconW(0, ctypes.byref(notice)):
            return
        if not user.SetTimer(hwnd, 1, 30000, None):
            return
        message = w.MSG()
        while user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            user.TranslateMessage(ctypes.byref(message))
            user.DispatchMessageW(ctypes.byref(message))
    finally:
        shell.Shell_NotifyIconW(2, ctypes.byref(notice))
        if hwnd:
            user.DestroyWindow(hwnd)
        user.UnregisterClassW(name, instance)
