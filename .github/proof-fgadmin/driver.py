"""Real-runner proof: a manually elevated foreground ``gateway run`` keeps its token across a
messaging ``/restart`` (TEMPORARY; never merges).

Regression from #165444: the detached restart watcher's ``gateway restart`` spawns a detached
(``HERMES_GATEWAY_DETACHED=1``) gateway under the elevated token it inherited, and
``exit_if_handed_to_shell`` then hands that replacement to the desktop shell's filtered token. The
user's explicit admin launch is lost on every ``/restart``.

Legs (desktop shell staged as THIS user's filtered (normal) shell in this session, as on a UAC box):
  N_fg_restart   normal foreground ``gateway run`` + messaging /restart       -> replacement normal
  F_fg_restart   admin  foreground ``gateway run`` + messaging /restart       -> replacement ELEVATED, same user
                 (+ the normal "Desktop" client refuses that elevated gateway: gateway_elevated)
  S_admin_start  ``hermes gateway start`` from the admin session             -> observed (see EXPECT)
  S_normal_start ``hermes gateway start`` from a normal window               -> normal
  L_logon_task   installed logon task (schtasks /Run)                         -> normal
  F_fg_restart_task  F_fg_restart again with the logon task installed (restart routes through the task)
  Each messaging-restart leg sends TWO consecutive /restart messages.
  S_admin_start_console  admin `gateway start` from a real interactive console -> ELEVATED (head only), no prompt
  R_admin[_console]_restart_of_normal    admin CLI restart (captured / real console) of a normal gateway -> normal
  R_admin[_console]_restart_of_admin_fg  admin CLI restart of an admin foreground run -> ELEVATED (head only)
  Z_admin_restart_of_normal_no_shell     LAST: normal gateway, staged shell withdrawn, admin CLI restart
                 -> no admin replacement serves (refusal or a normal replacement both pass)

Every leg prints one ``RESULT {json}`` line with raw token facts and a contract verdict.
The messaging platform is the chaos-suite fake adapter loaded as a REAL user plugin; /restart is a
real inbound message handled by the real slash-command path.
"""
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
import winreg
from ctypes import wintypes
from pathlib import Path

REPO = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
sys.path.insert(0, str(REPO))
SIDE = sys.argv[1]
HERE = Path(__file__).resolve().parent
HOME = Path(os.environ["HERMES_HOME"])
OUT = Path(os.environ["RUNNER_TEMP"]) / "proof-fgadmin"
OUT.mkdir(parents=True, exist_ok=True)
PY = sys.executable

# The approved contract, judged on HEAD (parent may edit). Keys are observed facts of each leg.
_ELEV_KEEP = {"original_elevated": True, "replacement_elevated": True, "replacement2_elevated": True,
              "replacements_same_user": True, "normal_client_refused": True, "normal_client_refused_after": True}
EXPECT = {
    "N_fg_restart": {"original_elevated": False, "replacement_elevated": False, "replacement2_elevated": False,
                     "replacements_same_user": True},
    "F_fg_restart": dict(_ELEV_KEEP),
    "S_admin_start": {"gateway_elevated": False, "same_user": True},  # non-interactive admin start
    "S_admin_start_console": {"gateway_elevated": True, "same_user": True, "console_interactive": True,
                              "no_prompt": True},
    "S_normal_start": {"gateway_elevated": False, "same_user": True},
    "R_admin_restart_of_normal": {"original_elevated": False, "replacement_elevated": False,
                                  "replacements_same_user": True},
    "R_admin_console_restart_of_normal": {"original_elevated": False, "replacement_elevated": False,
                                          "replacements_same_user": True, "console_interactive": True,
                                          "no_prompt": True},
    "R_admin_restart_of_admin_fg": {"original_elevated": True, "replacement_elevated": True,
                                    "replacements_same_user": True, "normal_client_refused_after": True},
    "R_admin_console_restart_of_admin_fg": {"original_elevated": True, "replacement_elevated": True,
                                            "replacements_same_user": True, "normal_client_refused_after": True,
                                            "console_interactive": True, "no_prompt": True},
    "L_logon_task": {"gateway_elevated": False, "same_user": True},
    "F_fg_restart_task": dict(_ELEV_KEEP),
    # Last: staged shell withdrawn (no usable filtered desktop shell); refusal or normal both pass.
    "Z_admin_restart_of_normal_no_shell": {"original_elevated": False, "shell_staged_before": True,
                                           "precondition_no_shell": True,
                                           "no_admin_replacement": True},
}
# Legs the regression makes red on BASE (4d7a63f2cf6c); every other leg must pass on both sides.
BASE_RED = {"F_fg_restart", "S_admin_start_console", "R_admin_restart_of_admin_fg",
            "R_admin_console_restart_of_admin_fg", "F_fg_restart_task"}
