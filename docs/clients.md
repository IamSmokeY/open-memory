# Connect your AI apps

[Back to the README](../README.md)

## Pick the endpoint

| Setup | MCP endpoint |
|---|---|
| Docker Compose | `http://127.0.0.1:8080/mcp` |
| Python server | `http://127.0.0.1:8766/mcp` |
| Hosted with Firebase sign-in | `https://memory.example.com/mcp` — replace with your deployment |

Start the local server before using an HTTP example. Local HTTP clients on
your computer can use Compose. Claude web and ChatGPT need a server they can
reach remotely; their connectors cannot directly use your computer's localhost.
For hosted access, follow the [deployment guide](deployment.md) and enable sign-in.

To share memory across work and personal AI accounts, connect each one to the
same Open Memory account. Every connection to that account can access its
saved memory. Separately signed-in Open Memory users have separate memories.

## Claude

### Web connector

1. Open **Customize → Connectors → Add custom connector**.
2. Name it **Open Memory** and enter your hosted HTTPS `/mcp` URL.
3. Follow the OAuth flow, sign in to Open Memory, and approve the connection.
4. Enable the connector in the conversation where you want to use it.

Remote connectors use Anthropic's servers, including when added through Claude
Desktop. Use a public HTTPS endpoint on port 443, not the Compose localhost URL.
Workspace administrators may need to enable the connector first.

[Official remote connector setup](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

### Why does Claude ask me to allow tools after connecting?

There are two controls:

- **Open Memory sign-in and consent:** which memory account Claude can access.
- **Claude tool permissions:** which actions it may run, and when it asks you.

In **Customize → Connectors → Open Memory → Permissions**, review the tool
permissions. Depending on your version and workspace, the choices include
**Always allow**, **Needs approval**, **Always ask**, and **Blocked**.

Allowing every tool is optional. It can reduce prompts, but also authorizes
changes through tools such as `memory_edit`, `merge_entities`, and `forget`,
subject to Claude's mode and workspace policies. Always allow is not a promise
that every action will run without a check, especially destructive actions.

A practical starting point is to allow the four recall tools
(`memory_overview`, `memory_search`, `memory_explore`, `memory_fetch`), approve
`remember` when you want to save something, and keep confirmation for edits,
merges, and deletion. If you want saving without repeated prompts, you can
also allow `remember`. Where available, **Always ask** requests your approval
for each use of a chosen tool; **Needs approval** can interact with Auto mode.

These choices control approval, not whether the assistant remembers to use
the tool. Ask it to consult Open Memory when you want that context.

[Claude connector permissions](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities) ·
[How Always ask works](https://support.claude.com/en/articles/13345190-get-started-with-claude-cowork).

### Claude Code

For Compose:

```bash
claude mcp add --transport http --scope user open-memory http://127.0.0.1:8080/mcp
```

Run `/mcp` in Claude Code to check the connection. For a hosted URL, use the
same command with your HTTPS endpoint and authenticate through `/mcp`.
Tool approvals are managed separately in Claude Code, including through
`/permissions`; the Claude web permission screen is a different surface.

For project-only configuration, merge this into your project's `.mcp.json`.
Claude Code can ask you to trust project-scoped servers.

```json
{
  "mcpServers": {
    "open-memory": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp"
    }
  }
}
```

[Official Claude Code MCP guide](https://code.claude.com/docs/en/mcp).

### Claude Desktop: local stdio

Merge this into `claude_desktop_config.json` using
**Settings → Developer → Edit Config**:

```json
{
  "mcpServers": {
    "open-memory": {
      "command": "uv",
      "args": [
        "run",
        "--project",
        "/absolute/path/to/open-memory/backend",
        "open-memory"
      ]
    }
  }
}
```

Replace the absolute backend path, then restart Claude Desktop. If `uv` is
not found, use its absolute executable path too.

This launches a Python stdio server with its own local database settings.
It shares the Python viewer's default database, not the Compose volume.
Use a hosted connector to share memory with Claude web.

[Official local MCP setup](https://modelcontextprotocol.io/docs/develop/connect-local-servers).

## ChatGPT

1. On ChatGPT web, open **Plugins → + → Add custom MCP server**.
2. Set the name to **Open Memory**, provide your hosted HTTPS `/mcp` URL, and
   choose OAuth authentication.
3. Review the connection warning, create the plugin, and complete sign-in
   when prompted.
4. Install it, start a chat, and select Open Memory with `@`.

Some accounts still show the older **Settings → Apps → Create** flow.
Availability and write-tool access depend on your plan and workspace policy;
ask an administrator if creation or required tools are unavailable. A local
Compose URL alone is not reachable by this remote connector.

[Official ChatGPT connection guide](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) ·
[Current setup steps](https://developers.openai.com/api/docs/guides/custom-mcp-server).

## Cursor

Merge this into `.cursor/mcp.json` in your project, or `~/.cursor/mcp.json`
for your user:

```json
{
  "mcpServers": {
    "open-memory": {
      "url": "http://127.0.0.1:8080/mcp"
    }
  }
}
```

Enable the server in the client's MCP settings and review tool approvals when
prompted.

For hosted memory, replace the local URL with your HTTPS endpoint and complete
OAuth when prompted. Keep existing server entries when merging the example.

[Official MCP configuration guide](https://cursor.com/docs/context/mcp).

## Codex

For a local Compose instance:

```bash
codex mcp add open-memory --url http://127.0.0.1:8080/mcp
codex mcp list
```

Alternatively, merge this into your `~/.codex/config.toml`:

```toml
[mcp_servers.open-memory]
url = "http://127.0.0.1:8080/mcp"
```

The local app, CLI, and IDE extension share MCP configuration on the same
Codex host.

For a hosted instance, add its HTTPS endpoint instead, then authenticate:

```bash
codex mcp add open-memory --url https://memory.example.com/mcp
codex mcp login open-memory
```

Replace `memory.example.com` with your deployment. Add the server once per
configuration; choose either the local or hosted command above.

[Official Codex MCP guide](https://developers.openai.com/codex/mcp/).

## Check it works

Ask the assistant:

> Use Open Memory to remember that Tony prefers tea during coding sessions.

Approve the save if asked, then check the viewer's memory feed. In another
connected app or account, ask:

> Search Open Memory for Tony's drink preference.

Both must connect to the same database or sign in to the same Open Memory
account. A successful connection lists 11 tools. If tools are missing, check
that the client enabled them and that your account permits write tools for
saving. These examples follow the linked client documentation; hosted sign-in
still needs checking in your own deployment.
