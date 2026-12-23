"""Silent zero-deduction background quota refresher using official agy & claude CLIs
inside a hidden Windows ConPTY (or POSIX pty on macOS).

- Antigravity: starts official `agy` headlessly until the statusLine hook updates
  `quota_state.json` (~0.7s, 0 prompts, zero quota deducted).
- Claude: starts official `claude --strict-mcp-config` inside an already-trusted workspace
  (read-only lookup from ~/.claude.json, never modifying trust), sends `/usage`, emulates
  the minimal VT100 screen grid to capture Current session, Current week (all models),
  and Current week (Fable) with zero quota deducted.
"""

from __future__ import annotations

import atexit
import codecs
import ctypes
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from hooks_manager import find_agy_cli, find_claude_cli, find_codex_cli
from i18n import tr
from state_store import DATA_DIR, STATE_PATH, clamp_pct, load_state, parse_timestamp, update_provider_state

if sys.platform == "win32":
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
else:
    kernel32 = None
    _user32 = None

PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESHOWWINDOW = 0x00000001
STARTF_USESTDHANDLES = 0x00000100
SW_HIDE = 0
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
DESKTOP_ALL_ACCESS = 0x000F01FF
HIDDEN_DESKTOP_NAME = "AIUsageBar_HiddenDesk"

# Every 15 minutes agy spawns a detached `agy --bg-updater`, whose `agy --version` child has no
# console to inherit. Windows allocates a new one and, when Windows Terminal is the default
# terminal, hands it off over COM to WindowsTerminal.exe on the user's VISIBLE desktop, so
# lpDesktop / SW_HIDE / CREATE_NO_WINDOW on our side cannot contain it. The probe's job object
# also kills the updater mid-download, so it could never finish an update from here anyway.
# Only the literal "true" works; agy silently ignores "1".
AGY_PROBE_ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}

# Precaution: the /usage probe is killed after a few seconds, too short for a self-update.
CLAUDE_PROBE_ENV = {"DISABLE_AUTOUPDATER": "1"}

REFRESH_LOG_PATH = DATA_DIR / "refresh.log"
REFRESH_LOG_MAX_BYTES = 256 * 1024
HOOK_FRESH_SEC = 90.0  # quota this recent can only come from a CLI hook, not our previous probe
MAX_PROBE_GAP_SEC = 900.0  # always verify with a real probe at least this often


if sys.platform == "win32":
    class _COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", _STARTUPINFOW),
            ("lpAttributeList", wintypes.LPVOID),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    # Configure 64-bit safe Win32 signatures
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
    ]
    kernel32.CreatePipe.restype = wintypes.BOOL

    kernel32.CreatePseudoConsole.argtypes = [
        _COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    kernel32.CreatePseudoConsole.restype = ctypes.c_long

    kernel32.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
    kernel32.ClosePseudoConsole.restype = None

    kernel32.InitializeProcThreadAttributeList.argtypes = [
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.c_size_t)
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL

    kernel32.UpdateProcThreadAttribute.argtypes = [
        wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t,
        wintypes.LPVOID, ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID,
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL

    kernel32.DeleteProcThreadAttributeList.argtypes = [wintypes.LPVOID]
    kernel32.DeleteProcThreadAttributeList.restype = None

    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
        wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL

    kernel32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.PeekNamedPipe.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL

    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL

    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD

    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    kernel32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel32.SetHandleInformation.restype = wintypes.BOOL

    _user32.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
    ]
    _user32.CreateDesktopW.restype = wintypes.HANDLE

    _user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    _user32.CloseDesktop.restype = wintypes.BOOL

    _user32.GetProcessWindowStation.argtypes = []
    _user32.GetProcessWindowStation.restype = wintypes.HANDLE

    _user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    _user32.GetThreadDesktop.restype = wintypes.HANDLE

    _user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    _user32.GetUserObjectInformationW.restype = wintypes.BOOL

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD


_hidden_desk_lock = threading.Lock()
_hidden_desk_handle: Optional[int] = None


def _hidden_desktop_full_name() -> str:
    """Return fully-qualified `WindowStation\\Desktop` name (e.g. `WinSta0\\AIUsageBar_HiddenDesk`)."""
    if sys.platform == "win32" and _user32 is not None:
        try:
            hwsta = _user32.GetProcessWindowStation()
            if hwsta:
                buf = ctypes.create_unicode_buffer(256)
                needed = wintypes.DWORD(0)
                if _user32.GetUserObjectInformationW(hwsta, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                    if buf.value:
                        return f"{buf.value}\\{HIDDEN_DESKTOP_NAME}"
        except Exception:
            pass
    return HIDDEN_DESKTOP_NAME


def _is_on_hidden_desktop() -> bool:
    """Return True if this process/thread is already running on the invisible Win32 Desktop."""
    if sys.platform != "win32" or _user32 is None or kernel32 is None:
        return False
    if os.environ.get("AIUSAGEBAR_HIDDEN_WORKER") == "1":
        return True
    try:
        hdesk = _user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if hdesk:
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD(0)
            # UOI_NAME = 2
            if _user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                return buf.value.lower() == HIDDEN_DESKTOP_NAME.lower()
    except Exception:
        pass
    return False


def _ensure_hidden_desktop() -> Optional[str]:
    """Create/keep an invisible Win32 Desktop so child & grandchild console processes
    (cmd.exe, conhost.exe, git.exe, reg.exe, bash.exe) stay off the user's screen.

    Exception: a descendant that allocates a brand-new visible console can still be handed off
    to Windows Terminal on the interactive desktop (see `AGY_PROBE_ENV`).
    """
    global _hidden_desk_handle
    if sys.platform != "win32" or _user32 is None:
        return None
    full_name = _hidden_desktop_full_name()
    if _is_on_hidden_desktop():
        return full_name
    with _hidden_desk_lock:
        if _hidden_desk_handle:
            return full_name
        try:
            h = _user32.CreateDesktopW(HIDDEN_DESKTOP_NAME, None, None, 0, DESKTOP_ALL_ACCESS, None)
            if h:
                _hidden_desk_handle = int(h)
                return full_name
        except Exception:
            pass
    return None


def _close_hidden_desktop() -> None:
    global _hidden_desk_handle
    if sys.platform != "win32" or _user32 is None:
        return
    with _hidden_desk_lock:
        if _hidden_desk_handle:
            try:
                _user32.CloseDesktop(wintypes.HANDLE(_hidden_desk_handle))
            except Exception:
                pass
            _hidden_desk_handle = None


atexit.register(_close_hidden_desktop)


def _win_env_block(extra_env: Dict[str, str]) -> Any:
    """Build a CreateProcessW Unicode environment block: this process's env plus `extra_env`."""
    env = dict(os.environ)  # keys are already upper-cased on Windows
    env.update({k.upper(): v for k, v in extra_env.items()})
    return ctypes.create_unicode_buffer("".join(f"{k}={env[k]}\0" for k in sorted(env)))


def _posix_env() -> Dict[str, str]:
    """Return environment with common macOS/POSIX CLI bin directories in PATH."""
    env = dict(os.environ)
    extra = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".npm-global" / "bin"),
        str(Path.home() / ".cargo" / "bin"),
    ]
    cur_path = env.get("PATH", "")
    parts = [p for p in cur_path.split(os.pathsep) if p]
    for d in extra:
        if d not in parts:
            parts.append(d)
    env["PATH"] = os.pathsep.join(parts)
    env.setdefault("TERM", "xterm-256color")
    env.setdefault("LANG", "en_US.UTF-8")
    return env


