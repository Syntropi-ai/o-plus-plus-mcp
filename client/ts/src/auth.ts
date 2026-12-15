/**
 * Sign-in for the O++ client. Three providers share one contract, `token({ forceRefresh })`:
 *
 * - `StaticTokenAuth`: a bearer token you already hold.
 * - `DeviceCodeAuth`: OAuth device-code sign-in as a person. `login()` prints the verification
 *   URL and code, polls until approved, and keeps the refresh token in a 0600 file under the
 *   user's config directory.
 * - `AgentCredentialAuth`: the agent's own identity via WorkOS Agent Registration: `register()`,
 *   optional `startClaim()` / `completeClaim()` by a person, then assertion-for-token exchange on
 *   demand. Access tokens stay in memory.
 *
 * The authorization server is discovered from the MCP resource's protected-resource metadata.
 * Credential files are per resource host, so QA and Production never share a token. Nothing here
 * prints or logs a secret.
 */
import { createHash, randomBytes } from "node:crypto";
import { promises as fs } from "node:fs";
import os from "node:os";
import path from "node:path";
import { OppAuthError, OppTransportError } from "./errors.js";

export const DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code";
export const JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer";
export const DEFAULT_SCOPE = "openid profile email offline_access";
const ACCESS_TOKEN_MARGIN_MS = 60_000;
const ASSERTION_MARGIN_MS = 120_000;
export const USER_AGENT = "opp-client-ts/0";

type Json = Record<string, any>;

export interface TokenOptions {
  forceRefresh?: boolean;
}

/** A source of bearer tokens for one MCP resource. `null` means "send no Authorization". */
export interface AuthProvider {
  token(options?: TokenOptions): Promise<string | null>;
}

export interface Clock {
  now(): number; // milliseconds
  sleep(ms: number): Promise<void>;
}

export const systemClock: Clock = {
  now: () => Date.now(),
  sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
};

// ------------------------------------------------------------------ HTTP

/** fetch without following redirects; network failures become retryable OppTransportErrors. */
export async function request(url: string, init: RequestInit & { timeoutMs?: number } = {}): Promise<Response> {
  const { timeoutMs = 60_000, ...rest } = init;
  const headers = new Headers(rest.headers);
  headers.set("User-Agent", USER_AGENT);
  try {
    return await fetch(url, { ...rest, headers, redirect: "manual", signal: AbortSignal.timeout(timeoutMs) });
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    // Refused or unresolvable: the request never left this machine, so it cannot have run.
    const cause = (error as { cause?: { code?: string } })?.cause?.code;
    const notSent = cause === "ECONNREFUSED" || cause === "ENOTFOUND" || cause === "EAI_AGAIN";
    throw new OppTransportError("network_error", `Could not reach ${new URL(url).host}: ${reason}`, {
      retryable: true, ...(notSent ? { details: { not_sent: true } } : {}),
    });
  }
}

/** The body as text; a body cut off mid-transfer is a retryable network error. */
async function bodyText(response: Response, url: string): Promise<string> {
  try { return await response.text(); } catch {
    throw new OppTransportError("network_error", `The response from ${new URL(url).host} was cut off.`, { retryable: true, status: response.status });
  }
}

function postJson(url: string, body: Json): Promise<Response> {
  return request(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify(body),
    timeoutMs: 30_000,
  });
}

function postForm(url: string, form: Record<string, string>): Promise<Response> {
  return request(url, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded", Accept: "application/json" },
    body: new URLSearchParams(form).toString(),
    timeoutMs: 30_000,
  });
}

async function getJson(url: string): Promise<Json> {
  const response = await request(url, { headers: { Accept: "application/json" }, timeoutMs: 20_000 });
  if (response.status !== 200) {
    throw new OppTransportError("discovery_failed", `GET ${url} returned HTTP ${response.status}.`, {
      status: response.status, retryable: response.status >= 500 || response.status === 429,
    });
  }
  try { return JSON.parse(await bodyText(response, url)) as Json; } catch (error) {
    if (error instanceof OppTransportError) throw error;
    throw new OppTransportError("invalid_response", `GET ${url} returned invalid JSON.`, { status: response.status });
  }
}

/** Provider codes whose own message doesn't tell the person what to do: the message shown instead. */
const AUTH_MESSAGES: Record<string, string> = {
  auth_method_disabled: "The O++ server's sign-in provider has this sign-in method turned off for this environment; ask its admin.",
};

