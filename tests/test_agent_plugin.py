"""The agent plugin payload: ``plugins/sharpit``, advertised through a Claude Code, Cursor and Codex marketplace.

BootUI ships the same way: Agent Plugins 1.0.0 manifests (``plugin.json`` + ``mcp.json``) for Cursor and compatible
clients, a Claude Code manifest under ``.claude-plugin/``, and a byte-identical copy of the user-facing skill.

# ported: ClaudeCodePluginPayloadTests.shippedSkillMatchesTheCanonicalSkill
# ported: ClaudeCodePluginPayloadTests.pluginShipsOnlyTheUserFacingSkill
# ported: AgentPluginPayloadTests (manifest shape)

The plugin also ships the sharpit agents twice, once per client format: Claude Code discovers ``agents/*.md`` and
GitHub Copilot CLI discovers ``com.github.copilot/agents/*.agent.md``. Both are thin wrappers over the skill's
``references/agent-core.md``; the agent tests keep the two formats identical in substance and every agent read-only.
The rules that make an agent read-only are prose, so the tests below pin each one.
"""

import json
import re
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

import sharpit
from sharpit.cli.commands import _build_root_parser
from sharpit.cli.manifest import Manifest
from sharpit.engine.mcp import INSTRUCTIONS
from sharpit.engine.tools import TOOLS

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "sharpit"
CLAUDE_MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
CURSOR_MARKETPLACE = ROOT / ".cursor-plugin" / "marketplace.json"
CODEX_MARKETPLACE = ROOT / ".agents" / "plugins" / "marketplace.json"
AGENT_PLUGIN = PLUGIN / "plugin.json"
CLAUDE_PLUGIN = PLUGIN / ".claude-plugin" / "plugin.json"
MCP_JSON = PLUGIN / "mcp.json"
CANONICAL_SKILL = ROOT / "skills" / "sharpit"
SHIPPED_SKILL = PLUGIN / "skills" / "sharpit"
CANONICAL_REFERENCES = CANONICAL_SKILL / "references"
SHIPPED_REFERENCES = SHIPPED_SKILL / "references"
LOOPBACK = {"127.0.0.1", "localhost"}


