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
# allow-lists: metadata can hold any text, and a path or an address in one of these fields would leave the machine
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.!+_-]*")


def _component(package: Package) -> dict[str, str]:
    name, version = package.name.strip(), package.version.strip()
    if not _NAME.fullmatch(name) or not _VERSION.fullmatch(version):
        raise ValueError("A package has a name or version that is not one of a Python package.")
    name = canonicalize_name(name)
    purl = f"pkg:pypi/{name}@{quote(version, safe='')}"
    return {"type": "library", "bom-ref": purl, "name": name, "version": version, "purl": purl}


def cyclonedx_bom(packages: Sequence[Package]) -> dict[str, Any]:
    """Minimal CycloneDX 1.5 BOM containing name, version and purl only; raises ``ValueError`` when empty or invalid."""
    components = list({entry["purl"]: entry for entry in map(_component, packages)}.values())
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
