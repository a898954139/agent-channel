"""Private channel enrollment. No device profile, raw token or administrator grant."""
import os
import secrets
import time

import workspace
from core import REGISTRY, membership, token_hash


def provider(connections):
    roster = connections.get_item(Key=REGISTRY, ConsistentRead=True).get("Item", {})
    if not any(entry["enabled"] for entry in roster.get("google", {}).values()):
        raise ValueError
    cfg, version = workspace.google_settings()
    web = cfg["web"]
    return workspace.Workspace(
        {"client_id": web["client_id"], "client_secret": web["client_secret"]}, version
    )


def ready(db):
    try:
        provider(db)
        return True
    except Exception:
        return False


def confirm(db, root, record, code):
    try:
        web = provider(db)
        if record["revision"] != web.revision:
            raise ValueError
        tokens = workspace.google_tokens(
            web.config, code=code, code_verifier=record["verifier"],
            redirect_uri=root + workspace.CALLBACK, grant_type="authorization_code",
        )
        audience = web.config["client_id"]
        claims = workspace.verified_claims(tokens["id_token"], audience)
        email = claims["email"].lower()
        entry = db.get_item(Key=REGISTRY, ConsistentRead=True)["Item"]["google"][email]
        subject = token_hash(claims["sub"])
        if (
            claims["nonce"] != record["nonce"]
            or claims["email_verified"] is not True
            or not claims["sub"]
            or not (email.endswith("@gmail.com") or claims.get("hd"))
            or not entry["enabled"]
            or entry.get("subject", subject) != subject
            or claims.get("azp", audience) != audience
            or not 0 <= int(time.time()) - claims["iat"] <= 120
        ):
            raise ValueError
    except Exception:
        raise ValueError("device login failed") from None
    agent = "device-" + secrets.token_hex(6)
    return (
        dict(device=agent, subject=subject, email=email, admission=entry["id"],
             binding=record["binding"], revision=web.revision),
        f"<p>建立普通代理 <strong>{agent}</strong>，可讀取共用歷史、傳訊、處理任務與交換檔案。"
        "沒有主人資料或管理權限。請確認上方回呼來自你正在連接的應用程式。</p>",
    )


def enroll(connections, record):
    try:
        if provider(connections).revision != record["revision"]:
            raise ValueError
        agent = record["device"]
        membership(connections, os.environ["TOKEN_HASHES"], {
            "action": "add_device", "agent": agent, "email": record["email"],
            "subject": record["subject"], "admission": record["admission"],
        })
        return agent
    except Exception:
        raise ValueError("device verification failed") from None
