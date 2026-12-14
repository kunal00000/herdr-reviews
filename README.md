# Herdr Reviews

Run `herdr session attach reviews`. The Inbox tab stays in this session. Each fresh review opens an interactive Codex tab in the same workspace. Follow-ups reuse the last completed review conversation. Up to two read-only Codex reviews run concurrently.

## Install on macOS

Install Git, Xcode Command Line Tools, uv, Node.js, GitHub CLI, Herdr, Codex CLI and the Composio CLI with `listen` support. Authenticate GitHub CLI and Codex under your own account. This version expects a Slack connection in Composio and a Codex CLI login stored in `~/.codex/auth.json`.

Clone the repository once in a stable location. Open the project directory and run

```sh
uv sync --frozen
cp -n config.example.json config.json
gh api user --jq .login
```

Edit `config.json` before starting. Set `login` to the GitHub login printed above and `repo` to the lowercase `owner/repository` you want to monitor. Fill in your Slack member ID, workspace ID and Composio connected account ID. Leave `local` empty or map the repository name to an absolute checkout path so Git can reuse local objects. Keep this file private.

The following commands install per-user background services and open the inbox. Use one installation per macOS account because the services share a session name and local data directory.

```sh
uv run manage.py start
uv run manage.py status
herdr session attach reviews
```

The first sync lists existing assignments for manual review. New requests can start Codex automatically. Reports are private by default. Check **Settings** before enabling GitHub drafts or posting.

## Using the inbox

**Focus** opens by default. Click **Focus ⇄** to try **Classic** with review status and request source. The inbox remembers your choice. In Focus, each PR takes one line. The merge column shows GitHub’s current merge state. Checking means GitHub hasn’t returned a result yet. The sidebar separates CI, reviews and merge status. A completed Codex review and a GitHub approval can both coexist with conflicts.

The inbox and History group PRs by author. The inbox starts with **Last 4d** enabled. It shows PRs updated on GitHub within the past 96 hours. Click the toggle or press L to include older PRs. Each section is sorted by GitHub’s latest update time. The age at the right uses that same time. Authors with the most recent updates appear first, with your section last in All. Hover over an author’s avatar or initials to see the full handle. Click the heading to collapse or reopen that section. History includes all dates. The filter never archives a PR, closes a tab or changes review scheduling.

The list opens at full width. Click a PR, use ↑ or ↓ to change rows, or press → to preview the highlighted PR on the right. The sidebar follows the selection. From the sidebar, press → for Diff, then → for Activity and → again for Threads. In either conversation view, ← opens Diff. Tab switches between Diff and your last conversation view. X expands the current thread or file. Click Expand or press X in the sidebar to read the full report. The action bar applies to the highlighted PR even with the sidebar hidden. Switching filters or hiding the selected PR closes its preview. Esc also works. The header shows the delivery mode. The bottom line shows service health.

| Key | Action |
| --- | --- |
| Enter | Start a private review from the list, sidebar, diff or comments. Follow up in the last completed Codex thread when available. Otherwise start fresh. |
| 1 / 2 / 3 | Show **All**, **Mine** or **Others**. |
| L | Toggle **Last 4d** in the inbox. |
| C / V | Open the PR activity timeline or the file diff. |
| G | Preview a manual approval for the displayed commit. Click Approve or press Y to confirm. Press ← to cancel. |
| U | Collapse all authors, or expand all if any are collapsed. Press ← to clear a filter. |
| E | Edit your default review prompt or ask Codex to suggest a prompt for the selected PR. |
| R | **Review** or **Fresh review** starts an independent Codex conversation on the latest commit. |
| F | **Follow up** opens the previous conversation, checks each old finding for a fix and reviews the full current diff for new issues. Available after a completed review. |
| T | **Chat** opens the live Codex tab or reopens the saved thread. Type to steer the review or ask questions after it finishes. Use Herdr's Inbox tab to return. The left arrow inside Codex edits text normally. |
| D | Preview a pending GitHub review. Y creates the draft. Use O to edit and submit it on GitHub. |
| P | Preview a comment review under your GitHub account. Y publishes it immediately. |
| M | **Settings** controls the review model, automatic delivery and repeat requests. Press 6 to choose a model from your Codex server, then → to select it. Save to apply it to future reviews. Choose Private (1), Auto-draft (2) or Auto-post (3). Select Follow up (4, default) or Start fresh (5). Save settings or press Y. |
| O | Open the PR on GitHub. |
| A / H | Archive or restore the selected PR / toggle archived history. |

