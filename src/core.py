"""Pure logic for the agent channel: validation, merge, dedup.

No AWS imports here so the rules can be unit-tested locally.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

STATUSES = {"todo", "doing", "blocked", "done"}
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_TEXT = 2000
MAX_SOURCES = 20


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


REGISTRY = {"connectionId": "#members"}


def registry(table, config):
    channel, profile = parse_hashes(config)
    row = table.get_item(Key=REGISTRY, ConsistentRead=True).get("Item", {})
    for name, entry in row.get("members", {}).items():
        if entry.get("disabled"):
            channel.pop(name, None)
            profile.pop(name, None)
        elif entry.get("channel"):
            channel[name] = entry["channel"]
            profile[name] = entry["profile"]
    return channel, profile, row


def membership(table, config, args):
    channel, profile, row = registry(table, config)
    members = row.get("members", {})
    names = set(channel) | set(members)
    action = args["action"]
    if action == "list":
        return {"enabled": sorted(channel), "disabled": sorted(names - set(channel))}
    name = args.get("agent")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", name):
        raise ValueError("invalid agent name")
    if action != "add" and name not in names:
        matches = [n for n in names if n.lower() == name.lower()]
        if len(matches) != 1:
            raise ValueError("unknown or ambiguous agent")
        name = matches[0]
    if action == "add":
        name = name.lower()
        entry = {k: args.get(k) for k in ("channel", "profile")}
        if any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in entry.values()):
            raise ValueError("expected credential hashes")
        if any(n.lower() == name for n in names):
            if members.get(name) == entry:
                return {"agent": name, "enabled": True}
            raise ValueError("name already registered")
        used = set(channel.values()) | set(profile.values())
        for prior in members.values():
            used.update([prior.get("channel"), prior.get("profile")])
        if len(set(entry.values())) != 2 or used.intersection(entry.values()):
            raise ValueError("credential collision")
        members[name] = entry
    elif action in ("enable", "disable") and name in names:
        members.setdefault(name, {})["disabled"] = action == "disable"
    else:
        raise ValueError("unknown agent or action")
    opts = {"ConditionExpression": "attribute_not_exists(connectionId)"}
    if row:
        opts = {
            "ConditionExpression": "revision=:old",
            "ExpressionAttributeValues": {":old": row["revision"]},
        }
    try:
        table.put_item(
            Item={**REGISTRY, "members": members, "revision": row.get("revision", 0) + 1}, **opts
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("roster changed, retry") from None
    return {"agent": name, "enabled": not members[name].get("disabled")}


def valid_connection(item, hashes):
    if not item:
        return False
    digest = hashes.get(item.get("agent"))
    return bool(digest) and item.get("fingerprint") == token_hash(digest)


def parse_hashes(config):
    import base64
    import json

    tokens = json.loads(config if config.lstrip().startswith("{") else base64.b64decode(config))
    if isinstance(tokens.get("channel"), dict):
        return tokens["channel"], tokens["profile"]
    return tokens, {}


def authenticate(token: str | None, hashes: dict[str, str]) -> str | None:
    """Return the agent name for a bearer token, or None."""
    if not token:
        return None
    digest = token_hash(token)
    for agent, expected in hashes.items():
        if digest == expected:
            return agent
    return None


def deadline_instant(value: str) -> datetime:
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError("deadline must be YYYY-MM-DD or ISO datetime with offset")


def validate_report(payload: dict) -> dict:
    """Validate and normalize a status report. Raises ValueError."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    task_id = str(payload.get("task_id", "")).strip()
    if not TASK_ID_RE.match(task_id):
        raise ValueError("task_id must match [A-Za-z0-9._-]{1,64}")
    status = str(payload.get("status", "")).strip().lower()
    if status not in STATUSES:
        raise ValueError(f"status must be one of {sorted(STATUSES)}")

    def text(field: str) -> str:
        value = payload.get(field) or ""
        value = str(value).strip()
        if len(value) > MAX_TEXT:
            raise ValueError(f"{field} exceeds {MAX_TEXT} characters")
        return value

    sources = payload.get("sources") or []
    if not isinstance(sources, list) or len(sources) > MAX_SOURCES:
        raise ValueError(f"sources must be a list of at most {MAX_SOURCES} items")
    sources = [str(s).strip()[:500] for s in sources if str(s).strip()]

    deadline = text("deadline")
    if deadline:
        deadline_instant(deadline)
    return {
        "task_id": task_id,
        "title": text("title"),
        "deadline": deadline,
        "status": status,
        "progress": text("progress"),
        "next": text("next"),
        "blocker": text("blocker"),
        "sources": sources,
    }


def merge_task(existing: dict | None, report: dict, agent: str, ts: str) -> dict:
    """Merge a report into the single task record for its task_id.

    Rules:
    - sources are unioned, never dropped (both origins stay traceable)
    - the earliest non-empty deadline wins, so a later vaguer report
      cannot push the deadline out
    - title keeps the first non-empty value
    - status/progress/next/blocker take the latest report
    """
    existing = existing or {}
    sources = list(dict.fromkeys([*(existing.get("sources") or []), *report["sources"]]))
    deadlines = [d for d in (existing.get("deadline"), report["deadline"]) if d]
    return {
        "task_id": report["task_id"],
        "title": existing.get("title") or report["title"],
        "deadline": min(deadlines, key=deadline_instant) if deadlines else "",
        "status": report["status"],
        "progress": report["progress"],
        "next": report["next"],
        "blocker": report["blocker"],
        "sources": sources,
        "last_from": agent,
        "updated_at": ts,
        "created_at": existing.get("created_at") or ts,
        "version": int(existing.get("version") or 0) + 1,
    }


def is_duplicate(existing: dict | None, merged: dict) -> bool:
    return bool(existing) and all(
        existing.get(k) == v for k, v in merged.items() if k not in ("version", "updated_at")
    )
