"""Install per-user services without touching other Herdr sessions."""

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from state import ROOT, STATE, connect

DOMAIN = f"gui/{os.getuid()}"
LABEL = "io.github.herdr-reviews"
AGENTS = Path.home() / "Library/LaunchAgents"
SERVER = LABEL + ".codex"
HOME = STATE / "codex-home"
SERVICES = {
    SERVER: [
        shutil.which("codex"),
        "app-server",
        "--listen",
        f"unix://{STATE}/codex.sock",
    ],
    LABEL + ".session": [shutil.which("herdr"), "--session", "reviews", "server"],
    LABEL: [sys.executable, str(ROOT / "runner.py")],
}


def start(label):
    path = AGENTS / (label + ".plist")
    if (
        subprocess.run(
            ["launchctl", "print", DOMAIN + "/" + label],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    ):
        return
    if not path.exists():
        paths = [
            str(Path(shutil.which(tool)).parent)
            for tool in ("codex", "node", "gh", "herdr", "composio")
        ]
        paths.extend(["/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        log = str(STATE / (label + ".log"))
        data = {
            "Label": label,
            "ProgramArguments": SERVICES[label],
            "WorkingDirectory": str(ROOT),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 15,
            "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(paths))},
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }
        if label == SERVER:
            HOME.mkdir(parents=True, exist_ok=True)
            if (
                not (HOME / "auth.json").is_symlink()
                and not (HOME / "auth.json").exists()
            ):
                (HOME / "auth.json").symlink_to(Path.home() / ".codex/auth.json")
            if not (HOME / "config.toml").exists():
                (HOME / "config.toml").write_text(
                    'sandbox_mode = "read-only"\napproval_policy = "never"\ncheck_for_update_on_startup = false\ncli_auth_credentials_store = "file"\n'
                )
            data["EnvironmentVariables"]["CODEX_HOME"] = str(HOME)
        AGENTS.mkdir(exist_ok=True, parents=True)
        path.write_bytes(plistlib.dumps(data))
    subprocess.run(["launchctl", "bootstrap", DOMAIN, path], check=True)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    db = connect()
    if cmd == "status":
        for row in db.execute(
            "SELECT name,value,datetime(updated,'unixepoch','localtime') FROM health"
        ):
            print(*row)
        for row in db.execute("SELECT status,count(*) FROM runs GROUP BY status"):
            print(*row)
    elif cmd in ("start", "session"):
        start(LABEL + ".session")
        if cmd == "start":
            start(SERVER)
            start(LABEL)
    elif cmd == "stop":
        subprocess.run(["launchctl", "bootout", DOMAIN + "/" + LABEL], check=True)
    else:
        raise SystemExit("Use status, start, or stop")
