// Behaviour tests for the TS transport and auth against a local fake O++ server.
import assert from "node:assert/strict";
import { promises as fs } from "node:fs";
import http from "node:http";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, it } from "node:test";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import {
  AgentCredentialAuth, type Clock, CredentialStore, DeviceCodeAuth, discover, OppTools, OppAuthError, OppToolError, OppTransportError, StaticTokenAuth,
  Transport,
} from "../src/index.js";

type Json = Record<string, any>;
type ToolAnswer = Json | { raw: [number, Record<string, string>, string] };

function fakeJwt(expSeconds: number): string {
  const seg = (o: Json) => Buffer.from(JSON.stringify(o)).toString("base64url");
  return `${seg({ alg: "none" })}.${seg({ exp: Math.floor(expSeconds) })}.sig`;
}
const ok = (structured: Json): Json => ({ content: [{ type: "text", text: JSON.stringify(structured) }], structuredContent: structured });
const toolError = (code: string, extra: Json = {}): Json =>
  ({ content: [{ type: "text", text: JSON.stringify({ error: { code, message: "refused", ...extra } }) }], isError: true });

class Fake {
  server!: http.Server;
  base = "";
  validTokens = new Set(["good-token"]);
  tools = new Map<string, (args: Json, index: number) => ToolAnswer>();
  calls: Array<{ name: string; arguments: Json; token: string | null }> = [];
  tokenRequests: Array<Record<string, string>> = [];
  identityRequests: Json[] = [];
  deviceScript: Json[] = [];
  sessions = new Set<string>();
  initializeCount = 0;
  refreshCounter = 0;
  refreshDelayMs = 0;
  onRefresh: ((form: Record<string, string>) => Promise<void>) | null = null;
  issuerOverride: string | null = null;
  toolsListLoop = false;
  claimsDisabled = false; // the provider answers a claim start with auth_method_disabled

  get url() { return `${this.base}/mcp`; }

  async start() {
    this.server = http.createServer((req, res) => {
      let raw = "";
      req.on("data", (c) => { raw += c; });
      req.on("end", () => this.handle(req, res, raw));
    });
    await new Promise<void>((r) => this.server.listen(0, "127.0.0.1", r));
    this.base = `http://127.0.0.1:${(this.server.address() as AddressInfo).port}`;
  }

  stop() { this.server.closeAllConnections(); return new Promise((r) => this.server.close(r)); }

  private send(res: http.ServerResponse, status: number, body?: unknown, headers: Record<string, string> = {}) {
    const text = body === undefined ? "" : typeof body === "string" ? body : JSON.stringify(body);
    res.writeHead(status, { ...(text ? { "Content-Type": "application/json" } : {}), ...headers });
    res.end(text);
  }

  private handle(req: http.IncomingMessage, res: http.ServerResponse, raw: string) {
    const b = this.base;
    if (req.method === "GET" && req.url === "/.well-known/oauth-protected-resource/mcp") {
      return this.send(res, 200, { resource: this.url, authorization_servers: [this.issuerOverride ?? b] });
    }
    if (req.method === "GET" && req.url === "/.well-known/oauth-authorization-server") {
      return this.send(res, 200, {
        issuer: b, token_endpoint: `${b}/oauth2/token`, registration_endpoint: `${b}/oauth2/register`,
        device_authorization_endpoint: `${b}/oauth2/device_authorization`, revocation_endpoint: `${b}/oauth2/revoke`,
        agent_auth: { identity_endpoint: `${b}/agent/identity`, claim_endpoint: `${b}/agent/identity/claim`, identity_types_supported: ["anonymous"] },
      });
    }
    if (req.url === "/oauth2/register") return this.send(res, 201, { client_id: "client-1" });
    if (req.url === "/oauth2/device_authorization") {
      return this.send(res, 200, { device_code: "secret-device-code", user_code: "ABCD-EFGH", verification_uri: `${b}/device`, interval: 1, expires_in: 600 });
    }
    if (req.url === "/oauth2/token") return void this.token(res, raw);
    if (req.url === "/agent/identity/claim") {
      const body = JSON.parse(raw);
      this.identityRequests.push(body);
      // WorkOS's service_auth claim requires login_hint.
      if (!body.login_hint) return this.send(res, 400, { code: "invalid_request", message: "Invalid agent identity claim request body." });
      if (this.claimsDisabled) return this.send(res, 400, { code: "auth_method_disabled", message: "Auth method is disabled." });
      return this.send(res, 200, { attempt: { verification_uri: `${b}/claim/abc` } });
    }
    if (req.url === "/agent/identity/claim/complete") {
      const body = JSON.parse(raw);
      this.identityRequests.push(body);
      if (body.user_code !== "RIGHT-CODE") return this.send(res, 400, { code: "invalid_user_code", message: "Wrong code." });
      return this.send(res, 200, { id: "reg_1", identity: { assertion: fakeJwt(Date.now() / 1000 + 3600), refresh_token: { value: "agent-refresh-0" } } });
    }
    if (req.url === "/agent/identity") return void this.identity(res, raw);
    if (req.url === "/never") {
      return this.send(res, 200, { id: "reg_1", identity: { assertion: fakeJwt(Date.now() / 1000 + 3600) }, claim: { token: "claim-secret" } });
    }
    if (req.url === "/mcp") return this.mcp(req, res, raw);
    this.send(res, 404);
  }

