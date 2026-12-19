"""Push new messages to connected WebSocket clients.

Triggered by the DynamoDB stream on the channel table, so both HTTP
and WebSocket reports fan out the same way. Stale connections are
removed on GoneException. Accepted != delivered: a failed push is
logged and the message remains readable via GET /messages polling.
"""

from __future__ import annotations

import json
import os

import boto3
from boto3.dynamodb.types import TypeDeserializer

from core import registry, valid_connection

CONNECTIONS = boto3.resource("dynamodb").Table(os.environ["CONNECTIONS_TABLE"])
MGMT = boto3.client("apigatewaymanagementapi", endpoint_url=os.environ["WS_MANAGEMENT_ENDPOINT"])
_deser = TypeDeserializer()


def _plain(image: dict) -> dict:
    return {k: _deser.deserialize(v) for k, v in image.items()}


def handler(event, _context):
    if os.getenv("AUTH_MODE","Legacy")!="Legacy":
        return {"pushed":0}
    messages = []
    for record in event.get("Records") or []:
        if record.get("eventName") != "INSERT":
            continue
        item = _plain((record.get("dynamodb") or {}).get("NewImage") or {})
        if str(item.get("SK", "")).startswith("MSG#"):
            if "version" in item:
                item["version"] = int(item["version"])
            messages.append({k: v for k, v in item.items() if k not in ("PK", "SK", "GSI1PK", "GSI1SK")})
    if not messages:
        return {"pushed": 0}

    hashes, _, _ = registry(CONNECTIONS, os.environ["TOKEN_HASHES"])
    conns = CONNECTIONS.scan(ConsistentRead=True).get("Items") or []
    pushed = 0
    for conn in conns:
        if not valid_connection(conn, hashes):
            continue
        for msg in messages:
            if msg.get("from") == conn.get("agent"):
                continue  # sender already has the ack; don't echo
            try:
                MGMT.post_to_connection(
                    ConnectionId=conn["connectionId"],
                    Data=json.dumps(msg, ensure_ascii=False).encode("utf-8"),
                )
                pushed += 1
            except MGMT.exceptions.GoneException:
                CONNECTIONS.delete_item(Key={"connectionId": conn["connectionId"]})
                break
            except Exception as exc:  # keep polling as the fallback
                print(f"push failed for {conn.get('agent')}: {exc}")
                continue
    return {"pushed": pushed}
