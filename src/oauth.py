"""Per-connection OAuth authorization code flow. Opaque credentials live only as hashes."""

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qsl, urlencode

import workspace
from core import authenticate, token_hash

REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
SCOPES = {"channel": "/mcp", "profile": "/owner/mcp"}


def reply(body, status=200, **headers):
    return {
        "statusCode": status,
        "headers": {
            "Cache-Control": "no-store",
            "Content-Type": "application/json",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            **headers,
        },
        "body": body if isinstance(body, str) else json.dumps(body),
    }


def address(ctx):
    return "https://" + ctx["apiId"] + ".execute-api." + os.environ["AWS_REGION"] + ".amazonaws.com"


def challenge(ctx, path):
    if not ctx.get("apiId"):
        return reply({"error": "unauthorized"}, 401)
    url = address(ctx) + "/.well-known/oauth-protected-resource/prod" + path
    return reply(
        {"error": "unauthorized"}, 401, **{"WWW-Authenticate": f'Bearer resource_metadata="{url}"'}
    )


def key(kind, value):
    return {"PK": "OAUTH#" + kind, "SK": token_hash(value)}


def read(db, kind, value):
    row = db.get_item(Key=key(kind, value), ConsistentRead=True).get("Item")
    if row and row["expires"] > time.time():
        return row


def save(db, kind, value, expires, **data):
    db.put_item(Item={**key(kind, value), "expires": expires, **data})


def resolve(db, value, scope, agents):
    if not value or not value.startswith("ac_"):
        return None
    item = read(db, "access", value)
    grant = read(db, "grant", item["grant"]) if item else None
    if grant and grant["scope"] == scope and agents.get(grant["agent"]) == grant["identity"]:
        return grant


def parse(text):
    pairs = parse_qsl(text, keep_blank_values=True, max_num_fields=32)
    if len(pairs) != len(dict(pairs)):
        raise ValueError
    return dict(pairs)


def service_token(db, ctx, ws):
    agent = ws.service(ctx)
    now = int(time.time())
    token = "ac_" + secrets.token_urlsafe()
    grant = secrets.token_urlsafe()
    save(
        db,
        "grant",
        grant,
        now + 900,
        grant=grant,
        created=now,
        client="iam",
        scope="channel",
        agent=agent,
        identity=ws.channel[agent],
        resource=address(ctx) + "/prod/mcp",
    )
    save(db, "access", token, now + 900, grant=grant, client="iam")
    return reply({"access_token": token, "token_type": "Bearer", "expires_in": 900, "scope": "channel"})


def loopback(uri):
    match = re.fullmatch(r"http://(?:127[.]0[.]0[.]1|localhost):([1-9][0-9]{0,4})/(?:oauth/)?callback", uri)
    return bool(match and 1024 <= int(match[1]) <= 65535)


def begin_google(db, provider, root, p, scope, now):
    state = secrets.token_urlsafe()
    binding = secrets.token_urlsafe()
    location, extra = provider.begin(root, state)
    save(
        db,
        "google",
        state,
        now + 300,
        params=p,
        scope=scope,
        binding=token_hash(binding),
        **extra,
    )
    response = reply("", 303, Location=location)
    response["cookies"] = [
        f"{workspace.COOKIE}={binding}; Max-Age=600; Secure; HttpOnly; SameSite=Lax; Path=/"
    ]
    return response