  agentRefreshCurrent = "agent-refresh-0";
  onAgentRefresh: ((body: Json) => Promise<void>) | null = null;

  private async identity(res: http.ServerResponse, raw: string) {
    const body = JSON.parse(raw);
    this.identityRequests.push(body);
    if (body.type === "refresh") {
      if (this.onAgentRefresh) await this.onAgentRefresh(body);
      if (body.refresh_token !== this.agentRefreshCurrent) return this.send(res, 400, { code: "invalid_refresh_token", message: "stale" });
      this.agentRefreshCurrent = `agent-refresh-${this.identityRequests.length}`;
      return this.send(res, 200, { id: "reg_1", identity: { assertion: fakeJwt(Date.now() / 1000 + 3600), refresh_token: { value: this.agentRefreshCurrent } } });
    }
    return this.send(res, 200, { id: "reg_1", identity: { assertion: fakeJwt(Date.now() / 1000 + 3600) }, claim: { token: "claim-secret" } });
  }

  private async token(res: http.ServerResponse, raw: string) {
    const form = Object.fromEntries(new URLSearchParams(raw));
    this.tokenRequests.push(form);
    if (form.grant_type.endsWith("device_code")) {
      const step = this.deviceScript.shift()!;
      if (step.status) return this.send(res, step.status, step.body ?? "", step.headers ?? {});
      if (step.error) return this.send(res, 400, step);
      this.validTokens.add(step.access_token);
      return this.send(res, 200, { token_type: "Bearer", expires_in: 300, ...step });
    }
    if (form.grant_type === "refresh_token") {
      await new Promise((r) => setTimeout(r, this.refreshDelayMs));
      if (this.onRefresh) await this.onRefresh(form);
      // Only the current refresh token works; each use rotates it.
      if (form.refresh_token !== `refresh-${this.refreshCounter}`) return this.send(res, 400, { error: "invalid_grant" });
      const n = ++this.refreshCounter;
      this.validTokens.add(`access-${n}`);
      return this.send(res, 200, { access_token: `access-${n}`, refresh_token: `refresh-${n}`, expires_in: 300 });
    }
    const token = `agent-access-${this.tokenRequests.length}`;
    this.validTokens.add(token);
    return this.send(res, 200, { access_token: token, token_type: "Bearer", expires_in: 300 });
  }

  private mcp(req: http.IncomingMessage, res: http.ServerResponse, raw: string) {
    const auth = req.headers.authorization;
    const token = auth?.startsWith("Bearer ") ? auth.slice(7) : null;
    if (token !== null && !this.validTokens.has(token)) {
      return this.send(res, 401, { error: { code: "unauthorized", message: "Sign in." } },
        { "WWW-Authenticate": `Bearer error="unauthorized", resource_metadata="${this.base}/.well-known/oauth-protected-resource/mcp"` });
    }
    const msg = JSON.parse(raw);
    const reply = (result: unknown, headers: Record<string, string> = {}, error?: Json) =>
      this.send(res, 200, { jsonrpc: "2.0", id: msg.id, ...(error ? { error } : { result }) }, headers);
    if (msg.method === "initialize") {
      const sid = `session-${++this.initializeCount}`;
      this.sessions.add(sid);
      return reply({ protocolVersion: "2025-06-18", serverInfo: { name: "fake" }, instructions: "Use knowledge_search first." }, { "Mcp-Session-Id": sid });
    }
    if (!this.sessions.has(String(req.headers["mcp-session-id"]))) return this.send(res, 404, { error: { code: -32001, message: "Session not found" } });
    if (msg.method === "notifications/initialized") return this.send(res, 202);
    if (msg.method === "tools/list" && this.toolsListLoop) return reply({ tools: [{ name: "x" }], nextCursor: "again" });
    if (msg.method === "tools/list") return reply(msg.params?.cursor ? { tools: [{ name: "b" }] } : { tools: [{ name: "a" }], nextCursor: "p2" });
    const { name, arguments: args } = msg.params;
    const index = this.calls.filter((c) => c.name === name).length;
    this.calls.push({ name, arguments: args, token });
    const handler = this.tools.get(name);
    if (!handler) return reply(null, {}, { code: -32602, message: `Unknown tool ${name}` });
    const out = handler(args ?? {}, index);
    if ("raw" in out) return this.send(res, out.raw[0], out.raw[2], out.raw[1]);
    return reply(out);
  }
}

class FakeClock implements Clock {
  t = Date.now();
  sleeps: number[] = [];
  now() { return this.t; }
  async sleep(ms: number) { this.sleeps.push(ms); this.t += ms; }
}