def load(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"missing {path.relative_to(ROOT)}"
    return json.loads(path.read_text(encoding="utf-8"))


def files_under(directory: Path) -> dict[str, bytes]:
    assert directory.is_dir(), f"missing {directory.relative_to(ROOT)}"
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("marketplace", [CLAUDE_MARKETPLACE, CURSOR_MARKETPLACE], ids=["claude", "cursor"])
def test_marketplace_advertises_the_plugin_directory(marketplace: Path) -> None:
    data = load(marketplace)
    entry = data["plugins"][0]
    assert data["name"] == "sharpit"
    assert entry["name"] == "sharpit"
    assert entry["source"] == "./plugins/sharpit"
    assert (ROOT / entry["source"]).is_dir()
    assert entry["category"] == "Developer Tools"


@pytest.mark.parametrize("manifest", [AGENT_PLUGIN, CLAUDE_PLUGIN], ids=["agent-plugins", "claude"])
def test_plugin_manifest_names_the_project(manifest: Path) -> None:
    data = load(manifest)
    assert data["name"] == "sharpit"
    assert data["license"] == "Apache-2.0"
    assert data["repository"] == "https://github.com/ffroliva/sharpit"
    assert data["description"]


@pytest.mark.parametrize("manifest", [AGENT_PLUGIN, CLAUDE_PLUGIN], ids=["agent-plugins", "claude"])
def test_manifest_version_matches_the_package(manifest: Path) -> None:
    # The Agent Plugins schema requires a version; src/sharpit/__init__.py stays the source (AGENTS.md).
    assert load(manifest)["version"] == sharpit.__version__


@pytest.mark.parametrize("path", [CLAUDE_MARKETPLACE, CURSOR_MARKETPLACE, CODEX_MARKETPLACE])
def test_no_other_file_carries_a_version(path: Path) -> None:
    data = load(path)
    assert "version" not in data
    assert all("version" not in entry for entry in data.get("plugins", []))


def test_codex_marketplace_advertises_the_plugin_directory() -> None:
    data = load(CODEX_MARKETPLACE)
    entry = data["plugins"][0]
    assert entry["name"] == "sharpit"
    assert entry["source"] == {"source": "local", "path": "./plugins/sharpit"}
    assert (ROOT / entry["source"]["path"]).is_dir()
    assert entry["category"] == "Developer Tools"


def test_agent_plugins_mcp_points_at_the_local_endpoint() -> None:
    server = load(MCP_JSON)["mcpServers"]["sharpit"]
    url = urlsplit(str(server["url"]))
    assert server["type"] == "streamable-http"
    assert url.hostname in LOOPBACK
    assert url.path == "/sharpit/api/mcp"


def test_claude_mcp_defaults_to_the_local_endpoint_and_allows_an_override() -> None:
    server = load(CLAUDE_PLUGIN)["mcpServers"]["sharpit"]
    assert server["type"] == "http"
    assert server["url"].startswith("${SHARPIT_MCP_URL:-http://127.0.0.1:")
    assert server["url"].endswith("/sharpit/api/mcp}")


@pytest.mark.parametrize("path", [MCP_JSON, CLAUDE_PLUGIN])
def test_mcp_config_holds_no_credentials(path: Path) -> None:
    assert path.is_file(), f"missing {path.relative_to(ROOT)}"
    text = path.read_text(encoding="utf-8").lower()
    for word in ("authorization", "bearer", "token", "headers", "secret"):
        assert word not in text


def test_shipped_skill_matches_the_canonical_skill() -> None:
    assert files_under(SHIPPED_SKILL) == files_under(CANONICAL_SKILL)


def test_shipped_references_tree_matches_the_canonical_references() -> None:
    assert CANONICAL_REFERENCES.is_dir(), "missing skills/sharpit/references"
    assert SHIPPED_REFERENCES.is_dir(), "missing plugins/sharpit/skills/sharpit/references"
    assert files_under(SHIPPED_REFERENCES) == files_under(CANONICAL_REFERENCES)


def test_plugin_ships_only_the_user_facing_skill() -> None:
    assert (PLUGIN / "skills").is_dir(), "missing plugins/sharpit/skills"
    skills = {p.name for p in (PLUGIN / "skills").iterdir()}
    assert skills == {"sharpit"}


def test_plugin_directory_is_not_in_the_wheel() -> None:
    wheel = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["hatch"]["build"]["targets"][
        "wheel"
    ]
    assert wheel["packages"] == ["src/sharpit"]
    assert all(pattern.startswith("src/sharpit") for pattern in wheel["include"])


CLAUDE_AGENTS = PLUGIN / "agents"
COPILOT_AGENTS = PLUGIN / "com.github.copilot" / "agents"
SKILL_REFERENCE = re.compile(r"`(references/[A-Za-z0-9/_.-]+\.md)`")


def agent_names(directory: Path, suffix: str) -> list[str]:
    assert directory.is_dir(), f"missing {directory.relative_to(ROOT)}"
    return sorted(p.name.removesuffix(suffix) for p in directory.iterdir() if p.name.endswith(suffix))


def split_agent(path: Path) -> tuple[str, dict[str, str], str]:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert text.startswith("---\n"), f"{path.name} must open with frontmatter"
    end = text.find("\n---\n", 4)
    assert end > 0, f"{path.name} must close its frontmatter"
    frontmatter = text[4:end]
    keys = dict(line.split(": ", 1) for line in frontmatter.splitlines() if ": " in line)
    return frontmatter, keys, text[end + 5 :].strip()


# ported: PluginAgentPayloadTests.claudeCodeAndCopilotShipTheSameAgents
def test_claude_code_and_copilot_ship_the_same_agents() -> None:
    claude = agent_names(CLAUDE_AGENTS, ".md")
    assert claude, "the plugin ships no agents"
    assert agent_names(COPILOT_AGENTS, ".agent.md") == claude


# ported: PluginAgentPayloadTests.claudeCodeAgentsCannotEditButKeepTheBootUiMcpTools
@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_claude_code_agents_cannot_edit_or_browse_but_keep_the_mcp_tools(name: str) -> None:
    frontmatter, keys, _ = split_agent(CLAUDE_AGENTS / f"{name}.md")
    assert keys["name"] == name
    denied = {tool.strip() for tool in keys["disallowedTools"].split(",")}
    # The agents read untrusted runtime evidence, so the built-in web tools are a way out for it.
    assert {"Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"} <= denied
    # A tools allowlist, in any YAML style, would drop the plugin's MCP tools.
    assert not re.search(r"^tools:", frontmatter, re.MULTILINE)


# ported: PluginAgentPayloadTests.claudeCodeAgentsCannotEditButKeepTheBootUiMcpTools
@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_claude_code_agents_stop_at_the_turn_limit(name: str) -> None:
    _, keys, _ = split_agent(CLAUDE_AGENTS / f"{name}.md")
    assert keys.get("maxTurns") == "40"


# derived: a new frontmatter key (permissionMode, hooks, mcpServers) can widen what an agent may do
@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_claude_code_agents_declare_only_the_reviewed_frontmatter(name: str) -> None:
    frontmatter, _, _ = split_agent(CLAUDE_AGENTS / f"{name}.md")
    declared = set(re.findall(r"^([A-Za-z]+):", frontmatter, re.MULTILINE))
    assert declared == {"name", "description", "disallowedTools", "maxTurns", "color"}


# ported: PluginAgentPayloadTests.copilotAgentsMirrorClaudeCodeAndAllowNoEditTools
@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_copilot_agents_mirror_claude_code_and_allow_no_edit_tools(name: str) -> None:
    _, claude_keys, claude_body = split_agent(CLAUDE_AGENTS / f"{name}.md")
    _, copilot_keys, copilot_body = split_agent(COPILOT_AGENTS / f"{name}.agent.md")
    assert copilot_keys["name"] == name
    assert copilot_keys["description"] == claude_keys["description"]
    assert copilot_body == claude_body
    assert json.loads(copilot_keys["tools"]) == ["read", "search", "execute", "skill", "sharpit/*"]


@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_every_agent_follows_the_shared_core_and_references_existing_skill_files(name: str) -> None:
    _, _, body = split_agent(CLAUDE_AGENTS / f"{name}.md")
    references = SKILL_REFERENCE.findall(body)
    assert "references/agent-core.md" in references
    assert any(reference.startswith("references/playbooks/") for reference in references)
    for reference in references:
        assert (CANONICAL_SKILL / reference).is_file(), f"{name} points at {reference}, which the skill must ship"


# ported: PluginAgentPayloadTests.everyAgentFollowsTheSharedCoreAndReferencesExistingSkillFiles
def test_the_security_agent_follows_the_security_playbook() -> None:
    _, _, body = split_agent(CLAUDE_AGENTS / "sharpit-security.md")
    assert "references/playbooks/security-review.md" in SKILL_REFERENCE.findall(body)


# ported: PluginAgentPayloadTests.agentInstructionsNameOnlyRealCatalogTools
def test_agent_instructions_name_only_real_catalog_tools() -> None:
    files = [CANONICAL_REFERENCES / "agent-core.md", *CLAUDE_AGENTS.glob("*.md")]
    cited = {
        name for path in files for name in re.findall(r"`([a-z]+(?:_[a-z0-9]+)+)`", path.read_text(encoding="utf-8"))
    }
    assert cited <= {tool.name for tool in TOOLS}


def prose(relative: str) -> str:
    """A skill file as one line: Markdown wraps anywhere."""
    return " ".join((CANONICAL_SKILL / relative).read_text(encoding="utf-8").split())


# derived: PluginAgentPayloadTests (agents recommend, never apply)
def test_agents_recommend_and_never_edit() -> None:
    assert "It never edits code, configuration" in prose("references/agent-core.md")


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_write_no_files() -> None:
    core = prose("references/agent-core.md")
    assert "It writes no files, including baselines" in core
    assert "no redirection to a file" in core
    assert "the report names its path" in core


# derived: agent-core.md precedence over the playbooks, BootUI 9beed8ce0
def test_agent_rules_override_the_editing_steps_of_the_playbooks() -> None:
    core = prose("references/agent-core.md")
    assert "These rules take precedence over any playbook or skill step" in core
    assert "including a playbook's **Fix within scope** mode and its measurement runs" in core
    assert "[`agent-core.md`](../agent-core.md)" in prose("references/playbooks/README.md")


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_send_only_local_reads_to_the_application() -> None:
    core = prose("references/agent-core.md")
    assert "read-only GET requests to the application's own endpoints on localhost" in core
    assert "requests that change data wait for approval" in core


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_run_scans_only_within_the_delegated_scope() -> None:
    core = prose("references/agent-core.md")
    assert "runs no tool the catalog marks as an action" in core
    assert "runs the scans and captures its playbook names" in core
    assert "only when the delegation also permits outbound lookups" in core


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_leave_state_changes_to_approval_even_under_a_grant() -> None:
    assert (
        "Clears, pauses, resumes, low-footprint mode, sensor switches, and SQLAlchemy statistics change what the "
        "application records for everyone using it: list them under Approval even then."
    ) in prose("references/agent-core.md")


# derived: agent-core.md safety rules, BootUI 9beed8ce0
@pytest.mark.parametrize(
    "rule",
    [
        "Never set `SHARPIT_EXPOSE_VALUES=FULL`, `SHARPIT_MASK_SECRETS=false`, or `SHARPIT_ALLOW_NON_LOCALHOST=true`",
        "never widen `SHARPIT_TRUSTED_PROXIES` or `SHARPIT_ALLOWED_HOSTS` to make a call work",
        "never lift `SHARPIT_READ_ONLY` or a panel's read-only setting",
        "`mysql_read`, `oracle_read` and `postgresql_read` query the database server: run them only when the "
        "delegation names them",
        "Never start, stop, or restart an application",
        "propose it and stop. Never arm sensors in a production process",
    ],
    ids=["expose-values", "widen-hosts", "read-only", "database-reads", "no-restart", "instrumentation"],
)
def test_the_agent_safety_rules_are_stated(rule: str) -> None:
    assert rule in prose("references/agent-core.md")


# derived: Tool.on_mcp in engine/tools.py, the actions the MCP endpoint lists and serves
def test_agent_rules_name_every_action_tool_mcp_serves() -> None:
    core = prose("references/agent-core.md")
    listed = re.search(r"The action tools MCP also serves are: ([^.]*)\.", core)
    assert listed, "agent-core.md does not list the action tools MCP serves"
    assert set(re.findall(r"`(\w+)`", listed[1])) == {t.name for t in TOOLS if t.action and t.on_mcp}
    assert "Being listed over MCP is not approval" in core


MCP_DENIALS = re.compile(
    r"no action tool|MCP never offers|MCP offers none|MCP exposes no action|MCP cannot run actions"
    r"|serves? read tools only|not served over MCP|read-only (?:local )?MCP"
    r"|endpoint is read-only|\*\*read-only\*\* tools",
    re.IGNORECASE,
)


# derived: Tool.on_mcp is true for an action, so no guide may say MCP serves none
def test_no_guide_says_mcp_serves_no_action() -> None:
    guides = [
        *CANONICAL_SKILL.rglob("*.md"),
        *(ROOT / "website" / "docs").rglob("*.md"),
        PLUGIN / "README.md",
        PLUGIN / "plugin.json",
        PLUGIN / ".claude-plugin" / "plugin.json",
        ROOT / "docs" / "screenshots.md",
        ROOT / "docs" / "reference" / "matrix-updates" / "agent-specialists.tsv",
    ]
    claims = [
        f"{path.relative_to(ROOT).as_posix()}: {claim[0]}"
        for path in guides
        for claim in MCP_DENIALS.finditer(" ".join(path.read_text(encoding="utf-8").split()))
    ]
    assert claims == []


# derived: the playbooks of BootUI 9beed8ce0
@pytest.mark.parametrize(
    ("playbook", "rule"),
    [
        ("slow-endpoint", "do not treat downstream time as an application CPU hotspot"),
        ("slow-endpoint", "sharpit records no outbound calls"),
        ("slow-endpoint", "suppress slow requests"),
        ("verify-my-changes", "| `get_side_effects` | `sharpit side-effects --json` |"),
        ("verify-my-changes", "cannot establish that a file or process access disappeared"),
        ("errors-and-hidden-failures", "write real data"),
        ("errors-and-hidden-failures", "retry/fallback behavior"),
        ("errors-and-hidden-failures", "transaction boundaries"),
        ("errors-and-hidden-failures", "cancellation"),
        ("errors-and-hidden-failures", "`sys.monitoring`"),
        ("errors-and-hidden-failures", "disabling an observation"),
        ("python-performance-and-memory", "| High CPU |"),
        ("python-performance-and-memory", "Do not install a profiler silently"),
        ("python-performance-and-memory", "Never attach, upload, commit, or automatically forward them"),
        ("python-performance-and-memory", "Stop only the profiler run this investigation started"),
    ],
)
def test_the_playbooks_keep_the_rules_of_bootui(playbook: str, rule: str) -> None:
    assert rule in prose(f"references/playbooks/{playbook}.md")


# derived: exceptions-caught-in-code is not judged, and the escalation table of BootUI is not shipped as BootUI's
@pytest.mark.parametrize(
    ("playbook", "claim"),
    [
        ("errors-and-hidden-failures", "swallowed-exception warnings"),
        ("python-performance-and-memory", "BootUI\u2019s escalation table"),
        ("verify-my-changes", "side-effect diagnostics to track"),
    ],
)
def test_the_playbooks_claim_only_what_sharpit_has(playbook: str, claim: str) -> None:
    assert claim not in prose(f"references/playbooks/{playbook}.md")


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_confirm_which_application_mcp_answers_for() -> None:
    core = prose("references/agent-core.md")
    assert "confirm with `get_overview` first that MCP answers for the selected application and URL" in core


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_agents_declare_the_default_budget() -> None:
    assert "by default 30 diagnostic calls" in prose("references/agent-core.md")


# derived: agent-core.md report format, BootUI 9beed8ce0
def test_the_agent_report_lists_what_awaits_approval() -> None:
    assert "**Approval:**" in prose("references/agent-core.md")


# derived: startup-performance.md measurement protocol, BootUI 9beed8ce0
def test_agents_do_not_restart_the_application_to_measure_start_up() -> None:
    playbook = prose("references/playbooks/startup-performance.md")
    assert "A sharpit agent does not run this protocol, because it restarts the application" in playbook
    assert "a sharpit agent never applies one" in playbook
    assert "A sharpit agent runs neither" in playbook


# ported: PluginAgentPayloadTests.theSkillRoutesInvestigationsToEveryAgent
@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_the_skill_routes_investigations_to_every_agent(name: str) -> None:
    assert f"`{name}`" in prose("SKILL.md")


# ported: PluginAgentPayloadTests.agentsRunScansOnlyWithinTheScopeTheUserDelegated
def test_the_skill_passes_the_delegated_scope_to_the_agent() -> None:
    assert "the scope the user delegated" in prose("SKILL.md")


# ported: PluginAgentPayloadTests.aDisabledMcpServerFallsBackToTheCliInsteadOfStopping
def test_a_disabled_mcp_server_falls_back_to_the_cli() -> None:
    assert "continue with the `sharpit` CLI" in prose("SKILL.md")


# derived: the security-sinks sensor, CHANGELOG 0.11.0 and SECURITY.md
def test_the_security_playbook_states_what_the_sinks_sensor_checks() -> None:
    playbook = prose("references/playbooks/security-review.md")
    assert "does not check SQL statements or outbound URLs" not in playbook
    assert "SQL statement text only while SQL Trace captures it" in playbook


# derived: SHARPIT_AGENT_SENSORS arms the processes, files and security-sinks sensors
@pytest.mark.parametrize("relative", ["references/playbooks/README.md", "references/mcp-connection.md"])
def test_no_guide_denies_that_sharpit_has_sensors(relative: str) -> None:
    assert "sensors are shipped" not in prose(relative)


# derived: database-efficiency.md capture limit, BootUI 9beed8ce0
def test_the_database_playbook_names_the_sql_it_does_not_capture() -> None:
    assert "Look for both in the source and name them under Coverage" in prose(
        "references/playbooks/database-efficiency.md"
    )


def test_skill_banner_names_the_current_version() -> None:
    first_lines = (CANONICAL_SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()[:14]
    assert f"> **{sharpit.__version__}.**" in " ".join(first_lines)


# ported: McpGuidanceTests.sendsInvestigationsToTheSkillAndAgents
def test_the_mcp_instructions_name_the_skill_and_every_agent() -> None:
    assert "load the sharpit skill" in INSTRUCTIONS
    named = set(re.findall(r"sharpit-[a-z]+", INSTRUCTIONS))
    assert named == set(agent_names(CLAUDE_AGENTS, ".md"))


# ported: BootUiCliTests.rootHelpListsEveryCommandWithItsArgumentsAndOneExample
def test_the_cli_help_names_the_operator_agent() -> None:
    root, _ = _build_root_parser(manifest=Manifest.bundled())
    help_text = " ".join(root.format_help().split())
    assert "ask the sharpit-operator agent to read this application" in help_text
    assert "sharpit-operator" in agent_names(CLAUDE_AGENTS, ".md")


GUIDES = ["thread-investigation.md", "runtime-recipes.md"]


# derived: BootUI's SKILL.md and playbooks link its thread runbook and runtime recipes
@pytest.mark.parametrize(
    ("guide", "linked_from"),
    [
        ("thread-investigation.md", ["../SKILL.md", "playbooks/python-performance-and-memory.md"]),
        ("runtime-recipes.md", ["playbooks/database-efficiency.md", "thread-investigation.md"]),
    ],
)
def test_the_skill_ships_the_guide_and_links_to_it(guide: str, linked_from: list[str]) -> None:
    assert (SHIPPED_REFERENCES / guide).is_file()
    assert [p for p in linked_from if guide not in (SHIPPED_REFERENCES / p).read_text(encoding="utf-8")] == []


# derived: a guide must not send an agent to a tool sharpit does not have
@pytest.mark.parametrize("guide", GUIDES)
def test_the_guide_names_only_tools_sharpit_has(guide: str) -> None:
    text = (CANONICAL_REFERENCES / guide).read_text(encoding="utf-8")
    cited = set(re.findall(r"`(get_[a-z_]+|[a-z]+_read)`", text))
    assert cited
    assert cited <= {tool.name for tool in TOOLS}


# derived: engine/collectors/threads.py reports deadlockDetected as a constant false
def test_the_thread_guide_says_sharpit_detects_no_deadlock() -> None:
    assert "`deadlockDetected` is always false" in prose("references/thread-investigation.md")


# derived: a live review-first run of sharpit-security tried a GET on the application without a grant
def test_agents_send_the_application_nothing_without_a_grant() -> None:
    rule = "Without that grant the agent sends no request to the application's own endpoints"
    assert rule in prose("references/agent-core.md")


# derived: a guide link with an anchor must lead to a heading that exists
@pytest.mark.parametrize(
    ("source", "anchor"),
    [
        ("playbooks/database-efficiency.md", "read-retained-advisor-violations"),
        ("playbooks/database-efficiency.md", "read-mysql-and-postgresql-operational-evidence"),
        ("playbooks/database-efficiency.md", "read-oracle-operational-evidence"),
        ("thread-investigation.md", "read-mysql-and-postgresql-operational-evidence"),
    ],
)
def test_the_recipe_link_leads_to_its_heading(source: str, anchor: str) -> None:
    assert f"runtime-recipes.md#{anchor}" in (SHIPPED_REFERENCES / source).read_text(encoding="utf-8")
    recipes = (SHIPPED_REFERENCES / "runtime-recipes.md").read_text(encoding="utf-8")
    assert anchor in [h.strip().lower().replace(" ", "-") for h in re.findall(r"^## (.+)$", recipes, re.MULTILINE)]
