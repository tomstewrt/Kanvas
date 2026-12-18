"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "overseer"))
import gates  # noqa: E402


def board(*tasks):
    return {"kanvas": 1, "title": "t", "groups": [], "tasks": list(tasks)}


def task(id, state, notes=()):
    return {"id": id, "title": id, "state": state, "notes": list(notes)}


class NeedsYouGateTests(unittest.TestCase):
    def gated(self, tool, **inp):
        return gates.needs_you(tool, inp, human_dm="D0TomDM")

    def test_posting_a_pr_for_colleague_review_waits_for_the_human(self):
        self.assertIn("colleague review", self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="C0EngCode"))

    def test_a_direct_message_to_the_human_goes_ahead(self):
        self.assertIsNone(self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="D0TomDM"))

    def test_a_direct_message_to_anyone_else_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="D0Colleague"))
        self.assertIsNotNone(gates.needs_you("mcp__claude_ai_Slack__slack_send_message", {"channel_id": "D0TomDM"}))

    def test_a_slack_draft_sends_nothing_and_goes_ahead(self):
        self.assertIsNone(self.gated("mcp__claude_ai_Slack__slack_send_message_draft", channel_id="C0EngCode"))

    def test_prod_data_waits_for_the_human(self):
        self.assertIn("prod", self.gated("mcp__riskhub_prod_mysql__mysql_query", sql="select 1"))

    def test_merging_or_force_pushing_waits_for_the_human(self):
        for cmd in ("gh pr merge 12 --squash", "gh -R org/repo pr merge 12", "gh api -X PUT repos/o/r/pulls/12/merge",
                    "git push --force origin main", "git -C ../wt push --force-with-lease origin kv-3",
                    "git push -f origin kv-3", "git push origin +main", "git push origin HEAD:+main",
                    "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'"):
            self.assertIsNotNone(self.gated("Bash", command=cmd), cmd)

    def test_editing_the_board_file_by_hand_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("Write", file_path="/x/kanvas.json"))
        for cmd in ("sed -i '' s/todo/done/ kanvas.json", "echo x > kanvas.json", "cp /tmp/b.json kanvas.json",
                    "python3 -c \"open('kanvas.json','w')\"", "cp -f /tmp/b.json kanvas.json", "rm kanvas.json",
                    "git checkout -- kanvas.json", "git restore kanvas.json"):
            self.assertIsNotNone(self.gated("Bash", command=cmd), cmd)

    def test_routine_factory_work_goes_ahead(self):
        for cmd in ("kanvas status", "kanvas note KV-1 hi", "gh pr view 3 --json state",
                    "gh pr edit 3 --add-label queue", "rex window list", "git push origin fix-f",
                    "kanvas status > /tmp/o; cat kanvas.json", "cp kanvas.json /tmp/backup.json"):
            self.assertIsNone(self.gated("Bash", command=cmd), cmd)
        self.assertIsNone(self.gated("Read", file_path="/x/kanvas.json"))


class AcceptToolTests(unittest.TestCase):
    """The overseer's accept tool: Done for a no-PR Review card, a readable refusal otherwise."""

    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.path = os.path.join(d, "kanvas.json")
        b = board(task("DV-01", "review"), dict(task("DV-02", "review"), pr="https://github.com/o/r/pull/1"))
        with open(self.path, "w") as f:
            f.write(gates.kanvas.dumps(b))

    def test_it_accepts_and_says_so(self):
        text, failed = gates.accept(self.path, {"id": "DV-01", "checks": "unittest green", "why": "matches the desc"})
        self.assertFalse(failed)
        self.assertIn("DV-01", text)
        self.assertEqual(gates.kanvas.find_task(gates.kanvas.load_board(self.path), "DV-01")["state"], "done")

    def test_a_refusal_comes_back_as_an_error_the_overseer_can_read(self):
        text, failed = gates.accept(self.path, {"id": "DV-02", "checks": "green", "why": "done"})
        self.assertTrue(failed)
        self.assertIn("PR", text)

    def test_checks_that_are_not_text_still_come_back_as_a_readable_refusal_or_accept(self):
        text, failed = gates.accept(self.path, {"id": "DV-02", "checks": ["unittest"], "why": 5})
        self.assertTrue(failed)
        self.assertIn("PR", text)


@unittest.skipUnless(importlib.util.find_spec("claude_agent_sdk"), "needs claude-agent-sdk")
class OverseerOptionsTests(unittest.TestCase):
    def test_the_accept_tool_is_served_under_the_name_it_is_allowed_by(self):
        import overseer
        opts = overseer.options("/b/kanvas.json", 1.0)
        server, tool = overseer.ACCEPT.split("__")[1:]
        self.assertIn(overseer.ACCEPT, opts.allowed_tools)
        self.assertEqual(opts.mcp_servers[server]["name"], server)
        self.assertEqual(tool, "accept")


class BoardEventTests(unittest.TestCase):
    def test_the_lander_moving_a_card_wakes_it_even_after_an_older_overseer_note(self):
        mine = {"by": "overseer", "text": "Checked the handover"}
        merged = {"by": "kanvas", "text": "Merged: https://github.com/o/r/pull/1"}
        old = board(task("A-1", "review", [mine]))
        new = board(task("A-1", "done", [mine, merged]))
        self.assertEqual(gates.board_events(old, new, me="overseer"), ["A-1 moved review -> done"])

    def test_its_own_accept_does_not_wake_it_when_the_jira_step_notes_a_failure_after_it(self):
        notes = [{"by": "overseer", "text": "Accepted by the overseer"}, {"by": "kanvas", "text": "Jira DV-1 did not follow"}]
        new = board(task("A-1", "done", notes))
        self.assertEqual(gates.board_events(board(task("A-1", "review")), new, me="overseer"), [])

    def test_a_state_change_is_an_event(self):
        events = gates.board_events(board(task("A-1", "todo")), board(task("A-1", "doing")))
        self.assertEqual(events, ["A-1 moved todo -> doing"])

    def test_a_new_question_from_an_agent_is_an_event(self):
        q = {"by": "claude-code", "text": "Question: which repo?"}
        events = gates.board_events(board(task("A-1", "doing")), board(task("A-1", "doing", [q])))
        self.assertEqual(events, ["A-1 asks: which repo?"])

    def test_new_and_removed_tasks_are_events(self):
        events = gates.board_events(board(task("A-1", "done")), board(task("A-2", "proposed")))
        self.assertEqual(events, ["A-2 added as proposed", "A-1 removed"])

    def test_the_overseers_own_change_does_not_wake_it(self):
        mine = {"by": "overseer", "text": "Started by the overseer"}
        new = board(task("A-1", "doing", [mine]))
        self.assertEqual(gates.board_events(board(task("A-1", "todo")), new, me="overseer"), [])
        self.assertEqual(gates.board_events(board(task("A-1", "todo")), new), ["A-1 moved todo -> doing"])

    def test_a_move_without_a_note_wakes_it_even_after_its_own_note(self):
        mine = {"by": "overseer", "text": "Started by the overseer"}
        old = board(task("A-1", "doing", [mine]))
        new = board(task("A-1", "todo", [mine]))
        self.assertEqual(gates.board_events(old, new, me="overseer"), ["A-1 moved doing -> todo"])

    def test_an_unchanged_board_wakes_nothing(self):
        b = board(task("A-1", "todo", [{"by": "human", "text": "ok"}]))
        self.assertEqual(gates.board_events(b, b), [])


if __name__ == "__main__":
    unittest.main()
