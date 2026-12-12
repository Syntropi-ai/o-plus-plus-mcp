/**
 * MCP streamable-HTTP transport for the O++ client.
 *
 * `callTool(name, args)` resolves to the tool's `structuredContent` or rejects with an `OppError`.
 * Below that line the transport owns:
 *
 * - MCP session: `initialize` on first use, `Mcp-Session-Id` and the negotiated protocol version on
 *   every request, one transparent re-initialize if the server forgets the session.
 * - Auth: the provider's bearer token on every request; on HTTP 401 the provider refreshes once and
 *   the request is repeated once.
 * - Retries with exponential backoff and jitter, only when repeating is safe: a tool error the server
 *   marked `retryable` (honouring `retry_after_seconds`); HTTP 429 (honouring `Retry-After`); HTTP 5xx
 *   or a network failure, but for `tools/call` only when the call carries a non-empty `idempotency_key`
 *   or the caller passed `idempotent: true`, which the generated client does for tools whose
 *   `readOnlyHint` or `idempotentHint` is set. Every retry sends identical arguments, so a write keeps
 *   its key.
 * - Paging: `paginate()` follows `next_cursor` until the server says there is no more.
 */
import { randomUUID } from "node:crypto";
import { type AuthProvider, type Clock, request, requireHttps, systemClock } from "./auth.js";
import {
  OppAuthError, OppError, OppToolError, OppTransportError, toolErrorFromJsonRpc, toolErrorFromPayload,
} from "./errors.js";

export const PROTOCOL_VERSION = "2025-06-18";

type Json = Record<string, any>;

/** A fresh key for one logical write. Reuse it only to retry that same write. */
export function newIdempotencyKey(prefix = "opp"): string {
  return `${prefix}-${randomUUID().replace(/-/gu, "")}`;
}

export interface TransportOptions {
  auth?: AuthProvider | null;
  clientName?: string;
  clientVersion?: string;
  timeoutMs?: number;
  maxAttempts?: number;
  baseDelayMs?: number;
  maxDelayMs?: number;
  maxRetryWaitMs?: number;
  clock?: Clock;
  random?: () => number;
}

export interface CallOptions {
  /** True allows retries after 5xx and network failures without a key (generated: readOnlyHint or idempotentHint). */
  idempotent?: boolean;
}

export interface PaginateOptions extends CallOptions {
  cursorField?: string;
  nextField?: string;
  itemsField?: string;
  maxPages?: number;
}

/** True only for a non-empty string key; `undefined` is dropped from the JSON and protects nothing. */
export function hasIdempotencyKey(args: Record<string, unknown>): boolean {
  return typeof args.idempotency_key === "string" && args.idempotency_key !== "";
}

/** Whether a request may be sent again after an ambiguous (5xx or network) failure. */
function repeatable(method: string, args: Record<string, unknown>, idempotent: boolean | undefined): boolean {
  return idempotent ?? (method !== "tools/call" || hasIdempotencyKey(args));
}

function retryAfterSeconds(value: string | null): number | null {
  if (!value) return null;
  const seconds = Number(value);
  if (Number.isFinite(seconds)) return Math.max(0, seconds);
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, (date - Date.now()) / 1000) : null;
}

function parseChallenge(header: string | null): Record<string, string> {
  const out: Record<string, string> = {};
  if (!header) return out;
  const params = header.includes(" ") ? header.slice(header.indexOf(" ") + 1) : "";
  for (const part of params.split(",")) {
    const eq = part.indexOf("=");
    if (eq > 0) out[part.slice(0, eq).trim()] = part.slice(eq + 1).trim().replace(/^"|"$/gu, "");
  }
  return out;
}

interface HttpAnswer {
  status: number;
  headers: Headers;
  text: string;
}

/** One MCP connection to an O++ endpoint, e.g. `https://qa.agent.syntropi.ai/mcp`. */
export class Transport {
  readonly auth: AuthProvider | null;
  serverInfo: Json | null = null;
  /** The server's initialize instructions, e.g. for a proxy to forward. */
  instructions: string | null = null;
  private readonly clientInfo: { name: string; version: string };
  private readonly timeoutMs: number;
  private readonly maxAttempts: number;
  private readonly baseDelayMs: number;
  private readonly maxDelayMs: number;
  private readonly maxRetryWaitMs: number;
  private readonly clock: Clock;
  private readonly random: () => number;
  private nextId = 1;
  private sessionId: string | null = null;
  private protocolVersion = PROTOCOL_VERSION;
  private initializing: Promise<void> | null = null;

