"""CycloneDX 1.5 component BOM builder for PyPI distributions (port of BootUI BOM construction). No I/O.

Each component carries only its canonical PyPI name, version and package URL: no file paths, licences, environment
variables, user names or private index URLs ever enter the BOM.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

from packaging.utils import canonicalize_name

from sharpit.engine.collectors.vulns.inventory import Package

BOM_FORMAT = "CycloneDX"
SPEC_VERSION = "1.5"
_UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _clean_field(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or _UNSAFE_TEXT.search(cleaned):
        raise ValueError(f"Package {label} is missing or unreadable.")
    return cleaned


def package_purl(package: Package) -> str:
    """Canonical ``pkg:pypi/<name>@<version>`` package URL with RFC 3986 segment encoding."""
    name = canonicalize_name(_clean_field(package.name, "name"))
    version = _clean_field(package.version, "version")
    return f"pkg:pypi/{quote(name, safe='')}@{quote(version, safe='')}"


def cyclonedx_bom(packages: Sequence[Package]) -> dict[str, Any]:
    """Minimal CycloneDX 1.5 BOM containing name, version and purl only; raises ``ValueError`` when empty or invalid."""
    components: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for package in packages:
        name = canonicalize_name(_clean_field(package.name, "name"))
        version = _clean_field(package.version, "version")
        key = (name, version)
        if key in seen:
            continue
        seen.add(key)
        purl = f"pkg:pypi/{quote(name, safe='')}@{quote(version, safe='')}"
        components.append(
            {
                "type": "library",
                "bom-ref": purl,
                "name": name,
                "version": version,
                "purl": purl,
            }
        )
    if not components:
        raise ValueError("Cannot build an empty BOM.")
    return {
        "bomFormat": BOM_FORMAT,
        "specVersion": SPEC_VERSION,
        "version": 1,
        "components": components,
    }


def encode_bom(packages: Sequence[Package]) -> str:
    """Base64-encoded compact UTF-8 CycloneDX 1.5 JSON for Dependency-Track ``PUT /api/v1/bom``."""
    payload = json.dumps(cyclonedx_bom(packages), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.b64encode(payload).decode("ascii")