def _run_hidden_capture(cmd_line: str, cwd: Optional[str] = None, timeout: float = 5.0) -> Tuple[int, str]:
    """Run a short CLI command on the isolated hidden Win32 Desktop and capture stdout."""
    if sys.platform != "win32" or kernel32 is None:
        proc = subprocess.run(
            shlex.split(cmd_line),
            cwd=cwd,
            env=_posix_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or ""

    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
        return -1, ""
    # Prevent child from inheriting the read end so EOF arrives cleanly on exit
    kernel32.SetHandleInformation(out_r, 0x00000001, 0)

    si = _STARTUPINFOEXW()
    si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOW)
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    si.StartupInfo.wShowWindow = SW_HIDE
    si.StartupInfo.hStdOutput = out_w
    si.StartupInfo.hStdError = out_w
    hidden_desk = _ensure_hidden_desktop()
    if hidden_desk:
        si.StartupInfo.lpDesktop = hidden_desk

    pi = _PROCESS_INFORMATION()
    hjob = kernel32.CreateJobObjectW(None, None)
    if hjob:
        jinfo = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            hjob, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(jinfo), ctypes.sizeof(jinfo)
        ):
            kernel32.CloseHandle(hjob)
            hjob = None

    cmd_buf = ctypes.create_unicode_buffer(cmd_line)
    ok = kernel32.CreateProcessW(
        None, cmd_buf, None, None, True,
        CREATE_NO_WINDOW | CREATE_SUSPENDED,
        None, cwd, ctypes.byref(si), ctypes.byref(pi),
    )
    kernel32.CloseHandle(out_w)
    if not ok:
        if hjob:
            kernel32.CloseHandle(hjob)
        kernel32.CloseHandle(out_r)
        return -1, ""

    if hjob:
        if not kernel32.AssignProcessToJobObject(hjob, pi.hProcess):
            kernel32.CloseHandle(hjob)
            hjob = None
    kernel32.ResumeThread(pi.hThread)

    chunks: List[bytes] = []
    deadline = time.time() + timeout
    exit_code = -1
    try:
        while time.time() < deadline:
            avail = wintypes.DWORD(0)
            while kernel32.PeekNamedPipe(out_r, None, 0, None, ctypes.byref(avail), None) and avail.value > 0:
                buf = ctypes.create_string_buffer(min(avail.value, 65536))
                read = wintypes.DWORD(0)
                if not kernel32.ReadFile(out_r, buf, len(buf), ctypes.byref(read), None) or read.value == 0:
                    break
                chunks.append(buf.raw[: read.value])
            ec = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(ec)) and ec.value != 259:
                exit_code = int(ec.value)
                # Drain any remaining buffered stdout
                while kernel32.PeekNamedPipe(out_r, None, 0, None, ctypes.byref(avail), None) and avail.value > 0:
                    buf = ctypes.create_string_buffer(min(avail.value, 65536))
                    read = wintypes.DWORD(0)
                    if not kernel32.ReadFile(out_r, buf, len(buf), ctypes.byref(read), None) or read.value == 0:
                        break
                    chunks.append(buf.raw[: read.value])
                break
            time.sleep(0.03)
    finally:
        if hjob:
            kernel32.TerminateJobObject(hjob, 0)
            kernel32.CloseHandle(hjob)
        kernel32.TerminateProcess(pi.hProcess, 0)
        kernel32.WaitForSingleObject(pi.hProcess, 400)
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
        kernel32.CloseHandle(out_r)

    return exit_code, b"".join(chunks).decode("utf-8", errors="replace")


