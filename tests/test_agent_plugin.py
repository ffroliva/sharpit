"""The agent plugin payload: ``plugins/sharpit``, advertised through a Claude Code, Cursor and Codex marketplace.

BootUI ships the same way: Agent Plugins 1.0.0 manifests (``plugin.json`` + ``mcp.json``) for Cursor and compatible
clients, a Claude Code manifest under ``.claude-plugin/``, and a byte-identical copy of the user-facing skill.

# ported: ClaudeCodePluginPayloadTests.shippedSkillMatchesTheCanonicalSkill
# ported: ClaudeCodePluginPayloadTests.pluginShipsOnlyTheUserFacingSkill
# ported: AgentPluginPayloadTests (manifest shape)

The plugin also ships the sharpit agents twice, once per client format: Claude Code discovers ``agents/*.md`` and
GitHub Copilot CLI discovers ``com.github.copilot/agents/*.agent.md``. Both are thin wrappers over the skill's
``references/agent-core.md``; the agent tests keep the two formats identical in substance and every agent read-only.
"""

import json
import re
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

import sharpit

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


def test_claude_code_and_copilot_ship_the_same_agents() -> None:
    claude = agent_names(CLAUDE_AGENTS, ".md")
    assert claude, "the plugin ships no agents"
    assert agent_names(COPILOT_AGENTS, ".agent.md") == claude


@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_claude_code_agents_cannot_edit_but_keep_the_mcp_tools(name: str) -> None:
    frontmatter, keys, _ = split_agent(CLAUDE_AGENTS / f"{name}.md")
    assert keys["name"] == name
    denied = {tool.strip() for tool in keys["disallowedTools"].split(",")}
    assert {"Write", "Edit", "NotebookEdit"} <= denied
    # A tools allowlist, in any YAML style, would drop the plugin's MCP tools.
    assert not re.search(r"^tools:", frontmatter, re.MULTILINE)


@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_copilot_agents_mirror_claude_code_and_allow_no_edit_tools(name: str) -> None:
    _, claude_keys, claude_body = split_agent(CLAUDE_AGENTS / f"{name}.md")
    _, copilot_keys, copilot_body = split_agent(COPILOT_AGENTS / f"{name}.agent.md")
    assert copilot_keys["name"] == name
    assert copilot_keys["description"] == claude_keys["description"]
    assert copilot_body == claude_body
    tools = {tool.lower() for tool in json.loads(copilot_keys["tools"])}
    assert "sharpit/*" in tools
    assert not tools & {"edit", "write", "*"}


@pytest.mark.parametrize("name", agent_names(CLAUDE_AGENTS, ".md"))
def test_every_agent_follows_the_shared_core_and_references_existing_skill_files(name: str) -> None:
    _, _, body = split_agent(CLAUDE_AGENTS / f"{name}.md")
    references = SKILL_REFERENCE.findall(body)
    assert "references/agent-core.md" in references
    assert any(reference.startswith("references/playbooks/") for reference in references)
    for reference in references:
        assert (CANONICAL_SKILL / reference).is_file(), f"{name} points at {reference}, which the skill must ship"


def test_skill_banner_names_the_current_version() -> None:
    first_lines = (CANONICAL_SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()[:14]
    assert f"> **{sharpit.__version__}.**" in " ".join(first_lines)
