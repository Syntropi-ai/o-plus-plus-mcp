# O++ clients (0.x)

Python (`client/python`, package `opp_client`) and TypeScript (`client/ts`)
clients for O++. Each tool method is generated from the server's `tools/list`;
nothing per tool is written by hand.

```sh
pip install opp-client   # Python 3.11 or later; no dependencies
npm install opp-client   # Node 20 or later
```

From a checkout: `pip install ./client/python`, or `npm ci && npm run build` in
`client/ts`. The `opp` command line is `pip install opp-cli` (see
[`cli/README.md`](../cli/README.md)).

Arguments are checked against each tool's input schema before the call.
Results are typed from the output schema but returned as the server sent
them, so a newer server can add fields without breaking an older 0.x client.

## Regenerating

- `client/spec/tools-list.json` — the snapshot the generator reads.
- `client/gen/fetch_snapshot.py` — refresh the snapshot from O++'s anonymous
  `tools/list` (`https://agent.syntropi.ai/mcp` unless `--url` names another
  server), or from a saved `tools/list` file (`--from-file`).
- `client/gen/generate.py` — write the generated files; `--check` fails when
  the committed files differ from the generator output (run in CI).

Each generated file's header carries the SHA-256 of the snapshot it was made
from. Regenerate after every server release, then commit the snapshot and the
generated files together:

```sh
python3 client/gen/fetch_snapshot.py
python3 client/gen/generate.py
```

## Transport and sign-in

`Transport` speaks MCP over streamable HTTP. It handles `initialize`, the
session id, sign-in tokens, retries and paging, so generated methods only pass a
tool name and arguments. Server URLs must be https; http is accepted only for
localhost. The Python client's saved sign-ins don't support Windows yet; use
`StaticTokenAuth` there.

```python
from opp_client import AgentCredentialAuth, DeviceCodeAuth, OppTools, Transport

SERVER = "https://agent.syntropi.ai/mcp"

# Anonymous: Community reads need no sign-in.
tools = OppTools(Transport(SERVER))

# A person: prints a URL and a code, then waits for approval in the browser.
auth = DeviceCodeAuth(SERVER)
auth.login()
tools = OppTools(Transport(SERVER, auth=auth))

# An agent's own identity: registers, then a person claims it once with the code from the claim page.
# login_hint is the email of the person whose O++ account claims it; a claim needs it.
agent = AgentCredentialAuth(SERVER, agent_name="example-app")
agent.login(login_hint="you@example.com")
tools = OppTools(Transport(SERVER, auth=agent))
```

TypeScript is the same: `new Transport(url, { auth })`, `new DeviceCodeAuth(url)`,
`new AgentCredentialAuth(url, { agentName })`, `login({ loginHint })`. A sign-in provider with the sign-in
method turned off for that environment answers `auth_method_disabled` (on any sign-in, not only a
claim); only the server's admin can change that. A claim started without a login hint fails with
`login_hint_required` before anything is registered.

- **Credentials:** one 0600 file per server host and name, under `$OPP_CONFIG_DIR` or the user config directory (`~/.config/opp`, `~/Library/Application Support/opp`, or `%APPDATA%\opp` for Node on Windows). Two servers never share a token. The directory must be yours with mode 0700, or the client refuses to read or write it (`credentials_dir_unsafe`) before any network call. Writes go through a private temp file that is never left behind. Agent access tokens are kept only in memory, in Node in `#private` fields that `console.log`, `util.inspect` and `JSON.stringify` don't show. Nothing is printed except the sign-in URL and code.
- **Python and Node have separate files:** Python uses `<name>.json` and Node uses `<name>.node.json`, each with its own sign-in. Signing in with the Python CLI does not sign in a Node program, and the other way round.
- **Refresh:** tokens refresh before they expire, and once on a 401.
  - **Agent identity:** a 401 first exchanges the current identity assertion again. The long-lived identity is rotated only when the assertion is about to expire or the exchange is refused.
  - **Token endpoint unavailable:** a refresh that fails with a network error, a 5xx or a 429 shortly before expiry keeps using the still-unexpired token. After a 401, the error is raised.
  - **Refused refresh token:** you are asked to sign in again. The client records the refused token's SHA-256 (never a copy) in `.<file>.refused`. While it matches the saved token, `status()` and `has_credential()` / `hasCredential()` report signed out, and `token()` fails without contacting the server. A new sign-in replaces the token, so the marker no longer matches.
  - **Renewed credentials that can't be saved** (for example, a full disk), for a sign-in or an agent identity: the call fails with `credentials_not_saved`, naming the file. The process keeps the renewed credentials in memory, uses them, and retries the save on each later call. If the process exits before a save succeeds, sign in or register again.
- **Concurrent use:**
  - **Python:**
    - Refresh, sign-in and sign-out take a kernel file lock (`flock`), so processes sharing a credential change it one at a time. The OS releases the lock if a process dies.
    - Reading a still-valid token takes no lock, so a slow refresh doesn't hold up API calls.
  - **Node:** has no kernel file lock.
    - Within one process, refresh, sign-in and sign-out for a credential run one at a time. Callers share one refresh, and a refresh after a 401 always runs anew.
    - Across processes there is no lock, so **use one Node process per credential name, and give concurrent Node processes distinct names** (`name` / `agentName`).
    - If a refresh (sign-in or agent identity) is refused, the client re-reads the file. It retries once if another process rotated the token meanwhile, and otherwise reports signed out without changing the credential file (only the device sign-in writes the refused marker beside it).
- **Retries:** backoff with jitter, sending identical arguments, so a write keeps its `idempotency_key`. Only these are retried:
  - tool errors the server marks `retryable`;
  - HTTP 429, honouring `Retry-After`;
  - 5xx and network failures, including a response cut off mid-stream, but only for calls marked `idempotent` or carrying a non-empty `idempotency_key`. The generator marks tools whose `readOnlyHint` or `idempotentHint` is set. Any other call that may have run fails with `outcome_unknown` and `retryable` false: check before repeating it. A call that never reached the server stays a retryable error: the token refresh failed, the server answered 401 or 404, or the connection was refused.

  A write without a key is never repeated after an unclear failure. Use `new_idempotency_key()` / `newIdempotencyKey()` for a new write.
- **Paging:** `iter_*` methods and `Transport.paginate` stop when there is no next cursor, `has_more` is false, or the cursor repeats.
- **Errors:** `OppToolError` (the server refused; it has `code`, `message` and `retryable`), `OppAuthError` (sign in again or lacking a grant) and `OppTransportError` (no usable answer; it has `status`). These are all `OppError`s. A generated method that rejects its arguments before sending raises `InputValidationError` instead.
- **Raw access:** `Transport.request(method, params)` returns the JSON-RPC result unchanged, for proxies.
