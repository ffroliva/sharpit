"""Differential check of the statement and text masking outputs between two trees: zero differences or exit 1.

    uv run python scripts/dev/shape_differential.py --baseline release/0.11.0 --candidate . --random 200000

Each tree is exported with ``git archive`` (a directory is taken as the tree itself) and driven by its own isolated
subprocess that asserts the ``sharpit`` it imported is that tree's, so the baseline can never run the candidate's
masker. Both read the same inputs: the statements of ``tests/masking/sql_corpus.py`` on every dialect, then random
statements built to reach the edges of the masker's and the lexer's fast paths (quotes, escaped quotes, comments in and
out of literals, dollar quotes, backslashes, unicode spaces and digits, numbers, quoted names, secret hints, words dense
with hints). Each input runs through ``statement_shape``, ``statement_text``, ``mask_text``, ``mask_statement`` and
``mask_spans`` (both modes), under every exposure, with secret masking off, with captured parameters, and with a
token and an identity key. Nothing is written outside the temporary directory.
"""

from __future__ import annotations

import argparse
import hashlib
import random
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _in_shard(kind: str, index: int, shard: int, shards: int) -> bool:
    return (kind == "corpus" and shard == 1) or (kind == "random" and index % shards == shard - 1)


def _shard(value: str) -> tuple[int, int]:
    try:
        shard_text, shards_text = value.split("/", 1)
        shard, shards = int(shard_text), int(shards_text)
    except (ValueError, AttributeError):
        raise argparse.ArgumentTypeError("shard must be I/N with 1 <= I <= N") from None
    if shards < 1 or not 1 <= shard <= shards:
        raise argparse.ArgumentTypeError("shard must be I/N with 1 <= I <= N")
    return shard, shards


CORPUS_ROWS = 2_000
# built at run time, so no literal in this file reads as a live credential
_VENDOR = ("sk" + "_live_", "sk" + "_test_", "gh" + "p_", "gh" + "o_", "AK" + "IA", "AS" + "IA", "sk-" + "ant-")
_ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_SPACES = (" ", " ", " ", "", "\n", "\t", "\r\n", " ", " ", "　", "\x1c", " ", "﻿")
_WORDS = ("SELECT", "UPDATE", "INSERT INTO", "DELETE FROM", "FROM", "WHERE", "AND", "OR", "SET", "VALUES", "IN",
          "LIMIT", "RETURNING", "true", "false", "NULL", "t", "f", "users", "name", "users.id", "x2", "is_True",
          "password", "token", "api_key", "secret", "auth", "Bearer", "Basic", "Authorization:", "Cookie:")  # fmt: skip
_PUNCT = ("=", "==", "!=", "<>", ",", "(", ")", ";", ".", ":", "::", "*", "%", "+", "-", "/", "[", "]", "]]", "{", "}")


def _alnum(rng: random.Random, n: int) -> str:
    return "".join(rng.choice(_ALNUM) for _ in range(n))


def _secret(rng: random.Random) -> str:
    kind = rng.randrange(5)
    if kind == 0:
        return rng.choice(_VENDOR) + _alnum(rng, rng.choice((16, 24, 36, 40)))
    if kind == 1:
        return f"eyJ{_alnum(rng, 20)}.eyJ{_alnum(rng, 30)}.{_alnum(rng, 43)}"
    if kind == 2:
        return f"postgres://{_alnum(rng, 5)}:{_alnum(rng, 12)}@db:5432/app"
    if kind == 3:
        return "-----BEGIN PRIVATE KEY-----"
    return _alnum(rng, rng.choice((8, 32, 64)))


def _quoted(rng: random.Random) -> str:
    inner = rng.choice(("x", "it''s", "a\\'b", "-- no", "/* no */", "$$", "é", "٣", "a=b", _secret(rng), "", "\\"))
    quote = rng.choice(("'", '"', "`", "'", "E'", "N'"))
    close = "" if rng.random() < 0.05 else quote[-1]
    return f"{quote}{inner}{close}"


def _piece(rng: random.Random) -> str:
    kind = rng.randrange(14)
    if kind < 3:
        return rng.choice(_WORDS)
    if kind == 3:
        return rng.choice(_PUNCT)
    if kind == 4:
        return _quoted(rng)
    if kind == 5:
        return rng.choice(("1", "1.5", ".5", "1e3", "1.5e-3", "0x1F", "1_000", "١٢", "²", "10e", "THEN.5", "t.5"))
    if kind == 6:
        return rng.choice(("%(id_1)s", "%s", "?", ":name", "$1", "@p1", "?1"))
    if kind == 7:
        return rng.choice(("-- note", "--", "#c", "/* c */", "/*", "*/", "/*!50000 x */", "/* a /* b */ c */"))
    if kind == 8:
        tag = rng.choice(("", "t", "tag", "1"))
        return f"${tag}${rng.choice(('x', 'a$b', _secret(rng), ''))}" + (f"${tag}$" if rng.random() < 0.8 else "")
    if kind == 9:
        return rng.choice(("\\", "\\'", "\\\\", "\\n", "\\0"))
    if kind == 10:
        return _secret(rng)
    if kind == 11:
        return (
            f"{rng.choice(_WORDS)}{rng.choice(('=', ':', ': ', '= '))}{rng.choice((_secret(rng), _quoted(rng), 'x'))}"
        )
    if kind == 12:
        return rng.choice(_SPACES).join(
            f"k{i}={rng.choice(('v', _alnum(rng, 4)))}" for i in range(rng.randrange(10, 30))
        )
    return rng.choice(("é", "naïve", "名前", "​", "\U0001f600", "Ω=1", "a = b"))


