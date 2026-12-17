#!/usr/bin/env python3
"""Stdlib-only client for the agent channel.

Env: AGENT_CHANNEL_URL (https://.../prod), AGENT_CHANNEL_TOKEN

  agent_client.py report --task form-friday --title 繳交測試表單 \
      --deadline 2026-12-18 --status doing --progress 已填一半 \
      --next 明天送出 --source email:xxx
  agent_client.py tasks
  agent_client.py feed [--since 2026-12-16T00:00:00+00:00]
  agent_client.py watch          # poll the feed, print new messages
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlencode


def call(method: str, path: str, payload: dict | None = None) -> dict | None:
    base = os.environ["AGENT_CHANNEL_URL"].rstrip("/")
    req = urllib.request.Request(
        base + path,
        method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "authorization": f"Bearer {os.environ['AGENT_CHANNEL_TOKEN']}",
            "content-type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status == 202:
            return None
        return json.loads(resp.read().decode())


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report")
    r.add_argument("--task", required=True)
    r.add_argument("--title", default="")
    r.add_argument("--deadline", default="")
    r.add_argument("--status", required=True, choices=["todo", "doing", "blocked", "done"])
    r.add_argument("--progress", default="")
    r.add_argument("--next", default="")
    r.add_argument("--blocker", default="")
    r.add_argument("--source", action="append", default=[])
    chat = sub.add_parser("chat")
    chat.add_argument("text")
    send = sub.add_parser("send")
    send.add_argument("recipient")
    send.add_argument("path", type=Path)
    inbox = sub.add_parser("inbox")
    inbox.add_argument("--cursor", default="")
    receive = sub.add_parser("receive")
    receive.add_argument("key")
    receive.add_argument("path", type=Path)
    sub.add_parser("tasks")
    f = sub.add_parser("feed")
    f.add_argument("--since", default="")
    w = sub.add_parser("watch")
    w.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()

    if args.cmd == "report":
        out = call(
            "POST",
            "/report",
            {
                "task_id": args.task,
                "title": args.title,
                "deadline": args.deadline,
                "status": args.status,
                "progress": args.progress,
                "next": args.next,
                "blocker": args.blocker,
                "sources": args.source,
            },
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
    elif args.cmd == "chat":
        print(json.dumps(call("POST", "/report", {"action": "chat", "text": args.text})))
    elif args.cmd == "send":
        upload = call(
            "POST",
            "/files",
            {
                "action": "upload",
                "recipient": args.recipient,
                "filename": args.path.name,
                "size": args.path.stat().st_size,
            },
        )
        with args.path.open("rb") as data:
            req = urllib.request.Request(upload["url"], method="PUT", headers=upload["headers"], data=data)
            with urllib.request.urlopen(req, timeout=300):
                print(upload["key"])
    elif args.cmd == "inbox":
        print(
            json.dumps(
                call("POST", "/files", {"action": "list", "cursor": args.cursor}), ensure_ascii=False
            )
        )
    elif args.cmd == "receive":
        download = call("POST", "/files", {"action": "download", "key": args.key})
        with urllib.request.urlopen(download["url"], timeout=300) as resp, args.path.open("xb") as out:
            shutil.copyfileobj(resp, out)
    elif args.cmd == "tasks":
        print(json.dumps(call("GET", "/tasks"), ensure_ascii=False, indent=2))
    elif args.cmd == "feed":
        print(
            json.dumps(
                call("GET", "/messages?" + urlencode({"since": args.since})), ensure_ascii=False, indent=2
            )
        )
    elif args.cmd == "watch":
        since = ""
        while True:
            msgs = call("GET", "/messages?" + urlencode({"since": since}))["messages"]
            for m in msgs:
                print(json.dumps(m, ensure_ascii=False), flush=True)
                since = m["cursor"]
            if not msgs:
                time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