/** Decode an OAuth or WorkOS agent-auth response, mapping its error body to an exception. */
async function authResponse(response: Response, label: string): Promise<Json> {
  let data: unknown = null;
  const text = await bodyText(response, response.url || "http://auth.invalid");
  try { data = JSON.parse(text); } catch { /* not JSON */ }
  if (response.status >= 200 && response.status < 300) {
    if (data && typeof data === "object") return data as Json;
    throw new OppTransportError("invalid_response", `${label} returned invalid JSON.`, { status: response.status });
  }
  const body = (data && typeof data === "object" ? data : {}) as Json;
  const code = body.error ?? body.code;
  const message = AUTH_MESSAGES[String(code)] ?? body.error_description ?? body.message ?? `${label} returned HTTP ${response.status}.`;
  if (response.status === 429 || response.status >= 500 || code === "rate_limit_exceeded") {
    const after = Number(body.retry_after ?? response.headers.get("retry-after"));
    throw new OppTransportError(String(code ?? "server_error"), `${label}: ${message}`, {
      status: response.status, retryable: true, retryAfter: Number.isFinite(after) && after > 0 ? after : null,
    });
  }
  throw new OppAuthError(String(code ?? `http_${response.status}`), `${label}: ${message}`);
}

// ------------------------------------------------------------------ discovery

const discoveryCache = new Map<string, Promise<Json>>();

export function protectedResourceMetadataUrl(resource: string): string {
  const url = new URL(resource);
  return `${url.origin}/.well-known/oauth-protected-resource${url.pathname}`;
}

const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** Refuse a plain-http URL, except for a local development server. */
export function requireHttps(url: string, label: string): string {
  const parsed = new URL(url);
  if (parsed.protocol === "https:" || (parsed.protocol === "http:" && LOCAL_HOSTS.has(parsed.hostname))) return url;
  throw new OppAuthError("insecure_url", `${label} must use https (http is allowed only for localhost): ${url}`);
}

const ENDPOINT_FIELDS = ["token_endpoint", "registration_endpoint", "device_authorization_endpoint", "revocation_endpoint"];
const AGENT_ENDPOINT_FIELDS = ["identity_endpoint", "claim_endpoint", "revocation_endpoint"];

/**
 * The authorization-server metadata for an MCP resource URL (cached per process). The resource, the
 * issuer and every endpoint used must be https (http only for localhost).
 */
export function discover(resource: string): Promise<Json> {
  requireHttps(resource, "The O++ server URL");
  let pending = discoveryCache.get(resource);
  if (!pending) {
    pending = (async () => {
      const prm = await getJson(protectedResourceMetadataUrl(resource));
      const issuer = Array.isArray(prm.authorization_servers) && typeof prm.authorization_servers[0] === "string"
        ? prm.authorization_servers[0].replace(/\/$/u, "") : null;
      if (!issuer) throw new OppAuthError("discovery_failed", `${resource} does not name an authorization server.`);
      requireHttps(issuer, "The authorization server");
      const meta = await getJson(`${issuer}/.well-known/oauth-authorization-server`);
      if (String(meta.issuer ?? "").replace(/\/$/u, "") !== issuer) {
        throw new OppAuthError("discovery_failed", "Authorization-server metadata does not match its issuer.");
      }
      const agent = (meta.agent_auth ?? {}) as Json;
      for (const field of ENDPOINT_FIELDS) if (meta[field] != null) requireHttps(String(meta[field]), `The ${field.replace(/_/gu, " ")}`);
      for (const field of AGENT_ENDPOINT_FIELDS) if (agent[field] != null) requireHttps(String(agent[field]), `The ${field.replace(/_/gu, " ")}`);
      return meta;
    })();
    pending.catch(() => discoveryCache.delete(resource));
    discoveryCache.set(resource, pending);
  }
  return pending;
}

// ------------------------------------------------------------------ credential files

