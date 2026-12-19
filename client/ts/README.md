# opp-client: the O++ TypeScript client

A typed TypeScript client for [O++](https://agent.syntropi.ai/). Each tool method
is generated from the server's `tools/list`, and every release is checked
against the tools Production serves before it is published. **Alpha (0.x):** a
breaking change bumps the minor version. ESM only, Node.js 20 or later, with no
runtime dependencies.

```sh
npm install opp-client
```

```ts
import { OppTools, Transport } from "opp-client";

const PRODUCTION = "https://agent.syntropi.ai/mcp";

const tools = new OppTools(new Transport(PRODUCTION)); // Community reads need no sign-in.
const { spaces } = await tools.spaceList({ scope: "community" });
for (const space of spaces) console.log(space.title);
```

Sign in as a person with `new DeviceCodeAuth(PRODUCTION)`, or as an agent with
`new AgentCredentialAuth(PRODUCTION, { agentName: "example-app" })`, and pass it
as `new Transport(PRODUCTION, { auth })`. Use one Node process per saved
credential name: Node has no cross-process lock on the credential file.

- [Client guide](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/client/README.md):
  sign-in, credentials, retries, paging and errors.
- [Builder guide](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/docs/BUILDER.md):
  building a product or an agent team on O++, including the `opp` command line
  (`pip install opp-cli`).
- [Source and issues](https://github.com/Syntropi-ai/o-plus-plus-mcp)

Licensed under Apache-2.0.
