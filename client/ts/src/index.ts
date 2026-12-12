// TypeScript client for O++, generated from the server's tools/list.
export { OppTools, TOOL_NAMES } from "./tools.js";
export type { ToolName, ToolTransport } from "./tools.js";
export { InputValidationError } from "./validate.js";
export type * from "./types.js";
export {
  AgentCredentialAuth, CredentialStore, DeviceCodeAuth, StaticTokenAuth, defaultConfigDir, discover, requireHttps, systemClock,
} from "./auth.js";
export type {
  AgentCredentialAuthOptions, AgentLoginOptions, AuthProvider, Clock, DeviceCodeAuthOptions, DevicePrompt, LockTiming, TokenOptions,
} from "./auth.js";
export { OppAuthError, OppError, OppToolError, OppTransportError } from "./errors.js";
export { PROTOCOL_VERSION, Transport, newIdempotencyKey } from "./transport.js";
export type { CallOptions, PaginateOptions, TransportOptions } from "./transport.js";
