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
