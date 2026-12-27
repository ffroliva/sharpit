"""Statement text of the ``oracle`` panel."""

from __future__ import annotations

from sharpit.engine.masking import Exposure, Masker


def _scrub(raw: str, cut: bool) -> str | None:
    return "stub"


def oracle_query_text(masker: Masker, raw: str | None, exposure: Exposure, cut: bool) -> str | None:
    return f"stub {raw}"
