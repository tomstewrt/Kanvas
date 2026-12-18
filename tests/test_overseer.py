"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "overseer"))
import gates  # noqa: E402
import needs  # noqa: E402

HAS_SDK = importlib.util.find_spec("claude_agent_sdk") is not None  # before the stand-in below hides the answer
# overseer.py needs the Agent SDK, which the standard-library suite does not install: a stand-in carries the names.
sdk = types.ModuleType("claude_agent_sdk")
for name in ("AssistantMessage", "ClaudeAgentOptions", "ClaudeSDKClient", "HookMatcher", "RateLimitEvent",
             "ResultMessage", "SystemMessage", "TextBlock", "ToolUseBlock"):
    setattr(sdk, name, type(name, (), {}))
sdk.PermissionResultAllow = type("PermissionResultAllow", (), {"__init__": lambda self, **kw: None})
sdk.PermissionResultDeny = type("PermissionResultDeny", (), {"__init__": lambda self, message="": setattr(self, "message", message)})
sdk.tool = lambda *args: (lambda handler: handler)
sdk.create_sdk_mcp_server = lambda **kw: kw
if not HAS_SDK:
    sys.modules["claude_agent_sdk"] = sdk
import claude_agent_sdk as sdk  # noqa: E402  the real SDK when installed, so isinstance checks match overseer.py
import overseer  # noqa: E402
import kanvas  # noqa: E402  (gates put the repo root on the path)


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

    def test_answering_its_own_needs_you_queue_waits_for_the_human(self):
        # The overseer runs on this computer, so the local endpoints alone cannot tell its Yes from the human's.
        for cmd in ("curl -X POST -H 'Content-Type: application/json' -d '{\"answer\":\"yes\"}' http://127.0.0.1:8788/needs-you/1",
                    "curl -d @a.json localhost:8765/api/overseer/needs-you/12",
                    "curl -d '{\"task\":\"KV-1\"}' http://127.0.0.1:8765/api/overseer/overturn"):
            self.assertIsNotNone(self.gated("Bash", command=cmd), cmd)
        self.assertIsNotNone(self.gated("Bash", command="curl -d '{}' http://127.0.0.1:8765/api/overseer/needs-you/%31"))
        self.assertIsNotNone(self.gated("Bash", command="curl -X POST -d '{\"answer\":\"yes\"}' \\\n  http://127.0.0.1:8788/needs-you/1"))
        self.assertIsNone(self.gated("Bash", command="curl -s http://127.0.0.1:8765/api/overseer/needs-you"))
        for cmd in ('grep -n "/overturn" kanvas.py', "rg '/needs-you/1' overseer", "cat docs/overturn.md"):
            self.assertIsNone(self.gated("Bash", command=cmd), cmd)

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


@unittest.skipUnless(HAS_SDK, "needs claude-agent-sdk")
class OverseerOptionsTests(unittest.TestCase):
    def test_the_accept_tool_is_served_under_the_name_it_is_allowed_by(self):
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

    def test_a_task_the_overseer_withdrew_does_not_wake_it(self):
        old = board(task("A-1", "proposed"), task("A-2", "proposed"))
        self.assertEqual(gates.board_events(old, board(), me="overseer", withdrawn={"A-1"}), ["A-2 removed"])
        self.assertEqual(gates.board_events(board(task("a-3", "proposed")), board(), withdrawn={"A-3"}), [])

    def test_withdrawn_reads_the_ids_from_the_overseers_kanvas_command(self):
        self.assertEqual(gates.withdrawn("Bash", {"command": "kanvas withdraw KV-3 KV-4 --as overseer"}), {"KV-3", "KV-4"})
        self.assertEqual(gates.withdrawn("Bash", {"command": "kanvas withdraw kv-5"}), {"KV-5"})
        self.assertEqual(gates.withdrawn("Bash", {"command": "python3 kanvas.py --board b.json withdraw KV-6"}), {"KV-6"})
        self.assertEqual(gates.withdrawn("Bash", {"command": "kanvas status"}), set())
        self.assertEqual(gates.withdrawn("Read", {"file_path": "kanvas withdraw KV-3"}), set())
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

    def test_a_yes_lapses_after_an_hour(self):
        item, _ = self.post()
        self.q.answer(item["id"], True)
        with mock.patch("time.time", return_value=time.time() + needs.APPROVAL_TTL + 1):
            self.assertEqual(self.q.approved(), [])
            self.assertFalse(self.q.take("mcp__slack__slack_send_message", {"channel_id": "C1", "text": "PR 3"}))
            self.assertEqual(self.q.items()[0]["status"], "expired")
            self.assertTrue(self.post()[1])  # asking again is a new item

    def test_a_damaged_file_starts_an_empty_queue(self):
        for bad in ("{not json", '{"items": 5}', '{"items": [{}]}', '{"items": [{"id": 1, "status": "waiting"}]}'):
            with open(self.path, "w") as f:
                f.write(bad)
            self.assertEqual(needs.Queue(self.path).items(), [], bad)
            self.assertTrue(os.path.exists(self.path + ".bad"))


