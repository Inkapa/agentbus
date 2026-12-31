"""Checks for agentbus.py: python3 -m unittest test_agentbus (from this folder)."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRATCH = tempfile.mkdtemp()
SECOND_ACCOUNT = str(Path(SCRATCH) / ".claude-2")
SECOND_HOME = str(Path(SCRATCH) / ".agy-2")
CONFIG = {"human": "Sam", "agents": [
    {"name": "claude", "kind": "claude-code"},
    {"name": "claude2", "kind": "claude-code", "env": {"CLAUDE_CONFIG_DIR": SECOND_ACCOUNT}},
    {"name": "agy", "kind": "antigravity"},
    {"name": "agy2", "kind": "antigravity", "env": {"HOME": SECOND_HOME}},
    {"name": "helper", "kind": "Helper", "command": ["helper", "--prompt"], "wake": "none"}]}
(Path(SCRATCH) / "config.json").write_text(json.dumps(CONFIG))
os.environ["AGENTBUS_DB"] = str(Path(SCRATCH) / "bus.db")
os.environ["AGENTBUS_CONFIG"] = str(Path(SCRATCH) / "config.json")
import agentbus  # noqa: E402  (reads AGENTBUS_DB and AGENTBUS_CONFIG on import)
agentbus.ENTER_PAUSE = 0

SCRIPT = Path(__file__).with_name("agentbus.py")
# The script names its agent from CLAUDE_CONFIG_DIR, so a run from a second account's shell
# would sign as it.
INHERITED = {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"}


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


def repository(name):
    folder = Path(tempfile.mkdtemp(dir=SCRATCH)) / name
    (folder / ".git").mkdir(parents=True)
    return str(folder.resolve())


class FakeKitty:
    """Stands in for kitty: records each remote command and answers as a live window would."""

    def __init__(self):
        self.calls = []

    def __call__(self, address, *args):
        self.calls.append((address, args))
        return True

    def prompts(self):
        return sum(args[0] == "send-text" for _, args in self.calls)

    def __enter__(self):
        self.patch = mock.patch.object(agentbus, "kitty", self)
        self.patch.start()
        return self

    def __exit__(self, *exception):
        self.patch.stop()


class ConfigTest(unittest.TestCase):
    def write(self, config):
        path = Path(SCRATCH) / "other-config.json"
        path.write_text(json.dumps(config))
        return path

    def test_the_config_names_the_human_and_the_agents(self):
        self.assertEqual(agentbus.HUMAN, "sam")
        self.assertEqual(list(agentbus.AGENTS), ["claude", "claude2", "agy", "agy2", "helper"])
        self.assertEqual(agentbus.AGENTS["agy"]["command"], ["agy", "-i"])
        self.assertEqual(agentbus.AGENTS["helper"]["usage"], "none")
        self.assertIn("Sam's instructions come first", agentbus.TEAM)
        self.assertIn("claude and claude2 are Claude Code, agy and agy2 are Antigravity, "
                      "helper is Helper.", agentbus.TEAM)
        self.assertIn("to sam, or to all", agentbus.TOOLS[0]["description"])

    def test_defaults_without_a_config(self):
        human, agents, *_ = agentbus.load_config(Path(SCRATCH) / "missing.json")
        self.assertTrue(human)
        self.assertEqual({name: agent["kind"] for name, agent in agents.items()},
                         {"claude": "claude-code", "agy": "antigravity"})

    def test_opencode_kind_defaults(self):
        _, agents, *_ = agentbus.load_config(self.write({"human": "sam", "agents": [
            {"name": "opencode", "kind": "opencode"}]}))
        self.assertEqual(agents["opencode"]["command"], ["opencode", "--prompt"])
        self.assertEqual(agents["opencode"]["usage"], "none")
        self.assertEqual(agents["opencode"]["label"], "OpenCode")

    def test_home_in_paths(self):
        human, agents, *_ = agentbus.load_config(self.write({"human": "sam", "agents": [
            {"name": "claude2", "kind": "claude-code", "env": {"CLAUDE_CONFIG_DIR": "~/.claude-2"}}]}))
        self.assertEqual(agents["claude2"]["env"]["CLAUDE_CONFIG_DIR"],
                         str(agentbus.HOME) + "/.claude-2")

    def test_a_config_that_cannot_work_says_why(self):
        for config, reason in (({"agents": [{"name": "x"}]}, "kind"),
                               ({"agents": [{"name": "x", "kind": "y", "wake": "ring"}]}, "wake"),
                               ({"agents": [{"name": "x", "kind": "y", "command": "x -p"}]}, "list"),
                               ({"human": "x", "agents": [{"name": "x", "kind": "y"}]}, "taken")):
            with self.assertRaises(SystemExit) as stop:
                agentbus.load_config(self.write(config))
            self.assertIn(reason, str(stop.exception))
        (Path(SCRATCH) / "broken.json").write_text("{")
        with self.assertRaises(SystemExit):
            agentbus.load_config(Path(SCRATCH) / "broken.json")


class AgentBusTest(unittest.TestCase):
    def setUp(self):
        self.db = agentbus.connect()
        for (table,) in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            self.db.execute(f"DELETE FROM {table}")  # tick and the accounts reach past one project
        self.project = repository("webapp")

    def tearDown(self):
        self.db.close()

    def run_script(self, *args, stdin="", env=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, text=True,
                              capture_output=True, cwd=self.project, check=True,
                              env={**INHERITED, **(env or {})}).stdout

    def hook(self, payload, *args, env=None):
        out = self.run_script("hook", *args, stdin=json.dumps({"cwd": self.project, **payload}), env=env)
        return json.loads(out) if out.strip() else None

    def test_worktree_shares_its_repository(self):
        worktree = Path(SCRATCH) / "webapp-agy"
        (worktree / "src").mkdir(parents=True)
        (worktree / ".git").write_text(f"gitdir: {self.project}/.git/worktrees/webapp-agy\n")
        self.assertEqual(agentbus.project_of(worktree / "src"), self.project)
        self.assertEqual(agentbus.project_of(Path(self.project) / "docs"), self.project)

    def test_names(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": SECOND_ACCOUNT + os.sep}):
            self.assertEqual(agentbus.agent_name(), "claude2")
            self.assertEqual(agentbus.agent_name("agy"), "agy")
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(agentbus.agent_name(), "claude")
            self.assertEqual(agentbus.agent_name("claude2"), "claude2")  # --as wins outside its env
        with mock.patch.dict(os.environ, {"HOME": SECOND_HOME}):
            self.assertEqual(agentbus.agent_name("agy"), "agy2")  # shares agy's hook file
        self.assertEqual(agentbus.agent_name("Reviewer"), "reviewer")  # not configured: as given

    def open_with(self, name, environment=None):
        """open_window for name with the start stubbed and the window answering once started,
        outside systemd unless environment says otherwise. Returns its answer and the stub."""
        with mock.patch.object(agentbus.subprocess, "Popen") as popen, \
                mock.patch.object(agentbus, "kitty", lambda address, *args: popen.called), \
                mock.patch.object(agentbus.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(agentbus.time, "sleep"), \
                mock.patch.dict(os.environ, environment or {}):
            if not environment:
                os.environ.pop("INVOCATION_ID", None)
            return agentbus.open_window(self.db, self.project, name, "go"), popen

    def test_open_starts_the_configured_command(self):
        answer, popen = self.open_with("claude2")
        self.assertIn("Opened", answer)
        command, environment = popen.call_args[0][0], popen.call_args[1]["env"]
        self.assertEqual(command[0], "kitty")
        self.assertEqual(command[-2:], ["claude", "go"])
        self.assertEqual(environment["CLAUDE_CONFIG_DIR"], SECOND_ACCOUNT)
        _, popen = self.open_with("agy")
        self.assertEqual(popen.call_args[0][0][-3:], ["agy", "-i", "go"])
        self.assertNotIn("CLAUDE_CONFIG_DIR", popen.call_args[1]["env"])
        refused = agentbus.open_window(self.db, self.project, "reviewer", "go")
        self.assertIn("claude, claude2, agy, agy2 or helper, not reviewer", refused)

    def test_a_window_opened_from_a_systemd_unit_outlives_it(self):
        _, popen = self.open_with("claude2", {"INVOCATION_ID": "1"})
        self.assertEqual(popen.call_args[0][0][:5],
                         ["systemd-run", "--user", "--scope", "--quiet", "kitty"])

    def test_a_program_that_is_not_there_opens_no_window(self):
        with mock.patch.object(agentbus.subprocess, "Popen") as popen, \
                mock.patch.object(agentbus, "kitty", lambda address, *args: popen.called), \
                mock.patch.object(agentbus.shutil, "which", return_value=None):
            answer = agentbus.open_window(self.db, self.project, "agy", "go")
        self.assertIn("agy is not installed", answer)
        popen.assert_not_called()

    def test_a_window_that_never_answers_is_not_called_open(self):
        with mock.patch.object(agentbus.subprocess, "Popen"), \
                mock.patch.object(agentbus.shutil, "which", return_value="/usr/bin/agy"), \
                mock.patch.object(agentbus, "kitty", lambda address, *args: False), \
                mock.patch.object(agentbus.time, "sleep"):
            answer = agentbus.open_window(self.db, self.project, "agy", "go")
        self.assertIn("was not open after", answer)

    def test_delivery(self):
        agentbus.send(self.db, self.project, "claude", "agy", "take the shaders")
        agentbus.send(self.db, self.project, "sam", "all", "lunch")
        self.assertEqual([row[3] for row in agentbus.take_unread(self.db, self.project, "agy")],
                         ["take the shaders", "lunch"])
        self.assertEqual(agentbus.take_unread(self.db, self.project, "agy"), [])
        self.assertEqual([row[3] for row in agentbus.take_unread(self.db, self.project, "claude")],
                         ["lunch"])  # never its own message
        self.assertEqual(agentbus.take_unread(self.db, repository("website"), "agy"), [])

    def test_stop_waits_for_a_direct_message(self):
        agentbus.send(self.db, self.project, "claude", "all", "merged")
        self.assertEqual(agentbus.take_unread(self.db, self.project, "agy", needs_direct=True), [])
        agentbus.send(self.db, self.project, "claude", "agy", "review it")
        self.assertEqual(len(agentbus.take_unread(self.db, self.project, "agy", needs_direct=True)), 2)

    def test_an_idle_agent_is_woken_by_a_direct_message(self):
        with FakeKitty() as typed:
            self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "agy")
            agentbus.send(self.db, self.project, "sam", "all", "lunch")
            self.assertEqual(typed.calls, [])  # only a message to the agent itself wakes it
            self.assertIn("typed into its window", agentbus.send(self.db, self.project, "claude2", "agy", "take J"))
            address = agentbus.window_address(self.project, "agy")
            self.assertEqual(typed.calls, [(address, ("send-text", agentbus.WAKE)),
                                           (address, ("send-key", "enter"))])
            agentbus.send(self.db, self.project, "claude2", "agy", "and K")
            self.assertEqual(typed.prompts(), 1)  # it is still starting on the first

    def test_an_agent_that_is_not_woken_is_not_typed_into(self):
        with FakeKitty() as typed:
            self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "helper")
            self.assertIn("no window", agentbus.send(self.db, self.project, "claude", "helper", "take L"))
            self.assertEqual(typed.calls, [])

    def test_clear_returns_to_a_wakeable_prompt(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "SessionStart", "source": "clear"})
            result = agentbus.send(self.db, self.project, "agy", "claude", "review the change")
            self.assertIn("typed into its window", result)
            self.assertEqual(len(typed.calls), 2)
            self.hook({"hook_event_name": "UserPromptSubmit"})
            agentbus.send(self.db, self.project, "agy", "claude", "one more file")
            self.assertEqual(len(typed.calls), 2)

    def test_compaction_keeps_the_turn_active(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "SessionStart", "source": "compact"})
            agentbus.send(self.db, self.project, "agy", "claude", "review it")
            self.assertEqual(typed.calls, [])

    def test_a_compaction_leaves_an_idle_session_wakeable(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "Stop"})
            self.hook({"hook_event_name": "SessionStart", "source": "compact"})
            self.assertIn("typed into its window", agentbus.send(self.db, self.project, "agy", "claude", "review it"))
            self.assertEqual(typed.prompts(), 1)

    def test_a_subagent_does_not_keep_its_stopped_session_from_being_woken(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "Stop"})
            self.hook({"hook_event_name": "PostToolUse", "agent_id": "a1"})
            self.assertIn("typed into its window", agentbus.send(self.db, self.project, "agy", "claude", "review it"))
            self.assertEqual(typed.prompts(), 1)

    def test_a_turn_that_ends_on_an_error_can_be_woken(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "StopFailure", "error": "server_error"})
            self.hook({"hookEventName": "Stop", "terminationReason": "ERROR", "error": "lost"}, "--as", "agy")
            agentbus.send(self.db, self.project, "sam", "claude", "review it")
            agentbus.send(self.db, self.project, "sam", "agy", "and this")
            self.assertEqual(typed.prompts(), 2)

    def test_a_wake_nobody_answered_is_typed_again(self):
        def later(seconds):
            self.db.execute("UPDATE messages SET at = at - ?", (seconds,))
            self.db.execute("UPDATE woken SET at = at - ?", (seconds,))

        with FakeKitty() as typed:
            self.hook({"hook_event_name": "Stop"})
            agentbus.send(self.db, self.project, "agy", "claude", "review it")
            agentbus.tick(self.db)
            self.assertEqual(typed.prompts(), 1)  # a moment ago
            later(agentbus.WAKE_AGAIN)
            self.assertIn("woke claude", agentbus.tick(self.db)[0])
            later(agentbus.WAKE_AGAIN)
            self.assertEqual(agentbus.tick(self.db), [])  # the gap has doubled
            later(agentbus.WAKE_AGAIN)
            agentbus.tick(self.db)
            self.assertEqual(typed.prompts(), 3)
            self.hook({"hook_event_name": "UserPromptSubmit"})  # it got through, and hands it the message
            self.hook({"hook_event_name": "Stop", "stop_hook_active": True})
            later(agentbus.WAKE_AGAIN_MOST)
            self.assertEqual(agentbus.tick(self.db), [])
            self.assertEqual(typed.prompts(), 3)

    def test_a_message_sent_during_a_restarted_turn_wakes_the_agent_after_it(self):
        with FakeKitty() as typed:
            agentbus.send(self.db, self.project, "agy", "claude", "review it")
            self.hook({"hook_event_name": "Stop", "stop_hook_active": True})
            self.db.execute("UPDATE messages SET at = at - ?", (agentbus.WAKE_AGAIN,))
            agentbus.tick(self.db)
            self.assertEqual(typed.prompts(), 1)

    def number_of(self, text):
        return self.db.execute("SELECT id FROM messages WHERE project = ? AND body = ?",
                               (self.project, text)).fetchone()[0]

    def notices(self, name):
        return [row[3] for row in agentbus.take_unread(self.db, self.project, name) if row[1] == "agentbus"]

    def test_a_message_that_is_not_received_is_reported_to_its_sender_once_with_the_reason(self):
        self.hook({"hook_event_name": "Stop"})
        agentbus.check_in(self.db, self.project, "agy2")
        with FakeKitty() as typed:
            agentbus.send(self.db, self.project, "agy", "claude", "review it")
            agentbus.send(self.db, self.project, "agy", "agy2", "and this")
            agentbus.tick(self.db)
            self.assertEqual(self.notices("agy"), [])
            self.db.execute("UPDATE messages SET at = at - ?", (agentbus.TELL_AFTER,))
            agentbus.tick(self.db)
            reasons = self.notices("agy")
            self.assertEqual(len(reasons), 2)
            self.assertIn(f"#{self.number_of('review it')}", reasons[0])
            self.assertIn("did not react to 1 prompt,", reasons[0])
            self.assertIn("middle of a turn", reasons[1])
            agentbus.tick(self.db)
            self.assertEqual(self.notices("agy"), [])
            self.assertGreaterEqual(typed.prompts(), 1)
        agentbus.mark_out(self.db, self.project, "agy2")
        self.assertIn("out of usage until", agentbus.why_unread(self.db, self.project, "agy2"))
        with mock.patch.object(agentbus, "kitty", return_value=False):
            self.assertIn("no window", agentbus.why_unread(self.db, self.project, "claude"))

    def test_an_ask_left_alone_is_shown_once_more_and_then_reported(self):
        def later():
            self.db.execute("UPDATE messages SET at = at - ?", (agentbus.ACT_AFTER,))
            self.db.execute("UPDATE receipts SET shown = shown - ? WHERE shown > 0", (agentbus.ACT_AFTER,))

        prompt = {"hook_event_name": "UserPromptSubmit"}
        with FakeKitty() as typed:
            agentbus.send(self.db, self.project, "agy", "claude", "review it", ask=True)
            agentbus.send(self.db, self.project, "agy", "claude", "the build is green")
            shown = self.hook(prompt)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("agy to you (asks): review it", shown)
            self.assertIn("agy to you: the build is green", shown)
            later()
            agentbus.tick(self.db)
            self.assertEqual(typed.prompts(), 0)  # it is still at work, on this for all we know
            self.hook({"hook_event_name": "Stop", "stop_hook_active": True})
            agentbus.tick(self.db)
            self.assertEqual(typed.prompts(), 1)
            shown = self.hook(prompt)["hookSpecificOutput"]["additionalContext"]
            self.assertIn(f"#{self.number_of('review it')} agy to you (asks)", shown)  # its own number
            self.assertNotIn("build is green", shown)
            self.assertNotIn("Messages for", str(self.hook(prompt)))
            self.hook({"hook_event_name": "Stop", "stop_hook_active": True})
            self.assertEqual(self.notices("agy"), [])
            later()
            agentbus.tick(self.db)
            self.assertIn("has not acted on it", self.notices("agy")[0])
            later()
            agentbus.tick(self.db)
            self.assertEqual(self.notices("agy"), [])

    def test_a_mark_or_an_answer_closes_an_ask(self):
        for text in ("one", "two"):
            agentbus.send(self.db, self.project, "agy", "claude", text, ask=True)
        one, two = self.number_of("one"), self.number_of("two")
        self.assertIn("not received", agentbus.board(self.db, self.project))
        agentbus.take_unread(self.db, self.project, "claude")
        self.assertEqual(agentbus.board(self.db, self.project).count("not acted on): "), 4)
        call = lambda name, tool, **args: agentbus.call_tool(self.db, self.project, name, tool, args)
        self.assertIn("marked taken", call("claude", "mark", number=one, word="taken")[0])
        self.assertTrue(call("claude", "mark", number=two, word="maybe")[1])
        self.assertIn("not a message to codex", call("codex", "mark", number=two, word="done")[0])
        self.assertIn("Not sent", call("codex", "send", text="here", re=two)[0])
        call("claude", "send", text="here", re=two)
        board = agentbus.board(self.db, self.project)
        self.assertNotIn("Asks", board)
        self.assertIn("(taken ", board)
        self.assertIn("(answered ", board)
        self.assertEqual(agentbus.take_unread(self.db, self.project, "agy")[-1][3], "here")  # to who asked

    def test_messages_through_an_older_copy_are_followed_too(self):
        agentbus.join(self.db, self.project, "claude")
        for text in ("read", "unread"):  # such a copy knows of messages and cursors only
            self.db.execute("INSERT INTO messages (project, sender, recipient, body, at) VALUES (?, 'agy',"
                            " 'claude', ?, ?)", (self.project, text, time.time() - 120))
        self.db.execute("UPDATE members SET last_id = ? WHERE project = ? AND name = 'claude'",
                        (self.number_of("read"), self.project))
        agentbus.tick(self.db)
        self.assertIn("received", agentbus.outcome(self.db, self.number_of("read")))
        self.assertIn("not received", agentbus.outcome(self.db, self.number_of("unread")))
        self.db.execute("UPDATE messages SET at = at - ?", (agentbus.TELL_AFTER,))
        agentbus.tick(self.db)
        self.assertEqual(len(self.notices("agy")), 1)

    def test_a_newcomer_gets_what_was_sent_to_it_before_it_came(self):
        for recipient, text in (("all", "long ago"), ("claude3", "take M")):
            agentbus.send(self.db, self.project, "claude", recipient, text)
        self.db.execute("UPDATE messages SET at = at - ?", (2 * agentbus.NEWCOMER_BACKLOG,))
        rows = agentbus.take_unread(self.db, self.project, "claude3")
        self.assertEqual([row[3] for row in rows], ["take M"])

    def test_what_is_unread_shows_on_the_board_and_to_the_sender(self):
        self.hook({"hook_event_name": "Stop"})
        with mock.patch.object(agentbus, "kitty", return_value=False):
            self.assertIn("no window to wake", agentbus.send(self.db, self.project, "agy", "claude", "review it"))
        self.db.execute("UPDATE messages SET at = at - 1200")
        self.assertIn("1 unread, the oldest sent 20 min ago", agentbus.board(self.db, self.project))
        agentbus.take_unread(self.db, self.project, "claude")
        self.assertNotIn("unread", agentbus.board(self.db, self.project))

    def test_a_note_longer_than_a_session_gets_back_says_so(self):
        self.assertEqual(agentbus.write_note(self.db, self.project, "claude", "step 2"), "Note saved.")
        self.assertIn("shorten", agentbus.write_note(self.db, self.project, "claude",
                                                     "x" * (agentbus.NOTE_LENGTH + 1)))

    def test_a_working_agent_is_not_typed_into(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "Stop"})
            self.hook({"hook_event_name": "UserPromptSubmit"})
            self.assertIn("middle of a turn", agentbus.send(self.db, self.project, "agy", "claude", "done"))
            self.db.execute("UPDATE messages SET at = at - 3600")
            agentbus.tick(self.db)
            self.assertEqual(typed.calls, [])

    def test_a_message_found_at_stop_restarts_without_typing(self):
        agentbus.send(self.db, self.project, "claude", "agy", "review it")
        out = self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "agy")
        self.assertEqual(out["decision"], "continue")
        self.assertIsNone(self.db.execute("SELECT 1 FROM idle WHERE name = 'agy'").fetchone())

    def test_a_window_nothing_can_wake_is_told_to_wait(self):
        stop = {"hook_event_name": "Stop"}
        self.assertIsNone(self.hook(stop))  # alone on the project: nobody to wait for
        agentbus.check_in(self.db, self.project, "sam")
        self.assertIsNone(self.hook(stop))  # the human is not an agent at work
        agentbus.check_in(self.db, self.project, "agy")
        out = self.hook(stop)
        self.assertEqual((out["decision"], out["reason"]), ("block", agentbus.WAIT_FIRST))
        self.assertIsNone(self.hook({**stop, "stop_hook_active": True}))  # told once per stop
        self.db.execute("INSERT INTO waiting (project, name, at) VALUES (?, 'claude', ?)",
                        (self.project, time.time()))
        self.assertIsNone(self.hook(stop))  # its wait restarts it
        self.db.execute("UPDATE waiting SET at = ?", (time.time() - agentbus.WAIT_BEAT - 1,))
        self.assertEqual(self.hook(stop)["decision"], "block")  # that wait has ended
        self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "agy")
        self.assertIsNone(self.hook(stop))  # the other agent is idle too

    def test_a_wait_beats_until_a_message_ends_it(self):
        wait = subprocess.Popen([sys.executable, str(SCRIPT), "wait", "--as", "claude2"],
                                cwd=self.project, env=INHERITED, stdout=subprocess.PIPE, text=True)
        try:
            for _ in range(50):
                if self.db.execute("SELECT 1 FROM waiting WHERE name = 'claude2'").fetchone():
                    break
                time.sleep(0.1)
            self.assertTrue(agentbus.reachable(self.db, self.project, "claude2"))
            agentbus.send(self.db, self.project, "agy", "claude2", "AA done")
            self.assertIn("1 unread", wait.communicate(timeout=10)[0])
        finally:
            wait.kill()
            wait.stdout.close()
        self.assertIsNone(self.db.execute("SELECT 1 FROM waiting").fetchone())
        # Nobody has to open what a background task printed, so the message is still to be read.
        self.assertIn("AA done", agentbus.call_tool(self.db, self.project, "claude2", "inbox", {})[0])

    def test_an_agent_whose_usage_came_back_is_woken(self):
        with FakeKitty() as typed:
            agentbus.check_in(self.db, self.project, "agy")
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy'", (time.time() + 600,))
            self.assertEqual(agentbus.tick(self.db), [])  # still out
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy'", (time.time() - 1,))
            self.assertEqual(agentbus.tick(self.db), ["woke agy on webapp"])
            address = agentbus.window_address(self.project, "agy")
            self.assertEqual(typed.calls, [(address, ("send-text", agentbus.BACK)),
                                           (address, ("send-key", "enter"))])
            self.assertEqual(agentbus.tick(self.db), [])  # once

    def test_an_agent_that_stopped_at_its_limit_is_woken_at_the_reset(self):
        with FakeKitty() as typed:
            agentbus.check_in(self.db, self.project, "claude2")
            agentbus.record_status(self.db, self.project, "claude2", 30, 100, "week", time.time() + 600)
            self.assertEqual(agentbus.tick(self.db), [])  # not reset yet
            self.db.execute("UPDATE accounts SET resets = ? WHERE name = 'claude2'", (time.time() - 1,))
            self.assertEqual(agentbus.tick(self.db), ["woke claude2 on webapp"])
            self.assertEqual(len(typed.calls), 2)
            self.assertEqual(agentbus.tick(self.db), [])  # once

    def test_an_agent_whose_window_is_gone_gets_a_new_one_when_work_waits(self):
        opened = []
        def window(address, *args):  # no window until one is opened
            return bool(opened) and args == ("ls",)
        with mock.patch.object(agentbus, "kitty", window), \
                mock.patch.object(agentbus.time, "sleep"), \
                mock.patch.object(agentbus.subprocess, "Popen", side_effect=lambda command, **options: opened.append(command)) as popen:
            agentbus.check_in(self.db, self.project, "agy")
            # Earlier tests left agy messages on their projects.
            self.db.execute("DELETE FROM members WHERE name = 'agy' AND project != ?", (self.project,))
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy'", (time.time() - 1,))
            self.assertEqual(agentbus.tick(self.db), [])  # nothing waits for it
            popen.assert_not_called()
            agentbus.write_note(self.db, self.project, "agy", "parser, branch agy/parser")
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy'", (time.time() - 1,))
            self.assertEqual(agentbus.tick(self.db), ["woke agy on webapp"])
            self.assertEqual(popen.call_args[0][0][-1], agentbus.BACK)

    def test_a_window_that_will_not_open_is_reported(self):
        with mock.patch.object(agentbus, "kitty", lambda address, *args: False), \
                mock.patch.object(agentbus.time, "sleep"), \
                mock.patch.object(agentbus.subprocess, "Popen"):
            agentbus.check_in(self.db, self.project, "agy2")
            agentbus.write_note(self.db, self.project, "agy2", "docs pass")
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy2'", (time.time() - 1,))
            self.assertEqual(agentbus.tick(self.db),
                             ["could not wake agy2 on webapp: its window would not open"])
            notice = agentbus.take_unread(self.db, self.project, "claude")[-1]
            self.assertIn("agy2's usage is back but its window would not open", notice[3])

    def test_claims(self):
        self.assertTrue(agentbus.claim(self.db, self.project, "claude2", "src/server/")[0])
        granted, text = agentbus.claim(self.db, self.project, "agy", "src/server/routes.py")
        self.assertFalse(granted)
        self.assertIn("claude2", text)
        self.assertTrue(agentbus.claim(self.db, self.project, "agy", "src/serve")[0])
        self.db.execute("UPDATE members SET at = ? WHERE name = 'claude2'",
                        (time.time() - agentbus.STALE - 1,))
        self.assertTrue(agentbus.claim(self.db, self.project, "agy", "src/server/routes.py")[0])
        agentbus.release(self.db, self.project, "agy", "all")
        self.assertEqual([c[1] for c in agentbus.claims(self.db, self.project)], ["claude2"])

    def test_running_out_hands_the_work_over(self):
        agentbus.write_note(self.db, self.project, "claude2", "speed pass, branch claude2/cache")
        agentbus.claim(self.db, self.project, "claude2", "src/cache")
        agentbus.record_status(self.db, self.project, "claude2", 40, 97, "5h", time.time() + 1800)
        self.hook({"hook_event_name": "StopFailure", "error": "rate_limit"},
                  env={"CLAUDE_CONFIG_DIR": SECOND_ACCOUNT})
        notice = agentbus.take_unread(self.db, self.project, "agy")[-1]
        self.assertEqual(notice[1], "agentbus")
        self.assertIn("claude2/cache", notice[3])
        self.assertTrue(agentbus.claim(self.db, self.project, "agy", "src/cache/lru.py")[0])
        self.assertIn("out of usage", agentbus.send(self.db, self.project, "agy", "claude2", "?"))
        agentbus.check_in(self.db, self.project, "claude2")  # it works again
        self.assertIsNone(agentbus.away_until(self.db, "claude2"))

    def test_usage_is_read_only_where_the_config_says(self):
        self.hook({"hook_event_name": "StopFailure", "error": "rate_limit"}, "--as", "helper")
        self.assertIsNone(agentbus.away_until(self.db, "helper"))

    def test_antigravity_quota_error(self):
        self.hook({"hookEventName": "Stop", "terminationReason": "ERROR",
                   "error": "429 RESOURCE_EXHAUSTED: quota exceeded"}, "--as", "agy")
        self.assertIsNotNone(agentbus.away_until(self.db, "agy"))

    def test_antigravity_says_when_its_quota_comes_back(self):
        self.db.execute("UPDATE accounts SET out_until = 0 WHERE name = 'agy'")  # accounts outlive a test
        self.hook({"hookEventName": "Stop", "terminationReason": "ERROR",
                   "error": "Individual quota reached. Resets in 124h13m16s."}, "--as", "agy")
        back = agentbus.away_until(self.db, "agy") - time.time()
        self.assertAlmostEqual(back, 124 * 3600 + 13 * 60 + 16, delta=60)

    def test_an_agent_out_of_usage_is_not_typed_into(self):
        with FakeKitty() as typed:
            self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "agy")
            self.db.execute("UPDATE accounts SET out_until = ? WHERE name = 'agy'", (time.time() + 600,))
            self.assertIn("out of usage", agentbus.send(self.db, self.project, "claude2", "agy", "take AF"))
            self.assertEqual(typed.calls, [])

    def test_a_codex_on_another_machine_is_not_read_from_the_records_here(self):
        agent, _, write = self.codex()
        write("You've hit your usage limit. Try again at 11:59 PM.")
        with agent, mock.patch.dict(agentbus.AGENTS["codex"], {"on": "desktop"}):
            self.assertEqual(agentbus.mark_codex_out(self.db), [])

    def codex(self):
        """A Codex agent for as long as it is entered, and what writes that its turn ended at its limit."""
        home = Path(tempfile.mkdtemp(dir=SCRATCH))
        record = home / "sessions/2026/12/27/rollout-1.jsonl"
        record.parent.mkdir(parents=True)

        def write(message):
            session = {"cwd": self.project, "thread_source": "user"}
            events = [{"type": "task_started"}, {"type": "task_complete", "completed_at": time.time(), "error": {
                "codex_error_info": "usage_limit_exceeded", "message": message}}]
            record.write_text("".join(json.dumps({"payload": each}) + "\n" for each in [session, *events]))

        agent = {"name": "codex", "kind": "codex", "label": "codex", "on": None, "command": ["codex"],
                 "env": {"CODEX_HOME": str(home)}, "wake": "window", "usage": "none"}
        return mock.patch.dict(agentbus.AGENTS, {"codex": agent}), record, write

    def test_codex_at_its_limit_is_out_and_woken_when_it_is_back(self):
        agent, record, write = self.codex()
        home, now = record.parents[4], time.time()
        with agent, FakeKitty() as typed:
            back = time.localtime(now + 26 * 3600)
            write(time.strftime("or try again at %b ", back) + f"{back.tm_mday}th" + time.strftime(", %Y %I:%M %p.", back))
            self.assertIn("codex on", agentbus.tick(self.db)[0])
            self.assertAlmostEqual(agentbus.away_until(self.db, "codex"), now + 26 * 3600, delta=61)
            self.assertIn("codex ran out", agentbus.take_unread(self.db, self.project, "claude")[0][3])
            self.assertEqual(agentbus.tick(self.db), [])  # told once
            self.assertEqual(typed.calls, [])
            self.db.execute("UPDATE accounts SET out_until = 1 WHERE name = 'codex'")
            record.write_text(record.read_text() + json.dumps({"payload": {"type": "task_started"}}) + "\n")
            self.assertIn("woke codex", agentbus.tick(self.db)[0])
            self.assertEqual([args for _, args in typed.calls][0], ("send-key", "escape"))
            self.assertIsNone(agentbus.codex_limit(home))  # at work again
            write("try again at 5:30 AM.")
            self.assertEqual(time.localtime(agentbus.codex_limit(home)[1])[3:5], (5, 31))  # 5:30 is over

    def test_codex_woken_but_still_at_its_limit_is_prompted_again(self):
        agent, record, write = self.codex()
        passed = time.localtime(time.time() - 7200)
        past = time.strftime("try again at %b ", passed) + f"{passed.tm_mday}th" + time.strftime(", %Y %I:%M %p.", passed)
        with agent, FakeKitty() as typed:
            write(past)
            self.assertEqual(agentbus.tick(self.db), [])  # nobody woke it: a session left at its limit
            agentbus.check_in(self.db, self.project, "codex")
            with agentbus.transaction(self.db):
                agentbus.set_idle(self.db, self.project, "codex", True)
            agentbus.send(self.db, self.project, "claude", "codex", "take AG")
            self.db.execute("UPDATE messages SET at = at - 120 WHERE body = 'take AG'")
            self.db.execute("DELETE FROM woken")
            typed.calls.clear()
            self.db.execute("UPDATE accounts SET out_until = 1 WHERE name = 'codex'")
            for _ in range(1 + agentbus.RETURN_AGAIN):
                self.assertEqual(agentbus.tick(self.db), ["woke codex on webapp"])
                # Its hook runs at the prompt, then the turn ends at the limit, which no hook tells.
                with agentbus.transaction(self.db):
                    agentbus.set_idle(self.db, self.project, "codex", False)
            self.assertEqual([args for _, args in typed.calls],
                             [("send-key", "escape"), ("send-text", agentbus.BACK), ("send-key", "enter")] * 4)
            self.assertIn("4 prompts did not restart it", agentbus.tick(self.db)[0])
            self.assertIn("4 prompts did not restart it", agentbus.take_unread(self.db, self.project, "claude")[-1][3])
            self.assertEqual(agentbus.tick(self.db), [])  # told once

    def test_warnings_come_once(self):
        agentbus.record_status(self.db, self.project, "claude", 75, 92, "5h", 1e10)
        found = agentbus.warnings(self.db, self.project, "claude")
        self.assertEqual(len(found), 2)
        self.assertIn("tell Sam", found[0])
        self.assertEqual(agentbus.warnings(self.db, self.project, "claude"), [])
        agentbus.record_status(self.db, self.project, "claude", 20, 92, "5h", 1e10)  # compacted
        agentbus.record_status(self.db, self.project, "claude", 72, 92, "5h", 1e10)
        self.assertEqual(len(agentbus.warnings(self.db, self.project, "claude")), 1)

    def test_compaction_gives_the_state_back(self):
        agentbus.write_note(self.db, self.project, "claude", "api spec, step 2 of 4")
        agentbus.send(self.db, self.project, "agy", "claude", "page part done")
        agentbus.take_unread(self.db, self.project, "claude")
        agentbus.send(self.db, self.project, "agy", "claude", "and the tests")
        context = self.hook({"hook_event_name": "SessionStart", "source": "compact"})
        text = context["hookSpecificOutput"]["additionalContext"]
        self.assertIn("step 2 of 4", text)
        self.assertEqual(text.count("page part done"), 1)
        self.assertEqual(text.count("and the tests"), 1)

    def test_who_is_at_work_is_said_at_every_prompt(self):
        agentbus.write_note(self.db, self.project, "claude", "claude2 is paused")
        agentbus.join(self.db, self.project, "claude2")
        agentbus.join(self.db, self.project, "agy")
        with agentbus.transaction(self.db):
            agentbus.set_idle(self.db, self.project, "agy", True)
        for event in ({"hook_event_name": "SessionStart", "source": "compact"}, {"hook_event_name": "UserPromptSubmit"}):
            text = self.hook(event)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("At work now: claude2 (seen just now). Not at work: agy (seen just now).", text)

    def test_a_reply_that_calls_an_agent_at_work_stopped_is_sent_back(self):
        agentbus.join(self.db, self.project, "claude2")
        agentbus.join(self.db, self.project, "agy")
        with agentbus.transaction(self.db):
            agentbus.set_idle(self.db, self.project, "agy", True)

        def stop(text):
            return self.hook({"hook_event_name": "Stop", "last_assistant_message": text})

        answer = stop("Pushed. claude2 is still paused, so its fix waits.")
        self.assertEqual(answer["decision"], "block")
        self.assertIn("claude2 (seen just now)", answer["reason"])
        for text in ("agy has stopped.", "claude2 took the tests and agy has stopped.", "claude2 isn't paused.",
                     "I said claude2 was paused, from an old note.",
                     "claude2 had stopped at 19:38 and has work again.",
                     "claude2 is at work. The build stopped."):
            self.assertNotIn("Your reply says", str(stop(text)), text)

    def test_statusline(self):
        status = {"cwd": self.project, "context_window": {"used_percentage": 81.4},
                  "rate_limits": {"five_hour": {"used_percentage": 40, "resets_at": "2030-01-01T06:10:00Z"},
                                  "seven_day": {"used_percentage": 12, "resets_at": 1893480000}}}
        line = self.run_script("statusline", stdin=json.dumps(status))
        self.assertIn("context 81%", line)
        self.assertIn("5h 40%", line)
        self.assertEqual(self.db.execute("SELECT window FROM accounts WHERE name = 'claude'").fetchone()[0], "5h")

    def test_shell_commands(self):
        env = {"CLAUDECODE": "", "CLAUDE_CONFIG_DIR": ""}
        self.assertIn("yours", self.run_script("claim", "docs", "--note", "pass", env=env))
        self.run_script("handoff", "docs pass, half done", env=env)
        board = self.run_script("board", env=env)
        # Run by an agent, the tests' own shell is that agent's.
        self.assertIn(f"docs: {agentbus.agent_above() or 'sam'}", board)
        self.assertIn("half done", board)
        self.assertIn("Released 1", self.run_script("release", "docs", env=env))

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "read from /proc")
    def test_a_shell_under_an_agent_signs_as_it(self):
        for program, home, name in [("helper", None, "helper"), ("agy", None, "agy"), ("agy", SECOND_HOME, "agy2")]:
            shell = Path(tempfile.mkdtemp(dir=SCRATCH)) / program
            shell.symlink_to(shutil.which("sh"))
            environment = {**INHERITED, "CLAUDECODE": "", **({"HOME": home} if home else {})}
            subprocess.run([str(shell), "-c", f'"{sys.executable}" "{SCRIPT}" send --to claude done; true'],
                           cwd=self.project, env=environment, check=True, capture_output=True)
            sender = self.db.execute("SELECT sender FROM messages ORDER BY id DESC").fetchone()[0]
            self.assertEqual(sender, name)

    def test_shell_commands_outside_a_project_say_so(self):
        elsewhere = tempfile.mkdtemp(dir=SCRATCH)
        sent = subprocess.run([sys.executable, str(SCRIPT), "send", "--to", "claude", "done"], text=True,
                              capture_output=True, cwd=elsewhere, env=INHERITED)
        self.assertEqual(sent.returncode, 1)
        self.assertIn("is not a project", sent.stderr)
        self.assertIsNone(self.db.execute("SELECT 1 FROM messages").fetchone())
        self.run_script("send", "--project", self.project, "--to", "claude", "done")

    def test_mcp(self):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "send", "arguments": {"to": "claude", "text": "hi"}}}]
        out = self.run_script("mcp", "--as", "agy", stdin="".join(json.dumps(r) + "\n" for r in requests))
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
        self.assertEqual(replies[0]["result"]["instructions"], agentbus.TEAM)
        self.assertEqual(len(replies[1]["result"]["tools"]), len(agentbus.TOOLS))
        self.assertFalse(replies[2]["result"]["isError"])
        self.assertEqual(agentbus.take_unread(self.db, self.project, "claude")[0][1:3], ("agy", "claude"))

    def test_a_running_server_answers_with_the_script_as_it_is_now(self):
        script = Path(tempfile.mkdtemp(dir=SCRATCH)) / "agentbus.py"
        text = SCRIPT.read_text()
        script.write_text(text)
        server = subprocess.Popen([sys.executable, str(script), "mcp", "--as", "claude"], text=True, cwd=self.project,
                                  env=INHERITED, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        def inbox():
            server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                           "params": {"name": "inbox", "arguments": {}}}) + "\n")
            server.stdin.flush()
            return json.loads(server.stdout.readline())["result"]["content"][0]["text"]

        try:
            self.assertEqual(inbox(), "No unread messages.")
            script.write_text(text.replace("No unread messages.", "Nothing new."))
            self.assertEqual(inbox(), "Nothing new.")
            script.write_text("half an ed(it")
            self.assertEqual(inbox(), "Nothing new.")
        finally:
            server.communicate(timeout=10)

    def elsewhere(self, folder):
        """The environment of a machine whose bus is this one's, and its clone of the project."""
        clone = repository(Path(self.project).name)
        config = {**CONFIG, "machine": "desktop", "bus": f"127.0.0.1:{self.serve_bus()}", "agents": [
            *CONFIG["agents"], {"name": "claude-desktop", "kind": "claude-code", "on": "desktop"},
            {"name": "agy-desktop", "kind": "antigravity", "on": "desktop"}]}
        file = Path(folder) / "elsewhere.json"
        file.write_text(json.dumps(config))
        environment = {**INHERITED, "AGENTBUS_CONFIG": str(file), "AGENTBUS_DB": str(Path(folder) / "none" / "bus.db")}
        environment.pop("CLAUDE_PROJECT_DIR", None)
        return clone, environment

    def serve_bus(self):
        """Stands in for agentbus-answer.socket: a process of agentbus answer for each connection."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def accept():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection:
                    subprocess.Popen([sys.executable, str(SCRIPT), "answer"], stdin=connection, stdout=connection, env=INHERITED)

        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    @unittest.skipIf(sys.platform == "win32", "the machine that keeps the bus runs Linux")
    def test_another_machine_shares_the_bus(self):
        clone, environment = self.elsewhere(tempfile.mkdtemp(dir=SCRATCH))

        def there(*args, given=None):
            return subprocess.run([sys.executable, str(SCRIPT), *args], input=given, cwd=clone, env=environment,
                                  text=True, capture_output=True, timeout=20)

        agentbus.join(self.db, self.project, "claude")
        self.assertIn("not received yet: claude", there("send", "--as", "claude", "--to", "claude", "built it").stdout)
        self.assertIn("claude-desktop to you", agentbus.call_tool(self.db, self.project, "claude", "inbox", {})[0])

        agentbus.send(self.db, self.project, "claude", "claude-desktop", "now the é tests")
        self.assertIn("1 unread for claude-desktop", there("wait", "--as", "claude").stdout)
        given = json.dumps({"hook_event_name": "PostToolUse", "cwd": clone, "tool_response": "x" * 100000})
        self.assertIn("now the é tests", json.loads(there("hook", given=given).stdout)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(there("hook", given=given).stdout, "")

        call = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "claim", "arguments": {"what": "docs"}}}) + "\n"
        self.assertIn("docs", json.loads(there("mcp", "--as", "agy", given=call).stdout)["result"]["content"][0]["text"])
        self.assertEqual([(what, owner) for what, owner, *_ in agentbus.claims(self.db, self.project)], [("docs", "agy-desktop")])
        self.assertIn("claude-desktop on", there("statusline", given=json.dumps({"cwd": clone})).stdout)
        self.assertIn("runs on the machine that has the bus", there("open", "claude").stderr)
        self.assertFalse(Path(environment["AGENTBUS_DB"]).exists())

    def test_a_bus_out_of_reach_stops_no_agent(self):
        clone, environment = self.elsewhere(tempfile.mkdtemp(dir=SCRATCH))
        config = Path(environment["AGENTBUS_CONFIG"])
        config.write_text(json.dumps({**json.loads(config.read_text()), "bus": "127.0.0.1:1"}))
        for args, given, said in ((["hook"], {"hook_event_name": "Stop"}, ""), (["hook", "--as", "agy"], {"hookEventName": "Stop"}, "{}\n")):
            ran = subprocess.run([sys.executable, str(SCRIPT), *args], input=json.dumps(given), cwd=clone, env=environment,
                                 text=True, capture_output=True, timeout=20)
            self.assertEqual((ran.returncode, ran.stdout), (0, said))
        sent = subprocess.run([sys.executable, str(SCRIPT), "send", "hello"], cwd=clone, env=environment,
                              text=True, capture_output=True, timeout=20)
        self.assertIn("cannot be reached", sent.stderr)
        self.assertEqual(sent.returncode, 1)

    def test_hooks(self):
        agentbus.send(self.db, self.project, "agy", "claude2", "your turn")
        claude = self.hook({"hook_event_name": "PostToolUse"}, env={"CLAUDE_CONFIG_DIR": SECOND_ACCOUNT})
        self.assertIn("your turn", claude["hookSpecificOutput"]["additionalContext"])
        agentbus.send(self.db, self.project, "claude2", "agy", "done")
        agy = self.hook({"hookEventName": "PreInvocation"}, "--as", "agy")
        self.assertIn("done", agy["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.hook({"hookEventName": "PreInvocation"}, "--as", "agy"), {})


if __name__ == "__main__":
    unittest.main()
