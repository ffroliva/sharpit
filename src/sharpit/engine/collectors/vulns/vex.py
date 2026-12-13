"""CycloneDX VEX triage storage, ported from BootUI 2.7.0 ``CycloneDxVexFile`` and ``VexJson``."""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote

_LOG = logging.getLogger(__name__)

MAX_BYTES = 4 * 1024 * 1024
MAX_STATEMENTS = 1000
MAX_DEPTH = 64
DEFAULT_FILE = "sharpit-vex.cdx.json"
_WILL_NOT_FIX = "will_not_fix"
_JUSTIFICATIONS = frozenset(
    {
        "code_not_present",
        "code_not_reachable",
        "requires_configuration",
        "requires_dependency",
        "requires_environment",
        "protected_by_compiler",
        "protected_at_runtime",
        "protected_at_perimeter",
        "protected_by_mitigating_control",
    }
)
_VEX_LOCK = threading.Lock()


class VexError(ValueError):
    """Path-free VEX validation or storage error."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


class _SyntaxError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class JsonNumber:
    text: str


@dataclass(frozen=True, slots=True)
class VulnerabilityTriage:
    state: str
    justification: str | None = None

    def __post_init__(self) -> None:
        if self.state not in {"NOT_AFFECTED", "FALSE_POSITIVE", "ACCEPTED_RISK", "CONFIRMED"}:
            raise VexError("A valid vulnerability triage state is required.", 400)
        justification = self.justification
        if justification is not None and not justification.strip():
            justification = None
        if self.state == "NOT_AFFECTED":
            if justification not in _JUSTIFICATIONS:
                raise VexError("A valid VEX justification is required only for a not-affected decision.", 400)
        elif justification is not None:
            raise VexError("A valid VEX justification is required only for a not-affected decision.", 400)
        object.__setattr__(self, "justification", justification)

    @property
    def vex_state(self) -> str:
        return (
            "not_affected"
            if self.state == "NOT_AFFECTED"
            else ("false_positive" if self.state == "FALSE_POSITIVE" else "exploitable")
        )

    @property
    def suppresses(self) -> bool:
        return self.state != "CONFIRMED"

    def to_dto(self) -> dict[str, str | None]:
        return {"state": self.state, "vexState": self.vex_state, "justification": self.justification}


def validate_key(key: object) -> tuple[str, str]:
    if not isinstance(key, str):
        raise VexError("Vulnerability triage key must identify an advisory and package.", 400)
    sep = key.find("::")
    package = key[sep + 2 :] if sep >= 0 else ""
    if (
        sep <= 0
        or key.find("::", sep + 2) >= 0
        or not package.startswith("pypi:")
        or not package[5:]
        or ":" in package[5:]
        or any(c.isspace() or ord(c) < 32 or 0x7F <= ord(c) <= 0x9F for c in key)
    ):
        raise VexError("Vulnerability triage key must identify an advisory and package.", 400)
    return key[:sep], package[5:]


class CycloneDxVexFile:
    """Reads decisions without writes and atomically persists explicit triage changes."""

    def __init__(self, file: str | Path) -> None:
        self.file = Path(file)
        self._last_warning: str | None = None

    def decisions(self) -> dict[str, VulnerabilityTriage]:
        with _VEX_LOCK:
            try:
                root = self._load()
            except VexError as exc:
                if str(exc) != self._last_warning:
                    self._last_warning = str(exc)
                    _LOG.warning("%s", exc)
                return {}
            self._last_warning = None
            return _managed(root)

    def set(self, key: str, triage: VulnerabilityTriage) -> None:
        vuln_id, package = validate_key(key)
        with _VEX_LOCK:
            root = self._load_for_write()
            statements = root["vulnerabilities"]
            purls = _component_purls(root)
            matches = [(i, s) for i, s in enumerate(statements) if _statement_key(s, purls) == key]
            if len(matches) > 1 or any(
                _mentions_key(s, purls, key) and _statement_key(s, purls) != key for s in statements
            ):
                raise VexError(
                    "The VEX document has a statement for this vulnerability that cannot be edited; "
                    "it was left unchanged."
                )
            if not matches and len(_managed(root)) >= MAX_STATEMENTS:
                raise VexError("Too many vulnerability triage decisions: clear some first.")
            preferred = matches[0][1]["affects"][0]["ref"] if matches else None
            ref = _component_ref(root, package, preferred)
            if matches and ref == preferred and _read_triage(matches[0][1].get("analysis")) == triage:
                return
            if not matches:
                statements.append({"id": vuln_id, "analysis": {}, "affects": [{"ref": ref}]})
                analysis = statements[-1]["analysis"]
            else:
                analysis = matches[0][1].setdefault("analysis", {})
                matches[0][1]["affects"][0]["ref"] = ref
            _write_analysis(analysis, triage)
            self._save(root)

    def clear(self, key: str) -> bool:
        validate_key(key)
        with _VEX_LOCK:
            root = self._load_for_write()
            purls = _component_purls(root)
            matches = [(i, s) for i, s in enumerate(root["vulnerabilities"]) if _statement_key(s, purls) == key]
            if len(matches) > 1 or any(
                _mentions_key(s, purls, key) and _statement_key(s, purls) != key for s in root["vulnerabilities"]
            ):
                raise VexError(
                    "The VEX document has a statement for this vulnerability that cannot be edited; "
                    "it was left unchanged."
                )
            if not matches:
                return False
            index, statement = matches[0]
            if set(statement) != {"id", "analysis", "affects"} or set(statement["analysis"]) - {
                "state",
                "justification",
                "response",
            }:
                raise VexError(
                    "The VEX document has fields on this statement that are not managed; it was left unchanged."
                )
            if statement["analysis"].get("response", [_WILL_NOT_FIX]) != [_WILL_NOT_FIX]:
                raise VexError(
                    "The VEX document has fields on this statement that are not managed; it was left unchanged."
                )
            if len(statement["affects"]) != 1 or set(statement["affects"][0]) != {"ref"}:
                raise VexError(
                    "The VEX document has fields on this statement that are not managed; it was left unchanged."
                )
            root["vulnerabilities"].pop(index)
            self._save(root)
            return True

    def _load_for_write(self) -> dict[str, Any]:
        try:
            return self._load()
        except VexError:
            raise VexError("The configured VEX document is unreadable and was left unchanged.") from None

    def _load(self) -> dict[str, Any]:
        try:
            with self.file.open("rb") as handle:
                data = handle.read(MAX_BYTES + 1)
        except FileNotFoundError:
            return {
                "bomFormat": "CycloneDX",
                "specVersion": "1.6",
                "serialNumber": f"urn:uuid:{uuid.uuid4()}",
                "version": JsonNumber("0"),
                "vulnerabilities": [],
            }
        except OSError:
            raise VexError("The configured VEX document could not be read.") from None
        if len(data) > MAX_BYTES:
            raise VexError("The configured VEX document exceeds the 4 MiB limit.")
        try:
            return _validated_document(data)
        except (UnicodeError, _SyntaxError, RecursionError, ValueError):
            raise VexError("The configured VEX document is not readable CycloneDX JSON.") from None

    def _save(self, root: dict[str, Any]) -> None:
        version = root.get("version")
        if isinstance(version, JsonNumber) and version.text.isdigit() and len(version.text) < 18:
            root["version"] = JsonNumber(str(int(version.text) + 1))
        data = (_write(root) + "\n").encode("utf-8")
        if len(data) > MAX_BYTES:
            raise VexError("The configured VEX document would exceed the 4 MiB limit; it was left unchanged.")
        target = self.file.absolute()
        temp: str | None = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp = tempfile.mkstemp(prefix=".sharpit-vex-", suffix=".tmp", dir=target.parent)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, target)
            temp = None
        except OSError:
            raise VexError("The configured VEX document could not be written.") from None
        finally:
            if temp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp)


def _write_analysis(analysis: dict[str, Any], triage: VulnerabilityTriage) -> None:
    analysis["state"] = triage.vex_state
    if triage.justification is None:
        analysis.pop("justification", None)
    else:
        analysis["justification"] = triage.justification
    current = analysis.get("response")
    responses: list[Any] = []
    if isinstance(current, list):
        responses = [item for item in cast(list[Any], current) if item != _WILL_NOT_FIX]
    if triage.state == "ACCEPTED_RISK":
        responses.append(_WILL_NOT_FIX)
    if responses:
        analysis["response"] = responses
    else:
        analysis.pop("response", None)


def _purl(name: str) -> str:
    # PyPI coordinates keep the installed distribution's spelling; keys are matched exactly, without PEP 503 aliases.
    return "pkg:pypi/" + quote(name, safe=".-_~")


def _component_ref(root: dict[str, Any], name: str, preferred: Any = None) -> str:
    purl = _purl(name)
    purls = _component_purls(root)
    if isinstance(preferred, str) and purls.get(preferred) == purl:
        return preferred
    existing = next((ref for ref, value in purls.items() if value == purl), None)
    if existing is not None:
        return existing
    components_value = root.setdefault("components", [])
    if not isinstance(components_value, list):
        raise VexError("The configured VEX document has an invalid components field.")
    ref = f"urn:uuid:{uuid.uuid4()}"
    cast(list[Any], components_value).append({"type": "library", "bom-ref": ref, "name": name, "purl": purl})
    return ref


def _component_purls(root: dict[str, Any]) -> dict[str, str]:
    """``bom-ref`` to ``purl`` for every component CycloneDX allows; a duplicated ``bom-ref`` names nothing."""
    purls: dict[str, str] = {}
    seen: set[str] = set()
    duplicates: set[str] = set()
    metadata = root.get("metadata")
    nested = cast(dict[str, Any], metadata) if isinstance(metadata, dict) else {}
    for value in (root.get("components"), root.get("services"), nested.get("component"), nested.get("tools")):
        _collect_purls(value, purls, seen, duplicates)
    for ref in duplicates:
        purls.pop(ref, None)
    return purls


def _collect_purls(value: Any, purls: dict[str, str], seen: set[str], duplicates: set[str]) -> None:
    if isinstance(value, list):
        for item in cast(list[Any], value):
            _collect_purls(item, purls, seen, duplicates)
    elif isinstance(value, dict):
        component = cast(dict[str, Any], value)
        ref = component.get("bom-ref")
        if isinstance(ref, str):
            if ref in seen:
                duplicates.add(ref)
            else:
                seen.add(ref)
                purl = component.get("purl")
                if isinstance(purl, str):
                    purls[ref] = purl
        _collect_purls(component.get("components"), purls, seen, duplicates)
        _collect_purls(component.get("services"), purls, seen, duplicates)


def _key_from_ref(ref: Any, purls: dict[str, str], *, exact: bool = False) -> str | None:
    if not isinstance(ref, str):
        return None
    return _key_from_purl(ref, exact=exact) or _key_from_purl(purls.get(ref), exact=exact)


def _key_from_purl(purl: str | None, *, exact: bool) -> str | None:
    prefix = "pkg:pypi/"
    if purl is None or len(purl) < len(prefix):
        return None
    if purl[: len(prefix)] != prefix if exact else purl[: len(prefix)].lower() != prefix:
        return None
    rest = purl[len(prefix) :]
    end = len(rest)
    for delimiter in "@?#":
        index = rest.find(delimiter)
        if index >= 0:
            if exact:
                return None
            end = min(end, index)
    parts = rest[:end].split("/")
    if len(parts) != 1 or not parts[0]:
        return None
    name = unquote(parts[0])
    if exact and _purl(name) != purl:
        return None
    return f"pypi:{name}" if name else None


def _read_triage(analysis: Any) -> VulnerabilityTriage | None:
    if not isinstance(analysis, dict):
        return None
    node = cast(dict[str, Any], analysis)
    if not isinstance(node.get("state"), str):
        return None
    justification = node.get("justification")
    if "justification" in node and not isinstance(justification, str):
        return None
    if justification is not None and node["state"] != "not_affected":
        return None
    response = node.get("response")
    if response is None:
        response = []
    if not isinstance(response, list) or not all(isinstance(item, str) for item in cast(list[Any], response)):
        return None
    response = cast(list[Any], response)
    state_map = {"not_affected": "NOT_AFFECTED", "false_positive": "FALSE_POSITIVE", "exploitable": "CONFIRMED"}
    state = state_map.get(node["state"])
    if _WILL_NOT_FIX in response and node["state"] == "exploitable":
        state = "ACCEPTED_RISK"
    if state is None:
        return None
    try:
        return VulnerabilityTriage(state, justification)
    except VexError:
        return None


def _statement_key(statement: Any, purls: dict[str, str]) -> str | None:
    if not isinstance(statement, dict):
        return None
    node = cast(dict[str, Any], statement)
    if not isinstance(node.get("id"), str):
        return None
    triage = _read_triage(node.get("analysis"))
    affects = node.get("affects")
    if triage is None or not isinstance(affects, list):
        return None
    affects = cast(list[Any], affects)
    if len(affects) != 1 or not isinstance(affects[0], dict):
        return None
    target = cast(dict[str, Any], affects[0])
    if set(target) != {"ref"}:
        return None
    package = _key_from_ref(target.get("ref"), purls, exact=True)
    if package is None:
        return None
    try:
        validate_key(f"{node['id']}::{package}")
    except VexError:
        return None
    return f"{node['id']}::{package}"


def _mentions_key(statement: Any, purls: dict[str, str], key: str) -> bool:
    if not isinstance(statement, dict):
        return False
    node = cast(dict[str, Any], statement)
    if not isinstance(node.get("id"), str) or not isinstance(node.get("affects"), list):
        return False
    for affect in cast(list[Any], node["affects"]):
        if (
            isinstance(affect, dict)
            and f"{node['id']}::{_key_from_ref(cast(dict[str, Any], affect).get('ref'), purls)}" == key
        ):
            return True
    return False


def _managed(root: dict[str, Any]) -> dict[str, VulnerabilityTriage]:
    decisions: dict[str, VulnerabilityTriage] = {}
    conflicts: set[str] = set()
    purls = _component_purls(root)
    for statement in cast(list[Any], root["vulnerabilities"]):
        key = _statement_key(statement, purls)
        if key is not None:
            if key in decisions:
                conflicts.add(key)
            else:
                decisions[key] = cast(
                    VulnerabilityTriage, _read_triage(cast(dict[str, Any], statement).get("analysis"))
                )
        elif isinstance(statement, dict) and isinstance(cast(dict[str, Any], statement).get("id"), str):
            node = cast(dict[str, Any], statement)
            affects = node.get("affects")
            for affect in cast(list[Any], affects) if isinstance(affects, list) else []:
                if isinstance(affect, dict):
                    package = _key_from_ref(cast(dict[str, Any], affect).get("ref"), purls)
                    if package:
                        conflicts.add(f"{node['id']}::{package}")
    return {key: value for key, value in decisions.items() if key not in conflicts}


def _check_json_depth(text: str) -> None:
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                raise _SyntaxError("nesting is too deep")
        elif char in "]}":
            depth -= 1


def _object_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise _SyntaxError("duplicate object key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise _SyntaxError("non-finite number")


def _parse(text: str) -> Any:
    import json

    _check_json_depth(text)

    return json.loads(
        text,
        object_pairs_hook=_object_pairs,
        parse_constant=_reject_constant,
        parse_int=JsonNumber,
        parse_float=JsonNumber,
    )


def _validated_document(data: bytes) -> dict[str, Any]:
    parsed = _parse(data.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("not an object")
    root: dict[str, Any] = cast(dict[str, Any], parsed)
    if root.get("bomFormat") != "CycloneDX":
        raise ValueError("not CycloneDX")
    if "components" in root and not isinstance(root["components"], list):
        raise ValueError("invalid components")
    vulnerabilities_value = cast(object, root.setdefault("vulnerabilities", []))
    if not isinstance(vulnerabilities_value, list):
        raise ValueError("invalid vulnerabilities")
    vulnerabilities = cast(list[Any], vulnerabilities_value)
    root["vulnerabilities"] = vulnerabilities
    return root


def _write(value: Any, indent: int = 0) -> str:
    import json

    if isinstance(value, JsonNumber):
        return value.text
    if value is None or isinstance(value, (str, bool)):
        return json.dumps(value, ensure_ascii=True)
    if isinstance(value, dict):
        mapping = cast(dict[str, Any], value)
        if not mapping:
            return "{}"
        parts = [
            "  " * (indent + 1) + json.dumps(k, ensure_ascii=True) + ": " + _write(v, indent + 1)
            for k, v in mapping.items()
        ]
        return "{\n" + ",\n".join(parts) + "\n" + "  " * indent + "}"
    if isinstance(value, list):
        values = cast(list[Any], value)
        if not values:
            return "[]"
        return (
            "[\n" + ",\n".join("  " * (indent + 1) + _write(v, indent + 1) for v in values) + "\n" + "  " * indent + "]"
        )
    raise TypeError("unsupported JSON value")
