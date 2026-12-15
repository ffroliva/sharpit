"""CVSS v4.0 scoring, ported from BootUI ``CvssV4Score`` and FIRST's reference calculator."""

# Copyright (c) 2023 FIRST.ORG, Inc., Red Hat, and contributors
# Redistribution and use in source and binary forms, with or without modification, are permitted provided that
# the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this list of conditions, and the
#    following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions, and the
#    following disclaimer in the documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES,
# INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY,
# WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

from __future__ import annotations

import math
from collections.abc import Mapping
from itertools import product


def _lookup(table: str) -> dict[str, float]:
    return {key: float(value) for key, value in (entry.split("=", 1) for entry in table.split())}


_PREFIX = "CVSS:4.0/"
_BASE = ("AV", "AC", "AT", "PR", "UI", "VC", "VI", "VA", "SC", "SI", "SA")
_VALID = {
    "AV": frozenset("NALP"),
    "AC": frozenset("LH"),
    "AT": frozenset("NP"),
    "PR": frozenset("NLH"),
    "UI": frozenset("NPA"),
    **{key: frozenset("HLN") for key in ("VC", "VI", "VA", "SC", "SI", "SA")},
    "E": frozenset("XAPU"),
    **{key: frozenset("XHML") for key in ("CR", "IR", "AR")},
    "MAV": frozenset("XNALP"),
    "MAC": frozenset("XLH"),
    "MAT": frozenset("XNP"),
    "MPR": frozenset("XNLH"),
    "MUI": frozenset("XNPA"),
    **{key: frozenset("XHLN") for key in ("MVC", "MVI", "MVA", "MSC")},
    "MSI": frozenset("XSHLN"),
    "MSA": frozenset("XSHLN"),
    "S": frozenset("XNP"),
    "AU": frozenset("XNY"),
    "R": frozenset("XAUI"),
    "V": frozenset("XDC"),
    "RE": frozenset("XLMH"),
    "U": frozenset(("X", "Clear", "Green", "Amber", "Red")),
}
_LEVELS = {
    "AV": {"N": 0.0, "A": 0.1, "L": 0.2, "P": 0.3},
    "PR": {"N": 0.0, "L": 0.1, "H": 0.2},
    "UI": {"N": 0.0, "P": 0.1, "A": 0.2},
    "AC": {"L": 0.0, "H": 0.1},
    "AT": {"N": 0.0, "P": 0.1},
    **{key: {"H": 0.0, "L": 0.1, "N": 0.2} for key in ("VC", "VI", "VA")},
    "SC": {"H": 0.1, "L": 0.2, "N": 0.3},
    **{key: {"S": 0.0, "H": 0.1, "L": 0.2, "N": 0.3} for key in ("SI", "SA")},
    **{key: {"H": 0.0, "M": 0.1, "L": 0.2} for key in ("CR", "IR", "AR")},
}
_EQ1_MAXES = {
    "0": ("AV:N/PR:N/UI:N",),
    "1": ("AV:A/PR:N/UI:N", "AV:N/PR:L/UI:N", "AV:N/PR:N/UI:P"),
    "2": ("AV:P/PR:N/UI:N", "AV:A/PR:L/UI:P"),
}
_EQ2_MAXES = {"0": ("AC:L/AT:N",), "1": ("AC:H/AT:N", "AC:L/AT:P")}
_EQ3_EQ6_MAXES = {
    "00": ("VC:H/VI:H/VA:H/CR:H/IR:H/AR:H",),
    "01": ("VC:H/VI:H/VA:L/CR:M/IR:M/AR:H", "VC:H/VI:H/VA:H/CR:M/IR:M/AR:M"),
    "10": ("VC:L/VI:H/VA:H/CR:H/IR:H/AR:H", "VC:H/VI:L/VA:H/CR:H/IR:H/AR:H"),
    "11": (
        "VC:L/VI:H/VA:L/CR:H/IR:M/AR:H",
        "VC:L/VI:H/VA:H/CR:H/IR:M/AR:M",
        "VC:H/VI:L/VA:H/CR:M/IR:H/AR:M",
        "VC:H/VI:L/VA:L/CR:M/IR:H/AR:H",
        "VC:L/VI:L/VA:H/CR:H/IR:H/AR:M",
    ),
    "21": ("VC:L/VI:L/VA:L/CR:H/IR:H/AR:H",),
}
_EQ4_MAXES = {
    "0": ("SC:H/SI:S/SA:S",),
    "1": ("SC:H/SI:H/SA:H",),
    "2": ("SC:L/SI:L/SA:L",),
}
_EQ5_MAXES = {"0": ("E:A",), "1": ("E:P",), "2": ("E:U",)}
_EQ3_EQ6_DEPTH = {"00": 7, "01": 6, "10": 8, "11": 8, "21": 10}
_EQ4_DEPTH = {"0": 6, "1": 5, "2": 4}
_LOOKUP = _lookup("""
000000=10 000001=9.9 000010=9.8 000011=9.5 000020=9.5 000021=9.2 000100=10 000101=9.6
000110=9.3 000111=8.7 000120=9.1 000121=8.1 000200=9.3 000201=9 000210=8.9 000211=8
000220=8.1 000221=6.8 001000=9.8 001001=9.5 001010=9.5 001011=9.2 001020=9 001021=8.4
001100=9.3 001101=9.2 001110=8.9 001111=8.1 001120=8.1 001121=6.5 001200=8.8 001201=8
001210=7.8 001211=7 001220=6.9 001221=4.8 002001=9.2 002011=8.2 002021=7.2 002101=7.9
002111=6.9 002121=5 002201=6.9 002211=5.5 002221=2.7 010000=9.9 010001=9.7 010010=9.5
010011=9.2 010020=9.2 010021=8.5 010100=9.5 010101=9.1 010110=9 010111=8.3 010120=8.4
010121=7.1 010200=9.2 010201=8.1 010210=8.2 010211=7.1 010220=7.2 010221=5.3 011000=9.5
011001=9.3 011010=9.2 011011=8.5 011020=8.5 011021=7.3 011100=9.2 011101=8.2 011110=8
011111=7.2 011120=7 011121=5.9 011200=8.4 011201=7 011210=7.1 011211=5.2 011220=5
011221=3 012001=8.6 012011=7.5 012021=5.2 012101=7.1 012111=5.2 012121=2.9 012201=6.3
012211=2.9 012221=1.7 100000=9.8 100001=9.5 100010=9.4 100011=8.7 100020=9.1 100021=8.1
100100=9.4 100101=8.9 100110=8.6 100111=7.4 100120=7.7 100121=6.4 100200=8.7 100201=7.5
100210=7.4 100211=6.3 100220=6.3 100221=4.9 101000=9.4 101001=8.9 101010=8.8 101011=7.7
101020=7.6 101021=6.7 101100=8.6 101101=7.6 101110=7.4 101111=5.8 101120=5.9 101121=5
101200=7.2 101201=5.7 101210=5.7 101211=5.2 101220=5.2 101221=2.5 102001=8.3 102011=7
102021=5.4 102101=6.5 102111=5.8 102121=2.6 102201=5.3 102211=2.1 102221=1.3 110000=9.5
110001=9 110010=8.8 110011=7.6 110020=7.6 110021=7 110100=9 110101=7.7 110110=7.5
110111=6.2 110120=6.1 110121=5.3 110200=7.7 110201=6.6 110210=6.8 110211=5.9 110220=5.2
110221=3 111000=8.9 111001=7.8 111010=7.6 111011=6.7 111020=6.2 111021=5.8 111100=7.4
111101=5.9 111110=5.7 111111=5.7 111120=4.7 111121=2.3 111200=6.1 111201=5.2 111210=5.7
111211=2.9 111220=2.4 111221=1.6 112001=7.1 112011=5.9 112021=3 112101=5.8 112111=2.6
112121=1.5 112201=2.3 112211=1.3 112221=0.6 200000=9.3 200001=8.7 200010=8.6 200011=7.2
200020=7.5 200021=5.8 200100=8.6 200101=7.4 200110=7.4 200111=6.1 200120=5.6 200121=3.4
200200=7 200201=5.4 200210=5.2 200211=4 200220=4 200221=2.2 201000=8.5 201001=7.5
201010=7.4 201011=5.5 201020=6.2 201021=5.1 201100=7.2 201101=5.7 201110=5.5 201111=4.1
201120=4.6 201121=1.9 201200=5.3 201201=3.6 201210=3.4 201211=1.9 201220=1.9 201221=0.8
202001=6.4 202011=5.1 202021=2 202101=4.7 202111=2.1 202121=1.1 202201=2.4 202211=0.9
202221=0.4 210000=8.8 210001=7.5 210010=7.3 210011=5.3 210020=6 210021=5 210100=7.3
210101=5.5 210110=5.9 210111=4 210120=4.1 210121=2 210200=5.4 210201=4.3 210210=4.5
210211=2.2 210220=2 210221=1.1 211000=7.5 211001=5.5 211010=5.8 211011=4.5 211020=4
211021=2.1 211100=6.1 211101=5.1 211110=4.8 211111=1.8 211120=2 211121=0.9 211200=4.6
211201=1.8 211210=1.7 211211=0.7 211220=0.8 211221=0.2 212001=5.3 212011=2.4 212021=1.4
212101=2.4 212111=1.2 212121=0.5 212201=1 212211=0.3 212221=0.1
""")