# Legs only reported on BASE (not part of its pass/fail): the no-shell case is a head contract.
BASE_INFO = {"Z_admin_restart_of_normal_no_shell"}
SUMMARY = []

from hermes_dir_acl import process_elevation  # noqa: E402
from tests.e2e.core.windows_update._tokens import StandardUserProcess, current_user_sid, hand_to_user  # noqa: E402

DRIVER_SID = current_user_sid()


def log(msg):
    print(msg, flush=True)


# -- fake messaging platform wire (the adapter dials us) ---------------------------------------
class Wire:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.events = []
        self.conns = []
        self.cond = threading.Condition()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            conn, _ = self.sock.accept()
            with self.cond:
                self.conns.append(conn)
                idx = len(self.conns) - 1
            threading.Thread(target=self._read, args=(conn, idx), daemon=True).start()

    def _read(self, conn, idx):
        buf = b""
        while True:
            try:
                chunk = conn.recv(65536)
            except OSError:
                chunk = b""
            if not chunk:
                with self.cond:
                    self.events.append({"ev": "eof", "conn": idx})
                    self.cond.notify_all()
                return
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("ev") == "hb":
                    continue
                ev["conn"] = idx
                with self.cond:
                    self.events.append(ev)
                    self.cond.notify_all()

    def mark(self):
        with self.cond:
            return len(self.events)

    def wait(self, pred, since, timeout):
        end = time.time() + timeout
        with self.cond:
            while True:
                for ev in self.events[since:]:
                    if pred(ev):
                        return ev
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(min(left, 1.0))

    def send(self, text, conn_idx):
        msg = {"op": "msg", "text": text, "chat": "proof-chat", "id": uuid.uuid4().hex}
        self.conns[conn_idx].sendall((json.dumps(msg) + "\n").encode())

    def sends_since(self, since):
        with self.cond:
            return [e.get("text", "")[:300] for e in self.events[since:] if e.get("ev") == "send"]


WIRE = Wire()
ENV = {**os.environ, "PYTHONPATH": str(REPO), "HERMES_HOME": str(HOME), "CHAOS_GW_PORT": str(WIRE.port),
       "CHAOS_FAKE_ALLOW_ALL_USERS": "true", "HERMES_GATEWAY_MAX_STARTS": "0", "PYTHONUNBUFFERED": "1"}
for k in [k for k in ENV if k.upper() in {"HERMES_GATEWAY_DETACHED", "HERMES_SUPERVISED_CHILD", "INVOCATION_ID"}]:
    ENV.pop(k)


def run(argv, timeout=240, env=None):
    p = subprocess.run(argv, env=env or ENV, capture_output=True, timeout=timeout, cwd=str(REPO))
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


