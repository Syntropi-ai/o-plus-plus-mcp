/**
 * Errors raised by the O++ transport and sign-in. Every one is an `OppError`; a generated method
 * that rejects its arguments before sending throws `InputValidationError` instead:
 *
 * - `OppToolError`: the server refused or failed a tool call. `code` is its stable error code;
 *   `retryable` is true only when the server said so (the transport already retried those
 *   with identical arguments, so the same `idempotency_key`).
 * - `OppAuthError`: sign-in is missing, expired or refused.
 * - `OppTransportError`: no usable answer (network, HTTP 5xx/429, malformed response). `retryable`
 *   says whether repeating it is safe; a call that may have run but was not safe to repeat throws
 *   `outcome_unknown` with `retryable` false.
 *
 * Messages never contain tokens, assertions or other secrets.
 */
export interface OppErrorOptions {
  retryable?: boolean;
  retryAfter?: number | null;
  details?: Record<string, unknown>;
  status?: number;
}

export class OppError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly retryAfter: number | null;
  readonly details: Record<string, unknown>;

  constructor(code: string, message: string, options: OppErrorOptions = {}) {
    super(message);
    this.name = new.target.name;
    this.code = code;
    this.retryable = options.retryable ?? false;
    this.retryAfter = options.retryAfter ?? null;
    this.details = options.details ?? {};
  }
}

export class OppToolError extends OppError {}

export class OppAuthError extends OppError {}

export class OppTransportError extends OppError {
  readonly status: number | null;

  constructor(code: string, message: string, options: OppErrorOptions = {}) {
    super(code, message, options);
    this.status = options.status ?? null;
  }
}

const JSONRPC_CODES: Record<number, string> = {
  [-32700]: "parse_error",
  [-32600]: "invalid_request",
  [-32601]: "method_not_found",
  [-32602]: "invalid_params",
  [-32603]: "internal_error",
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The server's bounded `{ error: { code, message, retryable?, retry_after_seconds?, ... } }` projection. */
export function toolErrorFromPayload(payload: Record<string, unknown>): OppToolError {
  const error = isRecord(payload.error) ? payload.error : payload;
  const code = typeof error.code === "string" ? error.code : "tool_error";
  const message = typeof error.message === "string" ? error.message : "The tool call failed.";
  const after = error.retry_after_seconds;
  const { code: _code, message: _message, ...details } = error;
  return new OppToolError(code, message, {
    retryable: error.retryable === true,
    retryAfter: typeof after === "number" && after > 0 ? after : null,
    details,
  });
}

/** A JSON-RPC `error` member: a protocol-level refusal, never retried. */
export function toolErrorFromJsonRpc(error: Record<string, unknown>): OppToolError {
  const raw = error.code;
  const code = typeof raw === "number" ? (JSONRPC_CODES[raw] ?? `jsonrpc_${raw}`) : String(raw ?? "jsonrpc_error");
  const message = typeof error.message === "string" ? error.message : "The request failed.";
  // The raw code stays in details, so a proxy can forward the error unchanged.
  return new OppToolError(code, message, { details: { jsonrpc_code: raw, ...(error.data === undefined ? {} : { data: error.data }) } });
}
