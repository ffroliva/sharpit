"""Installed-distribution inventory (spec 8 Vulnerabilities; the PyPI stand-in for BootUI's classpath scan).

Distributions come from ``importlib.metadata.distributions()`` in ``sys.path`` order. Names are PEP 503 normalised;
duplicates by (name, version) keep the first copy found; distributions without a name or version are skipped, and so is
sharpit itself.
"""

from __future__ import annotations

import email
import errno
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from importlib.metadata import Distribution, distributions
from itertools import islice
from pathlib import Path
from typing import Any

from packaging.utils import canonicalize_name

from sharpit.engine.masking import Exposure, Masker

_OWN = "sharpit"
_MAX_LICENSE_ENTRIES = 8
_MAX_LICENSE_VALUE = 160
_MAX_LICENSE_INPUT = 65_536
_LICENSE_SOURCES = ("License-Expression", "License", "License ::")
_LICENSE_CATEGORIES = {
    **dict.fromkeys(
        (
            "MIT",
            "MIT-0",
            "Apache-1.1",
            "Apache-2.0",
            "BSD-2-Clause",
            "BSD-3-Clause",
            "ISC",
            "0BSD",
            "Unlicense",
            "CC0-1.0",
            "Zlib",
        ),
        "PERMISSIVE",
    ),
    **dict.fromkeys(
        ("MPL-1.1", "MPL-2.0", "EPL-1.0", "EPL-2.0", "CDDL-1.0", "CDDL-1.1", "GPL-2.0-with-classpath-exception"),
        "WEAK_COPYLEFT",
    ),
    **dict.fromkeys(
        (f"LGPL-{version}{suffix}" for version in ("2.0", "2.1", "3.0") for suffix in ("", "-only", "-or-later")),
        "WEAK_COPYLEFT",
    ),
    **dict.fromkeys(
        (f"GPL-{version}{suffix}" for version in ("1.0", "2.0", "3.0") for suffix in ("", "-only", "-or-later")),
        "STRONG_COPYLEFT",
    ),
    **dict.fromkeys(
        (f"AGPL-{version}{suffix}" for version in ("1.0", "3.0") for suffix in ("", "-only", "-or-later")),
        "NETWORK_COPYLEFT",
    ),
    "SSPL-1.0": "NETWORK_COPYLEFT",
}
# URLs are listed as ``//host/path``: ``_license_key`` turns an http or https value into that form.
_LICENSE_ALIASES = {
    alias: spdx_id
    for spdx_id, aliases in {
        "Apache-2.0": (
            "apache license, version 2.0",
            "the apache software license, version 2.0",
            "apache license version 2.0",
            "apache 2",
            "apache 2.0",
            "//www.apache.org/licenses/license-2.0",
            "//www.apache.org/licenses/license-2.0.txt",
        ),
        "MIT": (
            "mit license",
            "the mit license",
            "//opensource.org/license/mit",
            "//opensource.org/licenses/mit",
        ),
        "BSD-2-Clause": (
            "bsd 2-clause license",
            "the bsd 2-clause license",
            "//opensource.org/licenses/bsd-2-clause",
        ),
        "BSD-3-Clause": (
            "bsd 3-clause license",
            "the bsd 3-clause license",
            "//opensource.org/licenses/bsd-3-clause",
            "edl 1.0",
            "eclipse distribution license v. 1.0",
            "eclipse distribution license - v 1.0",
            "//www.eclipse.org/org/documents/edl-v10.php",
        ),
        "ISC": ("isc license", "isc license (iscl)"),
        "Zlib": ("zlib license", "zlib/libpng license"),
        "Unlicense": ("the unlicense", "the unlicense (unlicense)"),
        "MPL-2.0": (
            "mozilla public license 2.0",
            "mozilla public license version 2.0",
            "mozilla public license 2.0 (mpl 2.0)",
        ),
        "MPL-1.1": ("mozilla public license 1.1", "mozilla public license 1.1 (mpl 1.1)"),
        "EPL-2.0": (
            "eclipse public license - v 2.0",
            "eclipse public license v. 2.0",
            "eclipse public license 2.0",
            "epl 2.0",
            "eclipse public license 2.0 (epl-2.0)",
            "//www.eclipse.org/legal/epl-v20.html",
            "//www.eclipse.org/legal/epl-2.0",
        ),
        "EPL-1.0": (
            "eclipse public license - v 1.0",
            "eclipse public license v. 1.0",
            "eclipse public license 1.0",
            "epl 1.0",
            "eclipse public license 1.0 (epl-1.0)",
        ),
        "MIT-0": ("mit no attribution", "mit no attribution license (mit-0)"),
        # Trove classifiers (``License ::`` headers) that name one SPDX identifier.
        "0BSD": ("zero-clause bsd (0bsd)",),
        "CC0-1.0": ("cc0 1.0 universal (cc0 1.0) public domain dedication",),
        "CDDL-1.0": ("common development and distribution license 1.0 (cddl-1.0)",),
        "GPL-2.0-or-later": ("gnu general public license v2 or later (gplv2+)",),
        "GPL-3.0-or-later": ("gnu general public license v3 or later (gplv3+)",),
        "LGPL-3.0-or-later": ("gnu lesser general public license v3 or later (lgplv3+)",),
        "AGPL-3.0-or-later": ("gnu affero general public license v3 or later (agplv3+)",),
    }.items()
    for alias in aliases
}
_LICENSE_FAMILY_CATEGORIES = {
    **dict.fromkeys(
        (
            "bsd",
            "the bsd license",
            "the bsd licence",
            "public domain, per creative commons cc0",
            "bsd license",  # this and the next are trove classifiers that name no version
            "apache software license",
        ),
        "PERMISSIVE",
    ),
    **dict.fromkeys(
        (
            "gnu general public license",
            "gnu general public licence",
            "gpl",
            "the gnu general public license, v2 with universal foss exception, v1.0",
            # trove classifiers that name no "only" or "or later"
            "gnu general public license (gpl)",
            "gnu general public license v2 (gplv2)",
            "gnu general public license v3 (gplv3)",
        ),
        "STRONG_COPYLEFT",
    ),
    **dict.fromkeys(
        (
            "gnu lesser general public license",
            "gnu lesser general public licence",
            "lgpl",
            "//www.gnu.org/licenses/old-licenses/lgpl-2.1.html",
            "gpl2 w/ cpe",
            "//www.gnu.org/software/classpath/license.html",
            # trove classifiers
            "gnu lesser general public license v2 (lgplv2)",
            "gnu lesser general public license v2 or later (lgplv2+)",
            "gnu lesser general public license v3 (lgplv3)",
            "gnu library or lesser general public license (lgpl)",
            "mozilla public license 1.0 (mpl)",
        ),
        "WEAK_COPYLEFT",
    ),
    **dict.fromkeys(
        (
            "gnu affero general public license",
            "gnu affero general public licence",
            "gnu affero general public license v3",
            "agpl",
            "server side public license",
            "server side public licence",
            "sspl",
        ),
        "NETWORK_COPYLEFT",
    ),
}
_LICENSE_MASKER = Masker(Exposure.MASKED, True)