/** `$OPP_CONFIG_DIR`, else the platform's per-user config directory plus `opp`. */
export function defaultConfigDir(): string {
  if (process.env.OPP_CONFIG_DIR) return process.env.OPP_CONFIG_DIR;
  if (process.platform === "win32" && process.env.APPDATA) return path.join(process.env.APPDATA, "opp");
  if (process.platform === "darwin") return path.join(os.homedir(), "Library", "Application Support", "opp");
  return path.join(process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"), "opp");
}

/**
 * One JSON secret file, written atomically (temp file + rename) with mode 0600 in a 0700 directory.
 *
 * Node has no kernel file lock, so the TypeScript client never shares a credential file with the
 * Python client (which locks its `<name>.json` with flock): its files are `<name>.node.json`, with
 * their own sign-in. Within one Node process, credential updates for a file run one at a time and a
 * token refresh is single-flight. Across Node processes there is no lock: use one Node process per
 * credential name, and give concurrent processes distinct names. If a refresh is refused, the file is
 * re-read: when another process rotated the token meanwhile, the refresh is retried once with theirs;
 * otherwise the client reports signed-out and leaves the file as it is (it never writes a null token,
 * which could erase a peer's newer sign-in). Instead it records the refused token's SHA-256 (never a
 * copy) in `.<name>.node.json.refused`: while that matches the saved token the sign-in counts as
 * signed out and no request is sent. A new sign-in replaces the token, so the marker stops matching.
 */
const tokenHash = (token: string): string => createHash("sha256").update(token).digest("hex");

/**
 * A record whose save failed after the server had rotated a token, per credential file: what the
 * file still holds (as JSON text) and the record. This process keeps using it and retries the save.
 */
const unsaved = new Map<string, { onDisk: string; record: Json }>();

export class CredentialStore {
  constructor(readonly file: string) {}

  static forResource(resource: string, name: string, configDir?: string): CredentialStore {
    if (!name || /[\\/]/u.test(name) || name.startsWith(".")) throw new Error("credential name must be a plain file name");
    const host = new URL(resource).host.replace(/:/gu, "_");
    return new CredentialStore(path.join(configDir ?? defaultConfigDir(), "credentials", host, `${name}.node.json`));
  }

  private async ensureDir(): Promise<void> {
    await fs.mkdir(path.dirname(this.file), { recursive: true, mode: 0o700 });
    await this.checkDir();
  }

  /** Refuse (to read or write) a credentials directory that isn't ours with mode 0700. */
  private async checkDir(): Promise<void> {
    const dir = path.dirname(this.file);
    for (const d of [dir, path.dirname(dir)]) await fs.chmod(d, 0o700).catch(() => undefined);
    const st = await fs.stat(dir);
    if (process.getuid && (st.uid !== process.getuid() || (st.mode & 0o077) !== 0)) {
      throw new OppAuthError("credentials_dir_unsafe", `${dir} must be yours with mode 0700; fix it or set OPP_CONFIG_DIR.`);
    }
  }

  async read(): Promise<Json | null> {
    try { await fs.stat(path.dirname(this.file)); } catch { return null; }
    await this.checkDir(); // before any network call can spend a token
    let text: string;
    try { text = await fs.readFile(this.file, "utf8"); } catch (error: any) {
      if (error?.code === "ENOENT") return null;
      throw error;
    }
    try { return JSON.parse(text) as Json; } catch {
      throw new OppAuthError("credentials_corrupt", `${this.file} is not valid JSON; sign in again.`);
    }
  }

  async write(data: Json): Promise<void> {
    await this.ensureDir();
    const tmp = path.join(path.dirname(this.file), `.${path.basename(this.file)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`);
    try {
      await fs.writeFile(tmp, JSON.stringify(data), { mode: 0o600, flag: "wx" }); // wx: never through a planted file or link
      await fs.rename(tmp, this.file);
    } finally {
      await fs.rm(tmp, { force: true }); // never leave a copy of a secret behind
    }
  }

  /**
   * Write `record` over `replacing` (what `load()` returned). If the write fails, the server may
   * already have rotated the token it replaces, so the record is kept for this process: `load()`
   * returns it and retries the save. Throws `credentials_not_saved` naming the file, never a raw fs error.
   */
  async save(record: Json, replacing: Json | null): Promise<void> {
    try {
      await this.write(record);
    } catch (error: any) {
      const onDisk = unsaved.get(this.file)?.onDisk ?? JSON.stringify(replacing ?? null); // across repeated failures
      unsaved.set(this.file, { onDisk, record: { ...record } });
      throw new OppAuthError("credentials_not_saved", `The credentials were renewed but could not be saved to ${this.file} `
        + `(${error?.code ?? error}). This process keeps using them and retries the save on each call; if it exits first, sign in or register again.`);
    }
    unsaved.delete(this.file);
  }

  /** The saved record, or this process's newer one whose save failed (saving it again). */
  async load(): Promise<Json | null> {
    const saved = await this.read();
    const pending = unsaved.get(this.file);
    if (!pending) return saved;
    if (JSON.stringify(saved ?? null) !== pending.onDisk) { // signed out, or signed in again elsewhere: theirs wins
      unsaved.delete(this.file);
      return saved;
    }
    try {
      await this.write(pending.record);
      unsaved.delete(this.file);
    } catch { /* keep using it from memory; the next call tries again */ }
    return { ...pending.record };
  }

  hasUnsaved(): boolean {
    return unsaved.has(this.file);
  }

  discardUnsaved(): void {
    unsaved.delete(this.file);
  }

  get refusedFile(): string {
    return path.join(path.dirname(this.file), `.${path.basename(this.file)}.refused`);
  }

  async markRefused(refreshToken: string): Promise<void> {
    await this.ensureDir();
    const tmp = `${this.refusedFile}.${randomBytes(6).toString("hex")}.tmp`;
    try { // best effort: without the marker the next call just asks the server once more
      await fs.writeFile(tmp, tokenHash(refreshToken), { mode: 0o600, flag: "wx" });
      await fs.rename(tmp, this.refusedFile);
    } catch {
      await fs.rm(tmp, { force: true }).catch(() => undefined);
    }
  }

  /** True when `record`'s refresh token is the one the server last refused. */
  async isRefused(record: Json | null): Promise<boolean> {
    const token = record?.refresh_token;
    if (!token) return false;
    try { return (await fs.readFile(this.refusedFile, "utf8")) === tokenHash(token); } catch (error: any) {
      if (error?.code === "ENOENT") return false;
      throw error;
    }
  }

  async delete(): Promise<void> {
    this.discardUnsaved();
    const dir = path.dirname(this.file);
    const prefix = `.${path.basename(this.file)}.`;
    const names = await fs.readdir(dir).catch(() => [] as string[]);
    for (const name of names) if (name.startsWith(prefix) && name.endsWith(".tmp")) await fs.rm(path.join(dir, name), { force: true });
    await fs.rm(this.refusedFile, { force: true });
    await fs.rm(this.file, { force: true });
  }
}

const fileQueues = new Map<string, Promise<unknown>>();
const flights = new Map<string, { running?: Promise<unknown>; queuedForced?: Promise<unknown> }>();

/** Runs credential updates for one file one at a time within this process. */
function serialized<T>(file: string, fn: () => Promise<T>): Promise<T> {
  const next = (fileQueues.get(file) ?? Promise.resolve()).then(fn, fn);
  const tail = next.catch(() => undefined);
  fileQueues.set(file, tail);
  void tail.then(() => { if (fileQueues.get(file) === tail) fileQueues.delete(file); });
  return next;
}

/**
 * One refresh per credential file at a time, in this process. A plain caller joins the running (or
 * queued) flight, whose body re-checks freshness before rotating anything. A forced caller (after a
 * 401) never joins a flight that already started: it joins the queued forced flight, or queues one
 * that runs after the current flight.
 */
function singleFlight<T>(file: string, forced: boolean, fn: (forced: boolean) => Promise<T>): Promise<T> {
  let state = flights.get(file);
  if (!state) flights.set(file, state = {});
  const flight = state;
  const joinable = forced ? flight.queuedForced : (flight.running ?? flight.queuedForced);
  if (joinable) return joinable as Promise<T>;
  const promise: Promise<T> = serialized(file, async () => {
    if (flight.queuedForced === promise) {
      flight.queuedForced = undefined;
      flight.running = promise;
    }
    try { return await fn(forced); } finally { if (flight.running === promise) flight.running = undefined; }
  });
  if (forced && flight.running) flight.queuedForced = promise;
  else flight.running = promise;
  return promise;
}

// ------------------------------------------------------------------ providers

/** A fixed bearer token. It cannot refresh, so a second 401 surfaces as OppAuthError. */
export class StaticTokenAuth implements AuthProvider {
  readonly #accessToken: string; // #private: never shown by console.log, util.inspect or JSON.stringify

  constructor(accessToken: string) {
    if (!accessToken) throw new Error("accessToken is required");
    this.#accessToken = accessToken;
  }
  async token(options: TokenOptions = {}): Promise<string | null> {
    return options.forceRefresh ? null : this.#accessToken;
  }
}

function jwtExpMs(token: unknown): number {
  if (typeof token !== "string" || token.split(".").length !== 3) return 0;
  try {
    const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString("utf8"));
    return typeof payload.exp === "number" ? payload.exp * 1000 : 0;
  } catch { return 0; }
}