class GateHookTests(unittest.TestCase):
    """The sidecar's hooks: a gated call is refused and queued, the human's Yes lets it through once, and a failure
    to save the queue still refuses it."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="kanvas-hook-")
        self.addCleanup(shutil.rmtree, d)
        self.path = os.path.join(d, "q.json")
        overseer.needs_you = needs.Queue(self.path)
        overseer.said["last"] = ""
        overseer.mine_withdrawn.clear()
        overseer.published = []
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(overseer, "publish", lambda kind, **d: None).start()

    def hook(self, command, description=None):
        inp = {"command": command}
        if description:
            inp["description"] = description
        out = asyncio.run(overseer.gate_hook({"tool_name": "Bash", "tool_input": inp}, None, None))
        return (out.get("hookSpecificOutput") or {}).get("permissionDecision", "go")

    def test_a_held_call_runs_once_after_yes(self):
        self.assertEqual(self.hook("gh pr merge 3", "Merge PR 3"), "deny")
        item = overseer.needs_you.items()[0]
        self.assertEqual((item["status"], item["reason"]), ("waiting", "Merge PR 3"))
        overseer.needs_you.answer(item["id"], True)
        self.assertEqual(self.hook("gh pr merge 3"), "allow")
        self.assertEqual(self.hook("gh pr merge 3"), "deny")

    def test_a_queue_that_cannot_be_saved_still_refuses(self):
        with mock.patch.object(needs.Queue, "_save", side_effect=OSError("disk full")):
            self.assertEqual(self.hook("gh pr merge 3"), "deny")

    def test_an_approved_permission_ask_is_not_asked_again(self):
        ask = asyncio.run(overseer.ask_tom("Bash", {"command": "date"}, None))
        self.assertIsInstance(ask, sdk.PermissionResultDeny)
        overseer.needs_you.answer(overseer.needs_you.items()[0]["id"], True)
        self.assertEqual(self.hook("date"), "allow")  # the hook spends the Yes ...
        ok = asyncio.run(overseer.ask_tom("Bash", {"command": "date"}, None))  # ... and the ask rule still fires
        self.assertIsInstance(ok, sdk.PermissionResultAllow)
        self.assertEqual(len(overseer.needs_you.items()), 1)

    def test_the_reason_is_this_turns_words_not_an_older_turn(self):
        overseer.said["last"] = "Old thought\nI will tidy the board"
        self.hook("gh pr merge 4")
        self.assertEqual(overseer.needs_you.items()[0]["reason"], "I will tidy the board")

    def test_only_a_withdraw_that_goes_ahead_counts_as_the_overseers_own(self):
        self.hook("kanvas withdraw KV-5 && gh pr merge 3")
        self.assertEqual(set(overseer.mine_withdrawn), set())
        self.hook("kanvas withdraw KV-6")
        self.assertEqual(set(overseer.mine_withdrawn), {"KV-6"})

    def test_a_withdraw_counts_until_its_task_is_gone_or_a_minute_passes(self):
        self.hook("kanvas withdraw KV-6 KV-7")
        overseer.forget_withdrawn(board(task("KV-6", "proposed"), task("KV-9", "todo")))  # another write came first
        self.assertEqual(set(overseer.mine_withdrawn), {"KV-6"})  # KV-7 is gone: spent
        with mock.patch("time.monotonic", return_value=time.monotonic() + 61):
            overseer.forget_withdrawn(board(task("KV-6", "proposed")))  # the withdraw failed
        self.assertEqual(set(overseer.mine_withdrawn), set())


class SpendCapTests(unittest.TestCase):
    """Today's spend against the cap on the board: a DM at 80%, Needs you and held wake-ups at 100%."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="kanvas-spend-")
        self.addCleanup(shutil.rmtree, d)
        self.board_path = os.path.join(d, "kanvas.json")
        self.write_board(4)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(overseer, "board_path", self.board_path).start()
        mock.patch.object(overseer, "needs_you", needs.Queue(os.path.join(d, "q.json"))).start()
        mock.patch.object(overseer, "publish", lambda kind, **d: None).start()
        mock.patch.dict(os.environ, {"OVERSEER_HUMAN_DM": "D0TomDM"}).start()
        overseer.last_total["usd"] = 0.0
        overseer.held.clear()

    def write_board(self, cap):
        b = board(task("KV-1", "todo"))
        if cap is not None:
            b["daily_cap_usd"] = cap
        with open(self.board_path, "w") as f:
            f.write(kanvas.dumps(kanvas.parse_board(json.dumps(b))))

    def spent(self):
        return kanvas.spend_today(self.board_path)["usd"]

    def test_each_turn_counts_the_rise_in_the_sessions_running_total(self):
        overseer.count_turn(0.30)
        overseer.count_turn(0.50)
        self.assertAlmostEqual(self.spent(), 0.50)

    def test_a_running_total_that_starts_again_counts_in_full(self):
        overseer.count_turn(0.50)
        overseer.count_turn(0.10)  # a restarted sidecar's session counts from zero
        self.assertAlmostEqual(self.spent(), 0.60)

    def test_at_80_percent_the_overseer_is_told_once_to_dm_the_human(self):
        self.assertEqual(overseer.check_spend(), [])
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=3.2))
        [msg] = overseer.check_spend()
        self.assertIn("D0TomDM", msg)
        self.assertEqual(overseer.check_spend(), [])
        self.assertEqual(overseer.needs_you.items(), [])

    def test_at_the_cap_raise_todays_cap_waits_in_needs_you_once(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.check_spend()
        overseer.check_spend()
        [item] = overseer.needs_you.items()
        self.assertEqual((item["tool"], item["status"]), (overseer.SPEND_CAP, "waiting"))
        self.assertIn("raise today's cap", item["why"])

    def test_without_a_cap_on_the_board_nothing_is_asked(self):
        self.write_board(None)
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=400.0))
        self.assertEqual(overseer.check_spend(), [])
        self.assertEqual(overseer.needs_you.items(), [])
        self.assertEqual(overseer.wake(["KV-1 moved todo -> doing"]), "Board events:\n- KV-1 moved todo -> doing")

    def test_over_the_cap_board_events_wait_until_the_human_raises_it(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        self.assertIsNone(overseer.wake(["KV-1 moved todo -> doing"]))
        overseer.check_spend()
        item = overseer.needs_you.answer(overseer.needs_you.items()[0]["id"], True)
        msg = overseer.answer_message(item)
        self.assertEqual(kanvas.daily_cap(kanvas.load_board(self.board_path), kanvas.spend_today(self.board_path)), 8)
        self.assertNotIn("call again", msg)
        self.assertEqual(overseer.wake([]), "Board events:\n- KV-1 moved todo -> doing")  # the next tick releases them
        self.assertEqual(overseer.wake(["KV-1 moved doing -> review"]), "Board events:\n- KV-1 moved doing -> review")

    def test_held_events_are_released_when_the_cap_is_raised_in_the_browser(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.wake(["KV-1 moved todo -> doing"])
        self.assertIsNone(overseer.wake([]))
        self.write_board(20)
        self.assertEqual(overseer.wake(["KV-1 asks: which?"]),
                         "Board events:\n- KV-1 moved todo -> doing\n- KV-1 asks: which?")
        self.assertIsNone(overseer.wake([]))

    def test_the_board_watch_releases_held_events_when_only_the_spend_changes(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0, asked=4))
        overseer.wake(["KV-1 moved todo -> doing"])
        kanvas.update_spend(self.board_path, lambda s: s.update(extra=4.0))  # a Yes: the board file is untouched

        async def one_tick():
            inbox = asyncio.Queue()
            watch = asyncio.ensure_future(overseer.watch_board(self.board_path, inbox))
            try:
                return await asyncio.wait_for(inbox.get(), 1)
            finally:
                watch.cancel()
        with mock.patch.object(overseer, "POLL", 0.01):
            self.assertEqual(asyncio.run(one_tick()), "Board events:\n- KV-1 moved todo -> doing")

    def test_a_yes_after_the_cap_was_cleared_on_the_board_changes_nothing_and_does_not_fail(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.check_spend()
        self.write_board(None)
        msg = overseer.answer_message(overseer.needs_you.answer(1, True))
        self.assertIn("no daily cap", msg)
        self.assertEqual(kanvas.spend_today(self.board_path)["extra"], 0)

    def test_a_stale_yes_after_the_cap_was_raised_on_the_board_adds_nothing(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.check_spend()
        self.write_board(20)
        msg = overseer.answer_message(overseer.needs_you.answer(1, True))
        self.assertIn("already", msg)
        self.assertEqual(kanvas.spend_today(self.board_path)["extra"], 0)

    def test_a_yes_from_yesterday_does_not_raise_todays_cap(self):
        item, _ = overseer.needs_you.add(overseer.SPEND_CAP, {"day": "2026-12-17", "cap": 4}, "x", "y")
        msg = overseer.answer_message(overseer.needs_you.answer(item["id"], True))
        self.assertIn("yesterday", msg)
        self.assertEqual(kanvas.spend_today(self.board_path)["extra"], 0)

    def test_a_raised_cap_asks_again_when_spend_reaches_it(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.check_spend()
        overseer.answer_message(overseer.needs_you.answer(1, True))
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=8.0))
        overseer.check_spend()
        self.assertEqual([i["status"] for i in overseer.needs_you.items()], ["ran", "waiting"])

    def test_a_no_keeps_the_cap_and_the_events_held(self):
        kanvas.update_spend(self.board_path, lambda s: s.update(usd=4.0))
        overseer.wake(["KV-1 moved todo -> doing"])
        overseer.check_spend()
        msg = overseer.answer_message(overseer.needs_you.answer(1, False, "enough today"))
        self.assertIn("enough today", msg)
        self.assertEqual(kanvas.spend_today(self.board_path)["extra"], 0)
        self.assertIsNone(overseer.wake(["KV-1 moved doing -> review"]))

    def test_the_plans_own_limit_waits_in_needs_you_suggesting_an_api_key(self):
        info = types.SimpleNamespace(status="rejected", rate_limit_type="five_hour", resets_at=1766066400)
        overseer.plan_limit(info)
        overseer.plan_limit(info)
        [item] = overseer.needs_you.items()
        self.assertIn("API key", item["reason"])
        overseer.plan_limit(types.SimpleNamespace(status="allowed_warning", rate_limit_type="five_hour", resets_at=1))
        self.assertEqual(len(overseer.needs_you.items()), 1)


if __name__ == "__main__":
    unittest.main()