# Minimal VT100 screen grid so Ink TUI cursor-positioned diff redraws merge cleanly
class _VTScreen:
    def __init__(self, cols: int = 120, rows: int = 45) -> None:
        self.cols = cols
        self.rows = rows
        self.grid: List[List[str]] = [[" "] * cols for _ in range(rows)]
        self.r = 0
        self.c = 0
        self._buf = ""

    def feed(self, text: str) -> None:
        s = self._buf + text
        self._buf = ""
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._buf = s[i:]
                    return
                nxt = s[i + 1]
                if nxt == "[":
                    # CSI sequence: \x1b[ params final
                    j = i + 2
                    while j < n and not ("@" <= s[j] <= "~"):
                        j += 1
                    if j >= n:
                        self._buf = s[i:]
                        return
                    params = s[i + 2 : j]
                    cmd = s[j]
                    self._handle_csi(params, cmd)
                    i = j + 1
                    continue
                elif nxt == "]":
                    # OSC sequence terminated by BEL (\x07) or ST (\x1b\\)
                    end_bel = s.find("\x07", i + 2)
                    end_st = s.find("\x1b\\", i + 2)
                    if end_bel == -1 and end_st == -1:
                        self._buf = s[i:]
                        return
                    if end_bel != -1 and (end_st == -1 or end_bel < end_st):
                        i = end_bel + 1
                    else:
                        i = end_st + 2
                    continue
                else:
                    i += 2
                    continue
            elif ch == "\r":
                self.c = 0
            elif ch == "\n":
                self.r = min(self.rows - 1, self.r + 1)
            elif ch == "\b":
                self.c = max(0, self.c - 1)
            elif ch >= " ":
                if 0 <= self.r < self.rows and 0 <= self.c < self.cols:
                    self.grid[self.r][self.c] = ch
                self.c = min(self.cols - 1, self.c + 1)
            i += 1

    def _parse_nums(self, params: str) -> List[int]:
        clean = params.lstrip("?>=!")
        if not clean:
            return []
        out = []
        for part in clean.split(";"):
            try:
                out.append(int(part) if part else 0)
            except ValueError:
                out.append(0)
        return out

    def _handle_csi(self, params: str, cmd: str) -> None:
        if params.startswith("?"):
            return
        nums = self._parse_nums(params)
        if cmd in ("H", "f"):
            row = (nums[0] if len(nums) >= 1 and nums[0] > 0 else 1) - 1
            col = (nums[1] if len(nums) >= 2 and nums[1] > 0 else 1) - 1
            self.r = max(0, min(self.rows - 1, row))
            self.c = max(0, min(self.cols - 1, col))
        elif cmd == "A":
            self.r = max(0, self.r - (nums[0] if nums and nums[0] > 0 else 1))
        elif cmd == "B":
            self.r = min(self.rows - 1, self.r + (nums[0] if nums and nums[0] > 0 else 1))
        elif cmd == "C":
            self.c = min(self.cols - 1, self.c + (nums[0] if nums and nums[0] > 0 else 1))
        elif cmd == "D":
            self.c = max(0, self.c - (nums[0] if nums and nums[0] > 0 else 1))
        elif cmd == "G":
            col = (nums[0] if nums and nums[0] > 0 else 1) - 1
            self.c = max(0, min(self.cols - 1, col))
        elif cmd == "J":
            mode = nums[0] if nums else 0
            if mode == 2:
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
            elif mode == 0:
                for c in range(self.c, self.cols):
                    self.grid[self.r][c] = " "
                for r in range(self.r + 1, self.rows):
                    self.grid[r] = [" "] * self.cols
        elif cmd == "K":
            mode = nums[0] if nums else 0
            if mode == 0:
                for c in range(self.c, self.cols):
                    self.grid[self.r][c] = " "
            elif mode == 1:
                for c in range(0, self.c + 1):
                    self.grid[self.r][c] = " "
            elif mode == 2:
                self.grid[self.r] = [" "] * self.cols

    def text(self) -> str:
        return "\n".join("".join(row).rstrip() for row in self.grid)


def _spawn_posix_pty(
    cmd_line: str,
    cwd: str,
    cols: int,
    rows: int,
    timeout: float,
    on_tick: Callable[[_VTScreen, float, Callable[[bytes], None]], bool],
    extra_env: Optional[Dict[str, str]] = None,
) -> _VTScreen:
    """POSIX (macOS / Linux) pseudo-terminal runner using pty.openpty + subprocess.Popen.

    Avoids raw pty.fork() inside multi-threaded macOS Cocoa/Tk GUI processes and
    reaps the child process reliably without leaking zombies.
    """
    import fcntl
    import pty
    import select
    import signal
    import struct
    import termios

    argv = shlex.split(cmd_line)
    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        pass

    env = {**_posix_env(), **(extra_env or {})}
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        try:
            os.close(master_fd)
        except OSError:
            pass
        raise
    finally:
        try:
            os.close(slave_fd)
        except OSError:
            pass

    def send_bytes(data: bytes) -> None:
        try:
            os.write(master_fd, data)
        except OSError:
            pass

    screen = _VTScreen(cols=cols, rows=rows)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    start = time.time()
    try:
        while time.time() - start < timeout:
            rlist, _, _ = select.select([master_fd], [], [], 0.08)
            if rlist:
                try:
                    raw_chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not raw_chunk:
                    break
                if b"\x1b[6n" in raw_chunk:
                    send_bytes(b"\x1b[1;1R")
                decoded = decoder.decode(raw_chunk, final=False)
                if decoded:
                    screen.feed(decoded)
            if on_tick(screen, time.time() - start, send_bytes):
                break
            if proc.poll() is not None:
                break
        tail = decoder.decode(b"", final=True)
        if tail:
            screen.feed(tail)
    finally:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass

    return screen