export type DevicePrompt = (verificationUri: string, userCode: string | null, completeUri: string | null) => void;

const printPrompt: DevicePrompt = (uri, code, complete) => {
  const lines = [`To sign in to O++, open ${complete ?? uri}`];
  if (code) lines.push(complete ? `and confirm the code ${code}` : `and enter the code ${code}`);
  process.stderr.write(`${lines.join("\n")}\n`);
};

export interface DeviceCodeAuthOptions {
  name?: string;
  clientName?: string;
  scope?: string;
  configDir?: string;
  store?: CredentialStore;
  onPrompt?: DevicePrompt;
  clock?: Clock;
}

/** Device-code sign-in as a person (RFC 8628), refresh token kept in a 0600 file. */
export class DeviceCodeAuth implements AuthProvider {
  readonly store: CredentialStore;
  private readonly clientName: string;
  private readonly scope: string;
  private readonly onPrompt: DevicePrompt;
  private readonly clock: Clock;

  constructor(readonly resource: string, options: DeviceCodeAuthOptions = {}) {
    this.store = options.store ?? CredentialStore.forResource(resource, options.name ?? "default", options.configDir);
    this.clientName = options.clientName ?? "O++ client";
    this.scope = options.scope ?? DEFAULT_SCOPE;
    this.onPrompt = options.onPrompt ?? printPrompt;
    this.clock = options.clock ?? systemClock;
  }