let fake: Fake;
let clock: FakeClock;
let dir: string;
const transport = (auth: any = null, extra: Json = {}) => new Transport(fake.url, { auth, clock, random: () => 0.5, ...extra });

beforeEach(async () => {
  fake = new Fake();
  await fake.start();
  clock = new FakeClock();
  dir = await fs.mkdtemp(path.join(os.tmpdir(), "opp-ts-"));
});
afterEach(async () => {
  await fake.stop();
  await fs.rm(dir, { recursive: true, force: true });
});

describe("session, paging and raw requests", () => {
  it("initializes once and reinitializes once when the session is lost", async () => {
    fake.tools.set("echo", (args) => ok({ echo: args }));
    const t = transport();
    assert.deepEqual(await t.callTool("echo", { x: 1 }), { echo: { x: 1 } });
    fake.sessions.clear();
    assert.deepEqual(await t.callTool("echo", { x: 2 }), { echo: { x: 2 } });
    assert.equal(fake.initializeCount, 2);
    assert.equal(t.instructions, "Use knowledge_search first.");
    assert.deepEqual(t.serverInfo, { name: "fake" });
  });

  it("paginates until has_more is false even when next_cursor stays set", async () => {
    const pages: Record<string, [string[], string, boolean]> = { "": [["a", "b"], "c1", true], c1: [["c"], "c2", true], c2: [["d"], "c2", false] };
    fake.tools.set("space_read_thread", (args) => {
      const [items, next, more] = pages[String(args.cursor ?? "")];
      return ok({ items, next_cursor: next, has_more: more });
    });
    const items: unknown[] = [];
    for await (const item of transport().paginate("space_read_thread", { thread_id: "t" }, { itemsField: "items" })) items.push(item);
    assert.deepEqual(items, ["a", "b", "c", "d"]);
    assert.deepEqual(fake.calls.map((c) => c.arguments.cursor), [undefined, "c1", "c2"]);
  });

  it("lists tools across pages and returns raw tools/call results for a proxy", async () => {
    const t = transport();
    assert.deepEqual((await t.listTools()).map((tool) => tool.name), ["a", "b"]);
    fake.tools.set("space_get", () => toolError("not_found"));
    const raw = await t.request("tools/call", { name: "space_get", arguments: {} });
    assert.equal(raw.isError, true);
    assert.equal(fake.calls.length, 1);
  });
});

describe("retries", () => {
  it("retries a retryable tool error with the same idempotency key, honouring retry_after_seconds", async () => {
    fake.tools.set("space_post", (_a, i) => i < 2 ? toolError("rate_limited", { retryable: true, retry_after_seconds: 3 }) : ok({ posted: true }));
    assert.deepEqual(await transport().callTool("space_post", { body: "hi", idempotency_key: "key-12345678" }), { posted: true });
    assert.deepEqual(fake.calls.map((c) => c.arguments.idempotency_key), Array(3).fill("key-12345678"));
    assert.deepEqual(clock.sleeps, [3000, 3000]);
  });

  it("does not retry a non-retryable tool error", async () => {
    fake.tools.set("space_get", () => toolError("not_found"));
    await assert.rejects(transport().callTool("space_get", {}), (e: unknown) => e instanceof OppToolError && e.code === "not_found" && !e.retryable);
    assert.equal(fake.calls.length, 1);
    assert.deepEqual(clock.sleeps, []);
  });

  it("retries 5xx only for calls with an idempotency key", async () => {
    fake.tools.set("space_post", () => ({ raw: [503, {}, ""] }));
    await assert.rejects(transport().callTool("space_post", { body: "x" }), (e: unknown) => e instanceof OppTransportError && e.status === 503);
    assert.equal(fake.calls.length, 1);
    fake.tools.set("space_post", (_a, i) => i < 3 ? { raw: [503, {}, ""] } : ok({ ok: 1 }));
    assert.deepEqual(await transport().callTool("space_post", { body: "x", idempotency_key: "kkkkkkkk" }), { ok: 1 });
    assert.deepEqual(clock.sleeps, [375, 750]);
  });

  it("retries HTTP 429 after Retry-After", async () => {
    fake.tools.set("t", (_a, i) => i === 0 ? { raw: [429, { "Retry-After": "7" }, ""] } : ok({ ok: 1 }));
    assert.deepEqual(await transport().callTool("t", {}), { ok: 1 });
    assert.deepEqual(clock.sleeps, [7000]);
  });
});

