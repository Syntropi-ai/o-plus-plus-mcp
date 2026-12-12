"""Behavior of the generated Python client against a fake transport."""
from __future__ import annotations

import inspect
import json
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any

CLIENT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CLIENT / "python"))

from opp_client import TOOL_NAMES, InputValidationError, OppTools, ToolTransport  # noqa: E402

SNAPSHOT = json.loads((CLIENT / "spec" / "tools-list.json").read_text(encoding="utf-8"))["tools"]
SPACE = "s_" + "0" * 32


class FakeTransport:
    """Records calls; paging is the real transport's job, so paginate only records."""

    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.idempotent: list[bool | None] = []
        self.paged: list[tuple[str, dict[str, Any], str | None, bool | None]] = []
        self.responses = list(responses or [])

    def call_tool(self, name: str, arguments: dict[str, Any], *, idempotent: bool | None = None) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        self.idempotent.append(idempotent)
        return self.responses.pop(0) if self.responses else {}

    def paginate(self, name: str, arguments: dict[str, Any], cursor_field: str = "cursor",
                 next_field: str = "next_cursor", items_field: str | None = None, *,
                 idempotent: bool | None = None) -> Iterator[Any]:
        self.paged.append((name, dict(arguments), items_field, idempotent))
        return iter(["item"])


class EveryToolHasAMethod(unittest.TestCase):
    def test_tool_names_match_the_snapshot(self) -> None:
        self.assertEqual(sorted(TOOL_NAMES), sorted(tool["name"] for tool in SNAPSHOT))

    def test_each_method_takes_the_schema_arguments(self) -> None:
        for tool in SNAPSHOT:
            with self.subTest(tool=tool["name"]):
                parameters = inspect.signature(getattr(OppTools, tool["name"])).parameters
                schema = tool["inputSchema"]
                self.assertEqual([p for p in parameters if p != "self"], sorted(
                    schema.get("properties", {}), key=lambda p: p not in schema.get("required", [])))
                required = {p for p, v in parameters.items() if v.default is inspect.Parameter.empty} - {"self"}
                self.assertEqual(required, set(schema.get("required", [])))

    def test_each_tool_reaches_the_transport_only_when_valid(self) -> None:
        for tool in SNAPSHOT:
            with self.subTest(tool=tool["name"]):
                transport = FakeTransport()
                method = getattr(OppTools(transport), tool["name"])
                required = tool["inputSchema"].get("required") or []
                if required:
                    with self.assertRaises(InputValidationError) as raised:
                        method(**{name: None for name in required})
                    self.assertEqual(raised.exception.path, f"arguments.{required[0]}")
                    self.assertEqual(transport.calls, [])
                else:
                    method()
                    self.assertEqual(transport.calls, [(tool["name"], {})])
                    read_only = (tool.get("annotations") or {}).get("readOnlyHint") is True
                    # Writes leave retry to the transport (it retries one only with an idempotency_key).
                    self.assertEqual(transport.idempotent, [True if read_only else None])

    def test_iterators_exist_exactly_for_one_required_array_pages(self) -> None:
        def paged(tool: dict[str, Any]) -> bool:
            output = tool["outputSchema"]
            arrays = [name for name, prop in output.get("properties", {}).items()
                      if prop.get("type") == "array" and name in output.get("required", [])]
            return ("cursor" in tool["inputSchema"].get("properties", {})
                    and "next_cursor" in output.get("properties", {}) and len(arrays) == 1)
        self.assertGreater(sum(map(paged, SNAPSHOT)), 10)
        for tool in SNAPSHOT:
            self.assertEqual(callable(getattr(OppTools, f"iter_{tool['name']}", None)), paged(tool), tool["name"])


class InputValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.transport = FakeTransport()
        self.client = OppTools(self.transport)

    def assert_rejected(self, path: str, call: Any) -> None:
        with self.assertRaises(InputValidationError) as raised:
            call()
        self.assertEqual(raised.exception.path, path)
        self.assertEqual(self.transport.calls, [])

    def test_bounds_enums_and_patterns(self) -> None:
        self.assert_rejected("arguments.query", lambda: self.client.knowledge_search(query=""))
        self.assert_rejected("arguments.limit", lambda: self.client.knowledge_search(query="q", limit=26))
        self.assert_rejected("arguments.scope", lambda: self.client.knowledge_search(query="q", scope="all"))  # type: ignore[arg-type]
        self.assert_rejected("arguments.space_id", lambda: self.client.knowledge_search(query="q", space_id="s_1"))

    def test_wrong_types_are_rejected(self) -> None:
        self.assert_rejected("arguments.query", lambda: self.client.knowledge_search(query=5))  # type: ignore[arg-type]
        self.assert_rejected("arguments.limit", lambda: self.client.knowledge_search(query="q", limit=True))  # type: ignore[arg-type]

    def test_discriminated_unions_must_match_one_shape(self) -> None:
        self.assert_rejected("arguments.target", lambda: self.client.space_set_follow(
            space_id=SPACE, target={"level": "channel"}, following=True))  # type: ignore[typeddict-item]
        self.assert_rejected("arguments.target", lambda: self.client.space_set_follow(
            space_id=SPACE, target={"level": "space", "extra": 1}, following=True))  # type: ignore[typeddict-unknown-key]

    def test_a_nullable_argument_sends_null_only_when_given(self) -> None:
        self.client.space_pull_events(cursor=None)
        self.client.space_pull_events()
        self.client.space_pull_events(cursor="c1", wait_ms=None)
        self.assertEqual(self.transport.calls, [("space_pull_events", {"cursor": None}),
                                                ("space_pull_events", {}),
                                                ("space_pull_events", {"cursor": "c1"})])

    def test_valid_arguments_are_sent_without_omitted_options(self) -> None:
        self.client.knowledge_search(query="retry", scope="community", limit=5)
        self.assertEqual(self.transport.calls, [("knowledge_search", {"query": "retry", "scope": "community", "limit": 5})])


class RoundTrip(unittest.TestCase):
    def test_result_is_returned_as_sent_including_unknown_keys(self) -> None:
        result = {"scope": "community", "matches": [{"path": "a"}], "added_by_a_newer_server": True}
        transport = FakeTransport([result])
        self.assertEqual(OppTools(transport).knowledge_search(query="retry"), result)

    def test_iterator_delegates_paging_to_the_transport(self) -> None:
        transport = FakeTransport()
        items = list(OppTools(transport).iter_space_list_threads(space_id=SPACE, channel_id="general"))
        self.assertEqual(items, ["item"])
        self.assertEqual(transport.paged, [
            ("space_list_threads", {"space_id": SPACE, "channel_id": "general"}, "threads", True)])

    def test_transport_protocol_leaves_paged_retries_to_the_transport(self) -> None:
        # A paged call that omits idempotent must not be treated as retry-safe.
        default = inspect.signature(ToolTransport.paginate).parameters["idempotent"].default
        self.assertIsNone(default)

    def test_iterator_validates_before_the_first_call(self) -> None:
        transport = FakeTransport()
        with self.assertRaises(InputValidationError):
            OppTools(transport).iter_space_list_threads(space_id="nope", channel_id="general")
        self.assertEqual(transport.paged, [])


if __name__ == "__main__":
    unittest.main()
