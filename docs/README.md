# sharpit docs

| Path | What it is |
|---|---|
| [../website/docs/how-it-works.md](../website/docs/how-it-works.md) | How sharpit works; published with the rest of the user docs at https://ffroliva.github.io/sharpit/ |
| [../website/docs/installation.md](../website/docs/installation.md) | The extras and the panel to library to extra table: which panel needs which library |
| [../website/docs/settings.md](../website/docs/settings.md) | Every `SHARPIT_*` setting, its `install()` keyword, default and meaning |
| [../website/docs/mcp.md](../website/docs/mcp.md) | Every MCP read tool and every action tool (MCP serves five of them; the others are CLI-only); checked against sharpit's registry by `tests/test_tracker_docs.py` |
| [decisions/README.md](decisions/README.md) | Design decisions, status, rationale, and enforcement |
| [../website/docs/llms.txt](../website/docs/llms.txt) | Published documentation index and offline CLI lookup |
| [../design/DESIGN.md](../design/DESIGN.md) | Shared design tokens and rules for the console, docs site and launch slides |
| [screenshots.md](screenshots.md) | Every panel in the light and the dark theme, and how to regenerate the images |
| [development/workflow.md](development/workflow.md) | How a change goes from idea to release with the `/sharpit:*` skills |
| [development/ci.md](development/ci.md) | Every CI job, what it guards, and the exact command to run it locally |
| [development/overhead-budgets.md](development/overhead-budgets.md) | How the overhead budget tests measure and how to read a failure |
| [security-advisor-checks.md](security-advisor-checks.md) | Security advisor rules and their Python triggers |
| [pentesting-checks.md](pentesting-checks.md) | Local Pentesting checks, including the explicit source scan |
| [reference/BOOTUI-CONTRACT-MVP.md](reference/BOOTUI-CONTRACT-MVP.md) | The BootUI HTTP contract the MVP must match: DTOs, error strings, activation reasons |
| [reference/BOOTUI-2.5.0-DELTA.md](reference/BOOTUI-2.5.0-DELTA.md) | Static fixture changes from BootUI 2.4.0 to 2.5.0 |
| [reference/BOOTUI-PYTHON-MAPPING.md](reference/BOOTUI-PYTHON-MAPPING.md) | How BootUI's Spring concepts map to Python/FastAPI |
| [reference/FLASK-ROUTE-MODEL.md](reference/FLASK-ROUTE-MODEL.md) | Flask route introspection scope and route facts unavailable in `RouteInfo` |
| [superpowers/specs/2026-10-30-sharpit-mvp-design.md](superpowers/specs/2026-10-30-sharpit-mvp-design.md) | MVP design spec; §14 deviation log, §15 coordinator's calls for the owner |
| [superpowers/specs/council/](superpowers/specs/council/) | Spec reviews by Claude, Codex and Gemini, and the round-1 synthesis |
| [superpowers/plans/2026-10-30-sharpit-mvp.md](superpowers/plans/2026-10-30-sharpit-mvp.md) | MVP implementation plan: Global Constraints, Review Focus, tasks |
| [superpowers/plans/council/](superpowers/plans/council/) | Plan reviews by Claude, Codex and Gemini, and the round-2 synthesis |

Elsewhere: [AGENTS.md](../AGENTS.md) (rules for every agent), [skills/README.md](../skills/README.md) (the workflow
skills), [skills/sharpit/SKILL.md](../skills/sharpit/SKILL.md) (how to use sharpit), [.claude/README.md](../.claude/README.md)
(the `/sharpit:*` command wrappers).

New plans go in `superpowers/plans/<YYYY-MM-DD>-<slug>.md`, their scenario notes beside them as `<...>-scenario.md`,
and spike verdicts in `superpowers/spikes/<YYYY-MM-DD>-<slug>.md`.
