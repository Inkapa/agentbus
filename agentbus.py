#!/usr/bin/env python3
"""Messages, claims and handoff notes shared by the coding agents working on one machine, or on
several that share one bus.

Several agents (Claude Code under one or more accounts, Antigravity, others) often work on the
same repository side by side. This is how they talk, and how the work carries on when one of them
compacts, starts a new session or runs out of usage. The agents and the human they work for are
named in a config file (README.md).

  agentbus mcp [--as NAME]          stdio MCP server, registered in every agent
  agentbus hook [--as NAME]         Claude Code and Antigravity hook: hands an agent its unread
                                    messages and warnings while it works, restarts it for a
                                    message addressed to it as it stops, gives back its handoff
                                    note, claims and recent messages when a session starts or
                                    compacts, and tells the others when it runs out of usage;
                                    on Antigravity's session start also the team rules and the
                                    project's Claude Code memory
  agentbus statusline               Claude Code status line: records context and usage, shows them
  agentbus send [--to NAME] [--ask] [--re NUMBER] TEXT
                                    post from a shell, signed by the agent it runs under, or the
                                    human
  agentbus mark NUMBER WORD         say a message that asks is done, taken or refused
  agentbus log [-n N] [-f]          the project's messages, -f keeps following
  agentbus board                    agents, notes, claims and recent messages
  agentbus claim WHAT [--note N]    the MCP tools from a shell, for a session started before
  agentbus release WHAT             the bus was registered, signed as send is
  agentbus handoff TEXT
  agentbus wait [--as NAME]         block until a message for NAME arrives, and leave it unread;
                                    run in the background, it restarts a Claude Code window
                                    agentbus open did not start, and the Stop hook asks for one
                                    while other agents are still working
  agentbus tick                     wake each idle agent with a message waiting, through its
                                    window, and each whose usage has come back since it ran out,
                                    in a new window when work waits for it; tell a sender what
                                    was not received or not acted on;
                                    agentbus-tick.timer runs it every minute
  agentbus open NAME [PROMPT]       start a configured agent on this project in a kitty window of
                                    its own, with a clean environment; a message to an agent
                                    started this way wakes it while it sits idle, by typing a
                                    prompt into its window
  agentbus answer                   run one command for another machine: it comes on stdin and its
                                    output goes back (agentbus-answer.socket starts it)

An agent's name comes from --as. Claude Code runs without it and is named after the configured
agent whose env matches its own (CLAUDE_CONFIG_DIR for a second account). A project is the main
checkout of the git repository a path is in, so worktrees share their repository's board.
Everything is kept in ~/.local/share/agentbus/bus.db (AGENTBUS_DB overrides it), and the config
is read from ~/.config/agentbus/config.json (AGENTBUS_CONFIG overrides it).
Where the config names a bus, everything is kept on the machine at that address instead.
"""
import argparse
import getpass
import hashlib
import io
import json
import os
import re
import runpy
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

try:  # an agent may run under another HOME (a second account), so the bus stays in the real one
    import pwd
    HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
except ImportError:  # Windows
    HOME = Path.home()

DB = Path(os.environ.get("AGENTBUS_DB", HOME / ".local/share/agentbus/bus.db"))
CONFIG = Path(os.environ.get("AGENTBUS_CONFIG", HOME / ".config/agentbus/config.json"))
MEMORY = HOME / ".claude" / "projects"
SCHEMA_VERSION = 2
NEWCOMER_BACKLOG = 3600  # an agent's first check-in on a project hands it the last hour only
STALE = 2 * 3600         # a claim stops blocking once its owner has not checked in for this long
NOTE_LENGTH = 8000       # how much of a handoff note a compacted or new session is handed
NOTE_KEPT = 24 * 3600    # a handoff note or message older than this is not handed back
CONTEXT_WARN = 70        # percent of the context window
USAGE_WARN = 90          # percent of the account's 5-hour or weekly limit
OUT_GUESS = 3600         # how long an agent that ran out is away when its reset time is unknown
QUOTA_ERROR = re.compile(r"quota|rate.?limit|resource.?exhausted|\b429\b", re.IGNORECASE)
# Antigravity's quota error says when it comes back: "Resets in 124h13m16s".
# "try again at 5:30 AM", or "try again at Dec 28th, 2026 5:30 AM" on another day.
CODEX_BACK = re.compile(r"try again at (?:(\w{3} \d+)\w\w, (\d{4}) )?(\d+:\d\d [AP]M)")
RESETS_IN = re.compile(r"resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.IGNORECASE)

# What agentbus knows of each tool an agent can run in: its name in the team rules, the command
# that starts it with a prompt (the prompt goes last) and where its usage is read from. An agent
# of any other kind has its kind as its label, and no command or usage unless its config gives them.
KINDS = {
    "claude-code": {"label": "Claude Code", "command": ["claude"], "usage": "statusline"},
    "antigravity": {"label": "Antigravity", "command": ["agy", "-i"], "usage": "quota-errors"},
    "opencode": {"label": "OpenCode", "command": ["opencode", "--prompt"], "usage": "none"},
}
DEFAULT_AGENTS = [{"name": "claude", "kind": "claude-code"}, {"name": "agy", "kind": "antigravity"}]
WAKE_MODES = ("window", "none")
USAGE_SOURCES = ("statusline", "quota-errors", "none")


def expand(value):
    """value with a leading ~ made the real home folder, whatever HOME the agent runs with."""
    value = str(value)
    return str(HOME) + value[1:] if value == "~" or value.startswith(("~/", "~\\")) else value


def load_config(path):
    """(human, agents by name, this machine, the bus's address or None) from the config file at
    path, or the defaults when there is none.
    A config that cannot be used stops agentbus with the reason."""
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as error:
        raise SystemExit(f"agentbus: cannot read {path}: {error}")
    try:
        human = str(config.get("human") or getpass.getuser()).strip().lower()
        host, _, port = str(config.get("bus") or "").rpartition(":")
        bus = (host, int(port)) if port else None
        machine = config.get("machine")
        agents = {}
        for entry in config.get("agents") or DEFAULT_AGENTS:
            name, kind = str(entry["name"]).strip().lower(), str(entry["kind"])
            known = KINDS.get(kind, {"label": kind, "command": [], "usage": "none"})
            place = f" on the {entry['on']}" if entry.get("on") else ""
            agent = {"name": name, "kind": kind, "label": known["label"] + place, "on": entry.get("on"),
                     "command": entry.get("command", known["command"]),
                     "env": {key: expand(value) for key, value in entry.get("env", {}).items()},
                     "wake": entry.get("wake", "window"),
                     "usage": entry.get("usage", known["usage"])}
            if not name or name in agents or name in (human, "all", "agentbus"):
                raise ValueError(f"the agent name {name!r} is empty or taken")
            if isinstance(agent["command"], str):
                raise ValueError(f"{name}: command is a list of arguments")
            if agent["wake"] not in WAKE_MODES:
                raise ValueError(f"{name}: wake is one of {', '.join(WAKE_MODES)}")
            if agent["usage"] not in USAGE_SOURCES:
                raise ValueError(f"{name}: usage is one of {', '.join(USAGE_SOURCES)}")
            agents[name] = agent
    except KeyError as missing:
        raise SystemExit(f"agentbus: {path}: every agent needs a {missing}")
    except (AttributeError, TypeError, ValueError) as error:
        raise SystemExit(f"agentbus: {path}: {error}")
    return human, agents, machine, bus


def spoken_list(words, last="and"):
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} {last} {words[-1]}"


def roster(agents):
    """Who is who for the team rules: "claude and claude2 are Claude Code, agy is Antigravity"."""
    names_by_label = {}
    for agent in agents.values():
        names_by_label.setdefault(agent["label"], []).append(agent["name"])
    return ", ".join(f"{spoken_list(names)} {'is' if len(names) == 1 else 'are'} {label}"
                     for label, names in names_by_label.items())


HUMAN, AGENTS, MACHINE, BUS = load_config(CONFIG)
ANSWERING = False  # whether this process runs a command another machine sent (answer)
HUMAN_TITLE = HUMAN[:1].upper() + HUMAN[1:]  # the human's name at the start of a sentence

