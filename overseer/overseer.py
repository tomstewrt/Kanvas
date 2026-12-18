# /// script
# requires-python = ">=3.10"
# dependencies = ["claude-agent-sdk"]
# ///
"""KV-10 spike: one long-lived Claude Agent SDK session that oversees a Kanvas board.

Run:  uv run overseer/overseer.py [--board PATH] [--port 8788]
Then open http://127.0.0.1:8788/ for the chat. Set OVERSEER_HUMAN_DM to the Slack channel id of your DM with
the overseer: the one place it may post without asking; every other Slack send waits in Needs you. Board changes wake the session; tool calls that are the
human's (see gates.py) and permission asks wait in the saved Needs-you queue (needs.py): GET /needs-you lists it,
POST /needs-you/<id> {"answer": "yes"|"no", "reason"} answers an item, and POST /overturn {"task", "reason"}
overturns a decision the overseer made on its own.

A sidecar, not part of kanvas.py: kanvas.py stays standard-library only, and the SDK needs Python 3.10+.
shortcut: SSE fan-out lives in memory; a page opened later misses earlier events.
"""

import argparse
import asyncio
import json
import os
import queue
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher, PermissionResultAllow,
                              PermissionResultDeny, RateLimitEvent, ResultMessage, SystemMessage, TextBlock, ToolUseBlock,
                              create_sdk_mcp_server, tool)

import gates
import needs

kanvas = gates.kanvas

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(os.path.dirname(HERE), "skill", "manager", "SKILL.md")
POLL = 2  # seconds between board checks
ME = gates.kanvas.OVERSEER  # signs its kanvas notes, so its own writes do not wake it
ACCEPT = "mcp__kanvas__accept"

subscribers = []  # one queue.Queue per open /stream
needs_you = None  # the saved needs.Queue, opened in main()
said = {"last": ""}  # the overseer's latest words, the reason a call it then makes is shown with
mine_withdrawn = {}  # task ID the overseer withdrew itself -> when, so its removal does not wake it
let_through = {}  # needs.key of a call the hook just let through on a Yes -> when, so an ask rule does not ask again
board_path = None  # the board this overseer runs, set in main()
last_total = {"usd": 0.0}  # the session's running cost at the last turn, to count each turn's rise
held = []  # board events that came while today's spend cap was reached, told once the cap no longer holds
WARN_AT = 0.8  # share of today's cap at which the overseer DMs the human
# Needs-you items that ask the human a question, rather than hold one of the overseer's calls.
SPEND_CAP, PLAN_LIMIT = "spend_cap", "plan_limit"


def publish(kind, **data):
    line = json.dumps({"kind": kind, "at": time.strftime("%H:%M:%S"), **data})
    print(line, flush=True)
    for q in list(subscribers):
        q.put(line)


def hold(tool, inp, why):
    """Queues a call for the human and says what the overseer should do meanwhile. The call is refused now rather
    than awaited, so the overseer keeps working, and a Yes given after a restart still lets it run."""
    lines = said["last"].strip().splitlines()
    reason = (tool == "Bash" and inp.get("description")) or (lines[-1][:200] if lines else why)
    item, new = needs_you.add(tool, inp, why, reason)
    if new:
        publish("needs_you", **item)
    return (f"This is the human's call ({why}). It waits in their Needs-you queue as item {item['id']}; carry on with "
            "other work. You will get a message with their answer: on Yes, make exactly this call again.")


def hold_safely(tool, inp, why):
    """hold(), refusing the call even when the queue cannot be saved: a hook that raises would let it run."""
    try:
        return hold(tool, inp, why)
    except Exception as e:
        publish("error", text=f"Needs you could not queue {tool}: {type(e).__name__}: {e}")
        return f"This is the human's call ({why}), and it could not be queued for them ({e}). Do not make it; tell them."


def approved(tool, inp):
    try:
        return needs_you.take(tool, inp)
    except Exception as e:  # cannot record the Yes as spent: refuse rather than risk running it twice
        publish("error", text=f"Needs you could not read the queue: {type(e).__name__}: {e}")
        return False


