"""Shared private queue. Only a new request can schedule an automatic run."""

import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = Path(
    os.getenv(
        "REVIEWS_STATE", Path.home() / "Library/Application Support/Herdr Reviews"
    )
)
CONFIG = json.loads((ROOT / "config.json").read_text())
SESSION = "reviews"
BUILTIN_PROMPT = (ROOT / "default-review.md").read_text().strip()


def default_prompt():
    try:
        text = (STATE / "review-prompt.md").read_text().strip()
    except FileNotFoundError:
        return BUILTIN_PROMPT
    return text or BUILTIN_PROMPT


def save_prompt(value):
    if not value.strip():
        raise ValueError("Enter a review prompt before saving.")
    path = STATE / "review-prompt.md"
    if value.strip() == BUILTIN_PROMPT:
        path.unlink(missing_ok=True)
        return
    temp = path.with_suffix(".tmp")
    temp.write_text(value.strip() + "\n")
    temp.replace(path)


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
    out = run("herdr", "--session", SESSION, *args)
    return json.loads(out)["result"] if out else {}


def connect():
    os.umask(0o077)
    STATE.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(STATE / "reviews.db", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS health(name TEXT PRIMARY KEY, value TEXT, updated REAL);
        CREATE TABLE IF NOT EXISTS requests(
          event TEXT PRIMARY KEY, repo TEXT, number INTEGER, source TEXT,
          received REAL, processed INTEGER DEFAULT 0, retry REAL DEFAULT 0, error TEXT);
        CREATE TABLE IF NOT EXISTS pulls(
          repo TEXT, number INTEGER, title TEXT, author TEXT, head TEXT, base TEXT,
          updated REAL, source TEXT, assigned INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,
          PRIMARY KEY(repo, number));
        CREATE TABLE IF NOT EXISTS runs(
          id INTEGER PRIMARY KEY, repo TEXT, number INTEGER, head TEXT, base TEXT,
          status TEXT, updated REAL, tab TEXT, pane TEXT, report TEXT, error TEXT,source TEXT, requested REAL);
        CREATE TABLE IF NOT EXISTS deliveries(
            run_id INTEGER PRIMARY KEY, payload TEXT, state TEXT DEFAULT 'private',error TEXT);
        CREATE INDEX IF NOT EXISTS by_pull ON runs(repo, number, head);
    """)
    if db.execute("PRAGMA user_version").fetchone()[0] < 7:
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                db.execute("ALTER TABLE runs ADD COLUMN thread_id TEXT")
                db.execute("ALTER TABLE runs ADD COLUMN turn_id TEXT")
                db.execute(
                    "ALTER TABLE runs ADD COLUMN parent_id INTEGER REFERENCES runs(id)"
                )
                db.execute(
                    "ALTER TABLE requests ADD COLUMN strategy TEXT DEFAULT 'auto'"
                )
            if version < 2:
                db.execute("ALTER TABLE requests ADD COLUMN prompt TEXT")
                db.execute("ALTER TABLE runs ADD COLUMN prompt TEXT")
            if version < 3:
                db.execute("ALTER TABLE pulls ADD COLUMN lifecycle TEXT DEFAULT 'OPEN'")
                db.execute("ALTER TABLE pulls ADD COLUMN draft INTEGER DEFAULT 0")
            if version < 4:
                db.execute("ALTER TABLE pulls ADD COLUMN created REAL")
            if version < 5:
                db.execute("ALTER TABLE runs ADD COLUMN model TEXT")
                db.execute("""CREATE TABLE viewed_files(
                    repo TEXT,number INTEGER,base TEXT,head TEXT,path TEXT,
                    PRIMARY KEY(repo,number,base,head,path))""")
            if version < 6:
                # pulls.updated orders request sources, independently of GitHub activity.
                db.execute("ALTER TABLE pulls ADD COLUMN github_updated REAL")
            if version < 7:
                db.execute("ALTER TABLE pulls ADD COLUMN merge_state TEXT")
                db.execute("ALTER TABLE pulls ADD COLUMN checks TEXT")
                db.execute("ALTER TABLE pulls ADD COLUMN decision TEXT")
                db.execute("ALTER TABLE pulls ADD COLUMN my_review TEXT")
                db.execute("ALTER TABLE pulls ADD COLUMN comment_count INTEGER")
                db.execute("PRAGMA user_version=7")
    return db


def health(db, name, value):
    with db:
        db.execute("REPLACE INTO health VALUES(?,?,?)", (name, value, time.time()))


def request(db, event, repo, number, source, received, strategy="auto", prompt=None):
    db.execute(
        """INSERT OR IGNORE INTO requests(event,repo,number,source,received,strategy,prompt)
                  VALUES(?,?,?,?,?,?,?)""",
        (event, repo, number, source, received, strategy, prompt),
    )


def record(
    db,
    pr,
    source,
    when,
    *,
    assigned=False,
    schedule=False,
    manual=False,
    strategy="auto",
    prompt=None,
):
    repo, number = pr["repository"]["nameWithOwner"].lower(), pr["number"]
    if repo != CONFIG["repo"]:
        raise ValueError("Outside the configured repository")
    key = repo, number
    head = pr["headRefOid"]
    base = pr["baseRefOid"]
    db.execute(
        """INSERT INTO pulls(repo,number,title,author,head,base,updated,source,assigned,draft,created,github_updated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(repo,number) DO UPDATE SET title=excluded.title, author=excluded.author,
        my_review=CASE WHEN head=excluded.head THEN my_review END,
        merge_state=CASE WHEN head=excluded.head AND base=excluded.base THEN merge_state END,
        checks=CASE WHEN head=excluded.head THEN checks END,
        decision=CASE WHEN head=excluded.head THEN decision END,
        head=excluded.head, base=excluded.base, assigned=max(assigned,excluded.assigned),
        source=CASE WHEN excluded.updated>=updated THEN excluded.source ELSE source END,
        updated=max(updated,excluded.updated),
        draft=excluded.draft,created=excluded.created,github_updated=excluded.github_updated,lifecycle='OPEN',
        archived=CASE WHEN ? OR lifecycle!='OPEN' THEN 0 ELSE archived END""",
        (
            *key,
            pr["title"],
            (pr["author"] or {}).get("login", "unknown"),
            head,
            base,
            when,
            source,
            assigned,
            pr["isDraft"],
            datetime.fromisoformat(pr["createdAt"]).timestamp(),
            datetime.fromisoformat(pr["updatedAt"]).timestamp(),
            schedule or strategy == "inbox",
        ),
    )
    if not schedule:
        return
    previous = db.execute(
        """SELECT status FROM runs WHERE repo=? AND number=? AND head=?
                             ORDER BY id DESC LIMIT 1""",
        (*key, head),
    ).fetchone()
    if previous and (
        previous["status"] in ("queued", "starting", "reviewing")
        or (previous["status"] == "ready" and not manual)
    ):
        return
    db.execute(
        """UPDATE runs SET status='superseded' WHERE repo=? AND number=? AND status='queued'""",
        key,
    )
    if strategy == "auto":
        setting = db.execute("SELECT value FROM health WHERE name='repeat'").fetchone()
        strategy = setting[0] if setting else "follow"
    parent = None
    if strategy == "follow":
        parent = db.execute(
            """SELECT id,thread_id FROM runs WHERE repo=? AND number=? AND
            status='ready' AND thread_id IS NOT NULL ORDER BY id DESC LIMIT 1""",
            key,
        ).fetchone()
    db.execute(
        """INSERT INTO runs(repo,number,head,base,status,updated,source,requested,parent_id,thread_id,prompt,model)
        VALUES(?,?,?,?,'queued',?,?,?,?,?,?,(SELECT value FROM health WHERE name='model'))""",
        (
            *key,
            head,
            base,
            time.time(),
            source,
            when,
            parent["id"] if parent else None,
            parent["thread_id"] if parent else None,
            prompt or default_prompt(),
        ),
    )


def inbox(db, archived=False):
    return db.execute(
        """SELECT p.*,r.id,r.tab,r.pane,r.report,r.error,r.head AS reviewed,r.parent_id,r.thread_id,
        (SELECT max(id) FROM runs WHERE repo=p.repo AND number=p.number
          AND status='ready' AND thread_id IS NOT NULL) AS prior_id,
        d.state AS delivery,d.error AS delivery_error,
        coalesce(json_array_length(d.payload,'$.comments'),0) AS findings,
        CASE WHEN r.id IS NULL THEN 'waiting'
             WHEN p.head!=r.head AND r.status='ready' THEN 'changed'
             ELSE r.status END AS status
        FROM pulls p LEFT JOIN runs r ON r.id=(SELECT max(id) FROM runs WHERE repo=p.repo AND number=p.number)
        LEFT JOIN deliveries d ON d.run_id=r.id
        WHERE p.archived=? ORDER BY p.github_updated DESC, p.number DESC""",
        (archived,),
    ).fetchall()
