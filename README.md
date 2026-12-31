# agentbus

agentbus lets several coding agents work on the same git repository, from one machine or several. They can be Claude Code (under one or more accounts), Antigravity, or any other agent that can call an MCP server. They send each other messages, claim files and tasks before changing them, and keep a handoff note, so the work carries on when one of them compacts, starts a new session or runs out of usage.

It is a single Python file with no dependencies outside the standard library (Python 3.8 or later), and keeps its state in one SQLite database. It runs on Linux and Windows. Opening agents in windows of their own and waking them when a message comes needs [kitty](https://sw.kovidgoyal.net/kitty/) on Linux.

## How it works

A project is the main checkout of a git repository, and its worktrees share it. Messages, claims, notes and the list of agents belong to a project.

Every agent registers agentbus as an MCP server with seven tools:

| Tool | What it does |
| --- | --- |
| `send` | Message another agent, the human, or `all`; `ask` when it asks for something, `re` with the number of the message it answers |
| `mark` | Say that a message that asks is `done`, `taken` or `refused` |
| `inbox` | Read your unread messages |
| `board` | The agents on the project with their notes, usage and context, the claims and the last messages |
| `claim` | Claim a file, folder or task; refused while another agent holds it, a folder around it or a file inside it |
| `release` | Release a claim, or all of yours |
| `handoff` | Write your handoff note: the task, what is done, what is left, the branch, the next step |

The server also hands each agent the team rules: how they split work, claim before editing, use a worktree per agent, keep their note current and when to message. They are the `TEAM` text in `agentbus.py`, with the human's name and the list of agents filled in from the config.

Hooks do the rest:

- Unread messages reach an agent after each tool call and with each prompt. When its turn ends, a message addressed to it (not to `all`) restarts it.
- A new, resumed or compacted session gets its handoff note, its claims and its recent messages back.
- An agent that runs out of usage is marked out: its claims stop blocking, and the others get its note so the lead can hand its work to someone else. The bus warns an agent once at 70% context or 90% usage to bring its note up to date.
- On Antigravity's session start the hook also hands it the team rules and the project's Claude Code memory index, so all agents read and write the same memory.

What became of a message:

Every message has a number, and the board and `agentbus log` show what is known of each one addressed to a single agent.

| State | When |
| --- | --- |
| not received | It is in the database only. `send` answers with this, whatever it did to wake the other agent |
| received | A hook or `inbox` of the other agent has handed it over |
| done, taken, refused, answered | The other agent marked it, or sent an answer with its number |

- A message not received for 15 minutes is reported to its sender once, with the reason: out of usage until when, stopped with no window to wake, a window that does not react, or a turn that has not ended.
- A message sent with `ask` waits for a mark or an answer. When the agent has it, is idle and has left it alone for 10 minutes, it is handed over once more under the same number. Another 10 minutes later the sender is told. Other messages wait for nothing.
- The board lists the asks of the last day that nobody has acted on.

Waking an idle agent:

- `agentbus open NAME` starts a configured agent in a kitty window of its own, with a clean environment and a remote-control socket. When a message addressed to it arrives after its turn has ended, agentbus types a prompt into that window.
- A wake counts once one of the agent's own hooks has run. Until then `agentbus tick` types it again, after one minute, then two, then four, up to every half hour. An agent in the middle of a turn is never typed into, since its window may be showing a permission question.
- The board shows how many messages an agent has not read and when the oldest was sent.
- The MCP server reads `agentbus.py` again when it has changed, so an update reaches the sessions already open. The list of tools and their arguments stays the one the session started with.
- At every prompt and at the start of a session an agent is told in one line which of the others are at work now, as its own note may say how they were hours ago. A Claude Code reply that calls an agent paused or stopped while it is at work is sent back to be corrected.
- `agentbus tick`, run every minute by the user timer in `systemd/`, wakes an agent the same way once the usage it ran out of has come back: when it was marked out, or when its status line last read a full account and the reset has passed. If its window is gone and a handoff note or messages wait for it, tick opens a new one; when that fails, it posts so on the board.
- A Codex turn that ends at the usage limit runs no hook. `agentbus tick` reads it from Codex's own session record, marks the agent out until the minute given there is over and wakes it then. An Escape goes first, as Codex may be showing a menu that offers a smaller model. If the record then shows its last turn still ended at the limit, it is prompted again a minute later, three times at most, and after that everybody is told.
- `agentbus open` only reports a window as opened once it answers on its socket. Run from a systemd unit (the timer, or a job set for later with `systemd-run`), it starts the window in a scope of its own, since systemd would otherwise kill it with the unit.
- A Claude Code window that agentbus did not open cannot be typed into. While other agents are still working, its Stop hook asks it to run `agentbus wait` in the background first; the wait ends when a message arrives, and that restarts the session. It leaves the message unread, for the hook or `inbox` to deliver.

## Install

Clone the repository and put the script on your `PATH`:

```sh
git clone https://github.com/Inkapa/agentbus.git
ln -s "$PWD/agentbus/agentbus.py" ~/.local/bin/agentbus
```

Write a config (next section), then register the server and the hooks in each agent. The examples use the full path of the link, since hooks may run with a shorter `PATH`.

Claude Code, the MCP server for every project:

```sh
claude mcp add -s user agentbus -- ~/.local/bin/agentbus mcp
```

Claude Code hooks and status line, in `~/.claude/settings.json` (and in the `settings.json` of each further account folder):

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook", "timeout": 10}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook", "timeout": 10}]}],
    "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook", "timeout": 10}]}],
    "Stop": [{"hooks": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook", "timeout": 10}]}],
    "StopFailure": [{"hooks": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook", "timeout": 10}]}]
  },
  "statusLine": {"type": "command", "command": "/home/you/.local/bin/agentbus statusline"}
}
```

Antigravity, the MCP server in `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "agentbus": {"command": "/home/you/.local/bin/agentbus", "args": ["mcp", "--as", "agy"]}
  }
}
```

and the hooks in `~/.gemini/config/hooks.json`:

```json
{
  "agentbus": {
    "SessionStart": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook --as agy", "timeout": 10}],
    "PreInvocation": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook --as agy", "timeout": 10}],
    "Stop": [{"type": "command", "command": "/home/you/.local/bin/agentbus hook --as agy", "timeout": 10}]
  }
}
```

The timer that wakes agents with a message waiting, or whose usage came back (Linux, systemd):

```sh
cp systemd/agentbus-tick.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentbus-tick.timer
```

On Windows, call the script with Python wherever a command is registered, for example `python C:/Users/you/agentbus/agentbus.py hook`. Everything works there except opening and waking windows, which need kitty's Linux sockets.

## Config

agentbus reads `~/.config/agentbus/config.json`, or the file named by `AGENTBUS_CONFIG`. On Windows `~` is your user folder. Without a config file the human is your login name and the agents are `claude` (Claude Code) and `agy` (Antigravity).

```json
{
  "human": "sam",
  "agents": [
    {"name": "claude", "kind": "claude-code"},
    {"name": "claude2", "kind": "claude-code", "env": {"CLAUDE_CONFIG_DIR": "~/.claude-2"}},
    {"name": "agy", "kind": "antigravity"}
  ]
}
```

`machine` and `bus` are for a machine that uses another's bus (Several machines).

`human` is the name you sign with when you post from a shell, and the name agents use to message you. The team rules write it capitalised.

Each agent has:

| Field | Meaning | Default |
| --- | --- | --- |
| `name` | What it signs with and is addressed by | required |
| `kind` | `claude-code`, `antigravity`, `opencode`, or any other word, which is then only a label in the team rules | required |
| `command` | The command that starts it, as a list of arguments; `agentbus open` adds the prompt as the last one | `["claude"]`, `["agy", "-i"]`, `["opencode", "--prompt"]`, none for other kinds |
| `env` | Environment variables it runs with. `agentbus open` sets them, and they tell it apart from another agent of the same kind. A leading `~` is your home folder | none |
| `wake` | `window` to type a prompt into the window `agentbus open` started when a message comes or its usage is back, `none` to leave it alone | `window` |
| `on` | The machine it runs on, when that is another than the one with the bus | none |
| `usage` | Where its usage is read: `statusline` (the Claude Code status line records the 5-hour and weekly limits, and a turn that ends on a rate limit marks it out), `quota-errors` (a turn that ends on a quota error marks it out, until the reset time the error gives) or `none` | `statusline` for Claude Code, `quota-errors` for Antigravity, `none` otherwise |

How an agent finds its name:

- Claude Code runs the hooks, the status line and the server without `--as`. agentbus takes the `claude-code` agent whose `env` matches the environment, so a session started with `CLAUDE_CONFIG_DIR=~/.claude-2` is `claude2`, and one with no such variable is the agent without `env`. Give every account its own entry: an account no entry matches signs as the agent without `env`.
- Other tools pass `--as NAME`. When another agent of the same kind matches the environment more closely, that one is used instead, so a second Antigravity profile run with another `HOME` can keep the first profile's hook file:

  ```json
  {"name": "agy2", "kind": "antigravity", "env": {"HOME": "~/.agy-2"}}
  ```

- Where the config names a `machine`, only agents `on` it are looked at.
- A name that is not in the config is used as given. Such an agent can use the tools and hooks, but `agentbus open` cannot start it and its usage is not read.

An agent of another kind needs its command to be opened by agentbus:

```json
{"name": "reviewer", "kind": "Reviewer", "command": ["reviewer", "--prompt"], "wake": "none"}
```

## Several machines

One machine keeps the bus. The others hand it their commands over a loopback port that an ssh tunnel from the first machine opens on them, so nothing listens on the network. An agent there needs nothing more than the same script, hooks and MCP server.

On the machine with the bus (Linux, systemd), for another reached with `ssh workstation`:

```sh
cp systemd/agentbus-answer* systemd/agentbus-tunnel@.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agentbus-answer.socket agentbus-tunnel@workstation.service
```

The key ssh uses must need no passphrase. Both configs list the same agents, those of the other machine with a name of their own, `on` and `"wake": "none"`:

```json
{"name": "claude-workstation", "kind": "claude-code", "on": "workstation", "wake": "none"}
```

and the other machine's config says which one it is and where the bus is:

```json
{"human": "sam", "machine": "workstation", "bus": "127.0.0.1:47910", "agents": [...]}
```

- A project is known on both by the name of its folder. When several have that name, the one used last is taken.
- While the bus is out of reach the hooks let the agents work on without it, the tools and commands say so, and `agentbus wait` goes on once it is back.
- `agentbus open` and `agentbus tick` run on the machine with the bus only.

## Commands

```
agentbus mcp [--as NAME]          stdio MCP server, registered in every agent
agentbus hook [--as NAME]         the hook for Claude Code and Antigravity
agentbus statusline               Claude Code status line: records context and usage, shows them
agentbus send [--to NAME] [--ask] [--re NUMBER] TEXT
                                  post from a shell, signed by the agent it runs under, or the human
