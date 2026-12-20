"""A minimal desktop shell under the token it was started with: registers its window with
SetShellWindow (what explorer.exe does at logon) and stays alive. Staged stand-in when the
filtered explorer.exe does not stay up on the runner."""
import ctypes, sys, time
from ctypes import wintypes
u = ctypes.WinDLL("user32", use_last_error=True)
k = ctypes.WinDLL("kernel32")
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
u.DefWindowProcW.restype = ctypes.c_ssize_t
proc = WNDPROC(lambda h, m, w, l: u.DefWindowProcW(h, m, w, l))
class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]
k.GetModuleHandleW.restype = wintypes.HINSTANCE
wc = WNDCLASSW(lpfnWndProc=proc, hInstance=k.GetModuleHandleW(None), lpszClassName="ProgmanFgAdmin")
u.RegisterClassW(ctypes.byref(wc))
u.CreateWindowExW.restype = wintypes.HWND
u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                              wintypes.HINSTANCE, wintypes.LPVOID]
hwnd = u.CreateWindowExW(0, "ProgmanFgAdmin", "Program Manager", 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
u.SetShellWindow.argtypes = [wintypes.HWND]
ok = u.SetShellWindow(hwnd)
print(f"FAKE_SHELL hwnd={hwnd} SetShellWindow={ok} err={ctypes.get_last_error()}", flush=True)
msg = wintypes.MSG()
while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    u.TranslateMessage(ctypes.byref(msg)); u.DispatchMessageW(ctypes.byref(msg))