def _spawn_conpty(
    cmd_line: str,
    cwd: str,
    cols: int,
    rows: int,
    timeout: float,
    on_tick: Callable[[_VTScreen, float, Callable[[bytes], None]], bool],
    extra_env: Optional[Dict[str, str]] = None,
) -> _VTScreen:
    """Run a CLI inside a hidden PTY (Windows ConPTY or macOS/POSIX pty)."""
    if sys.platform != "win32":
        return _spawn_posix_pty(cmd_line, cwd, cols, rows, timeout, on_tick, extra_env)
    in_r, in_w = wintypes.HANDLE(), wintypes.HANDLE()
    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    if not kernel32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), ctypes.byref(sa), 0):
        raise OSError("CreatePipe(in) failed")
    if not kernel32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), ctypes.byref(sa), 0):
        kernel32.CloseHandle(in_r)
        kernel32.CloseHandle(in_w)
        raise OSError("CreatePipe(out) failed")

    hpc = wintypes.HANDLE()
    hr = kernel32.CreatePseudoConsole(_COORD(cols, rows), in_r, out_w, 0, ctypes.byref(hpc))
    kernel32.CloseHandle(in_r)
    kernel32.CloseHandle(out_w)
    if hr != 0:
        kernel32.CloseHandle(in_w)
        kernel32.CloseHandle(out_r)
        raise OSError(f"CreatePseudoConsole failed: {hr}")

    attr_size = ctypes.c_size_t(0)
    kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_buf = ctypes.create_string_buffer(attr_size.value)
    kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size))
    kernel32.UpdateProcThreadAttribute(
        attr_buf, 0, PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
        hpc.value, ctypes.sizeof(wintypes.HANDLE), None, None,
    )

    si = _STARTUPINFOEXW()
    si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
    # CRITICAL on Windows 11 GUI apps:
    # 1. Assign an isolated invisible Win32 Desktop (`lpDesktop`) so ALL child AND grandchild
    #    console processes (cmd.exe, conhost.exe, git.exe, reg.exe, bash.exe, node.exe) are
    #    kernel-isolated from the user's interactive Desktop and can NEVER flash on screen.
    # 2. Also set STARTF_USESHOWWINDOW + SW_HIDE as a secondary fallback.
    hidden_desk = _ensure_hidden_desktop()
    if hidden_desk:
        si.StartupInfo.lpDesktop = hidden_desk
    si.StartupInfo.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW
    si.StartupInfo.wShowWindow = SW_HIDE
    si.lpAttributeList = ctypes.addressof(attr_buf)
    pi = _PROCESS_INFORMATION()

    hjob = kernel32.CreateJobObjectW(None, None)
    if hjob:
        jinfo = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        jinfo.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            hjob, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(jinfo), ctypes.sizeof(jinfo)
        ):
            kernel32.CloseHandle(hjob)
            hjob = None

    cmd_buf = ctypes.create_unicode_buffer(cmd_line)
    env_block = _win_env_block(extra_env) if extra_env else None
    ok = kernel32.CreateProcessW(
        None, cmd_buf, None, None, False,
        EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT,
        env_block, cwd, ctypes.byref(si), ctypes.byref(pi),
    )
    if not ok:
        if hjob:
            kernel32.CloseHandle(hjob)
        kernel32.ClosePseudoConsole(hpc)
        kernel32.DeleteProcThreadAttributeList(attr_buf)
        kernel32.CloseHandle(in_w)
        kernel32.CloseHandle(out_r)
        raise OSError(f"CreateProcessW failed: {ctypes.GetLastError()}")

    if hjob:
        # Nested jobs are supported on Win8+; ignore failure gracefully and still resume
        if not kernel32.AssignProcessToJobObject(hjob, pi.hProcess):
            kernel32.CloseHandle(hjob)
            hjob = None
    kernel32.ResumeThread(pi.hThread)

    def send_bytes(data: bytes) -> None:
        written = wintypes.DWORD(0)
        kernel32.WriteFile(in_w, data, len(data), ctypes.byref(written), None)

    screen = _VTScreen(cols=cols, rows=rows)
    start = time.time()
    try:
        while time.time() - start < timeout:
            avail = wintypes.DWORD(0)
            while kernel32.PeekNamedPipe(out_r, None, 0, None, ctypes.byref(avail), None) and avail.value > 0:
                buf = ctypes.create_string_buffer(min(avail.value, 65536))
                read = wintypes.DWORD(0)
                if not kernel32.ReadFile(out_r, buf, len(buf), ctypes.byref(read), None) or read.value == 0:
                    break
                raw_chunk = buf.raw[: read.value]
                if b"\x1b[6n" in raw_chunk:
                    send_bytes(b"\x1b[1;1R")
                screen.feed(raw_chunk.decode("utf-8", errors="replace"))

            if on_tick(screen, time.time() - start, send_bytes):
                break

            ec = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(ec)) and ec.value != 259:
                break
            time.sleep(0.08)
    finally:
        if hjob:
            kernel32.TerminateJobObject(hjob, 0)
            kernel32.CloseHandle(hjob)
        kernel32.TerminateProcess(pi.hProcess, 0)
        kernel32.WaitForSingleObject(pi.hProcess, 600)
        kernel32.ClosePseudoConsole(hpc)
        kernel32.DeleteProcThreadAttributeList(attr_buf)
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
        kernel32.CloseHandle(in_w)
        kernel32.CloseHandle(out_r)

    return screen


# ------------------------------------------------------------------ Antigravity silent refresh
def _snapshot_agy_logs() -> tuple[Path, set[str]]:
    log_dir = Path.home() / ".gemini" / "antigravity-cli" / "log"
    if not log_dir.exists():
        return log_dir, set()
    try:
        return log_dir, {p.name for p in log_dir.glob("cli-*.log")}
    except OSError:
        return log_dir, set()


def _cleanup_new_agy_logs(log_dir: Path, before_names: set[str]) -> None:
    if not log_dir.exists():
        return
    try:
        new_files = [p for p in log_dir.glob("cli-*.log") if p.name not in before_names]
    except OSError:
        return
    for p in new_files:
        for _ in range(3):
            try:
                p.unlink(missing_ok=True)
                break
            except OSError:
                time.sleep(0.08)


def refresh_antigravity_silent(timeout: float = 15.0, lang: str = "ko") -> Tuple[bool, str]:
    agy_exe = find_agy_cli()
    if not agy_exe:
        return False, tr(lang, "ref_agy_missing")

    prev_state = load_state()
    prev_agy = prev_state.get("antigravity") or {}
    prev_qts = float(prev_agy.get("quota_updated_at") or prev_agy.get("updated_at") or 0.0)
    flags: Dict[str, Any] = {
        "first_update_at": None,
        "seen_ts": prev_qts,
    }

    def _on_tick(_scr: _VTScreen, elapsed: float, _send: Callable[[bytes], None]) -> bool:
        cur = load_state()
        cur_agy = cur.get("antigravity") or {}
        cur_qts = float(cur_agy.get("quota_updated_at") or 0.0)

        # Wait until agy completes login & server quota reload (quota_updated_at only bumps
        # when real quota buckets are received, never on the empty pre-login startup tick).
        # Do NOT blindly send `/usage` mid-startup because it can disrupt boot/news banners.
        if cur_qts > flags["seen_ts"]:
            flags["seen_ts"] = cur_qts
            if flags["first_update_at"] is None:
                flags["first_update_at"] = elapsed

        # Give 1.0s settle window after first quota update in case a second fresh fetch lands
        if flags["first_update_at"] is not None and (elapsed - flags["first_update_at"]) >= 1.0:
            return True
        return False

    log_dir, logs_before = _snapshot_agy_logs()
    scr: Optional[_VTScreen] = None
    try:
        scr = _spawn_conpty(f'"{agy_exe}"', str(Path.home()), 100, 30, timeout, _on_tick, extra_env=AGY_PROBE_ENV)
    except Exception as exc:
        return False, tr(lang, "ref_agy_err", exc=exc)
    finally:
        _cleanup_new_agy_logs(log_dir, logs_before)

    after = load_state()
    after_agy = after.get("antigravity") or {}
    after_qts = float(after_agy.get("quota_updated_at") or 0.0)
    if after_qts > prev_qts or flags["seen_ts"] > prev_qts:
        return True, tr(lang, "ref_agy_ok")

    if scr is not None:
        low = scr.text().lower()
        # Only report login required when the screen clearly shows an unauthenticated sign-in
        # prompt and does NOT already display a signed-in user email or plan header.
        has_signed_in_header = ("@" in low) or ("google ai" in low) or ("gemini " in low)
        if not has_signed_in_header and any(
            k in low for k in ("sign in with google", "press enter to sign in", "not logged in", "authenticate with google")
        ):
            return False, tr(lang, "ref_agy_login")
    return False, tr(lang, "ref_agy_timeout")