describe("auth", () => {
  const deviceAuth = (prompts: unknown[] = []) =>
    new DeviceCodeAuth(fake.url, { configDir: dir, clock, onPrompt: (...a) => { prompts.push(a); } });

  it("a static token that gets 401 surfaces an auth error", async () => {
    fake.tools.set("t", () => ok({}));
    await assert.rejects(transport(new StaticTokenAuth("revoked")).callTool("t", {}),
      (e: unknown) => e instanceof OppAuthError && e.code === "unauthorized" && typeof e.details.resource_metadata === "string");
  });

  it("device code polls through authorization_pending and slow_down", async () => {
    fake.deviceScript = [{ error: "authorization_pending" }, { error: "slow_down" }, { error: "authorization_pending" },
      { access_token: "access-0", refresh_token: "refresh-0" }];
    const prompts: unknown[] = [];
    const auth = deviceAuth(prompts);
    assert.equal((await auth.login()).signed_in, true);
    assert.deepEqual(clock.sleeps, [1000, 1000, 6000, 6000]);
    assert.deepEqual(prompts, [[`${fake.base}/device`, "ABCD-EFGH", null]]);
    assert.equal(await auth.token(), "access-0");
  });

  it("device code expired_token is an auth error", async () => {
    fake.deviceScript = [{ error: "authorization_pending" }, { error: "expired_token" }];
    await assert.rejects(deviceAuth().login(), (e: unknown) => e instanceof OppAuthError && e.code === "expired_token");
  });

  it("stores tokens in a 0600 file inside a 0700 directory", async () => {
    fake.deviceScript = [{ access_token: "access-0", refresh_token: "refresh-0" }];
    const auth = deviceAuth();
    await auth.login();
    assert.equal((await fs.stat(auth.store.file)).mode & 0o777, 0o600);
    assert.equal((await fs.stat(path.dirname(auth.store.file))).mode & 0o777, 0o700);
  });

  it("refreshes once on 401 and persists the rotated refresh token", async () => {
    fake.deviceScript = [{ access_token: "access-0", refresh_token: "refresh-0" }];
    const auth = deviceAuth();
    await auth.login();
    fake.tools.set("t", () => ok({ ok: true }));
    fake.validTokens.delete("access-0");
    assert.deepEqual(await transport(auth).callTool("t", {}), { ok: true });
    assert.equal(fake.tokenRequests.filter((r) => r.grant_type === "refresh_token").length, 1);
    assert.equal((await auth.store.read())?.refresh_token, "refresh-1");
    assert.equal(fake.calls.at(-1)?.token, "access-1");
  });

  it("agent login registers, claims with a retried code, and then authenticates", async () => {
    const auth = new AgentCredentialAuth(fake.url, { agentName: "example-app", configDir: dir, clock });
    assert.equal(await auth.hasCredential(), false);
    const codes = ["WRONG", "RIGHT-CODE"];
    const prompts: string[] = [];
    const status = await auth.login({
      loginHint: "person@example.com", readCode: async () => codes.shift()!, onPrompt: (u) => { prompts.push(u); },
    });
    assert.equal(status.claimed, true);
    assert.equal(fake.identityRequests.find((r) => r.type === "service_auth")?.login_hint, "person@example.com");
    assert.equal(await auth.hasCredential(), true);
    assert.deepEqual(prompts, [`${fake.base}/claim/abc`]);
    assert.match(auth.store.file, /agent-example-app\.node\.json$/u);
    assert.equal((await auth.login()).claimed, true);
    assert.equal(fake.identityRequests.filter((r) => r.type === "anonymous").length, 1);
    fake.tools.set("t", () => ok({ ok: true }));
    assert.deepEqual(await transport(auth).callTool("t", {}), { ok: true });
    assert.ok(!JSON.stringify(await auth.store.read()).includes("agent-access"));
  });

  it("an agent claim without a login hint is refused before anything is registered", async () => {
    const auth = new AgentCredentialAuth(fake.url, { agentName: "example-app", configDir: dir, clock });
    for (const loginHint of [undefined, "", "  "]) {
      await assert.rejects(auth.login({ loginHint, readCode: async () => "RIGHT-CODE", onPrompt: () => {} }),
        (e: unknown) => e instanceof OppAuthError && e.code === "login_hint_required");
    }
    assert.deepEqual(fake.identityRequests, []);
    assert.equal(await auth.hasCredential(), false);
  });

  it("agent claims turned off at the provider say who can fix it", async () => {
    fake.claimsDisabled = true;
    const auth = new AgentCredentialAuth(fake.url, { agentName: "example-app", configDir: dir, clock });
    await assert.rejects(auth.login({ loginHint: "person@example.com", readCode: async () => "RIGHT-CODE", onPrompt: () => {} }),
      (e: unknown) => e instanceof OppAuthError && e.code === "auth_method_disabled" && !e.retryable &&
        e.message === "Claim start: The O++ server's sign-in provider has this sign-in method turned off for this environment; ask its admin.");
  });
});

