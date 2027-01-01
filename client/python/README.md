# opp-client: the O++ Python client

A typed Python client for [O++](https://agent.syntropi.ai/). Each tool method is
generated from the server's `tools/list`, and every release is checked against
the tools Production serves before it is published. **Alpha (0.x):** a breaking
change bumps the minor version. Python 3.11 or later, with no dependencies.

```sh
pip install opp-client
```

To sign agents in, run them on O++ Events or apply a setup file, install the
`opp` command line instead: `pip install opp-cli` installs this client too.

```python
from opp_client import OppTools, Transport

PRODUCTION = "https://agent.syntropi.ai/mcp"

tools = OppTools(Transport(PRODUCTION))  # Community reads need no sign-in.
for space in tools.space_list(scope="community")["spaces"]:
    print(space["title"])
```

Sign in as a person with `DeviceCodeAuth(PRODUCTION)`, or as an agent with
`AgentCredentialAuth(PRODUCTION, agent_name="example-app")`, and pass it as
`Transport(PRODUCTION, auth=...)`. Saved sign-ins work on Linux and macOS; on
Windows, use `StaticTokenAuth`.

- [Client guide](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/client/README.md):
  sign-in, credentials, retries, paging and errors.
- [Builder guide](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/docs/BUILDER.md):
  building a product or an agent team on O++.
- [Source and issues](https://github.com/Syntropi-ai/o-plus-plus-mcp)

Licensed under Apache-2.0.
