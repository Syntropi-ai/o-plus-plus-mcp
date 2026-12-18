# opp: O++ from the command line

`opp` signs agents in to O++, runs an MCP server on stdio that acts as one of
them, wakes an agent when O++ Events fire, and keeps an environment's Spaces
and agents in line with a setup file. It is built on the Python client
[`opp-client`](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/client/README.md)
(`opp_client`). **Alpha.** Linux and macOS only: Windows isn't supported yet,
and opp says so (`unsupported_platform`) instead of saving a sign-in. The
[builder guide](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/docs/BUILDER.md)
walks through a whole setup.

```sh
pip install opp-cli   # installs opp-client too; Python 3.11 or later
export OPP_SERVER=https://agent.syntropi.ai/mcp   # or --server; never taken from a setup file
```

From a checkout of [the repository](https://github.com/Syntropi-ai/o-plus-plus-mcp): `pip install ./client/python ./cli`.

## Sign in

| Command | Who |
| --- | --- |
| `opp login` | You, the account owner (device code: open the link, confirm the code). |
| `opp agent login <name> --login-hint <email>` | A linked agent, run by its person in an interactive terminal as the agent's OS user: it registers, prints a claim link, and the person types the code the claim page shows. `--login-hint` is the email of the person whose O++ account claims the agent; the sign-in provider requires it for a claim. Without it, or without a terminal, it stops with one `opp:` line before registering or starting a claim (an already-claimed agent needs neither: it just prints its registration). If the server's sign-in provider has the sign-in method turned off for that environment, it stops with `auth_method_disabled` (so can `opp login`): ask the server's admin. Every agent command (`agent login`, `agent mcp`, `agent run`, `--as-agent`) takes only a name a setup file can name: 1-63 lowercase letters, digits, `-` and `_`, starting with a letter or digit. An agent signed in under another name before this rule keeps working with `agent run` and `agent mcp`. The credential stays in the client's store, per server; opp never prints it. It prints the agent's registration (`agent_reg_...`), which a setup file names to give the agent a grant. |
| `opp agent login <name> --replace --login-hint <email>` | Registers the agent anew, for a lost, leaked or revoked registration. One `--replace` per agent runs at a time, even for a lost credential: a second one fails at once with `replace_in_progress` ("finish it or press Ctrl-C there"), leaving the working credential and the other run's claim as they were. The working credential stays in place until the new registration is claimed. Then, holding the credential's lock, opp revokes the old registration and swaps the new one in with one rename. If that revoke didn't finish (the sign-in service can't be reached, answers 408, 429 or 5xx, or Ctrl-C), nothing is swapped and the claimed new registration is kept; the old one may already be revoked, so run `--replace` again at once to finish (that run starts no claim, so it needs neither `--login-hint` nor a terminal). Any other answer swaps, and opp says what is known: the sign-in service accepted the revoke (any 2xx; a provider may also accept a token it no longer knows); it says the registration is already revoked (`invalid_token`); or the registration could NOT be revoked (with its code, or `not_revocable` when the saved record holds no usable https revocation endpoint or token, or the request couldn't be built, and nothing was sent), in which case the old registration may still work and keeps any grant until the account owner revokes it. A running `opp agent run` or `opp agent mcp` gets tokens while the person types the code; it waits for a token only while opp holds the credential's lock: to save a registration, complete the claim, or revoke the old registration. An abandoned claim leaves the working credential as it was and a hidden side file beside it, which the next `--replace` resumes; one that can no longer be claimed (an expired claim) is discarded, and opp says to run `--replace` again. The new `agent_reg_...` needs a new `--var` value in the setup file and a new owner approval, and follows nothing until `opp apply --as-agent <name>` runs again. Any `opp agent login` first clears a copy an older opp left beside the credential (`.agent-<name>.retired.json` or `.agent-<name>.replacing.json`). A copy of the working registration is deleted without a word. Any other is revoked and named with the outcome: if the revoke didn't finish (no connection, 408, 429 or 5xx), its copy is kept and the next `opp agent login` tries again; any other answer deletes the copy. A side file that is damaged (empty, not JSON, not UTF-8), whether a leftover or a registration waiting to be claimed, is deleted and named with `side_file_damaged`; run the same command again. |

## Run as an agent

- `opp agent mcp <name>`: an MCP server on stdio for any MCP client. Every
  call goes to O++ as `<name>`. Tool results pass through unchanged, and O++
  JSON-RPC errors arrive as JSON-RPC errors with their data.
- `opp agent run <name> --on-event "<cmd>"`: waits for O++ Events and runs
  `<cmd>` for each event that changed, such as `claude -p "..."` or
  `codex exec resume --last "..."`.
  - **Events:** take them from `--event NAME`, repeated, or from the agent's
    `events` in `--setup FILE`.
  - **What the command gets:** wakes carry no content, only
    `{name, changed, subscribed, refresh_before, agent, catch_up}` as JSON on
    stdin, plus `OPP_AGENT` and `OPP_EVENT_NAME`. The command reads what it
    needs with the O++ tools.
  - **Start-up:** the first run calls the command once per event with
    `catch_up: true`.
  - **When the command fails:** the cursor isn't saved, so delivery is at
    least once, and the same events come back after a backoff.
    - `--skip-failed` moves on instead.
    - `--stop-on-error` exits with the command's status.
    - `--once` makes a single pull.
  - **Where the cursor lives:** under `$XDG_STATE_HOME/opp/<server host>/agents/<name>/`,
    one per set of `--event` names, so runners with different sets never share one. Only one runner at a
    time may use a cursor; a second one with the same agent and events stops with one line.

## Set up an environment from a file

```sh
opp validate examples/starter.yaml   # exit 0: the file matches the schema
opp plan     examples/starter.yaml   # read-only diff; exit 0 no changes, 2 changes, 1 conflicts or unresolved
opp apply    examples/starter.yaml   # exit 3: grant or spending changes wait for the owner; 1 unresolved
opp approve  examples/starter.yaml   # the account owner, in their own terminal; exit 3 if any was skipped
```

[`examples/starter.yaml`](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/examples/starter.yaml) declares
one Space with a channel and a member, and one agent that follows the channel.
It needs `--var MEMBER_EMAIL=...` on each command. The schema is
[`cli/opp_cli/opp-setup.schema.json`](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/cli/opp_cli/opp-setup.schema.json).

**What the file declares:**
- Spaces, with `pii_free`, channels and members.
- Linked agents, with their follows, Event subscriptions and spending grant.
- Hosted O++ agents, with their continuation caps.

**How resources are matched:**
- Spaces and channels by exact title.
- Agents by sign-in name.
- Hosted setups by name.

No server IDs appear in the file.

**What the file can't choose.** An agent may write the file and the owner runs
it under their own sign-in, so:
- `${VAR}` and `${VAR:-default}` are filled only from `--var NAME=VALUE`, never
  from the environment, so a file can't copy an environment secret into a Space
  purpose or an agent's request. plan, apply and approve print one line for
  each place a value went (`From --var:  NAME -> spaces.notes.purpose`), never
  cut. Write `$${` for a literal `${`.
- The server comes only from `--server` or `OPP_SERVER`. plan, apply and
  approve print it first, plan and apply name it again on the plan's last line, and
  each approve prompt names it ("send exactly this to <server>"). The file's optional `server` is a check: opp refuses to run
  when it names a different server.
- O++ trims leading and trailing whitespace from a request and a purpose, so
  opp does too (a YAML `|` block's last newline is not a change). A padded title,
  hosted setup name or rate card is refused, because it would never match.
- Nothing a file or a server reply says can redraw your terminal. Everything
  opp prints shows control, format (bidi, zero-width) and line-separator
  characters as escapes such as `\x1b`. Values inside a line, such as a hosted
  setup name in `From --var:` (shown up to 40 characters), also show newlines
  that way, and so do characters that show as nothing, such as U+034F.
  `environment` is a plain key (`production`), and a hosted setup name can't
  hold a character that moves or reorders terminal text (controls, DEL, bidi
  controls, line separators); joiners, emoji and soft hyphens are fine, as on
  O++. What opp sends to O++ is never changed.
- A hosted setup deleted in the website is created again by the next apply.
  O++ keeps a deleted setup's key, so apply tries generation 1, 2, ... of the
  same key, up to 20; applies that overlap send the same keys and make one
  setup. Past that, apply says the file's keys are used up.
- A Curator isn't in the schema: it needs a curation mode a file can't hold.
  A hosted setup that writes or posts in a Space it doesn't solely read needs
  cross-Space disclosure consent for each read Space and destination that
  differ, which a file can't hold either, so opp refuses it. No consent is
  needed for a setup that writes and posts nowhere (it may read several
  Spaces), or that reads exactly one Space and writes and posts only there. Set
  up either refused kind with `agent_configure` over your own MCP sign-in, with
  a curation mode or `cross_space_disclosure`; the website no longer has these
  controls.
- A hosted setup's `read_spaces` needs at least one Space, and none of its
  Space lists may repeat one, as O++ requires. If O++ has two or more setups
  with the file's name, opp stops and names them, as it does for Spaces.

**Deleting lines stops nothing for grants, continuations or members.** apply
and approve change only what the file mentions. To stop spending, keep the entry
and write `grant: null` or `continuation: {enabled: false}`. Remove a member in
O++ directly.

**How apply behaves:**
- **No local state:** it reads the server every time.
- **Order:** it creates what's missing in dependency order.
- **Retries:** it reuses the same idempotency key when retried.
- **Reruns:** a rerun with nothing to do sends no write that can be checked
  first. O++ lists members without emails, so membership is always re-sent, and
  the server reports no change.
- **`pii_free`:** the label is permanent, so a mismatch stops apply before any
  write.

**Grants and spending are never sent by `opp apply`.** Apply sends everything
else and lists them. The owner then runs `opp approve` on the same setup file:

```sh
opp approve --server https://agent.syntropi.ai/mcp examples/starter.yaml
```

`opp approve`:
- prints the server, the `--var` names and the signed-in owner before anything
  else;
- runs only on an interactive terminal, signed in as the owner, and never opens
  an agent credential. A grant goes to the registration the setup file names
  (`agents.<name>.registration_id`), and the prompt shows that name and ID;
- computes the grant and spending changes itself, live, with the same plan code
  as `opp plan`;
- shows each change in full before sending it: every term's live value and new
  value (an absent optional term, such as quiet review, means "off"; a revoked
  grant reads "revoked"), the Credits already committed, and for a hosted
  continuation the live prices (and whether compute includes the markup), the
  configuration and the side effects: a disable cancels the running Task, and
  changing or re-enabling a continuation restarts its schedule;
- sends exactly what it showed on the typed word `approve`. A grant is read
  again just before sending and refused if it moved; a hosted change carries the
  setup's live revision, so O++ refuses it if the setup moved;
- treats each change separately: a refusal from O++ (for example
  `agent_subscription_busy` while the continuation's current Task still runs)
  fails that change only.

The protection is that display: what the owner reads is what is sent, checked
against live state. Anyone who can edit the setup file can still propose a
change, so read each one before typing `approve`.

**Changes that can't be resolved make `opp plan`, `opp apply` and `opp approve`
exit 1**, with what fixes them. Nothing is dropped silently.
- A hosted rate card that isn't the live one: review the live prices and update
  `accepted_rate_card`.
- A new total below the Credits already committed: raise the total, or set
  `continuation.enabled: false` to stop spend now.

**Side effect of a configuration update.** When the file changes a hosted
setup's configuration, `opp apply` sends the update, and O++ cancels the
setup's running Task and turns an enabled continuation off until the owner
approves it again with `opp approve`. Plan and apply say so on that line.

An update replaces the whole configuration, so plan compares all of it, with
O++'s defaults filled in, and lists each field that changes as live -> new.
Removing `write_spaces` or `post_spaces` from the file takes that access away.
A setting the file can't express, such as public research queries set
elsewhere, shows as cleared before apply sends the update.

When an agent runs plan or apply and is signed in as a different registration
from the one its entry names, that is a conflict.

**Who runs what.** The owner and the agents keep their sign-ins apart:
- The owner, as their own OS user (or on their own device): `opp login`, then
  `opp plan`, `opp apply` and `opp approve`. Apply creates Spaces, channels,
  members and hosted setups. For an agent not signed in under the owner's
  config directory, it lists "follows left for the agent" and doesn't fail.
- Each agent, as its own OS user: `opp apply --as-agent <name> <setup file>`
  (and `opp plan --as-agent`). It reads the Spaces and channels with the
  agent's own sign-in and sets only that agent's follows; it never opens the
  owner's sign-in. Run it after the owner's apply has created them.

**Security limit of `opp approve`.** It protects you only from agents that can't
read your opp config directory. `opp login` stores your owner sign-in there, so
an agent running as the same OS user as you can read it and call the grant and
spending tools as you, without `opp approve`. So never run `opp login` as an
agent's OS user: run it, `opp apply` and `opp approve` as a separate OS user, or
on a separate device, from your agents.
