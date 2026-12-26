"""Parts shared by the vulnerability providers: a provider's table row, its worker threads, its closing message and the
reading of JSON fields. No I/O."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote

from packaging.utils import canonicalize_name, canonicalize_version

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.interpreter import MAX_REFERENCES
from sharpit.engine.collectors.vulns.osv import text_field as raw_text_field
from sharpit.engine.collectors.vulns.provider import (
    ScannedDependency,
    ScanOutcome,
    ScanRequest,
    VulnerabilityProvider,
)
from sharpit.engine.collectors.vulns.provider_transport import ProviderHttpError
from sharpit.settings import SharpitSettings

Coordinate = tuple[str, str]
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_PYPI = "pkg:pypi/"


@dataclass(frozen=True)
class ProviderSpec:
    """One provider that ``SHARPIT_VULNERABILITIES_PROVIDER`` can name; ``id`` and ``aliases`` are lower case."""

    id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    factory: Callable[[SharpitSettings], VulnerabilityProvider] | None = None  # None: not available in this version


def run_workers[T](calls: Sequence[Callable[[], T]], workers: int, deadline: ScanDeadline) -> list[T | None]:
    """The results in call order; None for a call that failed or had not started when the deadline passed.

    Every thread has ended on return, so none keeps a credential or a connection after the scan. A call must therefore
    bound its own waiting by ``deadline``.
    """
    if not calls:
        return []

    def run(call: Callable[[], T]) -> T | None:
        if deadline.check_expired():
            return None
        try:
            return call()
        except Exception:  # BootUI counts any failed fetch task (its ExecutionException included) as one failure
            return None

    with ThreadPoolExecutor(min(max(1, workers), len(calls)), thread_name_prefix="sharpit-vulns") as pool:
        return list(pool.map(run, calls))


def partial_message(name: str, reasons: Sequence[str]) -> str:
    """BootUI ``buildMessage``, the same in each provider."""
    completed = f"Scan completed against {name}"
    return f"{completed}, but {'; '.join(reasons)}." if reasons else f"{completed}."


def limit_reasons(limited: bool, expired: bool) -> list[str]:
    """The first reasons of BootUI ``buildMessage``, the same in each provider."""
    reasons: list[str] = []
    if limited:
        reasons.append("configured package or advisory limits were applied")
    if expired:
        reasons.append("the scan deadline was reached")
    return reasons


def failure(name: str, request: ScanRequest, cause: str) -> ScanOutcome:
    """The outcome of a scan that could not be done: no package was assessed."""
    packages = [ScannedDependency(package, []) for package in request.dependencies]
    return ScanOutcome.error(f"{name} scan failed: {cause}", 0, packages)


def failure_text(error: ProviderHttpError, causes: Mapping[int, str]) -> str:
    """The fixed text of a refusal, with the provider's cause for its HTTP status."""
    cause = causes.get(error.status or 0)
    return str(error) if cause is None else f"{str(error).removesuffix('.')} ({cause})."


def as_object(value: Any) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def objects(value: Any) -> list[dict[str, Any]]:
    """The entries of a JSON list, an empty object for one that is no object; no entries for any other value."""
    return list(map(as_object, cast("list[Any]", value))) if isinstance(value, list) else []


def text_field(node: dict[str, Any], key: str) -> str | None:
    """BootUI ``text``: a non-blank string without the space around it, else None."""
    value = raw_text_field(node, key)
    return None if value is None else value.strip()


def number_field(node: dict[str, Any], key: str, highest: float) -> float | None:
    """A number from 0 to ``highest``, also when it is sent as a text."""
    value = node.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if 0.0 <= number <= highest else None


def web_addresses(urls: Iterable[str | None]) -> tuple[str, ...]:
    web = (url for url in urls if url is not None and url.lower().startswith(("https://", "http://")))
    return tuple(dict.fromkeys(web))[:MAX_REFERENCES]


def coordinate(name: str, version: str) -> Coordinate:
    """A PyPI package, its name compared by PEP 503 and its version by PEP 440."""
    try:
        return canonicalize_name(name), canonicalize_version(version)
    except ValueError:  # a number with more digits than Python converts
        return canonicalize_name(name), version


def pypi_coordinate(purl: str) -> Coordinate | None:
    package = pypi_package(purl)
    return coordinate(*package) if package is not None else None


def pypi_package(purl: str) -> tuple[str, str] | None:
    """BootUI ``PackageUrls.mavenCoordinates``, for PyPI: the name and version as written, without qualifiers and
    subpath; None for the package URL of another ecosystem, or without a name or a version.

    A namespace stays in the name, which then equals no package.
    """
    if not purl.lower().startswith(_PYPI):
        return None
    path = purl[len(_PYPI) :].partition("#")[0].partition("?")[0]
    raw_name, _, raw_version = path.rpartition("@")
    name, version = unquote(raw_name).strip(), unquote(raw_version).strip()
    return (name, version) if name and version else None