def score(vector: str | None) -> float | None:
    """Score a complete CVSS:4.0 vector, returning None for invalid or incomplete vectors."""
    selected = _parse(vector)
    if selected is None or not set(_BASE).issubset(selected):
        return None
    metrics = _effective(selected)
    if all(metrics[key] == "N" for key in ("VC", "VI", "VA", "SC", "SI", "SA")):
        return 0.0
    macro = _macro(metrics)
    value = _LOOKUP[macro]
    eq1, eq2, eq3, eq4, eq5, eq6 = map(int, macro)
    lower_scores = _lower_scores(eq1, eq2, eq3, eq4, eq5, eq6)
    distances = _maximum_vector_distances(metrics, eq1, eq2, eq3, eq4, eq5, eq6)
    if distances is None:
        return None
    mean_distance = _mean_distance(value, macro, lower_scores, distances)
    value = min(10.0, max(0.0, value - mean_distance))
    return (int(value * 10 + 0.5)) / 10.0


def _lower_scores(eq1: int, eq2: int, eq3: int, eq4: int, eq5: int, eq6: int) -> tuple[float, ...]:
    lower1 = _lookup_score(eq1 + 1, eq2, eq3, eq4, eq5, eq6)
    lower2 = _lookup_score(eq1, eq2 + 1, eq3, eq4, eq5, eq6)
    if (eq3 == 1 and eq6 == 1) or (eq3 == 0 and eq6 == 1):
        lower36 = _lookup_score(eq1, eq2, eq3 + 1, eq4, eq5, eq6)
    elif eq3 == 1 and eq6 == 0:
        lower36 = _lookup_score(eq1, eq2, eq3, eq4, eq5, eq6 + 1)
    elif eq3 == 0 and eq6 == 0:
        lower36 = max(
            _lookup_score(eq1, eq2, eq3, eq4, eq5, eq6 + 1),
            _lookup_score(eq1, eq2, eq3 + 1, eq4, eq5, eq6),
        )
    else:
        lower36 = _lookup_score(eq1, eq2, eq3 + 1, eq4, eq5, eq6 + 1)
    lower4 = _lookup_score(eq1, eq2, eq3, eq4 + 1, eq5, eq6)
    lower5 = _lookup_score(eq1, eq2, eq3, eq4, eq5 + 1, eq6)
    return lower1, lower2, lower36, lower4, lower5


