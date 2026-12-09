"""Worker process management and sandboxing.

Each side of a pair runs in its own long-lived worker (python or node). The
engine sends one request and waits for one reply, so a hang is always
attributable to a specific case. On timeout the worker is killed and a fresh
one is started.

Sandbox (a seatbelt, not a prison):
  - cwd is a scratch directory, never the target repo
  - scrubbed environment: HOME=scratch, TZ=UTC, LC_ALL=C, PYTHONHASHSEED=0,
    PYTHONDONTWRITEBYTECODE=1 (no __pycache__ written into a pinned tree)
  - network: `unshare -rn` (no network namespace) when the kernel allows it,
    otherwise in-process stubs for sockets/fetch. The level is recorded.
  - memory caps: RLIMIT_AS for python, --max-old-space-size for node;
    RLIMIT_FSIZE caps files the target writes; RLIMIT_CORE=0
  - protocol on dedicated pipe fds (ISOMORPH_FDS); target stdout/stderr go to a capped log file
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
PY_WORKER = os.path.join(HERE, "workers", "py_worker.py")
NODE_WORKER = os.path.join(HERE, "workers", "node_worker.mjs")

_NET_LEVEL: str | None = None


def network_isolation() -> str:
    """'namespace' if `unshare -rn` works here, else 'stub'."""
    global _NET_LEVEL
    if _NET_LEVEL is None:
        _NET_LEVEL = "stub"
        if os.environ.get("ISOMORPH_NO_UNSHARE") != "1" and shutil.which("unshare"):
            try:
                r = subprocess.run(["unshare", "-rn", "true"], capture_output=True, timeout=5)
                if r.returncode == 0:
                    _NET_LEVEL = "namespace"
            except (OSError, subprocess.SubprocessError):
                pass
    return _NET_LEVEL


_NODE_VER: tuple | None = None


def node_version() -> tuple:
    global _NODE_VER
    if _NODE_VER is None:
        _NODE_VER = (0, 0, 0)
        node = shutil.which("node")
        if node:
            try:
                out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout
                _NODE_VER = tuple(int(x) for x in out.strip().lstrip("v").split(".")[:3])
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
    return _NODE_VER


def node_strips_types() -> bool:
    """Node >= 22.6 can run .ts directly (erasable syntax only) with --experimental-strip-types."""
    return node_version() >= (22, 6, 0)


def lang_of(module: str, declared: str | None = None) -> str:
    if declared:
        return {"py": "python", "python3": "python", "js": "node", "javascript": "node", "ts": "node",
                "typescript": "node"}.get(declared, declared)
    if module.endswith((".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")):
        return "node"
    return "python"


class WorkerError(RuntimeError):
    pass


class Worker:
    def __init__(self, side: dict, scratch: str, seed: int, timeout_s: float = 5.0,
                 mem_mb: int = 2048, observe_args: bool = False):
        self.side = side
        self.lang = lang_of(side["module"], side.get("lang"))
        self.scratch = scratch
        self.seed = seed
        self.timeout_s = timeout_s
        self.mem_mb = mem_mb
        self.observe_args = observe_args
        self.proc: subprocess.Popen | None = None
        self._q: queue.Queue = queue.Queue()
        self._next = 0
        self.spawns = 0
        self.calls = 0
        self.log_path = os.path.join(scratch, f"{self.lang}-{os.getpid()}-{id(self)}.log")
        self.load_error: dict | None = None

    # -------------------------------------------------------------- process

    def _cmd(self) -> list[str]:
        if self.lang == "python":
            exe = self.side.get("python") or sys.executable or "python3"
            cmd = [exe, "-s", "-B", PY_WORKER]  # not -I: it implies -E, which would drop PYTHONHASHSEED
        elif self.lang == "node":
            exe = self.side.get("node") or shutil.which("node") or "node"
            cmd = [exe, f"--max-old-space-size={self.mem_mb}", "--stack-size=984"]
            if self.side["module"].endswith((".ts", ".mts", ".cts")) and node_version() < (23, 6, 0):
                cmd += ["--experimental-strip-types", "--disable-warning=ExperimentalWarning"]
            cmd.append(NODE_WORKER)
        else:
            raise WorkerError(f"unsupported language {self.lang!r}")
        if network_isolation() == "namespace":
            cmd = ["unshare", "-rn"] + cmd
        return cmd

    def _env(self) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.scratch,
            "TMPDIR": self.scratch,
            "TZ": "UTC",
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONHASHSEED": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "NODE_OPTIONS": "",
            "NO_COLOR": "1",
        }
        for k, v in (self.side.get("env") or {}).items():
            env[str(k)] = str(v)
        return env

    def _preexec(self):  # runs in the child before exec
        try:
            import resource

            if self.lang == "python":
                b = self.mem_mb * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (b, b))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            fs = 64 * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (fs, fs))
        except Exception:
            pass
        os.setsid()

    def start(self) -> None:
        req_r, req_w = os.pipe()
        res_r, res_w = os.pipe()
        log = open(self.log_path, "ab")
        env = self._env()
        env["ISOMORPH_FDS"] = f"{req_r},{res_w}"  # child reads requests / writes replies here
        self.proc = subprocess.Popen(
            self._cmd(), stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=self.scratch,
            env=env, pass_fds=(req_r, res_w), preexec_fn=self._preexec, close_fds=True,
        )
        log.close()
        os.close(req_r)
        os.close(res_w)
        self._w = os.fdopen(req_w, "w", encoding="utf-8", buffering=1)
        self._r = os.fdopen(res_r, "r", encoding="utf-8")
        self._q = queue.Queue()
        t = threading.Thread(target=self._reader, args=(self._r, self._q), daemon=True)
        t.start()
        self.spawns += 1
        init = {"root": self.side.get("root", "."), "module": self.side["module"],
                "export": self.side.get("export", ""), "seed": self.seed, "observe_args": self.observe_args,
                "ints": self.side.get("ints", "number"), "deny_network": True}
        r = self._roundtrip({"init": init}, timeout=max(self.timeout_s, 30.0))
        if r is None or not r.get("ready"):
            err = (r or {}).get("error") or {"type": "WorkerStartFailed", "message": self._tail_log()}
            self.load_error = err
            self.kill()
            raise WorkerError(f"{self.lang} worker could not load {self.side['module']}::{self.side.get('export')}: "
                              f"{err.get('type')}: {err.get('message')}")

    @staticmethod
    def _reader(stream, q):
        try:
            for line in stream:
                q.put(line)
        except (OSError, ValueError):
            pass
        q.put(None)

    def _tail_log(self, n: int = 2000) -> str:
        try:
            with open(self.log_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - n))
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, 9)
            except (ProcessLookupError, PermissionError):
                self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for s in ("_w", "_r"):
            f = getattr(self, s, None)
            if f:
                try:
                    f.close()
                except OSError:
                    pass
                setattr(self, s, None)
        self.proc = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    # -------------------------------------------------------------- calls

    def _send(self, msg: dict) -> bool:
        self._next += 1
        msg["id"] = self._next
        self._pending = (msg["id"], time.monotonic())
        try:
            self._w.write(json.dumps(msg, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n")
            self._w.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def _recv(self, timeout: float) -> dict | None:
        mid, t0 = self._pending
        deadline = t0 + timeout
        while True:
            remaining = deadline - time.monotonic()
            try:
                # a reply that already arrived counts even if we were busy waiting on the other side
                line = self._q.get_nowait() if remaining <= 0 else self._q.get(timeout=remaining)
            except queue.Empty:
                return None
            if line is None:
                return {"crash": True}
            r = json.loads(line)
            if r.get("id") == mid:
                return r

    def _roundtrip(self, msg: dict, timeout: float) -> dict | None:
        if not self._send(msg):
            return {"crash": True}
        return self._recv(timeout)

    def send(self, payload: dict) -> None:
        """Start a call without waiting (lets both sides run concurrently)."""
        if not self.alive():
            self.start()
        self.calls += 1
        self._sent_ok = self._send(dict(payload))

    def recv(self) -> dict:
        """Finish the call started by send(). Returns a raw outcome:
        {"status": ok|err|timeout|crash, ...encoded}."""
        r = self._recv(self.timeout_s) if self._sent_ok else {"crash": True}
        if r is None:
            self.kill()
            return {"status": "timeout", "ms": int(self.timeout_s * 1000)}
        if r.get("crash"):
            tail = self._tail_log(400)
            self.kill()
            return {"status": "crash", "detail": tail[-400:]}
        out: dict[str, Any] = {"us": r.get("us", 0)}
        if "err" in r:
            out["status"] = "err"
            out["error"] = r["err"]
        else:
            out["status"] = "ok"
            out["value"] = r.get("ok")
        if "mutated" in r:
            out["mutated"] = r["mutated"]
        return out

    def call(self, payload: dict) -> dict:
        self.send(payload)
        return self.recv()

    def close(self) -> None:
        self.kill()


def make_scratch(base: str | None = None) -> str:
    d = tempfile.mkdtemp(prefix="isomorph-", dir=base)
    return d
