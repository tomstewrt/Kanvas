"""The overseer's pure parts, standard library only: the Needs-you gate and the board events that wake it."""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kanvas  # noqa: E402

# Bash commands that stay the human's, whatever the permission rules allow.
# shortcut: regexes are a best-effort guard against the overseer's own mistakes, not a sandbox; the build should
# run it with a narrow toolset (KV-12) so these are a second line.
BOARD = r"\S*kanvas\.json(?![\w.])"
GATED_COMMANDS = [
    (re.compile(r"\bgh\b.*\bpr\s+merge\b|/pulls/\d+/merge\b|\bmergePullRequest\b"), "merging a PR"),
    # An HTTP client and an answer route in one command; reading code that names the routes goes ahead.
    (re.compile(r"^(?=.*(/needs-you/[\d%]|/overturn\b))(?=.*(\b(curl|wget|https?|urllib|requests|fetch)\b))", re.S),
     "answering your own Needs-you queue"),
    (re.compile(r"\bgit\b.*\bpush\b.*(\s--force|\s-[a-zA-Z]*f[a-zA-Z]*(\s|$)|[\s:]\+\S)"), "a force push"),
    (re.compile(rf">\s*{BOARD}|\bsed\s+-i.*{BOARD}|\b(tee|mv)\b[^|;&]*{BOARD}|\bcp\s+(-\S+\s+)*\S+\s+{BOARD}"
                rf"|\b(rm|truncate)\b[^|;&]*{BOARD}|\bgit\s+(checkout|restore)\b[^|;&]*{BOARD}"
                rf"|\b(python3?|perl|ruby|node)\b.*{BOARD}"), "editing the board file by hand"),
]
SLACK_SENDS = ("slack_send_message", "slack_schedule_message")


def needs_you(tool, inp, human_dm=None):
    """Why this tool call waits for the human in Needs you, or None when the overseer may make it.
    `human_dm` is the Slack channel id of the overseer's DM with the human, the one place it may post freely."""
    if tool.startswith("mcp__") and tool.endswith(SLACK_SENDS):
        if not human_dm or inp.get("channel_id") != human_dm:
            return "posting in Slack beyond your DM, such as a PR for colleague review"
    if tool.startswith("mcp__riskhub_prod_"):
        return "reading or changing prod data"
    if tool in ("Write", "Edit", "MultiEdit") and os.path.basename(str(inp.get("file_path", ""))) == kanvas.BOARD_FILE:
        return "editing the board file by hand"
    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        for pattern, why in GATED_COMMANDS:
            if pattern.search(cmd):
                return why
    return None


WITHDRAW = re.compile(r"\bkanvas(?:\.py)?\b[^|;&]*?\bwithdraw((?:\s+[A-Za-z][A-Za-z0-9]*-\d+)+)")


def withdrawn(tool, inp):
    """The task IDs a tool call of the overseer's withdraws, so their removal does not wake it."""
    if tool != "Bash":
        return set()
    return {id.upper() for m in WITHDRAW.finditer(str(inp.get("command", ""))) for id in m.group(1).split()}


def board_events(old, new, me=None, withdrawn=()):
    """What changed between two loads of the board, one line per change, for the overseer to react to.
    A task that gained a note signed `me` changed by the overseer's own hand, so it does not wake it. The overseer
    passes -m to every state change, so its own moves always carry a note. A removal leaves no note, so the
    overseer passes the IDs it withdrew itself as `withdrawn`."""
    before = {t["id"]: t for t in old.get("tasks", [])}
    after = {t["id"]: t for t in new.get("tasks", [])}
    events = []
    for id, t in after.items():
        was = before.get(id)
        notes = t.get("notes") or []
        if was and was.get("pr") == t.get("pr"):  # PR events come from the lander, never from the overseer, so its own note does not hide them
            events += [f"{id} {e}: {t.get('pr')}" for e in pr_events(was.get("pr_status"), t.get("pr_status"))]
        # A note Kanvas adds after the overseer's own (a failed Jira step) still leaves the change the overseer's.
        added = notes[len(was.get("notes") or []):] if was else []
        last = next((n for n in reversed(added) if n.get("by") != kanvas.FACTORY), {})
        if me and last.get("by") == me:
            continue
        if was is None:
            events.append(f"{id} added as {t['state']}")
            continue
        if was["state"] != t["state"]:
            events.append(f"{id} moved {was['state']} -> {t['state']}")
        q = kanvas.open_question(t)
        if q and q != kanvas.open_question(was):
            events.append(f"{id} asks: {kanvas.question_text(q)}")
    events += [f"{id} removed" for id in before if id not in after and id.upper() not in withdrawn]
    return events


def accept(board_path, args):
    """The overseer's accept tool: (reply text, failed). A refusal is text the overseer reads, not a crash."""
    try:
        tid = kanvas.overseer_accept(board_path, args.get("id", ""), args.get("checks"), args.get("why"))
    except kanvas.KanvasError as e:
        return str(e), True
    return f"{tid} is Done, with a note giving the checks and why; the human can move it back.", False


def pr_events(old, new):
    """What happened on a card's PR between two of the lander's reads of it (kanvas.py `pr_status`). The first
    read, and the first after the PR is relinked, report nothing: only changes the overseer can act on are news."""
    if not old or not new:
        return []
    events = []
    if new.get("review") != old.get("review") and new.get("review") in ("approved", "changes"):
        events.append("PR approved" if new["review"] == "approved" else "PR changes requested")
    if new.get("ci") != old.get("ci") and new.get("ci") in ("failed", "passed"):
        events.append(f"PR CI {new['ci']}")
    # A status written before the lander counted comments has no count to compare with.
    added = new.get("comments", 0) - old["comments"] if "comments" in old else 0
    if "PR changes requested" in events:
        added -= 1  # that review is in the count too, which it must be where GitHub sets no review decision
    if added > 0:
        events.append(f"PR has {added} new comment{'s' if added > 1 else ''}")
    if new.get("state") != old.get("state") and new.get("state") in ("merged", "closed"):
        events.append(f"PR {new['state']}")
    return events