def _maximum_vector_distances(
    metrics: Mapping[str, str], eq1: int, eq2: int, eq3: int, eq4: int, eq5: int, eq6: int
) -> list[float] | None:
    distances: list[float] | None = None
    for candidate in _maximum_vector_candidates(eq1, eq2, eq3, eq4, eq5, eq6):
        if distances is not None and all(distance >= 0 for distance in distances):
            continue
        distances = _distances(metrics, _metrics("/".join(candidate)))
    return distances


def _maximum_vector_candidates(eq1: int, eq2: int, eq3: int, eq4: int, eq5: int, eq6: int):
    return product(
        _EQ1_MAXES[str(eq1)],
        _EQ2_MAXES[str(eq2)],
        _EQ3_EQ6_MAXES[f"{eq3}{eq6}"],
        _EQ4_MAXES[str(eq4)],
        _EQ5_MAXES[str(eq5)],
    )


def _mean_distance(value: float, macro: str, lower_scores: tuple[float, ...], distances: list[float]) -> float:
    eq1, eq2, eq3, eq4, _, eq6 = map(int, macro)
    d1 = distances[0] + distances[1] + distances[2]
    d2 = distances[3] + distances[4]
    d36 = distances[5] + distances[6] + distances[7] + distances[11] + distances[12] + distances[13]
    d4 = distances[8] + distances[9] + distances[10]
    available = tuple(value - lower for lower in lower_scores)
    depths = (
        {"0": 1, "1": 4, "2": 5}[str(eq1)],
        {"0": 1, "1": 2}[str(eq2)],
        _EQ3_EQ6_DEPTH[f"{eq3}{eq6}"],
        _EQ4_DEPTH[str(eq4)],
        1,
    )
    segment_distances = (d1, d2, d36, d4, 0.0)
    normalized = 0.0
    count = 0
    for lower, distance, depth in zip(available, segment_distances, depths, strict=True):
        if not math.isnan(lower):
            # Keep BootUI's floating-point operation order; do not simplify it.
            normalized += lower * (distance / (depth * 0.1))
            count += 1
    return normalized / count if count else 0.0


