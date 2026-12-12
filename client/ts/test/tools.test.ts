// Behavior of the generated TypeScript client against a fake transport.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { InputValidationError, OppTools, TOOL_NAMES } from "../src/index.js";
import type { ToolTransport } from "../src/index.js";

interface SnapshotTool {
  name: string;
  annotations?: { readOnlyHint?: boolean };
  inputSchema: { required?: string[]; properties?: Record<string, unknown> };
  outputSchema?: { properties?: Record<string, unknown>; required?: string[] };
}

const snapshot = JSON.parse(
  readFileSync(new URL("../../../spec/tools-list.json", import.meta.url), "utf8"),
) as { tools: SnapshotTool[] };
const SPACE = `s_${"0".repeat(32)}`;

/** Records calls; paging is the real transport's job, so paginate only records. */
class FakeTransport implements ToolTransport {
  calls: Array<[string, Record<string, unknown>]> = [];
  idempotent: Array<boolean | undefined> = [];
  paged: Array<[string, Record<string, unknown>, { itemsField: string; idempotent?: boolean }]> = [];
  constructor(private readonly responses: Array<Record<string, unknown>> = []) {}
  async callTool(name: string, args: Record<string, unknown>, options: { idempotent?: boolean } = {}) {
    this.calls.push([name, { ...args }]);
    this.idempotent.push(options.idempotent);
    return this.responses.shift() ?? {};
  }
  async *paginate(name: string, args: Record<string, unknown>, options: { itemsField: string; idempotent?: boolean }) {
    this.paged.push([name, { ...args }, options]);
    yield { thread_id: "t1" };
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

test("iterators exist exactly for cursor pages with one required array", () => {
  const paged = (t: SnapshotTool) => {
    const output = t.outputSchema ?? {};
    const arrays = Object.entries(output.properties ?? {}).filter(([name, prop]) =>
      (prop as { type?: unknown }).type === "array" && (output.required ?? []).includes(name));
    return Boolean(t.inputSchema.properties?.cursor && output.properties?.next_cursor) && arrays.length === 1;
  };
  assert.ok(snapshot.tools.filter(paged).length > 10);
  for (const tool of snapshot.tools) {
    const method = (OppTools.prototype as unknown as Dynamic)[`iter${pascal(tool.name)}`];
    assert.equal(typeof method === "function", paged(tool), tool.name);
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
      // Writes leave retry to the transport (it retries one only with an idempotency_key).
      assert.deepEqual(transport.idempotent, [tool.annotations?.readOnlyHint === true ? true : undefined], tool.name);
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

test("iterators validate, then delegate paging to the transport", async () => {
  const transport = new FakeTransport();
  const client = new OppTools(transport);
  assert.throws(() => client.iterSpaceListThreads({ space_id: "nope", channel_id: "general" }), InputValidationError);
  assert.deepEqual(transport.paged, []);
  const seen: string[] = [];
  for await (const thread of client.iterSpaceListThreads({ space_id: SPACE, channel_id: "general" })) {
    seen.push(thread.thread_id);
  }
  assert.deepEqual(seen, ["t1"]);
  assert.deepEqual(transport.paged, [
    ["space_list_threads", { space_id: SPACE, channel_id: "general" }, { itemsField: "threads", idempotent: true }],
  ]);
});
