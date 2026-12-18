"""The generator is deterministic, current, and maps schemas per the server's output-schema contract."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import generate  # noqa: E402


def tool(name: str, input_schema: dict, output_schema: dict) -> dict:
    return {"name": name, "description": f"{name} tool", "inputSchema": input_schema, "outputSchema": output_schema}


class GeneratedFilesAreCurrent(unittest.TestCase):
    def test_regenerating_yields_no_diff(self) -> None:
        first = generate.generate(generate.SNAPSHOT)
        second = generate.generate(generate.SNAPSHOT)
        self.assertEqual(first, second)
        for path, text in first.items():
            with self.subTest(path=path.name):
                self.assertEqual(path.read_text(encoding="utf-8"), text,
                                 "stale generated file; run python3 client/gen/generate.py")

    def test_check_mode_fails_on_drift(self) -> None:
        snapshot = json.loads(generate.SNAPSHOT.read_text(encoding="utf-8"))
        snapshot["tools"] = snapshot["tools"][:-1]
        with tempfile.TemporaryDirectory() as directory:
            drifted = Path(directory) / "tools-list.json"
            drifted.write_text(json.dumps(snapshot), encoding="utf-8")
            self.assertEqual(generate.main(["--snapshot", str(drifted), "--check"]), 1)
        self.assertEqual(generate.main(["--check"]), 0)

    def test_tool_order_in_the_snapshot_does_not_matter(self) -> None:
        snapshot = json.loads(generate.SNAPSHOT.read_text(encoding="utf-8"))
        catalog_a, catalog_b = generate.Catalog(), generate.Catalog()
        a = generate.build_tools(sorted(snapshot["tools"], key=lambda t: t["name"]), catalog_a)
        b = generate.build_tools(generate.load_snapshot(generate.SNAPSHOT), catalog_b)
        self.assertEqual(generate.emit_py_tools(a, "x"), generate.emit_py_tools(b, "x"))


class SchemaMapping(unittest.TestCase):
    def setUp(self) -> None:
        output = {"type": "object", "additionalProperties": False, "required": ["entry", "counts", "items"], "properties": {
            "entry": {"type": "object", "additionalProperties": False, "required": ["id"],
                      "properties": {"id": {"type": "string"}, "note": {"type": ["string", "null"]}}},
            "counts": {"type": "object", "additionalProperties": {"type": "integer"}},
            "deliverable": {"type": "object", "additionalProperties": {}},
            "items": {"type": "array", "items": {"type": "object", "properties": {"n": {"type": "number"}}}},
            "next_cursor": {"type": "string"},
        }}
        inputs = {"type": "object", "additionalProperties": False, "required": ["mode"], "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]}, "cursor": {"type": "string"}}}
        self.catalog = generate.Catalog()
        self.tools = generate.build_tools([tool("demo_list", inputs, output)], self.catalog)

    def test_closed_objects_are_typed_records(self) -> None:
        models = generate.emit_py_models(self.catalog, "x")
        self.assertIn("class DemoListResultEntry(TypedDict):", models)
        self.assertIn("    note: NotRequired[str | None]", models)
        types = generate.emit_ts_types(self.catalog, "x")
        self.assertIn("  note?: string | null;", types)

    def test_typed_maps_and_open_payloads(self) -> None:
        models = generate.emit_py_models(self.catalog, "x")
        self.assertIn("    counts: dict[str, int]", models)
        self.assertIn("    deliverable: NotRequired[dict[str, Any]]", models)
        types = generate.emit_ts_types(self.catalog, "x")
        self.assertIn("  counts: Record<string, number>;", types)
        self.assertIn("  deliverable?: Record<string, unknown>;", types)

    def test_paged_tool_gets_an_iterator_over_its_only_array(self) -> None:
        self.assertEqual(self.tools[0].items_field, "items")
        self.assertIn("def iter_demo_list(", generate.emit_py_tools(self.tools, "x"))
        self.assertIn("iterDemoList(args: T.DemoListArgs)", generate.emit_ts_tools(self.tools, "x"))

    def test_retry_rule_is_explicit_on_calls_and_iterators(self) -> None:
        # demo_list has no readOnlyHint: the transport decides by idempotency_key.
        py, ts = generate.emit_py_tools(self.tools, "x"), generate.emit_ts_tools(self.tools, "x")
        self.assertIn('self._call("demo_list", arguments, None)', py)
        self.assertIn('items_field="items", idempotent=None', py)
        self.assertIn('this.call("demo_list", args, { idempotent: undefined })', ts)
        self.assertIn('{ itemsField: "items", idempotent: undefined }', ts)
        read_only = generate.build_tools(
            [{**tool("demo_list", {"type": "object", "properties": {"cursor": {"type": "string"}}},
                     {"type": "object", "required": ["items"],
                      "properties": {"items": {"type": "array"}, "next_cursor": {"type": "string"}}}),
              "annotations": {"readOnlyHint": True}}], generate.Catalog())
        self.assertIn('items_field="items", idempotent=True', generate.emit_py_tools(read_only, "x"))
        self.assertIn('{ itemsField: "items", idempotent: true }', generate.emit_ts_tools(read_only, "x"))

    def test_idempotent_hint_writes_are_retried_like_reads(self) -> None:
        upsert = {**tool("set_thing", {"type": "object", "properties": {"on": {"type": "boolean"}}}, {"type": "object"}),
                  "annotations": {"readOnlyHint": False, "idempotentHint": True}}
        built = generate.build_tools([upsert], generate.Catalog())
        self.assertIn('self._call("set_thing", arguments, True)', generate.emit_py_tools(built, "x"))
        self.assertIn('this.call("set_thing", args, { idempotent: true })', generate.emit_ts_tools(built, "x"))

    def test_optional_array_gets_no_iterator_as_in_knowledge_get(self) -> None:
        # knowledge_get returns versions only with include_history; it is not a page.
        snapshot = {t["name"]: t for t in generate.load_snapshot(generate.SNAPSHOT)}
        built = generate.build_tools([snapshot["knowledge_get"]], generate.Catalog())
        self.assertIsNone(built[0].items_field)
        self.assertNotIn("def iter_knowledge_get(", generate.emit_py_tools(built, "x"))
        self.assertNotIn("iterKnowledgeGet(", generate.emit_ts_tools(built, "x"))

    def test_paged_items_are_the_only_required_array(self) -> None:
        output = {"type": "object", "required": ["members", "next_cursor"], "properties": {
            "members": {"type": "array", "items": {"type": "string"}},
            "next_cursor": {"type": ["string", "null"]},
            "org_contacts": {"type": "array", "items": {"type": "string"}},
        }}
        paged = generate.build_tools(
            [tool("people", {"type": "object", "properties": {"cursor": {"type": "string"}}}, output)],
            generate.Catalog())
        self.assertEqual(paged[0].items_field, "members")

    def test_union_members_sharing_a_const_are_named_by_position(self) -> None:
        member = {"type": "object", "properties": {"state": {"type": "string", "const": "active"}}}
        output = {"type": "object", "properties": {"entry": {"anyOf": [member, {**member, "required": ["state"]}]}}}
        catalog = generate.Catalog()
        generate.build_tools([tool("pair", {"type": "object"}, output)], catalog)
        self.assertEqual([n.name for n in catalog.objects][1:], ["PairResultEntryOption1", "PairResultEntryOption2"])

    def test_nullable_input_defaults_to_unset_and_keeps_an_explicit_null(self) -> None:
        nullable = {"type": "object", "properties": {"x": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}
        py = generate.emit_py_tools(generate.build_tools([tool("pull", nullable, {"type": "object"})],
                                                         generate.Catalog()), "x")
        self.assertIn("x: str | None | Unset = UNSET", py)
        self.assertIn('nullable=("x",))', py)


if __name__ == "__main__":
    unittest.main()