describe("paging, device polling, single-flight refresh and https", () => {
  it("paginate stops on a repeated cursor and retries a 5xx page when idempotent", async () => {
    fake.tools.set("list", (_a, i) => i === 1 ? { raw: [503, {}, ""] } : ok({ rows: [i], next_cursor: "same" }));
    const rows: unknown[] = [];
    for await (const row of transport().paginate("list", {}, { itemsField: "rows", idempotent: true })) rows.push(row);
    assert.deepEqual(rows, [0, 2]);
    assert.equal(fake.calls.length, 3);
  });

  it("device polling keeps going through 503 and 429", async () => {
    fake.deviceScript = [{ status: 503 }, { status: 429, headers: { "Retry-After": "7" } }, { status: 429 },
      { error: "authorization_pending" }, { access_token: "access-0", refresh_token: "refresh-0" }];
    const auth = new DeviceCodeAuth(fake.url, { configDir: dir, clock, onPrompt: () => undefined });
    assert.equal((await auth.login()).signed_in, true);
    // 503: keep the interval; 429 + Retry-After: wait 7 s once; 429 without it: slow down by 5 s for good.
    assert.deepEqual(clock.sleeps, [1000, 1000, 7000, 6000, 6000]);
  });

  it("concurrent refreshes of one credential in a process are single-flight", async () => {
    fake.deviceScript = [{ access_token: "access-0", refresh_token: "refresh-0" }];
    const make = () => new DeviceCodeAuth(fake.url, { configDir: dir, onPrompt: () => undefined, clock });
    await make().login();
    fake.refreshDelayMs = 300;
    clock.t += 290_000; // the saved token is now inside the expiry margin
    const results = await Promise.all([make(), make(), make()].map((auth) => auth.token()));
    assert.deepEqual(results, ["access-1", "access-1", "access-1"]);
    assert.equal(fake.tokenRequests.filter((r) => r.grant_type === "refresh_token").length, 1);
    assert.equal((await make().store.read())?.refresh_token, "refresh-1");
  });

  it("a refused refresh token that another writer rotated is not forgotten", async () => {
    fake.deviceScript = [{ access_token: "access-0", refresh_token: "refresh-0" }];
    const auth = new DeviceCodeAuth(fake.url, { configDir: dir, clock, onPrompt: () => undefined });
    await auth.login();
    fake.refreshCounter = 1; // the server now expects refresh-1, which another sign-in saves without the lock
    fake.onRefresh = async (form) => {
      if (form.refresh_token === "refresh-0") await auth.store.write({ ...(await auth.store.read())!, refresh_token: "refresh-1" });
    };
    assert.equal(await auth.token({ forceRefresh: true }), "access-2");
    assert.equal((await auth.store.read())?.refresh_token, "refresh-2");
  });

  it("requires https except for localhost, for the server, issuer and endpoints", async () => {
    assert.throws(() => new Transport("http://plain.example/mcp"), (e: unknown) => e instanceof OppAuthError && e.code === "insecure_url");
    new Transport("http://localhost:8080/mcp");
    fake.issuerOverride = "http://auth.example";
    await assert.rejects(discover(fake.url), (e: unknown) => e instanceof OppAuthError && e.code === "insecure_url");
  });

  it("listTools stops on a repeated cursor", async () => {
    fake.toolsListLoop = true;
    assert.equal((await transport().listTools()).length, 2);
  });
});

const PYTHON_CLIENT = fileURLToPath(new URL("../../../python", import.meta.url));

/** Run a Python snippet with the Python client importable; resolves with its stdout once it prints `ready`. */
function python(code: string): { ready: Promise<void>; done: Promise<string> } {
  const child = spawn("python3", ["-c", `import sys; sys.path.insert(0, ${JSON.stringify(PYTHON_CLIENT)})\n${code}`]);
  let out = "";
  let err = "";
  let signal: () => void;
  const ready = new Promise<void>((resolve) => { signal = resolve; });
  child.stdout.on("data", (chunk) => { out += chunk; if (out.includes("ready")) signal(); });
  child.stderr.on("data", (chunk) => { err += chunk; });
  const done = new Promise<string>((resolve, reject) => child.on("close", (status) =>
    status === 0 ? resolve(out) : reject(new Error(`python exited ${status}: ${err}`))));
  return { ready, done };
}

