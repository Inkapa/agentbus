"""Checks for agentbus.py: python3 -m unittest test_agentbus (from this folder)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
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
        human, agents = agentbus.load_config(Path(SCRATCH) / "missing.json")
        self.assertTrue(human)
        self.assertEqual({name: agent["kind"] for name, agent in agents.items()},
                         {"claude": "claude-code", "agy": "antigravity"})

    def test_home_in_paths(self):
        human, agents = agentbus.load_config(self.write({"human": "sam", "agents": [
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
            self.assertIn("woken", agentbus.send(self.db, self.project, "claude2", "agy", "take J"))
            address = agentbus.window_address(self.project, "agy")
            self.assertEqual(typed.calls, [(address, ("send-text", agentbus.WAKE)),
                                           (address, ("send-key", "enter"))])
            agentbus.send(self.db, self.project, "claude2", "agy", "and K")
            self.assertEqual(len(typed.calls), 2)  # woken once, until its turn ends again

    def test_an_agent_that_is_not_woken_is_not_typed_into(self):
        with FakeKitty() as typed:
            self.hook({"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL"}, "--as", "helper")
            self.assertEqual(agentbus.send(self.db, self.project, "claude", "helper", "take L"), "Sent.")
            self.assertEqual(typed.calls, [])

    def test_clear_returns_to_a_wakeable_prompt(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "SessionStart", "source": "clear"})
            result = agentbus.send(self.db, self.project, "agy", "claude", "review the change")
            self.assertIn("woken", result)
            self.assertEqual(len(typed.calls), 2)
            self.hook({"hook_event_name": "UserPromptSubmit"})
            agentbus.send(self.db, self.project, "agy", "claude", "one more file")
            self.assertEqual(len(typed.calls), 2)

    def test_compaction_keeps_the_turn_active(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "SessionStart", "source": "compact"})
            agentbus.send(self.db, self.project, "agy", "claude", "review it")
            self.assertEqual(typed.calls, [])

    def test_a_working_agent_is_not_typed_into(self):
        with FakeKitty() as typed:
            self.hook({"hook_event_name": "Stop"})
            self.hook({"hook_event_name": "UserPromptSubmit"})
            self.assertEqual(agentbus.send(self.db, self.project, "agy", "claude", "done"), "Sent.")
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
            self.assertIn("AA done", wait.communicate(timeout=10)[0])
        finally:
            wait.kill()
            wait.stdout.close()
        self.assertIsNone(self.db.execute("SELECT 1 FROM waiting").fetchone())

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
        self.assertIn("docs: sam", board)
        self.assertIn("half done", board)
        self.assertIn("Released 1", self.run_script("release", "docs", env=env))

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
