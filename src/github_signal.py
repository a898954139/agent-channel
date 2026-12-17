"""Owner-enabled PR signal. Only the opaque event digest leaves the channel."""

import http.client
import json
import os
import re

import boto3
from botocore.config import Config


def signal(agent, event_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", agent):
        raise ValueError("invalid bridge name")
    ssm = boto3.client("ssm", config=Config(connect_timeout=2, read_timeout=2, retries={"max_attempts": 0}))
    param = ssm.get_parameter(Name=f"/{os.environ['STACK_NAME']}/wake/github/{agent}", WithDecryption=True)[
        "Parameter"
    ]
    if param["Type"] != "SecureString":
        raise ValueError("bridge requires SecureString")
    config = json.loads(param["Value"])
    repo, number = config["repo"], config["pr"]
    if not re.fullmatch(r"[\w-]+/[\w-][\w.-]*", repo, re.ASCII) or type(number) is not int or number < 1:
        raise ValueError("invalid bridge target")
    headers = {
        "User-Agent": "agent-channel",
        "Authorization": "Bearer " + config["token"],
        "Content-Type": "application/json",
    }
    conn = http.client.HTTPSConnection("api.github.com", timeout=3)
    try:
        # No redirects. Require a private, open, same-repository pull request.
        conn.request("GET", f"/repos/{repo}/pulls/{number}", headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            return 502 if response.status < 400 else response.status
        pr = json.loads(response.read(1024 * 1024))
        if pr["state"] != "open" or any(
            not pr[side]["repo"]["private"] or pr[side]["repo"]["full_name"].lower() != repo.lower()
            for side in ("head", "base")
        ):
            return 403
        body = json.dumps({"body": "Agent Channel wake " + event_id})
        conn.request("POST", f"/repos/{repo}/issues/{number}/comments", body, headers)
        status = conn.getresponse().status
        return 201 if status == 201 else 502
    finally:
        conn.close()
