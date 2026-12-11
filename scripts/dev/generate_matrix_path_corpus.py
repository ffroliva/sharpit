#!/usr/bin/env python3
"""Generate the pinned trace and journal matrix-path corpus fixture from the current source."""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

from sharpit.engine.capture import journal, traces
from sharpit.engine.masking import Exposure, Masker

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "matrix_path_corpus.json"

SEED = 20261206
GENERATED_COUNT = 2000
TOKEN = "sharpitOwnToken7f3a9c"
IDENTITY_KEY = "idkey-9b4d2a7f"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
VENDOR = "sk_live_4eC39HqLyjWDarjtT1zdp7dc"
AWS_KEY = "AKIA1234567890ABCDEF"

EXPLICIT_PATHS = (
    "",
    "/",
    "//",
    ";",
    ";;",
    ";;b",
    "/a;",
    "/a;x=1;",
    "=",
    "/=",
    "/a;=",
    "/a;=v",
    "/a;k=",
    "&",
    "/&",
    "/a;&",
    "/a;x=1&",
    ";x=1&y=2",
    "/a;x=1&y=2/b",
    ";x=1&token=secret",
    "/a;x=1&token=secret",
    "/a;x=1&password=hunter2",
    ";jsessionid=abc",
    "/orders;jsessionid=abc/42",
    "/orders;JSESSIONID=ABC123/42",
    "/orders;phpsessid=x;session=y;sessionid=z;sid=w",
    ";code=opaqueCredential",
    "/callback;code=opaqueCredential/x;flag",
    "/orders;page=2/42",
    "/a/b;c=1/d",
    "a;b=1/",
    "/;a=1",
    "/a;b=1//c;d=2",
    "///;a=1///",
    "/x;%70assword=hunter2",
    "/x;%3B=1",
    "/caf%C3%A9;cl%C3%A9=val",
    "/café;clé=val",
    "/users;名前=秘密/プロフィール",
    "/%E2%9C%93;a%26b=c%3Dd",
    "/a;x=1?q=2",
    "/a;x=1?password=secret",
    "/a;x=1#frag",
    "/a;x=1#;y=2",
    "/a;x=1?q=2#frag",
    "/a?q=1;matrix=2",
    "/a#frag;matrix=2",
    f"/hook/{TOKEN};v=1",
    f"/hook/pre-{TOKEN}-post;v=1",
    f"/hook/seg;p={TOKEN}/next",
    f"/hook/{TOKEN}/items;a=1",
    f"/hook/{IDENTITY_KEY};v=1",
    f"/hook/seg;k={IDENTITY_KEY}/next",
    f"/hook/{TOKEN}/{IDENTITY_KEY};x=1",
    f"/reset/{JWT}/c;token=abc",
    f"/pay/{VENDOR};v=1",
    f"/pay/{VENDOR}/ok;page=1",
    f"/aws/{AWS_KEY}/items;a=1",
    "/plain/no/matrix",
)

_SEGMENTS = (
    "",
    "a",
    "orders",
    "callback",
    "items",
    "users",
    "café",
    "caf%C3%A9",
    "プロフィール",
    "%E2%9C%93",
    JWT,
    VENDOR,
    AWS_KEY,
    TOKEN,
    f"pre-{TOKEN}",
    IDENTITY_KEY,
)
_NAMES = (
    "",
    "x",
    "y",
    "code",
    "page",
    "flag",
    "token",
    "password",
    "jsessionid",
    "JSESSIONID",
    "phpsessid",
    "session",
    "sessionid",
    "sid",
    "%70assword",
    "cl%C3%A9",
    "clé",
    "名前",
)
_VALUES = (
    "",
    "1",
    "2",
    "abc",
    "opaqueCredential",
    "secret",
    "hunter2",
    "a=b",
    "val",
    "秘密",
    TOKEN,
    IDENTITY_KEY,
    VENDOR,
    JWT,
)
_TAILS = ("", "?q=2", "?password=secret", "#frag", "#;y=2", "?q=2#frag")


