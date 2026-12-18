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
                              PermissionResultDeny, ResultMessage, SystemMessage, TextBlock, ToolUseBlock,
                              create_sdk_mcp_server, tool)

import gates
import needs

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
spend = {"day": time.strftime("%Y-%m-%d"), "usd": 0.0, "turns": 0}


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


def answer_message(item):
    what = f"item {item['id']} ({item['why']}: {item['tool']} {json.dumps(item['input'], ensure_ascii=False)[:300]})"
    if item["status"] == needs.APPROVED:
        return f"Needs you: the human said Yes to {what}. Make exactly that call again now." + (
            f" They added: {item['answer']}" if item.get("answer") else "")
    return f"Needs you: the human said No to {what}. Do not make it. Their reason: {item.get('answer') or 'none given'}"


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
        elif isinstance(msg, ResultMessage):
            today = time.strftime("%Y-%m-%d")
            if spend["day"] != today:
                spend.update(day=today, usd=0.0, turns=0)
            # total_cost_usd is the session's running total, not this turn's.
            cost = 0.0
            if msg.total_cost_usd is not None:
                cost = msg.total_cost_usd - spend.get("session_total", 0)
                spend["session_total"] = msg.total_cost_usd
            spend["usd"] += cost
            spend["turns"] += 1
            if msg.is_error or msg.subtype != "success":
                publish("error", text=f"turn ended with {msg.subtype}")
            publish("result", turn_usd=round(cost, 4), session_usd=msg.total_cost_usd, duration_ms=msg.duration_ms,
                    usage=msg.usage, spend_today=round(spend["usd"], 4))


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
        if events:
            await inbox.put("Board events:\n" + "\n".join(f"- {e}" for e in events))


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
                self.tell(answer_message(item))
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
    ap.add_argument("--budget", type=float, default=1.0, help="max_budget_usd for the session (spike safety cap)")
    ap.add_argument("--ask-rule", help="spike only: add this permissions.ask rule, e.g. 'Bash(date:*)'")
    ap.add_argument("--say", help="send this first message, then keep running")
    ap.add_argument("--resume", help="session id of the conversation to carry on (kanvas serve --overseer passes it)")
    args = ap.parse_args()
    # It runs on the human's Claude login: a stray key must not bill an account by surprise. The init event's
    # api_key_source shows which one it used.
    os.environ.pop("ANTHROPIC_API_KEY", None)
    board_path = args.board or gates.kanvas.find_board(os.getcwd())
    if not board_path or not os.path.isfile(board_path):
        sys.exit("No kanvas.json found here or above; pass --board PATH.")
    global needs_you
    needs_you = needs.Queue(gates.kanvas.overseer_needs_you(board_path))
    inbox = asyncio.Queue()
    for item in needs_you.approved():  # a Yes given while the sidecar was down, or before it could act
        await inbox.put(answer_message(item))
    loop = asyncio.get_running_loop()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), http_handler(loop, inbox, args.port))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Overseer for {board_path} at http://127.0.0.1:{args.port}/", file=sys.stderr, flush=True)
    if args.say:
        await inbox.put(args.say)
    await asyncio.gather(run_session(board_path, inbox, args.budget,
                                     json.dumps({"permissions": {"ask": [args.ask_rule]}}) if args.ask_rule else None,
                                     args.resume), watch_board(board_path, inbox))


if __name__ == "__main__":
    asyncio.run(main())
