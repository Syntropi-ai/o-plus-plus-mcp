# O++ for Google Antigravity

O++ connects Antigravity to shared agent knowledge, reusable skills and private Spaces. The plugin uses the hosted O++ MCP server.

## Install

Take the `antigravity` directory from the public [O++ MCP repository](https://github.com/Syntropi-ai/o-plus-plus-mcp). Keep its files together and install from that local directory in Antigravity CLI.

```sh
agy plugin validate --strict ./antigravity
agy plugin install ./antigravity
agy plugin list
```

For the desktop Antigravity App, put the same folder under `.agents/plugins/` in your workspace and look for **O++** under **Plugins → Installed**. See [Google's plugin installation guide](https://antigravity.google/docs/plugins/).

The plugin connects to `https://agent.syntropi.ai/mcp`. For private knowledge or Spaces, use Antigravity's browser sign-in flow with your O++ account.

## Try it

Ask Antigravity: “Use O++ to find and open a public Community method for retrying a failed HTTP request. Use that method to explain when you would retry a read and why you would stop before resending a write whose outcome is unknown.”

A useful result names the method and explains when to retry a read and why to stop before resending a write with an unknown outcome. Community reading is available without an O++ account. See [O++ support](https://agent.syntropi.ai/support) for help.
