#!/usr/bin/env python3
"""aisesh — cross-CLI session search for Claude Code and Codex.

Answers "where did I discuss that?" across every AI coding session on your
machine, from the terminal or a local web dashboard.

Data sources:
  - Claude Code: ~/.claude/projects/<slug>/<uuid>.jsonl
  - Codex:       ~/.codex/sessions/**/rollout-*.jsonl, ~/.codex/archived_sessions/,
                 ~/.codex/sessions-archive/
Index: ~/.cache/aisesh/index.db (SQLite FTS5 trigram — CJK substring search works)

Environment variables:
  AISESH_DB    override index path (default: $XDG_CACHE_HOME/aisesh/index.db)
  AISESH_PORT  override default serve port (default: 8378)
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HOME = Path.home()
DB_PATH = Path(os.environ.get("AISESH_DB")
               or Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache")
               / "aisesh" / "index.db")
DEFAULT_PORT = int(os.environ.get("AISESH_PORT") or 8378)
CLAUDE_DIR = HOME / ".claude" / "projects"
CODEX_DIRS = [HOME / ".codex" / "sessions", HOME / ".codex" / "archived_sessions",
              HOME / ".codex" / "sessions-archive"]
CODEX_INDEX = HOME / ".codex" / "session_index.jsonl"
# Claude Code names project dirs by flattening the cwd: "/" and "." become "-",
# e.g. /Users/jane.doe/myapp -> -Users-jane-doe-myapp. Strip the home part.
CLAUDE_SLUG_PREFIX = re.sub(r"[/.]", "-", str(HOME)) + "-"

MAX_LINE = 2_000_000    # skip lines longer than this (giant embedded payloads)
MAX_TEXT = 20_000       # truncate a single message text beyond this
EXCERPT_RADIUS = 60     # characters of context on each side of a hit
MAX_HITS_PER_SESSION = 2

# Exclude harness-injected wrappers by explicit prefix only. Do NOT blanket-drop
# text starting with "<": delegation payloads like <codex_delegation> carry the
# actual task text, which is exactly what you want to search for.
SKIP_PREFIXES = (
    "<system-reminder", "<command-name", "<local-command", "Caveat:",
    "[SYSTEM NOTIFICATION", "[Request interrupted",
    "<permissions instructions>", "<app-context", "<environment_context",
    "<user_instructions", "<turn-state", "<recommended_plugins",
    "# AGENTS.md instructions",
)


# ---------------------------------------------------------------- DB

def open_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    # WAL lets reindex writes and dashboard reads coexist
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=10000")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS files(
            path TEXT PRIMARY KEY, mtime REAL, size INTEGER);
        CREATE TABLE IF NOT EXISTS sessions(
            id INTEGER PRIMARY KEY, source TEXT, session_id TEXT,
            project TEXT, title TEXT, path TEXT, started TEXT, updated TEXT,
            n_msgs INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_sessions_path ON sessions(path);
        CREATE VIRTUAL TABLE IF NOT EXISTS msgs USING fts5(
            text, role UNINDEXED, ts UNINDEXED, sess UNINDEXED,
            tokenize='trigram');
    """)
    # Migration from pre-n_msgs schema: add the column and backfill once
    cols = [r[1] for r in db.execute("PRAGMA table_info(sessions)")]
    if "n_msgs" not in cols:
        db.execute("ALTER TABLE sessions ADD COLUMN n_msgs INTEGER DEFAULT 0")
        db.execute("UPDATE sessions SET n_msgs ="
                   " (SELECT COUNT(*) FROM msgs WHERE msgs.sess = sessions.id)")
        db.commit()
    return db


# ---------------------------------------------------------------- parsers

def clean_text(t):
    if not t or not isinstance(t, str):
        return None
    t = t.strip()
    if not t or t.startswith(SKIP_PREFIXES):
        return None
    return t[:MAX_TEXT]


def title_from(text):
    """Derive a title: drop a leading XML tag (<codex_delegation> etc.), one line."""
    t = re.sub(r"^<[^>\n]{1,60}>\s*", "", text)
    return t.replace("\n", " ")[:60]