async def gate_hook(input_data, tool_use_id, context):
    """PreToolUse: runs for every tool call, whatever the permission mode, so nothing skips the Needs-you gates."""
    tool, inp = input_data["tool_name"], input_data.get("tool_input") or {}
    why = gates.needs_you(tool, inp, os.environ.get("OVERSEER_HUMAN_DM"))
    if approved(tool, inp):  # the human said Yes to this very call
        let_through[needs.key(tool, inp)] = time.monotonic()
        mine_withdrawn.update(dict.fromkeys(gates.withdrawn(tool, inp), time.monotonic()))
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "permissionDecisionReason": "The human said Yes in Needs you."}}
    if not why:
        mine_withdrawn.update(dict.fromkeys(gates.withdrawn(tool, inp), time.monotonic()))  # only a call that goes ahead
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": hold_safely(tool, inp, why)}}


async def ask_tom(tool, inp, context):
    """A permission rule said "ask" and no one sits at a terminal: the ask waits in Needs you instead of hanging."""
    if time.monotonic() - let_through.pop(needs.key(tool, inp), -60) < 60 or approved(tool, inp):
        return PermissionResultAllow()  # the human already said Yes; the hook spent it a moment ago
    return PermissionResultDeny(message=hold_safely(tool, inp, "permission ask: " + (getattr(context, "title", None) or tool)))


def count_turn(total):
    """Adds a turn's cost to today's spend. The SDK reports the session's running total, so a turn costs its rise;
    a total lower than the last one belongs to a new session, which counts from zero."""
    if total is None:
        return 0.0
    cost = total - last_total["usd"] if total >= last_total["usd"] else total
    last_total["usd"] = total
    kanvas.update_spend(board_path, lambda s: s.update(usd=s["usd"] + cost))
    return cost


def check_spend():
    """At WARN_AT of today's cap, returns a message telling the overseer to DM the human, once per cap. At the cap,
    asks the human in Needs you whether to raise it, once per cap; kanvas.py meanwhile starts no agents or fixers."""
    board, spend = kanvas.load_board(board_path), kanvas.spend_today(board_path)
    cap = kanvas.daily_cap(board, spend)
    if cap is None:
        return []
    if spend["usd"] >= cap:
        if spend.get("asked") != cap:
            item, new = needs_you.add(
                SPEND_CAP, {"day": spend["day"], "cap": cap}, "today's spend cap is reached: raise today's cap?",
                f"Today's estimated spend is ${spend['usd']:.2f} of the ${cap:.2f} cap, so no agents or fixers start and "
                f"board events wait. Yes adds another ${board['daily_cap_usd']:g} for today.", recommend="no")
            if new:
                publish("needs_you", **item)
            kanvas.update_spend(board_path, lambda s: s.update(asked=cap))
        return []
    if spend["usd"] < WARN_AT * cap or spend.get("warned") == cap:
        return []
    kanvas.update_spend(board_path, lambda s: s.update(warned=cap))
    publish("spend_warning", usd=round(spend["usd"], 2), cap=cap)
    dm = os.environ.get("OVERSEER_HUMAN_DM")
    return [f"Spend: today's estimated spend is ${spend['usd']:.2f} of the ${cap:.2f} daily cap. Send the human one "
            f"short Slack DM in channel {dm} saying so; at the cap, agents and fixers stop starting."] if dm else []


def plan_limit(info):
    """The Claude plan's own limit stopped a turn: the human hears it in Needs you, with the way past it."""
    if info.status != "rejected":
        return
    until = time.strftime("%a %H:%M", time.localtime(info.resets_at)) if info.resets_at else "it resets"
    item, new = needs_you.add(
        PLAN_LIMIT, {"limit": info.rate_limit_type, "resets_at": info.resets_at}, "your Claude plan's usage limit",
        f"The plan's {info.rate_limit_type or 'usage'} limit stops the overseer until {until}. Moving it to an API key "
        "would keep it running, billed per use; that needs kanvas serve to pass the key on.", recommend="no")
    if new:
        publish("needs_you", **item)


def wake(events):
    """The message that wakes the overseer for these board events, or None while today's cap holds them back.
    Events held earlier go with it once the cap no longer holds, however it lifted: a Yes, the board, a new day."""
    try:
        over = kanvas.over_cap(board_path, kanvas.load_board(board_path))
    except (OSError, ValueError, kanvas.KanvasError):
        over = False
    if over:
        held.extend(events)
        if events:
            publish("held", events=events)
        return None
    events, held[:] = held + list(events), []
    return "Board events:\n" + "\n".join(f"- {e}" for e in events) if events else None


