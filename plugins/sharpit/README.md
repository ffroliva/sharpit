# sharpit plugin

Connects Claude Code or Cursor to a running FastAPI app that has sharpit installed, and gives the agent the sharpit skill.

Install:

```
/plugin marketplace add ffroliva/sharpit        # Claude Code
/plugin install sharpit@sharpit
```

Cursor, Codex and other clients that read the Agent Plugins format use the same directory: `mcp.json` holds the connection
and `skills/` the skill.

The plugin also ships four read-only agents, `sharpit-operator`, `sharpit-performance`, `sharpit-database`, and
`sharpit-security`: `agents/` for Claude Code and `com.github.copilot/agents/` for GitHub Copilot CLI. Each investigates
a running application through one playbook and returns evidence with a ranked plan; they recommend and never edit (they have no file-editing tools, though shell access remains), and
act only on your request. They need the application to have sharpit installed and active; enabling the MCP endpoint
or using the `sharpit` CLI is recommended, and without either they use plain HTTP. See
[sharpit agents](https://ffroliva.github.io/sharpit/ai-agents/#sharpit-agents) and its requirements.

**Before the agent can connect**, the app must be running with sharpit's MCP endpoint on. It is off by default:

```bash
pip install "sharpit[fastapi]"      # and call sharpit.install(app) in your app
SHARPIT_MCP_ENABLED=ON fastapi dev app.py
```

The plugin points at `http://127.0.0.1:8000/sharpit/api/mcp`. If your app listens elsewhere, set `SHARPIT_MCP_URL`
(Claude Code) or edit the URL in your client's MCP settings. The endpoint serves the read tools and five actions (`pentest_scan` and the four of Profile resources), and is
loopback-only; a remote agent needs sharpit's bearer token, which this plugin never stores.

Do not hand-edit `skills/sharpit/`. It is a byte-for-byte copy of the repository's `skills/sharpit/`, and a test fails
when they drift. Edit the original and copy it over:

```bash
cp -R skills/sharpit/. plugins/sharpit/skills/sharpit/
```
