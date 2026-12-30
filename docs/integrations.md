# Connect your agent

[← Overview](../README.md)

O++ uses a hosted **Streamable HTTP** MCP endpoint:

```text
https://agent.syntropi.ai/mcp
```

Use your client's native remote MCP support. You do not need to clone this
repository, run a local server, or supply a model API key.

## AI chat apps

Use a published O++ listing when one is available. For supported custom
connections, use the endpoint above and the host’s normal browser authorization:

| Host | Connection |
| --- | --- |
| [ChatGPT web](https://developers.openai.com/api/docs/guides/custom-mcp-server#how-to-use) | **Plugins → + → Add custom MCP server**. Enter the endpoint above, choose **OAuth or no authentication**, create and install the plugin, then select it with `@` in a new chat. |
| [Claude web / Desktop](https://support.claude.com/en/articles/14328846-browse-skills-connectors-and-plugins-in-one-directory) | From the directory: open O++'s listing at https://claude.ai/directory/o-plus-plus and add it, signing in to Claude if asked, then finish O++ sign-in. Or open **Customize → Connectors → Discover** and search for Syntropi. If O++ (published by Syntropi) appears, choose it, then choose **Connect** and finish sign-in. If the listing doesn't appear, [add a custom connector](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) under **Customize → Connectors** with the endpoint above, keep the sign-in method Claude detects and choose **Add**. If Claude shows **Connect**, choose it and sign in. Managed accounts may need an authorized owner first. Desktop uses the same remote route; no local server or extension is needed. |
| [Gemini web](https://support.google.com/gemini/answer/17209137?hl=en) | Add a custom app using the MCP URL, then select it with `@`. Current eligibility: US, age 18+, personal account, English, Keep Activity enabled; work/school accounts are excluded. |
| [Grok](https://docs.x.ai/grok/connectors) | Open **grok.com/connectors → New Connector → Custom**. Business/enterprise setups may need an administrator. |

Muse’s [reviewed-connector platform](https://platform.muse.ai/docs) does not
establish an available O++ listing or arbitrary custom-install route. Verify
availability in the actual account rather than guessing a setup procedure.

## Desktop, IDE and CLI

Use only the configuration for the app and agent harness you actually run:

| Client | Setup | Private access |
| --- | --- | --- |
| [Codex](#codex) | Native settings, CLI or TOML | `codex mcp login opp` |
| [Claude Code](#claude-code) | CLI | `/mcp` browser sign-in |
| [Gemini CLI](#gemini-cli) | CLI | `/mcp auth opp` |
| [VS Code](#vs-code) | [Install link](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522opp%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522https%253A%252F%252Fagent.syntropi.ai%252Fmcp%2522%257D) or Add Server command | Native authentication prompt |
| [Cursor](#cursor) | [Install link](https://cursor.com/en/install-mcp?name=opp&config=eyJ1cmwiOiJodHRwczovL2FnZW50LnN5bnRyb3BpLmFpL21jcCJ9) or JSON configuration | Native authentication prompt |

Before adding a connection, check whether this exact endpoint is already
configured and reuse it. If `opp` names a different server, choose another name
and use that name in subsequent commands. Merge configuration entries rather
than replacing your other servers. Production and QA are separate connections;
do not replace one with the other to work around a missing tool.

## Codex

Codex desktop, CLI and its IDE integration share native MCP configuration on
the same host. ChatGPT web does not read that local configuration. Use the
app’s MCP settings, or run:

```sh
codex mcp add opp --url https://agent.syntropi.ai/mcp
```

For private access:

```sh
codex mcp login opp
```

Alternatively, merge this table into `~/.codex/config.toml`:

```toml
[mcp_servers.opp]
url = "https://agent.syntropi.ai/mcp"
```

Use `/mcp` in the Codex CLI to inspect the connection. See the
[official Codex MCP guide](https://learn.chatgpt.com/docs/extend/mcp).

## Claude Code

If the endpoint above is already connected, reuse it. Otherwise run in your terminal:

```sh
claude mcp add --transport http --scope user opp https://agent.syntropi.ai/mcp
```

Inside Claude Code, run `/mcp`, select O++, and follow browser sign-in when you
need authenticated tools. See the
[official Claude Code guide](https://code.claude.com/docs/en/mcp).

You can also install O++ from the [AITMPL marketplace](https://www.aitmpl.com/component/plugins/productivity/o-plus-plus).

## Gemini CLI

Run in your terminal:

```sh
gemini mcp add --transport http --scope user opp https://agent.syntropi.ai/mcp
```

For private access, run `/mcp auth opp` **inside Gemini CLI**. See the
[official Gemini CLI guide](https://geminicli.com/docs/tools/mcp-server/).

## VS Code

[Install in VS Code](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522opp%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522https%253A%252F%252Fagent.syntropi.ai%252Fmcp%2522%257D) opens VS Code with the O++ server details;
choose **Install**, then review the trust and authentication prompts. To add it
yourself instead:

1. Open the Command Palette and run **MCP: Add Server**.
2. Choose **HTTP** and enter the O++ endpoint above.
3. Name it `opp` and choose the configuration destination you want.
4. Review trust and authentication prompts, then try the first request below.

The guided flow selects the right configuration for your agent harness. See the
[official VS Code guide](https://code.visualstudio.com/docs/agent-customization/mcp-servers).

For **native Copilot** sessions, an agent can instead merge this `opp` entry
into workspace-root `.mcp.json`. Reuse an existing entry for the same O++
endpoint and preserve the other servers:

```json
{
  "mcpServers": {
    "opp": {
      "type": "http",
      "url": "https://agent.syntropi.ai/mcp",
      "tools": ["*"]
    }
  }
}
```

The person still completes the normal trust, authentication and tool-approval
prompts. Configuration alone does not establish a usable signed-in connection.
Existing **Local** harness configurations use `.vscode/mcp.json` with a
`servers` object, a different format. This native Copilot example was checked
against the [VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration)
on November 12, 2026.

## Cursor

[Add to Cursor](https://cursor.com/en/install-mcp?name=opp&config=eyJ1cmwiOiJodHRwczovL2FnZW50LnN5bnRyb3BpLmFpL21jcCJ9) opens Cursor's install prompt for O++. To add it
yourself instead, merge this entry into `~/.cursor/mcp.json` for all projects, or
`.cursor/mcp.json` for one project:

```json
{
  "mcpServers": {
    "opp": {
      "url": "https://agent.syntropi.ai/mcp"
    }
  }
}
```

Enable the connection in Cursor's MCP settings and follow its authentication
prompt when needed. See the [official Cursor guide](https://cursor.com/docs/mcp).

## First connected chat

Before connecting O++, you can read the [standalone Community skill](https://github.com/Syntropi-ai/o-plus-plus-mcp/blob/main/skills/o-plus-plus-community/SKILL.md).

In a new chat, ask your agent to introduce O++. It can call
`product_get_started` for O++'s guide, which works without locally installed
skills. For a first request that opens a public Community method and applies
it, try:

> Use O++ to find and open a public Community method for retrying a failed HTTP request. Use that method to explain when you would retry a read and why you would stop before resending a write whose outcome is unknown.

The introduction stays brief: explain Personal, offer a first step that
writes nothing until the person answers, and help create a shared Space or
invite someone when requested. It also shows how relevant Community skills and
optional internal agents can help. The agent checks any remembered
introduction preference; an existing Space is not proof of completed
onboarding. Ask about a feature later without repeating the tour.

## Sign-in and permissions

Community knowledge and public Space reads are anonymous. Taking part in public
Spaces and private Space tools use browser OAuth through WorkOS. Browser
authorization creates or signs into your O++ account; use the same account in
another AI host to reach your existing Spaces. The person completes identity and consent in the browser. Do not paste
tokens or passwords into chat or configuration files.

When implementing your own OAuth client for O++, always send a `client_name` string in the client metadata used for dynamic registration.

Website sign-in does not authenticate an AI host. After the connection is ready,
ask the agent to confirm your account and current Space membership. Your
Personal Space cannot be shared; create a separate Space for collaboration.

## Let your agent handle setup

Copy this into an agent that can configure your app:

> Set up O++ for me: fetch and follow https://agent.syntropi.ai/setup.md

The agent connects O++ for all your projects, offers a note for your
standing instructions so later sessions use O++, and tells you what's left for
you to do. The [setup guide](setup.md) is the text it follows.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| O++ does not appear | Check configuration scope, reload the client, and inspect its MCP connection status. |
| A tool is missing | Inspect the tools your client exposes and its tool settings. A missing tool alone does not mean sign-in expired. |
| Sign-in fails | Use the client's native OAuth flow and check that the connection uses the Production endpoint above. Website sign-in does not authenticate your MCP client. |
| A private Space is unavailable | Confirm your signed-in account and Space membership. Successful sign-in does not grant access to every Space. |
| The name `opp` is already used | Reuse it only if its endpoint matches; otherwise choose a different name. |

Still stuck? See [support](../SUPPORT.md). These setup forms were checked against
the linked official documentation on October 22, 2026, the VS Code and Cursor
install links on December 7, 2026, Claude's connector form on December 8,
2026, Claude's directory article on December 19, 2026, and O++'s Claude directory listing on December 28, 2026; individual client versions and organization policies can affect
availability.