def parse_claude(path):
    """Parse one transcript file into (meta, messages); messages = [(role, ts, text)]."""
    msgs, title, first_user = [], None, None
    ts_min = ts_max = None
    with open(path, errors="replace") as f:
        for line in f:
            if len(line) > MAX_LINE:
                continue
            if '"type":"user"' not in line and '"type":"assistant"' not in line \
                    and '"type":"custom-title"' not in line:
                continue
            try:
                o = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            t = o.get("type")
            if t == "custom-title":
                title = o.get("customTitle") or title
                continue
            if o.get("isMeta"):
                continue
            msg = o.get("message") or {}
            content = msg.get("content")
            texts = []
            if isinstance(content, str):
                texts = [content]
            elif isinstance(content, list):
                texts = [c.get("text") for c in content
                         if isinstance(c, dict) and c.get("type") == "text"]
            ts = o.get("timestamp") or ""
            for raw in texts:
                text = clean_text(raw)
                if not text:
                    continue
                role = "user" if t == "user" else "assistant"
                msgs.append((role, ts, text))
                if role == "user" and first_user is None:
                    first_user = text
                if ts:
                    ts_min = min(ts_min or ts, ts)
                    ts_max = max(ts_max or ts, ts)
    if not msgs:
        return None
    slug = path.parent.name
    project = slug[len(CLAUDE_SLUG_PREFIX):] if slug.startswith(CLAUDE_SLUG_PREFIX) else slug
    if not title:
        title = title_from(first_user) if first_user else "(no title)"
    meta = ("claude", path.stem, project, title, ts_min or "", ts_max or "")
    return meta, msgs


def parse_codex(path, titles):
    msgs, sid, cwd = [], None, None
    ts_min = ts_max = None
    with open(path, errors="replace") as f:
        for line in f:
            if len(line) > MAX_LINE:
                continue
            if '"session_meta"' in line:
                try:
                    p = json.loads(line).get("payload") or {}
                except (json.JSONDecodeError, ValueError):
                    continue
                # In sub-agent rollouts session_id is the PARENT thread id while
                # id is this rollout's own id (matches the filename UUID).
                # Prefer id, or distinct sessions collapse into one.
                sid = p.get("id") or p.get("session_id") or sid
                cwd = p.get("cwd") or cwd
                continue
            if '"response_item"' not in line or '"type":"message"' not in line:
                continue
            try:
                o = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            p = o.get("payload") or {}
            if p.get("type") != "message":
                continue
            role = p.get("role")
            if role not in ("user", "assistant"):
                continue
            ts = o.get("timestamp") or ""
            for c in p.get("content") or []:
                if not isinstance(c, dict) or c.get("type") not in ("input_text", "output_text"):
                    continue
                text = clean_text(c.get("text"))
                if not text:
                    continue
                msgs.append((role, ts, text))
                if ts:
                    ts_min = min(ts_min or ts, ts)
                    ts_max = max(ts_max or ts, ts)
    if not msgs:
        return None
    if not sid:  # fall back to the UUID in rollout-<ts>-<uuid>.jsonl
        m = re.search(r"([0-9a-f-]{36})\.jsonl$", path.name)
        sid = m.group(1) if m else path.stem
    project = os.path.basename(cwd.rstrip("/")) if cwd else "?"
    title = (titles.get(sid) or "")[:60] or title_from(msgs[0][2])
    meta = ("codex", sid, project, title, ts_min or "", ts_max or "")
    return meta, msgs


def load_codex_titles():
    titles = {}
    if CODEX_INDEX.exists():
        with open(CODEX_INDEX, errors="replace") as f:
            for line in f:
                try:
                    o = json.loads(line)
                    titles[o["id"]] = o.get("thread_name") or ""
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
    return titles


# ---------------------------------------------------------------- index

def list_source_files():
    out = []  # (source, path)
    if CLAUDE_DIR.is_dir():
        for proj in CLAUDE_DIR.iterdir():
            if proj.is_dir():
                out += [("claude", p) for p in proj.glob("*.jsonl")]
    for d in CODEX_DIRS:
        if d.is_dir():
            out += [("codex", p) for p in d.rglob("rollout-*.jsonl")]
    return out