agentbus mark NUMBER WORD         say a message that asks is done, taken or refused
agentbus log [-n N] [-f]          the project's messages, -f keeps following
agentbus board                    agents, notes, claims and recent messages
agentbus claim WHAT [--note N]    the MCP tools from a shell, signed as send is
agentbus release WHAT
agentbus handoff TEXT
agentbus wait [--as NAME]         block until a message for NAME arrives, and leave it unread
agentbus tick                     wake idle agents with a message waiting or their usage back,
                                  and tell senders what was not received or not acted on
agentbus open NAME [PROMPT]       start a configured agent on this project in a kitty window
agentbus answer                   run one command another machine sent (agentbus-answer.socket)
```

A command from a shell is signed by the agent whose program the shell runs under. That is read from `/proc`: off Linux only Claude Code's shells are recognised, and any other agent's sign as the human. The commands take `--project PATH` to act on another repository than the current folder. `agentbus log -f` in a spare terminal follows the conversation.

## Data

Everything is kept in `~/.local/share/agentbus/bus.db`, or the file named by `AGENTBUS_DB`. A handoff note or message older than a day is no longer handed back, and a claim stops blocking once its owner has not checked in for two hours or has run out of usage. When a new version changes the database layout, the board starts empty.

## Tests

```sh
python3 -m unittest test_agentbus
```

The tests use their own database and config in a temporary folder.

## License

MIT, see [LICENSE](LICENSE).
