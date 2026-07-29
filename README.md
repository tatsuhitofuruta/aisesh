# aisesh

Full-text search across your local Claude Code and Codex CLI session logs — from the terminal or a local web dashboard.

![aisesh dashboard](docs/screenshot.png)

## Why

If you use both Claude Code and Codex, your conversation history ends up split across two directory trees of JSONL files with no search on top. A week later you know you *discussed* that timezone bug with one of them, but not which tool, which project, or which session. `grep -r` over gigabytes of JSONL sort of works, until you hit tool-call noise, harness-injected boilerplate, and Codex resume sessions scattered across multiple rollout files.

aisesh indexes both log formats into one local SQLite FTS5 database and gives you a single place to ask "where did I talk about this?" — then hands you the exact resume command to reopen that session.

## Features

- One search across Claude Code and Codex CLI sessions
- Web dashboard (`aisesh serve`): search, session list, source/project filters, one-click copy of the resume command
- CLI search with filters: `--source`, `--project`, `--role`, `--days`
- CJK-friendly substring matching (FTS5 trigram tokenizer), so Japanese queries work without word segmentation
- Indexes only what you said and what the assistant said — tool results and harness-injected noise are excluded
- Codex resume sessions are grouped by thread ID, not shown as separate fragments
- Incremental indexing: only new or changed files are re-read
- Single file, stdlib only, no dependencies to install
- Everything stays on your machine — no network calls, and the dashboard binds to 127.0.0.1

## Requirements

- Python 3.9+
- SQLite 3.34+ (for the FTS5 trigram tokenizer)
- Claude Code and/or Codex CLI logs in their default locations

## Install

```sh
git clone https://github.com/tatsuhitofuruta/aisesh.git
ln -s "$PWD/aisesh/aisesh.py" /usr/local/bin/aisesh
```

That's it — no `pip install`.

## Usage

```sh
aisesh index            # build or update the index
aisesh search "timezone bug"
aisesh search "auth refactor" --source codex --days 30
aisesh search "migration" --project myapp --role user -n 20
aisesh recent           # recently active sessions
aisesh stats            # sessions/messages per source, index size
aisesh index --rebuild  # rebuild the index from scratch
```

Search output looks like this (one line of context around each hit, plus the command to resume that session):

```
2026-07-28 [claude] webapp — Fix timezone handling in reminder emails
  user: …mails go out at 3am local time instead of 9am. Looks like a timezone bug in the scheduler.
  ↩ claude --resume a1b2c3d4-…

2026-07-23 [codex] api-server — Timezone in cron reports
  assi: …e cron job renders dates in UTC. Formatting with the tenant timezone fixes the report header.
  ↩ codex resume e9f0a1b2-…
```

On the author's machine (2026-07), the first index of ~2,400 session files / ~165k messages took about 60 seconds; incremental updates take under a second. The index is ~670 MB for ~5 GB of raw logs.

### Environment variables

| Variable      | Meaning                                            |
|---------------|----------------------------------------------------|
| `AISESH_DB`   | index path (default: `~/.cache/aisesh/index.db`)   |
| `AISESH_PORT` | dashboard port (default: `8378`)                   |

## Dashboard

```sh
aisesh serve
```

Starts a local web UI at `http://127.0.0.1:8378` with search, a browsable session list, source/project/time-range filters, and a copy button for each session's resume command. The server only listens on localhost.

## SeshBar (macOS menu bar, optional)

A small menu bar companion for macOS:

```sh
cd SeshBar && ./build.sh   # installs to ~/Applications
```

The menu offers Open Dashboard, Reindex, Restart Server, and Quit (the server keeps running when you quit). If the server isn't running when SeshBar starts, it launches one. To keep it running across logins, install a LaunchAgent:

```xml
<!-- ~/Library/LaunchAgents/com.aisesh.seshbar.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.aisesh.seshbar</string>
  <key>ProgramArguments</key>
  <array><string>/Users/YOU/Applications/SeshBar.app/Contents/MacOS/SeshBar</string></array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
```

```sh
launchctl load ~/Library/LaunchAgents/com.aisesh.seshbar.plist
```

## How it works

- **Sources.** Claude Code sessions are read from `~/.claude/projects/<slug>/*.jsonl`; Codex sessions from `~/.codex/sessions/**/rollout-*.jsonl` plus the archived-session directories, with titles taken from `~/.codex/session_index.jsonl`.
- **Index.** Messages go into a SQLite FTS5 table with `tokenize='trigram'`, which is what makes substring search work for CJK text. Queries shorter than 3 characters fall back to an escaped `LIKE` scan. The database lives at `$XDG_CACHE_HOME/aisesh/index.db` by default.
- **What gets indexed.** User messages and the assistant's own prose. Tool results, system reminders, and harness-injected instruction blocks are skipped — they dominate raw logs but are almost never what you're searching for. Delegation payloads (e.g. task text handed to a subagent) are kept.
- **Incremental updates.** `aisesh index` only re-reads files that are new or have changed since the last run, so keeping the index fresh is cheap.
- **Codex threads.** Resuming a Codex session creates a new rollout file; aisesh groups these by thread ID so a resumed conversation appears as one session.
- **Privacy.** Everything stays local. aisesh makes no network requests, sends no telemetry, and the dashboard binds to 127.0.0.1 only.

## Caveats

The Claude Code and Codex log formats are undocumented internals, not stable APIs. A future version of either tool may change them and break parsing. The parsers are defensive — malformed or unrecognized lines are skipped silently — but expect occasional maintenance. Verified against Claude Code and Codex (Desktop and CLI) as of 2026-07.

## License

MIT