# ------------------------------------------------------------------ Claude /usage silent refresh
def _find_trusted_claude_cwd() -> Optional[str]:
    """Read-only lookup of a directory already trusted by the user in ~/.claude.json."""
    cfg_path = Path.home() / ".claude.json"
    if not cfg_path.exists():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return None
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return None

    # Claude Code v2.1+ stores normalized forward-slash paths; prefer normal user dirs over Windows system dirs
    fwd_candidates: List[str] = []
    other_candidates: List[str] = []
    sys_fallback: List[str] = []
    for k, v in projects.items():
        if not isinstance(v, dict) or not v.get("hasTrustDialogAccepted"):
            continue
        p = Path(k)
        if not p.exists() or not p.is_dir():
            continue
        low_p = str(p).lower().replace("/", "\\")
        if low_p.startswith(("c:\\windows", "c:\\program files")):
            sys_fallback.append(str(p))
        elif "/" in k:
            fwd_candidates.append(str(p))
        else:
            other_candidates.append(str(p))

    if fwd_candidates:
        return fwd_candidates[0]
    if other_candidates:
        return other_candidates[0]
    if sys_fallback:
        return sys_fallback[0]
    return None


_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_claude_reset_string(text: str, now_dt: Optional[datetime] = None) -> Optional[float]:
    """Parse strings like 'Resets 7:10pm (Asia/Seoul)', 'Resets Nov 19, 3am (Asia/Seoul)',
    or 'Resets Nov 26 at 2:59am (Asia/Seoul)'.
    """
    if now_dt is None:
        now_dt = datetime.now()
    s = text.strip()

    # Format 1: "Nov 19, 3am", "Nov 19, 3:30pm", "Nov 26 at 2:59am", "Nov 26, 2026 at 3am"
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})"
        r"(?:,?\s+(\d{4}))?"
        r"(?:\s*,|\s+at)?\s+"
        r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b",
        s,
        re.IGNORECASE,
    )
    if m:
        mon = _MONTHS[m.group(1)[:3].lower()]
        day = int(m.group(2))
        explicit_year = int(m.group(3)) if m.group(3) else None
        hr = int(m.group(4))
        mn = int(m.group(5) or 0)
        ampm = m.group(6).lower()
        if ampm == "pm" and hr != 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        year = explicit_year if explicit_year is not None else now_dt.year
        try:
            dt = datetime(year, mon, day, hr, mn)
        except ValueError:
            return None
        # Handle Dec -> Jan year rollover when year is omitted
        if explicit_year is None and (dt - now_dt).total_seconds() < -30 * 86400:
            try:
                dt = datetime(year + 1, mon, day, hr, mn)
            except ValueError:
                return None
        return dt.timestamp()

    # Format 2: "7:10pm" or "3am" (today or tomorrow)
    m2 = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", s, re.IGNORECASE)
    if m2:
        hr = int(m2.group(1))
        mn = int(m2.group(2) or 0)
        ampm = m2.group(3).lower()
        if ampm == "pm" and hr != 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        dt = now_dt.replace(hour=hr, minute=mn, second=0, microsecond=0)
        if dt <= now_dt:
            dt += timedelta(days=1)
        return dt.timestamp()

    return None


def parse_claude_usage_screen(screen_text: str, now: Optional[float] = None) -> Dict[str, Any]:
    """Extract session_5h, weekly, and weekly_fable buckets from Claude `/usage` TUI text."""
    if now is None:
        now = time.time()
    now_dt = datetime.fromtimestamp(now)

    lines = [ln.strip() for ln in screen_text.splitlines() if ln.strip()]
    result: Dict[str, Any] = {}
    current_section: Optional[str] = None

    for ln in lines:
        low = ln.lower()
        if "current session" in low:
            current_section = "session_5h"
            result.setdefault(current_section, {})
            continue
        if "current week" in low and "all models" in low:
            current_section = "weekly"
            result.setdefault(current_section, {})
            continue
        if "current week" in low and "fable" in low:
            current_section = "weekly_fable"
            result.setdefault(current_section, {})
            continue
        if "current week" in low and ("sonnet" in low or "opus" in low):
            current_section = None
            continue
        if "usage credits" in low or "what's contributing" in low:
            current_section = None
            continue

        if current_section is None:
            continue

        m_pct = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%\s*used", ln, re.IGNORECASE)
        if m_pct:
            used = clamp_pct(float(m_pct.group(1)))
            if used is not None:
                result[current_section]["used_pct"] = used
                result[current_section]["remaining_pct"] = clamp_pct(100.0 - used)
            continue

        if "reset" in low:
            ts = parse_claude_reset_string(ln, now_dt=now_dt)
            if ts is not None:
                result[current_section]["resets_at"] = ts

    # Keep only valid buckets that have remaining_pct
    cleaned: Dict[str, Any] = {}
    for k, v in result.items():
        if isinstance(v, dict) and v.get("remaining_pct") is not None:
            v.setdefault("resets_at", None)
            cleaned[k] = v
    return cleaned


