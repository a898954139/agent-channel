"""Preflight and one-time values for the two first-install wrappers. Never log stdout."""

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys


def prepare(region, names):
    check = subprocess.run(
        ["aws", "cloudformation", "describe-stacks", "--region", region, "--stack-name", "agent-channel",
         "--query", "Stacks[0].StackStatus", "--output", "text"],
        capture_output=True, text=True,
    )
    if check.returncode == 0:
        raise SystemExit("Existing stack. Stop: follow the upgrade instructions to preserve credentials.")
    if "ValidationError" not in check.stderr or "Stack with id agent-channel does not exist" not in check.stderr:
        raise SystemExit("Cannot verify stack absence. Check AWS account, region and DescribeStacks permission.")
    if not names or len({n.lower() for n in names}) != len(names):
        raise SystemExit("Specify distinct agent names.")
    hashes = {"channel": {}, "profile": {}}
    tokens = []
    for name in names:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}", name):
            raise SystemExit("Invalid agent name.")
        for scope in hashes:
            raw = secrets.token_urlsafe(32)
            hashes[scope][name] = hashlib.sha256(raw.encode()).hexdigest()
            tokens.append(f"{scope}:{name}={raw}")
    encoded = base64.b64encode(json.dumps(hashes).encode()).decode()
    if len(encoded) > 3800:
        raise SystemExit("Too many initial agents. Start with a smaller group.")
    admin = secrets.token_urlsafe(32)
    return [encoded, hashlib.sha256(admin.encode()).hexdigest(), admin, *tokens]


if __name__ == "__main__":
    if sys.stdout.isatty():
        raise SystemExit("Use deploy.ps1 or deploy.sh in a private terminal.")
    print(*prepare(sys.argv[1], os.environ["AGENTS"].split()))