@dataclass(frozen=True)
class Package:
    name: str  # PEP 503 normalised
    version: str
    location: str | None
    license: dict[str, Any] = field(
        default_factory=lambda: {"entries": [], "incomplete": False}, compare=False, hash=False
    )
    raw_name: str | None = field(default=None, compare=False, hash=False)


@dataclass(frozen=True)
class InventoryRead:
    """The installed packages, and what is missing from them.

    ``unreadable`` counts the distributions without a readable name or version and the ``folders`` of the path that
    could not be listed: how many distributions one of those holds is not known.
    """

    packages: list[Package]
    unreadable: int = 0
    folders: int = 0


def _read_distribution(dist: Distribution) -> tuple[Any, str, str, bool] | None:
    """``(metadata, raw_name, version, lossy)`` for one distribution, or None when its identity is unreadable."""
    try:
        metadata, version, lossy = dist.metadata, dist.version, False
    except UnicodeDecodeError:
        metadata, lossy = _lossy_metadata(dist), True
        version = metadata.get("Version")
    except (OSError, KeyError):  # no metadata file, or (in a future Python) no version in it
        return None
    raw_name = metadata.get("Name")  # a missing key via [] is deprecated (KeyError in a future Python)
    if not raw_name or not version:
        return None
    return metadata, raw_name, version, lossy


def _hides_distributions(folder: str) -> bool:
    """Whether ``importlib.metadata``, which found nothing in ``folder``, could not list it.

    It hides the error, and keeps the empty result until the folder changes, also when a later attempt would succeed.
    """
    try:
        names = os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):  # absent, or a zip file
        return False
    except OSError as error:
        return error.errno != errno.EINVAL  # Windows gives EINVAL for a name that no file can have
    suffixes = (".dist-info", "egg-info" if folder.lower().endswith(".egg") else ".egg-info")
    return any(name.lower().endswith(suffixes) for name in names)