def answer_message(item):
    if item["tool"] in (SPEND_CAP, PLAN_LIMIT):
        return question_answered(item)
    what = f"item {item['id']} ({item['why']}: {item['tool']} {json.dumps(item['input'], ensure_ascii=False)[:300]})"
    if item["status"] == needs.APPROVED:
        return f"Needs you: the human said Yes to {what}. Make exactly that call again now." + (
            f" They added: {item['answer']}" if item.get("answer") else "")
    return f"Needs you: the human said No to {what}. Do not make it. Their reason: {item.get('answer') or 'none given'}"


def question_answered(item):
    """Acts on the human's answer to a question item; a Yes to raise the cap applies once, also after a restart."""
    yes = item["status"] == needs.APPROVED
    if yes and not needs_you.take(item["tool"], item["input"]):
        return None  # applied already
    if item["tool"] == PLAN_LIMIT:
        return None  # nothing for the overseer to do: the human moves it to an API key or waits
    if not yes:
        return (f"Needs you: the human kept today's spend cap. Start nothing new today. Their reason: "
                f"{item.get('answer') or 'none given'}")
    if item["input"].get("day") != time.strftime("%Y-%m-%d"):
        return "Needs you: the human said Yes to raising yesterday's cap after midnight; today starts at zero, so nothing changes."
    board = kanvas.load_board(board_path)
    if kanvas.daily_cap(board, {}) is None:
        return "Needs you: the human said Yes to raising today's cap, but the board has no daily cap now, so nothing stops you."
    base = board["daily_cap_usd"]
    spend = kanvas.spend_today(board_path)
    if spend["usd"] < kanvas.daily_cap(board, spend):
        return f"Needs you: the human said Yes, but today's cap is already ${kanvas.daily_cap(board, spend):.2f}, above spend."
    try:
        spend = kanvas.update_spend(board_path, lambda s: s.update(extra=s.get("extra", 0) + base))
    except (OSError, kanvas.KanvasError) as e:  # the Yes is spent: the human can still raise the cap in the board
        publish("error", text=f"Could not raise today's cap: {e}")
        return None
    # Held board events follow within a board check, once wake() sees the cap no longer holds.
    return f"Needs you: the human raised today's spend cap to ${kanvas.daily_cap(board, spend):.2f}."


def accept_server(board_path):
    """The overseer's own way to Done, in this process: dev agents only have the kanvas CLI, which has none."""
    @tool("accept", "Accept a Review card with no PR whose checks passed: it goes Done with a note giving the checks "
                    "and why, which the human can overturn. Cards with a PR go Done when the PR merges.",
          {"id": str, "checks": str, "why": str})
    async def accept(args):
        # In a thread: Done moves the card's Jira ticket through acli, which can take minutes and would stall the loop.
        text, failed = await asyncio.to_thread(gates.accept, board_path, args)
        return {"content": [{"type": "text", "text": text}], "is_error": failed}
    return create_sdk_mcp_server(name="kanvas", tools=[accept])


def options(board_path, budget, settings=None, resume=None):
    with open(SKILL, encoding="utf-8") as f:
        skill = f.read()
    return ClaudeAgentOptions(
        cwd=os.path.dirname(board_path),
        # The user's own settings: the same permission rules, auto mode, hooks, MCP servers and memory as a terminal.
        setting_sources=["user", "project", "local"],
        system_prompt={"type": "preset", "preset": "claude_code",
                       "append": "You are the Kanvas factory overseer, running unattended inside `kanvas serve`. "
                                 "Messages starting 'Board events:' come from the board, not from the human; lines naming a PR come from "
                                 "the lander's gh polling. The lander already starts a fixer for failing CI, conflicts and review comments, "
                                 "and queues approved PRs: never fix or merge a PR yourself; note on the card what you did about it. "
                                 "Pass -m to every kanvas state change, so your own moves don't wake you. "
                                 f"Accept a Review card with no PR, once its checks pass, with the {ACCEPT} tool; "
                                 "every other Done and accept stays the human's. "
                                 "Follow the kanvas-manager skill below.\n\n" + skill},
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate_hook])]},
        can_use_tool=ask_tom,
        mcp_servers={"kanvas": accept_server(board_path)},
        allowed_tools=[ACCEPT],  # else the permission ask goes to ask_tom, which denies it
        settings=settings,
        env={"KANVAS_AGENT": ME},
        max_budget_usd=budget,
        resume=resume,
    )