def cmd_index(db, rebuild=False, quiet=False):
    if rebuild:
        db.executescript("DELETE FROM files; DELETE FROM sessions; DELETE FROM msgs;")
        db.commit()
    known = dict((r[0], (r[1], r[2]))
                 for r in db.execute("SELECT path, mtime, size FROM files"))
    src_files = list_source_files()
    # Drop rows for files that were moved or deleted (e.g. periodic cleanup).
    # Left alone they resurface as duplicate sessions after every move.
    current = {str(p) for _, p in src_files}
    gone = [path for path in known if path not in current]
    for path in gone:
        for (old_id,) in db.execute("SELECT id FROM sessions WHERE path=?", (path,)):
            db.execute("DELETE FROM msgs WHERE sess=?", (old_id,))
        db.execute("DELETE FROM sessions WHERE path=?", (path,))
        db.execute("DELETE FROM files WHERE path=?", (path,))
        known.pop(path, None)
    if gone:
        db.commit()
        if not quiet:
            print(f"index: pruned {len(gone)} moved/deleted files", file=sys.stderr)
    todo = []
    for source, p in src_files:
        try:
            st = p.stat()
        except OSError:
            continue
        rec = known.get(str(p))
        if rec and abs(rec[0] - st.st_mtime) < 1e-6 and rec[1] == st.st_size:
            continue
        todo.append((source, p, st))
    if not todo:
        if not quiet:
            print("index: up to date", file=sys.stderr)
        return 0
    titles = load_codex_titles()
    t0 = time.time()
    n_sessions = n_msgs = 0
    for i, (source, p, st) in enumerate(todo, 1):
        if not quiet:
            print(f"\r[{i}/{len(todo)}] indexing...", end="", file=sys.stderr, flush=True)
        # delete any previous rows for this file, then re-insert
        for (old_id,) in db.execute("SELECT id FROM sessions WHERE path=?", (str(p),)):
            db.execute("DELETE FROM msgs WHERE sess=?", (old_id,))
        db.execute("DELETE FROM sessions WHERE path=?", (str(p),))
        try:
            parsed = parse_claude(p) if source == "claude" else parse_codex(p, titles)
        except OSError:
            parsed = None
        if parsed:
            (src, sid, project, title, started, updated), msgs = parsed
            cur = db.execute(
                "INSERT INTO sessions(source, session_id, project, title, path,"
                " started, updated, n_msgs) VALUES(?,?,?,?,?,?,?,?)",
                (src, sid, project, title, str(p), started, updated, len(msgs)))
            rowid = cur.lastrowid
            db.executemany(
                "INSERT INTO msgs(text, role, ts, sess) VALUES(?,?,?,?)",
                [(t, r, ts, rowid) for (r, ts, t) in msgs])
            n_sessions += 1
            n_msgs += len(msgs)
        db.execute("INSERT OR REPLACE INTO files(path, mtime, size) VALUES(?,?,?)",
                   (str(p), st.st_mtime, st.st_size))
        if i % 50 == 0:
            db.commit()
    db.commit()
    if not quiet:
        print(f"\rindexed {n_sessions} sessions / {n_msgs} messages "
              f"from {len(todo)} files in {time.time()-t0:.1f}s", file=sys.stderr)
    return len(todo)


# ---------------------------------------------------------------- output helpers

USE_COLOR = sys.stdout.isatty()

def col(s, code):
    return f"\033[{code}m{s}\033[0m" if USE_COLOR else s

def fmt_date(ts):
    return ts[:10] if ts else "????-??-??"

def resume_hint(source, sid):
    return f"claude --resume {sid}" if source == "claude" else f"codex resume {sid}"


# ---------------------------------------------------------------- search core

