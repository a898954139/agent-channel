"""Private channel step-up. Browser proof never passes through the MCP client."""
import base64
import hmac
import html
import os
import re
import secrets
import time

import boto3
import pyotp

import governance
import oauth
import team
from core import REGISTRY, token_hash

PATH = "/oauth/profile"
PK = "PROFILE_SESSION"


def settings():
    name = "/" + os.environ["STACK_NAME"] + "/auth/profile-totp"
    row = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]
    if row["Type"] != "SecureString":
        raise ValueError
    return row["Value"]


def factor_write(db, otp):
    secret = settings()
    now = int(time.time())
    if not hmac.compare_digest(pyotp.TOTP(secret).at(now), otp):
        raise ValueError
    counter = now // 30
    return {"Put": {
        "TableName": db.name,
        "Item": {"PK": "CONFIG", "SK": "profile_counter", "last_counter": counter},
        "ConditionExpression": "attribute_not_exists(PK) OR last_counter < :c",
        "ExpressionAttributeValues": {":c": counter},
    }}


def revoke(db, ref):
    db.delete_item(Key={"PK": PK, "SK": team.ident(ref)})
    return {"locked": True}


def sessions(db):
    return {"sessions": [
        {"agent": r["agent"], "id": r["SK"], "expires": r["expires"], "active": r["active"]}
        for r in team.rows(db, PK) if r["expires"] > time.time()
    ]}


def grant_checks(db, row):
    if not row["oauth"]:
        return []
    return [{"ConditionCheck": {
        "TableName": db.name, "Key": {"PK": "OAUTH#grant", "SK": row["grant_hash"]},
        "ConditionExpression": "#e>:t",
        "ExpressionAttributeNames": {"#e": "expires"},
        "ExpressionAttributeValues": {":t": int(time.time())},
    }}]


def roster_check(snapshot):
    table, revision = snapshot
    check = {"TableName": table.name, "Key": REGISTRY}
    if revision is None:
        check["ConditionExpression"] = "attribute_not_exists(connectionId)"
    else:
        check.update(ConditionExpression="revision=:expected",
                     ExpressionAttributeValues={":expected": revision})
    return {"ConditionCheck": check}


def guards(db, row, snapshot):
    checks = [roster_check(snapshot), *grant_checks(db, row)]
    return checks + [{"ConditionCheck": {
        "TableName": db.name, "Key": {"PK": PK, "SK": row["SK"]},
        "ConditionExpression": "#v=:v AND #e>:t AND #a=:a",
        "ExpressionAttributeNames": {"#v": "ticket", "#e": "expires", "#a": "active"},
        "ExpressionAttributeValues": {":v": row["ticket"], ":t": int(time.time()), ":a": True},
    }}]


def call(db, ctx, agent, identity, epoch, grant, args, profile, snapshot):
    action = args.get("action")
    if action not in ("list", "drafts", "draft", "draft_delete", "set", "delete", "status", "lock"):
        raise ValueError("invalid profile action")
    if "otp" in args or "code" in args:
        raise ValueError("Use the private browser page only")
    session = args.get("session")
    if grant:
        binding = "oauth:" + grant["grant"]
    else:
        if session is not None and (not isinstance(session, str) or not re.fullmatch(r"[\w-]{43}", session)):
            raise ValueError("invalid session")
        if not session and action in ("lock", "status"):
            raise ValueError("supply the session from the original request")
        binding = "key:" + (session or secrets.token_urlsafe())
    ref = token_hash(f"{agent}:{identity}:{epoch}:{binding}")
    row = team.get(db, PK, ref)
    now = int(time.time())
    if action == "lock":
        return revoke(db, ref)
    live = (row.get("expires", 0) > now and row["agent"] == agent
            and row["identity"] == identity and row["epoch"] == epoch)
    if live and row["active"]:
        if action == "status":
            return {"active": True, "expires": row["expires"]}
        result = profile(agent, args, (row, snapshot))
        # Recheck after paginating reads, including pending drafts.
        if action in ("list", "drafts"):
            table, revision = snapshot
            updated = table.get_item(Key=REGISTRY, ConsistentRead=True).get("Item", {})
            if updated.get("revision") != revision:
                raise ValueError("roster changed, retry")
            current = team.get(db, PK, ref)
            if row["oauth"] and team.get(db, "OAUTH#grant", row["grant_hash"]).get("expires", 0) <= time.time():
                raise ValueError("channel authorization ended")
            if current.get("ticket") != row["ticket"] or current["expires"] <= time.time():
                raise ValueError("profile access ended")
        return result
    if action == "status" or (session and not grant):
        return {"active": False, "pending": live, "retry_without_session": not live}
    team.daily(db, agent, "profile_requests", limit=60)
    secret = secrets.token_urlsafe()
    ticket = token_hash(secret)
    url = oauth.address(ctx) + "/prod" + PATH + "?id=" + ref + "&ticket=" + secret
    item = {"PK": PK, "SK": ref, "agent": agent, "identity": identity, "epoch": epoch,
            "ticket": ticket, "expires": now + 300, "active": False, "oauth": bool(grant)}
    if grant:
        item["expires"] = min(item["expires"], int(grant["expires"]))
        item["grant_hash"] = token_hash(grant["grant"])
    try:
        db.put_item(Item=item, ConditionExpression="attribute_not_exists(PK) OR #e<=:n OR #a=:no",
                    ExpressionAttributeNames={"#e": "expires", "#a": "active"},
                    ExpressionAttributeValues={":n": now, ":no": False})
    except db.meta.client.exceptions.ConditionalCheckFailedException:
        raise ValueError("authorization changed, check status") from None
    result = {"authorization_required": True, "approval_url": url, "reference": ticket[:10],
              "expires": item["expires"], "executed": False}
    if not grant:
        result["session"] = binding[4:]
    return result


