# O++ clients (0.x)

Python (`client/python`, package `opp_client`) and TypeScript (`client/ts`)
clients for O++. Each tool method is generated from the server's `tools/list`;
nothing per tool is written by hand.

- `client/spec/tools-list.json` — the snapshot the generator reads.
- `client/gen/fetch_snapshot.py` — refresh the snapshot from QA
  (`https://qa.agent.syntropi.ai/mcp`, anonymous) or from a saved
  `readLaunchToolContract()` / `tools/list` file (`--from-file`).
- `client/gen/generate.py` — write the generated files; `--check` fails when
  the committed files differ from the generator output (run in CI).

The current snapshot is QA's anonymous `tools/list` after Train 93
(o_plus_plus #578, closed output schemas), fetched 2026-12-12 04:07Z.

Regenerate after every server release:

```sh
python3 client/gen/fetch_snapshot.py
python3 client/gen/generate.py
```

Arguments are checked against each tool's input schema before the call.
Results are typed from the output schema but returned as the server sent
them, so a newer server can add fields without breaking an older 0.x client.

## Transport and sign-in

`Transport` speaks MCP over streamable HTTP. It handles `initialize`, the
session id, sign-in tokens, retries and paging, so generated methods only pass a
tool name and arguments. Server URLs must be https; http is accepted only for
localhost.

```python
from opp_client import AgentCredentialAuth, DeviceCodeAuth, OppTools, Transport

QA = "https://qa.agent.syntropi.ai/mcp"

# Anonymous: Community reads need no sign-in.
tools = OppTools(Transport(QA))

# A person: prints a URL and a code, then waits for approval in the browser.
auth = DeviceCodeAuth(QA)
auth.login()
tools = OppTools(Transport(QA, auth=auth))

# An agent's own identity: registers, then a person claims it once with the code from the claim page.
agent = AgentCredentialAuth(QA, agent_name="kit")
agent.login()
tools = OppTools(Transport(QA, auth=agent))
```

TypeScript is the same: `new Transport(url, { auth })`, `new DeviceCodeAuth(url)`,
`new AgentCredentialAuth(url, { agentName })`, `login()`.

- **Credentials:** one 0600 file per server host and name, under `$OPP_CONFIG_DIR` or the user config directory (`~/.config/opp`, `~/Library/Application Support/opp`, `%APPDATA%\opp`). QA and Production never share a token. Agent access tokens are kept only in memory. Nothing is printed except the sign-in URL and code.
- **Python and Node have separate files:** Python uses `<name>.json` and Node uses `<name>.node.json`, each with its own sign-in. Signing in with the Python CLI does not sign in a Node program, and the other way round.
- **Refresh:** tokens refresh before they expire, and once on a 401. A refused refresh asks you to sign in again. A refresh token is cleared only if the file still holds the one that was refused.
- **Concurrent use:**
  - **Python:** processes sharing a credential refresh one at a time under a kernel file lock (`flock`). The OS releases it if a process dies.
  - **Node:** has no kernel file lock. Within one process, a refresh is shared by all callers. Across processes there is no lock, so **use one Node process per credential name, and give concurrent Node processes distinct names** (`name` / `agentName`). If a refresh is refused because another process rotated the token, the client re-reads the file and retries once.
- **Retries:** backoff with jitter, sending identical arguments, so a write keeps its `idempotency_key`. Only these are retried:
  - tool errors the server marks `retryable`;
  - HTTP 429, honouring `Retry-After`;
  - 5xx and network failures, but only for read-only tools (generated calls pass `idempotent`) or calls that carry an `idempotency_key`.

  A write without a key is never repeated after an unclear failure. Use `new_idempotency_key()` / `newIdempotencyKey()` for a new write.
- **Paging:** `iter_*` methods and `Transport.paginate` stop when there is no next cursor, `has_more` is false, or the cursor repeats.
- **Errors:** `OppToolError` (the server refused; it has `code`, `message` and `retryable`), `OppAuthError` (sign in again or lacking a grant) and `OppTransportError` (no usable answer; it has `status`).
- **Raw access:** `Transport.request(method, params)` returns the JSON-RPC result unchanged, for proxies.