Manual runs stay private. Automatic delivery defaults to private. Follow-up reports include the status of previous findings. Only current issues get inline comments. Chat after a review never changes the saved report or initiates publishing. Reports with no findings stay private under either automatic delivery mode. GitHub actions use the reviewed head SHA and check the latest head, PR state, existing pending reviews and previous submissions. A pending review must be finished on GitHub. Findings are attached to added lines when possible. Other findings go in the review body. Automatic reviews never approve, request changes, merge or reply on Slack.

**Approve** is available from the inbox and reader. It sends only an approval for the commit shown in the confirmation. It leaves saved comments private and never merges the PR. It checks GitHub again before submitting and stops on changed commits, closed PRs, drafts, your own PRs, pending reviews or duplicate approvals. Finish pending reviews on GitHub first.

## Reading a PR

Click **Activity**, click a count in the **Comments** column or press C for the full GitHub conversation. The description and branch summary come first. Commits, reviewer requests, comments, reviews, approvals and other GitHub timeline events follow in chronological order. Replies stay under the original inline comment, just as in a GitHub review. Use ↑ and ↓ to scroll, or Home and End to jump. Click a blue filename to see the corresponding diff. Click the avatar on a comment to open its thread with the original code excerpt. Press C to return to the timeline at the same position.

In Activity, press X or choose **More → Focus** to hide the header and card outlines without losing your place. X or Esc brings it back. **More** also holds Top, Latest, Refresh, GitHub, Approve and the review or chat action. The keyboard shortcuts work while reading.

GitHub avatars appear in the sidebar, Activity and Threads. Hover over a portrait or initials to see the full handle. In Activity, clicking either opens the corresponding comment thread. Initials also appear in the compact thread index and diff. Search still matches full handles. The inbox requests 64-pixel avatars from GitHub as they appear and reuses them in memory. If the terminal lacks native graphics or a photo is unavailable, initials stay visible.

Activity and Threads display Markdown tables and read-only task lists. GitHub screenshots in Markdown or HTML load as they scroll into view. Click a preview to open the original. Linked badges open their destination on click. Third-party images stay as links and never load automatically. A preview is limited to 6 MiB and 12 megapixels, scaled to fit 960 × 600, and uses the first frame of animations. The reader loads two at a time and caches the last eight thumbnails in memory. If an image is unavailable or too large, the link still works.

Choose **Threads** or press → from Activity for the searchable thread list. Clicking an excerpt in the sidebar opens that thread directly. Use ↑ and ↓ or click **Prev** and **Next** to move between conversations. Each thread includes its replies and a short excerpt of the original code when GitHub supplies it. Press → to expand and scroll. Press ← to collapse, then ← again to see the corresponding diff. Older comments keep their original context. The GitHub button opens the selected discussion when it has a direct link.

- **All** clears filters and lists Codex findings and GitHub conversations first. Bot notices follow human comments. Reports, votes and the PR description are at the end.
- **Open** shows unresolved GitHub review threads when resolution data is available. **File** filters to the file you came from in Diff.
- Press / or click the search field to find an author, path, comment or reply. Enter moves to the results. Esc in the search field clears it. Typing in search never starts a review.

**Diff** uses the Git merge base and PR head at the time the reader opens. Use ↑ and ↓ to move between files, click a directory to fold it, or press X to expand the code and scroll with the arrow keys. Shift+← and Shift+→ pan across long lines. Press B for unchanged context around the edits. Click an inline annotation to read its thread. Git shows a summary for binary files. Press ← to return.

**Mark viewed** or Space tracks files locally for that exact comparison. It never updates GitHub. Refresh or Ctrl+R reloads the remote discussion and commit information. Chat opens the Codex conversation in Herdr. Use Review for a first private run. The reader does not post replies or change the working tree.

The dashboard uses a charcoal palette based on VS Code Dark Modern. At startup it reads the Codex terminal sidebar width preference, bounded to 32–65%. Compact views hide the source, status text or age as needed to keep PRs on one line.

## Review prompts