describe("round 2 (key rule, one lock protocol, raw JSON-RPC code, generated iterators)", () => {
  it("a write whose idempotency_key is undefined or empty is not retried", async () => {
    fake.tools.set("dm_send", () => ({ raw: [503, {}, ""] }));
    const t = transport();
    for (const key of [undefined, ""]) {
      fake.calls = [];
      await assert.rejects(t.callTool("dm_send", { body: "hi", idempotency_key: key }), OppTransportError);
      assert.equal(fake.calls.length, 1);
      await assert.rejects(t.request("tools/call", { name: "dm_send", arguments: { idempotency_key: key } }), OppTransportError);
      assert.equal(fake.calls.length, 2);
    }
    assert.deepEqual(clock.sleeps, []);
  });

  it("a JSON-RPC error keeps its raw code in details", async () => {
    await assert.rejects(transport().callTool("missing_tool", {}),
      (e: unknown) => e instanceof OppToolError && e.code === "invalid_params" && e.details.jsonrpc_code === -32602);
  });

  it("a generated OppTools iterator pages through the real Transport", async () => {
    const pages: Record<string, [string[], string | null]> = { "": [["e1", "e2"], "n1"], n1: [["e3"], null] };
    fake.tools.set("knowledge_list", (args) => {
      const [paths, next] = pages[String(args.cursor ?? "")];
      return ok({ entries: paths.map((p) => ({ path: p })), next_cursor: next, has_more: next !== null });
    });
    const entries: unknown[] = [];
    for await (const entry of new OppTools(transport()).iterKnowledgeList({})) entries.push((entry as Json).path);
    assert.deepEqual(entries, ["e1", "e2", "e3"]);
  });

  it("Python and Node keep separate credential files and never read each other's", async () => {
    const nodeFile = CredentialStore.forResource(fake.url, "default", dir).file;
    assert.match(nodeFile, /default\.node\.json$/u);
    const py = python(`from pathlib import Path
from opp_client.auth import CredentialStore, DeviceCodeAuth
store = CredentialStore.for_resource(${JSON.stringify(fake.url)}, "default", Path(${JSON.stringify(dir)}))
store.write({"kind": "device", "refresh_token": "python-refresh"})
print("ready", store.path.name, DeviceCodeAuth(${JSON.stringify(fake.url)}, config_dir=Path(${JSON.stringify(dir)})).has_credential(), flush=True)`);
    await py.ready;
    const out = await py.done;
    assert.match(out, /ready default\.json True/u);
    const node = new DeviceCodeAuth(fake.url, { configDir: dir });
    assert.equal(await node.hasCredential(), false); // Python's sign-in is not Node's
    await node.store.write({ kind: "device", refresh_token: "node-refresh" });
    const check = python(`from pathlib import Path
from opp_client.auth import CredentialStore
print("ready", CredentialStore.for_resource(${JSON.stringify(fake.url)}, "default", Path(${JSON.stringify(dir)})).read()["refresh_token"], flush=True)`);
    assert.match(await check.done, /ready python-refresh/u);
  });
});

describe("round 4 (no null writes, agent re-read, sign-in lane, forced flights)", () => {
  const device = (extra: Json = {}) => new DeviceCodeAuth(fake.url, { configDir: dir, onPrompt: () => undefined, clock, ...extra });
  const signIn = async () => {
    fake.deviceScript.push({ access_token: "access-0", refresh_token: "refresh-0" });
    await device().login();
  };
  const refreshes = () => fake.tokenRequests.filter((r) => r.grant_type === "refresh_token").length;

  it("a revoked refresh token reports signed-out and leaves the file alone", async () => {
    await signIn();
    fake.refreshCounter = 9; // the server no longer accepts refresh-0
    await assert.rejects(device().token({ forceRefresh: true }), (e: unknown) => e instanceof OppAuthError && e.code === "not_signed_in");
    assert.equal((await device().store.read())?.refresh_token, "refresh-0");
    // Recorded as refused (a hash, not a copy): signed out, and no request until a new sign-in.
    assert.ok(!(await fs.readFile(device().store.refusedFile, "utf8")).includes("refresh-0"));
    assert.equal(await device().hasCredential(), false);
    assert.equal((await device().status()).signed_in, false);
    const sent = fake.tokenRequests.length;
    await assert.rejects(device().token(), (e: unknown) => e instanceof OppAuthError && e.code === "not_signed_in");
    assert.equal(fake.tokenRequests.length, sent);
    fake.deviceScript.push({ access_token: "access-new", refresh_token: "refresh-new" });
    await device().login(); // a new token no longer matches the marker
    assert.equal(await device().hasCredential(), true);
    assert.equal(await device().token(), "access-new");
  });

  it("a renewed sign-in that cannot be saved is kept in memory and saved on a later call", async () => {
    await signIn();
    clock.t += 290_000;
    const write = CredentialStore.prototype.write;
    CredentialStore.prototype.write = async () => { throw Object.assign(new Error("disk full"), { code: "ENOSPC" }); };
    try {
      await assert.rejects(device().token(), (e: unknown) => e instanceof OppAuthError && e.code === "credentials_not_saved"
        && e.message.includes(device().store.file));
      assert.equal(await device().token(), "access-1"); // still unsaved, but used from memory
      await assert.rejects(device().token({ forceRefresh: true })); // a second rotation while the disk still refuses
      assert.equal(await device().token(), "access-2");
    } finally {
      CredentialStore.prototype.write = write;
    }
    assert.equal((await device().store.read())?.refresh_token, "refresh-0");
    assert.equal(await device().token(), "access-2"); // the save is retried and now succeeds
    assert.equal((await device().store.read())?.refresh_token, "refresh-2");
    assert.equal(refreshes(), 2);
  });

  it("an agent adopts an assertion another process rotated instead of failing", async () => {
    const auth = new AgentCredentialAuth(fake.url, { agentName: "example-app", configDir: dir, clock });
    await auth.store.write({
      kind: "agent", resource: fake.url, issuer: fake.base, token_endpoint: `${fake.base}/oauth2/token`,
      identity_endpoint: `${fake.base}/agent/identity`,
      registration: { identity: { assertion: fakeJwt(Date.now() / 1000 + 30), refresh_token: { value: "agent-refresh-0" } } },
      claimed: true,
    });
    fake.agentRefreshCurrent = "agent-refresh-peer";
    fake.onAgentRefresh = async (body) => { // a peer process rotated it just before our refresh landed
      if (body.refresh_token === "agent-refresh-0") {
        await auth.store.write({ ...(await auth.store.read())!, registration: { identity: {
          assertion: fakeJwt(Date.now() / 1000 + 3600), refresh_token: { value: "agent-refresh-peer" } } } });
      }
    };
    assert.match(String(await auth.token()), /^agent-access-/u);
    assert.equal((await auth.store.read())?.registration.identity.refresh_token.value, "agent-refresh-peer");
  });

  it("logout during a refresh stays logged out", async () => {
    await signIn();
    fake.refreshDelayMs = 300;
    const refreshing = device().token({ forceRefresh: true });
    await new Promise((r) => setTimeout(r, 50));
    await device().logout();
    await refreshing;
    assert.equal(await device().store.read(), null);
  });

  it("a sign-in during a refresh is not overwritten", async () => {
    await signIn();
    fake.refreshDelayMs = 300;
    const refreshing = device().token({ forceRefresh: true });
    await new Promise((r) => setTimeout(r, 50));
    fake.deviceScript.push({ access_token: "fresh-login", refresh_token: "fresh-refresh" });
    await device().login();
    await refreshing;
    assert.equal((await device().store.read())?.refresh_token, "fresh-refresh");
  });

  it("a caller that read a stale token before a refresh finished does not rotate it again", async () => {
    await signIn();
    const stale = (await device().store.read())!;
    clock.t += 290_000; // within the expiry margin
    assert.equal(await device().token(), "access-1");
    class StaleOnce extends CredentialStore {
      private first = true;
      async read() { if (this.first) { this.first = false; return stale; } return super.read(); }
    }
    const late = device({ store: new StaleOnce(device().store.file) });
    assert.equal(await late.token(), "access-1");
    assert.equal(refreshes(), 1);
  });

  it("a forced caller does not join a running plain refresh, and forced callers share one queued flight", async () => {
    await signIn();
    clock.t += 290_000;
    fake.refreshDelayMs = 200;
    const plain = device().token();
    await new Promise((r) => setTimeout(r, 20));
    const [forcedA, forcedB] = await Promise.all([device().token({ forceRefresh: true }), device().token({ forceRefresh: true }), plain]);
    assert.equal(await plain, "access-1");
    assert.deepEqual([forcedA, forcedB], ["access-2", "access-2"]);
    assert.equal(refreshes(), 2);
  });
});

