"""Small wrappers shared by security rule groups."""

from __future__ import annotations

from collections.abc import Callable

from sharpit.engine.collectors.security import Inputs, RuleOutcome

__all__ = ["_production_only"]


def _production_only(check: Callable[[Inputs], RuleOutcome]) -> Callable[[Inputs], RuleOutcome]:
    def wrapped(inputs: Inputs) -> RuleOutcome:
        return check(inputs) if inputs.view.production else []

    return wrapped
