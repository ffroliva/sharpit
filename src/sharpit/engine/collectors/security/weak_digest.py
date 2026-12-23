"""SEC-SRC-002, a stub with the wrong answer: every module that is not empty is a finding."""

from __future__ import annotations

from sharpit.engine.appsource import source_file
from sharpit.engine.collectors.security import Inputs, RuleOutcome, source_modules, source_violation


def weak_digests(inputs: Inputs) -> RuleOutcome:
    return [source_violation(source_file(m), 0, "stub") for m in source_modules(inputs) if m.tree.body]
