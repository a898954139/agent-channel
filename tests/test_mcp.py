import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from mcp_protocol import handle_mcp


def fake_report(agent, args):
    if args.get("status") not in ("todo", "doing", "blocked", "done"):
        raise ValueError("bad status")
    return {"ok": True, "from": agent, "task_id": args["task_id"]}


def call(method, params=None, req_id=1):
    return handle_mcp(
        {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        "alpha", fake_report, lambda: [{"task_id": "a"}], lambda since: [],
    )


class TestMcp(unittest.TestCase):
    def test_initialize_and_tools_list(self):
        init = call("initialize", {"protocolVersion": "2025-03-26"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-channel")
        tools = call("tools/list")["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["report_status", "list_tasks", "read_feed", "wake_agent", "wake_inbox", "ack_wake", "wake_status", "transfer_file", "send_message", "manage_todo", "list_todos"])

    def test_tools_call_report(self):
        out = call("tools/call", {"name": "report_status", "arguments": {
            "task_id": "form-friday", "status": "doing"}})
        self.assertFalse(out["result"]["isError"])
        self.assertIn("form-friday", out["result"]["content"][0]["text"])

    def test_bad_status_is_tool_error_not_crash(self):
        out = call("tools/call", {"name": "report_status", "arguments": {
            "task_id": "x", "status": "nope"}})
        self.assertTrue(out["result"]["isError"])

    def test_notification_has_no_response(self):
        self.assertIsNone(handle_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            "alpha", fake_report, list, lambda s: []))


if __name__ == "__main__":
    unittest.main()
