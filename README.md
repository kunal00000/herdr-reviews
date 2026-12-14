# Herdr Reviews

Review GitHub pull requests in your current [Herdr](https://herdr.dev/) workspace. Browse diffs, read the conversation, and open interactive Codex reviews in adjacent tabs. Follow up in the same thread after a change, or start fresh. Reports stay private by default.

## Install

Use Herdr 0.9.5 or later on macOS or Linux. The Herdr server needs Git, [uv](https://docs.astral.sh/uv/), GitHub CLI (`gh`) and a recent Codex CLI with Unix socket support for `app-server` and `--remote` on its PATH. Linux uses `xdg-open` for browser links. The installer runs `uv sync --frozen --no-dev` to set up Python 3.13+ and dependencies.

Sign in with `gh auth login` and `codex login` if needed. Reviews requires a file-based Codex login in `$CODEX_HOME/auth.json` (normally `~/.codex/auth.json`). From a shell inside your Herdr workspace run

```sh
herdr plugin install kunal00000/herdr-reviews
herdr plugin action invoke reviews.open
```

1. Check the detected GitHub login. Confirm the suggested repository or type `owner/repository`.
2. Optionally enable Slack DM intake if the Composio CLI with `listen` support is installed. Supply your Slack member ID, Slack workspace ID and Composio connected account ID. GitHub works independently.
3. Choose whether to reopen Reviews when this Herdr session starts. Save to open the inbox.

The first sync lists existing review requests and your open PRs. Press **L** to include PRs older than four days. New direct requests automatically start Codex reviews, using your Codex quota. Press **M** to check model and delivery settings. Press **E** on a PR to customize the review prompt.

**One inbox at a time.** Opening Reviews again focuses the existing tab in that session. Keep it open to receive requests. You can switch tabs or detach while the Herdr server continues running. Wait for reviews to finish before closing the inbox with **Ctrl+Q**. Closing it stops the watcher, the optional listener and the private Codex server, which can interrupt ongoing reviews and chats.

## Configure and update

Run `herdr plugin action invoke reviews.setup` to change repository, Slack settings or startup behavior. Close and reopen Reviews to apply changes. Each GitHub account and repository has its own history, prompt, first-sync baseline and delivery preferences. Switching back restores those settings.

For advanced settings, `herdr plugin config-dir reviews` prints the directory containing `config.json`. The [example](config.example.json) shows the GitHub-only defaults. Set `limit` to the number of concurrent reviews. Optionally map the lowercase repository name in `local` to an absolute checkout path to reuse Git objects. Keep configuration and state private.

You can bind **Open PR reviews** to an unused shortcut in your Herdr configuration. For example, if `prefix+r` is free, add

```toml
[[keys.command]]
key = "prefix+r"
type = "plugin_action"
command = "reviews.open"
description = "Open PR reviews"
```

Close the inbox before running `herdr plugin update reviews` or `herdr plugin uninstall reviews`. If you already run the older standalone version, stop its intake before switching to the plugin to prevent duplicate reviews. This plugin uses separate storage and does not migrate previous reports or change login services.

## Using the inbox

**Focus** opens by default. Click **Focus ⇄** to try **Classic** with review status and request source. The inbox remembers your choice. In Focus, each PR takes one line. The merge column shows GitHub’s current merge state. Checking means GitHub hasn’t returned a result yet. The sidebar separates CI, reviews and merge status. A completed Codex review and a GitHub approval can both coexist with conflicts.

The inbox and History group PRs by author. The inbox starts with **Last 4d** enabled. It shows PRs updated on GitHub within the past 96 hours. Click the toggle or press L to include older PRs. Each section is sorted by GitHub’s latest update time. The age at the right uses that same time. Authors with the most recent updates appear first, with your section last in All. Hover over an author’s avatar or initials to see the full handle. Click the heading to collapse or reopen that section. History includes all dates. The filter never archives a PR, closes a tab or changes review scheduling.

The list opens at full width. Click a PR, use ↑ or ↓ to change rows, or press → to preview the highlighted PR on the right. The sidebar follows the selection. From the sidebar, press → for Diff, then → for Activity and → again for Threads. In either conversation view, ← opens Diff. Tab switches between Diff and your last conversation view. X expands the current thread or file. Click Expand or press X in the sidebar to read the full report. The action bar applies to the highlighted PR even with the sidebar hidden. Switching filters or hiding the selected PR closes its preview. Esc also works. The header shows the delivery mode. The bottom line shows service health.

| Key | Action |
| --- | --- |
| Enter | Follow up in the last completed Codex thread using your delivery setting. With no previous thread, start a private review. |
| 1 / 2 / 3 | Show **All**, **Mine** or **Others**. |
| L | Toggle **Last 4d** in the inbox. |
| C / V | Open the PR activity timeline or the file diff. |
| G | Preview a manual approval for the displayed commit. Click Approve or press Y to confirm. Press ← to cancel. |
| U | Collapse all authors, or expand all if any are collapsed. Press ← to clear a filter. |
| E | Edit your default review prompt or ask Codex to suggest a prompt for the selected PR. |
| R | **Review** or **Fresh review** starts a private, independent Codex conversation on the latest commit. |
| F | **Follow up** opens the previous conversation, checks each old finding for a fix and reviews the full current diff for new issues. Available after a completed review. |
| T | **Chat** opens the live Codex tab or reopens the saved thread. Type to steer the review or ask questions after it finishes. Use Herdr's Reviews tab to return. The left arrow inside Codex edits text normally. |
| Ctrl+R | **Refresh** syncs requests, PR details, merge status and pending reviews with GitHub, including history. |
| D | Preview a pending GitHub review. Y creates the draft. Use O to edit it on GitHub. |
| P | **Post** previews the current GitHub draft or a private report. Y publishes it as a comment review. |
| M | **Settings** controls the review model, automatic delivery and repeat requests. Press 6 to choose a model from your Codex server, then → to select it. Save to apply it to future reviews. Choose Private (1), Auto-draft (2) or Auto-post (3). Select Follow up (4, default) or Start fresh (5). Save settings or press Y. |
| O | Open the PR on GitHub. |
| A / H | Archive or restore the selected PR / toggle archived history. |

For stacked changes, fresh and follow-up reviews use the full chain of open parent and dependent PRs in the same repository. Reviews matches branches and commits, fetches their revisions for offline inspection and scopes findings to the selected PR. The prompt contains no PR descriptions. If stack lookup fails, Codex is asked to note that limitation.

The prompt asks Codex to call the read-only `inspect_pr` tool on every review. It checks live GitHub status and retrieves every page of reviews, inline replies and general comments, including resolved and outdated threads. The tool writes the discussion to the run's private directory so Codex can read long threads in full. The PR description stays out of the prompt and the discussion file.

On follow-ups, Codex checks prior findings against the latest explanations and code. The previous findings section stays in the local report. Only issues explicitly marked new qualify for delivery. Findings on the same right-side line as a resolved thread or one with replies stay local too. If the live check is missing, the revisions differ, thread state is unavailable or the discussion changes during review, the report stays private. Use Follow up to check again.

Delivery defaults to Private. Auto-draft and Auto-post apply to incoming review requests and to follow-ups you start yourself, including Enter and F. Fresh manual reviews stay private. Chat after a review never changes the saved report or initiates publishing. Reports with no findings stay private under either automatic delivery mode. GitHub actions use the reviewed head SHA and check the latest head, PR state, existing pending reviews and previous submissions. Post rechecks the draft against your preview before submitting. Use GitHub to finish a draft that Reviews cannot match. Findings are attached to added lines when possible. Other findings go in the review body. Automatic reviews never approve, request changes, merge or reply on Slack.

**Approve** is available from the inbox and reader. It sends only an approval for the commit shown in the confirmation. It leaves saved comments private and never merges the PR. It checks GitHub again before submitting and stops on changed commits, closed PRs, drafts, your own PRs, pending reviews or duplicate approvals. Finish pending reviews first.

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

The [default prompt](default-review.md) starts with the intent of the change, checks behavior against intent, then looks for a simpler implementation. It asks for prioritized comments with concrete scenarios, impact and fixes. Fresh reviews open with the PR number and the full prompt selected when the review was queued. Follow-ups use a short request in the existing chat and mention a push only when the head changed. Live GitHub checks, stack context and report formatting apply in the background. The runner supplies the pinned commits separately. It leaves the PR description out of both the agent input and the review directory. Follow-ups refer to the conversation history without copying earlier reports into the prompt.

Select a PR and click **Prompt**. Edit the text directly. The arrow keys move the cursor in this editor. Use **Back** or Esc to discard changes.

- **Suggest** (Ctrl+G) asks Codex for a draft using the current text, PR title and the first 60 changed filenames, statuses and line counts. Review or undo the suggestion before using it. Suggesting never queues a review or saves a new default.
- **Run once** and **Fresh once** start a private review. **Follow up once** uses your delivery setting. All three use the edited prompt without changing your saved default.
- **Save default** (Ctrl+S) applies the current text to future fresh reviews, manual and automatic. Queued reviews keep their original instructions. **Saved** reloads your preference. **Built-in** loads [the original criteria](default-review.md). Save after choosing Built-in to reset your preference.
- Custom defaults live in `review-prompt.md` under the active profile’s state directory. The runner supplies the repo and commit range, fixed read-only rules, follow-up comparison instructions and Markdown headings for GitHub comments.

## Requests

- The inbox also lists your own open PRs, including drafts. Listing them never queues a review. Use **Mine** to review your changes manually.
- On each GitHub sync the runner checks the state of tracked PRs. When a PR merges or closes, it moves to History. The runner closes its matching Codex panes, preserving unrelated splits and saved reports. Reviewer removal alone does not trigger pane cleanup.
- Every minute, `gh` looks for open direct assignments to the configured GitHub account in the configured repository. A new reviewer request event can queue a review. The initial backlog stays manual. A push alone cannot queue a review. Team requests and mentions are outside this filter.
- When enabled, Composio listens for incoming one-to-one DMs in the configured Slack workspace. A bare PR link for that repository adds the PR to your inbox for manual review. Links to individual GitHub reviews (`#pullrequestreview-…`) are ignored even with an explicit ask. Other PR links in the same message are handled separately. Only a message containing both the PR link and an explicit request such as “could you review this?” or “PTAL” can start an automatic Slack review. This is a phrase filter. Unusual wording and asks split across messages can be missed. Bots, groups, edits, self-DMs, channels and other repositories are ignored.
- Review requests for the same PR and head SHA share a run. A new request after a commit change schedules a new run. Closed PRs and drafts are skipped automatically. Use R to retry after errors.
- The Codex process reads the merge-base diff and committed files from a private bare Git repository. The user's working tree stays untouched. These are static reviews. Codex does not build or run PR code. The runner tracks the exact review turn on a private Codex app server. Codex stays interactive after the report is saved. If you close the tab, Chat reopens the same conversation.

## Data and availability

The host must be running and connected. GitHub catches up with still-open assignments. The optional Slack listener reconnects and replays locally received files. DMs sent during downtime may be missed. Composio temporarily writes events to a private spool. Reviews removes processed payloads and stores matching event keys, PR identifiers and timestamps. DM text stays out of the Codex prompt.

Herdr provides the plugin configuration and state directories. The state directory contains a lock and a private Unix socket. Each profile stores its SQLite database, Git objects, reports, custom prompt, Codex home, server log and temporary events there. The private Codex home links to the existing CLI login. Reviews sends code and GitHub discussions to your configured Codex model and uses your GitHub credentials for GitHub actions. Only enable automatic posting if you want findings published under your account.

## Extend the plugin

Fork the repository, clone your fork and run these commands from the checkout. Use a separate Herdr profile or uninstall the GitHub copy first because both use the plugin ID `reviews`.

```sh
uv sync --frozen
uv run pytest -q
uv run ruff check .
herdr plugin link "$PWD" --enabled
herdr plugin action invoke reviews.open
```

Close and reopen Reviews after Python changes. Run `herdr plugin unlink reviews` to remove the development link. Tests use disposable databases and mocked external writes.

| To change | Start with |
| --- | --- |
| Herdr actions, tab entrypoints and startup | [herdr-plugin.toml](herdr-plugin.toml) and [plugin.py](plugin.py) |
| Review criteria shared by a fork | [default-review.md](default-review.md) |
| Incoming requests and deduplication | [sources.py](sources.py) and [state.py](state.py) |
| Codex conversations and job execution | [conversations.py](conversations.py), [runner.py](runner.py) and [reviewer.py](reviewer.py) |
| Inbox, PR reader and appearance | [dashboard.py](dashboard.py), [reader.py](reader.py) and [palette.py](palette.py) |
| GitHub drafts, publishing and approvals | [delivery.py](delivery.py) |

See [Herdr’s plugin guide](https://herdr.dev/tui/docs/plugins/) for manifest fields and action contexts.
