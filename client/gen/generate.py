#!/usr/bin/env python3
"""Generate the O++ Python and TypeScript clients from a tools/list snapshot.

The snapshot (client/spec/tools-list.json) is the only input. Every tool in it
gets one typed method per language; nothing in the generated files is edited
by hand. Run with --check in CI to fail when the committed files differ from
what the generator produces.

Type mapping follows the server's output-schema contract (SYN-299):
- an object with properties becomes a closed TypedDict / interface; the
  clients do not reject unknown keys at runtime, so a newer server can add a
  field without breaking an older 0.x client;
- an object with only `additionalProperties: <schema>` becomes
  dict[str, T] / Record<string, T>;
- an object with neither (an open payload) becomes
  dict[str, Any] / Record<string, unknown>.

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import keyword
import pprint
import re
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLIENT = Path(__file__).resolve().parent.parent
SNAPSHOT = CLIENT / "spec" / "tools-list.json"


# --- Intermediate type representation --------------------------------------

@dataclass
class Field:
    name: str
    type: "Node"
    required: bool
    description: str | None


@dataclass
class Node:
    kind: str  # any | prim | literal | array | map | object | union
    prim: str = ""  # string | integer | number | boolean | null
    values: list[Any] = field(default_factory=list)  # literal values
    item: "Node | None" = None  # array item or map value
    name: str = ""  # object type name
    fields: list[Field] = field(default_factory=list)
    options: list["Node"] = field(default_factory=list)  # union members
    description: str | None = None


class Catalog:
    """Converts JSON Schemas to Nodes and keeps named object types in order."""

    def __init__(self) -> None:
        self.objects: list[Node] = []
        self._names: set[str] = set()

    def _register(self, node: Node) -> Node:
        if node.name in self._names:
            raise SystemExit(f"generate: duplicate type name {node.name}")
        self._names.add(node.name)
        self.objects.append(node)
        return node

    def convert(self, schema: Any, name: str) -> Node:
        if not isinstance(schema, dict) or not schema:
            return Node("any")
        for combinator in ("anyOf", "oneOf"):
            if combinator in schema:
                return self._union(schema[combinator], name, schema.get("description"))
        if "const" in schema:
            return Node("literal", values=[schema["const"]])
        if "enum" in schema:
            return Node("literal", values=list(schema["enum"]))
        kind = schema.get("type")
        if kind is None and "allOf" in schema:
            # allOf only carries extra constraints (patterns) in this catalog.
            kind = next((part.get("type") for part in schema["allOf"] if "type" in part), None)
        if isinstance(kind, list):
            return self._union([{**schema, "type": k} for k in kind], name, schema.get("description"))
        if kind == "array":
            return Node("array", item=self.convert(schema.get("items"), name + "Item"))
        if kind == "object":
            return self._object(schema, name)
        if kind in ("string", "integer", "number", "boolean", "null"):
            return Node("prim", prim=kind)
        return Node("any")

    def _union(self, options: list[Any], name: str, description: str | None) -> Node:
        suffixes = [_variant_suffix(option, index) for index, option in enumerate(options, 1)]
        if len(set(suffixes)) != len(suffixes):
            # The const does not discriminate these members; name them by position.
            suffixes = [f"Option{index}" for index in range(1, len(options) + 1)]
        nodes = [self.convert(option, name + suffix) for option, suffix in zip(options, suffixes)]
        flat: list[Node] = []
        for node in nodes:
            flat.extend(node.options if node.kind == "union" else [node])
        if len(flat) == 1:
            return flat[0]
        return Node("union", options=flat, description=description)

    def _object(self, schema: dict[str, Any], name: str) -> Node:
        properties: dict[str, Any] = schema.get("properties") or {}
        if not properties:
            extra = schema.get("additionalProperties")
            value = self.convert(extra, name + "Value") if isinstance(extra, dict) else Node("any")
            return Node("map", item=value)
        required = set(schema.get("required") or [])
        node = Node("object", name=name, description=schema.get("description"))
        # Register before children so types appear parent-first in the output.
        self._register(node)
        for key, child in properties.items():
            if not key.isidentifier() or keyword.iskeyword(key):
                raise SystemExit(f"generate: property {name}.{key} is not a Python identifier")
            node.fields.append(Field(
                name=key,
                type=self.convert(child, name + _pascal(key)),
                required=key in required,
                description=child.get("description") if isinstance(child, dict) else None,
            ))
        return node


def _pascal(text: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[^A-Za-z0-9]+", text) if part)


def _camel(text: str) -> str:
    pascal = _pascal(text)
    return pascal[:1].lower() + pascal[1:]


def _variant_suffix(option: Any, index: int) -> str:
    """Name a union member by its discriminating const, else by position."""
    if isinstance(option, dict):
        for child in (option.get("properties") or {}).values():
            if isinstance(child, dict) and isinstance(child.get("const"), str):
                return _pascal(child["const"]) or f"Option{index}"
    return f"Option{index}"


# --- Tool model --------------------------------------------------------------

@dataclass
class Tool:
    name: str
    description: str
    read_only: bool
    idempotent_hint: bool
    input_schema: dict[str, Any]
    args: Node
    result: Node
    items_field: str | None  # set for cursor-paged tools
    item: Node | None


def load_snapshot(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    tools = data["tools"] if isinstance(data, dict) else data
    names = [tool["name"] for tool in tools]
    if len(set(names)) != len(names):
        raise SystemExit("generate: snapshot has duplicate tool names")
    return sorted(tools, key=lambda tool: tool["name"])


def build_tools(raw_tools: list[dict[str, Any]], catalog: Catalog) -> list[Tool]:
    tools: list[Tool] = []
    for raw in raw_tools:
        base = _pascal(raw["name"])
        input_schema = raw.get("inputSchema") or {"type": "object"}
        args = catalog.convert({**input_schema, "type": "object"}, base + "Args")
        output_schema = raw.get("outputSchema")
        result = catalog.convert(output_schema, base + "Result") if output_schema else Node("map", item=Node("any"))
        items_field, item = _paging(input_schema, result)
        tools.append(Tool(
            name=raw["name"],
            description=(raw.get("description") or raw.get("title") or "").strip(),
            read_only=bool((raw.get("annotations") or {}).get("readOnlyHint")),
            idempotent_hint=bool((raw.get("annotations") or {}).get("idempotentHint")),
            input_schema=input_schema,
            args=args, result=result, items_field=items_field, item=item,
        ))
    return tools


def _nullable(f: Field) -> bool:
    """The argument accepts an explicit null (space_pull_events' cursor: null starts over)."""
    options = f.type.options if f.type.kind == "union" else [f.type]
    return any(o.kind == "prim" and o.prim == "null" for o in options)


def _paging(input_schema: dict[str, Any], result: Node) -> tuple[str | None, Node | None]:
    """A tool gets an iterator when it takes `cursor`, returns `next_cursor`,
    and has exactly one required array output, which is what it iterates.
    Optional arrays (knowledge_get's versions, only with include_history;
    space_list_members' org_contacts) are side lists, not the page."""
    if "cursor" not in (input_schema.get("properties") or {}) or result.kind != "object":
        return None, None
    names = {f.name for f in result.fields}
    arrays = [f for f in result.fields if f.type.kind == "array" and f.required]
    if "next_cursor" not in names or len(arrays) != 1:
        return None, None
    return arrays[0].name, arrays[0].type.item


# --- Python emitter ----------------------------------------------------------

def py_type(node: Node, module: str = "") -> str:
    if node.kind == "any":
        return "Any"
    if node.kind == "prim":
        return {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}[node.prim]
    if node.kind == "literal":
        return "Literal[" + ", ".join(_py_literal(v) for v in node.values) + "]"
    if node.kind == "array":
        return f"list[{py_type(node.item, module)}]"
    if node.kind == "map":
        return f"dict[str, {py_type(node.item, module)}]"
    if node.kind == "object":
        return module + node.name
    return " | ".join(dict.fromkeys(py_type(o, module) for o in node.options))


def _py_literal(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    return repr(value)


def _py_doc(text: str, indent: str) -> list[str]:
    if not text:
        return []
    body = text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    lines = _wrap(body, 88 - len(indent))
    if len(lines) == 1:
        return [f'{indent}"""{lines[0]}"""']
    return [f'{indent}"""{lines[0]}'] + [f"{indent}{line}" if line else "" for line in lines[1:]] + [f'{indent}"""']


def _wrap(text: str, width: int) -> list[str]:
    lines: list[str] = []
    for line in text.splitlines():
        lines += textwrap.wrap(line, width, break_long_words=False, break_on_hyphens=False) or [""]
    return lines


def _header(comment: str, digest: str) -> list[str]:
    return [
        f"{comment} Generated by client/gen/generate.py from client/spec/tools-list.json",
        f"{comment} (sha256 {digest}). Do not edit; run `python3 client/gen/generate.py`.",
    ]


def emit_py_models(catalog: Catalog, digest: str) -> str:
    out = ['"""Typed arguments and results for every O++ tool."""'] + _header("#", digest) + [
        "from __future__ import annotations",
        "",
        "from typing import Any, Literal, NotRequired, TypedDict",
        "",
    ]
    for node in catalog.objects:
        out += ["", "", f"class {node.name}(TypedDict):"]
        out += _py_doc(node.description or "", "    ")
        for f in node.fields:
            if f.description:
                out += [f"    #: {line}".rstrip() for line in _wrap(f.description, 82)]
            annotation = py_type(f.type)
            out.append(f"    {f.name}: {annotation if f.required else f'NotRequired[{annotation}]'}")
    return "\n".join(out) + "\n"


def emit_py_tools(tools: list[Tool], digest: str) -> str:
    out = ['"""One typed method per O++ tool."""'] + _header("#", digest) + [
        "from __future__ import annotations",
        "",
        "import enum",
        "from collections.abc import Iterator",
        "from typing import Any, Literal, Protocol, cast",
        "",
        "from . import models as m",
        "from ._input_schemas import INPUT_SCHEMAS",
        "from ._schema import validate_input",
        "",
        "TOOL_NAMES: tuple[str, ...] = (",
        *[f'    "{tool.name}",' for tool in tools],
        ")",
        "",
        "",
        "class ToolTransport(Protocol):",
        '    """What the generated methods need from a transport."""',
        "",
        "    def call_tool(",
        "        self, name: str, arguments: dict[str, Any], *, idempotent: bool | None = None",
        "    ) -> dict[str, Any]: ...",
        "",
        "    def paginate(",
        "        self,",
        "        name: str,",
        "        arguments: dict[str, Any],",
        '        cursor_field: str = "cursor",',
        '        next_field: str = "next_cursor",',
        "        items_field: str | None = None,",
        "        *,",
        "        idempotent: bool | None = None,",
        "    ) -> Iterator[Any]:",
        '        """Yield items_field items page by page; the transport owns the stop rule."""',
        "        ...",
        "",
        "",
        "class Unset(enum.Enum):",
        '    """The default of an argument that accepts null: UNSET omits it, None sends null."""',
        "",
        '    UNSET = "UNSET"',
        "",
        "",
        "UNSET = Unset.UNSET",
        "",
        "",
        "def _arguments(values: dict[str, Any], nullable: tuple[str, ...] = ()) -> dict[str, Any]:",
        '    """Drop omitted arguments: UNSET, and None unless the argument accepts null."""',
        "    return {key: value for key, value in values.items()",
        "            if value is not UNSET and (value is not None or key in nullable)}",
        "",
        "",
        "class OppTools:",
        '    """Typed O++ tool calls. Arguments are checked against the tool\'s input',
        "    schema before the call; results are returned as the server sent them.",
        '    """',
        "",
        "    def __init__(self, transport: ToolTransport) -> None:",
        "        self._transport = transport",
        "",
        "    def _call(self, name: str, arguments: dict[str, Any], idempotent: bool | None) -> dict[str, Any]:",
        "        validate_input(name, INPUT_SCHEMAS[name], arguments)",
        "        return self._transport.call_tool(name, arguments, idempotent=idempotent)",
    ]
    for tool in tools:
        params = ["self"] + (["*"] + _py_params(tool.args) if tool.args.fields else [])
        arguments = _py_arguments(tool.args)
        doc = tool.description + ("\n\nRead-only." if tool.read_only else "")
        out.append("")
        out += _py_def(tool.name, params, py_type(tool.result, "m."))
        out += _py_doc(doc, "        ")
        out += arguments
        call = f'self._call("{tool.name}", arguments, {_py_idempotent(tool)})'
        out.append(f"        return cast({_py_cast(tool.result)}, {call})")
        if tool.items_field:
            out.append("")
            out += _py_def(f"iter_{tool.name}", params, f"Iterator[{py_type(tool.item, 'm.')}]")
            out.append(f'        """Yield every `{tool.items_field}` item from {tool.name}, following next_cursor."""')
            out += arguments
            out += [
                f'        validate_input("{tool.name}", INPUT_SCHEMAS["{tool.name}"], arguments)',
                f'        return self._transport.paginate(',
                f'            "{tool.name}", arguments, items_field="{tool.items_field}", idempotent={_py_idempotent(tool)}',
                "        )",
            ]
    return "\n".join(out) + "\n"


def _py_def(name: str, params: list[str], returns: str) -> list[str]:
    line = f"    def {name}({', '.join(params)}) -> {returns}:"
    if len(line) <= 100:
        return [line]
    return [f"    def {name}("] + [f"        {param}," for param in params] + [f"    ) -> {returns}:"]


def _py_arguments(args: Node) -> list[str]:
    pairs = [f'"{f.name}": {f.name}' for f in args.fields]
    nullable = [f'"{f.name}"' for f in args.fields if _nullable(f)]
    tail = f", nullable=({', '.join(nullable)},))" if nullable else ")"
    line = f"        arguments = _arguments({{{', '.join(pairs)}}}{tail}"
    if len(line) <= 100:
        return [line]
    return ["        arguments = _arguments({"] + [f"            {pair}," for pair in pairs] + [f"        }}{tail}"]


def idempotent(tool: Tool) -> bool | None:
    """The one retry rule, passed explicitly on every call and iterator.

    True for read-only tools and for writes the server marks idempotentHint
    (an upsert such as space_set_event_subscription): a 5xx or network failure
    may be retried. None for everything else, so the transport decides (it
    retries a write only when the arguments carry an idempotency_key); False
    would rule that out.
    """
    return True if tool.read_only or tool.idempotent_hint else None


def _py_idempotent(tool: Tool) -> str:
    return repr(idempotent(tool))


def _ts_idempotent(tool: Tool) -> str:
    return "true" if idempotent(tool) else "undefined"


def _py_cast(node: Node) -> str:
    return f'"{py_type(node, "m.")}"'


def _py_params(args: Node) -> list[str]:
    required = [f"{f.name}: {py_type(f.type, 'm.')}" for f in args.fields if f.required]
    optional = [f"{f.name}: {py_type(f.type, 'm.')} | Unset = UNSET" if _nullable(f)
                else f"{f.name}: {py_type(f.type, 'm.')} | None = None" for f in args.fields if not f.required]
    return required + optional


def emit_py_schemas(tools: list[Tool], digest: str) -> str:
    schemas = {tool.name: tool.input_schema for tool in tools}
    body = pprint.pformat(schemas, width=100, sort_dicts=False)
    out = ['"""Input schemas from the snapshot, used to check arguments before a call."""'] + _header("#", digest) + [
        "from typing import Any",
        "",
        "INPUT_SCHEMAS: dict[str, dict[str, Any]] = " + body,
    ]
    return "\n".join(out) + "\n"


# --- TypeScript emitter ------------------------------------------------------

def ts_type(node: Node, module: str = "") -> str:
    if node.kind == "any":
        return "unknown"
    if node.kind == "prim":
        return {"integer": "number"}.get(node.prim, node.prim)
    if node.kind == "literal":
        return " | ".join(json.dumps(v) for v in node.values)
    if node.kind == "array":
        inner = ts_type(node.item, module)
        return f"Array<{inner}>"
    if node.kind == "map":
        return f"Record<string, {ts_type(node.item, module)}>"
    if node.kind == "object":
        return module + node.name
    return " | ".join(dict.fromkeys(ts_type(o, module) for o in node.options))


def _ts_doc(text: str, indent: str) -> list[str]:
    if not text:
        return []
    lines = _wrap(text.replace("*/", "*\\/"), 88 - len(indent))
    return [f"{indent}/**"] + [f"{indent} * {line}".rstrip() for line in lines] + [f"{indent} */"]


def emit_ts_types(catalog: Catalog, digest: str) -> str:
    out = _header("//", digest) + ["", "/* Typed arguments and results for every O++ tool. */"]
    for node in catalog.objects:
        out.append("")
        out += _ts_doc(node.description or "", "")
        out.append(f"export interface {node.name} {{")
        for f in node.fields:
            out += _ts_doc(f.description or "", "  ")
            out.append(f"  {f.name}{'' if f.required else '?'}: {ts_type(f.type)};")
        out.append("}")
    return "\n".join(out) + "\n"


def emit_ts_tools(tools: list[Tool], digest: str) -> str:
    out = _header("//", digest) + [
        "",
        'import type * as T from "./types.js";',
        'import { inputSchemas } from "./inputSchemas.js";',
        'import { validateInput } from "./validate.js";',
        "",
        "export const TOOL_NAMES = [",
        *[f'  "{tool.name}",' for tool in tools],
        "] as const;",
        "export type ToolName = (typeof TOOL_NAMES)[number];",
        "",
        "/** What the generated methods need from a transport. */",
        "export interface ToolTransport {",
        "  /** idempotent: true allows a retry after a 5xx or network failure; undefined, the transport decides. */",
        "  callTool(",
        "    name: string,",
        "    args: Record<string, unknown>,",
        "    options?: { idempotent?: boolean },",
        "  ): Promise<Record<string, unknown>>;",
        "  /** Yield itemsField items page by page; the transport owns the stop rule. */",
        "  paginate(",
        "    name: string,",
        "    args: Record<string, unknown>,",
        "    options: { itemsField: string; idempotent?: boolean },",
        "  ): AsyncIterable<unknown>;",
        "}",
        "",
        "/**",
        " * Typed O++ tool calls. Arguments are checked against the tool's input",
        " * schema before the call; results are returned as the server sent them.",
        " */",
        "export class OppTools {",
        "  constructor(private readonly transport: ToolTransport) {}",
        "",
        "  private async call(name: ToolName, args: object, options: { idempotent?: boolean }): Promise<Record<string, unknown>> {",
        "    const values = args as Record<string, unknown>;",
        "    validateInput(name, inputSchemas[name], values);",
        "    return this.transport.callTool(name, values, options);",
        "  }",
        "",
        "  private paginate(name: ToolName, args: object, options: { itemsField: string; idempotent?: boolean }): AsyncIterable<unknown> {",
        "    const values = args as Record<string, unknown>;",
        "    validateInput(name, inputSchemas[name], values);",
        "    return this.transport.paginate(name, values, options);",
        "  }",
    ]
    for tool in tools:
        method = _camel(tool.name)
        optional = not any(f.required for f in tool.args.fields)
        # A tool without input properties takes an empty object.
        args_type = f"T.{tool.args.name}" if tool.args.kind == "object" else "Record<string, never>"
        param = f"args: {args_type}" + (" = {}" if optional else "")
        result = ts_type(tool.result, "T.")
        doc = tool.description + ("\n\nRead-only." if tool.read_only else "")
        out.append("")
        out += _ts_doc(doc, "  ")
        out += [
            f"  async {method}({param}): Promise<{result}> {{",
            f'    return (await this.call("{tool.name}", args, {{ idempotent: {_ts_idempotent(tool)} }})) as unknown as {result};',
            "  }",
        ]
        if tool.items_field:
            item = ts_type(tool.item, "T.")
            out += [
                "",
                f"  /** Yield every `{tool.items_field}` item from {tool.name}, following next_cursor. */",
                f"  iter{_pascal(tool.name)}({param}): AsyncIterable<{item}> {{",
                f'    return this.paginate("{tool.name}", args, {{ itemsField: "{tool.items_field}", '
                f'idempotent: {_ts_idempotent(tool)} }}) as AsyncIterable<{item}>;',
                "  }",
            ]
    out.append("}")
    return "\n".join(out) + "\n"


def emit_ts_schemas(tools: list[Tool], digest: str) -> str:
    out = _header("//", digest) + [
        "",
        'import type { JsonSchema } from "./validate.js";',
        "",
        "/** Input schemas from the snapshot, used to check arguments before a call. */",
        "export const inputSchemas: Record<string, JsonSchema> = {",
    ]
    for tool in tools:
        out.append(f'  "{tool.name}": {json.dumps(tool.input_schema, ensure_ascii=False)},')
    out.append("};")
    return "\n".join(out) + "\n"


# --- Driver -----------------------------------------------------------------

def generate(snapshot: Path) -> dict[Path, str]:
    raw = snapshot.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    catalog = Catalog()
    tools = build_tools(load_snapshot(snapshot), catalog)
    return {
        CLIENT / "python" / "opp_client" / "models.py": emit_py_models(catalog, digest),
        CLIENT / "python" / "opp_client" / "tools.py": emit_py_tools(tools, digest),
        CLIENT / "python" / "opp_client" / "_input_schemas.py": emit_py_schemas(tools, digest),
        CLIENT / "ts" / "src" / "types.ts": emit_ts_types(catalog, digest),
        CLIENT / "ts" / "src" / "tools.ts": emit_ts_tools(tools, digest),
        CLIENT / "ts" / "src" / "inputSchemas.ts": emit_ts_schemas(tools, digest),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if the committed generated files differ from the generator output")
    options = parser.parse_args(argv)
    files = generate(options.snapshot)
    if options.check:
        stale = [path for path, text in files.items()
                 if not path.exists() or path.read_text(encoding="utf-8") != text]
        for path in stale:
            print(f"stale: {path.relative_to(CLIENT.parent)}", file=sys.stderr)
        if stale:
            print("Run `python3 client/gen/generate.py` and commit the result.", file=sys.stderr)
            return 1
        print(f"generated client is current ({len(files)} files)")
        return 0
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path.relative_to(CLIENT.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