async def run_session(board_path, inbox, budget, settings=None, resume=None):
    async with ClaudeSDKClient(options=options(board_path, budget, settings, resume)) as client:
        while True:
            text = await inbox.get()
            publish("input", text=text)
            try:
                await turn(client, text)
            except Exception as e:  # one failed turn must not end the overseer
                publish("error", text=f"{type(e).__name__}: {e}")


async def turn(client, text):
    said["last"] = ""  # a held call's reason must come from this turn
    await client.query(text)
    async for msg in client.receive_response():
        if isinstance(msg, SystemMessage) and msg.subtype == "init":
            d = msg.data
            publish("init", session=d.get("session_id"), model=d.get("model"),
                    permission_mode=d.get("permissionMode"), api_key_source=d.get("apiKeySource"),
                    tools=len(d.get("tools") or []), mcp=[s.get("name") for s in d.get("mcp_servers") or []])
        elif isinstance(msg, AssistantMessage):
            for b in msg.content:
                if isinstance(b, TextBlock):
                    said["last"] = b.text
                    publish("text", text=b.text)
                elif isinstance(b, ToolUseBlock):
                    publish("tool", name=b.name, input=b.input)
        elif isinstance(msg, RateLimitEvent):
            plan_limit(msg.rate_limit_info)
        elif isinstance(msg, ResultMessage):
            cost = count_turn(msg.total_cost_usd)
            if msg.is_error or msg.subtype != "success":
                publish("error", text=f"turn ended with {msg.subtype}")
            publish("result", turn_usd=round(cost, 4), session_usd=msg.total_cost_usd, duration_ms=msg.duration_ms,
                    usage=msg.usage, spend_today=round(kanvas.spend_today(board_path)["usd"], 4))


def forget_withdrawn(board):
    """Drops withdrawn IDs once their task is gone (an ID can come back) or after a minute (the withdraw failed)."""
    ids = {t["id"].upper() for t in board.get("tasks", [])}
    for id, at in list(mine_withdrawn.items()):
        if id not in ids or time.monotonic() - at > 60:
            del mine_withdrawn[id]


async def watch_board(board_path, inbox):
    """Wakes the session when the board changes. The board file is the one event source kanvas.py already has."""
    def load():
        with open(board_path, encoding="utf-8") as f:
            return json.load(f)
    old, mtime = load(), os.stat(board_path).st_mtime_ns
    while True:
        await asyncio.sleep(POLL)
        try:
            for text in check_spend():  # every tick: the lander adds fixer costs between turns
                await inbox.put(text)
        except Exception as e:  # a busy or damaged ledger must not stop the board watch
            publish("error", text=f"Spend check failed: {type(e).__name__}: {e}")
        # A Yes or a new day lifts the cap without touching the board file, so held events are checked every tick.
        text = wake([]) if held else None
        if text:
            await inbox.put(text)
        try:
            m = os.stat(board_path).st_mtime_ns
            if m == mtime:
                continue
            new = load()
        except (OSError, ValueError):
            continue  # moved away or caught mid-write; the next tick reads it
        fresh = {id for id, at in mine_withdrawn.items() if time.monotonic() - at <= 60}  # a failed withdraw lapses
        mtime, events = m, gates.board_events(old, new, me=ME, withdrawn=fresh)
        forget_withdrawn(new)
        old = new
        text = wake(events) if events else None
        if text:
            await inbox.put(text)


PAGE = b"""<!doctype html><meta charset=utf-8><title>Overseer</title>
<style>body{font:14px system-ui;margin:1rem;max-width:50rem}#log div{margin:.3rem 0;white-space:pre-wrap}
.needs_you{background:#fee;padding:.3rem}.tool{color:#666}.result{color:#090}</style>
<h1>Overseer</h1><div id=log></div><form id=f><input id=t size=60 autofocus><button>Send</button></form>
<script>
const log=document.getElementById('log');
new EventSource('stream').onmessage=e=>{const m=JSON.parse(e.data),d=document.createElement('div');d.className=m.kind;
d.textContent=m.at+' '+m.kind+': '+(m.text||m.why&&(m.why+' - '+m.tool)||m.name&&(m.name+' '+JSON.stringify(m.input))||JSON.stringify(m));log.append(d)};
f.onsubmit=e=>{e.preventDefault();fetch('chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t.value})});t.value=''};
</script>"""


