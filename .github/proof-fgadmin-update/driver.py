"""Real-runner proof: a deliberately elevated foreground ``gateway run`` across a real Windows
``hermes update`` (TEMPORARY; never merges).

Every leg runs the REAL ``hermes update --yes --branch main`` on this checkout against a local
bare clone (``serve.git``) holding a synthetic NEXT commit, so the run takes the real Windows pause
(control-socket drain of the live gateway), the real commit point, the real fresh completion child
(``hermes_cli/update_completion.py`` by path) and the real resume + readiness verification. The
desktop shell is staged as THIS user's filtered (normal) shell, as on a UAC box.

Legs:
  U_normal_fg               normal foreground gateway, admin update        -> resumed NORMAL
  U_admin_fg                admin  foreground gateway, admin update        -> resumed ELEVATED (contract)
  U_admin_fg_unmapped       as U_admin_fg on a non-profile home the update owns (unmapped) -> ELEVATED
  U_normal_fg_unmapped      as U_normal_fg, unmapped                       -> resumed NORMAL
  R_recovery_admin_fg       admin foreground gateway; the update is killed after its stop request
                            (recovery record, no live updater); a later admin `hermes --version`
                            resumes it (`hermes gateway status`)            -> resumed NORMAL (standard)

Each leg prints one ``RESULT {json}`` line with raw token facts, the pause record seen in flight,
the completion child seen in flight, and a contract verdict. The messaging platform is the chaos
fake adapter loaded as a REAL user plugin; readiness = the replacement's adapter reconnecting.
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
HOME = ROOT_HOME = Path(os.environ["HERMES_HOME"])
# Unmapped: a HERMES_HOME nested in the platform data root (%LOCALAPPDATA%\hermes) but not a
# profile of it. The update invoked on it owns that home (update_scope_homes' nested rule), yet no
# profile PID file/lock maps its gateway, so the pause records it as unmapped (captured-argv replay).
from hermes_constants import _get_platform_default_hermes_home  # noqa: E402
ALT_HOME = _get_platform_default_hermes_home() / "unmapped-home"
OUT = Path(os.environ["RUNNER_TEMP"]) / "proof-fgadmin-update"
OUT.mkdir(parents=True, exist_ok=True)
SERVE = Path(os.environ["RUNNER_TEMP"]) / "serve.git"
PY = sys.executable

_UPD = {"update_rc": 0, "completion_child_ran": True, "checkout_moved": True, "update_verified_ready": True,
        "adapter_ready": True, "replacement_same_user": True}
EXPECT = {
    "U_normal_fg": {**_UPD, "original_elevated": False, "replacement_elevated": False},
    "U_admin_fg": {**_UPD, "original_elevated": True, "replacement_elevated": True,
                   "normal_client_refused_after": True},
    "U_admin_fg_unmapped": {**_UPD, "original_elevated": True, "replacement_elevated": True,
                            "paused_unmapped": True, "normal_client_refused_after": True},
    "U_normal_fg_unmapped": {**_UPD, "original_elevated": False, "replacement_elevated": False,
                             "paused_unmapped": True},
    "R_recovery_admin_fg": {"original_elevated": True, "stop_sent_before_kill": True,
                            "no_completion_before_kill": True, "record_left_after_kill": True,
                            "no_replacement_before_recovery": True, "replacement_elevated": False,
                            "replacement_same_user": True, "adapter_ready": True, "record_retired": True},
}
# Legs the regression makes red on BASE (4d7a63f2cf6c): the admin gateway comes back normal.
BASE_RED = {"U_admin_fg", "U_admin_fg_unmapped"}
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
    SUMMARY.append({"leg": name, "contract": "PASS" if ok else "FAIL", "side_as_expected": as_expected})
    return ("PASS" if ok else "FAIL " + json.dumps(bad)), as_expected


def finish(out, observed):
    out["observed"] = observed
    out["verdict"], out["side_as_expected"] = verdict(out["leg"], observed)
    log("RESULT " + json.dumps(out))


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


def use_home(home):
    global HOME
    HOME = home
    ENV["HERMES_HOME"] = os.environ["HERMES_HOME"] = str(home)  # record_path() follows the leg's root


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


# -- update staging ---------------------------------------------------------------------------
GIT_ENV = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}


def git(*args, cwd=None, env=None, check=True):
    p = subprocess.run(["git", *args], cwd=str(cwd or REPO), env={**GIT_ENV, **(env or {})}, capture_output=True,
                       timeout=600)
    text = (p.stdout + p.stderr).decode("utf-8", "replace").strip()
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)} -> {p.returncode}: {text[-800:]}")
    return text


def head():
    return git("rev-parse", "HEAD")


def stage_update_source():
    """serve.git = a bare clone of this checkout; origin points at it; main tracks it."""
    git("clone", "--bare", "--quiet", str(REPO), str(SERVE))
    for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
        git("-C", str(SERVE), "config", key, "true")
    git("-C", str(SERVE), "update-ref", "refs/heads/main", head())
    git("-C", str(SERVE), "symbolic-ref", "HEAD", "refs/heads/main")
    git("remote", "set-url", "origin", "file:///" + str(SERVE).replace("\\", "/"))
    git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
    git("branch", "--set-upstream-to=origin/main", "main")
    from hermes_constants import get_default_hermes_root
    for home in {HOME, get_default_hermes_root()}:
        home.mkdir(parents=True, exist_ok=True)
        (home / ".skip_upstream_prompt").write_text("", encoding="utf-8")  # file:// origin reads as a fork
    return {"serve": str(SERVE), "head": head(), "status": git("status", "--short", "--branch")[:400],
            "default_root": str(get_default_hermes_root())}


def publish_next(tag):
    """NEXT = current HEAD plus a marker file, published as serve.git main."""
    parent = head()
    src = OUT / f"{tag}-marker.txt"
    src.write_text(f"synthetic {tag} commit\n", encoding="utf-8")
    blob = git("-C", str(SERVE), "hash-object", "-w", "--no-filters", str(src))
    env = {"GIT_INDEX_FILE": str(OUT / f"{tag}.index"), "GIT_AUTHOR_NAME": "proof", "GIT_AUTHOR_EMAIL": "p@h.invalid",
           "GIT_COMMITTER_NAME": "proof", "GIT_COMMITTER_EMAIL": "p@h.invalid"}
    git("-C", str(SERVE), "read-tree", parent, env=env)
    git("-C", str(SERVE), "update-index", "--add", "--cacheinfo", f"100644,{blob},.proof-next-{tag}", env=env)
    tree = git("-C", str(SERVE), "write-tree", env=env)
    nxt = git("-C", str(SERVE), "commit-tree", tree, "-p", parent, "-m", f"proof: next {tag}", env=env)
    git("-C", str(SERVE), "update-ref", "refs/heads/main", nxt)
    return parent, nxt


def record_path():
    from hermes_cli.update_pause_record import record_path as rp
    return rp()


def read_record():
    try:
        return json.loads(record_path().read_text(encoding="utf-8"))
    except Exception:
        return None


class UpdateWatch:
    """Samples, while an update runs: completion children (by argv) and the durable pause record."""

    def __init__(self):
        self.children, self.records, self.stop = {}, [], threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import psutil
        while not self.stop.is_set():
            for p in psutil.process_iter(["pid", "ppid", "cmdline"]):
                cmd = " ".join(p.info.get("cmdline") or [])
                if "update_completion.py" in cmd and p.info["pid"] not in self.children:
                    self.children[p.info["pid"]] = {"pid": p.info["pid"], "ppid": p.info["ppid"],
                                                    "elevated": process_elevation(p.info["pid"]),
                                                    "t": round(time.time(), 2), "cmd": cmd[-160:]}
            rec = read_record()
            if rec and (not self.records or self.records[-1] != rec):
                self.records.append(rec)
            time.sleep(0.2)

    def summary(self):
        self.stop.set()
        toks = [(r.get("token") or r) for r in self.records]
        return {"completion_children": list(self.children.values()),
                "record_samples": len(self.records),
                "paused_profiles": sorted({p for t in toks for p in (t.get("profiles") or {})}),
                "paused_unmapped": sorted({int(u.get("pid")) for t in toks for u in (t.get("unmapped") or [])
                                           if u.get("pid")}),
                "unmapped_argv": next(([u.get("argv") for u in (t.get("unmapped") or [])] for t in toks
                                       if t.get("unmapped")), None)}


UPDATE_ARGV = [PY, "-m", "hermes_cli.main", "update", "--yes", "--branch", "main"]


def run_update(name, filtered=False, timeout=1500):
    logf = OUT / f"{name}-update.log"
    watch = UpdateWatch()
    t0 = time.time()
    if filtered:
        p = StandardUserProcess(UPDATE_ARGV, cwd=REPO, env=ENV, log=logf)
    else:
        p = subprocess.Popen(UPDATE_ARGV, cwd=str(REPO), env=ENV, stdin=subprocess.DEVNULL,
                             stdout=open(logf, "wb"), stderr=subprocess.STDOUT)
    try:
        rc = p.wait(timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        rc = "timeout"
    time.sleep(1)
    text = logf.read_text(encoding="utf-8", errors="replace")
    return {"rc": rc, "secs": round(time.time() - t0), "tail": text[-2500:], "watch": watch.summary(),
            "ready_lines": [ln.strip() for ln in text.splitlines()
                            if "Restarting" in ln or "not verified" in ln or "did not come back" in ln
                            or "recovery failed" in ln or "Update complete" in ln][:12]}


def ready_for(pid, since, timeout):
    ev = WIRE.wait(lambda e: e.get("ev") == "ready" and e.get("pid") == pid, since, timeout)
    return ev or WIRE.wait(lambda e: e.get("ev") == "ready", since, 1)


def bring_up(name, filtered, unmapped):
    """Foreground `gateway run` (filtered = from the normal shell's token); returns (proc, pid, ready)."""
    m0 = WIRE.mark()
    proc = start_foreground(filtered, name)
    ready = WIRE.wait(lambda e: e.get("ev") == "ready", m0, 240)
    pid = wait_gateway(timeout=60)
    return proc, pid, ready


def leg_update(name, filtered_gateway, unmapped=False, filtered_update=False):
    log(f"=== leg {name}")
    use_home(ALT_HOME if unmapped else ROOT_HOME)
    try:
        _leg_update(name, filtered_gateway, unmapped, filtered_update)
    finally:
        use_home(ROOT_HOME)


def _leg_update(name, filtered_gateway, unmapped, filtered_update):
    out = {"side": SIDE, "leg": name, "shell": shell_facts()}
    d0 = diag_mark()
    proc, pid, ready = bring_up(name, filtered_gateway, unmapped)
    out["original"] = facts(pid) if pid else None
    if not (ready and pid):
        out["error"] = "original gateway never came up"
        out["fg_log"] = (OUT / f"{name}-fg.log").read_text(encoding="utf-8", errors="replace")[-1500:]
        stop_all([proc.pid])
        finish(out, {})
        return
    out["normal_client_before"] = client(True)
    parent, nxt = publish_next(name)
    m1 = WIRE.mark()
    out["update"] = run_update(name, filtered=filtered_update)
    try:
        out["original_exit"] = proc.wait(60)
    except subprocess.TimeoutExpired:
        out["original_exit"] = "still running"
    new_pid = wait_gateway(not_pid=pid, timeout=240)
    rep = facts(new_pid) if new_pid else None
    new_ready = ready_for(new_pid, m1, 120) if new_pid else None
    out["replacement"] = rep
    out["head_after"] = {"parent": parent, "next": nxt, "head": head()}
    out["normal_client_after"] = client(True)
    out["elevated_client_after"] = client(False)
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    w = out["update"]["watch"]
    observed = {
        "original_elevated": out["original"].get("elevated"),
        "replacement_elevated": (rep or {}).get("elevated"),
        "replacement_same_user": bool(rep and rep.get("same_user")),
        "adapter_ready": bool(new_ready),
        "update_rc": out["update"]["rc"],
        "completion_child_ran": bool(w["completion_children"]),
        "checkout_moved": head() == nxt,
        "update_verified_ready": any("Restarting" in ln for ln in out["update"]["ready_lines"]),
        "paused_unmapped": pid in w["paused_unmapped"],
        "normal_client_refused_after": out["normal_client_after"].get("reason_code") == "gateway_elevated",
    }
    stop_all([proc.pid])
    finish(out, observed)


def leg_recovery(name):
    """Admin foreground gateway; the update is killed after its stop request (record left, no live
    updater); a later admin `hermes --version` resumes the paused set from the record."""
    log(f"=== leg {name}")
    out = {"side": SIDE, "leg": name, "shell": shell_facts()}
    d0 = diag_mark()
    proc, pid, ready = bring_up(name, False, False)
    out["original"] = facts(pid) if pid else None
    if not (ready and pid):
        out["error"] = "original gateway never came up"
        stop_all([proc.pid])
        finish(out, {})
        return
    parent, nxt = publish_next(name)
    logf = OUT / f"{name}-update.log"
    watch = UpdateWatch()
    upd = subprocess.Popen(UPDATE_ARGV, cwd=str(REPO), env=ENV, stdin=subprocess.DEVNULL,
                           stdout=open(logf, "wb"), stderr=subprocess.STDOUT)
    sent, end = False, time.time() + 900
    while time.time() < end and upd.poll() is None:
        rec = read_record()
        tok = (rec or {}).get("token") or rec or {}
        if str(pid) in [str(x) for x in (tok.get("stop_sent") or [])]:
            sent = True
            break
        time.sleep(0.05)
    time.sleep(1.0)
    rec_at_kill = read_record()
    subprocess.run(["taskkill", "/PID", str(upd.pid), "/T", "/F"], capture_output=True)
    try:
        upd.wait(30)
    except subprocess.TimeoutExpired:
        pass
    w = watch.summary()
    out["kill"] = {"stop_sent": sent, "update_rc": upd.returncode, "record_at_kill": rec_at_kill,
                   "completion_children_before_kill": w["completion_children"],
                   "head_at_kill": head(), "update_tail": logf.read_text(encoding="utf-8", errors="replace")[-2000:]}
    try:
        out["original_exit"] = proc.wait(180)
    except subprocess.TimeoutExpired:
        out["original_exit"] = "still running after 180s"
    time.sleep(5)
    pre = gw_pid()
    out["gateway_before_recovery"] = facts(pre) if pre and pre != pid else None
    out["record_before_recovery"] = read_record()
    m1 = WIRE.mark()
    # `--version` is answered before startup recovery runs; the next ordinary command runs it.
    rc, text = run([PY, "-m", "hermes_cli.main", "gateway", "status"], timeout=600)
    out["recovery"] = {"rc": rc, "tail": text[-1500:]}
    new_pid = wait_gateway(not_pid=pid, timeout=240)
    rep = facts(new_pid) if new_pid else None
    new_ready = ready_for(new_pid, m1, 120) if new_pid else None
    out["replacement"] = rep
    out["record_after_recovery"] = read_record()
    out["normal_client_after"] = client(True)
    out["diag"] = [ln[-400:] for ln in diag_since(d0)]
    observed = {
        "original_elevated": out["original"].get("elevated"),
        "stop_sent_before_kill": sent,
        "no_completion_before_kill": not w["completion_children"],
        "record_left_after_kill": out["record_before_recovery"] is not None,
        "no_replacement_before_recovery": out["gateway_before_recovery"] is None,
        "replacement_elevated": (rep or {}).get("elevated"),
        "replacement_same_user": bool(rep and rep.get("same_user")),
        "adapter_ready": bool(new_ready),
        "record_retired": out["record_after_recovery"] is None,
    }
    stop_all([proc.pid])
    finish(out, observed)


def main():
    regs = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System")

    def reg(n):
        try:
            return winreg.QueryValueEx(regs, n)[0]
        except OSError:
            return "absent"
    log("MACHINE " + json.dumps({"side": SIDE, "under_test": os.environ.get("UNDER_TEST"), "tree": head(),
                                 "EnableLUA": reg("EnableLUA"), "FilterAdministratorToken": reg("FilterAdministratorToken"),
                                 "user": DRIVER_SID, "driver_elevated": process_elevation(), "home": str(HOME)}))
    ALT_HOME.mkdir(parents=True, exist_ok=True)
    write_home()
    use_home(ALT_HOME)
    write_home()
    from hermes_constants import get_default_hermes_root
    alt_root = get_default_hermes_root()
    use_home(ROOT_HOME)
    hand_to_user(HOME)
    hand_to_user(ALT_HOME.parent)
    log("ALT_HOME " + json.dumps({"home": str(ALT_HOME), "root": str(alt_root)}))
    log("STAGE " + json.dumps(stage_update_source()))
    hand_to_user(SERVE)
    from hermes_constants import get_default_hermes_root
    hand_to_user(get_default_hermes_root())
    rc, text = run([PY, "-m", "hermes_cli.main", "--version"])
    log(f"VERSION rc={rc} {text[-300:]!r}")
    from hermes_cli._launchers import runtime_command
    rc, text = run(runtime_command(REPO, ["--version"]))
    log(f"RUNTIME_VERSION rc={rc} {text[-300:]!r}")
    if "pm repair" in text:
        rc, text = run([PY, "-m", "hermes_cli.main", "pm", "repair"], timeout=900)
        log(f"PM_REPAIR rc={rc} {text[-600:]!r}")
    # The unmapped home's data root needs its own committed dependency environment.
    use_home(ALT_HOME)
    rc, text = run(runtime_command(REPO, ["--version"]))
    log(f"ALT_RUNTIME_VERSION rc={rc} {text[-300:]!r}")
    if rc or "pm repair" in text:
        rc, text = run([PY, "-m", "hermes_cli.main", "pm", "repair"], timeout=1500)
        log(f"ALT_PM_REPAIR rc={rc} {text[-600:]!r}")
        rc, text = run(runtime_command(REPO, ["--version"]))
        log(f"ALT_RUNTIME_VERSION2 rc={rc} {text[-300:]!r}")
    use_home(ROOT_HOME)
    log("SHELL " + json.dumps(stage_filtered_shell()))

    leg_update("U_normal_fg", filtered_gateway=True)
    leg_update("U_admin_fg", filtered_gateway=False)
    leg_update("U_admin_fg_unmapped", filtered_gateway=False, unmapped=True)
    leg_update("U_normal_fg_unmapped", filtered_gateway=True, unmapped=True)
    leg_recovery("R_recovery_admin_fg")
    log("SUMMARY " + json.dumps({"side": SIDE, "legs": SUMMARY, "all_as_expected": len(SUMMARY) == len(EXPECT)
                                 and all(r["side_as_expected"] for r in SUMMARY)}))
    log("=== done")


try:
    main()
except Exception:
    import traceback
    log("DRIVER_ERROR " + traceback.format_exc().replace("\n", " | "))
    raise
