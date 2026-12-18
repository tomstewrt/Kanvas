"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import os
import sys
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

    def pr_events(self, old, new, notes=()):
        def card(status):
            t = task("A-1", "review", notes)
            t.update(pr="https://github.com/o/r/pull/7", **({"pr_status": status} if status is not None else {}))
            return t
        return gates.board_events(board(card(old)), board(card(new)), me="overseer")

    def test_pr_approval_ci_result_comments_and_merge_are_events(self):
        url = "https://github.com/o/r/pull/7"
        base = {"state": "open", "ci": "pending", "review": "waiting", "comments": 0}
        self.assertEqual(self.pr_events(base, {**base, "review": "approved"}), [f"A-1 PR approved: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "review": "changes"}), [f"A-1 PR changes requested: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "ci": "failed"}), [f"A-1 PR CI failed: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "ci": "passed"}), [f"A-1 PR CI passed: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "comments": 2}), [f"A-1 PR has 2 new comments: {url}"])
        self.assertEqual(self.pr_events({**base, "comments": 2}, {**base, "comments": 3}),
                         [f"A-1 PR has 1 new comment: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "state": "merged"}), [f"A-1 PR merged: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "state": "closed"}), [f"A-1 PR closed: {url}"])

    def test_quiet_pr_changes_wake_nothing(self):
        base = {"state": "open", "ci": "passed", "review": "waiting"}
        self.assertEqual(self.pr_events(base, {**base, "ci": "pending"}), [])  # a new push starts CI again
        self.assertEqual(self.pr_events(base, {**base, "greptile": 4}), [])
        self.assertEqual(self.pr_events(base, {**base, "state": "draft"}), [])

    def test_a_pr_first_read_wakes_nothing(self):
        # The lander's first read, and its read after `kanvas link` relinks the PR, are not news.
        self.assertEqual(self.pr_events(None, {"state": "open", "review": "approved"}), [])

    def test_a_status_from_before_comments_were_counted_reports_no_old_comments(self):
        old = {"state": "open", "review": "waiting"}  # written by a lander that did not count comments
        self.assertEqual(self.pr_events(old, {**old, "comments": 3}), [])

    def test_a_change_request_is_one_event_not_also_a_new_comment(self):
        url = "https://github.com/o/r/pull/7"
        base = {"state": "open", "review": "waiting", "comments": 1}
        self.assertEqual(self.pr_events(base, {**base, "review": "changes", "comments": 2}),
                         [f"A-1 PR changes requested: {url}"])
        # Comments that come with it, with an approval or with a review going back to waiting still count.
        self.assertEqual(self.pr_events(base, {**base, "review": "changes", "comments": 3}),
                         [f"A-1 PR changes requested: {url}", f"A-1 PR has 1 new comment: {url}"])
        self.assertEqual(self.pr_events(base, {**base, "review": "approved", "comments": 2}),
                         [f"A-1 PR approved: {url}", f"A-1 PR has 1 new comment: {url}"])
        self.assertEqual(self.pr_events({**base, "review": "changes"}, {**base, "comments": 2}),
                         [f"A-1 PR has 1 new comment: {url}"])

    def test_a_relinked_pr_is_not_compared_with_the_old_one(self):
        old, new = task("A-1", "review"), task("A-1", "review")
        old.update(pr="u/5", pr_status={"state": "open", "review": "waiting", "comments": 0})
        new.update(pr="u/8", pr_status={"state": "merged", "review": "approved", "comments": 2})
        self.assertEqual(gates.board_events(board(old), board(new)), [])

    def test_a_pr_event_wakes_it_even_beside_its_own_note(self):
        mine = [{"by": "overseer", "text": "Checked"}]
        base = {"state": "open", "review": "waiting"}
        old = task("A-1", "review")
        old.update(pr="u", pr_status=base)
        new = task("A-1", "review", mine)
        new.update(pr="u", pr_status={**base, "review": "approved"})
        self.assertEqual(gates.board_events(board(old), board(new), me="overseer"), ["A-1 PR approved: u"])

    def test_an_unchanged_board_wakes_nothing(self):
        b = board(task("A-1", "todo", [{"by": "human", "text": "ok"}]))
        self.assertEqual(gates.board_events(b, b), [])


if __name__ == "__main__":
    unittest.main()