def _ensure_claude_probe_settings() -> Optional[Path]:
    """Write a minimal settings override file disabling user hooks, plugins, and statusLine
    during silent `/usage` polling so background refreshes stay lightweight and never fire hooks.
    """
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe_path = DATA_DIR / ".claude_probe_settings.json"
        payload = json.dumps(
            {
                "disableAllHooks": True,
                "enabledPlugins": {},
                "statusLine": {"type": "command", "command": ""},
            },
            separators=(",", ":"),
        )
        if not probe_path.exists() or probe_path.read_text(encoding="utf-8", errors="ignore") != payload:
            probe_path.write_text(payload, encoding="utf-8")
        return probe_path
    except Exception:
        return None


def _check_claude_auth_status(claude_exe: str) -> Optional[bool]:
    """Fast 0.2s zero-ConPTY check via official `claude auth status` on hidden desktop.

    Returns:
      False -> definitively logged out or non-subscription API key only (skip ConPTY)
      True  -> logged in
      None  -> indeterminate (older CLI without `auth status`, fall through to /usage)
    """
    try:
        _rc, raw_out = _run_hidden_capture(f'"{claude_exe}" auth status', timeout=5.0)
        raw = (raw_out or "").strip()
        if raw.startswith("{"):
            info = json.loads(raw)
            if isinstance(info, dict) and "loggedIn" in info:
                if not info.get("loggedIn"):
                    return False
                if str(info.get("authMethod") or "").lower() in ("apikey", "api_key", "none"):
                    return False
                return True
    except Exception:
        pass
    return None


def refresh_claude_silent(timeout: float = 13.0, lang: str = "ko") -> Tuple[bool, str]:
    claude_exe = find_claude_cli()
    if not claude_exe:
        return False, tr(lang, "ref_cld_missing")

    # Fast zero-ConPTY auth check: avoids wasting 13s or spawning ConPTY when logged out
    if _check_claude_auth_status(claude_exe) is False:
        return False, tr(lang, "ref_cld_login")

    cwd = _find_trusted_claude_cwd()
    if not cwd:
        return False, tr(lang, "ref_cld_trust")

    def _run_usage_probe(cmd_line: str) -> _VTScreen:
        state_flags: Dict[str, Any] = {
            "ready_at": None,
            "sent_cmd": False,
            "sent_enter1": False,
            "sent_enter2": False,
            "saw_refreshing": False,
            "finished_at": None,
        }

        def _on_tick(scr: _VTScreen, elapsed: float, send: Callable[[bytes], None]) -> bool:
            txt = scr.text()
            low = txt.lower()
            if "unknown option" in low or "folder isn't trusted" in low or "quick safety check" in low:
                return True
            if "api usage billing" in low or "not logged in" in low or "choose the text style" in low:
                return True

            if state_flags["ready_at"] is None:
                if "❯" in txt or "claude code" in low or elapsed >= 4.0:
                    state_flags["ready_at"] = elapsed

            ra = state_flags["ready_at"]
            if ra is not None:
                since = elapsed - ra
                if not state_flags["sent_cmd"] and since >= 0.7:
                    state_flags["sent_cmd"] = True
                    send(b"/usage")
                if state_flags["sent_cmd"] and not state_flags["sent_enter1"] and since >= 1.3:
                    state_flags["sent_enter1"] = True
                    send(b"\r")
                if state_flags["sent_enter1"] and not state_flags["sent_enter2"] and since >= 2.0:
                    state_flags["sent_enter2"] = True
                    send(b"\r")

                if state_flags["sent_enter1"]:
                    if "refreshing usage" in low:
                        state_flags["saw_refreshing"] = True
                    has_data = ("current session" in low and "current week" in low and "% used" in low)
                    still_refreshing = "refreshing usage" in low
                    # Claude Code v2.1.330+ renders "Session / Estimated cost" ABOVE "Current session/week",
                    # so only treat it as API-only billing if no quota sections appear after waiting.
                    if (
                        "estimated cost:" in low
                        and "current week" not in low
                        and "current session" not in low
                        and not still_refreshing
                        and since >= 6.0
                    ):
                        return True
                    if has_data and not still_refreshing and (state_flags["saw_refreshing"] or since >= 5.2):
                        if state_flags["finished_at"] is None:
                            state_flags["finished_at"] = elapsed
                        elif elapsed - state_flags["finished_at"] >= 0.6:
                            return True
            return False

        return _spawn_conpty(cmd_line, cwd, 120, 45, timeout, _on_tick, extra_env=CLAUDE_PROBE_ENV)

    probe_cfg = _ensure_claude_probe_settings()
    if probe_cfg is not None:
        primary_cmd = (
            f'"{claude_exe}" --strict-mcp-config --setting-sources "" '
            f'--settings "{probe_cfg}"'
        )
    else:
        primary_cmd = f'"{claude_exe}" --strict-mcp-config'

    try:
        scr = _run_usage_probe(primary_cmd)
        # Backwards-compatible fallback for older Claude Code versions without new flags
        low_out = scr.text().lower()
        if "unknown option" in low_out or "only works with" in low_out:
            scr = _run_usage_probe(f'"{claude_exe}" --strict-mcp-config')
    except Exception as exc:
        return False, tr(lang, "ref_cld_err", exc=exc)

    now = time.time()
    screen_text = scr.text()
    parsed = parse_claude_usage_screen(screen_text, now=now)
    if not parsed:
        low = screen_text.lower()
        if "folder isn't trusted" in low or "quick safety check" in low:
            return False, tr(lang, "ref_cld_trust_once")
        if any(
            k in low
            for k in (
                "api usage billing",
                "not logged in",
                "credit balance",
                "sign in",
                "api key",
                "login method",
                "choose the text style",
                "let's get started",
            )
        ) or ("estimated cost:" in low and "current week" not in low and "current session" not in low):
            return False, tr(lang, "ref_cld_login")
        return False, tr(lang, "ref_cld_timeout")

    patch: Dict[str, Any] = {
        "source": "claude_usage_auto",
        "updated_at": now,
        "quota_updated_at": now,
    }
    patch.update(parsed)
    update_provider_state("claude", patch)
    return True, tr(lang, "ref_cld_ok")