def read_inventory(
    source: Callable[[], Iterable[Distribution]] | None = None, path: Iterable[str] = ()
) -> InventoryRead:
    """Read installed distributions and count what could not be read.

    ``path`` holds the entries that ``source`` searches; without a source, Python's finders search ``sys.path``.
    """
    if source is None:
        source, path = distributions, tuple(sys.path)
    packages: list[Package] = []
    seen: set[tuple[str, str]] = set()
    unreadable = 0
    listed: set[str | None] = set()
    for dist in source():
        location = _location(dist)
        listed.add(location)
        parsed = _read_distribution(dist)
        if parsed is None:
            unreadable += 1
            continue
        metadata, raw_name, version, lossy = parsed
        name = canonicalize_name(raw_name)
        if name == _OWN or (name, version) in seen:
            continue
        seen.add((name, version))
        license_evidence = _license_evidence(metadata)
        license_evidence["incomplete"] |= lossy
        packages.append(Package(name, version, location, license_evidence, raw_name))
    # a folder with a distribution was listed, so the large ones are not listed again
    others = {str(Path(entry)) for entry in path if entry} - listed
    folders = sum(map(_hides_distributions, others))
    return InventoryRead(packages, unreadable + folders, folders)


def _lossy_metadata(dist: Distribution) -> Any:
    """The metadata of a distribution whose file is not UTF-8, with replacement characters; empty if unreadable."""
    root = getattr(dist, "_path", None)  # PathDistribution keeps its metadata directory private
    for filename in ("METADATA", "PKG-INFO", ""):  # "" is a single-file .egg-info, as importlib reads it
        if root is None:
            break
        try:
            raw = root.joinpath(filename).read_bytes()
        except (OSError, KeyError):
            continue
        return email.message_from_string(raw.decode("utf-8", errors="replace"))
    return email.message_from_string("")


def _license_evidence(metadata: Any) -> dict[str, Any]:
    entries: list[dict[str, str | None]] = []
    incomplete = False
    candidates = _license_candidates(metadata)
    for source, raw, expression in candidates:
        entry, partial = _license_entry(source, raw, expression)
        incomplete |= partial
        if entry is not None:
            entries.append(entry)
        if len(entries) >= _MAX_LICENSE_ENTRIES:
            incomplete |= len(candidates) > len(entries)
            break
    incomplete |= len(entries) > 1
    return {"entries": entries, "incomplete": incomplete}


def _classifier_licenses(metadata: Any) -> Iterator[str]:
    classifiers = (
        metadata.get_all("Classifier", ()) if hasattr(metadata, "get_all") else (metadata.get("Classifier", ""),)
    )
    for classifier in classifiers:
        if isinstance(classifier, str) and classifier.startswith("License :: "):
            tail = classifier.removeprefix("License :: ")
            if tail.casefold() != "osi approved":
                yield tail.split("OSI Approved :: ", 1)[-1]


def _license_candidates(metadata: Any) -> list[tuple[str, str, bool]]:
    candidates: list[tuple[str, str, bool]] = []
    for source in _LICENSE_SOURCES:
        if source == "License ::":
            room = _MAX_LICENSE_ENTRIES + 1 - len(candidates)  # one past the limit marks the evidence incomplete
            candidates += [(source, name, False) for name in islice(_classifier_licenses(metadata), room)]
        else:
            value = metadata.get(source)
            if isinstance(value, str) and value.strip():
                candidates.append((source, value, source == "License-Expression"))
    return candidates


def _license_entry(source: str, raw: str, expression: bool) -> tuple[dict[str, str | None] | None, bool]:
    if len(raw) > _MAX_LICENSE_INPUT:  # cutting before masking could split a secret, so it is not evidence
        return None, True
    safe = _LICENSE_MASKER.mask_text(raw) or ""
    redacted = safe != raw
    value = safe.strip()
    if not value:
        return None, True
    truncated = len(value) > _MAX_LICENSE_VALUE
    if truncated:
        value = value[:_MAX_LICENSE_VALUE]
    spdx_id, category = _classify_license(value, expression)
    incomplete = redacted or truncated or category == "OTHER_UNKNOWN"
    return {"value": value, "spdxId": spdx_id, "category": category, "source": source}, incomplete


def _license_key(value: str) -> str:
    key = value.casefold()
    if key.startswith("//"):  # only http and https values are read as URLs
        return ""
    return re.sub(r"\Ahttps?:(?=//)", "", key)


def _classify_license(value: str, expression: bool) -> tuple[str | None, str]:
    if value.casefold() == "unknown":
        return None, "OTHER_UNKNOWN"
    normalized = _LICENSE_ALIASES.get(_license_key(value), value)
    for license_id, category in _LICENSE_CATEGORIES.items():
        if normalized.casefold() == license_id.casefold():
            return license_id, category
    if expression:
        return None, "OTHER_UNKNOWN"
    family = _LICENSE_FAMILY_CATEGORIES.get(_license_key(value))
    if family is not None:
        return None, family
    return None, "OTHER_UNKNOWN"


def _location(dist: Distribution) -> str | None:
    try:
        return str(dist.locate_file(""))
    except Exception:  # custom finders need not support locate_file, and a broken one must not stop the scan
        return None