def run_search(db, query, source=None, project=None, role=None, days=None, limit=10):
    """Return (grouped results, total matching session count); shared by CLI and GUI.

    Two passes: first pick matching sessions newest-first, then fetch hit rows
    only within those sessions. A flat row cap would starve older sessions on
    frequent terms.
    """
    # invalid UTF-8 from argv (surrogateescape) crashes sqlite3 binding; sanitize
    query = query.encode("utf-8", "replace").decode("utf-8")
    sconds, sparams = [], []
    if source:
        sconds.append("s.source=?"); sparams.append(source)
    if project:
        sconds.append("s.project LIKE ?"); sparams.append(f"%{project}%")
    if days:
        cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
        sconds.append("s.updated >= ?"); sparams.append(cutoff)
    swhere = (" AND " + " AND ".join(sconds)) if sconds else ""
    if len(query) >= 3:
        mexpr = "msgs MATCH ?"
        mparam = '"' + query.replace('"', '""') + '"'
    else:
        # trigram cannot match queries under 3 chars; fall back to LIKE.
        # Escape % and _ or they act as wildcards instead of literals.
        esc = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        mexpr = "msgs.text LIKE ? ESCAPE '\\'"
        mparam = f"%{esc}%"
    rexpr = " AND msgs.role=?" if role else ""
    rparams = [role] if role else []
    inner = f"SELECT DISTINCT sess FROM msgs WHERE {mexpr}{rexpr}"
    # Resuming a thread creates a new rollout file (= extra sessions row), so
    # aggregate by session_id. With bare columns + MAX() SQLite returns the
    # values from the newest row.
    total = db.execute(
        f"SELECT COUNT(DISTINCT s.session_id) FROM sessions s"
        f" WHERE s.id IN ({inner}){swhere}",
        [mparam] + rparams + sparams).fetchone()[0]
    srows = db.execute(
        f"SELECT s.session_id, s.source, s.project, s.title, MAX(s.updated) u"
        f" FROM sessions s WHERE s.id IN ({inner}){swhere}"
        f" GROUP BY s.session_id ORDER BY u DESC LIMIT ?",
        [mparam] + rparams + sparams + [limit]).fetchall()
    if not srows:
        return [], total
    sids = [r[0] for r in srows]
    ph = ",".join("?" * len(sids))
    sess_to_sid = dict(db.execute(
        f"SELECT id, session_id FROM sessions WHERE session_id IN ({ph})", sids))
    ph2 = ",".join("?" * len(sess_to_sid))
    hits_by = {}
    for sess, mrole, text in db.execute(
            f"SELECT sess, role, text FROM msgs"
            f" WHERE {mexpr}{rexpr} AND sess IN ({ph2})",
            [mparam] + rparams + list(sess_to_sid)):
        lst = hits_by.setdefault(sess_to_sid[sess], [])
        if len(lst) < MAX_HITS_PER_SESSION:
            ex = excerpt_plain(text, query)
            if not any(h["excerpt"] == ex for h in lst):
                lst.append({"role": mrole, "excerpt": ex})
    out = [{"source": src, "session_id": sid, "project": proj, "title": title,
            "updated": updated, "hits": hits_by.get(sid, [])}
           for sid, src, proj, title, updated in srows]
    return out, total


def excerpt_plain(text, query):
    flat = re.sub(r"\s+", " ", text)
    idx = flat.lower().find(query.lower())
    if idx < 0:
        return flat[:EXCERPT_RADIUS * 2]
    a = max(0, idx - EXCERPT_RADIUS)
    b = min(len(flat), idx + len(query) + EXCERPT_RADIUS)
    return ("…" if a > 0 else "") + flat[a:b] + ("…" if b < len(flat) else "")


# ---------------------------------------------------------------- commands

def cmd_search(db, args):
    query = " ".join(args.query)
    results, total = run_search(db, query, source=args.source, project=args.project,
                                role=args.role, days=args.days, limit=args.limit)
    if not results:
        print("no hits")
        return
    hi = re.compile(re.escape(query), re.IGNORECASE)
    for r in results:
        tag = col(f"[{r['source']}]", "1;36" if r["source"] == "claude" else "1;35")
        print(f"{col(fmt_date(r['updated']), '1')} {tag} {col(r['project'], '32')} — {r['title']}")
        for h in r["hits"]:
            ex = hi.sub(lambda m: col(m.group(0), "1;33"), h["excerpt"])
            print(f"  {col(h['role'][:4], '2')}: {ex}")
        print(f"  {col('↩ ' + resume_hint(r['source'], r['session_id']), '2')}")
        print()
    if total > len(results):
        print(col(f"({len(results)} of {total} matching sessions shown, newest first;"
                  f" raise with -n)", "2"))


def cmd_recent(db, args):
    rows = db.execute(
        "SELECT source, session_id, project, title, MAX(updated) u FROM sessions"
        " GROUP BY session_id ORDER BY u DESC LIMIT ?", (args.n,)).fetchall()
    for source, sid, project, title, updated in rows:
        tag = col(f"[{source}]", "1;36" if source == "claude" else "1;35")
        print(f"{col(fmt_date(updated), '1')} {tag} {col(project, '32'):<30} {title}")


def cmd_stats(db):
    for source, ns, nm in db.execute(
            "SELECT source, COUNT(DISTINCT session_id), SUM(n_msgs)"
            " FROM sessions GROUP BY source"):
        print(f"{source:>7}: {ns:5d} sessions, {nm:7d} messages")
    size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    print(f"     db: {size/1e6:.1f} MB ({DB_PATH})")


# ---------------------------------------------------------------- serve (GUI)

