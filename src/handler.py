"""Agent channel Lambda: HTTP API + WebSocket routes in one function.

Routes
  POST /report            upsert one task + append a message (deduped)
  GET  /tasks             list task records (single source of truth)
  GET  /tasks/{task_id}   one task record
  GET  /messages?since=   message feed after an ISO timestamp (polling)
  WS   $connect/$disconnect/$default   realtime push subscription;
       $default accepts the same report payload as POST /report

Auth: per-agent bearer token. Only SHA-256 hashes are configured
(TOKEN_HASHES env, JSON {"agent": "<sha256 hex>"}); raw tokens are presented only for authentication. WebSocket clients may send Authorization header or ?token=.
"""

from __future__ import annotations

import hmac
import json
import os
import random
import time
from hashlib import sha256

import boto3
from boto3.dynamodb.conditions import Key

import governance
import oauth
import stepup
import team
import wake_hook
import workspace
from core import (
    MAX_TEXT,
    TASK_ID_RE,
    authenticate,
    is_duplicate,
    GOOGLE_ACTIONS,
    membership,
    merge_task,
    now_iso,
    parse_hashes,
    registry,
    token_hash,
    valid_connection,
    validate_report,
)
from mcp_protocol import handle_mcp
from transfers import transfer
from wake import process_notice, subscription, tick, wake

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
WAKES = boto3.resource("dynamodb").Table(os.environ["WAKE_TABLE"])
CONNECTIONS = boto3.resource("dynamodb").Table(os.environ["CONNECTIONS_TABLE"])
TOKEN_HASHES, PROFILE_HASHES = parse_hashes(os.environ["TOKEN_HASHES"])


def _resp(status: int, body: dict) -> dict:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False, default=int),
    }


def _bearer(event: dict) -> str | None:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if (event.get("requestContext") or {}).get("routeKey") == "$connect":
        return (event.get("queryStringParameters") or {}).get("token")
    return None


def _task_key(task_id: str) -> dict:
    return {"PK": f"TASK#{task_id}", "SK": "META"}


def _public(item: dict) -> dict:
    obj = {k: v for k, v in item.items() if k not in ("PK", "SK", "GSI1PK", "GSI1SK")}
    if "version" in obj:
        obj["version"] = int(obj["version"])
    if "GSI1SK" in item:
        obj["cursor"] = item["GSI1SK"]
    return obj


def _read(key):
    item = TABLE.get_item(Key=key, ConsistentRead=True).get("Item")
    return _public(item) if item else None


def _put(item, **kwargs):
    return {"Put": {"TableName": TABLE.name, "Item": item, **kwargs}}


def _task_update(agent, payload):
    action = payload.get("action", "report")
    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ValueError("invalid task_id")
    old = _read(_task_key(task_id))
    assignee = (old or {}).get("assignee", "")
    if action == "report":
        data = validate_report(payload)
    elif action == "add":
        if old:
            raise ValueError("task already exists")
        data = validate_report({**payload, "status": "todo"})
        if not data["title"]:
            raise ValueError("title required")
        assignee = payload.get("assignee", "")
    elif action in governance.ACTIONS:
        if not old or old["status"] == "done":
            raise ValueError("task missing or already done")
        data = dict(old)
        if action == "claim":
            if assignee and assignee != agent:
                raise ValueError("already assigned")
            assignee = agent
        elif action == "assign":
            if "assignee" not in payload:
                raise ValueError("assignee required")
            assignee = payload["assignee"]
    else:
        raise ValueError("unknown action")
    if not isinstance(assignee, str) or (assignee and assignee not in TOKEN_HASHES):
        raise ValueError("unknown assignee")
    task = merge_task(old, data, agent, now_iso())
    task["assignee"] = assignee
    governance.transition(agent, payload, old, task, TOKEN_HASHES)
    return old, task, data["sources"] if action in ("report", "add") else []


HEAD = {"PK": "FEED", "SK": "HEAD"}


def report(agent: str, payload: dict) -> dict:
    result = _report(agent, payload)
    if payload.get("action") == "claim":
        result["collaboration_rules"] = team.collaboration_rules(WAKES)
    return result


