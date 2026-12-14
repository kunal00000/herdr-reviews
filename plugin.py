"""Herdr entrypoints. Only an open inbox owns the review processes."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from rich.console import Console
from rich.prompt import Confirm, Prompt

from commands import herdr, run

console = Console(markup=False, highlight=False)


def account():
    missing = [tool for tool in ("gh", "git", "codex") if not shutil.which(tool)]
    if missing:
        raise RuntimeError("Missing tools in Herdr's PATH: " + ", ".join(missing))
    auth = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
    if not auth.is_file():
        raise RuntimeError(
            "This plugin needs a file-based Codex login. Run codex login first."
        )
    return run("gh", "api", "user", "--jq", ".login")


def setup(login, current):
    context = json.loads(os.getenv("HERDR_PLUGIN_CONTEXT_JSON", "{}"))
    console.print("\n  ◆  Herdr Reviews", style="bold bright_blue")
    console.print(f"  Signed in to GitHub as @{login}\n")
    suggestion = current.get("repo")
    cwd = context.get("workspace_cwd") or context.get("focused_pane_cwd")
    if not suggestion and cwd and Path(cwd).is_dir():
        try:
            suggestion = run(
                "gh",
                "repo",
                "view",
                "--json",
                "nameWithOwner",
                "--jq",
                ".nameWithOwner",
                cwd=cwd,
            )
        except (RuntimeError, subprocess.TimeoutExpired):
            pass  # A workspace need not be a Git checkout.
    while True:
        repo = Prompt.ask(
            "  Repository (owner/name)", default=suggestion or "", console=console
        ).strip()
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or repo.startswith("-"):
            console.print("  Enter a GitHub repository as owner/name.", style="yellow")
            continue
        try:
            repo = run(
                "gh",
                "repo",
                "view",
                repo,
                "--json",
                "nameWithOwner",
                "--jq",
                ".nameWithOwner",
            ).lower()
            break
        except RuntimeError as exc:
            console.print(str(exc), style="yellow")
    config = {
        "repo": repo,
        "login": login,
        "limit": current.get("limit", 2),
        "local": current.get("local", {}),
    }
    slack = current.get("slack") or {}
    if shutil.which("composio"):
        if Confirm.ask(
            "  Listen for 1:1 Slack review requests via Composio?",
            default=bool(slack),
            console=console,
        ):
            config["slack"] = {}
            for name, title in (
                ("userId", "Slack member ID"),
                ("teamId", "Slack workspace ID"),
                ("accountId", "Composio connected account ID"),
            ):
                value = Prompt.ask(
                    f"  {title}", default=slack.get(name, ""), console=console
                ).strip()
                if not value:
                    raise ValueError(f"{title} is required for Slack.")
                config["slack"][name] = value
    else:
        console.print("  Slack disabled · Composio CLI unavailable", style="dim")
    session = os.environ.get("HERDR_SESSION", "main")
    if Confirm.ask(
        f"  Reopen Reviews when Herdr starts session {session}?",
        default=current.get("restore") == session,
        console=console,
    ):
        config["restore"] = session
    console.print(
        "\n  The first sync lists existing PRs. New requests start Codex reviews."
    )
    console.print(
        "  Reports start private. Existing profiles retain their delivery settings.\n"
    )
    if not Confirm.ask(f"  Save settings for {repo}?", default=True, console=console):
        raise KeyboardInterrupt
    return config


def open_pane(directory, action):
    """The startup hook only opens a configured pane. It never runs a daemon."""
    restore = action == "restore"
    config = Path(os.environ["HERDR_PLUGIN_CONFIG_DIR"]) / "config.json"
    session = os.environ.get("HERDR_SESSION", "main")
    if restore and (
        not config.exists() or json.loads(config.read_text()).get("restore") != session
    ):
        return
    if action != "configure":
        with (directory / "inbox.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.seek(0)
                if restore:
                    return
                try:
                    owner = json.load(lock)
                except json.JSONDecodeError:
                    return  # The owning pane is still starting.
                if owner["session"] == session:
                    herdr("plugin", "pane", "focus", owner["pane"])
                    return
                # Show a message in the new tab instead of focusing another session.
    args = [
        "plugin",
        "pane",
        "open",
        "--plugin",
        os.environ["HERDR_PLUGIN_ID"],
        "--entrypoint",
        "setup" if action == "configure" else "inbox",
    ]
    if restore:
        workspaces = herdr("workspace", "list")["workspaces"]
        if not workspaces:
            return
        workspace = next((w for w in workspaces if w["focused"]), workspaces[0])
        args.extend(["--workspace", workspace["workspace_id"], "--no-focus"])
    elif workspace_id := os.environ.get("HERDR_WORKSPACE_ID"):
        args.extend(["--workspace", workspace_id, "--focus"])
    herdr(*args)


def inbox(directory, configure):
    config_path = Path(os.environ["HERDR_PLUGIN_CONFIG_DIR"]) / "config.json"
    lock = (directory / "inbox.lock").open("a+")
    with lock:
        if not configure:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(
                    "Reviews is already open. Close the other inbox first."
                ) from exc
            lock.truncate(0)
            json.dump(
                {
                    "session": os.environ.get("HERDR_SESSION", "main"),
                    "pane": os.environ["HERDR_PANE_ID"],
                },
                lock,
            )
            lock.flush()
        login = account()
        try:
            config = json.loads(config_path.read_text()) if config_path.exists() else {}
        except json.JSONDecodeError:
            if not configure:
                raise ValueError(
                    "Invalid config.json. Run reviews.setup to reset it."
                ) from None
            config = {}
        if configure or not config:
            config = setup(login, config if config.get("login") == login else {})
            with NamedTemporaryFile("w", dir=config_path.parent, delete=False) as temp:
                json.dump(config, temp, indent=2)
                temp.write("\n")
            Path(temp.name).replace(config_path)
            if configure:
                console.print(
                    "  Saved. Close and reopen Reviews to apply the settings."
                )
                input("  Press Enter to close.")
                return
        if config["login"].casefold() != login.casefold():
            raise RuntimeError(
                "GitHub identity changed. Run the reviews.setup action to switch accounts."
            )
        if not isinstance(config["limit"], int) or config["limit"] < 1:
            raise ValueError("Set limit to a positive integer in config.json.")
        # A different owner or repository must get a new baseline and private delivery.
        profile = hashlib.sha256(
            f"{login}:{config['repo']}".lower().encode()
        ).hexdigest()[:20]
        os.environ["REVIEWS_STATE"] = str(directory / profile)
        # Database and Codex paths are bound at import time.
        from state import CONFIG

        CONFIG.update(config)
        from runner import run_inbox

        run_inbox()


def main():
    os.umask(0o077)
    action = sys.argv[1]
    directory = Path(os.environ["HERDR_PLUGIN_STATE_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    Path(os.environ["HERDR_PLUGIN_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
    if action in ("open", "restore", "configure"):
        open_pane(directory, action)
        return

    def shutdown(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGHUP, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        inbox(directory, action == "setup")
    except (KeyboardInterrupt, EOFError):
        return
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        console.print(f"Reviews could not start · {exc}", style="bold red")
        console.print("Run the reviews.setup action to reconfigure the plugin.")
        input("Press Enter to close.")


if __name__ == "__main__":
    main()