  private async clientId(meta: Json, saved: Json | null): Promise<string> {
    if (saved?.client_id && saved.issuer === meta.issuer) return saved.client_id;
    const client = await authResponse(await postJson(meta.registration_endpoint, {
      client_name: this.clientName,
      grant_types: [DEVICE_CODE_GRANT, "refresh_token"],
      token_endpoint_auth_method: "none",
      redirect_uris: ["http://127.0.0.1/callback"],
      response_types: ["code"],
    }), "Client registration");
    return client.client_id;
  }

  /** Run the device flow: show the URL and code, poll until approved. Returns non-secret status. */
  async login(options: { timeoutMs?: number } = {}): Promise<Json> {
    const meta = await discover(this.resource);
    if (!meta.device_authorization_endpoint) {
      throw new OppAuthError("device_flow_unsupported", "The authorization server has no device endpoint.");
    }
    const clientId = await this.clientId(meta, await this.store.read());
    const device = await authResponse(await postForm(meta.device_authorization_endpoint, {
      client_id: clientId, scope: this.scope, resource: this.resource,
    }), "Device authorization");
    this.onPrompt(device.verification_uri, device.user_code ?? null, device.verification_uri_complete ?? null);
    let intervalMs = Number(device.interval || 5) * 1000;
    const expiresMs = Number(device.expires_in || 900) * 1000;
    const deadline = this.clock.now() + Math.min(expiresMs, options.timeoutMs ?? expiresMs);
    let waitMs = intervalMs;
    for (;;) {
      await this.clock.sleep(waitMs);
      waitMs = intervalMs;
      try {
        const tokens = await authResponse(await postForm(meta.token_endpoint, {
          grant_type: DEVICE_CODE_GRANT, device_code: device.device_code, client_id: clientId, resource: this.resource,
        }), "Device sign-in");
        await serialized(this.store.file, () => this.save(meta, clientId, tokens, null)); // after any refresh's write
        return this.status();
      } catch (error) {
        if (error instanceof OppTransportError) { // 429, 5xx or network: the code is still valid, keep polling
          if (error.retryAfter !== null) waitMs = Math.max(intervalMs, error.retryAfter * 1000); // Retry-After: once
          else if (error.status === 429 || error.code === "rate_limit_exceeded") intervalMs = waitMs = intervalMs + 5_000;
        } else if (!(error instanceof OppAuthError)) {
          throw error;
        } else if (error.code === "slow_down") {
          intervalMs = waitMs = intervalMs + 5_000; // RFC 8628 section 3.5
        } else if (error.code !== "authorization_pending") {
          throw error; // expired_token, access_denied...
        }
      }
      if (this.clock.now() + waitMs > deadline) {
        throw new OppAuthError("expired_token", "The sign-in code expired before it was approved; sign in again.");
      }
    }
  }

  private async save(meta: Json, clientId: string, tokens: Json, refreshToken: string | null): Promise<Json> {
    const record = this.record(meta, clientId, tokens, refreshToken);
    await this.store.save(record, await this.store.read());
    return record;
  }

  private record(meta: Json, clientId: string, tokens: Json, refreshToken: string | null): Json {
    return {
      kind: "device", resource: this.resource, issuer: meta.issuer, token_endpoint: meta.token_endpoint,
      client_id: clientId, refresh_token: tokens.refresh_token ?? refreshToken, access_token: tokens.access_token,
      expires_at: this.clock.now() + Number(tokens.expires_in || 300) * 1000,
    };
  }

