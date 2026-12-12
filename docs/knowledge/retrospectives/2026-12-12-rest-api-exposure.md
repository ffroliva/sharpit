---
type: retrospective
date: 2026-12-12
tags: [sharpit, rest-api, bootui, testing, maintainability]
---

# REST API exposure inventory

## Outcome

The exposure inventory, conservative FastAPI evidence adapter, parity fragment and changelog entry are committed on
`feat/0.12.0-exposure`. Nothing was pushed. The UI remains open.

## Worked

- The route inventory and required-authentication tests failed on missing exposure output and UNKNOWN evidence before
  the relevant implementation changes.
- The focused REST API, FastAPI, docs and parity selection passed 917 tests; isolated overhead checks passed 2 tests.
- Lint, formatting, pyright and parity generation checks passed.

## Didn't work

| Failure | Root cause | Mechanism now in place |
|---|---|---|
| Safety-matrix teardowns reported worktree changes. | Pytest logs were written under the worktree and changed during the run. | Logs now go under the OS temp directory; the generated `.local` logs were moved out. |
| Required FastAPI security stayed UNKNOWN. | The first traversal read `__dict__`, while `Dependant` stores slots. | The adapter reads the existing dependency nodes and tests required and optional schemes. |
| The new inventory exceeded the complexity ratchet. | Collection and documentation projection accumulated branches in existing functions. | Capture and OpenAPI evidence projection are separate helpers; `test_code_shape.py` passes. |

## Rulings

- Only `auto_error=True` yields RESTRICTED; missing and optional evidence stays UNKNOWN, and PUBLIC is never inferred.
- Exposure is collected only by explicit REST API scans; Flask remains unavailable and pytest `assess()` does not collect it.
- UI rendering remains out of scope and requires DTO/types, view rendering, a static bundle rebuild and UI tests.

## Open

- The requested broad selection was not rerun after moving logs out of the worktree. Its first run reported 12,119 passed,
  4 failed and 23 errors; the errors were caused by changing logs, two failures were fixed, and the two overhead checks
  passed when run alone.
