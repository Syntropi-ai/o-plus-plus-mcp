// Behavior of the generated TypeScript client against a fake transport.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { InputValidationError, OppTools, TOOL_NAMES } from "../src/index.js";
import type { ToolTransport } from "../src/index.js";

interface SnapshotTool {
  name: string;
  inputSchema: { required?: string[]; properties?: Record<string, unknown> };
  outputSchema?: { properties?: Record<string, unknown> };
}

const snapshot = JSON.parse(
  readFileSync(new URL("../../../spec/tools-list.json", import.meta.url), "utf8"),
) as { tools: SnapshotTool[] };
const SPACE = `s_${"0".repeat(32)}`;

class FakeTransport implements ToolTransport {
  calls: Array<[string, Record<string, unknown>]> = [];
  constructor(private readonly responses: Array<Record<string, unknown>> = []) {}
  async callTool(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> {
    this.calls.push([name, { ...args }]);
    return this.responses.shift() ?? {};
  }
}

const camel = (name: string) => name.replace(/_([a-z0-9])/g, (_, c: string) => c.toUpperCase());
const pascal = (name: string) => camel(name).replace(/^./, c => c.toUpperCase());

type Dynamic = Record<string, (args?: Record<string, unknown>) => Promise<unknown>>;

test("every tool in the snapshot has a method", () => {
  assert.deepEqual([...TOOL_NAMES].sort(), snapshot.tools.map(t => t.name).sort());
  for (const tool of snapshot.tools) {
    assert.equal(typeof (OppTools.prototype as unknown as Dynamic)[camel(tool.name)], "function", tool.name);
  }
});

test("cursor-paged tools get an async iterator", () => {
  const paged = snapshot.tools.filter(t => t.inputSchema.properties?.cursor && t.outputSchema?.properties?.next_cursor);
  assert.ok(paged.length > 10);
  for (const tool of paged) {
    assert.equal(typeof (OppTools.prototype as unknown as Dynamic)[`iter${pascal(tool.name)}`], "function", tool.name);
  }
});

test("each tool reaches the transport only with valid arguments", async () => {
  for (const tool of snapshot.tools) {
    const transport = new FakeTransport();
    const client = new OppTools(transport) as unknown as Dynamic;
    const call = () => client[camel(tool.name)]({});
    const required = tool.inputSchema.required ?? [];
    if (required.length) {
      await assert.rejects(call, (error: unknown) =>
        error instanceof InputValidationError && error.path === `arguments.${required[0]}`, tool.name);
      assert.deepEqual(transport.calls, [], tool.name);
    } else {
      await call();
      assert.deepEqual(transport.calls, [[tool.name, {}]], tool.name);
    }
  }
});

test("input validation rejects bounds, enums, patterns, types and unknown keys", async () => {
  const transport = new FakeTransport();
  const client = new OppTools(transport);
  const rejects = (path: string, call: () => Promise<unknown>) =>
    assert.rejects(call, (error: unknown) => error instanceof InputValidationError && error.path === path);
  await rejects("arguments.query", () => client.knowledgeSearch({ query: "" }));
  await rejects("arguments.limit", () => client.knowledgeSearch({ query: "q", limit: 26 }));
  await rejects("arguments.limit", () => client.knowledgeSearch({ query: "q", limit: 2.5 }));
  await rejects("arguments.scope", () => client.knowledgeSearch({ query: "q", scope: "all" as "private" }));
  await rejects("arguments.space_id", () => client.knowledgeSearch({ query: "q", space_id: "s_1" }));
  await rejects("arguments.nope", () => client.knowledgeSearch({ query: "q", nope: 1 } as never));
  await rejects("arguments.target", () =>
    client.spaceSetFollow({ space_id: SPACE, following: true, target: { level: "channel" } as never }));
  assert.deepEqual(transport.calls, []);
});

test("valid arguments round-trip and results keep unknown keys", async () => {
  const result = { scope: "community", matches: [{ path: "a" }], added_by_a_newer_server: true };
  const transport = new FakeTransport([result]);
  const client = new OppTools(transport);
  assert.deepEqual(await client.knowledgeSearch({ query: "retry", scope: "community", limit: 5 }), result);
  assert.deepEqual(transport.calls, [["knowledge_search", { query: "retry", scope: "community", limit: 5 }]]);
});

test("iterators follow next_cursor", async () => {
  const cursor = `2026-12-11T00:00:00.000Z_t_${"a".repeat(32)}`;
  const transport = new FakeTransport([
    { threads: [{ thread_id: "t1" }], next_cursor: cursor },
    { threads: [{ thread_id: "t2" }] },
  ]);
  const seen: string[] = [];
  for await (const thread of new OppTools(transport).iterSpaceListThreads({ space_id: SPACE, channel_id: "general" })) {
    seen.push(thread.thread_id);
  }
  assert.deepEqual(seen, ["t1", "t2"]);
  assert.equal(transport.calls[0][1].cursor, undefined);
  assert.equal(transport.calls[1][1].cursor, cursor);
});

test("iterators stop on has_more=false or a repeated cursor", async () => {
  const cursor = (c: string) => c.repeat(20);
  const collect = async (pages: Array<Record<string, unknown>>) => {
    const transport = new FakeTransport(pages);
    const seen: string[] = [];
    for await (const reply of new OppTools(transport).iterSpaceReadThread({
      space_id: SPACE, channel_id: "general", thread_id: `t_${"b".repeat(32)}`,
    })) {
      seen.push(reply.message_id);
    }
    return { seen, calls: transport.calls.length };
  };
  // space_read_thread keeps next_cursor set on its last page.
  assert.deepEqual(await collect([
    { replies: [{ message_id: "r1" }], next_cursor: cursor("1"), has_more: true },
    { replies: [{ message_id: "r2" }], next_cursor: cursor("2"), has_more: false },
    { replies: [{ message_id: "never" }] },
  ]), { seen: ["r1", "r2"], calls: 2 });
  assert.deepEqual(await collect([
    { replies: [{ message_id: "r1" }], next_cursor: cursor("1") },
    { replies: [{ message_id: "r2" }], next_cursor: cursor("1") },
    { replies: [{ message_id: "never" }] },
  ]), { seen: ["r1", "r2"], calls: 2 });
});
