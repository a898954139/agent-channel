"""Task acceptance and private, expiring profile proposals."""

import time
from uuid import uuid4

import team
from core import now_iso

CONTRACT = ("reviewer", "criteria", "protected_files", "permission_scope")
ACTIONS = ("add", "claim", "assign", "contract", "submit", "approve", "reject")


def require_version(args, current):
    if type(args.get("version")) is not int or args["version"] != current:
        raise ValueError("read the current version before deciding")


def transition(agent, args, old, task, agents):
    action = args.get("action", "report")
    old = old or {}
    if old.get("status") == "done" or task["status"] == "done":
        raise ValueError("only independent approval can close a task; closed tasks are final")
    contract = old.get("contract")
    if action == "contract" or (action == "add" and any(k in args for k in CONTRACT)):
        if contract:
            raise ValueError("contract already fixed")
        if action == "contract":
            require_version(args, old["version"])
        reviewer = args.get("reviewer")
        if not isinstance(reviewer, str) or reviewer not in agents:
            raise ValueError("choose an active reviewer")
        if not task["assignee"] or reviewer == task["assignee"]:
            raise ValueError("choose separate assignee and reviewer")
        task["contract"] = {k: team.text(args.get(k), 1000) for k in CONTRACT}
        return
    if not contract:
        if action in ("submit", "approve", "reject"):
            raise ValueError("set the contract first")
        return
    task["contract"] = contract
    task["review"] = old.get("review", {"state": "working"})
    review = task["review"]
    pending = review["state"] == "pending"
    if action in ("approve", "reject"):
        require_version(args, old["version"])
        if not pending or agent != contract["reviewer"] or agent == review["submitted_by"]:
            raise ValueError("only the independent reviewer can decide on a submission")
        approved = action == "approve"
        task["review"] = {
            **review,
            "state": "approved" if approved else "rejected",
            "reviewed_by": agent,
            "reason": team.text(args.get("reason"), 2000),
            "reviewed_at": task["updated_at"],
        }
        task["status"] = "done" if approved else "doing"
        if approved:
            task["blocker"] = task["next"] = ""
        return
    if pending or agent != old["assignee"] or action not in ("claim", "report", "submit"):
        raise ValueError("contract locks assignment; only the executor may update unsubmitted work")
    if action == "submit":
        require_version(args, old["version"])
        task["review"] = {
            "state": "pending",
            "submitted_by": agent,
            "submitted_at": task["updated_at"],
            "evidence": team.text(args.get("evidence"), 2000),
        }
        task["status"] = "doing"


def mode(db):
    return team.get(db, "CONFIG", "profile_mode").get("mode", "direct")


def pending(db):
    return [
        {k: v for k, v in row.items() if k not in ("PK", "SK")}
        for row in team.rows(db, "PROFILE_DRAFT")
        if row["expires"] > time.time()
    ]


def _commit(db, writes):
    try:
        db.meta.client.transact_write_items(TransactItems=writes)
    except db.meta.client.exceptions.TransactionCanceledException:
        raise ValueError("policy, proposal or field changed; refresh before retrying") from None


def field_write(table, item):
    version = item["version"] - 1
    put = {"TableName": table.name, "Item": item, "ConditionExpression": "attribute_not_exists(PK)"}
    if version:
        put.update(
            ConditionExpression="#v=:v",
            ExpressionAttributeNames={"#v": "version"},
            ExpressionAttributeValues={":v": version},
        )
    return {"Put": put}


def audit_write(db, item, operation):
    entry = {k: item[k] for k in ("field", "version", "updated_by", "updated_at", "approved_by") if k in item}
    return {"Put": {"TableName": db.name, "Item": {
        "PK": "PROFILE_AUDIT", "SK": now_iso() + "#" + uuid4().hex,
        "operation": operation, "deleted": item.get("deleted", False), **entry,
    }}}


def save(db, table, item, draft, checks=()):
    if draft or mode(db) == "approval":
        key = uuid4().hex
        proposal = {**team.clean(item), "id": key, "expires": int(time.time()) + 604800}
        _commit(db, [*checks, {"Put": {
            "TableName": db.name, "Item": {"PK": "PROFILE_DRAFT", "SK": key, **proposal},
            "ConditionExpression": "attribute_not_exists(PK)",
        }}, audit_write(db, item, "draft")])
        return {"pending": True, "proposal": proposal}
    # A concurrent switch to approval must invalidate a direct write.
    guard = {
        "TableName": db.name,
        "Key": {"PK": "CONFIG", "SK": "profile_mode"},
        "ConditionExpression": "attribute_not_exists(PK) OR #m=:direct",
        "ExpressionAttributeNames": {"#m": "mode"},
        "ExpressionAttributeValues": {":direct": "direct"},
    }
    _commit(db, [*checks, {"ConditionCheck": guard}, field_write(table, item), audit_write(db, item, "write")])
    return team.clean(item)


def administer(db, table, args):
    action = args["action"]
    if action == "profile_mode":
        if "mode" in args:
            if args["mode"] not in ("direct", "approval"):
                raise ValueError("expected direct or approval")
            db.put_item(Item={"PK": "CONFIG", "SK": "profile_mode", "mode": args["mode"]})
        return {"mode": mode(db)}
    if action == "profile_pending":
        return {"mode": mode(db), "proposals": pending(db)}
    key = team.ident(args.get("id"))
    proposal = team.get(db, "PROFILE_DRAFT", key)
    now = int(time.time())
    if proposal.get("expires", 0) <= now or args.get("status") not in ("approved", "rejected"):
        raise ValueError("expected a live proposal and approved/rejected")
    writes = [
        {
            "Delete": {
                "TableName": db.name,
                "Key": {"PK": "PROFILE_DRAFT", "SK": key},
                "ConditionExpression": "#e>:now",
                "ExpressionAttributeNames": {"#e": "expires"},
                "ExpressionAttributeValues": {":now": now},
            }
        }
    ]
    if args["status"] == "approved":
        item = {
            **team.clean(proposal),
            "PK": "PROFILE",
            "SK": "FIELD#" + proposal["field"],
            "updated_at": now_iso(),
            "approved_by": "@owner",
        }
        del item["id"]
        writes.append(field_write(table, item))
        writes.append(audit_write(db, item, "approve"))
    _commit(db, writes)
    return {"id": key, "status": args["status"]}