The [default prompt](default-review.md) starts with what changed and why, checks behavior against intent, then looks for a simpler implementation. It asks for prioritized comments with concrete scenarios, impact and fixes. The chat opens with the PR number and the full review prompt selected when the review was queued. The runner supplies the pinned commits separately. It leaves the PR description out of both the agent input and the review directory. Follow-ups refer to the conversation history without copying earlier reports into the prompt.

Select a PR and click **Prompt**. Edit the text directly. The arrow keys move the cursor in this editor. Use **Back** or Esc to discard changes.

- **Suggest** (Ctrl+G) asks Codex for a draft using the current text, PR title and the first 60 changed filenames, statuses and line counts. Review or undo the suggestion before using it. Suggesting never queues a review or saves a new default.
- **Run once**, **Fresh once** or **Follow up once** starts a private manual review with the edited prompt. Your saved default stays unchanged.
- **Save default** (Ctrl+S) applies the current text to future manual and automatic reviews. Queued reviews keep their original instructions. **Saved** reloads your preference. **Built-in** loads [the original criteria](default-review.md). Save after choosing Built-in to reset your preference.
- Custom defaults live in `~/Library/Application Support/Herdr Reviews/review-prompt.md`. The runner supplies the repo and commit range, fixed read-only rules, follow-up comparison instructions and Markdown headings for GitHub comments.

## Requests

- The inbox also lists your own open PRs, including drafts. Listing them never queues a review. Use **Mine** to review your changes manually.
- On each GitHub sync the runner checks the state of tracked PRs. When a PR merges or closes, it moves to History. The runner closes its matching Codex panes, preserving unrelated splits and saved reports. Reviewer removal alone does not trigger pane cleanup.
- Every minute, `gh` looks for open direct assignments to the configured GitHub account in the configured repository. A new reviewer request event can queue a review. The initial backlog stays manual. A push alone cannot queue a review. Team requests and mentions are outside this filter.
- Composio listens for incoming one-to-one DMs in the configured Slack workspace. A bare PR link for that repository adds the PR to your inbox for manual review. Links to individual GitHub reviews (`#pullrequestreview-…`) are ignored even with an explicit ask. Other PR links in the same message are handled separately. Only a message containing both the PR link and an explicit request such as “could you review this?” or “PTAL” can start an automatic Slack review. This is a phrase filter. Unusual wording and asks split across messages can be missed. Bots, groups, edits, self-DMs, channels and other repositories are ignored.
- Review requests for the same PR and head SHA share a run. A new request after a commit change schedules a new run. Closed PRs and drafts are skipped automatically. Use R to retry after errors.
- The Codex process reads the merge-base diff and committed files from a private bare Git repository. The user's working tree stays untouched. These are static reviews. Codex does not build or run PR code. The runner tracks the exact review turn on a private Codex app server. Codex stays interactive after the report is saved. If you close the tab, Chat reopens the same conversation.

## Operations

The Mac must be awake, logged in and connected. GitHub catches up with still-open assignments. The Slack listener reconnects and replays locally received files, but DMs sent during downtime may be missed. Composio temporarily writes DM events under a private spool. The runner removes processed payloads and stores only event keys, PR identifiers and timestamps for matching requests. DM text is never included in the Codex prompt.

Three per-user LaunchAgents run the coordinator (`io.github.herdr-reviews`), named Herdr server (`io.github.herdr-reviews.session`) and Codex app server (`io.github.herdr-reviews.codex`). Codex uses a private Unix socket. The runner checks for the Inbox every 15 seconds. From this directory run

```sh
.venv/bin/python manage.py status
.venv/bin/python manage.py stop
.venv/bin/python manage.py start
```

Stop pauses intake and dispatch until restarted or the next login. It leaves the session and existing jobs running. To disable automatic startup permanently, stop the runner and move its plist out of `~/Library/LaunchAgents`. The session and Codex plists can also be unloaded and removed after the workers have finished.

Configuration lives in ignored `config.json`. The SQLite database, cached Git objects, reports, Codex home, temporary events and service logs live under `~/Library/Application Support/Herdr Reviews/`. The Codex home links to the existing CLI login. The runner uses the existing `gh`, `composio`, `codex` and `herdr` installations. Preserve the virtual environment when moving this project or regenerate the launch agent paths. Run `uv sync --frozen`, `uv run pytest -q` and `uv run ruff check .` for development. Tests use disposable databases and mocked external writes.
