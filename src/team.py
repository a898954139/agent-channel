"""Small-team controls and private coordination records in the non-streamed table."""

import time
from datetime import datetime, timezone
from urllib.parse import quote

from boto3.dynamodb.conditions import Key

import oauth
from core import TASK_ID_RE, now_iso


def ident(value):
    if not isinstance(value, str) or not TASK_ID_RE.fullmatch(value):
        raise ValueError("expected a stable ID, up to 64 characters")
    return value


def text(value, limit=500):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
        raise ValueError("invalid text length")
    return value.strip()


def get(db, pk, sk):
    return db.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True).get("Item", {})


def rows(db, pk):
    kwargs = {}
    while True:
        page = db.query(KeyConditionExpression=Key("PK").eq(pk), ConsistentRead=True, **kwargs)
        yield from page["Items"]
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def clean(item):
    return {k: v for k, v in item.items() if k not in ("PK", "SK", "expires", "identity")}


def policy(db, agent):
    return get(db, "POLICY", agent)


def quiet(p, now):
    h = datetime.fromtimestamp(now, timezone.utc).hour
    a, b = p.get("quiet_utc", [0, 0])
    return a <= h < b if a <= b else h >= a or h < b


def pending(item, agents, allowed, now):
    return (not item.get("alias") and item["expires"] > now and item["sender"] in agents
            and item["sender"] in allowed and not item.get("started") and not item.get("deferred"))


def presence(db, agent, mode=None, skills=None):
    data = {"seen": now_iso(), "last": int(time.time())}
    if mode is None:
        data["last_inbox"] = data["last"]
    if mode is not None:
        if mode not in ("events", "poll", "manual") or not isinstance(skills, list) or len(skills) > 12:
            raise ValueError("choose events, poll or manual and up to 12 skills")
        data.update(mode=mode, skills=[text(x, 60) for x in skills])
    db.put_item(Item={**get(db, "ROSTER", agent), "PK": "ROSTER", "SK": agent, **data})
    return data


def active_subscription(db, agents, name):
    sub = get(db, "SUB#" + name, "agent.wake")
    if sub.get("expires", 0) <= time.time() or sub.get("identity") != agents[name]:
        return None
    if sub.get("grant") and not oauth.read(db, "grant", sub["grant"]):
        return None
    return sub


def directory(db, agents):
    now = int(time.time())
    result = []
    for name in agents:
        row = clean(get(db, "ROSTER", name))
        sub = active_subscription(db, agents, name)
        p = policy(db, name)
        interval = p.get("poll_minutes")
        if interval:
            row["poll_health"] = (
                "never"
                if not row.get("last_inbox")
                else "stale"
                if now - row["last_inbox"] > interval * 120
                else "recent"
            )
        if sub:
            row["subscription_expires"] = sub["expires"]
        row["route"] = "events" if sub else "github" if p.get("github_bridge") else "inbox"
        row.update(
            agent=name,
            recent=row.get("last", 0) > now - 600,
            subscribed=bool(sub),
            quiet=quiet(p, now),
        )
        result.append(row)
    return {"agents": result, "collaboration_rules": collaboration_rules(db)}


def daily(db, agent, metric, amount=1, limit=None):
    now = int(time.time())
    key = {"PK": "USAGE#" + now_iso()[:10], "SK": agent}
    names = {"#m": metric, "#e": "expires"}
    values = {":inc": amount, ":ttl": now + 32 * 86400}
    kw = {}
    if limit is not None:
        if amount > limit:
            raise ValueError("daily limit reached")
        values[":cap"] = limit - amount
        kw["ConditionExpression"] = "attribute_not_exists(#m) OR #m <= :cap"
    try:
        db.update_item(
            Key=key,
            UpdateExpression="SET #e=:ttl ADD #m :inc",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
            **kw,
        )
    except db.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("daily limit reached") from None


def attach(agent, recipient, key):
    if (
        not isinstance(key, str)
        or key
        and (
            not isinstance(key, str)
            or len(key) > 1024
            or not key.startswith(f"inbox/{quote(recipient, safe='')}/{quote(agent, safe='')}/")
            or any(s in ("", ".", "..") for s in key.split("/"))
        )
    ):
        raise ValueError("use the upload key for this recipient")


