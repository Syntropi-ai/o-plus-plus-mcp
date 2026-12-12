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
import { randomUUID } from "node:crypto";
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
    throw new OppTransportError("network_error", `Could not reach ${new URL(url).host}: ${reason}`, { retryable: true });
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
  return (await response.json()) as Json;
}

/** Decode an OAuth or WorkOS agent-auth response, mapping its error body to an exception. */
async function authResponse(response: Response, label: string): Promise<Json> {
  let data: unknown = null;
  try { data = await response.json(); } catch { /* not JSON */ }
  if (response.status >= 200 && response.status < 300 && data && typeof data === "object") return data as Json;
  const body = (data && typeof data === "object" ? data : {}) as Json;
  const code = body.error ?? body.code;
  const message = body.error_description ?? body.message ?? `${label} returned HTTP ${response.status}.`;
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

/** One JSON secret file, written atomically with mode 0600 in a 0700 directory. */
export interface LockTiming {
  /** A lock whose mtime is older than this is from a crashed process and may be taken over. */
  staleMs: number;
  /** How often the holder renews the lock's mtime; well under staleMs. */
  renewMs: number;
  /** How long to wait for a live holder before giving up. */
  waitMs: number;
}

const DEFAULT_LOCK_TIMING: LockTiming = { staleMs: 30_000, renewMs: 5_000, waitMs: 300_000 };

export class CredentialStore {
  readonly lockFile: string;

  constructor(readonly file: string, private readonly lockTiming: LockTiming = DEFAULT_LOCK_TIMING) {
    this.lockFile = path.join(path.dirname(file), `.${path.basename(file)}.lock`);
  }

  static forResource(resource: string, name: string, configDir?: string): CredentialStore {
    if (!name || /[\\/]/u.test(name) || name.startsWith(".")) throw new Error("credential name must be a plain file name");
    const host = new URL(resource).host.replace(/:/gu, "_");
    return new CredentialStore(path.join(configDir ?? defaultConfigDir(), "credentials", host, `${name}.json`));
  }

  private async ensureDir(): Promise<void> {
    const dir = path.dirname(this.file);
    await fs.mkdir(dir, { recursive: true, mode: 0o700 });
    for (const d of [dir, path.dirname(dir)]) await fs.chmod(d, 0o700).catch(() => undefined);
  }

  async read(): Promise<Json | null> {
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
    const tmp = path.join(path.dirname(this.file), `.${path.basename(this.file)}.${process.pid}.tmp`);
    await fs.writeFile(tmp, JSON.stringify(data), { mode: 0o600 });
    await fs.chmod(tmp, 0o600);
    await fs.rename(tmp, this.file);
  }

  async delete(): Promise<void> {
    await fs.rm(this.file, { force: true });
  }

  private async readText(file: string): Promise<string | null> {
    return fs.readFile(file, "utf8").catch(() => null);
  }

  private async takeOverIfStale(lock: string, nonce: string, staleMs: number): Promise<void> {
    const owner = await this.readText(lock);
    const stat = await fs.stat(lock).catch(() => null);
    if (owner === null || !stat || Date.now() - stat.mtimeMs <= staleMs) return;
    const aside = `${lock}.stale.${nonce}`;
    try {
      await fs.rename(lock, aside);
    } catch (error: any) {
      if (error?.code === "ENOENT") return; // another contender took it first
      throw error;
    }
    if ((await this.readText(aside)) !== owner) { // we moved a live owner's fresh lock: put it back
      await fs.link(aside, lock).catch((error: any) => { if (error?.code !== "EEXIST") throw error; });
    }
    await fs.rm(aside, { force: true });
  }

  /**
   * The cross-process lock around a token refresh. The protocol is the same in the Python client
   * (`auth.py` `CredentialStore.locked`), so a Python CLI and a Node client sharing a credential
   * file exclude each other:
   * - the lock is the file `.<name>.json.lock` holding the owner's random nonce, created O_EXCL;
   * - the owner renews its mtime every `renewMs` while held, so a slow refresh never looks stale;
   * - a lock older than `staleMs` belongs to a dead process. A contender takes it over atomically:
   *   rename it to a unique name, then check the renamed file still holds the nonce it judged stale;
   *   if a live owner's file was moved instead, link it back without clobbering and keep waiting;
   * - release removes the lock only if it still holds the owner's nonce.
   */
  async locked<T>(fn: () => Promise<T>): Promise<T> {
    await this.ensureDir();
    const { staleMs, renewMs, waitMs } = this.lockTiming;
    const lock = this.lockFile;
    const nonce = randomUUID().replace(/-/gu, "");
    const deadline = Date.now() + waitMs;
    for (;;) {
      try {
        await fs.writeFile(lock, nonce, { flag: "wx", mode: 0o600 });
        break;
      } catch (error: any) {
        if (error?.code !== "EEXIST") throw error;
        await this.takeOverIfStale(lock, nonce, staleMs);
        if (Date.now() > deadline) throw new OppAuthError("credentials_locked", `${lock} is held by another process.`);
        await new Promise((resolve) => setTimeout(resolve, 25));
      }
    }
    const renew = setInterval(() => {
      void this.readText(lock).then((owner) => { // never renew someone else's lock
        if (owner !== nonce) return undefined;
        const now = new Date();
        return fs.utimes(lock, now, now);
      }).catch(() => undefined);
    }, renewMs);
    renew.unref();
    try {
      return await fn();
    } finally {
      clearInterval(renew);
      if ((await this.readText(lock)) === nonce) await fs.rm(lock, { force: true });
    }
  }
}

/** Serializes async work within one process (the file lock covers other processes). */
class Mutex {
  private tail: Promise<unknown> = Promise.resolve();
  run<T>(fn: () => Promise<T>): Promise<T> {
    const next = this.tail.then(fn, fn);
    this.tail = next.catch(() => undefined);
    return next;
  }
}

// ------------------------------------------------------------------ providers

/** A fixed bearer token. It cannot refresh, so a second 401 surfaces as OppAuthError. */
export class StaticTokenAuth implements AuthProvider {
  constructor(private readonly accessToken: string) {
    if (!accessToken) throw new Error("accessToken is required");
  }
  async token(options: TokenOptions = {}): Promise<string | null> {
    return options.forceRefresh ? null : this.accessToken;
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
  private readonly mutex = new Mutex();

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
        await this.save(meta, clientId, tokens, null);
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
    const record = {
      kind: "device", resource: this.resource, issuer: meta.issuer, token_endpoint: meta.token_endpoint,
      client_id: clientId, refresh_token: tokens.refresh_token ?? refreshToken, access_token: tokens.access_token,
      expires_at: this.clock.now() + Number(tokens.expires_in || 300) * 1000,
    };
    await this.store.write(record);
    return record;
  }

  async status(): Promise<Json> {
    const saved = (await this.store.read()) ?? {};
    return { kind: "device", resource: this.resource, signed_in: Boolean(saved.refresh_token), credentials_file: this.store.file };
  }

  async hasCredential(): Promise<boolean> {
    return Boolean((await this.store.read())?.refresh_token);
  }

  async logout(): Promise<void> {
    await this.store.delete();
  }

  token(options: TokenOptions = {}): Promise<string | null> {
    return this.mutex.run(() => this.store.locked(async () => {
      const saved = await this.store.read();
      if (!saved || saved.kind !== "device") {
        throw new OppAuthError("not_signed_in", "Not signed in; run the device-code sign-in first.");
      }
      if (!options.forceRefresh && saved.access_token && saved.expires_at - this.clock.now() > ACCESS_TOKEN_MARGIN_MS) {
        return saved.access_token as string;
      }
      let current: Json = saved;
      for (let attempt = 0; attempt < 2; attempt += 1) {
        const refreshToken = current.refresh_token;
        if (!refreshToken) throw new OppAuthError("not_signed_in", "The saved sign-in has no refresh token; sign in again.");
        try {
          const tokens = await authResponse(await postForm(current.token_endpoint, {
            grant_type: "refresh_token", refresh_token: refreshToken, client_id: current.client_id, resource: this.resource,
          }), "Token refresh");
          return (await this.save(current, current.client_id, tokens, refreshToken)).access_token as string;
        } catch (error) {
          if (!(error instanceof OppAuthError) || error.code !== "invalid_grant") throw error;
          const latest = (await this.store.read()) ?? {};
          if (latest.refresh_token && latest.refresh_token !== refreshToken) {
            current = latest; // another sign-in or refresh rotated it meanwhile: use theirs
            continue;
          }
          if (latest.refresh_token === refreshToken) { // only forget the token that was refused
            await this.store.write({ ...latest, refresh_token: null, access_token: null });
          }
          throw new OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.");
        }
      }
      throw new OppAuthError("not_signed_in", "The sign-in expired or was revoked; sign in again.");
    }));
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
  loginHint?: string;
  readCode?: (prompt: string) => Promise<string>;
  onPrompt?: (verificationUri: string) => void;
  maxCodeAttempts?: number;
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
  private readonly mutex = new Mutex();
  private access: string | null = null; // memory only, per the provider's guidance
  private accessExpiresAt = 0;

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
   * printed URL, sign in and type the code the page shows. Re-running is safe.
   */
  async login(options: AgentLoginOptions = {}): Promise<Json> {
    await this.register();
    if (options.claim === false || (await this.status()).claimed) return this.status();
    const { verification_uri: uri } = await this.startClaim({ loginHint: options.loginHint });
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
    const saved = await this.store.read();
    if (!saved || saved.kind !== "agent") throw new OppAuthError("not_registered", "No agent identity saved; register one first.");
    return saved;
  }

  /** Create and save an anonymous registration; reuses an existing one unless `replace`. */
  register(options: { replace?: boolean } = {}): Promise<Json> {
    return this.mutex.run(() => this.store.locked(async () => {
      if (!options.replace && (await this.store.read())?.kind === "agent") return this.status();
      const meta = await discover(this.resource);
      const agent = meta.agent_auth;
      if (!agent || !(agent.identity_types_supported ?? []).includes("anonymous")) {
        throw new OppAuthError("agent_registration_unsupported", "The authorization server does not offer anonymous agent registration.");
      }
      const reg = await authResponse(await postJson(agent.identity_endpoint, { type: "anonymous" }), "Agent registration");
      if (!reg.identity?.assertion) throw new OppAuthError("invalid_registration", "Agent registration returned no identity assertion.");
      await this.store.write({
        kind: "agent", resource: this.resource, issuer: meta.issuer, token_endpoint: meta.token_endpoint,
        identity_endpoint: agent.identity_endpoint, claim_endpoint: agent.claim_endpoint ?? null,
        revocation_endpoint: agent.revocation_endpoint ?? meta.revocation_endpoint ?? null,
        registration: reg, claimed: false,
      });
      this.access = null;
      return this.status();
    }));
  }

  /** Start the claim ceremony; returns the non-secret URL the person opens. */
  async startClaim(options: { loginHint?: string } = {}): Promise<Json> {
    const saved = await this.load();
    const claimToken = saved.registration?.claim?.token;
    if (!claimToken || !saved.claim_endpoint) throw new OppAuthError("not_claimable", "This identity cannot be claimed (already claimed?).");
    const attempt = await authResponse(await postJson(saved.claim_endpoint, {
      type: "service_auth", claim_token: claimToken, ...(options.loginHint ? { login_hint: options.loginHint } : {}),
    }), "Claim start");
    return { verification_uri: attempt.attempt?.verification_uri ?? null };
  }

  /** Finish the claim with the code the person read off the claim page. */
  completeClaim(userCode: string): Promise<Json> {
    return this.mutex.run(() => this.store.locked(async () => {
      const saved = await this.load();
      const claimToken = saved.registration?.claim?.token;
      if (!claimToken) throw new OppAuthError("not_claimable", "This identity has no claim token.");
      const verified = await authResponse(await postJson(`${saved.claim_endpoint}/complete`, {
        claim_token: claimToken, user_code: userCode.trim(),
      }), "Claim completion");
      if (!verified.identity?.assertion) throw new OppAuthError("invalid_claim", "Claim completion returned no identity.");
      await this.store.write({ ...saved, registration: verified, claimed: true });
      this.access = null;
      return this.status();
    }));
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
    return this.mutex.run(() => this.store.locked(async () => {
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
      this.access = null;
    }));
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
    await this.store.write(next); // the refresh token rotates: persist before using the new assertion
    return next;
  }

  private async exchange(saved: Json): Promise<Json> {
    return authResponse(await postForm(saved.token_endpoint, {
      grant_type: JWT_BEARER_GRANT, assertion: saved.registration.identity.assertion, resource: this.resource,
    }), "Agent token exchange");
  }

  token(options: TokenOptions = {}): Promise<string | null> {
    return this.mutex.run(async () => {
      if (!options.forceRefresh && this.access && this.accessExpiresAt - this.clock.now() > ACCESS_TOKEN_MARGIN_MS) return this.access;
      const credential = await this.store.locked(async () => {
        let saved = await this.load();
        const identity = saved.registration.identity;
        const exp = jwtExpMs(identity.assertion);
        const expiring = exp > 0 && exp - this.clock.now() < ASSERTION_MARGIN_MS;
        if (expiring || (options.forceRefresh && identity.refresh_token?.value)) saved = await this.refreshAssertion(saved);
        try {
          return await this.exchange(saved);
        } catch (error) {
          if (!(error instanceof OppAuthError) || error.code !== "invalid_grant") throw error;
          return this.exchange(await this.refreshAssertion(saved));
        }
      });
      this.access = credential.access_token as string;
      this.accessExpiresAt = this.clock.now() + Number(credential.expires_in || 300) * 1000;
      return this.access;
    });
  }
}