  constructor(readonly url: string, options: TransportOptions = {}) {
    requireHttps(url, "The O++ server URL");
    this.auth = options.auth ?? null;
    this.clientInfo = { name: options.clientName ?? "opp-client", version: options.clientVersion ?? "0" };
    this.timeoutMs = options.timeoutMs ?? 120_000;
    this.maxAttempts = Math.max(1, options.maxAttempts ?? 5);
    this.baseDelayMs = options.baseDelayMs ?? 500;
    this.maxDelayMs = options.maxDelayMs ?? 30_000;
    this.maxRetryWaitMs = options.maxRetryWaitMs ?? 120_000;
    this.clock = options.clock ?? systemClock;
    this.random = options.random ?? Math.random;
  }

  // ---------------------------------------------------------------- public API

  async callTool(name: string, args: Record<string, unknown> = {}, options: CallOptions = {}): Promise<Record<string, unknown>> {
    const frozen = { ...args };
    const safe = repeatable("tools/call", frozen, options.idempotent);
    for (let attempt = 1; ; attempt += 1) {
      try {
        const result = await this.send("tools/call", { name, arguments: frozen }, safe);
        if (result.isError) throw Transport.toolError(result);
        return Transport.structured(result);
      } catch (error) {
        if (!(error instanceof OppToolError) || !error.retryable || attempt >= this.maxAttempts) throw error;
        await this.backoff(attempt, error);
      }
    }
  }

  /**
   * Yield each page (or each item of `itemsField`) until the server has no more. Stops when the next
   * cursor is empty, `has_more` is false, or the cursor stops moving.
   */
  async *paginate(name: string, args: Record<string, unknown> = {}, options: PaginateOptions = {}): AsyncGenerator<any> {
    const cursorField = options.cursorField ?? "cursor";
    const nextField = options.nextField ?? "next_cursor";
    const current: Record<string, unknown> = { ...args };
    const seen = new Set<unknown>(current[cursorField] ? [current[cursorField]] : []);
    for (let pages = 1; ; pages += 1) {
      const page = await this.callTool(name, current, { idempotent: options.idempotent });
      if (options.itemsField === undefined) yield page;
      else yield* ((page[options.itemsField] as unknown[] | undefined) ?? []);
      const cursor = page[nextField];
      if (!cursor || page.has_more === false || seen.has(cursor)) return;
      if (options.maxPages !== undefined && pages >= options.maxPages) return;
      seen.add(cursor);
      current[cursorField] = cursor;
    }
  }

  /**
   * Send one raw JSON-RPC request and resolve to its `result` unchanged (e.g. for a proxy). A
   * `tools/call` result keeps `isError` and is not retried on a tool error; it is repeated after
   * 5xx/network failures only with an `idempotency_key` or `idempotent: true`.
   */
  async request(method: string, params: Record<string, unknown> = {}, options: CallOptions = {}): Promise<Json> {
    const args = (params.arguments ?? {}) as Record<string, unknown>;
    const safe = repeatable(method, args, options.idempotent);
    return this.send(method, { ...params }, safe);
  }

  /** Every tool the server advertises to this caller, following `nextCursor`. */
  async listTools(): Promise<Json[]> {
    const tools: Json[] = [];
    let cursor: string | undefined;
    const seen = new Set<string>();
    for (;;) {
      const result = await this.send("tools/list", cursor ? { cursor } : {}, true);
      tools.push(...(result.tools ?? []));
      cursor = result.nextCursor;
      if (!cursor || seen.has(cursor)) return tools;
      seen.add(cursor);
    }
  }

  /** End the MCP session on the server, if one was opened. */
  async close(): Promise<void> {
    const session = this.sessionId;
    this.sessionId = null;
    this.initializing = null;
    if (!session) return;
    await request(this.url, { method: "DELETE", headers: this.headers(null, session), timeoutMs: 10_000 }).catch(() => undefined);
  }

  // ---------------------------------------------------------------- JSON-RPC

