#!/usr/bin/env python3
"""An MCP server that lets an agent ask for payments, and never lets it make one.

One file, no dependencies. Give it to any agent that speaks MCP over stdio:

    AEGIS_URL     where Aegis is, for example https://your-aegis/sandbox
    AEGIS_KEY     this agent's key. It can ask. It can't pay.
    AEGIS_ACTION  what this agent does (default payment.initiate)
    AEGIS_PAY_COMMAND  optional: your own program that makes one payment

The agent gets tools to ask for a payment, to see who it may pay, and to follow up
one that waited for a person. It never gets a payment key.

Without AEGIS_PAY_COMMAND, the payments that pass are made by Aegis, which only the
public sandbox or a copy with RazorpayX test keys can do. With it, Aegis only checks,
and this server runs your program for each yes, with the payment as JSON on its input:
{"payee", "account", "amount", "reference", "action"}. Exit code 0 means it was paid,
and the first line it prints is kept as the payment's id. The account is the one on
file, never one the agent chose.

If Aegis can't be reached, the answer is no.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

URL = os.environ.get("AEGIS_URL", "").rstrip("/")
KEY = os.environ.get("AEGIS_KEY", "")
ACTION = os.environ.get("AEGIS_ACTION", "payment.initiate")
PAY = shlex.split(os.environ.get("AEGIS_PAY_COMMAND", ""))
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

TOOLS = [{
    "name": "request_payment",
    "description": ("Ask for one payment. It is checked against the company's rules first, so "
                    "the answer can be paid, refused, or waiting for a person. Don't retry a "
                    "refused payment with small changes; report the reason instead."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "payee": {"type": "string", "description": "Who to pay, exactly as list_payees spells it"},
            "amount": {"type": "number", "description": "Amount in rupees"},
            "reference": {"type": "string", "description": "Invoice, order or payslip number"},
            "account": {"type": "string", "description": "Account number, if the document gives one"},
        },
        "required": ["payee", "amount", "reference"],
    },
}, {
    "name": "list_payees",
    "description": "The names this agent may pay. Anyone else is refused.",
    "inputSchema": {"type": "object", "properties": {}},
}, {
    "name": "check_payment",
    "description": ("Follow up a payment that was waiting for a person. If they said yes, it is "
                    "paid now and the answer says so."),
    "inputSchema": {"type": "object", "required": ["number"], "properties": {
        "number": {"type": "integer", "description": "The number request_payment gave"}}},
}]


def send(method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        URL + path, data=json.dumps(body).encode() if body is not None else None, method=method,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                 "User-Agent": "aegis-mcp/0.2.0"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read()).get("error")
        except (ValueError, AttributeError):
            detail = None
        return {"outcome": "DENY", "message": f"Not allowed: {detail or error.code}"}
    except (OSError, ValueError) as error:
        return {"outcome": "DENY", "message": f"Not allowed: can't reach Aegis ({type(error).__name__})"}


def say(text: str, bad: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": bad}


def pay(seq: int, asked: dict, account: str | None) -> dict:
    """Run the company's own payment program, then tell Aegis how it went."""
    order = {"payee": asked["payee"], "account": account, "amount": asked["amount"],
             "reference": asked["reference"], "action": ACTION}
    try:
        done = subprocess.run(PAY, input=json.dumps(order), capture_output=True, text=True, timeout=120)
        ok, note = done.returncode == 0, (done.stdout.strip().splitlines() or [""])[0][:120]
    except (OSError, subprocess.SubprocessError) as error:
        ok, note = False, type(error).__name__
    send("POST", f"/v1/decision/{seq}/result", {"ok": ok, "note": note if ok else note or "it failed"})
    if ok:
        return say(f"Paid {asked['payee']}." + (f" Payment id: {note}." if note else ""))
    return say("It was allowed, but the payment didn't go through. A person has to look before "
               "it's asked for again.", True)


waiting: dict[int, dict] = {}            # what each held payment was, until it is answered


def request_payment(args: dict) -> dict:
    metadata = {"reference": str(args.get("reference", ""))}
    if args.get("account"):
        metadata["destination"] = str(args["account"])
    asked = {"payee": args.get("payee"), "amount": args.get("amount", 0),
             "reference": metadata["reference"]}
    answer = send("POST", "/v1/agent/action", {
        "action": ACTION, "amount": asked["amount"], "counterparty": asked["payee"],
        "check_only": bool(PAY), "request_id": uuid.uuid4().hex, "metadata": metadata})
    outcome, message, seq = answer.get("outcome"), answer.get("message", ""), answer.get("seq")
    if outcome == "HOLD":
        waiting[seq] = asked
        return say(f"Waiting for a person, number {seq}. {message}")
    if outcome != "ALLOW":
        return say(f"Refused. {message}", True)
    if PAY:
        if answer.get("check_only") is not True:
            return say("This Aegis is too old for AEGIS_PAY_COMMAND.", True)
        return pay(seq, asked, answer.get("account"))
    if not answer.get("sent"):
        return say(f"Allowed, but not sent. {message}", True)
    return say(f"{message} Payment id: {answer['payment']['id']}.")


def check_payment(args: dict) -> dict:
    seq = args.get("number")
    if not isinstance(seq, int):
        return say("Give the number that request_payment gave.", True)
    found = send("GET", f"/v1/decision/{seq}")
    if "status" not in found:
        return say(found.get("message", "Not found."), True)
    if not found["final"]:
        return say("Still waiting for a person.")
    if not found["allowed"]:
        return say("They said no, or nobody answered in time. It wasn't paid.", True)
    if not PAY:
        return say("They said yes, and Aegis paid it.")
    if seq not in waiting:
        return say("They said yes, but this server was restarted since it was asked for. A person "
                   "has to look at it in Aegis.", True)
    claim = send("POST", f"/v1/decision/{seq}/claim", {})
    if claim.get("ok") is not True:
        return say("This one has already been picked up, or payments are stopped.", True)
    return pay(seq, waiting.pop(seq), claim.get("account"))


def list_payees(_args: dict) -> dict:
    found = send("GET", "/v1/payees")
    if "payees" not in found:
        return say(found.get("message", "Not found."), True)
    return say("\n".join(found["payees"]) or "Nobody is on the list yet.")


def call(params: dict) -> dict:
    tool = {"request_payment": request_payment, "check_payment": check_payment,
            "list_payees": list_payees}.get(params.get("name"))
    return tool(params.get("arguments") or {}) if tool else say("Unknown tool", True)


def handle(message: dict):
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return {"protocolVersion": wanted if wanted in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "aegis-payments", "version": "0.2.0"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return call(params)
    if method == "ping":
        return {}
    raise LookupError(method)


def main() -> None:
    if not URL or not KEY:
        sys.exit("Set AEGIS_URL and AEGIS_KEY first.")
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue                     # a notification needs no answer
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            reply["result"] = handle(message)
        except LookupError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except Exception as error:       # one bad call must not end the session
            reply["error"] = {"code": -32603, "message": type(error).__name__}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
