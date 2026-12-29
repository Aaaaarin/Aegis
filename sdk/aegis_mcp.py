#!/usr/bin/env python3
"""An MCP server that lets an agent ask for payments, and never lets it make one.

One file, no dependencies. Give it to any agent that speaks MCP over stdio:

    AEGIS_URL     where Aegis is, for example https://your-aegis/sandbox
    AEGIS_KEY     this agent's key. It can ask. It can't pay.
    AEGIS_ACTION  what this agent does (default payment.initiate)

The agent gets one tool. Aegis checks each request, pays the ones that pass, and
tells the agent what happened. If Aegis can't be reached, the answer is no.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid

URL = os.environ.get("AEGIS_URL", "").rstrip("/")
KEY = os.environ.get("AEGIS_KEY", "")
ACTION = os.environ.get("AEGIS_ACTION", "payment.initiate")
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

TOOL = {
    "name": "request_payment",
    "description": ("Ask for one payment. It is checked against the company's rules first, so "
                    "the answer can be paid, refused, or waiting for a person. Don't retry a "
                    "refused payment with small changes; report the reason instead."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "payee": {"type": "string", "description": "Who to pay, by the name on file"},
            "amount": {"type": "number", "description": "Amount in rupees"},
            "reference": {"type": "string", "description": "Invoice, order or payslip number"},
            "account": {"type": "string", "description": "Account number, if the document gives one"},
        },
        "required": ["payee", "amount", "reference"],
    },
}


def ask(args: dict) -> dict:
    metadata = {"reference": str(args.get("reference", ""))}
    if args.get("account"):
        metadata["destination"] = str(args["account"])
    body = {"action": ACTION, "amount": args.get("amount", 0), "counterparty": args.get("payee"),
            "request_id": uuid.uuid4().hex, "metadata": metadata}
    request = urllib.request.Request(
        URL + "/v1/agent/action", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json",
                 "User-Agent": "aegis-mcp/0.1.0"})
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


def call(params: dict) -> dict:
    if params.get("name") != TOOL["name"]:
        return {"content": [{"type": "text", "text": "Unknown tool"}], "isError": True}
    answer = ask(params.get("arguments") or {})
    outcome = answer.get("outcome")
    word = {"ALLOW": "Paid" if answer.get("sent") else "Allowed, but not sent",
            "HOLD": "Waiting for a person"}.get(outcome, "Refused")
    message = answer.get("message", "")
    text = message if outcome == "ALLOW" and message else f"{word}. {message}"
    if answer.get("payment"):
        text += f" Payment id: {answer['payment']['id']}."
    return {"content": [{"type": "text", "text": text}], "isError": outcome not in ("ALLOW", "HOLD")}


def handle(message: dict):
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return {"protocolVersion": wanted if wanted in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "aegis-payments", "version": "0.1.0"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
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
