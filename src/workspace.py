"""One company workspace per stack. Never load company secrets from request fields."""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode

import boto3

from core import token_hash

TOKEN_URL = "https://oauth2.googleapis.com/token"
CALLBACK = "/oauth/google/callback"
COOKIE = "__Host-ac-login"


def enabled():
    return os.getenv("AUTH_MODE", "Legacy") != "Legacy"


def load():
    if os.environ["AUTH_MODE"] != "Google":
        raise ValueError
    return Workspace(*google_settings())


def google_settings():
    name = "/" + os.environ["STACK_NAME"] + "/auth/google"
    row = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]
    if row["Type"] != "SecureString":
        raise ValueError
    return json.loads(row["Value"]), row["Version"]


def verified_claims(token, audience):
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import verify_oauth2_token

    for attempt in range(3):
        try:
            return verify_oauth2_token(token, Request(), audience=audience)
        except ValueError as exc:
            if attempt == 2 or not str(exc).startswith("Token used too early"):
                raise
            time.sleep(1)


def google_tokens(config, **params):
    import requests

    result = requests.post(
        TOKEN_URL,
        data=dict(client_id=config["client_id"], client_secret=config["client_secret"], **params),
        timeout=5,
        allow_redirects=False,
    )
    if result.status_code != 200:
        raise ValueError
    return result.json()


def verify(config, code, callback, verifier, nonce):
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import verify_oauth2_token

    tokens = google_tokens(
        config, code=code, code_verifier=verifier, redirect_uri=callback, grant_type="authorization_code"
    )
    claims = verify_oauth2_token(tokens["id_token"], Request(), audience=config["client_id"])
    if (
        claims.get("nonce") != nonce
        or claims.get("email_verified") is not True
        or claims.get("azp", config["client_id"]) != config["client_id"]
        or (config.get("hd") and claims.get("hd") != config["hd"])
    ):
        raise ValueError
    return claims["sub"]


def active(config, sub):
    """Check live Workspace membership, including after the initial login."""
    if not config.get("hd"):
        return True
    import requests

    access = google_tokens(
        config, grant_type="refresh_token", refresh_token=config["directory_refresh_token"]
    )["access_token"]
    response = requests.get(
        "https://admin.googleapis.com/admin/directory/v1/users/" + sub,
        headers={"Authorization": "Bearer " + access},
        params={"fields": "id,suspended,archived,customerId"},
        timeout=5,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return False
    row = response.json()
    return (
        row.get("id") == sub
        and row.get("customerId") == config["customer_id"]
        and row.get("suspended") is False
        and row.get("archived") is False
    )


class Workspace:
    def __init__(self, config, version):
        self.config = config
        self.members = {}
        self.channel = {}
        self.profile = {}
        self.stack = os.environ["STACK_NAME"]
        self.revision = token_hash(json.dumps([self.stack, version, config["client_id"]]))
        if not config["client_id"] or not config["client_secret"]:
            raise ValueError
        if "hd" in config and not (
            config["hd"] and config["directory_refresh_token"] and config["customer_id"]
        ):
            raise ValueError
        for kind in ("users", "roles"):
            for principal, spec in config.get(kind, {}).items():
                agent = spec["agent"]
                if (
                    agent in self.members
                    or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", agent)
                    or not isinstance(spec["tools"], list)
                    or not all(isinstance(t, str) for t in spec["tools"])
                    or (kind == "users" and not re.fullmatch("[0-9]{1,255}", principal))
                    or (kind == "roles" and spec.get("profile"))
                ):
                    raise ValueError
                self.members[agent] = (kind, principal, spec)
                fingerprint = token_hash(
                    json.dumps([self.revision, kind, principal, spec], sort_keys=True)
                )
                self.channel[agent] = fingerprint
                if spec.get("profile") is True:
                    self.profile[agent] = token_hash("profile:" + fingerprint)

    def check(self, agent):
        kind, principal, _ = self.members[agent]
        if kind == "users" and not active(self.config, principal):
            raise ValueError

    def tools(self, agent):
        return self.members[agent][2]["tools"]

    def service(self, ctx):
        arn = ctx["authorizer"]["iam"]["userArn"]
        match = re.fullmatch(r"arn:aws:sts::([0-9]{12}):assumed-role/([a-zA-Z0-9+=,.@_-]+)/[^/]+", arn)
        if not match:
            raise ValueError
        return self.config["roles"][":".join(match.groups())]["agent"]

    def begin(self, root, state):
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe()
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        )
        params = dict(
            client_id=self.config["client_id"],
            redirect_uri=root + CALLBACK,
            scope="openid email",
            response_type="code",
            state=state,
            nonce=nonce,
            code_challenge=challenge,
            code_challenge_method="S256",
            prompt="select_account",
        )
        if self.config.get("hd"):
            params["hd"] = self.config["hd"]
        return (
            "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params),
            dict(verifier=verifier, nonce=nonce, revision=self.revision),
        )

    def login(self, root, code, record):
        if record["revision"] != self.revision:
            raise ValueError
        sub = verify(self.config, code, root + CALLBACK, record["verifier"], record["nonce"])
        agent = self.config["users"][sub]["agent"]
        self.check(agent)
        return agent


def cookie(event):
    values = [
        p.strip().split("=", 1)[1]
        for line in event.get("cookies", [])
        for p in line.split(";")
        if p.strip().startswith(COOKIE + "=")
    ]
    if len(values) != 1 or not values[0]:
        raise ValueError
    return token_hash(values[0])