def page(message, status=200):
    return oauth.reply(
        '<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width"><title>Agent Channel</title>'
        '<style>body{max-width:28em;margin:8vh auto;padding:1em;font:18px/1.6 system-ui;color:#163444}'
        'input,button{display:block;font:inherit;padding:.6em;margin:.6em 0;width:100%;box-sizing:border-box}'
        'button{background:#126655;color:white;border:none;border-radius:.5em}</style>'
        '<h1>主人資料臨時授權</h1>' + message + '</html>', status,
        **{"Content-Type": "text/html; charset=utf-8", "Referrer-Policy": "same-origin",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                      "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})


def browser(db, event, method, agents, members, snapshot):
    try:
        if method == "GET":
            params = oauth.parse(event.get("rawQueryString", ""))
        elif method == "POST":
            headers = {k.lower(): v for k, v in event["headers"].items()}
            if (headers.get("origin") != oauth.address(event["requestContext"])
                    or headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded"):
                raise ValueError
            raw = event["body"]
            if len(raw) > 2048:
                raise ValueError
            params = oauth.parse(base64.b64decode(raw).decode() if event.get("isBase64Encoded") else raw)
        else:
            raise ValueError
        ref, secret = params["id"], params["ticket"]
        if not re.fullmatch("[a-f0-9]{64}", ref) or not re.fullmatch("[a-zA-Z0-9_-]{43}", secret):
            raise ValueError
        row = team.get(db, PK, ref)
        agent = row["agent"]
        member = members.get(agent, {})
        if (row["active"] or row["expires"] <= time.time()
                or not hmac.compare_digest(row["ticket"], token_hash(secret))
                or agents.get(agent) != row["identity"] or member.get("profile_epoch", "") != row["epoch"]
                or (not row["oauth"] and member.get("oauth_only"))):
            raise ValueError
        end = int(time.time()) + 3600
        if row["oauth"]:
            end = min(end, int(team.get(db, "OAUTH#grant", row["grant_hash"]).get("expires", 0)))
            if end <= time.time():
                raise ValueError
        if method == "GET":
            mode = "寫入需另行核准" if governance.mode(db) == "approval" else "可直接寫入"
            return page(
                f'<p>代理 <b>{html.escape(agent)}</b> · 核對碼 <b>{row["ticket"][:10]}</b></p>'
                f'<p>允許這個工作階段在最長一小時內讀取所有主人資料與草稿、新增、修改及刪除資料。{mode}。'
                '不授予管理權。請確認是你剛發起的操作。</p>'
                f'<form method="post" action="/prod{PATH}"><input type="hidden" name="id" value="{ref}">'
                f'<input type="hidden" name="ticket" value="{secret}">'
                '<label>驗證器六位數<input type="password" name="otp" required inputmode="numeric" '
                'pattern="[0-9]{6}" maxlength="6" autocomplete="one-time-code"></label>'
                '<button>授權一小時</button></form>不授權請關閉此頁。')
        otp = params["otp"]
        if not re.fullmatch("[0-9]{6}", otp):
            raise ValueError
        team.daily(db, "@profile", "otp_attempts", limit=40)
        team.daily(db, agent, "profile_attempts", limit=12)
        factor = factor_write(db, otp)
        now = int(time.time())
        update = {"Update": {
            "TableName": db.name, "Key": {"PK": PK, "SK": ref},
            "UpdateExpression": "SET #a=:yes, #e=:end",
            "ConditionExpression": "#a=:no AND #e>:now AND #v=:v",
            "ExpressionAttributeNames": {"#a": "active", "#e": "expires", "#v": "ticket"},
            "ExpressionAttributeValues": {":yes": True, ":no": False, ":end": min(end, now + 3600),
                                          ":now": now, ":v": row["ticket"]},
        }}
        governance._commit(db, [factor, update, roster_check(snapshot)] + grant_checks(db, row))
        return page("已授權，最長一小時。請返回原連線繼續工作，先前的操作尚未執行。")
    except Exception:
        return page("未授權。請核對申請與最新驗證碼，連結逾期請重新申請。", 403)