  async status(): Promise<Json> {
    return { kind: "device", resource: this.resource, signed_in: await this.hasCredential(), credentials_file: this.store.file };
  }

  async hasCredential(): Promise<boolean> {
    const saved = await this.store.read();
    return Boolean(saved?.refresh_token) && !(await this.store.isRefused(saved));
  }

  /** Sign out. Runs after any refresh in flight, so the refresh can't write the sign-in back. */
  async logout(): Promise<void> {
    await serialized(this.store.file, () => this.store.delete());
  }

  private async validAccess(saved: Json | null): Promise<string | null> {
    if (!saved || saved.kind !== "device") {
      throw new OppAuthError("not_signed_in", "Not signed in; run the device-code sign-in first.");
    }
    if (await this.store.isRefused(saved)) { // known dead: don't send it again
      throw new OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.");
    }
    return saved.access_token && saved.expires_at - this.clock.now() > ACCESS_TOKEN_MARGIN_MS ? saved.access_token as string : null;
  }

  async token(options: TokenOptions = {}): Promise<string | null> {
    const forced = Boolean(options.forceRefresh);
    if (!forced && !this.store.hasUnsaved()) {
      const access = await this.validAccess(await this.store.read());
      if (access) return access;
    }
    return singleFlight(this.store.file, forced, (force) => this.refresh(force));
  }

  private async refresh(forced: boolean): Promise<string> {
    let current: Json = (await this.store.load()) ?? {};
    const access = await this.validAccess(current);
    if (access && !forced) return access; // another caller refreshed while this one waited
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const refreshToken = current.refresh_token;
      if (!refreshToken) throw new OppAuthError("not_signed_in", "The saved sign-in has no refresh token; sign in again.");
      let tokens: Json;
      try {
        tokens = await authResponse(await postForm(current.token_endpoint, {
          grant_type: "refresh_token", refresh_token: refreshToken, client_id: current.client_id, resource: this.resource,
        }), "Token refresh");
      } catch (error) {
        if (error instanceof OppTransportError && !forced && current.access_token && current.expires_at > this.clock.now()) {
          return current.access_token as string; // the token endpoint failed, but this token still works for now
        }
        if (!(error instanceof OppAuthError) || error.code !== "invalid_grant") throw error;
        this.store.discardUnsaved();
        const latest = (await this.store.read()) ?? {};
        if (latest.refresh_token && latest.refresh_token !== refreshToken && !(await this.store.isRefused(latest))) {
          current = latest; // another sign-in or refresh rotated it meanwhile: use theirs
          continue;
        }
        // Only a hash marker: rewriting the file could erase a newer sign-in a peer is saving right now.
        if (latest.refresh_token === refreshToken) await this.store.markRefused(refreshToken);
        throw new OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.");
      }
      const record = this.record(current, current.client_id, tokens, refreshToken);
      await this.store.save(record, current); // the old refresh token is spent: kept in memory if this fails
      return record.access_token as string;
    }
    throw new OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.");
  }
}

export interface AgentCredentialAuthOptions {
  agentName?: string;
  configDir?: string;
  store?: CredentialStore;
  clock?: Clock;
}

export interface AgentLoginOptions {
  claim?: boolean;
  /** The email of the person whose O++ account claims the agent; a claim needs it. */
  loginHint?: string;
  readCode?: (prompt: string) => Promise<string>;
  onPrompt?: (verificationUri: string) => void;
  maxCodeAttempts?: number;
}

function requireLoginHint(loginHint: string | undefined): string {
  const hint = typeof loginHint === "string" ? loginHint.trim() : "";
  if (!hint) {
    throw new OppAuthError("login_hint_required", "Claiming an agent needs loginHint: the email of the person whose O++ account claims it.");
  }
  return hint;
}

const printClaimPrompt = (uri: string): void => {
  process.stderr.write(`To link this agent to your O++ account, open ${uri}\nsign in, and type the code the page shows.\n`);
};

async function readLine(prompt: string): Promise<string> {
  const { createInterface } = await import("node:readline/promises");
  const rl = createInterface({ input: process.stdin, output: process.stderr });
  try { return await rl.question(prompt); } finally { rl.close(); }
}

/**
 * The agent's own identity via WorkOS Agent Registration. Pre-claim it can read Community and
 * propose; once a person claims it, its tokens carry that person's grants under the agent's actor.
 */