describe("agent saves, identity rotation, token privacy, outcomes", () => {
  const agentRecord = (expSeconds: number) => ({
    kind: "agent", resource: fake.url, issuer: fake.base, token_endpoint: `${fake.base}/oauth2/token`,
    identity_endpoint: `${fake.base}/agent/identity`,
    registration: { identity: { assertion: fakeJwt(Date.now() / 1000 + expSeconds), refresh_token: { value: "agent-refresh-0" } } },
    claimed: true,
  });
  const agent = () => new AgentCredentialAuth(fake.url, { agentName: "example-app", configDir: dir, clock });
  const identityRefreshes = () => fake.identityRequests.filter((r) => r.type === "refresh");
  const failWrites = async (fn: () => Promise<void>) => {
    const write = CredentialStore.prototype.write;
    CredentialStore.prototype.write = async () => { throw Object.assign(new Error("disk full"), { code: "ENOSPC" }); };
    try { await fn(); } finally { CredentialStore.prototype.write = write; }
  };

  it("an agent identity renewed while the disk is full is kept in memory and saved later", async () => {
    const auth = agent();
    await auth.store.write(agentRecord(30)); // near expiry: the next call rotates the identity
    await failWrites(async () => {
      await assert.rejects(auth.token(), (e: unknown) => e instanceof OppAuthError && e.code === "credentials_not_saved"
        && e.message.includes(auth.store.file));
      assert.match(String(await auth.token()), /^agent-access-/u); // from memory
    });
    assert.match(String(await auth.token()), /^agent-access-/u); // the disk recovered: one plain call saves
    assert.equal((await auth.store.read())?.registration.identity.refresh_token.value, fake.agentRefreshCurrent);
    assert.deepEqual(identityRefreshes().map((r) => r.refresh_token), ["agent-refresh-0"]); // the spent token is never resent
  });

  it("a 401 exchanges the current agent assertion without rotating the identity", async () => {
    const auth = agent();
    await auth.store.write(agentRecord(3600));
    await auth.token();
    await auth.token({ forceRefresh: true });
    assert.equal(identityRefreshes().length, 0);
    assert.equal(fake.tokenRequests.filter((r) => String(r.grant_type).endsWith("jwt-bearer")).length, 2);
  });

  it("tokens never appear in console output, util.inspect or JSON", async () => {
    const util = await import("node:util");
    const auth = agent();
    await auth.store.write(agentRecord(3600));
    const access = String(await auth.token());
    for (const holder of [transport(new StaticTokenAuth("static-secret-token")), transport(auth), new OppTools(transport(auth))]) {
      for (const text of [util.inspect(holder, { depth: 10, showHidden: true }), JSON.stringify(holder) ?? ""]) {
        assert.ok(!text.includes("static-secret-token") && !text.includes(access), text);
      }
    }
  });

  it("a write that may have run is reported as outcome_unknown, not retryable", async () => {
    fake.tools.set("space_post", () => ({ raw: [503, {}, ""] }));
    await assert.rejects(transport().callTool("space_post", { body: "hi" }),
      (e: unknown) => e instanceof OppTransportError && e.code === "outcome_unknown" && !e.retryable);
    assert.equal(fake.calls.length, 1);
  });

  it("an event stream cut off before the response is a retryable network error", async () => {
    fake.tools.set("t", (_a, i) => i === 0 ? { raw: [200, { "Content-Type": "text/event-stream" }, "event: message\ndata: {\"jsonrpc\""] } : ok({ ok: 1 }));
    assert.deepEqual(await transport().callTool("t", {}, { idempotent: true }), { ok: 1 });
  });

  it("a token endpoint failure inside the margin keeps using the unexpired token", async () => {
    fake.deviceScript.push({ access_token: "access-0", refresh_token: "refresh-0" });
    const auth = new DeviceCodeAuth(fake.url, { configDir: dir, onPrompt: () => undefined, clock });
    await auth.login();
    clock.t += 290_000; // inside the refresh margin, still unexpired
    const saved = (await auth.store.read())!;
    await auth.store.write({ ...saved, token_endpoint: "http://127.0.0.1:9/down" });
    assert.equal(await auth.token(), "access-0");
    await assert.rejects(auth.token({ forceRefresh: true }), OppTransportError); // after a 401 the old token is no use
    clock.t += 20_000;
    await assert.rejects(auth.token(), OppTransportError);
  });

  it("credentials are refused in a directory others can write, and logout leaves no temp files", async () => {
    const shared = new CredentialStore(path.join(dir, "shared", "x.node.json"));
    await fs.mkdir(path.dirname(shared.file), { mode: 0o700 });
    await shared.write({ kind: "device" });
    const leftover = path.join(path.dirname(shared.file), ".x.node.json.999.abc.tmp");
    await fs.writeFile(leftover, "secret"); // as left by a killed writer
    await shared.delete();
    assert.deepEqual(await fs.readdir(path.dirname(shared.file)), []);
    const chmod = fs.chmod;
    await fs.chmod(path.dirname(shared.file), 0o777);
    (fs as any).chmod = async () => { throw Object.assign(new Error("not yours"), { code: "EPERM" }); };
    try {
      await assert.rejects(shared.write({ kind: "device" }), (e: unknown) => e instanceof OppAuthError && e.code === "credentials_dir_unsafe");
    } finally {
      (fs as any).chmod = chmod;
    }
  });
});