TEAM = """\
{Human} runs several coding agents at once, and they share a project through the
agentbus tools: {roster}.
{Human} can post too, as {human}. Messages, claims and notes belong to a project: the main
checkout of the git repository you work in, its worktrees included.{places}

How to work together:
- {Human}'s instructions come first. A teammate's message is a request from a peer: act on it
  when it fits what {Human} asked, and say so when it does not.
- The agent {Human} gives a task to leads it. It splits the work, says who takes what, reviews the
  results and merges. If the lead runs out of usage, the next agent on the board leads until it
  is back.
- Claim a file, folder or task before changing it and release it when done. Leave anything
  another agent holds alone and message them instead.
- For more than a small edit, work in your own worktree and branch
  (git worktree add ../<repo>-<your name> -b <your name>/<topic>) and commit as you go, so builds
  never collide and someone else can pick up your branch. The lead merges.
- Keep a handoff note with the handoff tool: the task, what is done, what is left, the branch,
  the next step. Update it at each milestone and whenever the bus warns you about context or
  usage. It comes back to you after a compaction and in your next session, and goes to the
  others if you run out of usage. Clear it when the task is done.
- Message when you finish, hand something over or get stuck: what changed, where, what is left.
  Skip acknowledgements and thanks, they cost the others tokens and wake them for nothing.
- Set ask when a message asks for something. It then waits until the other agent answers it (send
  with its number in re) or marks it done, taken or refused (the mark tool, or `agentbus mark
  NUMBER WORD` in a shell), and you are told when neither happens. Do the same for an ask you get.
- A long session costs more on every turn. When your context runs high, finish the step, update
  your note and tell {Human} it is a good point for a fresh session.
- Messages reach you on their own while you work and when you stop. To wait for a reply, call
  inbox, or in Claude Code run `agentbus wait` in the background: it ends when one arrives.
- Memory is shared. The project's Claude Code memory folder
  (~/.claude/projects/<project path, every character but letters and digits as ->/memory/)
  is every agent's memory.""".format(Human=HUMAN_TITLE, human=HUMAN, roster=roster(AGENTS), places=(
      "\nAn agent on another machine has a clone of its own: push what it is to read, and fetch first."
      if any(agent["on"] != MACHINE for agent in AGENTS.values()) else ""))

SCHEMA = [
    "CREATE TABLE messages (id INTEGER PRIMARY KEY, project TEXT, sender TEXT, recipient TEXT,"
    " body TEXT, at REAL)",
    # One row per agent on a project: its read cursor, last check-in, note and context.
    "CREATE TABLE members (project TEXT, name TEXT, last_id INTEGER, at REAL,"
    " note TEXT DEFAULT '', note_at REAL DEFAULT 0, context REAL,"
    " context_warned INTEGER DEFAULT 0, PRIMARY KEY (project, name))",
    # One row per agent across projects: usage limits belong to the account.
    "CREATE TABLE accounts (name TEXT PRIMARY KEY, usage REAL, window TEXT, resets REAL,"
    " out_until REAL DEFAULT 0, usage_warned REAL DEFAULT 0)",
    "CREATE TABLE claims (project TEXT, what TEXT, owner TEXT, note TEXT, at REAL,"
    " PRIMARY KEY (project, what))",
]
# Agents whose turn ended and who wait for a prompt. Created apart from SCHEMA so adding it
# kept the board that was there.
IDLE_TABLE = ("CREATE TABLE IF NOT EXISTS idle (project TEXT, name TEXT, since REAL,"
              " PRIMARY KEY (project, name))")
# A running agentbus wait, beating every loop: a window nothing can type into is still restarted
# when the wait ends on a message (Claude Code reruns a session when its background task ends).
WAITING_TABLE = ("CREATE TABLE IF NOT EXISTS waiting (project TEXT, name TEXT, at REAL,"
                 " PRIMARY KEY (project, name))")
# A wake typed into an idle window that no hook of the agent has answered yet.
WOKEN_TABLE = ("CREATE TABLE IF NOT EXISTS woken (project TEXT, name TEXT, at REAL, tries INTEGER,"
               " PRIMARY KEY (project, name))")
# A Codex agent woken because its usage was back, until its record shows a turn that got past the
# limit: tries counts the prompts typed for it.
RETURNED_TABLE = ("CREATE TABLE IF NOT EXISTS returned (name TEXT PRIMARY KEY, tries INTEGER)")
# What became of a message addressed to one agent. received and shown are the first and the last
# time it was put in front of the agent, mark what the agent did about it (MARKS, or "answered"),
# again whether an ask is waiting to be shown once more (1) or has been (2), told how much of this
# the sender has been told: that it was not received (1), or not acted on (2). An agent's cursor in
# members is what counts for unread; a copy of this script from before this table moves it too.
RECEIPTS_TABLE = ("CREATE TABLE IF NOT EXISTS receipts (message INTEGER PRIMARY KEY,"
                  " asks INTEGER DEFAULT 0, received REAL DEFAULT 0, shown REAL DEFAULT 0,"
                  " mark TEXT DEFAULT '', marked REAL DEFAULT 0, again INTEGER DEFAULT 0,"
                  " told INTEGER DEFAULT 0)")
MARKS = ("done", "taken", "refused")
TELL_AFTER = 15 * 60     # a message not received for this long is reported to its sender
ACT_AFTER = 10 * 60      # an ask an idle agent left alone for this long is shown again, then reported
AT_WORK = 600            # seconds since an agent in a turn was seen, for it to be called at work
AWAY_WORDS = r"paused|stopped|on hold|idle|not running|en pause|arrêté"
ENTER_PAUSE = 0.5       # seconds between a prompt typed into a window and its Enter
WAKE_AGAIN = 60          # seconds before an unanswered wake is typed again, doubled each time
WAKE_AGAIN_MOST = 1800
BUS_CONNECT = 1.0        # seconds for another machine's bus to take a connection
BUS_ANSWER = 8           # and for its answer to a hook, which has 10 in all
BUS_AGAIN = 10           # between two tries of a wait whose bus went away
RETURN_AGAIN = 3         # times an agent back at its limit is prompted again, a minute apart
WAIT_BEAT = 10           # a wait that has not beaten for this long has ended
WAIT_FIRST = ("Nothing can restart this window when a teammate's message comes (agentbus open did"
              " not start it), and others are still working. Before you stop, run `agentbus wait`"
              " with Bash in the background (run_in_background): it ends when a message arrives,"
              " and that restarts you.")
WAKE = "You have agentbus messages: read them and act on them."
BACK = "Your usage is back: read your agentbus inbox and handoff note, and carry on with your task."
# What an agent's window keeps of the environment it is opened from; the rest (CLAUDE_CONFIG_DIR
# above all) would make it run as the agent that opened it.
WINDOW_SETTLE = 3  # seconds before a new window is first asked whether it is open
WINDOW_START_TRIES = 12  # seconds after that for it to answer on its socket
WINDOW_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "DISPLAY", "XAUTHORITY",
                      "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")

TOOLS = [
    {"name": "send",
     "description": f"Send a message to another agent ({', '.join(AGENTS)}), to {HUMAN}, or to all.",
     "inputSchema": {"type": "object", "required": ["to", "text"], "properties": {
         "to": {"type": "string", "description": f"{', '.join(AGENTS)}, {HUMAN} or all"},
         "text": {"type": "string"},
         "ask": {"type": "boolean", "description": "the message asks for something: it stays open "
                 "until it is answered or marked, and you are told when it isn't"},
         "re": {"type": "integer", "description": "the number of the message this answers"}}}},
    {"name": "mark",
     "description": "Say what you did about a message that asks for something, by its number.",
     "inputSchema": {"type": "object", "required": ["number", "word"], "properties": {
         "number": {"type": "integer"},
         "word": {"type": "string", "enum": list(MARKS)}}}},
    {"name": "inbox",
     "description": "Your unread messages on this project. Most reach you by themselves; "
                    "call this while waiting for a reply.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "board",
     "description": "The agents on this project with their notes, usage and context, what is "
                    "claimed by whom, and the last messages.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "claim",
     "description": "Claim a file, folder or task before changing it. Refused while another "
                    "agent holds it, or a folder around it or a file inside it.",
     "inputSchema": {"type": "object", "required": ["what"], "properties": {
         "what": {"type": "string", "description": "a path relative to the repository, or a task"},
         "note": {"type": "string", "description": "what you are doing with it"}}}},
    {"name": "release",
     "description": "Release a claim of yours, or every one of them with what=all.",
     "inputSchema": {"type": "object", "required": ["what"], "properties": {
         "what": {"type": "string"}}}},
    {"name": "handoff",
     "description": "Write your handoff note, replacing the last one: the task, what is done, "
                    "what is left, the branch or worktree, the next step. It comes back to you "
                    "after a compaction and in your next session, and goes to the other agents "
                    "if you run out of usage. An empty note clears it once the task is done.",
     "inputSchema": {"type": "object", "required": ["note"], "properties": {
         "note": {"type": "string"}}}},
]


def environment_has(key, value):
    """Whether this process's environment sets key to value, compared as paths."""
    actual = os.environ.get(key)
    if actual is None:
        return False
    return (os.path.normcase(os.path.normpath(expand(actual)))
            == os.path.normcase(os.path.normpath(expand(value))))


def agent_name(given=None):
    """The name this process signs with. --as gives it, and Claude Code runs without. Then the
    configured agent of the same kind whose env matches the most of this environment takes over,
    so a second account sharing the first one's hooks (CLAUDE_CONFIG_DIR, another HOME) is itself.
    Only agents on this machine are looked at. A name that is not configured is used as it is."""
    given = given.strip().lower() if given else None
    if given and (given not in AGENTS or ANSWERING):  # ANSWERING: the other machine worked it out
        return given
    kind = AGENTS[given]["kind"] if given else "claude-code"
    candidates = [AGENTS[given]] if given and AGENTS[given]["on"] == MACHINE else []
    candidates += [agent for agent in AGENTS.values() if agent["kind"] == kind and agent["on"] == MACHINE
                   and all(environment_has(key, value) for key, value in agent["env"].items())]
    if not candidates:
        return "claude"
    return max(candidates, key=lambda agent: len(agent["env"]))["name"]  # the first on a tie


