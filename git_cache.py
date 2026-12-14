"""Fetch pinned Git objects for the PR reader and review agents."""

import os
from pathlib import Path

from commands import run
from state import CONFIG, STATE


def snapshot(repo, base, head):
    cache = STATE / "git" / repo
    if not (cache / "HEAD").exists():
        run("git", "init", "--bare", cache)
        local = CONFIG["local"].get(repo)
        if local and Path(local).exists():
            common = run(
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
                cwd=local,
            )
            (cache / "objects/info/alternates").write_text(common + "/objects\n")
    fetch_commits(cache, repo, base, head)
    merge_base = run("git", "merge-base", base, head, cwd=cache)
    return cache, merge_base


def fetch_commits(cache, repo, *commits):
    # Fetch immutable object IDs. Never run hooks, builds or filters from the PR.
    run(
        "git",
        "-c",
        "credential.helper=",
        "-c",
        "credential.helper=!gh auth git-credential",
        "fetch",
        "--no-tags",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        f"https://github.com/{repo}.git",
        *commits,
        cwd=cache,
        timeout=420,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    )