  private async send(method: string, params: Json, safe: boolean): Promise<Json> {
    for (let attempt = 1; ; attempt += 1) {
      const progress = { sent: false }; // true only while the call itself is on the wire
      try {
        await this.ensureSession();
        return await this.exchange(method, params, progress);
      } catch (error) {
        const mayHaveRun = progress.sent && !(error instanceof OppTransportError && error.details.not_sent);
        if (error instanceof OppTransportError && error.retryable && mayHaveRun && !safe && error.status !== 429) {
          throw new OppTransportError("outcome_unknown", `${error.message} The request may have run, so it was not repeated.`, {
            status: error.status ?? undefined, details: { ...error.details, cause: error.code },
          });
        }
        if (!(error instanceof OppTransportError) || !error.retryable || attempt >= this.maxAttempts) throw error;
        await this.backoff(attempt, error);
      }
    }
  }

  /**
   * Send once, refreshing auth once on 401 and re-initializing once on a lost session.
   * `progress.sent` is true only while the call may have reached the server: a token refresh or
   * re-initialize failure, or a 401/404 answer, means it did not run.
   */
  private async exchange(method: string, params: Json, progress: { sent: boolean }): Promise<Json> {
    let refreshed = false;
    let reinitialized = false;
    let token = this.auth ? await this.auth.token() : null;
    for (;;) {
      const id = this.nextId++;
      progress.sent = true;
      const answer = await this.post({ jsonrpc: "2.0", id, method, params }, token, this.sessionId);
      if (answer.status === 401 || answer.status === 404) progress.sent = false; // refused before running
      if (answer.status === 401 && this.auth && !refreshed) {
        refreshed = true;
        token = await this.auth.token({ forceRefresh: true });
        if (token) continue;
      }
      if (answer.status === 404 && this.sessionId && !reinitialized) {
        reinitialized = true;
        this.sessionId = null;
        this.initializing = null;
        await this.ensureSession();
        continue;
      }
      const message = this.message(answer, id);
      if (message.error) throw toolErrorFromJsonRpc(message.error);
      if (!message.result || typeof message.result !== "object") {
        throw new OppTransportError("invalid_response", `${method} returned no result object.`, { status: answer.status });
      }
      return message.result as Json;
    }
  }

  private ensureSession(): Promise<void> {
    if (!this.initializing) {
      this.initializing = this.initialize().catch((error) => {
        this.initializing = null;
        throw error;
      });
    }
    return this.initializing;
  }

  private async initialize(): Promise<void> {
    let token = this.auth ? await this.auth.token() : null;
    const id = this.nextId++;
    const body = {
      jsonrpc: "2.0", id, method: "initialize",
      params: { protocolVersion: PROTOCOL_VERSION, capabilities: {}, clientInfo: this.clientInfo },
    };
    let answer = await this.post(body, token, null);
    if (answer.status === 401 && this.auth) {
      token = await this.auth.token({ forceRefresh: true });
      answer = await this.post(body, token, null);
    }
    const message = this.message(answer, id);
    if (message.error) throw toolErrorFromJsonRpc(message.error);
    const result = (message.result ?? {}) as Json;
    this.sessionId = answer.headers.get("mcp-session-id");
    this.protocolVersion = result.protocolVersion ?? PROTOCOL_VERSION;
    this.serverInfo = result.serverInfo ?? null;
    this.instructions = typeof result.instructions === "string" ? result.instructions : null;
    const note = await this.post({ jsonrpc: "2.0", method: "notifications/initialized" }, token, this.sessionId);
    if (note.status >= 400 && note.status !== 404 && note.status !== 405) this.message(note, null);
  }

  // ---------------------------------------------------------------- HTTP

  private headers(token: string | null, session: string | null): Record<string, string> {
    return {
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      "MCP-Protocol-Version": this.protocolVersion,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(session ? { "Mcp-Session-Id": session } : {}),
    };
  }

  private async post(message: Json, token: string | null, session: string | null): Promise<HttpAnswer> {
    const response = await request(this.url, {
      method: "POST", headers: this.headers(token, session), body: JSON.stringify(message), timeoutMs: this.timeoutMs,
    });
    let text: string;
    try { text = await response.text(); } catch (error) {
      throw new OppTransportError("network_error", `The response from ${new URL(this.url).host} was cut off.`, { retryable: true });
    }
    return { status: response.status, headers: response.headers, text };
  }

