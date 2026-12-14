"""CLI helpers shared by plugin actions and the inbox."""

import json
import os
import subprocess
import sys

OPEN = "open" if sys.platform == "darwin" else "xdg-open"


def run(*args, timeout=30, **kwargs):
    p = subprocess.run(
        args, capture_output=True, check=False, text=True, timeout=timeout, **kwargs
    )
    if p.returncode:
        raise RuntimeError(
            (p.stderr or p.stdout or f"{args[0]} exited {p.returncode}").strip()[-450:]
        )
    return p.stdout.strip()


def herdr(*args):
    # Herdr injects the calling session's socket. Never switch to a named server.
    out = run(os.environ.get("HERDR_BIN_PATH", "herdr"), *args)
    return json.loads(out)["result"] if out else {}


def stop_process(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