def lease(db, agent, args, agents):
    doc = ident(args.get("document"))
    action = args.get("action")
    key = {"PK": "DOCUMENT", "SK": doc}
    old = get(db, "DOCUMENT", doc)
    now = int(time.time())
    version = int(old.get("version", 0))
    result = {"document": doc, "version": version}
    if old.get("until", 0) > now:
        result.update(holder=old["holder"], until=old["until"])
    if action == "status":
        return result
    if type(args.get("version")) is not int or version != args["version"]:
        raise ValueError("read current document version")
    item = {**key, "version": version, "revision": int(old.get("revision", 0)) + 1}
    if action == "reserve":
        if result.get("holder", agent) != agent:
            raise ValueError("document reserved")
        item.update(holder=agent, until=now + 900)
    elif action in ("commit", "release") and result.get("holder") == agent:
        if action == "commit":
            item.update(version=version + 1, author=agent, updated_at=now_iso())
    else:
        raise ValueError("reserve document first")
    opts = {"ConditionExpression": "attribute_not_exists(PK)"}
    if old:
        opts = {
            "ConditionExpression": "#r=:r",
            "ExpressionAttributeNames": {"#r": "revision"},
            "ExpressionAttributeValues": {":r": old["revision"]},
        }
    try:
        db.put_item(Item=item, **opts)
    except db.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("document changed, reread") from None
    return {"document": doc, **clean(item)}


def decision(db, agent, args, agents):
    action = args.get("action")
    if action == "list":
        return {
            "decisions": [
                clean(r) for r in rows(db, "DECISION") if agent in (r["requester"], r["reviewer"])
            ]
        }
    issue = ident(args.get("id"))
    current = get(db, "DECISION", issue)
    if action == "request":
        kind = args.get("kind")
        if kind not in ("owner", "permission", "peer"):
            raise ValueError("choose owner, permission or peer")
        reviewer = args.get("reviewer") if kind == "peer" else "@owner"
        if kind == "peer" and (
            not isinstance(reviewer, str) or reviewer not in agents or reviewer == agent
        ):
            raise ValueError("choose another agent")
        item = {
            "PK": "DECISION",
            "SK": issue,
            "id": issue,
            "requester": agent,
            "reviewer": reviewer,
            "task_id": ident(args.get("task_id")),
            "kind": kind,
            "question": text(args.get("question"), 1500),
            "created": now_iso(),
            "status": "pending",
        }
        try:
            db.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        except db.meta.client.exceptions.ConditionalCheckFailedException:
            raise ValueError("existing decision ID") from None
        return clean(item)
    if (
        action != "answer"
        or current.get("reviewer") != agent
        or args.get("status") not in ("approved", "rejected", "answered")
    ):
        raise ValueError("not an assigned decision")
    try:
        return clean(
            db.update_item(
                Key={"PK": "DECISION", "SK": issue},
                UpdateExpression="SET #s=:s, answer_text=:a, answered_at=:now",
                ConditionExpression="#s=:p",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":s": args["status"],
                    ":a": text(args.get("answer"), 1500),
                    ":p": "pending",
                    ":now": now_iso(),
                },
                ReturnValues="ALL_NEW",
            )["Attributes"]
        )
    except db.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("already answered") from None


# Generic starter policy. Owner overrides live only in this deployment.
WORKFLOW_RULES = (
    "接單前查 wake_inbox，ack_wake 依實際啟動方式填 source，無法確認就省略。只有平台 Hook 事件提供的 hook_batch 可隨接單回傳。",
    "依授權在原串用 reply_to_wake 回覆後再 finish_wake。結束喚醒與任務驗收分開記錄。",
    "有驗收契約的任務須由執行者依目前版本 submit 並附證據。僅指定的獨立驗收者可 approve 或 reject，退件需說明原因。",
)
DEFAULT_RULES = (
    "交辦時列出負責人、預期產出和期限。",
    "只有被點名的成員需要回覆。",
    "接手後說明下一步與預計完成時間。",
    "進度與結果都回到原討論串。",
    "依 wake_id 去重，重試時沿用原識別碼。",
    "每件工作指定一位成員向主人彙報。",
    "重大外部操作須先取得主人授權。",
    *WORKFLOW_RULES,
)


def collaboration_rules(db):
    row = get(db, "CONFIG", "collaboration_rules")
    return clean(row) if row else {"version": 0, "items": list(DEFAULT_RULES)}


