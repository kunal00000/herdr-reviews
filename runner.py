"""Run intake, review jobs and the Codex server for the lifetime of the inbox."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

from commands import stop_process
from conversations import HOME, SOCKET, close_finished_panes
from delivery import refresh_drafts
from reviewer import review
from sources import listen, refresh_lifecycle, resolve, sync
from state import CONFIG, STATE, connect, health


@contextmanager
def codex_server():
    HOME.mkdir(parents=True, exist_ok=True)
    auth = HOME / "auth.json"
    source = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "auth.json"
    if auth.is_symlink() and auth.readlink() != source:
        auth.unlink()
    if not auth.exists():
        auth.symlink_to(source)
    config = HOME / "config.toml"
    if not config.exists():
        config.write_text(
            'sandbox_mode = "read-only"\napproval_policy = "never"\n'
            'check_for_update_on_startup = false\ncli_auth_credentials_store = "file"\n'
        )
    # Only the inbox holding the plugin lock may replace a stale socket.
    SOCKET.unlink(missing_ok=True)
    tool = Path(__file__).with_name("review_tools.py")
    args = [str(tool), CONFIG["repo"], CONFIG["login"], str(STATE)]
    mcp = (
        "mcp_servers.reviews={command="
        + json.dumps(sys.executable)
        + ",args="
        + json.dumps(args)
        + ",tool_timeout_sec=180}"
    )
    with (STATE / "codex.log").open("w") as log:
        server = subprocess.Popen(
            ["codex", "app-server", "-c", mcp, "--listen", f"unix://{SOCKET}"],
            env=dict(os.environ, CODEX_HOME=str(HOME)),
            process_group=0,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 15
            while not SOCKET.is_socket():
                if server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"Codex server failed to start. See {log.name}")
                time.sleep(0.1)
            yield server
        finally:
            stop_process(server)
            SOCKET.unlink(missing_ok=True)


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


def repeat(stop, name, seconds, work):
    db = connect()
    while not stop.is_set():
        try:
            work(db)
        except (
            RuntimeError,
            ValueError,
            KeyError,
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ) as error:
            health(db, name, "error · " + str(error)[:160])
        stop.wait(seconds)


# The timer and the manual refresh share one GitHub polling cycle at a time.
poll_lock = threading.Lock()


def poll(db, *, include_history=False):
    with poll_lock:
        sync(db)
        refresh_lifecycle(db, include_history=include_history)
        close_finished_panes(db)
        refresh_drafts(db, include_history=include_history)


def refresh_now():
    with closing(connect()) as db:
        poll(db, include_history=True)


def run_inbox():
    from dashboard import Dashboard

    stop = threading.Event()
    workers = {}

    def process(db):
        if server.poll() is not None:
            raise RuntimeError("Codex stopped. Reopen Reviews.")
        resolve(db)
        dispatch(db, workers)
        health(db, "runner", "online")

    with codex_server() as server:
        # Finish first-run schema setup before the UI and worker connections race.
        with closing(connect()) as db:
            health(db, "slack", "connecting" if CONFIG.get("slack") else "off")
        tasks = [
            threading.Thread(
                target=repeat, args=(stop, "github", 60, poll), daemon=True
            ),
            threading.Thread(
                target=repeat, args=(stop, "runner", 3, process), daemon=True
            ),
        ]
        listener = None
        if CONFIG.get("slack"):
            listener = threading.Thread(target=listen, args=(stop,), daemon=True)
            tasks.append(listener)
        for task in tasks:
            task.start()
        try:
            Dashboard().run()
        finally:
            stop.set()
            if listener:
                listener.join(timeout=6)