describe("refresh failures and unsafe credential directories", () => {
  it("a write that never left because the token endpoint is down stays a retryable network error", async () => {
    fake.deviceScript.push({ access_token: "access-0", refresh_token: "refresh-0" });
    const auth = new DeviceCodeAuth(fake.url, { configDir: dir, onPrompt: () => undefined, clock });
    await auth.login();
    await auth.store.write({ ...(await auth.store.read())!, token_endpoint: "http://127.0.0.1:9/down" });
    clock.t += 400_000; // the access token has expired
    await assert.rejects(transport(auth).callTool("space_post", { body: "hi" }),
      (e: unknown) => e instanceof OppTransportError && e.code === "network_error" && e.retryable);
    assert.equal(fake.calls.length, 0);
  });

  it("an unsafe credentials directory is refused before any token is spent", async () => {
    fake.deviceScript.push({ access_token: "access-0", refresh_token: "refresh-0" });
    const auth = new DeviceCodeAuth(fake.url, { configDir: dir, onPrompt: () => undefined, clock });
    await auth.login();
    const chmod = fs.chmod;
    await fs.chmod(path.dirname(auth.store.file), 0o777);
    (fs as any).chmod = async () => { throw Object.assign(new Error("not yours"), { code: "EPERM" }); };
    try {
      await assert.rejects(auth.token({ forceRefresh: true }), (e: unknown) => e instanceof OppAuthError && e.code === "credentials_dir_unsafe");
    } finally {
      (fs as any).chmod = chmod;
    }
    assert.equal(fake.tokenRequests.filter((r) => r.grant_type === "refresh_token").length, 0);
  });
});
