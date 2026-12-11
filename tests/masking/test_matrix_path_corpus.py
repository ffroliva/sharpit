"""Pinned matrix-path masking corpus across traces and the runtime journal.

# derived: X3 (#302) byte-identical refactor gate from base 0fc1c56a
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.capture import journal, traces
from sharpit.engine.masking import Exposure, Masker

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "matrix_path_corpus.json"


def _load_corpus() -> dict[str, Any]:
    text = FIXTURE.read_text(encoding="utf-8").replace("MATRIX_SECRET", "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc")
    return json.loads(text)


def test_matrix_path_corpus_covers_required_cases() -> None:
    corpus = _load_corpus()
    paths = {row["path"] for row in corpus["rows"]}
    assert len(corpus["rows"]) >= 2000
    assert len(corpus["configs"]) == 12
    for required in (
        "",
        "/",
        "//",
        ";",
        ";;",
        ";;b",
        "/a;x=1;",
        "=",
        "&",
        "/a;x=1&",
        ";x=1&y=2",
        ";x=1&token=secret",
        ";jsessionid=abc",
        ";code=opaqueCredential",
        "/callback;code=opaqueCredential/x;flag",
        "/x;%70assword=hunter2",
        "/café;clé=val",
        "/a;x=1?q=2",
        "/a;x=1#frag",
    ):
        assert required in paths, f"missing explicit case {required!r}"


def test_trace_and_journal_paths_match_the_pinned_corpus() -> None:
    corpus = _load_corpus()
    token: str = corpus["token"]
    identity_key: bytes = corpus["identityKey"].encode("utf-8")
    configs: list[dict[str, Any]] = corpus["configs"]
    maskers = [
        Masker(
            Exposure(cfg["exposure"]),
            cfg["maskSecrets"],
            token=token if cfg["withSecrets"] else None,
            identity_key=identity_key if cfg["withSecrets"] else None,
        )
        for cfg in configs
    ]

    mismatches: list[str] = []
    for row in corpus["rows"]:
        path: str = row["path"]
        for cfg, masker, (expected_trace, expected_journal) in zip(configs, maskers, row["results"], strict=True):
            actual_trace = traces._path(masker, "http.target", path)
            if actual_trace != expected_trace:
                mismatches.append(f"trace {cfg} path={path!r}: expected={expected_trace!r} actual={actual_trace!r}")
            actual_journal = journal._mask(path, "path", masker)
            if actual_journal != expected_journal:
                mismatches.append(
                    f"journal {cfg} path={path!r}: expected={expected_journal!r} actual={actual_journal!r}"
                )
            if len(mismatches) >= 20:
                break
        if len(mismatches) >= 20:
            break

    assert mismatches == [], "Matrix path corpus drift:\n" + "\n".join(mismatches)


@pytest.mark.parametrize("secret", ["token", "identity_key"])
@pytest.mark.parametrize("exposure", list(Exposure))
@pytest.mark.parametrize("mask_secrets", [True, False])
def test_a_one_character_console_secret_keeps_matrix_parameters_masked(
    secret: str, exposure: Exposure, mask_secrets: bool
) -> None:
    """A never-shown secret equal to the reveal probe value keeps every matrix parameter masked, as before the move."""
    kwargs: dict[str, Any] = {"token": "x"} if secret == "token" else {"identity_key": b"x"}
    masker = Masker(exposure, mask_secrets, **kwargs)
    assert traces._path(masker, "http.target", "/a;k=v") == "/a;k=******"
    withheld = exposure is Exposure.METADATA_ONLY  # the journal withholds a path whole under METADATA_ONLY
    assert journal._mask("/a;k=v", "path", masker) == (None if withheld else "/a;k=******")