def http_handler(loop, inbox, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            # Rejecting foreign Host headers blocks DNS-rebinding pages, as kanvas.py does.
            if (self.headers.get("Host") or "") in hosts:
                return True
            self._json({"error": "Host not allowed"}, 403)
            return False

        def do_GET(self):
            if not self._host_ok():
                return
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGE)))
                self.end_headers()
                return self.wfile.write(PAGE)
            if self.path == "/needs-you":
                spend = kanvas.spend_today(board_path)
                spend["cap"] = kanvas.daily_cap(kanvas.load_board(board_path), spend)
                return self._json({"items": needs_you.items(), "spend": spend})
            if self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                q = queue.Queue()
                subscribers.append(q)
                try:
                    while True:
                        try:
                            line = q.get(timeout=15)
                            self.wfile.write(f"data: {line}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    subscribers.remove(q)
                return
            self._json({"error": "Not found"}, 404)

        def tell(self, text):
            asyncio.run_coroutine_threadsafe(inbox.put(text), loop)

        def do_POST(self):
            # JSON only, so another site's form cannot post here without a CORS preflight.
            if not self._host_ok():
                return
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json({"error": "Expected JSON"}, 400)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= 64 * 1024:
                    raise ValueError("bad length")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("not an object")
            except ValueError:
                return self._json({"error": "Expected a JSON object, at most 64 KB"}, 400)
            reason = str(body.get("reason") or "").strip()
            if self.path == "/chat":
                text = str(body.get("text", "")).strip()
                if not text:
                    return self._json({"error": "Empty message"}, 400)
                self.tell(text)
                return self._json({"queued": True})
            numbered = re.fullmatch(r"/needs-you/([0-9]+)", self.path)
            if numbered:
                if body.get("answer") not in ("yes", "no"):
                    return self._json({"error": "Expected answer yes or no"}, 400)
                try:
                    item = needs_you.answer(int(numbered.group(1)), body["answer"] == "yes", reason)
                except KeyError as e:
                    return self._json({"error": f"No item {e}"}, 404)
                except ValueError as e:
                    return self._json({"error": str(e)}, 409)
                publish("needs_you_answer", **item)
                text = answer_message(item)
                if text:
                    self.tell(text)
                return self._json(item)
            if self.path == "/overturn":
                task = str(body.get("task") or "").strip()
                if not task:
                    return self._json({"error": "Expected the task whose decision to overturn"}, 400)
                publish("overturn", task=task, text=reason)
                self.tell(f"Needs you: the human overturns your decision on {task}. Undo it where you can, note on "
                          f"the card what you changed, and do not decide it that way again. Their reason: "
                          f"{reason or 'none given'}")
                return self._json({"queued": True})
            self._json({"error": "Not found"}, 404)
    return Handler


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default=None, help="kanvas.json; default: found from the current folder as the CLI does")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--budget", type=float, default=1.0,
                    help="max_budget_usd for the session when the board sets no daily_cap_usd (spike safety cap)")
    ap.add_argument("--ask-rule", help="spike only: add this permissions.ask rule, e.g. 'Bash(date:*)'")
    ap.add_argument("--say", help="send this first message, then keep running")
    ap.add_argument("--resume", help="session id of the conversation to carry on (kanvas serve --overseer passes it)")
    args = ap.parse_args()
    # It runs on the human's Claude login: a stray key must not bill an account by surprise. The init event's
    # api_key_source shows which one it used.
    os.environ.pop("ANTHROPIC_API_KEY", None)
    global board_path, needs_you
    board_path = args.board or gates.kanvas.find_board(os.getcwd())
    if not board_path or not os.path.isfile(board_path):
        sys.exit("No kanvas.json found here or above; pass --board PATH.")
    # The board's daily cap replaces the per-session spike budget, so two caps never disagree.
    budget = None if kanvas.daily_cap(kanvas.load_board(board_path), {}) else args.budget
    needs_you = needs.Queue(gates.kanvas.overseer_needs_you(board_path))
    inbox = asyncio.Queue()
    for item in needs_you.approved():  # a Yes given while the sidecar was down, or before it could act
        text = answer_message(item)
        if text:
            await inbox.put(text)
    loop = asyncio.get_running_loop()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), http_handler(loop, inbox, args.port))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Overseer for {board_path} at http://127.0.0.1:{args.port}/", file=sys.stderr, flush=True)
    if args.say:
        await inbox.put(args.say)
    await asyncio.gather(run_session(board_path, inbox, budget,
                                     json.dumps({"permissions": {"ask": [args.ask_rule]}}) if args.ask_rule else None,
                                     args.resume), watch_board(board_path, inbox))


if __name__ == "__main__":
    asyncio.run(main())