def _random_param(rng: random.Random) -> str:
    kind = rng.randrange(6)
    if kind == 0:
        return ""
    name = rng.choice(_NAMES)
    if kind == 1:
        return name
    if kind == 2:
        return f"={rng.choice(_VALUES)}"
    return f"{name}={rng.choice(_VALUES)}"


def _random_segment(rng: random.Random) -> str:
    base = rng.choice(_SEGMENTS)
    count = rng.choices((0, 1, 2, 3), weights=(2, 4, 3, 1))[0]
    if count == 0:
        return base
    pieces = [base]
    for _ in range(count):
        sep = rng.choices((";", "&", ";;"), weights=(7, 2, 1))[0]
        pieces.append(sep + _random_param(rng))
    if rng.random() < 0.15:
        pieces.append(rng.choice((";", "&")))
    return "".join(pieces)


def build_paths(seed: int = SEED, generated_count: int = GENERATED_COUNT) -> list[str]:
    """Return the explicit cases followed by ``generated_count`` deterministic paths."""
    rng = random.Random(seed)
    seen = set(EXPLICIT_PATHS)
    paths = list(EXPLICIT_PATHS)
    while len(paths) < len(EXPLICIT_PATHS) + generated_count:
        seg_count = rng.randint(1, 4)
        segments = [_random_segment(rng) for _ in range(seg_count)]
        lead = rng.choice(("/", "", "//"))
        trail = rng.choice(("", "/"))
        candidate = f"{lead}{'/'.join(segments)}{trail}{rng.choice(_TAILS)}"
        if candidate not in seen:
            seen.add(candidate)
            paths.append(candidate)
    return paths


def _configs() -> list[tuple[Exposure, bool, bool]]:
    return [
        (exposure, mask_secrets, with_secrets)
        for exposure in (Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL)
        for mask_secrets in (True, False)
        for with_secrets in (False, True)
    ]


def build_fixture() -> dict[str, object]:
    """Evaluate every corpus path through ``traces._path`` and ``journal._mask``."""
    paths = build_paths()
    configs = _configs()
    maskers = [
        Masker(
            exposure,
            mask_secrets,
            token=TOKEN if with_secrets else None,
            identity_key=IDENTITY_KEY.encode("utf-8") if with_secrets else None,
        )
        for exposure, mask_secrets, with_secrets in configs
    ]
    rows = [
        {
            "path": path,
            "results": [
                [traces._path(masker, "http.target", path), journal._mask(path, "path", masker)] for masker in maskers
            ],
        }
        for path in paths
    ]
    return {
        "seed": SEED,
        "token": TOKEN,
        "identityKey": IDENTITY_KEY,
        "configs": [
            {"exposure": exposure.value, "maskSecrets": mask_secrets, "withSecrets": with_secrets}
            for exposure, mask_secrets, with_secrets in configs
        ],
        "rows": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Overwrite the committed matrix-path corpus fixture.")
    args = parser.parse_args(argv)
    if not args.write:
        parser.error("pass --write to regenerate the committed fixture")
    payload = build_fixture()
    lines = [
        "{",
        f'  "seed": {json.dumps(payload["seed"])},',
        f'  "token": {json.dumps(payload["token"])},',
        f'  "identityKey": {json.dumps(payload["identityKey"])},',
        f'  "configs": {json.dumps(payload["configs"], separators=(",", ":"))},',
        '  "rows": [',
    ]
    rows = payload["rows"]
    assert isinstance(rows, list)
    for index, row in enumerate(rows):
        comma = "," if index + 1 < len(rows) else ""
        lines.append(f"    {json.dumps(row, ensure_ascii=False, separators=(',', ':'))}{comma}")
    lines.extend(["  ]", "}"])
    FIXTURE.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"Wrote {len(rows)} paths ({len(rows) * len(payload['configs'])} rows) to {FIXTURE.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