def random_statement(rng: random.Random) -> str:
    return "".join(_piece(rng) + rng.choice(_SPACES) for _ in range(rng.randrange(1, 24)))


def inputs(corpus_dir: str, seed: int, count: int) -> Iterator[tuple[str, str]]:
    sys.path.insert(0, corpus_dir)
    import sql_corpus  # noqa: PLC0415  # pyright: ignore[reportMissingImports]

    for name in (sql_corpus.POSTGRESQL, sql_corpus.MYSQL, sql_corpus.GENERIC):  # pyright: ignore[reportUnknownMemberType]
        for row in sql_corpus.rows(seed, CORPUS_ROWS, name):  # pyright: ignore[reportUnknownMemberType]
            yield row.text, "corpus"  # pyright: ignore[reportUnknownMemberType]
    rng = random.Random(seed)
    for _ in range(count):
        yield random_statement(rng), "random"


def work(src: str, corpus_dir: str, seed: int, count: int, shard: int, shards: int, out: str) -> None:
    sys.path.insert(0, src)
    import sharpit  # noqa: PLC0415
    from sharpit.engine import sqltext  # noqa: PLC0415
    from sharpit.engine.masking import Exposure, Masker  # noqa: PLC0415

    if not Path(sharpit.__file__).resolve().is_relative_to(Path(src).resolve()):
        raise SystemExit(f"imported {sharpit.__file__}, not the tree at {src}")
    maskers = (
        Masker(Exposure.MASKED, True),
        Masker(Exposure.MASKED, False),
        Masker(Exposure.MASKED, True, capture_parameters=True),
        Masker(Exposure.MASKED, True, "tok" + "en-abc123", identity_key=b"k" * 32),
        Masker(Exposure.FULL, True),
        Masker(Exposure.METADATA_ONLY, True, identity_key=b"k" * 32),
    )
    dialects = tuple(sqltext.Dialect)
    with Path(out).open("w", encoding="utf-8", newline="\n") as sink:
        random_index = 0
        for text, kind in inputs(corpus_dir, seed, count):
            selected = _in_shard(kind, random_index, shard, shards)
            if kind == "random":
                random_index += 1
            if not selected:
                continue
            digest = hashlib.sha256()
            for masker in maskers:
                for dialect in dialects:
                    digest.update(repr(sqltext.statement_shape(masker, text, dialect)).encode())
                    digest.update(repr(sqltext.statement_text(masker, text, dialect)).encode())
                for value in (
                    masker.mask_text(text),
                    masker.mask_statement(text),
                    masker.mask_spans(text, True),
                    masker.mask_spans(text, False),
                ):
                    digest.update(repr(value).encode())
            sink.write(digest.hexdigest() + "\n")


def tree_sha(rev: str) -> str:
    path = Path(rev)
    command = (
        ["git", "-C", str(path), "rev-parse", "HEAD"]
        if path.is_dir()
        else ["git", "-C", str(ROOT), "rev-parse", f"{rev}^{{commit}}"]
    )
    return subprocess.check_output(command, text=True).strip()


def run(baseline: str, candidate: str, seed: int, count: int, shard: int, shards: int) -> int:
    from masking_gate import export  # noqa: PLC0415  # the worker runs isolated (-I), without this directory

    print(f"baseline {tree_sha(baseline)}; candidate {tree_sha(candidate)}", flush=True)
    corpus_dir = str(ROOT / "tests" / "masking")
    with tempfile.TemporaryDirectory() as tmp:
        jobs = []
        for label, rev in (("baseline", baseline), ("candidate", candidate)):
            src = export(rev, Path(tmp) / label)
            out = Path(tmp) / f"{label}.txt"
            command = [
                sys.executable,
                "-I",
                __file__,
                "--worker",
                str(src),
                corpus_dir,
                str(seed),
                str(count),
                str(shard),
                str(shards),
                str(out),
            ]
            jobs.append((label, out, subprocess.Popen(command, cwd=tmp)))
        for label, _, job in jobs:
            if job.wait():
                print(f"{label} worker failed: exit {job.returncode}")
                return 2
        old, new = (out.read_text(encoding="utf-8").splitlines() for _, out, _ in jobs)
    if len(old) != len(new):
        print(f"row counts differ: {len(old)} against {len(new)}")
        return 1
    differ = [index for index, (a, b) in enumerate(zip(old, new, strict=True)) if a != b]
    rows = []
    random_index = 0
    for row in inputs(corpus_dir, seed, count):
        if _in_shard(row[1], random_index, shard, shards):
            rows.append(row)
        if row[1] == "random":
            random_index += 1
    kinds = {kind: sum(1 for _, k in rows if k == kind) for kind in ("corpus", "random")}
    print(
        f"compared {len(old)} inputs ({kinds['corpus']} corpus, {kinds['random']} random), "
        f"{len(differ)} differ [shard {shard}/{shards}]"
    )
    for index in differ[:10]:
        print(f"  #{index} [{rows[index][1]}] {rows[index][0][:160]!r}")
    return 1 if differ else 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--worker"]:
        src, corpus_dir, seed, count, shard, shards, out = argv[1:]
        work(src, corpus_dir, int(seed), int(count), int(shard), int(shards), out)
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", default="release/0.11.0", help="a commit, tag or tree-ish, or a checkout's dir")
    parser.add_argument("--candidate", default=str(ROOT), help="a commit, tag or tree-ish, or a checkout's dir")
    parser.add_argument("--random", type=int, default=200_000, help="random statements after the corpus")
    parser.add_argument("--seed", type=int, default=11)
    parser.add_argument("--shard", type=_shard, default=(1, 1), metavar="I/N", help="compare shard I of N")
    args = parser.parse_args(argv)
    return run(args.baseline, args.candidate, args.seed, args.random, *args.shard)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