# ------------------------------------------------------------------ Codex silent refresh
def _parse_codex_window(obj: Any, now: float) -> Optional[Tuple[int, Dict[str, Any]]]:
    if not isinstance(obj, dict):
        return None
    used_raw = obj.get("usedPercent")
    if used_raw is None:
        used_raw = obj.get("used_percent")
    used = clamp_pct(used_raw)
    if used is None:
        return None
    rem = clamp_pct(100.0 - used)

    win_raw = obj.get("windowDurationMins")
    if win_raw is None:
        win_raw = obj.get("window_minutes")
    try:
        win_mins = int(win_raw) if win_raw is not None else 0
    except (TypeError, ValueError):
        win_mins = 0

    resets_at = parse_timestamp(
        obj.get("resetsAt") if obj.get("resetsAt") is not None else obj.get("resets_at"),
        fallback_in_seconds=obj.get("resetsInSeconds") or obj.get("resets_in_seconds"),
        now=now,
    )
    return win_mins, {
        "used_pct": used,
        "remaining_pct": rem,
        "resets_at": resets_at,
    }


def parse_codex_rate_limits(rl: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """Parse Codex `rateLimits` (app-server or rollout JSONL schema) into weekly & session_5h."""
    if now is None:
        now = time.time()
    if not isinstance(rl, dict):
        return {}

    out: Dict[str, Any] = {}
    plan = rl.get("planType") or rl.get("plan_type")
    if plan:
        out["plan_tier"] = str(plan)

    for key in ("primary", "secondary"):
        parsed = _parse_codex_window(rl.get(key), now)
        if parsed is None:
            continue
        win_mins, bucket = parsed
        if win_mins >= 1440:
            out["weekly"] = bucket
        elif win_mins > 0:
            out["session_5h"] = bucket
        elif key == "secondary":
            out["weekly"] = bucket
        else:
            out["session_5h"] = bucket

    return out


def read_latest_codex_session_limits(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Read the newest non-empty `rate_limits` entry from ~/.codex/sessions/**/*.jsonl."""
    if now is None:
        now = time.time()
    sessions_dir = Path.home() / ".codex" / "sessions"
    if not sessions_dir.exists():
        return None

    files = sorted(
        sessions_dir.rglob("*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in files[:5]:
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw_line in reversed(lines):
            if "rate_limits" not in raw_line:
                continue
            try:
                obj = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            rl = (obj.get("payload") or {}).get("rate_limits") if isinstance(obj.get("payload"), dict) else None
            if rl is None:
                rl = obj.get("rate_limits")
            parsed = parse_codex_rate_limits(rl, now=now)
            if parsed.get("weekly") or parsed.get("session_5h"):
                parsed["source"] = "codex_session_log"
                parsed["updated_at"] = path.stat().st_mtime
                return parsed
    return None


def _query_codex_app_server(codex_exe: str, timeout: float = 6.5) -> Optional[Dict[str, Any]]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
    if codex_exe.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd.exe", "/c", codex_exe, "app-server"]
    else:
        cmd = [codex_exe, "app-server"]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=None if sys.platform == "win32" else _posix_env(),
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        startupinfo=startupinfo,
    )
    line_q: queue.Queue[Optional[str]] = queue.Queue()

    def _reader() -> None:
        try:
            assert proc.stdout is not None
            for ln in proc.stdout:
                line_q.put(ln)
        except Exception:
            pass
        finally:
            line_q.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    try:
        assert proc.stdin is not None
        reqs = [
            {"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "AIUsageBar", "version": "1.8.10"}}},
            {"method": "initialized", "params": {}},
            {"method": "account/rateLimits/read", "id": 2, "params": {}},
        ]
        for r in reqs:
            proc.stdin.write(json.dumps(r) + "\n")
        proc.stdin.flush()

        deadline = time.time() + timeout
        while time.time() < deadline:
            rem = max(0.05, deadline - time.time())
            try:
                ln = line_q.get(timeout=min(0.25, rem))
            except queue.Empty:
                continue
            if ln is None:
                break
            ln = ln.strip()
            if not ln:
                continue
            try:
                msg = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 2 and isinstance(msg.get("result"), dict):
                res = msg["result"]
                rl = res.get("rateLimits")
                if not isinstance(rl, dict) and isinstance(res.get("rateLimitsByLimitId"), dict):
                    by_id = res["rateLimitsByLimitId"]
                    rl = by_id.get("codex") or (next(iter(by_id.values())) if by_id else None)
                now = time.time()
                parsed = parse_codex_rate_limits(rl, now=now)
                if parsed.get("weekly") or parsed.get("session_5h"):
                    parsed["source"] = "codex_app_server"
                    parsed["updated_at"] = now
                    return parsed
                return None
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    return None


def refresh_codex_silent(timeout: float = 7.0, lang: str = "ko") -> Tuple[bool, str]:
    now = time.time()
    codex_exe = find_codex_cli()
    if codex_exe:
        try:
            live = _query_codex_app_server(codex_exe, timeout=timeout)
            if live:
                update_provider_state("codex", live)
                return True, tr(lang, "ref_cdx_ok")
        except Exception:
            pass

    fallback = read_latest_codex_session_limits(now=now)
    if fallback:
        update_provider_state("codex", fallback)
        return True, tr(lang, "ref_cdx_log_ok")

    return False, tr(lang, "ref_cdx_missing")


def log_refresh(message: str) -> None:
    """Append one line to refresh.log, keeping the newest half once it outgrows its cap."""
    try:
        REFRESH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if REFRESH_LOG_PATH.exists() and REFRESH_LOG_PATH.stat().st_size >= REFRESH_LOG_MAX_BYTES:
            tail = REFRESH_LOG_PATH.read_bytes()[-REFRESH_LOG_MAX_BYTES // 2:]
            REFRESH_LOG_PATH.write_bytes(tail.partition(b"\n")[2])
        with open(REFRESH_LOG_PATH, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")
    except OSError:
        pass


def providers_due_for_probe(
    providers: List[str],
    state: Dict[str, Any],
    last_probe_at: Dict[str, float],
    interval_sec: float,
    now: float,
) -> List[str]:
    """Drop providers whose CLI statusLine hook has just pushed live quota.

    Probing those again would only start dozens of short-lived processes for the same numbers.
    """
    fresh_sec = min(HOOK_FRESH_SEC, interval_sec / 2.0)
    due: List[str] = []
    for prov in providers:
        age = now - float((state.get(prov) or {}).get("quota_updated_at") or 0.0)
        probed_recently = now - last_probe_at.get(prov, 0.0) < MAX_PROBE_GAP_SEC
        if not (0.0 <= age < fresh_sec and probed_recently):
            due.append(prov)
    return due


def _refresh_all_in_process(
    enabled_providers: Optional[List[str]] = None,
    lang: str = "ko",
) -> Dict[str, Tuple[bool, str]]:
    targets = set(enabled_providers or ["antigravity", "claude"])
    probes = {
        "antigravity": refresh_antigravity_silent,
        "claude": refresh_claude_silent,
        "codex": refresh_codex_silent,
    }
    results: Dict[str, Tuple[bool, str]] = {}
    for prov, probe in probes.items():
        if prov not in targets:
            continue
        start = time.monotonic()
        try:
            ok, msg = results[prov] = probe(lang=lang)
        except Exception as exc:
            log_refresh(f"{prov} CRASH {time.monotonic() - start:.1f}s {type(exc).__name__}: {exc}")
            raise
        log_refresh(f"{prov} {'ok' if ok else 'FAIL'} {time.monotonic() - start:.1f}s {msg}")
    return results


def _refresh_all_via_hidden_worker(
    enabled_providers: List[str],
    lang: str = "ko",
) -> Optional[Dict[str, Tuple[bool, str]]]:
    """Run all Windows CLI probes inside a dedicated subprocess born on `AIUsageBar_HiddenDesk`.

    Why this is necessary on Windows 11:
      `CreatePseudoConsole()` spawns `conhost.exe` inheriting the CALLING PROCESS's PEB
      Desktop (`WinSta0\\Default`), even when `CreateProcessW` sets `lpDesktop` on the child
      or `SetThreadDesktop` is called on a worker thread. Launching a lightweight worker
      subprocess with `lpDesktop = AIUsageBar_HiddenDesk` sets the worker's PEB Desktop
      before `CreatePseudoConsole()` is ever called, isolating 100% of `conhost.exe`,
      `PseudoConsoleWindow`, `cmd.exe`, and grandchild consoles off the interactive desktop.
    """
    if sys.platform != "win32" or not _ensure_hidden_desktop():
        return None

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out_path = DATA_DIR / f".refresh_worker_{os.getpid()}_{threading.get_ident()}.json"
    prov_csv = ",".join(enabled_providers)
    safe_lang = "en" if str(lang).lower() == "en" else "ko"

    if getattr(sys, "frozen", False):
        cmd_line = (
            f'"{sys.executable}" --refresh-worker '
            f'--lang {safe_lang} --providers {prov_csv} --out "{out_path}"'
        )
    else:
        entry_script = Path(__file__).resolve().parent / "hud_app.py"
        if not entry_script.exists():
            entry_script = Path(__file__).resolve()
        cmd_line = (
            f'"{sys.executable}" "{entry_script}" --refresh-worker '
            f'--lang {safe_lang} --providers {prov_csv} --out "{out_path}"'
        )

    # Budget enough time for sequential probes (agy 15s + claude 13s + codex 7s + margin)
    timeout_sec = max(24.0, 16.0 * max(1, len(enabled_providers)) + 6.0)
    try:
        out_path.unlink(missing_ok=True)
    except OSError:
        pass

    try:
        _rc, _stdout = _run_hidden_capture(cmd_line, cwd=str(DATA_DIR), timeout=timeout_sec)
        if out_path.exists():
            raw = out_path.read_text(encoding="utf-8", errors="replace").strip()
            if raw:
                data = json.loads(raw)
                if isinstance(data, dict):
                    parsed: Dict[str, Tuple[bool, str]] = {}
                    for k, v in data.items():
                        if isinstance(v, list) and len(v) >= 2:
                            parsed[str(k)] = (bool(v[0]), str(v[1]))
                    if parsed:
                        return parsed
        log_refresh(f"worker FAIL no result (exit code {_rc})")
    except Exception as exc:
        log_refresh(f"worker CRASH {type(exc).__name__}: {exc}")
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
    return None


def run_refresh_worker_cli(argv: List[str]) -> int:
    """Entry point for `--refresh-worker` subprocess running on `AIUsageBar_HiddenDesk`."""
    os.environ["AIUSAGEBAR_HIDDEN_WORKER"] = "1"
    lang = "ko"
    providers: List[str] = ["antigravity", "claude"]
    out_file: Optional[Path] = None

    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--lang" and i + 1 < len(argv):
            lang = argv[i + 1]
            i += 2
        elif tok == "--providers" and i + 1 < len(argv):
            providers = [p.strip() for p in argv[i + 1].split(",") if p.strip()]
            i += 2
        elif tok == "--out" and i + 1 < len(argv):
            out_file = Path(argv[i + 1])
            i += 2
        else:
            i += 1

    results = _refresh_all_in_process(providers, lang=lang)
    payload = json.dumps({k: [bool(v[0]), str(v[1])] for k, v in results.items()}, ensure_ascii=False)
    if out_file is not None:
        try:
            out_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_file.with_suffix(".tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(out_file)
        except OSError:
            pass
    else:
        try:
            print(payload)
        except Exception:
            pass
    return 0


def refresh_all_silent(enabled_providers: Optional[List[str]] = None, lang: str = "ko") -> Dict[str, Tuple[bool, str]]:
    targets = list(enabled_providers or ["antigravity", "claude"])
    if sys.platform == "win32" and not _is_on_hidden_desktop():
        if _ensure_hidden_desktop():
            isolated = _refresh_all_via_hidden_worker(targets, lang=lang)
            if isolated is not None:
                return isolated
            # Never fall back to in-process ConPTY on the interactive desktop if hidden desktop
            # is available — return soft timeout instead of risking any console flash.
            return {p: (False, tr(lang, "ref_agy_timeout") if p == "antigravity" else tr(lang, "ref_cld_timeout")) for p in targets}
    return _refresh_all_in_process(targets, lang=lang)


if __name__ == "__main__" and "--refresh-worker" in sys.argv:
    raise SystemExit(run_refresh_worker_cli(sys.argv[1:]))
