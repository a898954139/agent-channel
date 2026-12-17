#!/usr/bin/env python3
"""Forward MCP stdio to the remote tool set for this credential."""
import json
import sys
from urllib.error import URLError

from agent_client import call


def main():
    for line in sys.stdin.buffer:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("expected JSON-RPC object")
            result = call("POST", "/mcp", request)
        except (URLError, OSError, ValueError):
            result = {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                      "error": {"code": -32603, "message": "Invalid message or channel unavailable"}}
        if result is not None and (not isinstance(request, dict) or "id" in request):
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