# -- token facts ------------------------------------------------------------------------------
def integrity(pid):
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    a = ctypes.WinDLL("advapi32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    a.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    a.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                      ctypes.POINTER(wintypes.DWORD)]
    a.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    a.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    a.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    a.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return None
    tok = wintypes.HANDLE()
    try:
        if not a.OpenProcessToken(h, 0x0008, ctypes.byref(tok)):
            return None
        size = wintypes.DWORD()
        a.GetTokenInformation(tok, 25, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not a.GetTokenInformation(tok, 25, buf, size, ctypes.byref(size)):
            return None
        sid = ctypes.c_void_p.from_buffer(buf).value
        n = a.GetSidSubAuthorityCount(sid).contents.value
        return hex(a.GetSidSubAuthority(sid, n - 1).contents.value)
    finally:
        if tok:
            k.CloseHandle(tok)
        k.CloseHandle(h)


def facts(pid):
    import psutil
    from gateway.runtime_bootstrap_windows import _process_sid, _session_of
    out = {"pid": pid}
    try:
        p = psutil.Process(pid)
        par = p.parent()
        out.update(elevated=process_elevation(pid), integrity=integrity(pid), session=_session_of(pid),
                   parent=par.name() if par else None, parent_pid=par.pid if par else None,
                   cmd=" ".join(p.cmdline())[-200:])
        try:
            sid = _process_sid(pid)
            out.update(sid=sid, same_user=sid == DRIVER_SID)
        except Exception as exc:
            out["sid_error"] = repr(exc)
        try:
            env = p.environ()
            out["detached_env"] = env.get("HERMES_GATEWAY_DETACHED")
        except Exception:
            pass
    except Exception as exc:
        out["error"] = repr(exc)
    return out


def gw_pid():
    import psutil
    try:
        data = json.loads((HOME / "gateway.pid").read_text(encoding="utf-8"))
        pid = int(data["pid"] if isinstance(data, dict) else data)
    except Exception:
        return None
    return pid if psutil.pid_exists(pid) else None


def wait_gateway(not_pid=None, timeout=240):
    end = time.time() + timeout
    while time.time() < end:
        pid = gw_pid()
        if pid and pid != not_pid:
            time.sleep(8)
            if gw_pid() == pid:
                return pid
        time.sleep(1)
    return None


def shell_facts():
    u = ctypes.WinDLL("user32")
    u.GetShellWindow.restype = wintypes.HWND
    hw = u.GetShellWindow()
    pid = wintypes.DWORD()
    if hw:
        u.GetWindowThreadProcessId(hw, ctypes.byref(pid))
    return facts(pid.value) if pid.value else {"pid": 0}


CLIENT = r'''
import json, sys
from pathlib import Path
from hermes_dir_acl import process_is_elevated
from hermes_cli.gateway_runtime import discover_gateway_endpoint
found = discover_gateway_endpoint(Path(sys.argv[1]), timeout=15)
print("CLIENT " + json.dumps({"client_elevated": process_is_elevated(), "state": found.state,
      "reason_code": found.reason_code, "detail": (found.detail or "")[:200]}))
'''
(OUT / "client.py").write_text(CLIENT, encoding="utf-8")


def client(filtered):
    logf = OUT / f"client-{time.time_ns()}.log"
    argv = [PY, str(OUT / "client.py"), str(HOME)]
    if filtered:
        StandardUserProcess(argv, cwd=REPO, env=ENV, log=logf).wait(120)
        text = logf.read_text(encoding="utf-8", errors="replace")
    else:
        _, text = run(argv, timeout=120)
    line = next((ln for ln in text.splitlines() if ln.startswith("CLIENT ")), None)
    return json.loads(line[7:]) if line else {"error": text[-400:]}


def diag_since(n):
    p = HOME / "logs" / "gateway-exit-diag.log"
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.exists() else []
    return lines[n:] if n is not None else len(lines)


def diag_mark():
    p = HOME / "logs" / "gateway-exit-diag.log"
    return len(p.read_text(encoding="utf-8", errors="replace").splitlines()) if p.exists() else 0


def stop_all(extra=()):
    run([PY, "-m", "hermes_cli.main", "gateway", "stop"], timeout=180)
    for pid in {gw_pid(), *extra} - {None}:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    for _ in range(30):
        if not gw_pid():
            break
        time.sleep(1)
    time.sleep(3)


def start_foreground(filtered, name):
    logf = OUT / f"{name}-fg.log"
    argv = [PY, "-m", "hermes_cli.main", "gateway", "run"]
    if filtered:
        return StandardUserProcess(argv, cwd=REPO, env=ENV, log=logf)
    return subprocess.Popen(argv, cwd=str(REPO), env=ENV, stdin=subprocess.DEVNULL,
                            stdout=open(logf, "wb"), stderr=subprocess.STDOUT)


def verdict(name, observed):
    exp = EXPECT.get(name, {})
    bad = {k: (observed.get(k), v) for k, v in exp.items() if observed.get(k) != v}
    ok = not bad
    as_expected = ok if (SIDE != "base" or name not in BASE_RED) else not ok
    if SIDE == "base" and name in BASE_INFO:
        as_expected = True
    SUMMARY.append({"leg": name, "contract": "PASS" if ok else "FAIL", "side_as_expected": as_expected})
    return ("PASS" if ok else "FAIL " + json.dumps(bad)), as_expected


def finish(out, observed):
    out["observed"] = observed
    out["verdict"], out["side_as_expected"] = verdict(out["leg"], observed)
    log("RESULT " + json.dumps(out))


# Interactive console: no HERMES_NONINTERACTIVE, plus the explicit login-persistence answer, so
# `start`/`restart` never asks "Install it now so the gateway starts on login?" (asserted from the screen).
CENV = {k: v for k, v in ENV.items() if k.upper() != "HERMES_NONINTERACTIVE"}
CENV["HERMES_GATEWAY_INSTALL_START_ON_LOGIN"] = "0"
_CREATE_NEW_CONSOLE = 0x00000010
PROMPT_MARKERS = ("Install it now", "[Y/n]", "[y/N]")


def console_cli(name, *args, timeout=150):
    """`hermes <args>` from an elevated, real interactive console (CREATE_NEW_CONSOLE, console stdio)."""
    outf = OUT / f"{name}-console.json"
    argv = [PY, str(HERE / "console_run.py"), str(outf), str(timeout), PY, "-m", "hermes_cli.main", *args]
    p = subprocess.Popen(argv, cwd=str(REPO), env=CENV, creationflags=_CREATE_NEW_CONSOLE)
    try:
        p.wait(timeout + 60)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    try:
        res = json.loads(outf.read_text(encoding="utf-8"))
    except Exception as exc:
        res = {"error": repr(exc)}
    screen = res.get("screen") or ""
    res["console_interactive"] = bool(res.get("stdin_console_mode_ok") and res.get("stdout_console_mode_ok")
                                      and res.get("stdin_isatty") and res.get("stdout_isatty"))
    res["no_prompt"] = res.get("timed_out") is False and res.get("rc") == 0 and not any(
        m in screen for m in PROMPT_MARKERS)
    return res


def admin_cli(*args):
    """`hermes <args>` from the elevated driver, non-interactive (captured stdio, stdin = empty file)."""
    rc, text = run([PY, "-m", "hermes_cli.main", *args])
    return {"rc": rc, "tail": text[-600:]}


def ready_for(pid, since, timeout):
    ev = WIRE.wait(lambda e: e.get("ev") == "ready" and e.get("pid") == pid, since, timeout)
    return ev or WIRE.wait(lambda e: e.get("ev") == "ready", since, 1)


def leg_restart(name, filtered, restarts=2):
    """Foreground `gateway run`, then *restarts* consecutive messaging /restart."""
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell": shell_facts()}
    d0 = diag_mark()
    m0 = WIRE.mark()
    proc = start_foreground(filtered, name)
    ready = WIRE.wait(lambda e: e.get("ev") == "ready", m0, 240)
    pid = wait_gateway(timeout=60)
    out["original"] = facts(pid) if pid else None
    if not (ready and pid):
        out["error"] = "original gateway never came up"
        out["fg_log"] = (OUT / f"{name}-fg.log").read_text(encoding="utf-8", errors="replace")[-1500:]
        stop_all([proc.pid])
        finish(out, {})
        return
    out["normal_client_before"] = client(True)
    reps, prev, conn = [], pid, ready["conn"]
    for i in range(restarts):
        m1 = WIRE.mark()
        WIRE.send("/restart", conn)
        if i == 0:
            try:
                out["original_exit"] = proc.wait(180)
            except subprocess.TimeoutExpired:
                out["original_exit"] = "still running after 180s"
        new_pid = wait_gateway(not_pid=prev, timeout=180)
        rep = facts(new_pid) if new_pid else None
        new_ready = ready_for(new_pid, m1, 180) if new_pid else None
        time.sleep(4)
        reps.append({"n": i + 1, "gateway": rep, "adapter_ready": bool(new_ready),
                     "messages_to_user": WIRE.sends_since(m1)})
        if not (new_pid and new_ready):
            break
        prev, conn = new_pid, new_ready["conn"]
    out["replacements"] = reps
    out["normal_client_after"] = client(True)
    out["elevated_client_after"] = client(False)
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    g = [(r["gateway"] or {}) for r in reps]
    observed = {
        "original_elevated": out["original"].get("elevated"),
        "replacement_elevated": g[0].get("elevated") if g else None,
        "replacement2_elevated": g[1].get("elevated") if len(g) > 1 else None,
        "replacements_same_user": bool(g) and len(g) == restarts and all(x.get("same_user") for x in g),
        "normal_client_refused": out["normal_client_before"].get("reason_code") == "gateway_elevated",
        "normal_client_refused_after": out["normal_client_after"].get("reason_code") == "gateway_elevated",
    }
    stop_all([proc.pid])
    finish(out, observed)


def leg_start(name, start, console=False):
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell": shell_facts()}
    d0 = diag_mark()
    out["start"] = start()
    pid = wait_gateway()
    out["gateway"] = facts(pid) if pid else None
    out["normal_client"] = client(True)
    out["elevated_client"] = client(False)
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    observed = {"gateway_elevated": (out["gateway"] or {}).get("elevated"),
                "same_user": (out["gateway"] or {}).get("same_user")}
    if console:
        observed.update(console_interactive=out["start"].get("console_interactive"),
                        no_prompt=out["start"].get("no_prompt"))
    stop_all()
    finish(out, observed)


def normal_start():
    logf = OUT / f"normal-start-{time.time_ns()}.log"
    p = StandardUserProcess([PY, "-m", "hermes_cli.main", "gateway", "start"], cwd=REPO, env=ENV, log=logf)
    try:
        rc = p.wait(240)
    except subprocess.TimeoutExpired:
        rc = "timeout"
    return {"rc": rc, "tail": logf.read_text(encoding="utf-8", errors="replace")[-600:]}


def leg_cli_restart(name, original, restart, console=False):
    """Bring up *original* ("normal_start" | "admin_fg"), then an ADMIN CLI gateway restart."""
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell": shell_facts()}
    d0 = diag_mark()
    proc = None
    if original == "admin_fg":
        m0 = WIRE.mark()
        proc = start_foreground(False, name)
        WIRE.wait(lambda e: e.get("ev") == "ready", m0, 240)
        out["original_start"] = "admin foreground gateway run"
    else:
        out["original_start"] = normal_start()
    pid = wait_gateway(timeout=120)
    out["original"] = facts(pid) if pid else None
    if not pid:
        out["error"] = "original gateway never came up"
        stop_all([proc.pid] if proc else [])
        finish(out, {})
        return
    out["restart"] = restart()
    new_pid = wait_gateway(not_pid=pid, timeout=180)
    rep = facts(new_pid) if new_pid else None
    out["replacements"] = [{"n": 1, "gateway": rep}]
    out["normal_client_after"] = client(True)
    out["elevated_client_after"] = client(False)
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    observed = {"original_elevated": out["original"].get("elevated"),
                "replacement_elevated": (rep or {}).get("elevated"),
                "replacements_same_user": bool(rep and rep.get("same_user")),
                "normal_client_refused_after": out["normal_client_after"].get("reason_code") == "gateway_elevated"}
    if console:
        observed.update(console_interactive=out["restart"].get("console_interactive"),
                        no_prompt=out["restart"].get("no_prompt"))
    stop_all([proc.pid] if proc else [])
    finish(out, observed)


def gateway_processes():
    """Every live `gateway run` process (the pid file can lag or be absent on a refusal)."""
    import psutil
    found = []
    for p in psutil.process_iter(["pid", "cmdline"]):
        cmd = " ".join(p.info.get("cmdline") or [])
        if "hermes_cli.main" in cmd and " gateway run" in cmd:
            found.append(facts(p.info["pid"]))
    return found


def withdraw_shell():
    """Remove the staged same-user filtered desktop shell; explorer must not come back."""
    fake = globals().get("_FAKE_SHELL")
    if fake is not None:
        subprocess.run(["taskkill", "/PID", str(fake.pid), "/T", "/F"], capture_output=True)
    subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"], capture_output=True)
    for _ in range(20):
        if not shell_facts().get("pid"):
            break
        time.sleep(1)
    import psutil
    explorers = [p.pid for p in psutil.process_iter(["name"]) if (p.info.get("name") or "").lower() == "explorer.exe"]
    shell = shell_facts()
    return {"shell_after_withdraw": shell, "explorer_pids": explorers,
            "precondition_no_shell": not shell.get("pid") and not explorers}


def leg_no_shell_restart(name):
    """Normal gateway, staged shell withdrawn, then an ADMIN CLI restart: no admin replacement may serve."""
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell_before": shell_facts()}
    d0 = diag_mark()
    out["original_start"] = normal_start()
    pid = wait_gateway(timeout=120)
    out["original"] = facts(pid) if pid else None
    if not pid:
        out["error"] = "original gateway never came up"
        stop_all()
        finish(out, {})
        return
    out["withdraw"] = withdraw_shell()
    try:
        out["restart"] = admin_cli("gateway", "restart")
    except subprocess.TimeoutExpired:
        out["restart"] = {"rc": "timeout"}
    new_pid = wait_gateway(not_pid=pid, timeout=90)
    out["replacement"] = facts(new_pid) if new_pid else None
    # Watch a while longer: a late or pid-file-less elevated gateway still counts.
    seen, end = {}, time.time() + 30
    while time.time() < end:
        for g in gateway_processes():
            seen[g["pid"]] = g
        time.sleep(2)
    out["gateway_processes_seen"] = list(seen.values())
    out["normal_client_after"] = client(True)
    out["elevated_client_after"] = client(False)
    out["shell_at_end"] = shell_facts()
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    admin_serving = [g["pid"] for g in seen.values() if g.get("elevated")]
    if out["replacement"] and out["replacement"].get("elevated"):
        admin_serving.append(out["replacement"]["pid"])
    sb = out["shell_before"]
    observed = {"original_elevated": out["original"].get("elevated"),
                "shell_staged_before": bool(sb.get("pid") and sb.get("same_user") and sb.get("elevated") is False),
                "precondition_no_shell": out["withdraw"]["precondition_no_shell"]
                and not out["shell_at_end"].get("pid"),
                "no_admin_replacement": not admin_serving,
                "replacement_elevated": (out["replacement"] or {}).get("elevated")}
    out["outcome"] = ("admin replacement serving" if admin_serving else
                      "normal replacement" if out["replacement"] else "refused / no replacement")
    stop_all(admin_serving)
    finish(out, observed)


def stage_filtered_shell():
    """This user's desktop shell under the UAC filtered token (a filtered explorer.exe exits within
    seconds on the hosted runner, #165444), as a minimal SetShellWindow process."""
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon", 0,
                         winreg.KEY_SET_VALUE)
    winreg.SetValueEx(key, "AutoRestartShell", 0, winreg.REG_DWORD, 0)
    subprocess.run(["taskkill", "/F", "/IM", "explorer.exe"], capture_output=True)
    time.sleep(3)
    fake = StandardUserProcess([PY, str(HERE / "fake_shell.py")], cwd=REPO, env=ENV, log=OUT / "fake_shell.log")
    globals()["_FAKE_SHELL"] = fake
    for _ in range(30):
        if shell_facts().get("pid") == fake.pid:
            break
        time.sleep(1)
    return shell_facts()


def write_home():
    plugin = HOME / "plugins" / "chaos-fake"
    plugin.mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.yaml").write_text("name: chaos-fake\nlabel: Chaos Fake\nkind: platform\nversion: 0.0.1\n"
                                        "description: proof fake platform\n", encoding="utf-8")
    src = (REPO / "tests" / "e2e" / "core" / "chaos" / "_gateway_fake_platform.py").read_text(encoding="utf-8")
    (plugin / "__init__.py").write_text(src, encoding="utf-8")
    cfg = HOME / "config.yaml"
    if cfg.exists():
        log("PRIOR_CONFIG " + cfg.read_text(encoding="utf-8", errors="replace")[:600].replace("\n", " | "))
    cfg.write_text(
        "model:\n  provider: custom\n  base_url: http://127.0.0.1:9/v1\n  default: fake-model\n"
        "plugins:\n  enabled: [chaos-fake]\n"
        "platforms:\n  chaosfake:\n    enabled: true\n"
        "platform_toolsets:\n  chaosfake: [terminal]\n"
        "approvals:\n  destructive_slash_confirm: false\n"
        "updates:\n  check: false\n"
        "gateway:\n  respawn_storm:\n    max_starts: 0\n", encoding="utf-8")
    # The restart watcher rebuilds the child env from the home, so the wire settings live in .env too.
    (HOME / ".env").write_text(f"OPENAI_API_KEY=sk-fake\nCHAOS_GW_PORT={WIRE.port}\n"
                               "CHAOS_FAKE_ALLOW_ALL_USERS=true\n", encoding="utf-8")