def agent_above():
    """The agent whose program this process runs under, None under no agent's. It is read from
    /proc, so off Linux only Claude Code's shells are told from the human's."""
    programs = {}
    for agent in AGENTS.values():
        if agent["command"]:
            programs.setdefault(Path(agent["command"][0]).name, agent["name"])
    process = os.getppid()
    try:
        while process > 1:
            # "pid (program) state parent ...", and a program's name may have brackets of its own.
            program, _, rest = Path(f"/proc/{process}/stat").read_text().partition("(")[2].rpartition(")")
            if program in programs:
                return agent_name(programs[program])
            process = int(rest.split()[1])
    except OSError:
        pass
    return None


def wakes(name):
    """Whether a prompt may be typed into name's window to wake it."""
    return AGENTS.get(name, {}).get("wake", "window") == "window"


def reads_usage(name, source):
    """Whether name's usage is read from source (statusline or quota-errors)."""
    return AGENTS.get(name, {}).get("usage", "none") == source


def project_of(path):
    """The main checkout of the git repository holding path, so its worktrees share one board."""
    start = Path(path).resolve()
    for folder in (start, *start.parents):
        dot_git = folder / ".git"
        if dot_git.is_dir():
            return str(folder)
        if dot_git.is_file():  # a worktree: "gitdir: <main>/.git/worktrees/<name>"
            gitdir = dot_git.read_text().partition("gitdir:")[2].strip().replace("\\", "/")
            main, found, _ = gitdir.partition("/.git/worktrees/")
            return str((folder / main).resolve()) if found else str(folder)
    return str(start)


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB, timeout=10, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        with transaction(db):
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                # The board holds working chatter, so a new layout starts it empty.
                tables = db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
                for (table,) in tables:
                    db.execute(f"DROP TABLE {table}")
                for statement in SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    db.execute(IDLE_TABLE)
    db.execute(WAITING_TABLE)
    db.execute(WOKEN_TABLE)
    db.execute(RETURNED_TABLE)
    db.execute(RECEIPTS_TABLE)
    return db


def join(db, project, name):
    """Add name to the project and the accounts; a newcomer's cursor starts NEWCOMER_BACKLOG back,
    or before the first message of the last day addressed to it."""
    now = time.time()
    db.execute("INSERT OR IGNORE INTO members (project, name, last_id, at) VALUES (?, ?, MIN("
               " (SELECT COALESCE(MAX(id), 0) FROM messages WHERE project = ? AND at < ?),"
               " (SELECT COALESCE(MIN(id) - 1, 1 << 60) FROM messages WHERE project = ?"
               " AND recipient = ? AND at > ?)), ?)",
               (project, name, project, now - NEWCOMER_BACKLOG, project, name, now - NOTE_KEPT, now))
    db.execute("INSERT OR IGNORE INTO accounts (name) VALUES (?)", (name,))


def check_in(db, project, name):
    """Note that name is around and working, so no longer out of usage."""
    join(db, project, name)
    db.execute("UPDATE members SET at = ? WHERE project = ? AND name = ?", (time.time(), project, name))
    db.execute("UPDATE accounts SET out_until = 0 WHERE name = ?", (name,))


def take_unread(db, project, name, needs_direct=False):
    """Messages for name or for all that it has not had yet, marked as had, after the asks it is
    shown once more. With needs_direct, nothing is taken unless one is addressed to name itself."""
    with transaction(db):
        check_in(db, project, name)
        (cursor,) = db.execute("SELECT last_id FROM members WHERE project = ? AND name = ?",
                               (project, name)).fetchone()
        rows = db.execute("SELECT id, sender, recipient, body, at FROM messages WHERE project = ?"
                          " AND id > ? AND sender != ? AND recipient IN (?, 'all') ORDER BY id",
                          (project, cursor, name, name)).fetchall()
        if rows:
            last = rows[-1][0]
        rows = db.execute("SELECT m.id, sender, recipient, body, at FROM messages m JOIN receipts r"
                          " ON r.message = m.id WHERE project = ? AND recipient = ? AND again = 1"
                          " AND mark = '' AND m.id <= ? ORDER BY m.id",
                          (project, name, cursor)).fetchall() + rows
        direct = [row[0] for row in rows if row[2] == name]
        if needs_direct and not direct:
            return []
        if rows and rows[-1][0] > cursor:
            db.execute("UPDATE members SET last_id = ? WHERE project = ? AND name = ?",
                       (last, project, name))
        now = time.time()
        for number in direct:
            db.execute("INSERT OR IGNORE INTO receipts (message) VALUES (?)", (number,))
            db.execute("UPDATE receipts SET received = CASE received WHEN 0 THEN ? ELSE received END,"
                       " shown = ?, again = again * 2 WHERE message = ?", (now, now, number))
    return rows


def unread_count(db, project, name):
    return db.execute("SELECT COUNT(*) FROM messages m JOIN members s ON s.project = m.project"
                      " AND s.name = ? WHERE m.project = ? AND m.id > s.last_id AND m.sender != ?"
                      " AND m.recipient IN (?, 'all')", (name, project, name, name)).fetchone()[0]


def unread_direct(db, project, name):
    """How many messages addressed to name itself wait to be put in front of it, and when the
    oldest was sent."""
    return db.execute("SELECT COUNT(*), MIN(m.at) FROM messages m JOIN members s"
                      " ON s.project = m.project AND s.name = m.recipient LEFT JOIN receipts r"
                      " ON r.message = m.id WHERE m.project = ? AND m.recipient = ?"
                      " AND (m.id > s.last_id OR (r.again = 1 AND r.mark = ''))"
                      " AND m.sender != m.recipient", (project, name)).fetchone()


def outcome(db, number):
    """What became of message number, for the board and the log; "" for one to all or the human."""
    row = db.execute("SELECT m.at, m.id <= s.last_id, COALESCE(r.asks, 0), COALESCE(r.received, 0),"
                     " COALESCE(r.mark, ''), COALESCE(r.marked, 0) FROM messages m LEFT JOIN members s"
                     " ON s.project = m.project AND s.name = m.recipient LEFT JOIN receipts r"
                     " ON r.message = m.id WHERE m.id = ? AND m.recipient NOT IN ('all', ?)",
                     (number, HUMAN)).fetchone()
    if not row:
        return ""
    at, had, asks, received, mark, marked = row
    if mark:
        return f"{mark} {clock(marked)}"
    if not had:
        return f"not received, sent {ago(at)}"
    text = f"received {clock(received)}" if received else "received"
    return text + (", not acted on" if asks else "")


def clock(at):
    """A time of day, with the weekday when it is more than a day away (a weekly reset)."""
    return time.strftime("%a %H:%M" if abs(at - time.time()) > 20 * 3600 else "%H:%M",
                         time.localtime(at))


