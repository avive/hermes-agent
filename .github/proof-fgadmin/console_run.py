"""Run argv inside THIS process's real console (the driver starts us with CREATE_NEW_CONSOLE and no
redirected stdio), bounded; then dump what the console shows. TEMPORARY proof helper.

usage: console_run.py <out.json> <timeout_s> <argv...>

A prompt nobody answers shows up as ``timed_out`` plus the question in ``screen``.
"""
import ctypes
import json
import subprocess
import sys
from ctypes import wintypes

out_path, timeout = sys.argv[1], float(sys.argv[2])
argv = sys.argv[3:]
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.GetStdHandle.restype = wintypes.HANDLE
k.GetStdHandle.argtypes = [wintypes.DWORD]
k.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
k.GetConsoleWindow.restype = wintypes.HWND


def console_mode_ok(std):
    mode = wintypes.DWORD()
    return bool(k.GetConsoleMode(k.GetStdHandle(std), ctypes.byref(mode)))


class COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class SMALL_RECT(ctypes.Structure):
    _fields_ = [("Left", ctypes.c_short), ("Top", ctypes.c_short), ("Right", ctypes.c_short),
                ("Bottom", ctypes.c_short)]


class CSBI(ctypes.Structure):
    _fields_ = [("dwSize", COORD), ("dwCursorPosition", COORD), ("wAttributes", wintypes.WORD),
                ("srWindow", SMALL_RECT), ("dwMaximumWindowSize", COORD)]


def read_screen():
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                              wintypes.DWORD, wintypes.HANDLE]
    k.GetConsoleScreenBufferInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(CSBI)]
    k.ReadConsoleOutputCharacterW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, COORD,
                                              ctypes.POINTER(wintypes.DWORD)]
    h = k.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None)
    if not h or h == wintypes.HANDLE(-1).value:
        return f"<CONOUT$ open failed {ctypes.get_last_error()}>"
    try:
        info = CSBI()
        if not k.GetConsoleScreenBufferInfo(h, ctypes.byref(info)):
            return f"<GetConsoleScreenBufferInfo failed {ctypes.get_last_error()}>"
        width, rows = info.dwSize.X, info.dwCursorPosition.Y + 1
        buf = ctypes.create_unicode_buffer(width * rows + 1)
        got = wintypes.DWORD()
        k.ReadConsoleOutputCharacterW(h, buf, width * rows, COORD(0, 0), ctypes.byref(got))
        text = buf[:got.value]
        return "\n".join(text[i:i + width].rstrip() for i in range(0, len(text), width)).strip()
    finally:
        k.CloseHandle(h)


facts = {"argv_tail": argv[-2:], "console_window": bool(k.GetConsoleWindow()),
         "stdin_isatty": bool(sys.stdin and sys.stdin.isatty()), "stdout_isatty": bool(sys.stdout and sys.stdout.isatty()),
         "stdin_console_mode_ok": console_mode_ok(-10), "stdout_console_mode_ok": console_mode_ok(-11)}
proc = subprocess.Popen(argv)  # inherits the real console handles: no redirection
try:
    facts["rc"] = proc.wait(timeout)
    facts["timed_out"] = False
except subprocess.TimeoutExpired:
    facts["rc"] = None
    facts["timed_out"] = True
facts["screen"] = read_screen()[-3000:]
if facts["timed_out"]:
    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
with open(out_path, "w", encoding="utf-8") as f:
    json.dump(facts, f)