HTML_PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>aisesh — AI sessions</title>
<style>
:root {
  color-scheme: light dark;
  --bg: light-dark(oklch(98% 0.004 120), oklch(20% 0.008 160));
  --surface: light-dark(oklch(100% 0 0), oklch(24% 0.01 160));
  --border: light-dark(oklch(88% 0.008 140), oklch(32% 0.012 160));
  --text: light-dark(oklch(24% 0.015 160), oklch(92% 0.008 140));
  --muted: light-dark(oklch(50% 0.02 160), oklch(65% 0.015 150));
  --dominant: oklch(52% 0.11 165);
  --dominant-soft: light-dark(oklch(95% 0.03 165), oklch(30% 0.05 165));
  --mark: light-dark(oklch(90% 0.12 90), oklch(45% 0.11 90));
  --mono: ui-monospace, "SF Mono", Menlo, monospace;
}
* { box-sizing: border-box; margin: 0; }
body {
  background: var(--bg); color: var(--text);
  font: 400 14px/1.55 -apple-system, "Hiragino Sans", sans-serif;
  padding: 24px; max-width: 1080px; margin-inline: auto;
}
header { display: flex; align-items: baseline; gap: 16px; margin-bottom: 24px; }
h1 { font: 800 20px/1.2 var(--mono); letter-spacing: -0.01em; }
h1 span { color: var(--dominant); }
#stats { color: var(--muted); font: 400 12px var(--mono); font-variant-numeric: tabular-nums; }
#reindex { margin-left: auto; }
.controls { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
input[type=search] {
  flex: 1; min-width: 240px; padding: 8px 12px;
  border: 1px solid var(--border); border-radius: 8px;
  background: var(--surface); color: var(--text); font: inherit;
}
select, button {
  padding: 8px 12px; border: 1px solid var(--border); border-radius: 8px;
  background: var(--surface); color: var(--text); font: inherit; cursor: pointer;
}
input:focus-visible, select:focus-visible, button:focus-visible {
  outline: 2px solid var(--dominant); outline-offset: 1px;
}
button:hover, select:hover { border-color: var(--dominant); }
button:active { transform: translateY(1px); }
button:disabled { opacity: .5; cursor: default; }
#status { color: var(--muted); font-size: 12px; margin-bottom: 12px; min-height: 18px; }
.row {
  border: 1px solid var(--border); border-radius: 8px; background: var(--surface);
  padding: 12px 16px; margin-bottom: 8px;
}
.head { display: flex; align-items: baseline; gap: 12px; flex-wrap: wrap; }
.date { font: 500 12px var(--mono); color: var(--muted); font-variant-numeric: tabular-nums; }
.badge {
  font: 600 11px var(--mono); padding: 2px 8px; border-radius: 4px;
}
.badge.claude { background: var(--dominant-soft); color: var(--dominant); }
.badge.codex { border: 1px solid var(--border); color: var(--muted); }
.proj {
  font: 600 13px var(--mono); color: var(--dominant);
  max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.title { flex: 1; min-width: 200px; }
.count { font: 400 12px var(--mono); color: var(--muted); font-variant-numeric: tabular-nums; }
.copy { font: 400 11px var(--mono); padding: 4px 8px; border-radius: 4px; }
.hits { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--border); }
.hit { color: var(--muted); font-size: 13px; padding: 2px 0; overflow-wrap: anywhere; }
.hit b { font: 600 11px var(--mono); color: var(--text); margin-right: 6px; }
mark { background: var(--mark); color: inherit; border-radius: 2px; padding: 0 1px; }
#more { width: 100%; margin-top: 8px; }
@media (prefers-reduced-motion: no-preference) {
  button, select, input { transition: border-color 150ms ease-out; }
}
</style></head><body>
<header>
  <h1><span>aisesh</span> sessions</h1>
  <div id="stats"></div>
  <button id="reindex">Reindex</button>
</header>
<div class="controls">
  <input id="q" type="search" placeholder="Search all sessions (CJK ok, 3+ chars for FTS)" autofocus>
  <select id="source">
    <option value="">claude + codex</option>
    <option value="claude">claude</option>
    <option value="codex">codex</option>
  </select>
  <select id="project"><option value="">All projects</option></select>
  <select id="days">
    <option value="">All time</option>
    <option value="7">7 days</option>
    <option value="30">30 days</option>
    <option value="90">90 days</option>
  </select>
</div>
<div id="status" role="status"></div>
<div id="list"></div>
<button id="more" hidden>Load more</button>
<script>
const $ = id => document.getElementById(id);
const esc = s => s.replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let offset = 0, timer = null;

function hl(text, q) {
  if (!q) return esc(text);
  const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
  return esc(text).replace(new RegExp(re.source, 'gi'), m => '<mark>' + m + '</mark>');
}
function params(extra) {
  const p = new URLSearchParams(extra || {});
  for (const k of ['source', 'project', 'days']) if ($(k).value) p.set(k, $(k).value);
  return p;
}
function rowHtml(s, q) {
  const cmd = s.source === 'claude' ? 'claude --resume ' + s.session_id
                                    : 'codex resume ' + s.session_id;
  let h = '<div class="row"><div class="head">'
    + '<span class="date">' + esc(s.updated ? s.updated.slice(0, 10) : '—') + '</span>'
    + '<span class="badge ' + s.source + '">' + s.source + '</span>'
    + '<span class="proj">' + esc(s.project || '?') + '</span>'
    + '<span class="title">' + esc(s.title || '') + '</span>'
    + (s.n ? '<span class="count">' + s.n + ' msgs</span>' : '')
    + '<button class="copy" data-cmd="' + esc(cmd) + '">↩ resume</button></div>';
  if (s.hits && s.hits.length) {
    h += '<div class="hits">' + s.hits.map(x =>
      '<div class="hit"><b>' + x.role.slice(0, 4) + '</b>' + hl(x.excerpt, q) + '</div>').join('') + '</div>';
  }
  return h + '</div>';
}
async function load(append) {
  const q = $('q').value.trim();
  if (!append) { offset = 0; }
  $('status').textContent = 'Loading…';
  try {
    let url, data;
    if (q) {
      url = '/api/search?' + params({ q, limit: 50 });
      const res = await (await fetch(url)).json();
      if (res.error) throw new Error(res.error);
      data = res.sessions;
      $('more').hidden = true;
      $('status').textContent = res.total + ' sessions matched'
        + (res.total > data.length ? ' (showing newest ' + data.length + ')' : '');
    } else {
      url = '/api/sessions?' + params({ limit: 100, offset });
      data = await (await fetch(url)).json();
      $('more').hidden = data.length < 100;
      $('status').textContent = '';
    }
    const html = data.map(s => rowHtml(s, q)).join('') || '<div id="status">No sessions</div>';
    if (append) $('list').insertAdjacentHTML('beforeend', html);
    else $('list').innerHTML = html;
    offset += data.length;
  } catch (e) {
    $('status').textContent = 'Error: ' + e.message;
  }
}
async function loadOverview() {
  const o = await (await fetch('/api/overview')).json();
  $('stats').textContent = o.claude + ' claude / ' + o.codex + ' codex / ' + o.msgs + ' msgs';
  const sel = $('project');
  while (sel.options.length > 1) sel.remove(1);
  for (const [name, n] of o.projects) {
    const op = document.createElement('option');
    op.value = name; op.textContent = name + ' (' + n + ')';
    sel.add(op);
  }
}
document.addEventListener('click', async e => {
  const b = e.target.closest('.copy');
  if (b) {
    await navigator.clipboard.writeText(b.dataset.cmd);
    b.textContent = 'copied'; setTimeout(() => b.textContent = '↩ resume', 1200);
  }
});
$('q').addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(() => load(false), 250); });
for (const k of ['source', 'project', 'days']) $(k).addEventListener('change', () => load(false));
$('more').addEventListener('click', () => load(true));
$('reindex').addEventListener('click', async () => {
  $('reindex').disabled = true; $('status').textContent = 'Reindexing…';
  try {
    const r = await (await fetch('/api/reindex', { method: 'POST' })).json();
    if (r.error) throw new Error(r.error);
    $('status').textContent = r.updated + ' files updated';
    loadOverview(); load(false);
  } catch (e) {
    $('status').textContent = 'Reindex failed: ' + e.message;
  } finally {
    $('reindex').disabled = false;
  }
});
loadOverview(); load(false);
</script></body></html>
"""


def qint(qs, key, default, lo=0, hi=10 ** 9):
    """Guarded int() for query params: default on junk, clamp to range."""
    try:
        return max(lo, min(hi, int(qs.get(key, default))))
    except (ValueError, TypeError):
        return default


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            body = HTML_PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        db = open_db()
        try:
            self._api_get(u, qs, db)
        except Exception as e:  # never drop the connection without a response
            try:
                self._json({"error": str(e)}, 500)
            except OSError:
                pass
        finally:
            db.close()

    def _api_get(self, u, qs, db):
        if u.path == "/api/overview":
            counts = dict(db.execute(
                "SELECT source, COUNT(DISTINCT session_id) FROM sessions GROUP BY source"))
            msgs = db.execute("SELECT COUNT(*) FROM msgs").fetchone()[0]
            projects = db.execute(
                "SELECT project, COUNT(DISTINCT session_id) n FROM sessions"
                " GROUP BY project ORDER BY n DESC LIMIT 40").fetchall()
            self._json({"claude": counts.get("claude", 0),
                        "codex": counts.get("codex", 0),
                        "msgs": msgs, "projects": projects})
        elif u.path == "/api/sessions":
            conds, params = [], []
            for key, expr in (("source", "source=?"), ("project", "project=?")):
                if qs.get(key):
                    conds.append(expr); params.append(qs[key])
            days = qint(qs, "days", 0, hi=10 ** 5)
            if days:
                cutoff = time.strftime(
                    "%Y-%m-%d", time.localtime(time.time() - days * 86400))
                conds.append("updated >= ?"); params.append(cutoff)
            where = ("WHERE " + " AND ".join(conds)) if conds else ""
            rows = db.execute(
                f"SELECT source, session_id, project, title, MAX(updated) u,"
                f" SUM(n_msgs) n FROM sessions s {where}"
                f" GROUP BY session_id ORDER BY u DESC LIMIT ? OFFSET ?",
                params + [qint(qs, "limit", 100, hi=1000),
                          qint(qs, "offset", 0)]).fetchall()
            self._json([dict(zip(
                ("source", "session_id", "project", "title", "updated", "n"), r))
                for r in rows])
        elif u.path == "/api/search":
            out, total = run_search(
                db, qs.get("q", ""), source=qs.get("source") or None,
                project=qs.get("project") or None,
                days=qint(qs, "days", 0, hi=10 ** 5) or None,
                limit=qint(qs, "limit", 50, lo=1, hi=500))
            self._json({"total": total, "sessions": out})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if urlparse(self.path).path == "/api/reindex":
            db = open_db()
            try:
                n = cmd_index(db, quiet=True)
                self._json({"updated": n})
            except Exception as e:
                try:
                    self._json({"error": str(e)}, 500)
                except OSError:
                    pass
            finally:
                db.close()
        else:
            self._json({"error": "not found"}, 404)


def cmd_serve(args):
    db = open_db()
    try:
        cmd_index(db)  # incremental update on startup
    finally:
        db.close()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"aisesh serve: {url}  (Ctrl-C to stop)", file=sys.stderr)
    if not args.no_open:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(
        prog="aisesh",
        description="Cross-CLI session search for Claude Code and Codex")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="update the index incrementally")
    p.add_argument("--rebuild", action="store_true", help="rebuild from scratch")

    p = sub.add_parser("search", help="search across all sessions")
    p.add_argument("query", nargs="+")
    p.add_argument("--source", choices=["claude", "codex"])
    p.add_argument("--project", help="substring match on project name")
    p.add_argument("--role", choices=["user", "assistant"])
    p.add_argument("--days", type=int, help="limit to the last N days")
    p.add_argument("-n", "--limit", type=int, default=10, help="sessions to show")
    p.add_argument("--no-update", action="store_true",
                   help="skip the incremental index before searching")

    p = sub.add_parser("recent", help="list recent sessions across both CLIs")
    p.add_argument("-n", type=int, default=20)

    sub.add_parser("stats", help="index statistics")

    p = sub.add_parser("serve", help="open the dashboard in a browser")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--no-open", action="store_true", help="don't auto-open a browser")

    args = ap.parse_args()
    if args.cmd == "serve":
        cmd_serve(args)
        return
    db = open_db()
    try:
        if args.cmd == "index":
            cmd_index(db, rebuild=args.rebuild)
        elif args.cmd == "search":
            if not args.no_update:
                cmd_index(db, quiet=True)
            cmd_search(db, args)
        elif args.cmd == "recent":
            cmd_recent(db, args)
        elif args.cmd == "stats":
            cmd_stats(db)
    finally:
        db.close()


if __name__ == "__main__":
    main()