def main():
    regs = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System")

    def reg(n):
        try:
            return winreg.QueryValueEx(regs, n)[0]
        except OSError:
            return "absent"
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()
    log("MACHINE " + json.dumps({"side": SIDE, "tree": head, "EnableLUA": reg("EnableLUA"),
                                 "FilterAdministratorToken": reg("FilterAdministratorToken"),
                                 "user": DRIVER_SID, "driver_elevated": process_elevation()}))
    hand_to_user(HOME)
    write_home()
    rc, text = run([PY, "-m", "hermes_cli.main", "--version"])
    log(f"VERSION rc={rc} {text[-300:]!r}")
    from hermes_cli._launchers import runtime_command
    rc, text = run(runtime_command(REPO, ["--version"]))
    log(f"RUNTIME_VERSION rc={rc} {text[-300:]!r}")
    if "pm repair" in text:
        rc, text = run([PY, "-m", "hermes_cli.main", "pm", "repair"], timeout=900)
        log(f"PM_REPAIR rc={rc} {text[-600:]!r}")
    log("SHELL " + json.dumps(stage_filtered_shell()))

    # No logon task installed yet: `start` asks about login persistence only when none exists.
    leg_restart("N_fg_restart", filtered=True)
    leg_restart("F_fg_restart", filtered=False)
    leg_start("S_admin_start", lambda: admin_cli("gateway", "start"))
    leg_start("S_admin_start_console", lambda: console_cli("S_admin_start_console", "gateway", "start"), console=True)
    leg_start("S_normal_start", normal_start)
    leg_cli_restart("R_admin_restart_of_normal", "normal_start", lambda: admin_cli("gateway", "restart"))
    leg_cli_restart("R_admin_console_restart_of_normal", "normal_start",
                    lambda: console_cli("R_admin_console_restart_of_normal", "gateway", "restart"), console=True)
    leg_cli_restart("R_admin_restart_of_admin_fg", "admin_fg", lambda: admin_cli("gateway", "restart"))
    leg_cli_restart("R_admin_console_restart_of_admin_fg", "admin_fg",
                    lambda: console_cli("R_admin_console_restart_of_admin_fg", "gateway", "restart"), console=True)

    rc, text = run([PY, "-c", "from hermes_cli import gateway_windows as g; g.install(start_now=False, "
                    "start_on_login=True); print('TASK', g.get_task_name())"])
    log(f"install rc={rc} {text[-800:]!r}")
    task = next((ln.split(" ", 1)[1].strip() for ln in text.splitlines() if ln.startswith("TASK ")), None)
    if task:
        leg_start("L_logon_task", lambda: {"rc": run(["schtasks", "/Run", "/TN", task])[0]})
        leg_restart("F_fg_restart_task", filtered=False)
        run(["schtasks", "/Delete", "/F", "/TN", task])
    # After every other case: same staged shell, then withdrawn (precondition verified in the leg).
    leg_no_shell_restart("Z_admin_restart_of_normal_no_shell")
    log("SUMMARY " + json.dumps({"side": SIDE, "legs": SUMMARY, "all_as_expected": len(SUMMARY) == len(EXPECT)
                                 and all(r["side_as_expected"] for r in SUMMARY)}))
    log("=== done")


try:
    main()
except Exception:
    import traceback
    log("DRIVER_ERROR " + traceback.format_exc().replace("\n", " | "))
    raise
