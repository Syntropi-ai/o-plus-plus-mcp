/**
 * Check tool arguments against the tool's input schema before a call.
 *
 * Covers the JSON Schema keywords the O++ catalog uses. It errs toward
 * accepting: `format` is not checked and a pattern JavaScript cannot compile
 * is skipped, because the server's own validation stays the authority.
 */

export type JsonSchema = { [keyword: string]: unknown };

/** Arguments do not match the tool's input schema; nothing was sent. */
export class InputValidationError extends Error {
  constructor(readonly tool: string, readonly path: string, readonly reason: string) {
    super(`${tool}: ${path}: ${reason}`);
    this.name = "InputValidationError";
  }
}

export function validateInput(tool: string, schema: JsonSchema | undefined, args: Record<string, unknown>): void {
  const error = check(schema, args, "arguments");
  if (error) throw new InputValidationError(tool, error[0], error[1]);
}

type Failure = [path: string, reason: string] | undefined;

const regexCache = new Map<string, RegExp | null>();

function regex(pattern: string): RegExp | null {
  if (!regexCache.has(pattern)) {
    let compiled: RegExp | null = null;
    try {
      compiled = new RegExp(pattern);
    } catch {
      compiled = null;
    }
    regexCache.set(pattern, compiled);
  }
  return regexCache.get(pattern) ?? null;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isType(value: unknown, kind: string): boolean {
  switch (kind) {
    case "null": return value === null;
    case "boolean": return typeof value === "boolean";
    case "integer": return Number.isInteger(value);
    case "number": return typeof value === "number" && Number.isFinite(value);
    case "string": return typeof value === "string";
    case "array": return Array.isArray(value);
    case "object": return isObject(value);
    default: return true;
  }
}

function equal(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

function check(schema: unknown, value: unknown, path: string): Failure {
  if (!isObject(schema)) return undefined;
  const s = schema as JsonSchema;
  if (s.type !== undefined) {
    const kinds = (Array.isArray(s.type) ? s.type : [s.type]) as string[];
    if (!kinds.some(kind => isType(value, kind))) return [path, `expected ${kinds.join(" or ")}`];
  }
  if ("const" in s && !equal(value, s.const)) return [path, `must be ${JSON.stringify(s.const)}`];
  if (Array.isArray(s.enum) && !s.enum.some(option => equal(option, value))) {
    return [path, `must be one of ${s.enum.map(v => JSON.stringify(v)).join(", ")}`];
  }
  for (const part of (s.allOf as unknown[] | undefined) ?? []) {
    const error = check(part, value, path);
    if (error) return error;
  }
  if (Array.isArray(s.anyOf) && s.anyOf.every(part => check(part, value, path))) {
    return [path, "matches none of the allowed shapes"];
  }
  if (Array.isArray(s.oneOf)) {
    const matches = s.oneOf.filter(part => !check(part, value, path)).length;
    if (matches !== 1) return [path, matches ? "must match exactly one allowed shape" : "matches none of the allowed shapes"];
  }
  if (typeof value === "string") return checkString(s, value, path);
  if (typeof value === "number") return checkNumber(s, value, path);
  if (Array.isArray(value)) return checkArray(s, value, path);
  if (isObject(value)) return checkObject(s, value, path);
  return undefined;
}

function checkString(s: JsonSchema, value: string, path: string): Failure {
  const length = [...value].length;
  if (typeof s.minLength === "number" && length < s.minLength) return [path, `must be at least ${s.minLength} characters`];
  if (typeof s.maxLength === "number" && length > s.maxLength) return [path, `must be at most ${s.maxLength} characters`];
  if (typeof s.pattern === "string") {
    const compiled = regex(s.pattern);
    if (compiled && !compiled.test(value)) return [path, `must match ${s.pattern}`];
  }
  return undefined;
}

function checkNumber(s: JsonSchema, value: number, path: string): Failure {
  if (typeof s.minimum === "number" && value < s.minimum) return [path, `must be >= ${s.minimum}`];
  if (typeof s.maximum === "number" && value > s.maximum) return [path, `must be <= ${s.maximum}`];
  if (typeof s.exclusiveMinimum === "number" && value <= s.exclusiveMinimum) return [path, `must be > ${s.exclusiveMinimum}`];
  if (typeof s.exclusiveMaximum === "number" && value >= s.exclusiveMaximum) return [path, `must be < ${s.exclusiveMaximum}`];
  return undefined;
}

function checkArray(s: JsonSchema, value: unknown[], path: string): Failure {
  if (typeof s.minItems === "number" && value.length < s.minItems) return [path, `must have at least ${s.minItems} items`];
  if (typeof s.maxItems === "number" && value.length > s.maxItems) return [path, `must have at most ${s.maxItems} items`];
  for (const [index, item] of value.entries()) {
    const error = check(s.items, item, `${path}[${index}]`);
    if (error) return error;
  }
  return undefined;
}

function checkObject(s: JsonSchema, value: Record<string, unknown>, path: string): Failure {
  const properties = (isObject(s.properties) ? s.properties : {}) as Record<string, unknown>;
  for (const name of (s.required as string[] | undefined) ?? []) {
    if (value[name] === undefined) return [`${path}.${name}`, "is required"];
  }
  const extra = s.additionalProperties ?? true;
  for (const [name, item] of Object.entries(value)) {
    if (item === undefined) continue;
    const child = `${path}.${name}`;
    if (Object.hasOwn(properties, name)) {
      const error = check(properties[name], item, child);
      if (error) return error;
    } else if (extra === false) {
      return [child, "is not an accepted argument"];
    } else {
      const error = check(extra, item, child);
      if (error) return error;
    }
    if (s.propertyNames !== undefined) {
      const error = check(s.propertyNames, name, child);
      if (error) return error;
    }
  }
  return undefined;
}