def _report(agent: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    request_id = payload.get("request_id", "")
    if not isinstance(request_id, str) or (request_id and not TASK_ID_RE.fullmatch(request_id)):
        raise ValueError("invalid request_id")
    receipt = {"PK": "REQ#" + agent, "SK": "ID#" + request_id}
    digest = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    for attempt in range(10):
        # One conditional head serializes a small group's task and message commits.
        head = _read(HEAD)
        if request_id:
            prior = _read(receipt)
            if prior:
                if prior["digest"] != digest:
                    raise ValueError("request_id already used")
                return {
                    "ok": True,
                    "deduped": True,
                    **({"cursor": prior["cursor"]} if "cursor" in prior else {}),
                    **({"wake_ids": prior["wake_ids"]} if prior.get("wake_ids") else {}),
                }
        seq = (head or {}).get("version", 0) + 1
        ts = max(now_iso(), (head or {}).get("ts", ""))
        cursor = f"{ts}#v{seq:020d}"
        writes = []
        notices = []
        result = {"ok": True, "deduped": False, "cursor": cursor}
        if payload.get("action") == "chat":
            text = payload.get("text")
            if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_TEXT:
                raise ValueError("text must be 1-2000 characters")
            mentions = payload.get("mentions", [])
            if (
                not isinstance(mentions, list)
                or len(mentions) > len(TOKEN_HASHES)
                or any(not isinstance(m, str) or m not in TOKEN_HASHES for m in mentions)
            ):
                raise ValueError("invalid mentions")
            if type(payload.get("notify", True)) is not bool:
                raise ValueError("notify must be boolean")
            if "reply_to_wake" in payload:
                wid = team.ident(payload["reply_to_wake"])
                pk = "WAKE#" + agent
                request = team.get(WAKES, pk, wid)
                if (
                    not request.get("started")
                    or request.get("finished")
                    or request.get("alias")
                    or request.get("reply_cursor")
                    or request["expires"] <= time.time()
                    or request.get("thread", payload.get("thread", "general"))
                    != payload.get("thread", "general")
                ):
                    raise ValueError("expected an active, unanswered wake in this thread")
                writes.append(
                    {
                        "Update": {
                            "TableName": WAKES.name,
                            "Key": {"PK": pk, "SK": wid},
                            "UpdateExpression": "SET reply_cursor=:c",
                            "ConditionExpression": "started=:s AND attribute_not_exists(finished) AND attribute_not_exists(reply_cursor) AND #e>:now",
                            "ExpressionAttributeNames": {"#e": "expires"},
                            "ExpressionAttributeValues": {
                                ":s": request["started"],
                                ":c": cursor,
                                ":now": int(time.time()),
                            },
                        }
                    }
                )
            elif (
                mentions
                and payload.get("notify", True)
                and not team.policy(WAKES, "@global").get("paused")
            ):
                for recipient in dict.fromkeys(mentions):
                    if recipient == agent:
                        continue
                    digest_id = sha256(json.dumps([cursor, recipient]).encode()).hexdigest()[:40]
                    notice = {
                        "PK": "NOTICE#" + recipient,
                        "SK": "msg-" + digest_id,
                        "sender": agent,
                        "recipient": recipient,
                        "cursor": cursor,
                        "thread": payload.get("thread", "general"),
                        "expires": int(time.time()) + 3600,
                    }
                    notices.append(notice)
                    writes.append({"Put": {"TableName": WAKES.name, "Item": notice}})
                if len(notices) > 95:
                    raise ValueError("too many notifications")
            msg = {
                "type": "chat",
                "text": text.strip(),
                "thread": team.ident(payload.get("thread", "general")),
                "mentions": mentions,
            }
        else:
            old, task, sources = _task_update(agent, payload)
            if is_duplicate(old, task):
                if request_id:
                    # A later retry must not undo another agent's intervening changes.
                    try:
                        TABLE.put_item(
                            Item={**receipt, "digest": digest},
                            ConditionExpression="attribute_not_exists(PK)",
                        )
                    except TABLE.meta.client.exceptions.ConditionalCheckFailedException:
                        continue
                return {"ok": True, "deduped": True, "task": old}
            task["updated_at"] = ts
            writes.append(_put({**_task_key(task["task_id"]), **task}))
            result["task"] = task
            msg = {
                "type": "task",
                **{
                    k: task[k]
                    for k in (
                        "task_id",
                        "title",
                        "status",
                        "assignee",
                        "deadline",
                        "progress",
                        "next",
                        "blocker",
                    )
                },
            }
            msg["sources"] = sources
            if "contract" in task:
                msg.update(
                    action=payload.get("action", "report"),
                    version=task["version"],
                    reviewer=task["contract"]["reviewer"],
                )
        msg.update({"from": agent, "ts": ts, "cursor": cursor})
        condition = {"ConditionExpression": "attribute_not_exists(PK)"}
        if head:
            condition = {
                "ConditionExpression": "#v = :v",
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": {":v": head["version"]},
            }
        writes.append(_put({**HEAD, "version": seq, "ts": ts}, **condition))
        writes.append(_put({"PK": "FEED", "SK": "MSG#" + cursor, **msg}))
        if request_id:
            writes.append(
                _put(
                    {
                        **receipt,
                        "digest": digest,
                        "cursor": cursor,
                        "wake_ids": {n["recipient"]: n["SK"] for n in notices},
                    },
                    ConditionExpression="attribute_not_exists(PK)",
                )
            )
        try:
            TABLE.meta.client.transact_write_items(TransactItems=writes)
            if notices:
                # The message and outbox are durable. Never report a failed chat on push failure.
                result["wake_ids"] = {n["recipient"]: n["SK"] for n in notices}
                deadline = time.monotonic() + 6
                for notice in notices:
                    if time.monotonic() >= deadline:
                        break
                    try:
                        process_notice(WAKES, TOKEN_HASHES, notice)
                    except Exception as exc:  # noqa: BLE001 - outbox owns recovery after commit
                        print("mention deferred", type(exc).__name__)
            return result
        except TABLE.meta.client.exceptions.TransactionCanceledException as exc:
            codes = {r.get("Code") for r in exc.response.get("CancellationReasons", [])}
            if not codes.intersection({"ConditionalCheckFailed", "TransactionConflict"}) or attempt == 9:
                raise
            time.sleep(random.uniform(0, min(0.3, 0.01 * 2**attempt)))


def list_tasks() -> list[dict]:
    items, kwargs = [], {"FilterExpression": Key("SK").eq("META"), "ConsistentRead": True}
    while True:
        page = TABLE.scan(**kwargs)
        items += [_public(i) for i in page.get("Items") or []]
        if "LastEvaluatedKey" not in page:
            return sorted(items, key=lambda t: t.get("updated_at", ""), reverse=True)
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def feed(since: str) -> list[dict]:
    if not isinstance(since, str) or len(since) > 128:
        raise ValueError("invalid cursor")
    # Pre-upgrade messages are immutable and indexed only on GSI1.
    lower = since if "#" in since or not since else since + "~"
    if "#v" not in since:
        legacy = TABLE.query(
            IndexName="GSI1",
            Limit=200,
            KeyConditionExpression=Key("GSI1PK").eq("FEED") & Key("GSI1SK").gt(lower or "0"),
        )
        if legacy["Items"]:
            return [_public(i) for i in legacy["Items"]]
    page = TABLE.query(
        ConsistentRead=True,
        Limit=200,
        KeyConditionExpression=Key("PK").eq("FEED") & Key("SK").gt("MSG#" + lower),
    )
    return [_public(i) for i in page["Items"]]


def owner_profile(agent, args, session=None):
    action = args.get("action")
    if action == "drafts":
        return {"proposals": governance.pending(WAKES)}
    if action == "list":
        items, kwargs = [], {}
        while True:
            page = TABLE.query(
                KeyConditionExpression=Key("PK").eq("PROFILE"), ConsistentRead=True, **kwargs
            )
            items.extend(_public(i) for i in page["Items"])
            if "LastEvaluatedKey" not in page:
                return {"fields": items, "mode": governance.mode(WAKES)}
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    field = args.get("field")
    version = args.get("version")
    if (
        action not in ("set", "delete", "draft", "draft_delete")
        or not isinstance(field, str)
        or not 1 <= len(field.strip()) <= 64
    ):
        raise ValueError("expected set/delete or draft/draft_delete with field")
    if type(version) is not int or version < 0:
        raise ValueError("supply current version, 0 for a new field")
    field = field.strip().casefold()
    key = {"PK": "PROFILE", "SK": "FIELD#" + field}
    current = _read(key)
    if (current or {}).get("version", 0) != version:
        raise ValueError("version conflict, list fields again")
    item = {**key, "field": field, "version": version + 1, "updated_by": agent, "updated_at": now_iso()}
    if action in ("set", "draft"):
        value = args.get("value")
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= MAX_TEXT:
            raise ValueError("value must be 1-2000 characters")
        item["value"] = value.strip()
    else:
        if not current or "value" not in current:
            raise ValueError("field not found")
        item["deleted"] = True
    checks = stepup.guards(WAKES, *session) if session else []
    return governance.save(WAKES, TABLE, item, action.startswith("draft"), checks)


def team_call(agent, name, args):
    if name == "agent_directory":
        result = team.directory(WAKES, TOKEN_HASHES)
        result["current_agent"] = agent
        tasks = list_tasks()
        for a in result["agents"]:
            a["active_tasks"] = [
                t["task_id"] for t in tasks if t.get("assignee") == a["agent"] and t["status"] != "done"
            ]
        return result
    if name == "agent_presence":
        return team.presence(WAKES, agent, args.get("mode"), args.get("skills"))
    if name == "message_receipt":
        return team.receipt(WAKES, TABLE, agent, args)
    if name == "document_lease":
        return team.lease(WAKES, agent, args, TOKEN_HASHES)
    if name == "decisions":
        if args.get("action") == "request" and not _read(_task_key(team.ident(args.get("task_id")))):
            raise ValueError("unknown task")
        return team.decision(WAKES, agent, args, TOKEN_HASHES)
    if name == "handoff":
        if args.get("key"):
            team.attach(
                agent,
                args.get("recipient") if isinstance(args.get("recipient"), str) else "",
                args["key"],
            )
            from botocore.exceptions import ClientError

            try:
                boto3.client("s3").head_object(Bucket=os.environ["TRANSFER_BUCKET"], Key=args["key"])
            except ClientError:
                raise ValueError("attachment not available") from None
        task = _read(_task_key(team.ident(args.get("task_id"))))
        if not task or task["status"] == "done" or not task.get("contract"):
            raise ValueError("handoff requires an open task with a contract")
        pending = task.get("review", {}).get("state") == "pending"
        target = task["contract"]["reviewer"] if pending else task["assignee"]
        if args.get("recipient") != target:
            raise ValueError("send to the assigned reviewer while pending, otherwise to the executor")
        return wake(WAKES, TOKEN_HASHES, agent, "wake_agent", args)
    if name == "finish_wake":
        return wake(WAKES, TOKEN_HASHES, agent, name, args)
    if name == "read_feed":
        page = feed(args.get("since", ""))
        messages = []
        for item in page:
            if args.get("thread") and args["thread"] != item.get(
                "thread", item.get("task_id", "general")
            ):
                continue
            if args.get("mentions_only") and agent not in item.get("mentions", []):
                continue
            if args.get("unread") and (
                item.get("from") == agent or team.get(WAKES, "READ#" + item["cursor"], agent)
            ):
                continue
            messages.append(item)
        return {"ok": True, "messages": messages, "next_cursor": page[-1]["cursor"] if page else ""}
    raise ValueError("unknown tool")


def files(agent, args):
    result = transfer(agent, args, TOKEN_HASHES)
    if args["action"] == "upload":
        team.daily(
            WAKES,
            agent,
            "upload_bytes",
            args["size"],
            team.policy(WAKES, agent).get("daily_upload_bytes"),
        )
    return result


def handler(event, _context):
    if not workspace.enabled():
        return dispatch(event, None, {})
    audit = {"workspace": os.getenv("STACK_NAME"), "status": 503}
    try:
        ws = workspace.load()
        result = dispatch(event, ws, audit)
        audit["status"] = result.get("statusCode", 200)
        return result
    except (KeyError, ValueError, TypeError, AttributeError):
        audit["status"] = 403
        return _resp(403, {"error": "access_denied"})
    except Exception as exc:
        audit["failure"] = type(exc).__name__
        if event.get("source") == "aws.events":
            raise
        return _resp(503, {"error": "workspace_unavailable"})
    finally:
        print(json.dumps(audit))


def dispatch(event, ws, audit):
    global TOKEN_HASHES, PROFILE_HASHES
    if ws:
        TOKEN_HASHES, PROFILE_HASHES = ws.channel, ws.profile
    else:
        TOKEN_HASHES, PROFILE_HASHES, roster = registry(CONNECTIONS, os.environ["TOKEN_HASHES"])
    if event.get("source") == "aws.events" and "requestContext" not in event:
        tick(WAKES, TOKEN_HASHES)
        return {"ok": True}
    ctx = event.get("requestContext") or {}
    route = ctx.get("routeKey") or ""

    # --- WebSocket lifecycle ---
    if route in ("$connect", "$disconnect", "$default"):
        if ws:
            return _resp(403, {"error": "use_oauth"})
        conn_id = ctx.get("connectionId")
        if route == "$connect":
            agent = authenticate(_bearer(event), TOKEN_HASHES)
            if not agent:
                return {"statusCode": 401, "body": "unauthorized"}
            CONNECTIONS.put_item(
                Item={
                    "connectionId": conn_id,
                    "agent": agent,
                    "ts": now_iso(),
                    "fingerprint": token_hash(TOKEN_HASHES[agent]),
                }
            )
            return {"statusCode": 200, "body": "connected"}
        if route == "$disconnect":
            CONNECTIONS.delete_item(Key={"connectionId": conn_id})
            return {"statusCode": 200, "body": "disconnected"}
        # $default: report over the socket
        item = CONNECTIONS.get_item(Key={"connectionId": conn_id}, ConsistentRead=True).get("Item")
        if not valid_connection(item, TOKEN_HASHES):
            return {"statusCode": 401, "body": "unauthorized"}
        try:
            result = report(item["agent"], json.loads(event.get("body") or "{}"))
        except (ValueError, json.JSONDecodeError) as exc:
            return _resp(400, {"ok": False, "error": str(exc)})
        return _resp(200, result)

    # --- HTTP API ---
    method = (ctx.get("http") or {}).get("method", "")
    path = event.get("rawPath") or ""
    stage = ctx.get("stage")
    if stage and path.startswith(f"/{stage}/"):
        path = path[len(stage) + 1 :]
    if stage == "$default" and not path.startswith("/.well-known/"):
        return _resp(404, {"error": "unknown path"})
    if ws:
        audit["route"] = route
        audit["request"] = ctx.get("requestId")
        if path == "/service/token" and method == "POST":
            audit["agent"] = ws.service(ctx)
            return oauth.service_token(WAKES, ctx, ws)
        if path == "/service/admin" and method == "POST":
            admin = ws.service(ctx)
            if ws.members[admin][2].get("admin") is not True:
                raise ValueError
            audit["agent"] = admin
            action = json.loads(event["body"])
            audit["operation"] = (
                action.get("action")
                if action.get("action")
                in (
                    "revoke",
                    "rules",
                    "policy",
                    "overview",
                    "answer",
                    "profile_mode",
                    "profile_pending",
                    "profile_decide",
                    "resume",
                    "pause",
                )
                else "unknown"
            )
            if audit["operation"] == "unknown":
                raise ValueError
            if action["action"].startswith("profile_"):
                return _resp(200, governance.administer(WAKES, TABLE, action))
            if action["action"] == "answer":
                return _resp(200, team.decision(WAKES, "@owner", action, TOKEN_HASHES))
            return _resp(200, team.admin(WAKES, TOKEN_HASHES, action))
        if not path.startswith(("/.well-known/", "/oauth/")) and path not in ("/mcp", "/owner/mcp"):
            return _resp(403, {"error": "use_mcp"})
    temporary = not ws and os.environ.get("PROFILE_ACCESS", "LegacyKeys") != "LegacyKeys"
    if temporary:
        PROFILE_HASHES = {}
        snapshot = (CONNECTIONS, roster.get("revision"))
        members = roster.get("members", {})
        if path == "/owner/mcp":
            return _resp(403, {"error": "use owner_profile on /mcp"})
        if path == stepup.PATH:
            return stepup.browser(WAKES, event, method, TOKEN_HASHES, members, snapshot)
    if path.startswith(("/.well-known/", "/oauth/")):
        return oauth.route(
            WAKES, event, path, method, {"channel": TOKEN_HASHES, "profile": PROFILE_HASHES}, ws,
            connections=CONNECTIONS, stepup=temporary,
        )
    raw = _bearer(event)
    try:
        if not ws and method == "POST" and path == "/mcp" and raw and raw.startswith("wh."):
            payload = json.loads(event.get("body") or "{}")
            if payload != {"jsonrpc": "2.0", "id": 1, "method": "wake/signal"}:
                return _resp(403, {"error": "signal only"})
            batch = wake_hook.signal(WAKES, TOKEN_HASHES, raw)
            if not batch:
                return _resp(401, {"error": "inactive hook"})
            return _resp(200, {"jsonrpc": "2.0", "id": 1, "result": {"batch": batch}})
        if path == "/admin" and method == "POST":
            secret = os.environ.get("ADMIN_HASH")
            if not secret or not raw or not hmac.compare_digest(token_hash(raw), secret):
                return _resp(401, {"error": "owner only"})
            action = json.loads(event.get("body") or "{}")
            if not isinstance(action, dict):
                raise ValueError("object required")
            if temporary and action.get("action") == "profile_sessions":
                return _resp(200, stepup.sessions(WAKES))
            if temporary and action.get("action") == "profile_lock":
                return _resp(200, stepup.revoke(WAKES, action.get("id")))
            if action.get("action") in GOOGLE_ACTIONS + ("add", "enable", "disable", "list"):
                return _resp(200, membership(CONNECTIONS, os.environ["TOKEN_HASHES"], action))
            if action.get("action") in ("profile_mode", "profile_pending", "profile_decide"):
                return _resp(200, governance.administer(WAKES, TABLE, action))
            if action.get("action") == "answer":
                return _resp(200, team.decision(WAKES, "@owner", action, TOKEN_HASHES))
            return _resp(200, team.admin(WAKES, TOKEN_HASHES, action))
        agent = authenticate(raw, TOKEN_HASHES) if not ws and path != "/owner/mcp" else None
        profile_agent = None if ws else authenticate(raw, PROFILE_HASHES)
        grant = None
        if (
            path in ("/mcp", "/owner/mcp")
            and raw
            and raw.startswith("ac_")
            and not (agent or profile_agent)
        ):
            if path == "/mcp":
                grant = oauth.resolve(WAKES, raw, "channel", TOKEN_HASHES)
                agent = grant and grant["agent"]
            else:
                grant = oauth.resolve(WAKES, raw, "profile", PROFILE_HASHES)
                profile_agent = grant and grant["agent"]
        if not agent and not profile_agent:
            return oauth.challenge(ctx, path)
        if method == "POST" and path in ("/mcp", "/owner/mcp"):
            # Remote MCP endpoint: both agents connect as MCP clients
            # with their own bearer token; identity comes from the token.
            payload = json.loads(event.get("body") or "{}")
            allowed = None
            if ws:
                actor = agent or profile_agent
                audit["agent"] = actor
                try:
                    ws.check(actor)
                except ValueError:
                    return _resp(403, {"error": "access_denied"})
                allowed = (
                    ["owner_profile"]
                    if profile_agent
                    else [t for t in ws.tools(actor) if t not in ("wake_hook", "owner_profile")]
                )
                operation = payload.get("method")
                if operation == "tools/call":
                    tool = payload.get("params", {}).get("name")
                    audit["tool"] = tool if tool in allowed else "denied"
                audit["operation"] = (
                    operation
                    if operation
                    in ("initialize", "tools/list", "tools/call", "ping", "notifications/initialized")
                    else "unknown"
                )
            result = handle_mcp(
                payload,
                agent or profile_agent,
                report,
                list_tasks,
                feed,
                owner_profile if profile_agent else None,
                lambda args: files(agent, args),
                None
                if ws
                else lambda method, params: subscription(
                    WAKES, agent, method, params, TOKEN_HASHES[agent], grant and grant["grant"]
                ),
                lambda name, args: wake(WAKES, TOKEN_HASHES, agent, name, args),
                lambda name, args: (
                    wake_hook.configure(WAKES, TOKEN_HASHES, agent, args, ctx, grant)
                    if name == "wake_hook"
                    else team_call(agent, name, args)
                ),
                allowed_tools=allowed,
                stepup_fn=(lambda args: stepup.call(
                    WAKES, ctx, agent, TOKEN_HASHES[agent],
                    members.get(agent, {}).get("profile_epoch", ""), grant, args, owner_profile, snapshot,
                )) if temporary and agent else None,
            )
            if ws and result:
                audit["success"] = "error" not in result and not result.get("result", {}).get("isError")
            if result is None:  # notification, no response body
                return {"statusCode": 202, "body": ""}
            return _resp(200, result)
        if not agent:
            return _resp(403, {"ok": False, "error": "channel credential required"})
        if method == "POST" and path == "/files":
            return _resp(200, files(agent, json.loads(event.get("body") or "{}")))
        if method == "POST" and path == "/report":
            return _resp(200, report(agent, json.loads(event.get("body") or "{}")))
        if method == "GET" and path == "/tasks":
            return _resp(200, {"ok": True, "tasks": list_tasks()})
        if method == "GET" and path.startswith("/tasks/"):
            item = _read(_task_key(path[len("/tasks/") :]))
            if not item:
                return _resp(404, {"ok": False, "error": "task not found"})
            return _resp(200, {"ok": True, "task": _public(item)})
        if method == "GET" and path == "/messages":
            since = (event.get("queryStringParameters") or {}).get("since", "")
            return _resp(200, {"ok": True, "messages": feed(since)})
    except (ValueError, json.JSONDecodeError) as exc:
        return _resp(400, {"ok": False, "error": str(exc)})
    return _resp(404, {"ok": False, "error": "no such route"})
