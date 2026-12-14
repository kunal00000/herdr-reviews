"""Keep the inbox open and dispatch queued jobs into dedicated tabs."""

import fcntl
import shlex
import sqlite3
import subprocess
import threading
import time

from conversations import close_finished_panes
from reviewer import review
from sources import listen, refresh_lifecycle, resolve, sync
from state import CONFIG, ROOT, STATE, connect, health, herdr

PYTHON = str(ROOT / ".venv/bin/python")
DASHBOARD = str(ROOT / "dashboard.py")


def foreground(pane):
    info = herdr("pane", "process-info", "--pane", pane)["process_info"]
    return [
        p["argv"] for p in info["foreground_processes"] if p["pid"] != info["shell_pid"]
    ]


def ensure_dashboard():
    workspace = next(
        (
            w
            for w in herdr("workspace", "list")["workspaces"]
            if w["label"] == "reviews"
        ),
        None,
    )
    if workspace:
        wid = workspace["workspace_id"]
        tabs = herdr("tab", "list", "--workspace", wid)["tabs"]
        inbox = {t["tab_id"] for t in tabs if t["label"] == "Inbox"}
        panes = herdr("pane", "list", "--workspace", wid)["panes"]
        for p in panes:
            if p["tab_id"] not in inbox:
                continue
            commands = foreground(p["pane_id"])
            if any(DASHBOARD in args for args in commands):
                return wid
            if not commands and p.get("cwd") == str(ROOT):
                pane = p["pane_id"]
                break
        else:
            created = herdr(
                "tab",
                "create",
                "--workspace",
                wid,
                "--label",
                "Inbox",
                "--cwd",
                ROOT,
                "--no-focus",
            )
            pane = created["root_pane"]["pane_id"]
    else:
        created = herdr(
            "workspace", "create", "--label", "reviews", "--cwd", ROOT, "--no-focus"
        )
        wid = created["workspace"]["workspace_id"]
        pane = created["root_pane"]["pane_id"]
        herdr("tab", "rename", created["tab"]["tab_id"], "Inbox")
    herdr("pane", "run", pane, shlex.join([PYTHON, DASHBOARD]))
    return wid


def fail(db, run_id, message):
    with db:
        db.execute(
            """UPDATE runs SET status='failed',error=?,updated=?
                      WHERE id=? AND status IN ('starting','reviewing')""",
            (message, time.time(), run_id),
        )


def dispatch(db, workers):
    # Codex owns the conversation. Reattach after a runner restart using the exact
    # turn ID so subsequent chat messages cannot replace the review report.
    for run_id in list(workers):
        if not workers[run_id].is_alive():
            fail(db, run_id, "Review interrupted. Open the agent to inspect it.")
            del workers[run_id]
    jobs = db.execute("""SELECT * FROM runs WHERE status IN ('starting','reviewing','queued')
        ORDER BY status='queued',id""").fetchall()
    for job in jobs:
        run_id = job["id"]
        if run_id in workers or len(workers) >= CONFIG["limit"]:
            continue
        if job["status"] == "reviewing" and not job["turn_id"]:
            fail(
                db,
                run_id,
                "Interrupted before tracking a turn. Check the agent or retry.",
            )
            continue
        with db:
            if not db.execute(
                """UPDATE runs SET status='starting',updated=? WHERE id=?
                AND status=?""",
                (time.time(), run_id, job["status"]),
            ).rowcount:
                continue
        worker = threading.Thread(target=review, args=(run_id,), daemon=True)
        worker.start()
        workers[run_id] = worker


def poll():
    db = connect()
    while True:
        try:
            sync(db)
            refresh_lifecycle(db)
            close_finished_panes(db)
        except (
            RuntimeError,
            ValueError,
            KeyError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as error:
            health(db, "github", "error · " + str(error)[:120])
        time.sleep(60)


def main():
    db = connect()
    lock = (STATE / "runner.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    for target in (poll, listen):
        threading.Thread(target=target, daemon=True).start()
    workers = {}
    refresh = 0
    while True:
        try:
            if time.time() >= refresh:
                ensure_dashboard()
                refresh = time.time() + 15
            resolve(db)
            dispatch(db, workers)
            health(db, "runner", "online")
        except (
            RuntimeError,
            ValueError,
            KeyError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as error:
            health(db, "runner", "error · " + str(error)[:180])
            refresh = 0
        time.sleep(3)


if __name__ == "__main__":
    main()