def _effective(selected: Mapping[str, str]) -> dict[str, str]:
    metrics: dict[str, str] = {}
    for metric in (*_BASE, "MSI", "MSA", "E", "CR", "IR", "AR"):
        value = selected.get(metric, "X")
        if metric == "E" and value == "X":
            value = "A"
        elif metric in ("CR", "IR", "AR") and value == "X":
            value = "H"
        else:
            modified = selected.get(f"M{metric}", "X")
            if modified != "X":
                value = modified
        metrics[metric] = value
    return metrics


def _distances(metrics: Mapping[str, str], maximum: Mapping[str, str]) -> list[float]:
    order = ("AV", "PR", "UI", "AC", "AT", "VC", "VI", "VA", "SC", "SI", "SA", "CR", "IR", "AR")
    return [_LEVELS[key][metrics[key]] - _LEVELS[key][maximum[key]] for key in order]


def _macro(metrics: Mapping[str, str]) -> str:
    eq1 = _eq1(metrics)
    eq2 = _eq2(metrics)
    eq3, vc_h, vi_h, va_h = _eq3(metrics)
    eq4 = _eq4(metrics)
    eq5 = _eq5(metrics)
    eq6 = _eq6(metrics, vc_h, vi_h, va_h)
    return eq1 + eq2 + eq3 + eq4 + eq5 + eq6


def _eq1(metrics: Mapping[str, str]) -> str:
    av_n, pr_n, ui_n = (metrics[key] == "N" for key in ("AV", "PR", "UI"))
    if av_n and pr_n and ui_n:
        return "0"
    if (av_n or pr_n or ui_n) and metrics["AV"] != "P":
        return "1"
    return "2"


def _eq2(metrics: Mapping[str, str]) -> str:
    if metrics["AC"] == "L" and metrics["AT"] == "N":
        return "0"
    return "1"


def _eq3(metrics: Mapping[str, str]) -> tuple[str, bool, bool, bool]:
    vc_h, vi_h, va_h = (metrics[key] == "H" for key in ("VC", "VI", "VA"))
    if vc_h and vi_h:
        return "0", vc_h, vi_h, va_h
    if vc_h or vi_h or va_h:
        return "1", vc_h, vi_h, va_h
    return "2", vc_h, vi_h, va_h


def _eq4(metrics: Mapping[str, str]) -> str:
    if metrics["MSI"] == "S" or metrics["MSA"] == "S":
        return "0"
    if any(metrics[key] == "H" for key in ("SC", "SI", "SA")):
        return "1"
    return "2"


def _eq5(metrics: Mapping[str, str]) -> str:
    if metrics["E"] == "A":
        return "0"
    if metrics["E"] == "P":
        return "1"
    return "2"


def _eq6(metrics: Mapping[str, str], vc_h: bool, vi_h: bool, va_h: bool) -> str:
    if metrics["CR"] == "H" and vc_h or metrics["IR"] == "H" and vi_h or metrics["AR"] == "H" and va_h:
        return "0"
    return "1"


def _parse(vector: str | None) -> dict[str, str] | None:
    if vector is None or not vector.startswith(_PREFIX):
        return None
    parsed: dict[str, str] = {}
    for segment in vector[len(_PREFIX) :].split("/"):
        metric, separator, value = segment.partition(":")
        if not separator or not metric or not value or ":" in value:
            return None
        allowed = _VALID.get(metric)
        if allowed is None or value not in allowed or metric in parsed:
            return None
        parsed[metric] = value
    return parsed


def _metrics(vector: str) -> dict[str, str]:
    return {(pair := segment.split(":", 1))[0]: pair[1] for segment in vector.split("/")}


def _lookup_score(eq1: int, eq2: int, eq3: int, eq4: int, eq5: int, eq6: int) -> float:
    return _LOOKUP.get(f"{eq1}{eq2}{eq3}{eq4}{eq5}{eq6}", float("nan"))