def replace_rules(db, args):
    version, items = args.get("version"), args.get("items")
    if type(version) is not int or not 0 <= version < 2**53:
        raise ValueError("supply the current rule version")
    if not isinstance(items, list) or not 1 <= len(items) <= 20:
        raise ValueError("expected 1 to 20 rules")
    rules = {"version": version + 1, "items": [text(item, 300) for item in items]}
    condition = {"ConditionExpression": "attribute_not_exists(PK)"}
    if version:
        condition = {
            "ConditionExpression": "#v = :v",
            "ExpressionAttributeNames": {"#v": "version"},
            "ExpressionAttributeValues": {":v": version},
        }
    try:
        db.put_item(Item={"PK": "CONFIG", "SK": "collaboration_rules", **rules}, **condition)
    except db.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("rules changed, read the latest version before editing") from None
    return rules


def admin(db, agents, args):
    action = args.get("action")
    if action == "rules":
        if "append_workflow" in args:
            if args["append_workflow"] is not True or "items" in args:
                raise ValueError("append_workflow requires true without items")
            existing = collaboration_rules(db)
            if type(args.get("version")) is not int or args["version"] != existing["version"]:
                raise ValueError("read current rule version before appending")
            additions = [rule for rule in WORKFLOW_RULES if rule not in existing["items"]]
            if not additions:
                return existing
            return replace_rules(db, {"version": args["version"], "items": existing["items"] + additions})
        return collaboration_rules(db) if "items" not in args else replace_rules(db, args)
    if action == "overview":
        grants = [
            {k: r[k] for k in ("agent", "scope", "grant", "created", "expires", "client")}
            for r in rows(db, "OAUTH#grant")
            if r["expires"] > time.time()
        ]
        return {
            **directory(db, agents),
            "hook_checks":{r["SK"]:{"last_check":r.get("last_check",0),"expires":r["expires"]}
                           for r in rows(db,"HOOK") if r["SK"] in agents and r.get("identity")==agents[r["SK"]]},
            "grants": grants,
            "policies": {r["SK"]: clean(r) for r in rows(db, "POLICY")},
            "usage_today": {r["SK"]: clean(r) for r in rows(db, "USAGE#" + now_iso()[:10])},
            **decision(db, "@owner", {"action": "list"}, agents),
            "alerts": [clean(r) for r in rows(db, "ALERT#@owner") if r["expires"] > time.time()],
        }
    if action == "revoke":
        db.delete_item(Key=oauth.key("grant", text(args.get("grant"), 100)))
        return {"revoked": True}
    if action == "pause" and type(args.get("paused")) is bool:
        db.put_item(Item={"PK": "POLICY", "SK": "@global", "paused": args["paused"]})
        return {"paused": args["paused"]}
    agent = args.get("agent")
    if action == "policy" and isinstance(agent, str) and agent in agents:
        p = policy(db, agent)
        for key, cap in (
            ("daily_wakes", 10000),
            ("daily_upload_bytes", 10**12),
            ("remind_minutes", 1440),
            ("poll_minutes", 1440),
            ("burst", 1000),
            ("cooldown_seconds", 86400),
        ):
            if key in args:
                if (
                    type(args[key]) is not int
                    or not (0 if key.startswith("daily") else 1) <= args[key] <= cap
                ):
                    raise ValueError("invalid " + key)
                p[key] = args[key]
        if "github_bridge" in args:
            if type(args["github_bridge"]) is not bool:
                raise ValueError("invalid github_bridge")
            p["github_bridge"] = args["github_bridge"]
        if "allow" in args:
            if not isinstance(args["allow"], list) or any(
                not isinstance(x, str) or x not in agents for x in args["allow"]
            ):
                raise ValueError("invalid allow list")
            p["allow"] = args["allow"]
        if "quiet_utc" in args:
            pair = args["quiet_utc"]
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or any(type(h) is not int or not 0 <= h < 24 for h in pair)
            ):
                raise ValueError("expected two UTC hours")
            p["quiet_utc"] = pair
        db.put_item(Item={**p, "PK": "POLICY", "SK": agent})
        return clean(p)
    raise ValueError("unknown owner action")


def receipt(db, table, agent, args):
    cursor = text(args.get("cursor"), 128)
    if not get(table, "FEED", "MSG#" + cursor):
        raise ValueError("invalid message")
    if args.get("action") == "mark":
        db.put_item(Item={"PK": "READ#" + cursor, "SK": agent, "agent": agent, "seen": now_iso()})
    return {"readers": [clean(i) for i in rows(db, "READ#" + cursor)]}