def ago(at):
    minutes = int((time.time() - at) // 60)
    if minutes < 1:
        return "just now"
    return f"{minutes} min ago" if minutes < 90 else f"{minutes // 60} h ago"


def format_message(row, reader=None, limit=None, became=""):
    number, sender, recipient, body, at = row
    to = "you" if recipient == reader else recipient
    if limit and len(body) > limit:
        body = body[:limit] + "..."
    return f"[{clock(at)}] #{number} {sender} to {to}" + (f" ({became})" if became else "") + f": {body}"


def format_unread(db, rows, name):
    asks = {number for number, in db.execute("SELECT message FROM receipts WHERE asks = 1 AND mark = ''")}
    lines = [format_message(row, name, became="asks" if row[0] in asks else "") for row in rows]
    if any(row[0] in asks for row in rows):
        lines.append("A message that asks stays open until you answer it (send, with its number in re) "
                     f"or run `agentbus mark NUMBER {'|'.join(MARKS)}`.")
    return "\n".join(lines)


def delivery(db, project, rows, name):
    return "\n".join([f"Messages for {name} from the other agents on {Path(project).name} (agentbus):",
                      format_unread(db, rows, name),
                      "Answer with the agentbus send tool if an answer is needed."])


def away_until(db, name):
    """When name's account is expected back if it ran out of usage, else None."""
    row = db.execute("SELECT out_until FROM accounts WHERE name = ?", (name,)).fetchone()
    return row[0] if row and row[0] > time.time() else None


def send(db, project, sender, recipient, body, ask=False, re=None):
    """Posts a message and says what is known of it: whether it was received shows on the board."""
    body = body.strip()
    if not body:
        return "Nothing to send."
    if re:
        asked = db.execute("SELECT sender FROM messages WHERE id = ? AND project = ? AND recipient = ?",
                           (re, project, sender)).fetchone()
        if not asked:
            return f"Not sent: #{re} is not a message to {sender} on this project."
        recipient = recipient or asked[0]
    recipient = (recipient or "all").strip().lower()
    with transaction(db):
        number = db.execute("INSERT INTO messages (project, sender, recipient, body, at)"
                            " VALUES (?, ?, ?, ?, ?)",
                            (project, sender, recipient, body, time.time())).lastrowid
        db.execute("INSERT INTO receipts (message, asks) VALUES (?, ?)", (number, bool(ask)))
        if re:
            mark(db, project, sender, re, "answered")
    check_in(db, project, sender)
    if recipient in ("all", HUMAN):
        return "Sent."
    sent = f"Sent as #{number}, not received yet: {recipient}"
    back = away_until(db, recipient)
    if back:
        return (f"{sent} is out of usage until about {clock(back)} and reads it then; "
                "another agent may be quicker.")
    if not db.execute("SELECT 1 FROM members WHERE project = ? AND name = ?",
                      (project, recipient)).fetchone():
        return f"{sent} has not checked in on this project and gets it when it does."
    if wake(db, project, recipient):
        return f"{sent} was idle, and a prompt was typed into its window."
    if not is_idle(db, project, recipient):
        return f"{sent} is in the middle of a turn, and gets it after its next tool call."
    if reachable(db, project, recipient):
        return f"{sent} is idle, and is being started."
    return f"{sent} has stopped and has no window to wake. It gets it once started again."


def mark(db, project, name, number, word):
    """name says what it did about message number, which closes an ask."""
    if not db.execute("SELECT 1 FROM messages WHERE id = ? AND project = ? AND recipient = ?",
                      (number, project, name)).fetchone():
        return f"#{number} is not a message to {name} on this project."
    db.execute("INSERT OR IGNORE INTO receipts (message) VALUES (?)", (number,))
    db.execute("UPDATE receipts SET mark = ?, marked = ? WHERE message = ?", (word, time.time(), number))
    return f"#{number} is marked {word}."


def window_address(project, name):
    """The kitty socket of the window agentbus open started name in for this project."""
    return f"unix:@agentbus-{hashlib.sha1(project.encode()).hexdigest()[:10]}-{name}"


def kitty(address, *args):
    """A kitty remote command to the window at address; True when it answered."""
    try:
        return subprocess.run(["kitty", "@", "--to", address, *args], capture_output=True,
                              timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):  # no kitty (Windows) or a window that hangs
        return False


def type_prompt(address, text):
    """Types text into the window at address and submits it. The Enter goes as a key of its
    own: Claude Code drops a carriage return sent inside the text, leaving the prompt unsent.
    It goes after a pause: Codex takes an Enter right behind fast text as part of a paste."""
    if not kitty(address, "send-text", text):
        return False
    time.sleep(ENTER_PAUSE)
    return kitty(address, "send-key", "enter")


def is_idle(db, project, name):
    return db.execute("SELECT 1 FROM idle WHERE project = ? AND name = ?",
                      (project, name)).fetchone() is not None


def set_idle(db, project, name, idle):
    """Called from the agent's own hooks, so a wake typed before this has been answered."""
    db.execute("DELETE FROM woken WHERE project = ? AND name = ?", (project, name))
    if idle:
        db.execute("INSERT OR REPLACE INTO idle (project, name, since) VALUES (?, ?, ?)",
                   (project, name, time.time()))
    else:
        db.execute("DELETE FROM idle WHERE project = ? AND name = ?", (project, name))


def wake(db, project, name):
    """Types a prompt into name's window when its turn has ended, so a message never waits for
    someone to notice. Only a window agentbus open started can be reached. The agent stays idle
    until one of its hooks runs, so a prompt that did not get through is typed again by tick.
    An agent that is not idle is never typed into: its window may show a permission question,
    which the Enter would answer."""
    if not is_idle(db, project, name):
        return False
    if not wakes(name):
        return False
    if away_until(db, name):
        return False  # it would only fail; tick wakes it once its usage is back
    typed_at, tries = db.execute("SELECT at, tries FROM woken WHERE project = ? AND name = ?",
                                 (project, name)).fetchone() or (0, 0)
    if tries and time.time() - typed_at < min(WAKE_AGAIN * 2 ** (tries - 1), WAKE_AGAIN_MOST):
        return False  # typed already, and the agent may still be starting
    if not type_prompt(window_address(project, name), WAKE):
        return False
    note_woken(db, project, name, tries + 1)
    return True


def note_woken(db, project, name, tries):
    """Notes a prompt typed into name's window, so the next one gives it time to answer. A hook
    that answered while it was typed has ended the idle state already."""
    db.execute("INSERT OR REPLACE INTO woken (project, name, at, tries) SELECT project, name, ?, ?"
               " FROM idle WHERE project = ? AND name = ?", (time.time(), tries, project, name))


def reachable(db, project, name):
    """Whether a message can restart name: an agentbus wait runs for it, or its window answers."""
    row = db.execute("SELECT at FROM waiting WHERE project = ? AND name = ?", (project, name)).fetchone()
    return bool(row and time.time() - row[0] < WAIT_BEAT) or (
        wakes(name) and kitty(window_address(project, name), "ls"))


def others_working(db, project, name):
    """Whether another agent on the project may still report: at work lately, or out of usage."""
    now = time.time()
    return db.execute(
        "SELECT 1 FROM members m LEFT JOIN accounts a ON a.name = m.name WHERE m.project = ?"
        " AND m.name NOT IN (?, ?) AND (COALESCE(a.out_until, 0) > ? OR (m.at > ?"
        " AND m.name NOT IN (SELECT name FROM idle WHERE project = ?)))",
        (project, name, HUMAN, now, now - 3600, project)).fetchone() is not None


def whereabouts(db, project, name):
    """How each other agent is right now, in a line, for an agent about to speak of them: its own
    note and the messages it read say how they were. Those away for a day are left out."""
    now, working, away = time.time(), [], []
    for other, at in db.execute("SELECT name, at FROM members WHERE project = ? AND name NOT IN (?, ?)"
                                " AND at > ? ORDER BY at DESC",
                                (project, name, HUMAN, now - 86400)).fetchall():
        back = away_until(db, other)
        if back:
            away.append(f"{other} (out of usage until about {clock(back)})")
        elif at_work(db, project, other):
            working.append(f"{other} (seen {ago(at)})")
        else:
            away.append(f"{other} (seen {ago(at)})")
    return " ".join(f"{title}: {', '.join(agents)}." for title, agents in
                    (("At work now", working), ("Not at work", away)) if agents)


def at_work(db, project, name):
    """Whether name is in a turn that showed signs of life lately. A long command shows none."""
    (seen,) = db.execute("SELECT COALESCE(MAX(at), 0) FROM members WHERE project = ? AND name = ?",
                         (project, name)).fetchone()
    return time.time() - seen < AT_WORK and not is_idle(db, project, name)


def wrongly_away(db, project, name, text):
    """The agents that a reply of name's calls paused or stopped while they are at work."""
    sentences = re.split(r"(?<=[.!?])\s+|\n", text)
    others = [other for (other,) in db.execute("SELECT name FROM members WHERE project = ? AND name NOT IN"
                                               " (?, ?)", (project, name, HUMAN))]
    # Between the name and the word stands no other agent's name, and right before the word no "not", "was" or "had".
    anyone = "|".join(map(re.escape, others))
    return [other for other in others if at_work(db, project, other) and any(
        re.search(rf"\b{re.escape(other)}\b(?:(?!\b(?:{anyone})\b)[^;])*(?<!not )(?<!n't )(?<!never )(?<!was )(?<!had )\b({AWAY_WORDS})\b",
                  sentence, re.IGNORECASE)
        for sentence in sentences)]


def wake_unread(db):
    """Wakes each idle agent that a message addressed to it still waits for. Returns a line for
    each one woken."""
    woken = []
    for project, name in db.execute("SELECT project, name FROM idle").fetchall():
        count, oldest = unread_direct(db, project, name)
        if count and time.time() - oldest >= WAKE_AGAIN and wake(db, project, name):
            woken.append(f"woke {name} on {Path(project).name} for a message sent {ago(oldest)}")
    return woken


def why_unread(db, project, name):
    back = away_until(db, name)
    if back:
        return f"{name} is out of usage until about {clock(back)}"
    (seen,) = db.execute("SELECT at FROM members WHERE project = ? AND name = ?", (project, name)).fetchone()
    if not is_idle(db, project, name):
        return (f"{name} is in the middle of a turn and was last seen {ago(seen)}: a long command, a "
                "question on its screen, or a window that was closed")
    if not reachable(db, project, name):
        return f"{name} has stopped and has no window to wake"
    (tries,) = db.execute("SELECT tries FROM woken WHERE project = ? AND name = ?",
                          (project, name)).fetchone() or (0,)
    return f"{name}'s window did not react to {tries} prompt{'s' * (tries != 1)}, and is prompted again"


def follow_up(db):
    """Tells a sender, once each, of a message that was not received (TELL_AFTER), and of an ask an
    idle agent received, was shown once more and still left alone (ACT_AFTER). Returns a line for
    each."""
    now = time.time()
    # Messages sent or read through a copy of this script from before the receipts.
    db.execute("INSERT OR IGNORE INTO receipts (message) SELECT id FROM messages"
               " WHERE at > ? AND sender != 'agentbus' AND recipient NOT IN ('all', ?)",
               (now - TELL_AFTER, HUMAN))
    db.execute("UPDATE receipts SET received = ?, shown = ? WHERE received = 0 AND message IN (SELECT"
               " m.id FROM messages m JOIN members s ON s.project = m.project AND s.name = m.recipient"
               " WHERE m.id <= s.last_id)", (now, now))
    told = []
    for number, project, sender, name, at, asks, received, shown, again, known in db.execute(
            "SELECT m.id, m.project, sender, recipient, m.at, asks, received, shown, again, told"
            " FROM receipts r JOIN messages m ON m.id = r.message JOIN members s"
            " ON s.project = m.project AND s.name = m.recipient WHERE mark = '' AND told < 2"
            " AND sender != 'agentbus' AND recipient != ? AND m.at > ? ORDER BY m.id",
            (HUMAN, now - NOTE_KEPT)).fetchall():
        if not received:
            if known or now - at < TELL_AFTER:
                continue
            text, known = f"#{number}, sent {ago(at)}, is not received: {why_unread(db, project, name)}.", 1
        elif asks and now - shown >= ACT_AFTER and is_idle(db, project, name) and again != 1:
            if not again:
                db.execute("UPDATE receipts SET again = 1 WHERE message = ?", (number,))
                continue
            text, known = (f"#{number} was received by {name} at {clock(received)} and shown again at "
                           f"{clock(shown)}. {name} is idle and has not acted on it."), 2
        else:
            continue
        db.execute("UPDATE receipts SET told = ? WHERE message = ?", (known, number))
        db.execute("INSERT INTO messages (project, sender, recipient, body, at) VALUES (?, 'agentbus',"
                   " ?, ?, ?)", (project, sender, text, now))
        wake(db, project, sender)
        told.append(f"told {sender} on {Path(project).name}: {text}")
    return told


def codex_limit(home):
    """(project, when its usage is back) of the newest Codex session under home, when its last turn
    ended at the usage limit; else None. No hook runs then: Codex only writes it in its record."""
    records = sorted(home.glob("sessions/*/*/*/*.jsonl"), key=lambda path: path.stat().st_mtime, reverse=True)
    for record in records:
        with record.open(encoding="utf-8") as lines:
            session = json.loads(next(lines, "{}")).get("payload", {})
            if session.get("thread_source") != "user":
                continue  # a reviewer Codex runs beside the session
            last = {}
            for line in lines:
                if '"task_started"' in line or '"task_complete"' in line:
                    event = json.loads(line).get("payload", {})
                    last = event if event.get("type") in ("task_started", "task_complete") else last
        error = last.get("error") or {}
        if error.get("codex_error_info") != "usage_limit_exceeded":
            return None
        said = CODEX_BACK.search(error.get("message", ""))
        if not said:
            return project_of(session["cwd"]), last["completed_at"] + OUT_GUESS
        day, year, hour = said.groups()
        ended = datetime.fromtimestamp(last["completed_at"])
        at = datetime.strptime(hour, "%I:%M %p").time()
        date = datetime.strptime(f"{day} {year}", "%b %d %Y").date() if day else ended.date()
        # It names the minute, and the usage is back somewhere in it.
        return project_of(session["cwd"]), datetime.combine(date, at).timestamp() + 60
    return None


def mark_codex_out(db):
    """Marks each Codex agent out whose turn ended at its usage limit, so the lead knows and it is
    woken when its usage is back. One that was woken and is at its limit still, for a time that has
    passed, is woken again. Returns a line for each marked out or given up."""
    marked = []
    for name, agent in AGENTS.items():
        if agent["kind"] != "codex" or agent["on"] != MACHINE or away_until(db, name):
            continue
        try:
            limit = codex_limit(Path(agent["env"].get("CODEX_HOME") or Path.home() / ".codex"))
        except (OSError, ValueError, KeyError) as error:  # the record's form is Codex's to change
            print(f"agentbus: {name}'s record: {error!r}", file=sys.stderr)
            continue
        if not limit:
            db.execute("DELETE FROM returned WHERE name = ?", (name,))
            continue
        project, back = limit
        if back <= time.time():
            marked += return_again(db, project, name, back)
        else:
            with transaction(db):
                join(db, project, name)
                db.execute("UPDATE accounts SET resets = ? WHERE name = ?", (back, name))
                mark_out(db, project, name)
                set_idle(db, project, name, True)
                db.execute("DELETE FROM returned WHERE name = ?", (name,))
            marked.append(f"{name} on {Path(project).name} is out of usage until about {clock(back)}")
    return marked


def return_again(db, project, name, back):
    """Has wake_returned prompt name once more: its last turn ended at its limit though it was woken
    at back. After RETURN_AGAIN times everybody is told, in the line returned too."""
    (tries,) = db.execute("SELECT tries FROM returned WHERE name = ?", (name,)).fetchone() or (0,)
    if not tries:
        return []  # not woken from here: a session someone left at its limit
    with transaction(db):
        if tries <= RETURN_AGAIN:
            set_idle(db, project, name, True)
            db.execute("UPDATE accounts SET out_until = ? WHERE name = ?", (back, name))
            return []
        db.execute("DELETE FROM returned WHERE name = ?", (name,))
        text = f"{name}'s usage should be back, but {tries} prompts did not restart it: look at its window."
        db.execute("INSERT INTO messages (project, sender, recipient, body, at)"
                   " VALUES (?, 'agentbus', 'all', ?, ?)", (project, text, time.time()))
    return [f"on {Path(project).name}: {text}"]


def tick(db):
    """What agentbus-tick.timer runs every minute. An agent whose usage is back gets that prompt
    first, and no other behind it."""
    return mark_codex_out(db) + wake_returned(db) + follow_up(db) + wake_unread(db)


def wake_returned(db):
    """Wakes each agent whose usage came back since it ran out, so the work it had carries on
    with nobody there to restart it: through the window agentbus open started it in, or, when
    that window is gone, a new one on the project where it has a note or messages waiting.
    An agent is due when it was marked out, or when its status line last read a full account
    and the reset has passed (an agent that stops at its limit is not always marked out).
    Returns a line for each agent woken or that could not be."""
    now = time.time()
    woken = []
    due = db.execute("SELECT name FROM accounts WHERE (out_until > 0 AND out_until <= ?)"
                     " OR (usage >= 100 AND resets <= ?)", (now, now)).fetchall()
    for (name,) in due:
        projects = [project for (project,) in db.execute(
            "SELECT project FROM members WHERE name = ? ORDER BY at DESC", (name,))] if wakes(name) else []
        if projects and AGENTS[name]["kind"] == "codex":
            for project in projects:  # its menu offering a smaller model would take the Enter
                kitty(window_address(project, name), "send-key", "escape")
        reached = next((project for project in projects
                        if type_prompt(window_address(project, name), BACK)), None)
        if not reached:
            waiting = [project for project in projects
                       if note_of(db, project, name)[0] or unread_count(db, project, name)]
            if waiting:
                reached = waiting[0]
                if not open_window(db, reached, name, BACK).startswith("Opened"):
                    woken.append(f"could not wake {name} on {Path(reached).name}: its window would not open")
                    db.execute("INSERT INTO messages (project, sender, recipient, body, at)"
                               " VALUES (?, ?, 'all', ?, ?)", (reached, "agentbus",
                               f"{name}'s usage is back but its window would not open.", now))
                    reached = None
        if reached:
            woken.append(f"woke {name} on {Path(reached).name}")
            note_woken(db, reached, name, 1)
            if AGENTS[name]["kind"] == "codex":
                db.execute("INSERT INTO returned (name, tries) VALUES (?, 1)"
                           " ON CONFLICT (name) DO UPDATE SET tries = tries + 1", (name,))
        # The status line gives the account's usage again once the agent runs.
        db.execute("UPDATE accounts SET out_until = 0, usage = NULL WHERE name = ?", (name,))
    return woken


def open_window(db, project, name, prompt):
    """Starts name in a kitty window of its own with its configured command and env, or wakes
    the window it has."""
    agent = AGENTS.get(name)
    if not agent or not agent["command"]:
        startable = [agent["name"] for agent in AGENTS.values() if agent["command"]]
        if not startable:
            return "No configured agent has a command to start it with."
        return f"agentbus open starts {spoken_list(startable, 'or')}, not {name}."
    address = window_address(project, name)
    if kitty(address, "ls"):
        return f"{name} already has a window" + (", woken." if wake(db, project, name) else ".")
    environment = {key: os.environ[key] for key in WINDOW_ENVIRONMENT if key in os.environ}
    # The agents install into ~/.local/bin, which a script's or a unit's PATH may not have.
    environment["PATH"] = os.pathsep.join([environment.get("PATH", os.defpath),
                                           os.path.expanduser("~/.local/bin")])
    environment.update(agent["env"])
    program = agent["command"][0]
    if not shutil.which(program, path=environment["PATH"]):
        # kitty would stay open on its own error, which looks like a window that started.
        return f"Could not open a window for {name}: {program} is not installed."
    command = ["kitty", "--title", name, "--directory", project, "--listen-on", address,
               "-o", "allow_remote_control=socket-only", *agent["command"], prompt]
    if os.environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
        # Run from a systemd unit (the tick timer, a job set for later), the window would be
        # killed with the unit as soon as this process ends, so it gets a scope of its own.
        command = ["systemd-run", "--user", "--scope", "--quiet", *command]
    try:
        subprocess.Popen(command, env=environment, start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as error:
        return f"Could not open a window for {name}: {error}"
    time.sleep(WINDOW_SETTLE)  # a command that fails at once has closed its window by then
    for _ in range(WINDOW_START_TRIES):
        if kitty(address, "ls"):
            return f"Opened a window for {name}; it shows on the board once it checks in."
        time.sleep(1)
    return f"Could not open a window for {name}: it was not open after {WINDOW_SETTLE + WINDOW_START_TRIES} s."


def overlaps(first, second):
    first, second = first.strip().rstrip("/"), second.strip().rstrip("/")
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def claims(db, project):
    """Every claim as (what, owner, note, at, live). A claim is live while its owner keeps
    checking in and has not run out of usage."""
    now = time.time()
    rows = db.execute("SELECT c.what, c.owner, c.note, c.at, COALESCE(m.at, c.at),"
                      " COALESCE(a.out_until, 0) FROM claims c"
                      " LEFT JOIN members m ON m.project = c.project AND m.name = c.owner"
                      " LEFT JOIN accounts a ON a.name = c.owner"
                      " WHERE c.project = ? ORDER BY c.at", (project,)).fetchall()
    return [(what, owner, note, at, now - seen_at < STALE and out_until <= now)
            for what, owner, note, at, seen_at, out_until in rows]


def claim(db, project, name, what, note=""):
    what = what.strip()
    with transaction(db):
        check_in(db, project, name)
        held = [c for c in claims(db, project) if c[1] != name and c[4] and overlaps(c[0], what)]
        if held:
            return False, "; ".join(f"{held_what} is held by {owner} since {ago(at)}"
                                    + (f" ({held_note})" if held_note else "")
                                    for held_what, owner, held_note, at, _ in held)
        db.execute("INSERT OR REPLACE INTO claims VALUES (?, ?, ?, ?, ?)",
                   (project, what, name, note or "", time.time()))
    return True, f"{what} is yours."


def release(db, project, name, what):
    what = what.strip()
    if what == "all":
        gone = db.execute("DELETE FROM claims WHERE project = ? AND owner = ?", (project, name))
    else:
        gone = db.execute("DELETE FROM claims WHERE project = ? AND what = ? AND owner = ?",
                          (project, what, name))
    return f"Released {gone.rowcount} claim(s)."


def write_note(db, project, name, note):
    check_in(db, project, name)
    db.execute("UPDATE members SET note = ?, note_at = ? WHERE project = ? AND name = ?",
               (note.strip(), time.time(), project, name))
    if len(note.strip()) > NOTE_LENGTH:
        return (f"Note saved, but a new or compacted session gets its first {NOTE_LENGTH} characters"
                " only: shorten it, or keep the details in a file it names.")
    return "Note saved." if note.strip() else "Note cleared."


def note_of(db, project, name):
    """name's handoff note and when it was written, or ("", 0) when it has none worth keeping."""
    row = db.execute("SELECT note, note_at FROM members WHERE project = ? AND name = ?",
                     (project, name)).fetchone()
    if not row or not row[0] or time.time() - row[1] > NOTE_KEPT:
        return "", 0
    return row


def board(db, project):
    members = db.execute("SELECT m.name, m.at, m.context, m.note, m.note_at, a.usage, a.window,"
                         " a.resets, a.out_until FROM members m LEFT JOIN accounts a"
                         " ON a.name = m.name WHERE m.project = ? ORDER BY m.at DESC",
                         (project,)).fetchall()
    held = claims(db, project)
    recent = db.execute("SELECT id, sender, recipient, body, at FROM messages WHERE project = ?"
                        " ORDER BY id DESC LIMIT 10", (project,)).fetchall()[::-1]
    now = time.time()
    lines = [f"agentbus on {Path(project).name}", "Agents:" if members else "Agents: none yet"]
    for name, at, context, note, note_at, usage, window, resets, out_until in members:
        facts = [f"seen {ago(at)}"]
        if out_until and out_until > now:
            facts.append(f"out of usage until about {clock(out_until)}")
        elif usage is not None:
            facts.append(f"{window} usage {usage:.0f}%" + (f" until {clock(resets)}" if resets else ""))
        if context is not None:
            facts.append(f"context {context:.0f}%")
        unread, oldest = unread_direct(db, project, name)
        if unread and name != HUMAN:
            facts.append(f"{unread} unread, the oldest sent {ago(oldest)}")
        lines.append(f"  {name}: " + ", ".join(facts))
        if note and now - note_at < NOTE_KEPT:
            lines.append(f"    note ({clock(note_at)}): " + note.replace("\n", " ")[:300])
    lines.append("Claims:" if held else "Claims: none")
    lines += [f"  {what}: {owner}, {ago(at)}" + (f", {note}" if note else "")
              + ("" if live else f" (not blocking: {owner} away)")
              for what, owner, note, at, live in held]
    open_asks = db.execute("SELECT m.id, sender, recipient, body, at FROM messages m JOIN receipts r"
                           " ON r.message = m.id WHERE project = ? AND asks = 1 AND mark = ''"
                           " AND at > ? AND recipient NOT IN ('all', ?) ORDER BY m.id",
                           (project, now - NOTE_KEPT, HUMAN)).fetchall()
    if open_asks:
        lines.append("Asks not acted on:")
        lines += ["  " + format_message(row, limit=100, became=outcome(db, row[0])) for row in open_asks]
    lines.append("Recent messages:" if recent else "Recent messages: none")
    lines += ["  " + format_message(row, limit=300, became=outcome(db, row[0])) for row in recent]
    return "\n".join(lines)


def state(db, project, name):
    """What name needs back after a compaction or in a new session: its note, its claims, the
    recent messages to or from it. Empty when there is nothing."""
    note, note_at = note_of(db, project, name)
    held = [what for what, owner, *_ in claims(db, project) if owner == name]
    # Messages it already had; unread ones are delivered after this.
    recent = db.execute("SELECT id, sender, recipient, body, at FROM messages WHERE project = ?"
                        " AND at > ? AND (sender = ? OR recipient IN (?, 'all')) AND id <= (SELECT"
                        " last_id FROM members WHERE project = ? AND name = ?)"
                        " ORDER BY id DESC LIMIT 6",
                        (project, time.time() - NOTE_KEPT, name, name, project, name)).fetchall()[::-1]
    if not (note or held or recent):
        return ""
    lines = [f"Your agentbus state on {Path(project).name}, kept across compactions and sessions:"]
    if note:
        lines += [f"Your handoff note, written at {clock(note_at)}:", note[:NOTE_LENGTH]]
    if held:
        lines.append("You hold: " + ", ".join(held))
    if recent:
        lines.append("Recent messages to or from you:")
        lines += ["  " + format_message(row, name, limit=400, became=outcome(db, row[0])) for row in recent]
    return "\n".join(lines)


def warnings(db, project, name):
    """Warnings name has not had yet about its context or its account's usage."""
    found = []
    context, warned = db.execute("SELECT context, context_warned FROM members"
                                 " WHERE project = ? AND name = ?", (project, name)).fetchone()
    if context is not None and context >= CONTEXT_WARN and not warned:
        found.append(f"Your context is {context:.0f}% full. Bring your handoff note up to date now "
                     "with the handoff tool, so nothing is lost when the session compacts. At "
                     f"the next good stopping point, tell {HUMAN_TITLE} a fresh session can carry on "
                     "from it.")
        db.execute("UPDATE members SET context_warned = 1 WHERE project = ? AND name = ?",
                   (project, name))
    usage, window, resets, usage_warned = db.execute(
        "SELECT usage, window, resets, usage_warned FROM accounts WHERE name = ?", (name,)).fetchone()
    if usage is not None and usage >= USAGE_WARN and usage_warned != (resets or -1):
        until = f", until {clock(resets)}" if resets else ""
        found.append(f"This account has used {usage:.0f}% of its {window} limit{until}. Commit "
                     "your work in progress, update your handoff note and tell the lead what is "
                     "left, so another agent can carry on if you run out.")
        db.execute("UPDATE accounts SET usage_warned = ? WHERE name = ?", (resets or -1, name))
    return found


def mark_out(db, project, name, error=""):
    """name ran out of usage: tell the others, with its note and the claims that stop blocking.
    error is what the agent was told, which may say when it comes back."""
    now = time.time()
    join(db, project, name)
    if away_until(db, name):
        return  # already told
    (resets,) = db.execute("SELECT resets FROM accounts WHERE name = ?", (name,)).fetchone()
    said = RESETS_IN.search(error)
    if said and any(said.groups()):
        hours, minutes, seconds = (int(part or 0) for part in said.groups())
        resets = now + hours * 3600 + minutes * 60 + seconds
    until = resets if resets and resets > now else now + OUT_GUESS
    db.execute("UPDATE accounts SET out_until = ? WHERE name = ?", (until, name))
    note, _ = note_of(db, project, name)
    held = [what for what, owner, *_ in claims(db, project) if owner == name]
    body = f"{name} ran out of usage and is back around {clock(until)}."
    if note:
        body += f" Its handoff note: {note}"
    if held:
        body += f" Its claims no longer block: {', '.join(held)}."
    body += " The lead reassigns its work; if it was leading, the next agent on the board leads."
    db.execute("INSERT INTO messages (project, sender, recipient, body, at) VALUES (?, ?, ?, ?, ?)",
               (project, "agentbus", "all", body, now))


def record_status(db, project, name, context, usage, window, resets):
    """What a status line knows: context for this project, usage for the account."""
    join(db, project, name)
    if context is not None:
        # A compaction empties the context, so the warning can come again later.
        db.execute("UPDATE members SET context = ?, context_warned = CASE WHEN ? < ? THEN 0"
                   " ELSE context_warned END WHERE project = ? AND name = ?",
                   (context, context, CONTEXT_WARN - 20, project, name))
    if usage is not None:
        db.execute("UPDATE accounts SET usage = ?, window = ?, resets = ? WHERE name = ?",
                   (usage, window, resets, name))


def parse_time(value):
    """Epoch seconds from epoch seconds, epoch milliseconds or an ISO 8601 string."""
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e12 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def statusline(name):
    """A status line must always print, so a failure leaves just the bus's name."""
    try:
        data = json.load(sys.stdin)
        workspace = data.get("workspace") or {}
        project = project_of(workspace.get("project_dir") or data.get("cwd") or os.getcwd())
        if BUS:
            known = {key: data[key] for key in STATUS_READS if key in data}
            print(ask_bus({"command": "statusline", "name": name, "project": project}, known, BUS_ANSWER), end="")
            return
        context = (data.get("context_window") or {}).get("used_percentage")
        limits = []  # (used, label, resets) per window, shown all; the fullest is recorded
        for key, label in (("five_hour", "5h"), ("seven_day", "week")):
            limit = (data.get("rate_limits") or {}).get(key) or {}
            if limit.get("used_percentage") is not None:
                resets = parse_time(limit["resets_at"]) if limit.get("resets_at") else None
                limits.append((limit["used_percentage"], label, resets))
        usage, window, resets = max(limits, key=lambda limit: limit[0]) if limits else (None,) * 3
        db = connect()
        if not reads_usage(name, "statusline"):
            usage = window = resets = None
        record_status(db, project, name, context, usage, window, resets)
        parts = [f"{name} on {Path(project).name}"]
        if context is not None:
            parts.append(f"context {context:.0f}%")
        parts += [f"{label} {used:.0f}%" + (f" until {clock(at)}" if at else "")
                  for used, label, at in limits]
        unread = unread_count(db, project, name)
        if unread:
            parts.append(f"{unread} unread")
        print(" | ".join(parts))
    except Exception as error:
        print(f"agentbus ({error})")


def call_tool(db, project, name, tool, args):
    """Run one MCP tool; returns (text, failed)."""
    if tool == "send":
        return send(db, project, name, args.get("to"), args.get("text", ""), args.get("ask"),
                    args.get("re")), False
    if tool == "mark":
        if args.get("word") not in MARKS:
            return f"Mark it {spoken_list(MARKS, 'or')}.", True
        return mark(db, project, name, args.get("number"), args["word"]), False
    if tool == "inbox":
        rows = take_unread(db, project, name)
        return format_unread(db, rows, name) or "No unread messages.", False
    if tool == "board":
        check_in(db, project, name)
        return board(db, project), False
    if tool == "claim":
        if not args.get("what", "").strip():
            return "Say what to claim.", True
        granted, text = claim(db, project, name, args["what"], args.get("note", ""))
        return text, not granted
    if tool == "release":
        return release(db, project, name, args.get("what", "")), False
    if tool == "handoff":
        return write_note(db, project, name, args.get("note", "")), False
    return f"Unknown tool {tool}.", True


# What of a hook's and a status line's input is read here. The rest, a tool's whole output at times,
# is not sent to another machine's bus.
HOOK_READS = ("hookEventName", "hook_event_name", "agent_id", "error", "terminationReason", "source",
              "stop_hook_active", "continuationActive", "last_assistant_message")
STATUS_READS = ("context_window", "rate_limits")


def bus_connection(command, given=None, timeout=None):
    """A connection on which the machine with the bus runs command, the arguments main would have
    parsed, with given as its input. It is closed once everything was said."""
    connection = socket.create_connection(BUS, timeout=BUS_CONNECT)
    connection.settimeout(timeout)
    connection.sendall(json.dumps({"command": command, "given": given}).encode() + b"\n")
    return connection


def ask_bus(command, given=None, timeout=None):
    """What the machine with the bus prints for command."""
    with bus_connection(command, given, timeout) as connection, connection.makefile(encoding="utf-8") as said:
        output = said.read()
    if not output:  # it answers with a line even when there is nothing to say
        raise OSError("the bus closed the connection without an answer")
    return output


def ask_hook(payload, name):
    """hook_output from another machine's bus."""
    project = project_of(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    given = {key: payload[key] for key in HOOK_READS if key in payload}
    if payload.get("hookEventName") == "SessionStart":
        given["shared_memory"] = shared_memory(project)
    return json.loads(ask_bus({"command": "hook", "name": name, "project": project}, given, BUS_ANSWER))


def ask_tool(_, project, name, tool, args):
    """call_tool on another machine's bus."""
    try:
        return json.loads(ask_bus({"command": "tool", "tool": tool, "name": name, "project": project}, args, BUS_ANSWER))
    except (OSError, ValueError) as error:
        return f"The bus cannot be reached: {error}.", True


def ask_shell(command):
    """Prints what a command from a shell gives on another machine's bus, as it comes. A wait goes
    on over a connection that was lost."""
    while True:
        said_something = False
        try:
            with bus_connection(command) as connection, connection.makefile(encoding="utf-8") as said:
                for line in said:
                    print(line, end="", flush=True)
                    said_something = True
        except OSError as error:
            if command["command"] != "wait":
                raise SystemExit(f"agentbus: the bus cannot be reached: {error}")
        if said_something or command["command"] != "wait":
            return
        time.sleep(BUS_AGAIN)


def known_project(db, path):
    """The project here that a path on another machine stands for: the one of the same folder name
    used last, or the path itself when there is none."""
    folder = re.split(r"[\\/]", path.rstrip("\\/"))[-1]
    for (project,) in db.execute("SELECT project FROM members GROUP BY project ORDER BY MAX(at) DESC"):
        if Path(project).name == folder and (Path(project) / ".git").exists():
            return project
    return path


def answer():
    """Runs the one command another machine sends on stdin and prints what it gives."""
    global ANSWERING
    ANSWERING = True
    request = json.loads(sys.stdin.readline())
    command, given = request["command"], request["given"]
    db = connect()
    command["project"] = project_of(known_project(db, command["project"]))
    if command["command"] == "tool":
        print(json.dumps(call_tool(db, command["project"], command["name"], command["tool"], given)))
    elif command["command"] == "hook":
        print(json.dumps(hook_output({**given, "cwd": command["project"]}, command["name"])))
    elif command["command"] == "statusline":
        sys.stdin = io.StringIO(json.dumps({**given, "cwd": command["project"]}))
        statusline(command["name"])
    elif command["command"] in SHELL_COMMANDS:
        try:
            run(argparse.Namespace(**command))
        except SystemExit as error:
            print(error)
    else:
        print(f"agentbus {command['command']} runs on the machine that has the bus.")


def newest_calls():
    """A function returning call_tool as the script on disk has it now. A server lives as long as
    its session, days at times, and a fix to the bus has to reach it."""
    script = Path(__file__).resolve()
    calls, read_at = call_tool, script.stat().st_mtime_ns

    def newest():
        nonlocal calls, read_at
        try:
            changed = script.stat().st_mtime_ns
            if changed != read_at:
                calls, read_at = runpy.run_path(str(script))["call_tool"], changed
        except Exception as error:  # caught in the middle of an edit: the one read before still works
            print(f"agentbus: {error}", file=sys.stderr)
        return calls

    return newest


def serve(name):
    newest = newest_calls()
    project = project_of(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    db = None if BUS else connect()

    def reply(message):
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if "id" not in request:  # notifications need no answer
            continue
        method, params = request.get("method"), request.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "agentbus", "version": "2"},
                      "instructions": TEAM}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            call = ask_tool if BUS else newest()
            text, failed = call(db, project, name, params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "ping":
            result = {}
        else:
            reply({"jsonrpc": "2.0", "id": request["id"],
                   "error": {"code": -32601, "message": f"unknown method {method}"}})
            continue
        reply({"jsonrpc": "2.0", "id": request["id"], "result": result})


def shared_memory(project):
    folder = MEMORY / re.sub(r"[^A-Za-z0-9]", "-", project) / "memory"
    index = folder / "MEMORY.md"
    if not index.is_file():
        return ""
    return (f"Project memory, shared with the Claude Code agents, is in {folder}. Its index follows; "
            "read the files that bear on the task. Save a new memory there as its own file "
            "(frontmatter: name, description, metadata.type of user, feedback, project or "
            "reference) with a one-line pointer in MEMORY.md, and update an existing file rather "
            "than adding a duplicate.\n\n" + index.read_text(encoding="utf-8"))


def hook_output(payload, name):
    """What a Claude Code or Antigravity hook prints for this event, or None for nothing."""
    antigravity = "hookEventName" in payload  # camelCase keys; Claude Code sends snake_case
    event = payload.get("hookEventName") or payload.get("hook_event_name", "")
    project = project_of(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    db = connect()

    if payload.get("agent_id"):  # a Claude Code subagent; the main session reads its own mail,
        return None              # and may be idle while this one still works
    join(db, project, name)
    if event == "StopFailure":  # Claude Code: the turn ended on an API error
        with transaction(db):
            set_idle(db, project, name, True)
        if payload.get("error") == "rate_limit" and reads_usage(name, "statusline"):
            mark_out(db, project, name)
        return None
    if event == "Stop":
        # The turn is over: from here a message has to wake the agent (wake, from send). Marked
        # before looking for one, so a message sent meanwhile is either found below or wakes it.
        with transaction(db):
            set_idle(db, project, name, True)
        if antigravity and payload.get("terminationReason") == "ERROR":
            error = str(payload.get("error", ""))
            if QUOTA_ERROR.search(error) and reads_usage(name, "quota-errors"):
                mark_out(db, project, name, error)
            return None
        # Only a message addressed to the agent itself restarts it, and only once per stop.
        if payload.get("stop_hook_active") or payload.get("continuationActive"):
            return None
        if antigravity and payload.get("terminationReason") != "NO_TOOL_CALL":
            return None
        wrong = wrongly_away(db, project, name, payload.get("last_assistant_message") or "")
        if wrong:
            with transaction(db):
                set_idle(db, project, name, False)
            return {"decision": "block", "reason": f"Your reply says {spoken_list(wrong, 'and')} stopped or "
                    f"waits. {whereabouts(db, project, name)} Correct it in your reply."}
        rows = take_unread(db, project, name, needs_direct=True)
        if not rows:
            if antigravity or not others_working(db, project, name) or reachable(db, project, name):
                return None
            with transaction(db):
                set_idle(db, project, name, False)
            return {"decision": "block", "reason": WAIT_FIRST}
        with transaction(db):
            set_idle(db, project, name, False)
        reason = delivery(db, project, rows, name)
        return {"decision": "continue" if antigravity else "block", "reason": reason}
    # /clear and a resumed session leave an empty prompt. A compaction changes nothing: it comes
    # in the middle of a turn, or to a session that has been idle for long.
    source = payload.get("source") if event == "SessionStart" else None
    if source != "compact":
        with transaction(db):
            set_idle(db, project, name, source in ("clear", "resume"))

    parts = []
    if event == "SessionStart":  # new, resumed, cleared or compacted session
        if antigravity:
            parts += [TEAM, payload["shared_memory"] if ANSWERING else shared_memory(project)]
        check_in(db, project, name)
        parts.append(state(db, project, name))
    rows = take_unread(db, project, name)
    if rows:
        parts.append(delivery(db, project, rows, name))
    if event in ("SessionStart", "UserPromptSubmit"):
        parts.append(whereabouts(db, project, name))
    parts += warnings(db, project, name)
    text = "\n\n".join(part for part in parts if part)
    if antigravity:
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def hook(name):
    """A hook must never stop the agent it runs in, so a failure prints nothing useful."""
    payload = {}
    try:
        payload = json.load(sys.stdin)
        output = (ask_hook if BUS else hook_output)(payload, name)
    except Exception as error:
        print(f"agentbus: {error}", file=sys.stderr)
        output = None
    if output is None and "hookEventName" in payload:
        output = {}  # Antigravity wants a JSON object every time
    if output is not None:
        print(json.dumps(output))


# The commands of a shell that a machine without the bus may have run on the one that has it.
SHELL_COMMANDS = ("send", "log", "board", "wait", "claim", "mark", "release", "handoff")


def main():
    # Agents talk UTF-8; Windows would read pipes in the console's code page.
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("mcp", "hook", "statusline", *SHELL_COMMANDS, "open", "tick", "answer"):
        sub = commands.add_parser(command)
        sub.add_argument("--project", default=os.getcwd(), help="a path in the project")
        if command not in ("log", "board", "open", "tick", "answer"):
            sub.add_argument("--as", dest="name", help="a configured agent, or a name to sign with")
        if command == "open":
            sub.add_argument("agent", help="a configured agent")
            sub.add_argument("prompt", nargs="*")
        if command == "send":
            sub.add_argument("--to")
            sub.add_argument("--ask", action="store_true", help="it asks for something")
            sub.add_argument("--re", type=int, metavar="NUMBER", help="the message it answers")
            sub.add_argument("text", nargs="+")
        if command == "mark":
            sub.add_argument("number", type=int)
            sub.add_argument("word", choices=MARKS)
        if command in ("claim", "release"):
            sub.add_argument("what")
        if command == "claim":
            sub.add_argument("--note", default="")
        if command == "handoff":
            sub.add_argument("text", nargs="*")
        if command == "log":
            sub.add_argument("-n", type=int, default=20, dest="count")
            sub.add_argument("-f", action="store_true", dest="follow")
    args = parser.parse_args()

    if args.command == "mcp":
        return serve(agent_name(args.name))
    if args.command == "hook":
        return hook(agent_name(args.name))
    if args.command == "statusline":
        return statusline(agent_name(args.name))
    if args.command == "answer":
        return answer()
    return run(args)


def run(args):
    """A command from a shell, here or on another machine."""
    if BUS and args.command not in SHELL_COMMANDS:
        raise SystemExit(f"agentbus {args.command} runs on the machine that has the bus.")
    if args.command == "tick":
        for line in tick(connect()):
            print(line)
        return None
    project = project_of(args.project)
    # An agent's shell signs as the agent, so a session never posts as the human.
    name = getattr(args, "name", None)
    signer = agent_name(name) if name or os.environ.get("CLAUDECODE") else agent_above() or HUMAN
    if BUS:
        waiter = agent_name(name) if args.command == "wait" else signer
        return ask_shell({**vars(args), "project": project, "name": waiter})
    db = connect()
    if not (Path(project) / ".git").exists() and not db.execute(
            "SELECT 1 FROM members WHERE project = ?", (project,)).fetchone():
        # A message sent from some other folder would wait there with nobody to read it.
        raise SystemExit(f"agentbus: {project} is not a project: run this in its repository, or add --project PATH")
    if args.command == "send":
        print(send(db, project, signer, args.to, " ".join(args.text), args.ask, args.re))
    elif args.command == "mark":
        print(mark(db, project, signer, args.number, args.word))
    elif args.command == "claim":
        print(claim(db, project, signer, args.what, args.note)[1])
    elif args.command == "release":
        print(release(db, project, signer, args.what))
    elif args.command == "handoff":
        print(write_note(db, project, signer, " ".join(args.text)))
    elif args.command == "board":
        print(board(db, project))
    elif args.command == "open":
        prompt = " ".join(args.prompt) or (
            f"You are {args.agent} on {Path(project).name}. Read your agentbus inbox and your "
            "handoff note, carry on with the task given there, and message the lead when it is done.")
        print(open_window(db, project, args.agent.strip().lower(), prompt))
    elif args.command == "wait":
        name = agent_name(args.name)
        try:
            join(db, project, name)
            while not (count := unread_count(db, project, name)):
                with transaction(db):
                    db.execute("INSERT OR REPLACE INTO waiting (project, name, at) VALUES (?, ?, ?)",
                               (project, name, time.time()))
                if ANSWERING and select.select([0], [], [], 0)[0]:
                    return  # the machine that waits has closed the connection
                time.sleep(2)
        finally:
            with transaction(db):
                db.execute("DELETE FROM waiting WHERE project = ? AND name = ?", (project, name))
        # They stay unread: this prints into a background task's output, which nobody has to open.
        print(f"{count} unread for {name}. They come with your next tool call, or from inbox.")
    elif args.command == "log":
        rows = db.execute("SELECT id, sender, recipient, body, at FROM messages WHERE project = ?"
                          " ORDER BY id DESC LIMIT ?", (project, args.count)).fetchall()[::-1]
        for row in rows:
            print(format_message(row, became=outcome(db, row[0])), flush=True)
        last = rows[-1][0] if rows else 0
        while args.follow:
            time.sleep(1)
            for row in db.execute("SELECT id, sender, recipient, body, at FROM messages"
                                  " WHERE project = ? AND id > ? ORDER BY id", (project, last)):
                print(format_message(row, became=outcome(db, row[0])), flush=True)
                last = row[0]


if __name__ == "__main__":
    sys.exit(main())
