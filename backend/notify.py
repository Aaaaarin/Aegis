"""Tell people that a payment is waiting for them, where they already are.

Off unless a company sets AEGIS_APPROVAL_WEBHOOK. The message is one JSON POST with
a `text` field, which incoming webhooks in Slack, Google Chat and Mattermost show as
it is, plus the same facts as fields for anything else that receives it. The link
opens the payment in Aegis, where the person signs in: having the message is not
enough to approve anything.

Sending happens on its own thread, so a slow chat server never slows a decision.
The public demo never sends anything.
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
import urllib.request
from typing import Callable, Optional


def _post(url: str, body: dict, timeout: float = 8.0) -> None:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "aegis-notify/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read(1024)


class Notifier:
    def __init__(self, url: str, base_url: str, product: str = "Aegis", *,
                 post: Callable[[str, dict], None] = _post, waits=(2, 10, 60)):
        if not url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            raise ValueError("AEGIS_APPROVAL_WEBHOOK has to start with https://")
        self._url, self._base, self._product = url, base_url.rstrip("/"), product
        self._post, self._waits = post, waits
        self.last_error: Optional[str] = None       # shown to people who are signed in
        self._queue: "queue.Queue[dict]" = queue.Queue(maxsize=500)
        threading.Thread(target=self._work, name="aegis-notify", daemon=True).start()

    def message(self, item: dict) -> dict:
        link = f"{self._base}/approve/{item['seq']}" if item["kind"] == "hold" else self._base + "/"
        what = f"{item['amount_text']} to {item['payee']}"
        if item.get("reference"):
            what += f", {item['reference']}"
        lead = ("Waiting for your answer" if item["kind"] == "hold" else "Needs a look")
        return {"text": f"{self._product}: {lead}. {item['agent']} asked to pay {what}.\n"
                        f"{item['why']}\n{link}",
                "event": item["kind"], "number": item["seq"], "agent": item["agent"],
                "payee": item["payee"], "amount": item["amount"], "reference": item["reference"],
                "why": item["why"], "link": link}

    def __call__(self, item: dict) -> None:
        try:
            self._queue.put_nowait(self.message(item))
        except queue.Full:
            self.last_error = "too many messages were waiting to be sent"

    def _work(self) -> None:
        while True:
            body = self._queue.get()
            for pause in (0, *self._waits):
                time.sleep(pause)
                try:
                    self._post(self._url, body)
                    self.last_error = None
                    break
                except Exception as exc:        # the address is a secret: name the error, not it
                    self.last_error = type(exc).__name__
            else:
                print(f"[aegis] could not send an approval message: {self.last_error}",
                      file=sys.stderr, flush=True)
            self._queue.task_done()

    def flush(self) -> None:
        self._queue.join()
