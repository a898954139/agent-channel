"""Issue short-lived, recipient-scoped S3 transfer URLs."""

import os
import re
import uuid
from urllib.parse import quote

import boto3
from botocore.config import Config


def transfer(agent, args, agents):
    if not isinstance(args, dict):
        raise ValueError("expected object")
    bucket = os.environ["TRANSFER_BUCKET"]
    s3 = boto3.client(
        "s3", config=Config(signature_version="s3v4", s3={"us_east_1_regional_endpoint": "regional"})
    )
    prefix = "inbox/" + quote(agent, safe="") + "/"
    action = args.get("action")
    if action == "upload":
        recipient, name, size = (args.get(k) for k in ("recipient", "filename", "size"))
        if not isinstance(recipient, str) or recipient not in agents:
            raise ValueError("unknown recipient")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[^/\\\x00-\x1f]{1,128}", name)
            or name in (".", "..")
        ):
            raise ValueError("invalid filename")
        if type(size) is not int or not 0 <= size <= 100 * 1024**2:
            raise ValueError("size must be 0 to 100 MiB in bytes")
        key = "/".join(("inbox", quote(recipient, safe=""), quote(agent, safe=""), uuid.uuid4().hex, name))
        url = s3.generate_presigned_url(
            "put_object",
            Params={"Bucket": bucket, "Key": key, "ContentLength": size, "IfNoneMatch": "*"},
            ExpiresIn=300,
        )
        return {
            "key": key,
            "url": url,
            "method": "PUT",
            "headers": {"Content-Length": str(size), "If-None-Match": "*"},
        }
    if action == "list":
        params = {"Bucket": bucket, "Prefix": prefix, "MaxKeys": 100}
        if args.get("cursor"):
            if not isinstance(args["cursor"], str):
                raise ValueError("invalid cursor")
            params["StartAfter"] = prefix + args["cursor"]
        page = s3.list_objects_v2(**params)
        files = [
            {"key": o["Key"], "size": o["Size"], "updated": o["LastModified"].isoformat()}
            for o in page.get("Contents", [])
        ]
        return {"files": files, "cursor": files[-1]["key"][len(prefix) :] if page["IsTruncated"] else ""}
    key = args.get("key")
    if (
        action != "download"
        or not isinstance(key, str)
        or not key.startswith(prefix)
        or any(part in ("", ".", "..") for part in key.split("/"))
    ):
        raise ValueError("expected a key from your inbox")
    url = s3.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=300)
    return {"url": url, "method": "GET"}
