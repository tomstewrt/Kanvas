"""The overseer's saved Needs-you queue, standard library only.

A tool call that is the human's waits here instead of running. The call itself is refused at once, so the overseer
carries on with other work; the human's Yes lets that exact call through once when the overseer makes it again, and
their No tells the overseer why not. The queue is a JSON file, so it survives a restart of the sidecar.
"""

import json
import os
import threading
import time

WAITING, APPROVED, RAN, REFUSED, EXPIRED = "waiting", "approved", "ran", "refused", "expired"
APPROVAL_TTL = 3600  # seconds a Yes stays good for: an old Yes must not let a call through days later


def key(tool, inp):
    """What makes two calls the same call: for Bash only the command, as its description and timeout change nothing."""
    if tool == "Bash":
        inp = {"command": inp.get("command")}
    return json.dumps([tool, inp], sort_keys=True)


class Queue:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()  # the HTTP threads and the session's event loop both use it
        try:
            with open(path, encoding="utf-8") as f:
                items = json.load(f)["items"]
            if not all(isinstance(i, dict) and isinstance(i.get("id"), int) and isinstance(i.get("status"), str)
                       and "tool" in i and "input" in i for i in items):
                raise ValueError("not a list of items")
            self._items = items
        except FileNotFoundError:
            self._items = []
        except (OSError, ValueError, KeyError, TypeError):
            try:
                os.replace(path, path + ".bad")  # kept for a look, not overwritten
            except OSError:
                pass
            self._items = []

    def _save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"items": self._items}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def _expire(self):
        """Under the lock: a Yes the overseer did not act on within the hour lapses."""
        old = [i for i in self._items if i["status"] == APPROVED and time.time() - i.get("answered_at", 0) > APPROVAL_TTL]
        for i in old:
            i["status"] = EXPIRED
        if old:
            self._save()

    def items(self):
        with self.lock:
            self._expire()
            return [dict(i) for i in self._items]

    def approved(self):
        return [i for i in self.items() if i["status"] == APPROVED]

    def add(self, tool, inp, why, reason, recommend="yes"):
        """Queues a call, or returns the one already waiting for the same call. Returns (item, whether it is new)."""
        k = key(tool, inp)
        with self.lock:
            self._expire()
            for i in self._items:
                if i["status"] in (WAITING, APPROVED) and key(i["tool"], i["input"]) == k:
                    return dict(i), False
            item = {"id": max((i["id"] for i in self._items), default=0) + 1, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "tool": tool, "input": inp, "why": why, "recommend": recommend, "reason": reason,
                    "status": WAITING}
            self._items.append(item)
            self._save()
            return dict(item), True

    def answer(self, id, yes, reason=""):
        """The human's answer to a waiting item. KeyError for an unknown id, ValueError for one already answered."""
        with self.lock:
            item = next((i for i in self._items if i["id"] == id), None)
            if item is None:
                raise KeyError(id)
            if item["status"] != WAITING:
                raise ValueError(f"Item {id} is already {item['status']}")
            item.update(status=APPROVED if yes else REFUSED, answer=reason,
                        answered=time.strftime("%Y-%m-%d %H:%M:%S"), answered_at=time.time())
            self._save()
            return dict(item)

    def take(self, tool, inp):
        """True once for a call the human said Yes to, which then counts as run."""
        k = key(tool, inp)
        with self.lock:
            self._expire()
            for i in self._items:
                if i["status"] == APPROVED and key(i["tool"], i["input"]) == k:
                    i["status"] = RAN
                    self._save()
                    return True
            return False
