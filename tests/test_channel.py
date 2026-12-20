"""Offline integration tests. Install boto3 and moto[dynamodb,s3]."""

import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import boto3
from boto3.dynamodb.types import TypeSerializer
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from core import token_hash


class Channel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        aws = mock_aws()
        aws.start()
        cls.addClassCleanup(aws.stop)
        tokens = {k: {a: token_hash(k + a) for a in "abcde"} for k in ("channel", "profile")}
        env = patch.dict(
            os.environ,
            AWS_DEFAULT_REGION="us-east-1",
            TABLE_NAME="channel",
            WAKE_TABLE="wakes",
            CONNECTIONS_TABLE="conns",
            TRANSFER_BUCKET="transfer-test",
            WS_MANAGEMENT_ENDPOINT="https://example.invalid",
            TOKEN_HASHES=base64.b64encode(json.dumps(tokens).encode()).decode(),
        )
        env.start()
        cls.addClassCleanup(env.stop)
        import handler

        cls.h = handler
        db = boto3.resource("dynamodb")

        def keys(*names):
            return [{"AttributeName": n, "KeyType": t} for n, t in zip(names, ["HASH", "RANGE"])]

        db.create_table(
            TableName="channel",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=keys("PK", "SK"),
            AttributeDefinitions=[
                {"AttributeName": k, "AttributeType": "S"} for k in ("PK", "SK", "GSI1PK", "GSI1SK")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "GSI1",
                    "KeySchema": keys("GSI1PK", "GSI1SK"),
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        db.create_table(
            TableName="wakes",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=keys("PK", "SK"),
            AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in ("PK", "SK")],
        )
        db.create_table(
            TableName="conns",
            BillingMode="PAY_PER_REQUEST",
            KeySchema=keys("connectionId"),
            AttributeDefinitions=[{"AttributeName": "connectionId", "AttributeType": "S"}],
        )
        boto3.client("s3").create_bucket(Bucket="transfer-test")

    def rpc(self, token, name=None, **args):
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call" if name else "tools/list",
            "params": {"name": name, "arguments": args},
        }
        r = self.h.handler(
            {
                "headers": {"authorization": "Bearer " + token},
                "requestContext": {"http": {"method": "POST"}},
                "rawPath": "/mcp",
                "body": json.dumps(body),
            },
            None,
        )
        return json.loads(r["body"])

    def call(self, token, name, **args):
        result = self.rpc(token, name, **args)["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def test_tasks_and_claim(self):
        def todo(a, action, **kw):
            return self.call("channel" + a, "manage_todo", action=action, task_id="t", **kw)

        todo("a", "add", title="work")
        todo("b", "claim")
        self.assertTrue(
            self.rpc("channelc", "manage_todo", action="claim", task_id="t")["result"]["isError"]
        )
        self.assertEqual(self.call("channelb", "list_todos", mine=True)["tasks"][0]["version"], 2)
        todo("a", "assign", assignee="c")
        self.assertTrue(self.rpc("channela","handoff",recipient="c",task_id="t",wake_id="early",reason="test")["result"]["isError"])
        todo("a", "contract", version=3, reviewer="a", criteria="verify", protected_files="inputs",
             permission_scope="read")
        todo("c", "submit", evidence="result", version=4)
        todo("a", "approve", reason="verified", version=5)
        self.assertFalse(self.call("channelc", "list_todos", mine=True)["tasks"])

    def test_profile_isolated(self):
        self.assertEqual([t["name"] for t in self.rpc("profilea")["result"]["tools"]], ["owner_profile"])
        self.assertIn("error", self.rpc("channela", "owner_profile", action="list"))
        self.assertIn("error", self.rpc("profilea", "list_tasks"))
        self.call("profilea", "owner_profile", action="set", field="Language", value="zh", version=0)
        self.assertTrue(
            self.rpc("profileb", "owner_profile", action="set", field="language", value="en", version=0)[
                "result"
            ]["isError"]
        )
        fields = self.call("profilee", "owner_profile", action="list")["fields"]
        self.assertEqual([x["value"] for x in fields], ["zh"])
        self.call("profileb", "owner_profile", action="delete", field="language", version=1)
        self.assertNotIn("language", json.dumps(self.h.feed("")))

    def test_five_sockets(self):
        import broadcast

        for a in "abcde":
            connected = self.h.handler(
                {
                    "requestContext": {"routeKey": "$connect", "connectionId": a},
                    "headers": {"Authorization": "Bearer channel" + a},
                },
                None,
            )
            self.assertEqual(connected["statusCode"], 200)
        for agent in ["b", "removed"]:
            stale = {"connectionId": "old-" + agent, "agent": agent, "fingerprint": "expired"}
            self.h.CONNECTIONS.put_item(Item=stale)
            response = self.h.handler(
                {
                    "requestContext": {"routeKey": "$default", "connectionId": stale["connectionId"]},
                    "body": json.dumps({"action": "chat", "text": "test"}),
                },
                None,
            )
            self.assertEqual(response["statusCode"], 401)
        payload = {"action": "chat", "text": "hi", "request_id": "first"}
        cursor = self.h.report("a", payload)["cursor"]
        self.assertTrue(self.h.report("a", payload)["deduped"])
        msg = self.h.TABLE.get_item(Key={"PK": "FEED", "SK": "MSG#" + cursor})["Item"]
        image = {k: TypeSerializer().serialize(v) for k, v in msg.items()}
        with patch.object(broadcast, "MGMT") as mgmt:
            broadcast.handler({"Records": [{"eventName": "INSERT", "dynamodb": {"NewImage": image}}]}, None)
            self.assertCountEqual(
                [c.kwargs["ConnectionId"] for c in mgmt.post_to_connection.call_args_list], "bcde"
            )

    def test_contract_websocket(self):
        import broadcast

        def socket(who, route, **payload):
            return self.h.handler(
                {
                    "requestContext": {"routeKey": route, "connectionId": "audit-" + who},
                    "headers": {"Authorization": "Bearer channel" + who},
                    "body": json.dumps(payload),
                },
                None,
            )

        for who in "ab":
            self.assertEqual(socket(who, "$connect")["statusCode"], 200)
            self.addCleanup(socket, who, "$disconnect")
        task = dict(
            task_id="socket-review",
            title="summary",
            reviewer="b",
            assignee="a",
            criteria="two rows",
            protected_files="source",
            permission_scope="read only",
        )
        created = socket("a", "$default", action="add", **task)
        cursor = json.loads(created["body"])["cursor"]
        msg = self.h.TABLE.get_item(Key={"PK": "FEED", "SK": "MSG#" + cursor})["Item"]
        image = {k: TypeSerializer().serialize(v) for k, v in msg.items()}
        with patch.object(broadcast, "MGMT") as mgmt:
            broadcast.handler({"Records": [{"eventName": "INSERT", "dynamodb": {"NewImage": image}}]}, None)
            event = next(
                json.loads(c.kwargs["Data"])
                for c in mgmt.post_to_connection.call_args_list
                if c.kwargs["ConnectionId"] == "audit-b"
            )
            self.assertEqual(event["version"], 1)
            self.assertEqual(event["reviewer"], "b")
        for payload in (dict(status="done"), dict(action="complete")):
            result = socket("a", "$default", task_id=task["task_id"], **payload)
            self.assertEqual(result["statusCode"], 400)

    def test_noop_receipt(self):
        payload = {"task_id": "noop", "status": "doing"}
        self.h.report("a", payload)
        repeat = {**payload, "request_id": "retry1"}
        self.assertTrue(self.h.report("a", repeat)["deduped"])
        self.h.report("b", {**payload, "status": "blocked"})
        self.assertTrue(self.h.report("a", repeat)["deduped"])
        self.assertEqual(self.h._read(self.h._task_key("noop"))["status"], "blocked")
        with self.assertRaises(ValueError):
            self.h.report("a", {**repeat, "status": "todo"})

    def test_concurrent_merge(self):
        original = self.h.TABLE.meta.client.transact_write_items
        first = True

        def concurrent(**kwargs):
            nonlocal first
            if first:
                first = False
                self.h.report(
                    "b", {"task_id": "race", "status": "doing", "sources": ["B"], "deadline": "2026-12-17"}
                )
            return original(**kwargs)

        with patch.object(self.h.TABLE.meta.client, "transact_write_items", concurrent):
            task = self.h.report(
                "a", {"task_id": "race", "status": "doing", "sources": ["A"], "deadline": "2026-12-18"}
            )["task"]
        self.assertEqual(
            (task["sources"], task["version"], task["deadline"]), (["B", "A"], 2, "2026-12-17")
        )
        self.assertEqual(len([x for x in self.h.feed("") if x.get("task_id") == "race"]), 2)

    def test_inbox(self):
        args = self.call(
            "channela", "transfer_file", action="upload", recipient="b", filename="test.txt", size=3
        )
        sig = parse_qs(urlparse(args["url"]).query)["X-Amz-SignedHeaders"][0]
        self.assertIn("content-length", sig)
        self.assertIn("if-none-match", sig)
        boto3.client("s3").put_object(Bucket="transfer-test", Key=args["key"], Body=b"abc")
        self.assertEqual(self.call("channelb", "transfer_file", action="list")["files"][0]["size"], 3)
        self.assertTrue(
            self.rpc("channelc", "transfer_file", action="download", key=args["key"])["result"]["isError"]
        )
        self.assertIn("url", self.call("channelb", "transfer_file", action="download", key=args["key"]))

    def test_wake(self):
        import wake

        params = {
            "name": "agent.wake",
            "delivery": {
                "mode": "webhook",
                "url": "https://example.org/callback",
                "secret": "whsec_" + base64.b64encode(os.urandom(32)).decode(),
            },
        }

        def events(method):
            body = {"jsonrpc": "2.0", "id": 1, "method": "events/" + method, "params": params}
            r = self.h.handler(
                {
                    "headers": {"authorization": "Bearer channelb"},
                    "rawPath": "/prod/mcp",
                    "requestContext": {"stage": "prod", "http": {"method": "POST"}},
                    "body": json.dumps(body),
                },
                None,
            )
            return json.loads(r["body"])

        args = {"wake_id": "w1", "recipient": "b", "reason": "test"}
        with patch.object(
            wake, "post", side_effect=lambda sub, eid, event: (200, json.dumps(event))
        ) as send:
            self.assertIn("id", events("subscribe")["result"])
            result = self.call("channela", "wake_agent", **args)
            self.assertEqual(result["delivery"], "accepted")
            self.assertNotIn("started", result)
            self.call("channela", "wake_agent", **args)
            self.assertEqual(send.call_count, 2)
            self.assertNotIn("reason", send.call_args.args[2]["data"])
            self.assertEqual(self.call("channelb", "wake_inbox")["pending"], [result])
            self.assertTrue(self.rpc("channelc", "ack_wake", wake_id="w1")["result"]["isError"])
            self.call("channelb", "ack_wake", wake_id="w1")
            self.assertIn("started", self.call("channela", "wake_status", recipient="b", wake_id="w1"))
            self.assertEqual(events("unsubscribe")["result"], {})
            args["wake_id"] = "w2"
            self.assertEqual(self.call("channela", "wake_agent", **args)["delivery"], "queued")
            self.assertEqual(send.call_count, 2)

    def test_signed_delivery(self):
        import hmac

        import wake

        secret = os.urandom(32)
        sub = {"url": "https://example.org/notify", "id": "id", "secret": base64.b64encode(secret).decode()}
        with (
            patch("wake.socket.getaddrinfo") as resolve,
            patch("wake.socket.create_connection") as connect,
            patch("wake.ssl.create_default_context"),
            patch("wake.http.client.HTTPSConnection") as client,
        ):
            resolve.return_value = [(None, None, None, None, ("127.0.0.1", 443))]
            with self.assertRaises(wake.CallbackError):
                wake.post(sub, "eid", {})
            connect.assert_not_called()
            resolve.return_value = [(None, None, None, None, ("93.184.216.34", 443))]
            client.return_value.getresponse.return_value = MagicMock(status=302)
            self.assertEqual(wake.post(sub, "eid", {"example": 1})[0], 302)
            client.return_value.request.assert_called_once()
            _, _, body, headers = client.return_value.request.call_args.args
            signed = b"eid." + headers["webhook-timestamp"].encode() + b"." + body
            self.assertEqual(
                headers["webhook-signature"],
                "v1," + base64.b64encode(hmac.digest(secret, signed, "sha256")).decode(),
            )

    def test_webhook_retry(self):
        import wake

        params = {
            "name": "agent.wake",
            "delivery": {
                "mode": "webhook",
                "url": "https://example.org/events",
                "secret": "whsec_" + base64.b64encode(os.urandom(32)).decode(),
            },
        }
        with patch.object(wake, "post", side_effect=lambda sub, eid, event: (200, json.dumps(event))):
            wake.subscription(self.h.WAKES, "e", "events/subscribe", params, self.h.TOKEN_HASHES["e"])
        with patch.object(wake, "post", side_effect=[(503, b""), (204, b"")]) as send:
            result = self.call("channela", "wake_agent", recipient="e", wake_id="retry", reason="work")
            self.assertEqual(result["delivery"], "accepted")
            self.assertEqual(send.call_args_list[0].args[1], send.call_args_list[1].args[1])

    def test_z_pagination(self):
        ts = "2099-01-01T00:00:00+00:00"
        with self.h.TABLE.batch_writer() as writer:
            for n in range(201):
                cursor = f"{ts}#v{n:020d}"
                writer.put_item(Item={"PK": "FEED", "SK": "MSG#" + cursor, "cursor": cursor, "ts": ts})
        first = self.h.feed("2098-01-01T00:00:00+00:00")
        self.assertEqual(len(first), 200)
        self.assertEqual(len(self.h.feed(first[-1]["cursor"])), 1)

    def test_workspace_poll_resume(self):
        import workspace

        self.fresh_wakes()
        self.enterContext(patch.object(self.h, "TOKEN_HASHES", self.h.TOKEN_HASHES))
        self.enterContext(patch.object(self.h, "PROFILE_HASHES", self.h.PROFILE_HASHES))
        self.enterContext(patch.dict(os.environ, AWS_REGION="us-east-1", STACK_NAME="example",
                                     AUTH_MODE="Google", PROFILE_ACCESS="OneHour"))
        cfg = dict(client_id="fake", client_secret="fixture", roles={
            "123456789012:publisher": dict(agent="publisher", tools=["send_message", "wake_status"]),
            "123456789012:worker": dict(agent="worker", tools=["wake_inbox", "ack_wake", "send_message",
                                                               "finish_wake"]),
        })
        ws = workspace.Workspace(cfg, 1)
        self.enterContext(patch("workspace.load", return_value=ws))

        def login(role):
            arn = f"arn:aws:sts::123456789012:assumed-role/{role}/job"
            ctx = dict(apiId="test", http=dict(method="POST"), authorizer={"iam": {"userArn": arn}})
            res = self.h.handler(dict(rawPath="/service/token", requestContext=ctx), None)
            return json.loads(res["body"])["access_token"]

        sender = login("publisher")
        msg = self.call(sender, "send_message", text="check", mentions=["worker"], thread="poll-demo",
                        request_id="poll-demo")
        wid = msg["wake_ids"]["worker"]
        worker = login("worker")
        self.assertNotIn("owner_profile", [t["name"] for t in self.rpc(worker)["result"]["tools"]])
        self.assertEqual(self.call(worker, "wake_inbox")["pending"][0]["wake_id"], wid)
        self.assertTrue(self.call(worker, "ack_wake", wake_id=wid, source="schedule")["first_ack"])
        worker = login("worker")
        self.assertEqual(self.call(worker, "wake_inbox")["active"][0]["wake_id"], wid)
        self.assertFalse(self.call(worker, "ack_wake", wake_id=wid, source="schedule")["first_ack"])
        reply = self.call(worker, "send_message", text="ok", thread="poll-demo", reply_to_wake=wid)
        worker = login("worker")
        self.assertEqual(self.call(worker, "wake_inbox")["active"][0]["reply_cursor"], reply["cursor"])
        self.call(worker, "finish_wake", wake_id=wid)
        result = self.call(sender, "wake_status", recipient="worker", wake_id=wid)
        self.assertEqual(result["progress"], "finished")
        self.assertEqual(result["ack_source"], "schedule")

    def test_google_workspace(self):
        import hashlib
        import re
        import secrets
        from urllib.parse import urlencode

        import oauth
        import workspace

        config = dict(
            client_id="test-client",
            client_secret="test-secret",
            users={"123": dict(agent="alice", tools=["agent_directory", "read_feed", "wake_hook"])},
            roles={"123456789012:worker": dict(agent="worker", tools=["read_feed"])},
        )
        ctx = {"apiId": "demo", "stage": "prod"}
        with (
            patch.dict(os.environ, AWS_REGION="us-east-1", STACK_NAME="team-one", AUTH_MODE="Google"),
            patch("workspace.load") as load,
        ):
            ws = workspace.Workspace(config, 1)
            load.return_value = ws
            origin = oauth.address(ctx)

            def req(path, data=None, query=None, cookies=(), token=None):
                headers = {"origin": origin, "content-type": "application/x-www-form-urlencoded"}
                if token:
                    headers["authorization"] = "Bearer " + token
                ctx["http"] = {"method": "GET" if data is None else "POST"}
                ctx["routeKey"] = ctx["http"]["method"] + " " + path
                event = dict(
                    requestContext=ctx,
                    rawPath=path,
                    headers=headers,
                    cookies=cookies,
                    body=urlencode(data) if isinstance(data, dict) else data,
                    rawQueryString=urlencode(query or {}),
                )
                return self.h.handler(event, None)

            self.assertEqual(req("/mcp", "{}", token="channela")["statusCode"], 401)
            self.assertEqual(req("/owner/mcp", "{}", token="profilea")["statusCode"], 401)
            self.assertEqual(req("/messages", token="channela")["statusCode"], 403)
            self.assertEqual(req("/admin", "{}")["statusCode"], 403)
            self.assertEqual(
                self.h.handler({"requestContext": {"routeKey": "$connect"}}, None)["statusCode"], 403
            )
            client = json.loads(
                req("/oauth/register", json.dumps(dict(redirect_uris=[oauth.REDIRECT])))["body"]
            )["client_id"]
            verifier = secrets.token_urlsafe(48)
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            )
            params = dict(
                resource=origin + "/prod/mcp",
                client_id=client,
                state="test",
                response_type="code",
                code_challenge_method="S256",
                code_challenge=challenge,
                redirect_uri=oauth.REDIRECT,
            )

            def begin():
                res = req("/oauth/authorize", query=params)
                self.assertEqual(res["statusCode"], 303)
                self.assertIn("HttpOnly", res["cookies"][0])
                location = urlparse(res["headers"]["Location"])
                self.assertEqual(location.hostname, "accounts.google.com")
                redirect = parse_qs(location.query)
                self.assertEqual(redirect["redirect_uri"], [origin + "/prod" + workspace.CALLBACK])
                return dict(state=redirect["state"][0], code="fake"), [res["cookies"][0].split(";")[0]]

            query, cookies = begin()
            self.assertEqual(req(workspace.CALLBACK, query=query)["statusCode"], 400)

            def callback(sub):
                q, c = begin()
                with patch("workspace.verify", return_value=sub):
                    page = req(workspace.CALLBACK, query=q, cookies=c)
                    self.assertEqual(req(workspace.CALLBACK, query=q, cookies=c)["statusCode"], 400)
                return page, c

            self.assertEqual(callback("777")[0]["statusCode"], 400)
            params["resource"] = origin + "/prod/owner/mcp"
            self.assertEqual(callback("123")[0]["statusCode"], 400)
            params["resource"] = origin + "/prod/mcp"
            page, cookies = callback("123")
            self.assertNotIn('type="password"', page["body"])
            nonce = re.search(r'name="nonce" value="([^"]+)"', page["body"])[1]
            response = req("/oauth/authorize", dict(nonce=nonce, credential="channelb"), cookies=cookies)
            cb = parse_qs(urlparse(response["headers"]["Location"]).query)
            code = dict(
                code=cb["code"][0],
                client_id=client,
                grant_type="authorization_code",
                code_verifier=verifier,
            )
            self.assertEqual(req("/oauth/token", dict(code, code_verifier="X" * 48))["statusCode"], 400)
            first = json.loads(req("/oauth/token", code)["body"])
            self.assertEqual(first["expires_in"], 900)
            token = first["access_token"]
            self.assertEqual(oauth.resolve(self.h.WAKES, token, "channel", ws.channel)["agent"], "alice")
            self.assertEqual(req("/owner/mcp", "{}", token=token)["statusCode"], 401)
            self.assertEqual(
                [
                    t["name"]
                    for t in self.rpc(token)["result"]["tools"]
                    if t["name"] != "agent_directory"
                ],
                ["read_feed"],
            )
            self.assertIn("error", self.rpc(token, "send_message", text="blocked"))
            self.assertIn("error", self.rpc(token, "wake_hook", action="setup"))
            refresh = dict(
                grant_type="refresh_token", client_id=client, refresh_token=first["refresh_token"]
            )
            with patch("workspace.active", return_value=False):
                self.assertEqual(req("/oauth/token", refresh)["statusCode"], 400)
                self.assertGreaterEqual(req("/mcp", "{}", token=token)["statusCode"], 400)
            load.return_value = workspace.Workspace(config, 2)
            self.assertEqual(req("/mcp", "{}", token=token)["statusCode"], 401)
            self.assertEqual(req("/oauth/token", refresh)["statusCode"], 400)
            load.return_value = ws
            self.assertEqual(req("/oauth/token", refresh)["statusCode"], 200)
            self.assertEqual(req("/oauth/token", refresh)["statusCode"], 400)
            self.assertEqual(req("/mcp", "{}", token=token)["statusCode"], 401)
            self.assertEqual(req("/service/token", "{}")["statusCode"], 403)
            ctx["authorizer"] = {"iam": {"userArn": "arn:aws:sts::123456789012:assumed-role/worker/one"}}
            service = json.loads(req("/service/token", "{}")["body"])
            self.assertNotIn("refresh_token", service)
            self.assertEqual(service["expires_in"], 900)
            self.assertIn("error", self.rpc(service["access_token"], "send_message"))
            self.assertEqual(req("/service/admin", '{"action":"overview"}')["statusCode"], 403)
            with patch.dict(os.environ, STACK_NAME="team-two"):
                load.return_value = workspace.Workspace(config, 1)
                self.assertEqual(req("/mcp", "{}", token=service["access_token"])["statusCode"], 401)
            load.side_effect = RuntimeError("no settings")
            self.assertEqual(req("/mcp", "{}", token="channela")["statusCode"], 503)

    def test_google_claims_and_directory(self):
        import workspace

        cfg = dict(
            client_id="demo",
            client_secret="secret",
            hd="example.org",
            customer_id="company",
            directory_refresh_token="refresh",
        )
        good = dict(sub="123", email_verified=True, hd="example.org", nonce="test")
        with (
            patch(
                "workspace.google_tokens", return_value={"id_token": "test", "access_token": "access"}
            ),
            patch("google.oauth2.id_token.verify_oauth2_token") as verify,
            patch("requests.get") as get,
        ):
            verify.return_value = good
            self.assertEqual(workspace.verify(cfg, "code", "url", "verifier", "test"), "123")
            verify.assert_called_once_with("test", unittest.mock.ANY, audience="demo")
            for changed in [
                dict(hd="other"),
                dict(email_verified=False),
                dict(nonce="invalid"),
                dict(azp="other"),
            ]:
                verify.return_value = dict(good, **changed)
                with self.assertRaises(ValueError):
                    workspace.verify(cfg, "code", "url", "verifier", "test")
            get.return_value.status_code = 200
            user = dict(id="123", customerId="company", suspended=False, archived=False)
            get.return_value.json.return_value = user
            self.assertTrue(workspace.active(cfg, "123"))
            for changed in [
                dict(suspended=True),
                dict(archived=True),
                dict(customerId="other"),
                dict(id="345"),
            ]:
                get.return_value.json.return_value = dict(user, **changed)
                self.assertFalse(workspace.active(cfg, "123"))

    def test_profile_stepup(self):
        import oauth
        import pyotp
        import stepup
        import team
        import time
        from urllib.parse import urlencode

        db = self.h.WAKES
        cfg = {"totp": pyotp.random_base32()}
        self.enterContext(patch("stepup.settings", return_value=cfg["totp"]))
        self.enterContext(patch.dict(os.environ, AWS_REGION="us-east-1", PROFILE_ACCESS="OneHour"))
        clock = int(time.time())
        timer = self.enterContext(patch("time.time", return_value=clock))
        ctx = {"apiId": "test", "stage": "prod"}
        origin = oauth.address(ctx)

        def req(path, token="", data=None, query="", source=origin):
            headers = {"origin": source, "authorization": "Bearer " + token,
                       "content-type": "application/x-www-form-urlencoded"}
            return self.h.handler(dict(requestContext=dict(ctx, http={"method": "GET" if data is None else "POST"}),
                                       rawPath=path, headers=headers, rawQueryString=query, body=data), None)

        def use(token, action="list", **args):
            payload = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name="owner_profile", arguments=dict(action=action, **args)))
            body = json.loads(req("/mcp", token, json.dumps(payload))["body"])
            result = body["result"]
            self.assertFalse(result["isError"], result)
            return json.loads(result["content"][0]["text"])

        def approve(request, otp=None, source=origin):
            query = urlparse(request["approval_url"]).query
            code = otp or pyotp.TOTP(cfg["totp"]).at(timer.return_value)
            return req(stepup.PATH, data=query + "&otp=" + code, source=source)["statusCode"]

        def issue(label, scope="channel"):
            access = "ac_test_" + label
            oauth.save(db, "grant", label, clock + 7200, grant=label, scope=scope, agent="a",
                       identity=token_hash(scope + "a"), client="example", resource=origin + "/prod/mcp")
            oauth.save(db, "access", access, clock + 7200, grant=label)
            return access

        self.assertIn("owner_profile", [t["name"] for t in self.rpc("channela")["result"]["tools"]])
        for token in ("profilea", issue("old", "profile")):
            self.assertEqual(req("/owner/mcp", token, "{}")["statusCode"], 403)
            self.assertEqual(req("/mcp", token, "{}")["statusCode"], 401)
        oauth.save(db, "client", "example", clock + 120, auth_method="none", redirects=[oauth.REDIRECT])
        oauth.save(db, "refresh", "prior", clock + 120, grant="old", client="example")
        refresh = urlencode(dict(client_id="example", refresh_token="prior", grant_type="refresh_token"))
        self.assertEqual(req("/oauth/token", data=refresh)["statusCode"], 400)
        p = dict(client_id="example", resource=origin + "/prod/owner/mcp", redirect_uri=oauth.REDIRECT,
                 response_type="code", code_challenge="a" * 43, code_challenge_method="S256")
        self.assertEqual(req("/oauth/authorize", query=urlencode(p))["statusCode"], 400)
        oauth.save(db, "consent", "old", clock + 120, params=p, scope="profile")
        self.assertEqual(req("/oauth/authorize", data="nonce=old&credential=profilea")["statusCode"], 400)
        import hashlib
        verifier = "a" * 43
        p["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        oauth.save(db, "code", "prior-code", clock + 120, scope="profile", agent="a",
                   identity=token_hash("profilea"), client="example", resource=p["resource"],
                   challenge=p["code_challenge"], redirect=oauth.REDIRECT)
        exchange = urlencode(dict(client_id="example", code="prior-code", grant_type="authorization_code",
                                  redirect_uri=oauth.REDIRECT, code_verifier=verifier))
        self.assertEqual(req("/oauth/token", data=exchange)["statusCode"], 400)
        first = use("channela", "set", field="temporary", value="hidden", version=0)
        self.assertFalse(first["executed"])
        self.assertNotIn("hidden", json.dumps(first))
        self.assertNotIn(first["session"], first["approval_url"])
        session = {"session": first["session"]}
        query = urlparse(first["approval_url"]).query
        page = req(stepup.PATH, query=query)
        self.assertIn(first["reference"], page["body"])
        self.assertEqual(page["headers"]["Cache-Control"], "no-store")
        self.assertEqual(approve(first, source="null"), 403)
        code = pyotp.TOTP(cfg["totp"]).at(clock)
        self.assertEqual(approve(first, "111111" if code != "111111" else "222222"), 403)
        self.assertEqual(approve(first), 200)
        self.assertEqual(approve(first), 403)
        self.assertFalse(use("channelb", "status", **session)["active"])
        use("channelb", "lock", **session)
        self.assertFalse(any(x["field"] == "temporary" for x in use("channela", **session)["fields"]))
        use("channela", "set", **session, field="temporary", value="hidden", version=0)
        self.assertNotIn("hidden", str(list(team.rows(db, "PROFILE_AUDIT"))))
        use("channela", "delete", **session, field="temporary", version=1)
        second = use("channela")
        self.assertEqual(approve(second), 403)
        timer.return_value += 300
        self.assertEqual(approve(second), 403)
        timer.return_value = clock + 3599
        self.assertEqual(use("channela", "status", **session)["expires"], clock + 3600)
        timer.return_value += 1
        self.assertFalse(use("channela", "status", **session)["active"])

        one, two = issue("one"), issue("two")
        pending = use(one)
        use(one, "lock")
        self.assertEqual(approve(pending), 403)
        request = use(one)
        self.assertNotIn("session", request)
        self.assertEqual(approve(request), 200)
        self.assertTrue(use(one, "status")["active"])
        self.assertFalse(use(two, "status")["active"])
        self.assertIn("fields", use(one))
        self.assertIn("proposal", use(one, "draft", field="stepup-sample", value="test", version=0))
        draft = next(x for x in use(one, "drafts")["proposals"] if x["field"] == "stepup-sample")
        db.delete_item(Key={"PK": "PROFILE_DRAFT", "SK": draft["id"]})
        use(one, "lock")
        self.assertFalse(use(one, "status")["active"])
        timer.return_value += 30
        old = use(two)
        db.delete_item(Key=oauth.key("grant", "two"))
        self.assertEqual(approve(old), 403)
        self.assertIn("error", self.rpc(two))
        timer.return_value += 30
        ticket = use(one)
        ref = parse_qs(urlparse(ticket["approval_url"]).query)["id"][0]
        original = stepup.factor_write

        def race(*args):
            stepup.revoke(db, ref)
            return original(*args)

        with patch("stepup.factor_write", side_effect=race):
            self.assertEqual(approve(ticket), 403)
        self.assertEqual(approve(use(one)), 200)
        self.assertTrue(use(one, "status")["active"])
        stepup.revoke(db, ref)
        self.assertFalse(use(one, "status")["active"])

        timer.return_value += 30
        self.assertEqual(approve(use(one)), 200)
        from core import REGISTRY, membership
        old = self.h.CONNECTIONS.get_item(Key=REGISTRY).get("Item")
        if old:
            self.addCleanup(self.h.CONNECTIONS.put_item, Item=old)
        else:
            self.addCleanup(self.h.CONNECTIONS.delete_item, Key=REGISTRY)
        for action in ("disable", "enable"):
            membership(self.h.CONNECTIONS, os.environ["TOKEN_HASHES"], {"action": action, "agent": "a"})
        self.assertFalse(use(one, "status")["active"])
        self.assertTrue(use(one)["authorization_required"])

        import governance
        commit = governance._commit

        def revoke_before_commit(table, writes):
            membership(self.h.CONNECTIONS, os.environ["TOKEN_HASHES"], {"action": "disable", "agent": "a"})
            return commit(table, writes)

        def enable():
            membership(self.h.CONNECTIONS, os.environ["TOKEN_HASHES"], {"action": "enable", "agent": "a"})

        timer.return_value += 30
        with patch("governance._commit", side_effect=revoke_before_commit):
            self.assertEqual(approve(use(one)), 403)
        enable()
        for action in ("set", "draft"):
            self.assertEqual(approve(use(one)), 200)
            with patch("governance._commit", side_effect=revoke_before_commit):
                result = self.rpc(one, "owner_profile", action=action, field="cancelled", value="secret", version=0)
                self.assertTrue(result["result"]["isError"])
            enable()
            timer.return_value += 30
        self.assertIsNone(self.h._read({"PK": "PROFILE", "SK": "FIELD#cancelled"}))
        self.assertFalse(any(d["field"] == "cancelled" for d in governance.pending(db)))
        self.assertEqual(approve(use(one)), 200)
        read = self.h.owner_profile

        def revoke_after_read(*args):
            result = read(*args)
            membership(self.h.CONNECTIONS, os.environ["TOKEN_HASHES"], {"action": "disable", "agent": "a"})
            return result

        with patch.object(self.h, "owner_profile", side_effect=revoke_after_read):
            self.assertTrue(self.rpc(one, "owner_profile", action="list")["result"]["isError"])

    def test_device_login(self):
        import core
        import hashlib
        import oauth
        import re
        import secrets
        import time
        from urllib.parse import urlencode

        db = self.h.CONNECTIONS
        old = db.get_item(Key=core.REGISTRY).get("Item")
        if old:
            self.addCleanup(db.put_item, Item=old)
        else:
            self.addCleanup(db.delete_item, Key=core.REGISTRY)
        cfg = dict(email="tester@example.invalid", web=dict(client_id="web-id", client_secret="fixture"))
        self.enterContext(patch.dict(os.environ, AWS_REGION="us-east-1", STACK_NAME="sample",
                                     ADMIN_HASH=token_hash("test-admin")))
        self.enterContext(patch("workspace.google_settings", return_value=(cfg, 1)))
        self.enterContext(patch("workspace.google_tokens", return_value=dict(id_token="google")))
        verify = self.enterContext(patch("workspace.verified_claims"))
        redirect = "http://127.0.0.1:41567/callback"
        for bad in ("http://localhost.evil:8000/callback", "http://127.0.0.1:65536/callback",
                    "http://localhost:8080/callback#x", "http://localhost:9000/redirect"):
            self.assertFalse(oauth.loopback(bad))
        ctx = {"apiId": "demo", "stage": "prod"}
        origin = oauth.address(ctx)

        def req(path, data=None, token=None, **kw):
            headers = {"origin": origin, "content-type": "application/x-www-form-urlencoded"}
            if token:
                headers["authorization"] = "Bearer " + token
            ctx["http"] = {"method": "GET" if data is None else "POST"}
            return self.h.handler(dict(requestContext=ctx, rawPath=path, headers=headers,
                                       body=urlencode(data) if isinstance(data, dict) else data, **kw), None)

        client = json.loads(req("/oauth/register", json.dumps({"redirect_uris": [redirect]}))["body"])["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        resource = origin + "/prod/mcp"
        p = dict(resource=resource, client_id=client, state="xyz", code_challenge=challenge,
                 response_type="code", code_challenge_method="S256", redirect_uri=redirect)

        def nonce(page):
            return re.search(r'name="nonce" value="([^"]+)"', page["body"])[1]

        def change(action, mail=cfg["email"], expected=200):
            data = json.dumps(dict(action="google_" + action, email=mail))
            self.assertEqual(req("/admin", data, token="not-admin")["statusCode"], 401)
            result = req("/admin", data, token="test-admin")
            self.assertEqual(result["statusCode"], expected, result)
            return json.loads(result["body"])

        self.assertEqual(change("list")["accounts"], [])
        self.assertEqual(req("/oauth/authorize", rawQueryString=urlencode(p))["statusCode"], 503)
        change("add", cfg["email"].upper())

        def login(subject="789", cookie_ok=True, email=cfg["email"], verified=True, hd="example.invalid"):
            page = req("/oauth/authorize", rawQueryString=urlencode(p))
            self.assertIn("Google", page["body"])
            start = req("/oauth/authorize", dict(nonce=nonce(page), start_google="1"))
            query = parse_qs(urlparse(start["headers"]["Location"]).query)
            self.assertEqual(query["client_id"], ["web-id"])
            cookies = [start["cookies"][0].split(";")[0]] if cookie_ok else []
            verify.return_value = dict(sub=subject, email=email, email_verified=verified, hd=hd,
                                       nonce=query["nonce"][0], iat=int(time.time()), azp="web-id")
            data = urlencode(dict(code="example", state=query["state"][0]))
            confirm = req("/oauth/google/callback", rawQueryString=data, cookies=cookies)
            self.assertEqual(req("/oauth/google/callback", rawQueryString=data, cookies=cookies)["statusCode"], 400)
            return confirm, cookies

        profile = urlencode(dict(p, resource=origin + "/prod/owner/mcp"))
        self.assertEqual(req("/oauth/authorize", rawQueryString=profile)["statusCode"], 400)
        self.assertEqual(login(email="other@example.invalid")[0]["statusCode"], 400)
        self.assertEqual(login(hd=None)[0]["statusCode"], 400)
        self.assertEqual(login(verified=False)[0]["statusCode"], 400)
        self.assertEqual(login(cookie_ok=False)[0]["statusCode"], 400)
        page, cookies = login()
        self.assertNotIn('name="otp"', page["body"])
        consent = dict(nonce=nonce(page))
        response = req("/oauth/authorize", consent, cookies=cookies)
        self.assertEqual(req("/oauth/authorize", consent, cookies=cookies)["statusCode"], 400)
        self.assertEqual(login("999")[0]["statusCode"], 400)
        self.assertEqual(response["statusCode"], 303, response)
        code = parse_qs(urlparse(response["headers"]["Location"]).query)["code"][0]
        data = dict(code=code, client_id=client, grant_type="authorization_code",
                    redirect_uri=redirect, resource=resource, code_verifier=verifier)
        first = json.loads(req("/oauth/token", data)["body"])
        token = first["access_token"]
        self.assertEqual(first["scope"], "channel")
        self.assertIn("result", self.rpc(token))
        agent = oauth.resolve(self.h.WAKES, token, "channel", self.h.TOKEN_HASHES)["agent"]
        self.assertTrue(agent.startswith("device-"))
        self.assertEqual(self.call(token, "agent_directory")["current_agent"], agent)
        self.assertNotIn(agent, self.h.PROFILE_HASHES)
        for target in ("/owner/mcp", "/admin"):
            self.assertEqual(req(target, "{}", token=token)["statusCode"], 401)
        self.call(token, "send_message", text="device test", thread="device-login")
        page, cookies = login()
        self.assertEqual(change("list")["accounts"][0]["agents"], [agent])
        change("add", "second@example.invalid")
        other_page, other_cookies = login("456", email="second@example.invalid")
        res = req("/oauth/authorize", dict(nonce=nonce(other_page)), cookies=other_cookies)
        other_code = parse_qs(urlparse(res["headers"]["Location"]).query)["code"][0]
        other = json.loads(req("/oauth/token", dict(data, code=other_code))["body"])["access_token"]
        change("disable")
        self.assertIn("result", self.rpc(other))
        self.assertIn("error", self.rpc(token))
        change("enable")
        self.assertIn("error", self.rpc(token))
        refresh = dict(refresh_token=first["refresh_token"], grant_type="refresh_token", client_id=client)
        self.assertEqual(req("/oauth/token", refresh)["statusCode"], 400)
        self.assertEqual(req("/oauth/authorize", dict(nonce=nonce(page)), cookies=cookies)["statusCode"], 403)
        for action in ("revoke", "remove"):
            page, cookies = login()
            response = req("/oauth/authorize", dict(nonce=nonce(page)), cookies=cookies)
            data["code"] = parse_qs(urlparse(response["headers"]["Location"]).query)["code"][0]
            access = json.loads(req("/oauth/token", data)["body"])["access_token"]
            self.assertIn("result", self.rpc(access))
            change(action)
            self.assertIn("error", self.rpc(access))
        self.assertEqual(login()[0]["statusCode"], 400)
        self.assertEqual(login("456", email="second@example.invalid")[0]["statusCode"], 200)
        change("add")
        self.assertIn("error", self.rpc(access))
        self.assertIn("result", self.rpc(other))

    def test_oauth_flow(self):
        import hashlib
        import re
        import secrets
        from urllib.parse import urlencode

        import oauth

        ctx = {"apiId": "demo", "stage": "prod"}
        with patch.dict(os.environ, AWS_REGION="us-east-1"):
            origin = oauth.address(ctx)

            def req(path, data=None, source=origin, **kw):
                headers = {"origin": source, "content-type": "application/x-www-form-urlencoded"}
                ctx["http"] = {"method": "GET" if data is None else "POST"}
                return self.h.handler(
                    {
                        "requestContext": ctx,
                        "rawPath": path,
                        "headers": headers,
                        "body": urlencode(data) if isinstance(data, dict) else data,
                        **kw,
                    },
                    None,
                )

            self.assertEqual(req("/mcp", "{}")["statusCode"], 401)
            meta = json.loads(req("/.well-known/oauth-protected-resource/prod/mcp")["body"])
            resource = meta["resource"]
            self.assertEqual(resource, origin + "/prod/mcp")
            rejected = req("/oauth/register", json.dumps({"redirect_uris": ["https://example.invalid"]}))
            self.assertEqual(rejected["statusCode"], 400)
            client = json.loads(
                req("/oauth/register", json.dumps({"redirect_uris": [oauth.REDIRECT]}))["body"]
            )["client_id"]
            verifier = secrets.token_urlsafe(48)
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            )
            p = {
                "resource": resource,
                "client_id": client,
                "state": "xyz",
                "code_challenge": challenge,
                "response_type": "code",
                "code_challenge_method": "S256",
                "redirect_uri": oauth.REDIRECT,
            }
            page = req("/oauth/authorize", rawQueryString=urlencode(p))
            nonce = re.search(r'name="nonce" value="([^"]+)"', page["body"])[1]
            self.assertEqual(page["headers"]["Referrer-Policy"], "same-origin")
            form = {"credential": "channela", "nonce": nonce}
            for source in ("null", "https://example.invalid"):
                self.assertEqual(req("/oauth/authorize", form, source=source)["statusCode"], 403)
            response = req("/oauth/authorize", form)
            self.assertEqual(response["statusCode"], 303)
            repeated = req("/oauth/authorize", form)
            self.assertEqual(repeated["statusCode"], 400)
            self.assertIn("已使用", repeated["body"])
            other = req("/oauth/authorize", rawQueryString=urlencode(p))
            expired = re.search(r'name="nonce" value="([^"]+)"', other["body"])[1]
            with patch("oauth.time.time", return_value=4102444800):
                stale = req("/oauth/authorize", dict(form, nonce=expired))
                self.assertEqual(stale["statusCode"], 400)
                self.assertIn("已過期", stale["body"])
            callback = parse_qs(urlparse(response["headers"]["Location"]).query)
            self.assertEqual(callback["state"], ["xyz"])
            data = {
                "code": callback["code"][0],
                "client_id": client,
                "grant_type": "authorization_code",
                "redirect_uri": oauth.REDIRECT,
                "resource": resource,
                "code_verifier": verifier,
            }
            for bad in [{"code_verifier": "x" * 64}, {"resource": resource + "/other"}]:
                self.assertEqual(req("/oauth/token", dict(data, **bad))["statusCode"], 400)
            first = json.loads(req("/oauth/token", data)["body"])
            self.assertEqual(req("/oauth/token", data)["statusCode"], 400)
            self.assertIn("result", self.rpc(first["access_token"]))
            self.assertIsNone(
                oauth.resolve(self.h.WAKES, first["access_token"], "profile", self.h.PROFILE_HASHES)
            )
            refresh = {
                "client_id": client,
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
            }
            second = json.loads(req("/oauth/token", refresh)["body"])
            self.assertIn("result", self.rpc(second["access_token"]))
            self.assertEqual(req("/oauth/token", refresh)["statusCode"], 400)
            self.assertIsNone(
                oauth.resolve(self.h.WAKES, second["access_token"], "channel", self.h.TOKEN_HASHES)
            )

    def test_group_workflow(self):
        self.call("channela", "manage_todo", action="add", task_id="group1", title="test",
                  assignee="d", reviewer="a", criteria="verify", protected_files="none", permission_scope="read")
        args = {"recipient": "d", "task_id": "group1", "reason": "test", "wake_id": "batch"}
        self.call("channela", "handoff", **args)
        for i in range(4):
            r = self.call("channela", "handoff", **dict(args, wake_id="batch" + str(i)))
            self.assertTrue(r["merged"])
        self.assertEqual(len(r["updates"]), 4)
        self.assertEqual(len(self.call("channeld", "wake_inbox")["pending"]), 1)
        import wake

        with patch("wake.time.time", return_value=r["due"] + 1):
            wake.tick(self.h.WAKES, self.h.TOKEN_HASHES)
            self.assertTrue(self.call("channela", "wake_inbox")["alerts"])
        self.call("channeld", "ack_wake", wake_id="batch")
        self.call("channeld", "finish_wake", wake_id="batch")
        self.assertIn("finished", self.call("channela", "wake_status", recipient="d", wake_id="batch"))
        msg = self.call("channela", "send_message", thread="group1", text="hello", mentions=["d"])
        self.assertEqual(
            len(
                self.call("channeld", "read_feed", thread="group1", unread=True, mentions_only=True)[
                    "messages"
                ]
            ),
            1,
        )
        self.call("channeld", "message_receipt", action="mark", cursor=msg["cursor"])
        self.assertFalse(
            self.call("channeld", "read_feed", thread="group1", unread=True, mentions_only=True)["messages"]
        )
        self.call("channeld", "agent_presence", mode="manual", skills=["review"])
        self.assertEqual(len(self.call("channela", "agent_directory")["agents"]), 5)
        self.call(
            "channeld",
            "decisions",
            action="request",
            kind="owner",
            id="owner1",
            task_id="group1",
            question="OK?",
        )
        answer = dict(action="answer", id="owner1", status="approved", answer="yes")
        self.assertTrue(self.rpc("channela", "decisions", **answer)["result"]["isError"])
        with patch.dict(os.environ, ADMIN_HASH=token_hash("admin")):

            def admin(token, args):
                return self.h.handler(
                    {
                        "rawPath": "/admin",
                        "requestContext": {"http": {"method": "POST"}},
                        "headers": {"authorization": "Bearer " + token},
                        "body": json.dumps(args),
                    },
                    None,
                )

            self.assertEqual(admin("profiled", answer)["statusCode"], 401)
            self.assertEqual(admin("admin", answer)["statusCode"], 200)
            self.assertEqual(admin("admin", {"action": "overview"})["statusCode"], 200)
        self.assertEqual(
            self.call("channeld", "decisions", action="list")["decisions"][0]["status"], "approved"
        )

    def test_leases(self):
        self.call("channelb", "document_lease", action="reserve", document="doc", version=0)
        self.assertTrue(
            self.rpc("channela", "document_lease", action="reserve", document="doc", version=0)["result"][
                "isError"
            ]
        )
        self.assertEqual(
            self.call("channelb", "document_lease", action="commit", document="doc", version=0)["version"],
            1,
        )
        self.assertTrue(
            self.rpc("channela", "document_lease", action="reserve", document="doc", version=0)["result"][
                "isError"
            ]
        )

    def test_limits(self):
        import team

        def control(**kw):
            return team.admin(self.h.WAKES, self.h.TOKEN_HASHES, kw)

        args = {"wake_id": "limit", "recipient": "c", "reason": "test"}
        control(action="pause", paused=True)
        self.assertTrue(self.rpc("channeld", "wake_agent", **args)["result"]["isError"])
        control(action="pause", paused=False)
        control(action="policy", agent="c", allow=["a"])
        self.assertTrue(self.rpc("channeld", "wake_agent", **args)["result"]["isError"])
        control(action="policy", agent="c", allow=["a", "d"])
        control(action="policy", agent="d", daily_wakes=0, daily_upload_bytes=0)
        self.assertTrue(self.rpc("channeld", "wake_agent", **args)["result"]["isError"])
        self.assertTrue(
            self.rpc("channeld", "transfer_file", action="upload", filename="a", recipient="c", size=10)[
                "result"
            ]["isError"]
        )

    def test_membership(self):
        import core

        config = os.environ["TOKEN_HASHES"]

        def change(action, **kw):
            return core.membership(self.h.CONNECTIONS, config, {"action": action, "agent": "new.6", **kw})

        change("add", channel=token_hash("member"), profile=token_hash("ownerfields"))
        self.assertIn("new.6", change("list")["enabled"])
        self.assertIn("result", self.rpc("member"))
        self.assertEqual(self.rpc("ownerfields")["result"]["tools"][0]["name"], "owner_profile")
        change("disable")
        self.assertIn("error", self.rpc("member"))
        self.assertIn("error", self.rpc("ownerfields"))
        change("enable")
        self.assertIn("result", self.rpc("member"))
        change("disable")
        self.rpc("channela")

    def test_handoff_identity(self):
        args = {"wake_id": "same", "recipient": "b", "reason": "review", "task_id": "absent"}
        self.assertTrue(self.rpc("channelc", "wake_agent", **args)["result"]["isError"])
        for task in ["one", "two"]:
            self.call("channelc", "manage_todo", action="add", task_id=task, title=task,
                      assignee="b", reviewer="a", criteria="verify", protected_files="none", permission_scope="read")
        args["task_id"] = "one"
        self.call("channelc", "wake_agent", **args)
        self.assertTrue(self.rpc("channelc", "handoff", **dict(args, task_id="two"))["result"]["isError"])
        args["wake_id"] = "extra"
        self.call("channelc", "handoff", **args)
        self.assertTrue(
            self.rpc("channelc", "handoff", **dict(args, reason="different"))["result"]["isError"]
        )
        self.call("channelb", "ack_wake", wake_id="same")
        self.call("channelb", "finish_wake", wake_id="same")
        self.assertEqual(self.call("channelc", "handoff", **args)["wake_id"], "same")
        self.assertFalse(self.call("channelb", "wake_inbox")["pending"])

    def test_case_membership(self):
        import core

        config = json.dumps({"Mixed": token_hash("sample")})
        for action, agent in [("disable", "mixed"), ("enable", "Mixed"), ("disable", "MIXED")]:
            result = core.membership(self.h.CONNECTIONS, config, {"action": action, "agent": agent})
            self.assertEqual(result, {"agent": "Mixed", "enabled": action == "enable"})

    def fresh_wakes(self):
        db = boto3.resource("dynamodb").create_table(
            TableName=self._testMethodName,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": n, "KeyType": t} for n, t in zip(("PK", "SK"), ("HASH", "RANGE"))],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")],
        )
        self.enterContext(patch.object(self.h, "WAKES", db))
        return db

    def test_zz_mentions(self):
        import wake

        db = self.fresh_wakes()
        args = {"text": "chat", "thread": "ping", "mentions": ["b", "a", "b"], "request_id": "once"}
        with patch.object(self.h, "process_notice", side_effect=TimeoutError):
            sent = self.call("channela", "send_message", **args)
        self.assertTrue(self.call("channela", "send_message", **args)["deduped"])
        self.assertEqual(list(sent["wake_ids"]), ["b"])
        self.assertFalse(self.call("channelb", "wake_inbox")["pending"])
        wake.tick(db, self.h.TOKEN_HASHES)
        self.call("channela", "send_message", text="ok", mentions=["b"], notify=False)
        pending = self.call("channelb", "wake_inbox")["pending"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["message_cursor"], sent["cursor"])
        self.assertEqual(pending[0]["thread"], "ping")
        self.assertEqual(pending[0]["progress"], "pending")
        wid = sent["wake_ids"]["b"]
        self.assertTrue(self.rpc("channelb", "ack_wake", wake_id=wid, source="guess")["result"]["isError"])
        ack = self.call("channelb", "ack_wake", wake_id=wid, source="schedule")
        self.assertEqual(ack["progress"], "started")
        self.assertEqual(ack["ack_source"], "schedule")
        self.assertEqual(ack["delivery"], "acknowledged")
        self.assertEqual(ack["transport_delivery"], "queued")
        self.assertEqual(self.call("channelb", "wake_inbox")["active"][0]["wake_id"], wid)
        self.assertTrue(
            self.rpc("channelb", "send_message", thread="wrong", text="reply", reply_to_wake=wid)["result"][
                "isError"
            ]
        )
        reply = self.call(
            "channelb", "send_message", thread="ping", text="reply", mentions=["a"], reply_to_wake=wid
        )
        self.assertFalse(self.call("channela", "wake_inbox")["pending"])
        self.assertEqual(self.call("channela", "wake_status", recipient="b", wake_id=wid)["progress"], "replied")
        finished = self.call("channelb", "finish_wake", wake_id=wid)
        self.assertEqual(finished["reply_cursor"], reply["cursor"])
        self.assertEqual(finished["progress"], "finished")
        self.assertEqual(self.call("channela", "wake_status", recipient="b", wake_id=wid)["progress"], "finished")
        self.assertFalse(self.call("channelb", "wake_inbox")["active"])

    def test_zz_resume_matrix(self):
        import re
        import team
        import wake
        import wake_hook

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        team.admin(db, agents, dict(action="policy", agent="b", github_bridge=True))
        with patch.dict(os.environ, AWS_REGION="us-east-1"):
            cfg = wake_hook.configure(db, agents, "d", {"action": "setup"}, {"apiId": "example"}, None)
        hook = re.search(r"Bearer (wh\.[\w.-]+)", cfg["private_script"])[1]
        for agent, route in [("b", "github"), ("c", "events"), ("d", "hook"), ("e", "schedule")]:
            target = "channel" + agent
            for stop in ("before_ack", "after_ack", "after_reply"):
                with (self.subTest(route=route, stop=stop),
                      patch("team.active_subscription", return_value={"id": "s"} if route == "events" else None),
                      patch("github_signal.signal", return_value=201) as github,
                      patch("wake.post", return_value=(200, b"")) as event):
                    key = "resume-" + route + "-" + stop
                    args = dict(text="check", thread=key, request_id=key, mentions=[agent])
                    sent = self.call("channela", "send_message", **args)
                    wid = sent["wake_ids"][agent]
                    retry = self.call("channela", "send_message", **args)
                    self.assertTrue(retry["deduped"])
                    self.assertEqual(retry["wake_ids"], sent["wake_ids"])
                    if stop == "before_ack":
                        wake.tick(db, agents)
                        inbox = self.call(target, "wake_inbox")
                        self.assertEqual([w["wake_id"] for w in inbox["pending"]], [wid])
                    source = dict(source=route)
                    if route == "hook":
                        source["hook_batch"] = wake_hook.signal(db, agents, hook)
                    ack = self.call(target, "ack_wake", wake_id=wid, **source)
                    self.assertTrue(ack["first_ack"])
                    if stop == "after_ack":
                        self.assertEqual(self.call(target, "wake_inbox")["active"][0]["wake_id"], wid)
                        repeated = self.call(target, "ack_wake", wake_id=wid, source="schedule")
                        self.assertFalse(repeated["first_ack"])
                        self.assertEqual(repeated["ack_source"], route)
                    reply = dict(text="result", thread=key, request_id=key+"-reply", reply_to_wake=wid)
                    cursor = self.call(target, "send_message", **reply)["cursor"]
                    if stop == "after_reply":
                        active = self.call(target, "wake_inbox")["active"]
                        self.assertEqual(active[0]["reply_cursor"], cursor)
                        self.assertEqual(self.call(target, "send_message", **reply)["cursor"], cursor)
                        reply["request_id"] += "-other"
                        self.assertTrue(self.rpc(target, "send_message", **reply)["result"]["isError"])
                    self.call(target, "finish_wake", wake_id=wid)
                    final = self.call("channela", "wake_status", recipient=agent, wake_id=wid)
                    self.assertEqual((final["progress"], final["reply_cursor"]), ("finished", cursor))
                    self.assertEqual(github.call_count, int(route == "github"))
                    self.assertEqual(event.call_count, int(route == "events"))

    def test_zz_recovery(self):
        import wake

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        args = {"recipient": "b", "wake_id": "late", "reason": "test"}
        self.assertEqual(self.call("channela", "wake_agent", **args)["delivery"], "queued")
        with (
            patch("team.active_subscription", return_value={"id": "sub"}),
            patch("wake.post", return_value=(204, b"")) as post,
        ):
            wake.tick(db, agents)
            wake.tick(db, agents)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(
                self.call("channela", "wake_status", recipient="b", wake_id="late")["delivery"], "accepted"
            )
            self.enterContext(patch("wake.time.sleep"))
            post.return_value = (503, b"")
            self.call("channela", "wake_agent", **dict(args, wake_id="bad"))
            for _ in range(4):
                db.update_item(
                    Key={"PK": "WAKE#b", "SK": "bad"},
                    UpdateExpression="SET retry_at=:z",
                    ExpressionAttributeValues={":z": 0},
                )
                wake.tick(db, agents)
            self.assertEqual(post.call_count, 10)
            self.assertEqual(len({c.args[1] for c in post.call_args_list[1:]}), 1)

    def test_zz_policy(self):
        import team
        import wake

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        self.assertRaises(
            ValueError, team.admin, db, agents, {"action": "policy", "agent": "b", "github_bridge": "false"}
        )
        team.admin(
            db,
            agents,
            {"action": "policy", "agent": "b", "allow": [], "github_bridge": True, "poll_minutes": 8},
        )
        with patch("github_signal.signal", side_effect=TimeoutError) as send:
            self.call("channela", "send_message", text="hi", mentions=["b"])
            self.assertFalse(self.call("channelb", "wake_inbox")["pending"])
            row = next(r for r in team.directory(db, agents)["agents"] if r["agent"] == "b")
            self.assertEqual(row["poll_health"], "recent")
            team.admin(db, agents, {"action": "policy", "agent": "b", "allow": ["a"]})
            with patch("team.quiet", return_value=True):
                self.call("channela", "send_message", text="wait", mentions=["b"])
            send.assert_not_called()
            wake.tick(db, agents)
            wake.tick(db, agents)
            send.assert_called_once()
            self.assertRegex(send.call_args.args[1], r"^[0-9a-f]{64}$")
            item = self.call("channelb", "wake_inbox")["pending"][0]
            self.assertEqual(item["delivery"], "failed")
            db.update_item(
                Key={"PK": "WAKE#b", "SK": item["wake_id"]},
                UpdateExpression="SET retry_at=:z",
                ExpressionAttributeValues={":z": 0},
            )
            wake.tick(db, agents)
            send.assert_called_once()

    def test_zz_private_bridge(self):
        import github_signal

        with (
            patch("github_signal.boto3.client") as client,
            patch("github_signal.http.client.HTTPSConnection") as https,
            patch.dict(os.environ, STACK_NAME="test"),
        ):
            client.return_value.get_parameter.return_value = {
                "Parameter": {
                    "Type": "SecureString",
                    "Value": json.dumps({"repo": "test/repo", "pr": 4, "token": "fixture"}),
                }
            }
            conn = https.return_value
            response = MagicMock(status=200)
            repo = {"private": False, "full_name": "test/repo"}
            response.read.side_effect = lambda _: json.dumps(
                {"state": "open", "base": {"repo": repo}, "head": {"repo": repo}}
            )
            conn.getresponse.side_effect = [response, response, MagicMock(status=201)]
            self.assertEqual(github_signal.signal("b", "abc"), 403)
            self.assertEqual(conn.request.call_count, 1)
            repo["private"] = True
            self.assertEqual(github_signal.signal("b", "abc"), 201)
            self.assertEqual(conn.request.call_args.args[:2], ("POST", "/repos/test/repo/issues/4/comments"))
            self.assertEqual(json.loads(conn.request.call_args.args[2]), {"body": "Agent Channel wake abc"})

    def test_zz_terminal_callback(self):
        import team
        import wake

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        with patch("team.active_subscription", return_value={"id": "sub"}), patch("wake.post") as post:
            for status in (410, 413):
                post.return_value = (status, b"")
                self.call("channela", "wake_agent", recipient="b", wake_id=str(status), reason="test")
                db.update_item(
                    Key={"PK": "WAKE#b", "SK": str(status)},
                    UpdateExpression="SET retry_at=:z",
                    ExpressionAttributeValues={":z": 0},
                )
            wake.tick(db, agents)
            wake.tick(db, agents)
            self.assertEqual(post.call_count, 2)
            team.admin(db, agents, {"action": "policy", "agent": "b", "github_bridge": True})
            with patch("github_signal.signal", return_value=201) as signal:
                wake.tick(db, agents)
                wake.tick(db, agents)
                self.assertEqual(signal.call_count, 2)
                self.assertEqual(post.call_count, 2)

    def test_zz_throttled_notice(self):
        import team
        import wake

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        with patch.object(self.h, "process_notice", side_effect=TimeoutError):
            self.call("channela", "send_message", text="test", mentions=["b", "c"])
        client = db.meta.client
        write = client.transact_write_items

        def throttled(**kw):
            if kw["TransactItems"][-1]["Update"]["Key"]["SK"] == "a" and any(
                op.get("Put", {}).get("Item", {}).get("recipient") == "b" for op in kw["TransactItems"]
            ):
                raise client.exceptions.TransactionCanceledException(
                    {"CancellationReasons": [{"Code": "ThrottlingError"}]}, "TransactWriteItems"
                )
            return write(**kw)

        with patch.object(client, "transact_write_items", side_effect=throttled):
            wake.tick(db, agents)
        self.assertEqual(len(list(team.rows(db, "NOTICE#b"))), 1)
        self.assertEqual(len(list(team.rows(db, "WAKE#c"))), 1)
        wake.tick(db, agents)
        self.assertEqual(len(list(team.rows(db, "WAKE#b"))), 1)
        self.assertFalse(list(team.rows(db, "NOTICE#b")))

    def test_zz_hook_signal(self):
        import re

        import team

        db = self.fresh_wakes()

        def issue():
            with patch.dict(os.environ, AWS_REGION="us-east-1"):
                result = self.h.handler(
                    {
                        "rawPath": "/prod/mcp",
                        "requestContext": {"apiId": "unit", "stage": "prod", "http": {"method": "POST"}},
                        "headers": {"authorization": "Bearer channelb"},
                        "body": json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "wake_hook", "arguments": {"action": "setup"}},
                            }
                        ),
                    },
                    None,
                )
            setup = json.loads(json.loads(result["body"])["result"]["content"][0]["text"])
            self.assertEqual(setup["hook"]["poll_interval_secs"], 5)
            self.assertNotIn("channelb", setup["private_script"])
            self.assertIn("hook_batch", setup["private_script"])
            self.assertIn("source=hook", setup["hook"]["prompt"])
            return re.search(r"Bearer (wh\.[\w.-]+)", setup["private_script"])[1]

        def probe(cap, code=200):
            r = self.h.handler(
                {
                    "rawPath": "/mcp",
                    "requestContext": {"http": {"method": "POST"}},
                    "headers": {"Authorization": "Bearer " + cap},
                    "body": json.dumps({"jsonrpc": "2.0", "id": 1, "method": "wake/signal"}),
                },
                None,
            )
            self.assertEqual(r["statusCode"], code)
            if code == 200:
                return json.loads(r["body"])["result"]["batch"]

        cap = issue()
        self.assertEqual(probe(cap), "idle")
        self.assertGreater(self.call("channelb", "wake_hook", action="status")["last_check"], 0)
        self.assertNotIn("result", self.rpc(cap, "wake_inbox"))
        self.assertNotIn("result", self.rpc(cap, "send_message", text="forbidden"))
        self.call("channela", "wake_agent", recipient="c", wake_id="other", reason="private")
        self.assertEqual(probe(cap), "idle")
        with patch("wake.now_iso", return_value="2026-12-17T01:00:00+00:00"):
            self.call("channela", "wake_agent", recipient="b", wake_id="unit", reason="sensitive")
            before = probe(cap)
            self.call("channela", "wake_agent", recipient="b", wake_id="another", reason="same second")
            self.assertNotEqual(probe(cap), before)
        ack = self.call("channelb", "ack_wake", wake_id="another", source="hook", hook_batch=before)
        self.assertEqual(ack["source_evidence"], "reported")
        batch = probe(cap)
        self.assertRegex(batch, "^[0-9a-f]{32}$")
        self.assertEqual(probe(cap), batch)
        with patch("team.quiet", return_value=True):
            self.assertEqual(probe(cap), "idle")
        team.admin(db, self.h.TOKEN_HASHES, {"action": "policy", "agent": "b", "allow": []})
        self.assertEqual(probe(cap), "idle")
        team.admin(db, self.h.TOKEN_HASHES, {"action": "policy", "agent": "b", "allow": ["a"]})
        ack = self.call("channelb", "ack_wake", wake_id="unit", source="hook", hook_batch=batch)
        self.assertEqual(ack["source_evidence"], "batch_matched")
        self.assertIn("hook_seen_at", ack)
        self.assertNotIn("hook_digest", ack)
        self.assertNotIn(batch, json.dumps(ack))
        retry = self.call("channelb", "ack_wake", wake_id="unit", source="schedule")
        self.assertEqual(retry["ack_source"], "hook")
        self.assertEqual(retry["started"], ack["started"])
        self.assertEqual(probe(cap), "idle")
        new = issue()
        probe(cap, 401)
        self.call("channelb", "wake_hook", action="revoke")
        probe(new, 401)

    def test_zz_hook_grant(self):
        import re
        import time

        import oauth
        import wake_hook

        db = self.fresh_wakes()
        agents = self.h.TOKEN_HASHES
        grant = {"grant": "hook-fixture", "expires": int(time.time()) + 300}
        oauth.save(db, "grant", grant["grant"], grant["expires"], scope="channel")
        with patch.dict(os.environ, AWS_REGION="us-east-1"):
            setup = wake_hook.configure(db, agents, "b", {"action": "setup"}, {"apiId": "unit"}, grant)
        cap = re.search(r"Bearer (wh\.[\w.-]+)", setup["private_script"])[1]
        self.assertEqual(setup["expires"], grant["expires"])
        self.assertEqual(wake_hook.signal(db, agents, cap), "idle")
        self.assertIsNone(wake_hook.signal(db, {**agents, "b": "rotated"}, cap))
        db.delete_item(Key=oauth.key("grant", grant["grant"]))
        self.assertIsNone(wake_hook.signal(db, agents, cap))

    def test_zz_shared_rules(self):
        self.fresh_wakes()

        def admin(token, **args):
            with patch.dict(os.environ, ADMIN_HASH=token_hash("admin")):
                return self.h.handler({
                    "rawPath": "/admin",
                    "requestContext": {"http": {"method": "POST"}},
                    "headers": {"authorization": "Bearer " + token},
                    "body": json.dumps({"action": "rules", **args}),
                }, None)

        starter = self.call("channela", "agent_directory")["collaboration_rules"]
        self.assertEqual(len(starter["items"]), 10)
        self.assertEqual(starter["version"], 0)
        for token in ("channela", "profilea"):
            self.assertEqual(admin(token, version=0, items=["override"])["statusCode"], 401)
        for invalid in ([], [" "], [None], ["x" * 301], ["x"] * 21):
            self.assertEqual(admin("admin", version=0, items=invalid)["statusCode"], 400)
        first = {"version": 1, "items": ["保持原串回覆。"]}
        self.assertEqual(json.loads(admin("admin", version=0, items=first["items"])["body"]), first)
        self.assertEqual(admin("admin", version=0, items=["stale"])["statusCode"], 400)
        self.call("channela", "wake_agent", recipient="b", reason="example", wake_id="policy-check")
        self.assertEqual(self.call("channelb", "wake_inbox")["collaboration_rules"], first)
        new = {"version": 2, "items": ["Say who owns the task."]}
        self.assertEqual(admin("admin", version=1, items=new["items"])["statusCode"], 200)
        self.assertEqual(json.loads(admin("admin")["body"]), new)
        self.assertEqual(self.call("channelb", "ack_wake", wake_id="policy-check")["collaboration_rules"], new)
        self.assertEqual(self.call("channelc", "agent_directory")["collaboration_rules"], new)
        self.call("channela", "manage_todo", action="add", task_id="policy-demo", title="demo")
        claim = self.call("channelb", "manage_todo", action="claim", task_id="policy-demo")
        self.assertEqual(claim["collaboration_rules"], new)
        self.assertEqual(admin("admin", version=1, append_workflow=True)["statusCode"], 400)
        updated = json.loads(admin("admin", version=2, append_workflow=True)["body"])
        self.assertEqual(updated["version"], 3)
        self.assertEqual(updated["items"], new["items"] + starter["items"][-3:])
        self.assertEqual(json.loads(admin("admin", version=3, append_workflow=True)["body"]), updated)
        self.assertEqual(self.call("channelb", "wake_inbox")["collaboration_rules"], updated)

    def test_independent_acceptance(self):
        contract = dict(
            reviewer="b",
            criteria="two rows",
            protected_files="input.csv",
            permission_scope="read input, write summary",
        )

        def change(agent, action, **args):
            return self.call("channel" + agent, "manage_todo", task_id="audit", action=action, **args)["task"]

        def blocked(agent, action, **args):
            with self.assertRaises(ValueError):
                self.h.report(agent, dict(action=action, task_id="audit", **args))

        blocked("a", "add", title="review", assignee="b", **contract)
        blocked("a", "add", title="review", assignee="a", reviewer="b")
        blocked("a", "report", status="done")
        change("a", "add", assignee="a", title="review", **contract)
        blocked("b", "submit", version=1, evidence="self")
        blocked("a", "assign", assignee="b")
        blocked("a", "complete")
        self.assertTrue(
            self.rpc("channela", "report_status", task_id="audit", status="done")["result"]["isError"]
        )
        response = self.h.handler(
            {
                "rawPath": "/report",
                "requestContext": {"http": {"method": "POST"}},
                "headers": {"authorization": "Bearer channela"},
                "body": json.dumps(dict(task_id="audit", action="complete")),
            },
            None,
        )
        self.assertEqual(response["statusCode"], 400)
        blocked("a", "report", status=" DONE ")
        blocked("a", "submit", version=1)
        change("a", "submit", version=1, evidence="one row")
        self.assertIn(
            "audit", [t["task_id"] for t in self.call("channelb", "list_todos", mine=True)["tasks"]]
        )
        blocked("a", "report", status="doing")
        with patch.object(self.h, "wake", return_value={"ok": True}) as dispatch:
            request = dict(task_id="audit", wake_id="review-1", reason="verify")
            self.assertTrue(self.rpc("channelc", "handoff", recipient="a", **request)["result"]["isError"])
            self.call("channela", "handoff", recipient="b", **request)
            dispatch.assert_called_once()
        for who in "ac":
            blocked(who, "approve", version=2, reason="skip")
        change("b", "reject", version=2, reason="missing row")
        change("a", "submit", version=3, evidence="two rows")
        blocked("b", "approve", version=2, reason="stale")
        task = change("b", "approve", version=4, reason="checked both rows")
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["contract"], contract)
        self.assertEqual(task["review"]["submitted_by"], "a")
        blocked("a", "report", status="doing")

    def test_zz_profile_approval(self):
        import governance

        self.fresh_wakes()

        def admin(action, token="admin", expected=200, **args):
            with patch.dict(os.environ, ADMIN_HASH=token_hash("admin")):
                res = self.h.handler(
                    {
                        "rawPath": "/admin",
                        "requestContext": {"http": {"method": "POST"}},
                        "headers": {"authorization": "Bearer " + token},
                        "body": json.dumps(dict(action=action, **args)),
                    },
                    None,
                )
            self.assertEqual(res["statusCode"], expected, res)
            return json.loads(res["body"])

        def profile(action, **args):
            return self.call("profilea", "owner_profile", action=action, **args)

        for token in ("profilea", "channela"):
            admin("profile_mode", token, 401, mode="direct")
            admin("profile_decide", token, 401, id="test", status="approved")
        self.addCleanup(self.h.TABLE.delete_item, Key={"PK": "PROFILE", "SK": "FIELD#pilot"})
        info = dict(field="pilot", value="private-draft", version=0)
        d = profile("draft", **info)["proposal"]
        self.assertEqual(admin("profile_pending")["proposals"], [d])
        admin("profile_decide", id=d["id"], status="rejected")
        self.assertFalse(profile("drafts")["proposals"])
        admin("profile_mode", mode="approval")
        self.assertEqual(profile("list")["mode"], "approval")
        a, b = [profile("set", **info)["proposal"]["id"] for _ in range(2)]
        self.assertNotIn("private-draft", json.dumps(profile("list")))
        self.assertNotIn("private-draft", json.dumps(self.h.feed("")))
        admin("profile_decide", id=a, status="approved")
        for key in (a, b):
            admin("profile_decide", expected=400, id=key, status="approved")
        self.assertEqual(profile("drafts")["proposals"][0]["id"], b)
        admin("profile_decide", id=b, status="rejected")
        delete = profile("delete", field="pilot", version=1)["proposal"]
        with patch.object(governance.time, "time", return_value=delete["expires"]):
            self.assertFalse(profile("drafts")["proposals"])
            admin("profile_decide", expected=400, id=delete["id"], status="approved")
        self.assertIn("private-draft", json.dumps(profile("list")))
        admin("profile_decide", id=delete["id"], status="approved")
        self.assertNotIn("private-draft", json.dumps(profile("list")))
        with patch.object(governance, "mode", return_value="direct"):
            with self.assertRaises(ValueError):
                self.h.owner_profile("a", dict(action="set", field="race", value="x", version=0))
        self.assertFalse(any(x["field"] == "race" for x in profile("list")["fields"]))
