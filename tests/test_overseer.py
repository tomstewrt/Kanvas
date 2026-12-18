"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "overseer"))
import gates  # noqa: E402
import needs  # noqa: E402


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


class BoardEventTests(unittest.TestCase):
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

    def test_a_task_the_overseer_withdrew_does_not_wake_it(self):
        old = board(task("A-1", "proposed"), task("A-2", "proposed"))
        self.assertEqual(gates.board_events(old, board(), me="overseer", withdrawn={"A-1"}), ["A-2 removed"])

    def test_withdrawn_reads_the_ids_from_the_overseers_kanvas_command(self):
        self.assertEqual(gates.withdrawn("Bash", {"command": "kanvas withdraw KV-3 KV-4 --as overseer"}), {"KV-3", "KV-4"})
        self.assertEqual(gates.withdrawn("Bash", {"command": "kanvas status"}), set())
        self.assertEqual(gates.withdrawn("Read", {"file_path": "kanvas withdraw KV-3"}), set())

    def test_an_unchanged_board_wakes_nothing(self):
        b = board(task("A-1", "todo", [{"by": "human", "text": "ok"}]))
        self.assertEqual(gates.board_events(b, b), [])


class NeedsYouQueueTests(unittest.TestCase):
    """The saved Needs-you queue: a gated call waits there until the human says Yes, which lets it through once."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kanvas-needs-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "needs-you.json")
        self.q = needs.Queue(self.path)

    def post(self, q=None):
        return (q or self.q).add("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"},
                                 "posting in Slack beyond your DM", "Ready for review, CI green")

    def test_an_item_carries_a_recommendation_and_a_reason(self):
        item, new = self.post()
        self.assertTrue(new)
        self.assertEqual((item["id"], item["status"], item["recommend"], item["reason"]),
                         (1, "waiting", "yes", "Ready for review, CI green"))
        self.assertEqual(item["why"], "posting in Slack beyond your DM")

    def test_a_retried_call_does_not_queue_again(self):
        first, _ = self.post()
        again, new = self.q.add("mcp__slack__slack_send_message", {"text": "PR 3", "channel_id": "C1"}, "x", "y")
        self.assertFalse(new)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(self.q.items()), 1)

    def test_yes_lets_the_same_call_through_once(self):
        item, _ = self.post()
        self.assertFalse(self.q.take("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"}))
        self.q.answer(item["id"], True, "go")
        self.assertTrue(self.q.take("mcp__slack__slack_send_message", {"text": "PR 3", "channel_id": "C1"}))
        self.assertFalse(self.q.take("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"}))
        self.assertEqual(self.q.items()[0]["status"], "ran")

    def test_a_bash_call_is_the_same_call_whatever_its_description(self):
        item, _ = self.q.add("Bash", {"command": "gh pr merge 3", "description": "Merge it"}, "merging a PR", "")
        self.assertFalse(self.q.add("Bash", {"command": "gh pr merge 3", "description": "Merge PR 3"}, "", "")[1])
        self.q.answer(item["id"], True)
        self.assertTrue(self.q.take("Bash", {"command": "gh pr merge 3", "description": "Again", "timeout": 60000}))

    def test_no_refuses_with_the_humans_reason(self):
        item, _ = self.post()
        answered = self.q.answer(item["id"], False, "not before the demo")
        self.assertEqual((answered["status"], answered["answer"]), ("refused", "not before the demo"))
        self.assertFalse(self.q.take("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"}))
        _, new = self.post()
        self.assertTrue(new)  # asking again after a No is a new item

    def test_only_a_waiting_item_takes_an_answer(self):
        item, _ = self.post()
        self.q.answer(item["id"], False, "no")
        with self.assertRaises(ValueError):
            self.q.answer(item["id"], True, "")
        with self.assertRaises(KeyError):
            self.q.answer(99, True, "")

    def test_the_queue_survives_a_restart(self):
        item, _ = self.post()
        self.q.answer(item["id"], True, "")
        _, _ = self.q.add("Bash", {"command": "gh pr merge 3"}, "merging a PR", "")
        again = needs.Queue(self.path)
        self.assertEqual([i["status"] for i in again.items()], ["approved", "waiting"])
        self.assertTrue(again.take("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"}))
        self.assertEqual(again.add("Bash", {"command": "x"}, "", "")[0]["id"], 3)
        self.assertEqual([i["status"] for i in needs.Queue(self.path).items()], ["ran", "waiting", "waiting"])

    def test_approved_lists_calls_yet_to_run(self):
        item, _ = self.post()
        self.q.answer(item["id"], True, "")
        self.assertEqual([i["id"] for i in self.q.approved()], [item["id"]])

    def test_a_damaged_file_starts_an_empty_queue(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertEqual(needs.Queue(self.path).items(), [])


if __name__ == "__main__":
    unittest.main()