export class AgentCredentialAuth implements AuthProvider {
  readonly store: CredentialStore;
  readonly agentName: string;
  private readonly clock: Clock;
  #access: string | null = null; // memory only, per the provider's guidance; #private keeps it out of logs
  #accessExpiresAt = 0;

  constructor(readonly resource: string, options: AgentCredentialAuthOptions = {}) {
    this.agentName = options.agentName ?? "agent";
    this.store = options.store ?? CredentialStore.forResource(resource, `agent-${this.agentName}`, options.configDir);
    this.clock = options.clock ?? systemClock;
  }

  /** True once an identity is saved for this agent name (claimed or not). */
  async hasCredential(): Promise<boolean> {
    return (await this.store.read())?.kind === "agent";
  }

  /**
   * Register this agent if needed and, unless `claim: false`, have a person claim it: they open the
   * printed URL, sign in and type the code the page shows. Re-running is safe. A claim needs
   * `loginHint`, checked before anything is registered.
   */
  async login(options: AgentLoginOptions = {}): Promise<Json> {
    if (options.claim !== false && !(await this.status()).claimed) requireLoginHint(options.loginHint);
    await this.register();
    if (options.claim === false || (await this.status()).claimed) return this.status();
    const { verification_uri: uri } = await this.startClaim({ loginHint: options.loginHint ?? "" });
    (options.onPrompt ?? printClaimPrompt)(String(uri));
    const read = options.readCode ?? readLine;
    const attempts = options.maxCodeAttempts ?? 3;
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await this.completeClaim(await read("Code shown on the claim page: "));
      } catch (error) {
        const again = error instanceof OppAuthError && ["claim_not_confirmed", "invalid_user_code"].includes(error.code);
        if (!again || attempt >= attempts) throw error;
        process.stderr.write(`${error.message} Try again.\n`);
      }
    }
  }

  private async load(): Promise<Json> {
    const saved = await this.store.load();
    if (!saved || saved.kind !== "agent") throw new OppAuthError("not_registered", "No agent identity saved; register one first.");
    return saved;
  }

  /** Create and save an anonymous registration; reuses an existing one unless `replace`. */
  register(options: { replace?: boolean } = {}): Promise<Json> {
    return serialized(this.store.file, async () => {
      const current = await this.store.load();
      if (!options.replace && current?.kind === "agent") return this.status();
      const meta = await discover(this.resource);
      const agent = meta.agent_auth;
      if (!agent || !(agent.identity_types_supported ?? []).includes("anonymous")) {
        throw new OppAuthError("agent_registration_unsupported", "The authorization server does not offer anonymous agent registration.");
      }
      const reg = await authResponse(await postJson(agent.identity_endpoint, { type: "anonymous" }), "Agent registration");
      if (!reg.identity?.assertion) throw new OppAuthError("invalid_registration", "Agent registration returned no identity assertion.");
      await this.store.save({
        kind: "agent", resource: this.resource, issuer: meta.issuer, token_endpoint: meta.token_endpoint,
        identity_endpoint: agent.identity_endpoint, claim_endpoint: agent.claim_endpoint ?? null,
        revocation_endpoint: agent.revocation_endpoint ?? meta.revocation_endpoint ?? null,
        registration: reg, claimed: false,
      }, current);
      this.#access = null;
      return this.status();
    });
  }

  /**
   * Start the claim ceremony for the person whose email is `loginHint`; returns the non-secret URL
   * they open. The provider's service_auth claim requires the hint.
   */
  async startClaim(options: { loginHint: string }): Promise<Json> {
    const loginHint = requireLoginHint(options.loginHint);
    const saved = await this.load();
    const claimToken = saved.registration?.claim?.token;
    if (!claimToken || !saved.claim_endpoint) throw new OppAuthError("not_claimable", "This identity cannot be claimed (already claimed?).");
    const attempt = await authResponse(await postJson(saved.claim_endpoint, {
      type: "service_auth", claim_token: claimToken, login_hint: loginHint,
    }), "Claim start");
    return { verification_uri: attempt.attempt?.verification_uri ?? null };
  }

  /** Finish the claim with the code the person read off the claim page. */
  completeClaim(userCode: string): Promise<Json> {
    return serialized(this.store.file, async () => {
      const saved = await this.load();
      const claimToken = saved.registration?.claim?.token;
      if (!claimToken) throw new OppAuthError("not_claimable", "This identity has no claim token.");
      const verified = await authResponse(await postJson(`${saved.claim_endpoint}/complete`, {
        claim_token: claimToken, user_code: userCode.trim(),
      }), "Claim completion");
      if (!verified.identity?.assertion) throw new OppAuthError("invalid_claim", "Claim completion returned no identity.");
      await this.store.save({ ...saved, registration: verified, claimed: true }, saved);
      this.#access = null;
      return this.status();
    });
  }

  async status(): Promise<Json> {
    const saved = (await this.store.read()) ?? {};
    return {
      kind: "agent", resource: this.resource, registered: saved.kind === "agent", claimed: Boolean(saved.claimed),
      registration_id: saved.registration?.id ?? null, credentials_file: this.store.file,
    };
  }

  /** Revoke the whole registration at the provider, then forget it locally. */
  revoke(): Promise<void> {
    return serialized(this.store.file, async () => {
      const saved = await this.load();
      const identity = saved.registration?.identity ?? {};
      const refresh = identity.refresh_token?.value;
      const response = await postForm(saved.revocation_endpoint, refresh
        ? { token: refresh, token_type_hint: "refresh_token" }
        : { token: identity.assertion, token_type_hint: "identity_assertion" });
      if (response.status !== 200) {
        await authResponse(response, "Revocation");
        throw new OppAuthError(`http_${response.status}`, `Revocation returned HTTP ${response.status}.`);
      }
      await this.store.delete();
      this.#access = null;
    });
  }

  private async refreshAssertion(saved: Json): Promise<Json> {
    const refresh = saved.registration?.identity?.refresh_token?.value;
    if (!refresh) throw new OppAuthError("expired_assertion", "The agent identity expired and has no refresh token; register again.");
    let reg: Json;
    try {
      reg = await authResponse(await postJson(saved.identity_endpoint, { type: "refresh", refresh_token: refresh }), "Agent identity refresh");
    } catch (error) {
      if (error instanceof OppAuthError) {
        throw new OppAuthError("expired_assertion", `The agent identity could not be refreshed (${error.code}); register or claim it again.`);
      }
      throw error;
    }
    const next = { ...saved, registration: reg };
    await this.store.save(next, saved); // the old refresh token is spent: kept in memory if this fails
    return next;
  }

  /** Refresh the assertion, or adopt the file's newer one if another process rotated it meanwhile. */
  private async refreshAssertionOrLatest(saved: Json): Promise<Json> {
    const used = saved.registration?.identity?.refresh_token?.value;
    try {
      return await this.refreshAssertion(saved);
    } catch (error) {
      if (!(error instanceof OppAuthError) || error.code === "credentials_not_saved") throw error; // report it once
      const latest = await this.load();
      const current = latest.registration?.identity?.refresh_token?.value;
      if (current && current !== used) return latest;
      throw error;
    }
  }

  private async exchange(saved: Json): Promise<Json> {
    return authResponse(await postForm(saved.token_endpoint, {
      grant_type: JWT_BEARER_GRANT, assertion: saved.registration.identity.assertion, resource: this.resource,
    }), "Agent token exchange");
  }

  async token(options: TokenOptions = {}): Promise<string | null> {
    if (!options.forceRefresh && !this.store.hasUnsaved() && this.#access
      && this.#accessExpiresAt - this.clock.now() > ACCESS_TOKEN_MARGIN_MS) return this.#access;
    let credential: Json;
    try {
      credential = await this.renew(Boolean(options.forceRefresh));
    } catch (error) {
      if (error instanceof OppTransportError && !options.forceRefresh && this.#access && this.#accessExpiresAt > this.clock.now()) {
        return this.#access; // the provider failed, but this token still works for now
      }
      throw error;
    }
    this.#access = credential.access_token as string;
    this.#accessExpiresAt = this.clock.now() + Number(credential.expires_in || 300) * 1000;
    return this.#access;
  }

  private renew(forced: boolean): Promise<Json> {
    return singleFlight(this.store.file, forced, async () => {
      let saved = await this.load();
      const exp = jwtExpMs(saved.registration.identity.assertion);
      // Rotate the long-lived identity only when it is about to expire or is refused; a 401
      // (forced) first tries a fresh exchange of the current assertion.
      if (exp > 0 && exp - this.clock.now() < ASSERTION_MARGIN_MS) saved = await this.refreshAssertionOrLatest(saved);
      try {
        return await this.exchange(saved);
      } catch (error) {
        if (!(error instanceof OppAuthError) || error.code !== "invalid_grant") throw error;
        const latest = await this.load(); // another process may have rotated the assertion
        if (latest.registration?.identity?.assertion !== saved.registration.identity.assertion) return this.exchange(latest);
        return this.exchange(await this.refreshAssertionOrLatest(saved));
      }
    });
  }
}