def route(db, event, path, method, identities, ws=None, connections=None, stepup=False):
    ctx = event["requestContext"]
    origin = address(ctx)
    root = origin + "/prod"
    issuer = origin
    now = int(time.time())
    try:
        if method == "GET" and path.startswith("/.well-known/oauth-protected-resource"):
            scope = "profile" if path.endswith("/owner/mcp") else "channel"
            if stepup and scope == "profile":
                raise ValueError
            return reply(
                {
                    "resource": root + SCOPES[scope],
                    "authorization_servers": [issuer],
                    "scopes_supported": [scope, "offline_access"],
                    "bearer_methods_supported": ["header"],
                }
            )
        if method == "GET" and path == "/.well-known/oauth-authorization-server":
            return reply(
                {
                    "issuer": issuer,
                    "authorization_endpoint": root + "/oauth/authorize",
                    "registration_endpoint": root + "/oauth/register",
                    "token_endpoint": root + "/oauth/token",
                    "revocation_endpoint": root + "/oauth/revoke",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": [
                        "none",
                        "client_secret_basic",
                        "client_secret_post",
                    ],
                    "authorization_response_iss_parameter_supported": True,
                    "scopes_supported": (["channel"] if stepup else list(SCOPES)) + ["offline_access"],
                }
            )
        raw = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw = base64.b64decode(raw).decode()
        if len(raw) > 16384:
            raise ValueError
        headers = {k.lower(): v for k, v in event.get("headers", {}).items()}
        if method == "POST" and path == "/oauth/register":
            body = json.loads(raw)
            redirects = body["redirect_uris"]
            allowed = [REDIRECT, *os.getenv("OAUTH_REDIRECTS", "").split(",")]
            if (
                not isinstance(redirects, list)
                or not 1 <= len(redirects) <= 8
                or not all(
                    isinstance(u, str) and (
                        (u.startswith("https://") and "#" not in u and u in allowed)
                        or (not ws and loopback(u))
                    )
                    for u in redirects
                )
            ):
                return reply({"error": "invalid_redirect_uri"}, 400)
            auth_method = body.get("token_endpoint_auth_method", "none")
            if auth_method not in ("none", "client_secret_basic", "client_secret_post"):
                return reply({"error": "invalid_client_metadata"}, 400)
            client = secrets.token_urlsafe(24)
            extra = {}
            stored = {}
            if auth_method != "none":
                secret = secrets.token_urlsafe()
                extra = {"client_secret": secret, "client_secret_expires_at": now + 31536000}
                stored = {"secret_hash": token_hash(secret)}
            save(
                db,
                "client",
                client,
                now + 31536000,
                redirects=redirects,
                auth_method=auth_method,
                **stored,
            )
            return reply(
                {
                    **extra,
                    "client_id": client,
                    "redirect_uris": redirects,
                    "token_endpoint_auth_method": auth_method,
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                },
                201,
            )
        if path == "/oauth/authorize" and method == "GET":
            p = parse(event.get("rawQueryString", ""))
            client = read(db, "client", p["client_id"])
            if (
                not client
                or p["redirect_uri"] not in client["redirects"]
                or p["response_type"] != "code"
            ):
                raise ValueError
            if p.get("code_challenge_method") != "S256" or not re.fullmatch(
                r"[a-zA-Z0-9_-]{43}", p["code_challenge"]
            ):
                raise ValueError
            scope = next((s for s, pathpart in SCOPES.items() if root + pathpart == p["resource"]), None)
            if not scope or (stepup and scope == "profile") or set(p.get("scope", scope).split()) - {scope, "offline_access"}:
                raise ValueError
            if ws:
                return begin_google(db, ws, root, p, scope, now)
            if loopback(p["redirect_uri"]) and scope != "channel":
                raise ValueError
        if method == "GET" and path in ("/oauth/authorize", workspace.CALLBACK):
            nonce = secrets.token_urlsafe()
            extra = {}
            google_form = ""
            credential = (
                f'<p><label>請輸入該代理的 {scope} 金鑰<input type="password" required name="credential" autocomplete="off"></label></p>'
                if not ws and path == "/oauth/authorize"
                else ""
            )
            if path == workspace.CALLBACK:
                query = parse(event.get("rawQueryString", ""))
                record = db.delete_item(Key=key("google", query["state"]), ReturnValues="ALL_OLD").get(
                    "Attributes"
                )
                if (
                    not record
                    or record["expires"] <= now
                    or record["binding"] != workspace.cookie(event)
                ):
                    raise ValueError
                p, scope = record["params"], record["scope"]
                if ws:
                    agent = ws.login(root, query["code"], record)
                    if agent not in identities[scope]:
                        raise ValueError
                    extra = dict(agent=agent, identity=identities[scope][agent], binding=record["binding"])
                    credential = f"<p>工作區 {html.escape(ws.stack)} · 代理 {html.escape(agent)}</p>"
                else:
                    import device_login

                    if scope != "channel":
                        raise ValueError
                    extra, credential = device_login.confirm(connections, root, record, query["code"])
            elif not ws and scope == "channel":
                import device_login

                if device_login.ready(connections):
                    google_form = (
                        '<form method="post" action="/prod/oauth/authorize">'
                        f'<input type="hidden" name="nonce" value="{nonce}">'
                        '<button type="submit" name="start_google" value="1">'
                        '用 Google 登入並建立普通代理</button></form>'
                    )
                    if loopback(p["redirect_uri"]):
                        credential = ""
                    else:
                        google_form += "<hr>"
                elif loopback(p["redirect_uri"]):
                    return reply("尚未設定網頁版 Google 登入。", 503)
            save(db, "consent", nonce, now + 300, params=p, scope=scope, **extra)
            label = "共用頻道、訊息、待辦、喚醒與檔案" if scope == "channel" else "主人資料（可讀寫）"
            page = f"""<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Agent Channel 授權</title><style>body{{font:18px/1.6 system-ui;max-width:32em;margin:10vh auto;padding:1em;color:#163444}}input,button{{padding:.7em;font:inherit}}input{{width:90%}}button{{background:#135e62;color:white;border:0;border-radius:.5em;margin-top:1em}}small{{overflow-wrap:anywhere}}</style>
<h1>連接 Agent Channel</h1><p>授權範圍為 {label}，最長 30 天。請在 5 分鐘內完成授權。</p><small>回傳至 {html.escape(p["redirect_uri"])}</small>
{google_form}
<form method="post" action="/prod/oauth/authorize"><input type="hidden" name="nonce" value="{nonce}">
{credential}
{"" if loopback(p["redirect_uri"]) and not extra else "<button>同意並連接</button>"}<button name="deny" value="1" formnovalidate>取消</button></form></html>"""
            return reply(
                page,
                **{
                    "Content-Type": "text/html; charset=utf-8",
                    # no-referrer makes the browser send Origin: null on form POST.
                    "Referrer-Policy": "same-origin",
                    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
                },
            )
        if method != "POST" or not headers.get("content-type", "").startswith(
            "application/x-www-form-urlencoded"
        ):
            raise ValueError
        q = parse(raw)
        if path == "/oauth/authorize":
            if headers.get("origin") != origin:
                return reply(
                    "無法確認授權頁來源。請關閉此頁，從原應用程式重新連接，勿使用舊頁面。",
                    403,
                    **{"Content-Type": "text/plain; charset=utf-8"},
                )
            record = db.delete_item(Key=key("consent", q["nonce"]), ReturnValues="ALL_OLD").get(
                "Attributes"
            )
            if not record or record["expires"] <= now:
                return reply(
                    "此授權頁已過期或已使用。請回到原應用程式重新連接，並在 5 分鐘內完成授權。",
                    400,
                    **{"Content-Type": "text/plain; charset=utf-8"},
                )
            p = record["params"]
            scope = record["scope"]
            if stepup and scope == "profile":
                raise ValueError
            if "deny" in q:
                agent = None
            elif ws:
                agent = record["agent"]
                if (
                    record["binding"] != workspace.cookie(event)
                    or identities[scope].get(agent) != record["identity"]
                ):
                    raise ValueError
                ws.check(agent)
            elif record.get("device"):
                import device_login

                if scope != "channel" or record["binding"] != workspace.cookie(event):
                    raise ValueError
                try:
                    agent = device_login.enroll(connections, record)
                except ValueError:
                    return reply("普通代理驗證未完成。請從原應用程式重新登入。",
                                 403, **{"Content-Type": "text/plain; charset=utf-8"})
                identities["channel"][agent] = "device:" + token_hash(agent)
            elif q.get("start_google") == "1" and scope == "channel":
                import device_login

                return begin_google(db, device_login.provider(connections), root, p, scope, now)
            elif loopback(p["redirect_uri"]):
                raise ValueError
            else:
                agent = authenticate(q.get("credential"), identities[scope])
            params = {"iss": issuer, "state": p.get("state", "")}
            if q.get("deny") or not agent:
                params["error"] = "access_denied"
            else:
                code = secrets.token_urlsafe()
                save(
                    db,
                    "code",
                    code,
                    now + 90,
                    agent=agent,
                    scope=scope,
                    identity=identities[scope][agent],
                    client=p["client_id"],
                    redirect=p["redirect_uri"],
                    challenge=p["code_challenge"],
                    resource=p["resource"],
                )
                params["code"] = code
            sep = "&" if "?" in p["redirect_uri"] else "?"
            return reply("", 303, Location=p["redirect_uri"] + sep + urlencode(params))
        method_used = "client_secret_post" if "client_secret" in q else "none"
        if headers.get("authorization", "").lower().startswith("basic "):
            method_used = "client_secret_basic"
            q["client_id"], q["client_secret"] = (
                base64.b64decode(headers["authorization"][6:], validate=True).decode().split(":", 1)
            )
        client = read(db, "client", q["client_id"])
        if (
            not client
            or client["auth_method"] != method_used
            or (
                method_used != "none"
                and not hmac.compare_digest(client["secret_hash"], token_hash(q["client_secret"]))
            )
        ):
            return reply({"error": "invalid_client"}, 401)
        if path == "/oauth/revoke":
            token = q["token"]
            row = read(db, "access" if token.startswith("ac_") else "refresh", token)
            if row and row["client"] == q["client_id"]:
                db.delete_item(Key=key("grant", row["grant"]))
            return reply({})
        if path != "/oauth/token":
            raise ValueError
        if q["grant_type"] == "authorization_code":
            code = q["code"]
            row = read(db, "code", code)
            verifier = q["code_verifier"]
            if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
                raise ValueError
            proof = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            )
            if (
                not row
                or row["client"] != q["client_id"]
                or row["resource"] != q.get("resource", row["resource"])
                or not hmac.compare_digest(proof, row["challenge"])
            ):
                raise ValueError
            if q.get("redirect_uri", row["redirect"]) != row["redirect"]:
                raise ValueError
            if not db.delete_item(Key=key("code", code), ReturnValues="ALL_OLD").get("Attributes"):
                raise ValueError
            grant = secrets.token_urlsafe()
            data = {k: row[k] for k in ("agent", "identity", "client", "scope", "resource")}
            data.update(grant=grant, created=now, expires=now + 2592000)
        elif q["grant_type"] == "refresh_token":
            old = read(db, "refresh", q["refresh_token"])
            if not old or old["client"] != q["client_id"]:
                raise ValueError
            grant = old["grant"]
            data = read(db, "grant", grant)
            if not data or data["resource"] != q.get("resource", data["resource"]):
                raise ValueError
        else:
            raise ValueError
        if identities[data["scope"]].get(data["agent"]) != data["identity"]:
            raise ValueError
        if ws:
            ws.check(data["agent"])
        access = "ac_" + secrets.token_urlsafe()
        refresh = "rt_" + secrets.token_urlsafe()
        until = int(data["expires"])
        lifetime = min(900 if ws else 3600, until - now)
        if q["grant_type"] == "refresh_token":
            try:
                db.update_item(
                    Key=key("grant", grant),
                    UpdateExpression="SET refresh_hash = :new",
                    ConditionExpression="refresh_hash = :old",
                    ExpressionAttributeValues={
                        ":new": token_hash(refresh),
                        ":old": token_hash(q["refresh_token"]),
                    },
                )
            except db.meta.client.exceptions.ConditionalCheckFailedException:
                db.delete_item(Key=key("grant", grant))
                raise ValueError from None
        else:
            save(db, "grant", grant, refresh_hash=token_hash(refresh), **data)
        save(db, "refresh", refresh, until, grant=grant, client=q["client_id"])
        save(db, "access", access, now + lifetime, grant=grant, client=q["client_id"])
        return reply(
            {
                "access_token": access,
                "refresh_token": refresh,
                "token_type": "Bearer",
                "expires_in": lifetime,
                "scope": data["scope"],
            }
        )
    except (TypeError, ValueError, KeyError, AttributeError):
        return reply({"error": "invalid_grant" if path == "/oauth/token" else "invalid_request"}, 400)
