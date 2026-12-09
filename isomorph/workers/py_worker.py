"""Isomorph Python worker. Loads one target once, then serves calls.

Protocol: JSON lines over two dedicated pipe fds named in ISOMORPH_FDS. stdin/stdout/stderr belong to
the code under test. Started with `python3 -I` from a scratch cwd; the
engine's codec is loaded by path so the target can't shadow it.
"""

import copy
import importlib
import importlib.util
import inspect
import json
import os
import sys
import time

_here = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("_isomorph_codec", os.path.join(_here, "..", "codec.py"))
codec = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(codec)


def _deny_network():
    import _socket
    import socket
    import subprocess

    def deny(*a, **k):
        raise OSError("isomorph sandbox: network access is disabled")

    def no_spawn(*a, **k):
        raise OSError("isomorph sandbox: process spawning is disabled")

    class _DenySocket(_socket.socket):  # the C-level type: covers `import _socket` too
        connect = connect_ex = bind = sendto = deny

    _socket.socket = _DenySocket
    socket.socket.connect = deny  # type: ignore[assignment]
    socket.socket.connect_ex = deny  # type: ignore[assignment]
    socket.socket.bind = deny  # type: ignore[assignment]
    socket.socket.sendto = deny  # type: ignore[assignment]
    socket.create_connection = deny  # type: ignore[assignment]
    socket.getaddrinfo = deny  # type: ignore[assignment]
    _socket.getaddrinfo = deny
    subprocess.Popen.__init__ = no_spawn  # type: ignore[method-assign]
    os.system = no_spawn
    os.popen = no_spawn
    for name in ("fork", "forkpty", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp", "execvpe"):
        if hasattr(os, name):
            setattr(os, name, no_spawn)


def _pin_random(seed):
    import random

    random.seed(seed)


def _load(cfg):
    root = os.path.abspath(cfg.get("root") or ".")
    mod_ref = cfg["module"]
    if mod_ref.endswith(".py") or os.sep in mod_ref or "/" in mod_ref:
        path = os.path.join(root, mod_ref)
        # make sibling/relative imports work: the file's dir and root on path
        for p in (root, os.path.dirname(path)):
            if p not in sys.path:
                sys.path.insert(0, p)
        name = "_isomorph_target_" + os.path.splitext(os.path.basename(path))[0]
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    else:
        if root not in sys.path:
            sys.path.insert(0, root)
        mod = importlib.import_module(mod_ref)
    obj = mod
    for part in (cfg.get("export") or "").split("."):
        if part:
            obj = getattr(obj, part)
    return obj


def _err(e):
    t = type(e).__name__
    return {"type": t, "message": str(e)[:500]}


def _snapshot(args):
    try:
        return codec.canonical_key(codec.encode(copy.deepcopy(args)))
    except Exception:
        return None


def main():
    rfd, wfd = (int(x) for x in os.environ.pop("ISOMORPH_FDS", "3,4").split(","))
    out = os.fdopen(wfd, "w", encoding="utf-8", buffering=1)
    inp = os.fdopen(rfd, "r", encoding="utf-8")
    target = None
    cfg = {}
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 3000))

    def reply(obj):
        out.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n")

    for line in inp:
        if not line.strip():
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        if "init" in msg:
            cfg = msg["init"]
            try:
                if cfg.get("deny_network", True):
                    _deny_network()
                if cfg.get("seed") is not None:
                    _pin_random(cfg["seed"])
                target = _load(cfg)
                reply({"id": mid, "ready": True, "kind": type(target).__name__})
            except BaseException as e:  # noqa: BLE001 - report import failures
                reply({"id": mid, "ready": False, "error": _err(e)})
            continue

        t0 = time.perf_counter()
        res = {}
        try:
            if "ops" in msg:
                res = _run_ops(target, msg)
            else:
                args = codec.decode(msg.get("args") or [])
                kwargs = codec.decode(msg.get("kwargs") or {})
                before = _snapshot(args) if cfg.get("observe_args") else None
                value = target(*args, **kwargs)
                if inspect.isawaitable(value):
                    import asyncio

                    value = asyncio.run(_await(value))
                res = {"ok": codec.encode(value)}
                if before is not None:
                    after = codec.canonical_key(codec.encode(args))
                    if after != before:
                        res["mutated"] = codec.encode(args)
        except RecursionError as e:
            res = {"err": {"type": "RecursionError", "message": str(e)[:200]}}
        except BaseException as e:  # noqa: BLE001 - everything is an outcome
            if isinstance(e, (KeyboardInterrupt, SystemExit)) and not cfg.get("catch_exit", True):
                raise
            res = {"err": _err(e)}
        res["id"] = mid
        res["us"] = int((time.perf_counter() - t0) * 1e6)
        try:
            reply(res)
        except (TypeError, ValueError) as e:
            reply({"id": mid, "err": {"type": "IsomorphUnencodable", "message": str(e)[:200]}, "us": res["us"]})


async def _await(v):
    return await v


def _run_ops(target, msg):
    ctor = codec.decode(msg.get("ctor") or [])
    try:
        inst = target(*ctor)
    except BaseException as e:  # noqa: BLE001
        return {"ok": [{"$error": _err(e)}]}
    results = []
    for name, raw in msg["ops"]:
        try:
            fn = getattr(inst, name)
            results.append(codec.encode(fn(*codec.decode(raw or []))))
        except BaseException as e:  # noqa: BLE001
            results.append({"$error": _err(e)})
    return {"ok": results}


if __name__ == "__main__":
    main()