  private static json(text: string): any {
    try { return text.trim() ? JSON.parse(text) : null; } catch { return null; }
  }

  /** The JSON-RPC response for `id`, or the HTTP failure mapped to an OppError. */
  private message(answer: HttpAnswer, id: number | null): Json {
    if (answer.status === 401 || answer.status === 403) throw Transport.authError(answer);
    if (answer.status === 429 || answer.status >= 500) {
      throw new OppTransportError(answer.status === 429 ? "rate_limited" : "server_error", `O++ returned HTTP ${answer.status}.`, {
        status: answer.status, retryable: true, retryAfter: retryAfterSeconds(answer.headers.get("retry-after")),
      });
    }
    if (answer.status >= 300 && answer.status !== 202) {
      const error = Transport.json(answer.text)?.error;
      if (error && typeof error.code === "number") throw toolErrorFromJsonRpc(error);
      throw new OppTransportError(typeof error?.code === "string" ? error.code : `http_${answer.status}`,
        typeof error?.message === "string" ? error.message : `O++ returned HTTP ${answer.status}.`, { status: answer.status });
    }
    if (id === null) return {};
    if ((answer.headers.get("content-type") ?? "").toLowerCase().includes("text/event-stream")) {
      for (const block of answer.text.replace(/\r\n/gu, "\n").split("\n\n")) {
        const data = block.split("\n").filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart()).join("\n");
        const message = data ? Transport.json(data) : null;
        if (message && message.id === id && ("result" in message || "error" in message)) return message;
      }
      throw new OppTransportError("network_error", "The event stream ended without a response (cut off?).", { status: answer.status, retryable: true });
    }
    let body = Transport.json(answer.text);
    if (Array.isArray(body)) body = body.find((m) => m && m.id === id);
    if (!body || typeof body !== "object") {
      throw new OppTransportError("invalid_response", "O++ returned no JSON-RPC response.", { status: answer.status });
    }
    return body;
  }

  private static authError(answer: HttpAnswer): OppAuthError {
    const challenge = parseChallenge(answer.headers.get("www-authenticate"));
    const error = Transport.json(answer.text)?.error;
    const code = (typeof error?.code === "string" ? error.code : null) ?? challenge.error
      ?? (answer.status === 401 ? "unauthorized" : "forbidden");
    const message = (typeof error?.message === "string" ? error.message : null) ?? challenge.error_description
      ?? (answer.status === 401 ? "Sign-in required or expired." : "This identity lacks the grant for that tool.");
    return new OppAuthError(code, message, {
      details: { status: answer.status, ...(challenge.resource_metadata ? { resource_metadata: challenge.resource_metadata } : {}) },
    });
  }

  // ---------------------------------------------------------------- helpers

  private static toolError(result: Json): OppToolError {
    if (result.structuredContent?.error && typeof result.structuredContent.error === "object") {
      return toolErrorFromPayload(result.structuredContent);
    }
    for (const item of result.content ?? []) {
      if (item?.type !== "text") continue;
      const payload = Transport.json(item.text ?? "");
      if (payload && typeof payload === "object") return toolErrorFromPayload(payload);
      return new OppToolError("tool_error", String(item.text || "The tool call failed."));
    }
    return new OppToolError("tool_error", "The tool call failed.");
  }

  private static structured(result: Json): Record<string, unknown> {
    if (result.structuredContent && typeof result.structuredContent === "object" && !Array.isArray(result.structuredContent)) {
      return result.structuredContent;
    }
    const joined = (result.content ?? []).filter((c: Json) => c?.type === "text").map((c: Json) => c.text ?? "").join("\n");
    if (!joined) return {};
    const parsed = Transport.json(joined);
    if (parsed === null) return { text: joined };
    return typeof parsed === "object" && !Array.isArray(parsed) ? parsed : { value: parsed };
  }

  private async backoff(attempt: number, error: OppError): Promise<void> {
    const afterMs = error.retryAfter === null ? 0 : error.retryAfter * 1000;
    if (afterMs > this.maxRetryWaitMs) throw error;
    const ceiling = Math.min(this.maxDelayMs, this.baseDelayMs * 2 ** (attempt - 1));
    const delay = ceiling / 2 + this.random() * ceiling / 2; // equal jitter: spread out, never zero
    await this.clock.sleep(Math.max(delay, afterMs));
  }
}
