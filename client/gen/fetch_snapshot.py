#!/usr/bin/env python3
"""Refresh client/spec/tools-list.json, the generator's only input.

Either fetch an anonymous tools/list from an O++ MCP endpoint (QA by default;
follows nextCursor), or normalize a file that already holds a tools/list
result, a JSON-RPC response, or the tool array printed from o_plus_plus
`readLaunchToolContract()`:

    python3 client/gen/fetch_snapshot.py
    python3 client/gen/fetch_snapshot.py --from-file catalog.json

Then run `python3 client/gen/generate.py`. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://qa.agent.syntropi.ai/mcp"
SNAPSHOT = Path(__file__).resolve().parent.parent / "spec" / "tools-list.json"


def _rpc(url: str, request_id: int, params: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "tools/list", "params": params}).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": "2025-06-18",
        "user-agent": "opp-client-generator",
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        text = response.read().decode("utf-8")
    return _parse_rpc(text, request_id)


def _parse_rpc(text: str, request_id: int) -> dict[str, Any]:
    stripped = text.lstrip()
    messages = ([json.loads(stripped)] if stripped.startswith("{") else
                [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")])
    for message in messages:
        if message.get("id") == request_id:
            if "error" in message:
                raise SystemExit(f"tools/list failed: {message['error']}")
            return message["result"]
    raise SystemExit("tools/list returned no response for the request")


def fetch(url: str) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    for request_id in range(1, 100):
        result = _rpc(url, request_id, {"cursor": cursor} if cursor else {})
        tools.extend(result["tools"])
        cursor = result.get("nextCursor")
        if not cursor:
            return tools
    raise SystemExit("tools/list did not finish within 99 pages")


def from_file(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "result" in data:
        data = data["result"]
    return data["tools"] if isinstance(data, dict) else data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", default=DEFAULT_URL)
    source.add_argument("--from-file", type=Path)
    parser.add_argument("--out", type=Path, default=SNAPSHOT)
    options = parser.parse_args(argv)
    tools = from_file(options.from_file) if options.from_file else fetch(options.url)
    options.out.write_text(json.dumps({"tools": tools}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(tools)} tools to {options.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
