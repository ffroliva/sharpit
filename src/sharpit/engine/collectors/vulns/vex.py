"""CycloneDX VEX triage storage, ported from BootUI 2.7.0 ``CycloneDxVexFile`` and ``VexJson``."""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote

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
        justification = self.justification.strip() if self.justification else None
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
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in key)
    ):
        raise VexError("Vulnerability triage key must identify an advisory and package.", 400)
    return key[:sep], package[5:]


class CycloneDxVexFile:
    """Reads decisions without writes and atomically persists explicit triage changes."""

    def __init__(self, file: str | Path) -> None:
        self.file = Path(file)

    def decisions(self) -> dict[str, VulnerabilityTriage]:
        with _VEX_LOCK:
            try:
                root = self._load()
            except VexError:
                return {}
            return _managed(root)

    def set(self, key: str, triage: VulnerabilityTriage) -> None:
        vuln_id, package = validate_key(key)
        with _VEX_LOCK:
            root = self._load_for_write()
            statements = root["vulnerabilities"]
            matches = [(i, s) for i, s in enumerate(statements) if _statement_key(s, root) == key]
            if len(matches) > 1 or any(
                _mentions_key(s, root, key) and _statement_key(s, root) != key for s in statements
            ):
                raise VexError(
                    "The VEX document has a statement for this vulnerability that cannot be edited; "
                    "it was left unchanged."
                )
            if not matches and len(statements) >= MAX_STATEMENTS:
                raise VexError("Too many vulnerability triage decisions: clear some first.")
            ref = _component_ref(root, package)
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
            matches = [(i, s) for i, s in enumerate(root["vulnerabilities"]) if _statement_key(s, root) == key]
            if len(matches) > 1 or any(
                _mentions_key(s, root, key) and _statement_key(s, root) != key for s in root["vulnerabilities"]
            ):
                raise VexError("The VEX document has a statement for this vulnerability that cannot be edited; it was left unchanged.")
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
    # PyPI coordinates retain the installed distribution's spelling; PEP 503 aliases are handled at report lookup.
    return "pkg:pypi/" + quote(name, safe=".-_~")


def _component_ref(root: dict[str, Any], name: str) -> str:
    purl = _purl(name)
    components_value = root.setdefault("components", [])
    if not isinstance(components_value, list):
        raise VexError("The configured VEX document has an invalid components field.")
    components = cast(list[Any], components_value)
    for component in components:
        if isinstance(component, dict):
            component_map = cast(dict[str, Any], component)
            if component_map.get("purl") == purl and isinstance(component_map.get("bom-ref"), str):
                return component_map["bom-ref"]
    ref = f"urn:uuid:{uuid.uuid4()}"
    components.append({"type": "library", "bom-ref": ref, "name": name, "purl": purl})
    return ref


def _component_purls(root: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    components = cast(list[Any], root.get("components", []))
    for component in components:
        if isinstance(component, dict):
            component_map = cast(dict[str, Any], component)
            ref, purl = component_map.get("bom-ref"), component_map.get("purl")
            if isinstance(ref, str) and isinstance(purl, str):
                result[ref] = purl
    return result


def _key_from_ref(ref: Any, root: dict[str, Any], *, exact: bool = False) -> str | None:
    if not isinstance(ref, str):
        return None
    purl = _component_purls(root).get(ref, ref)
    prefix = "pkg:pypi/"
    if len(purl) < len(prefix) or (purl[: len(prefix)] != prefix if exact else purl[: len(prefix)].lower() != prefix):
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
    if justification is not None and not isinstance(justification, str):
        return None
    response = node.get("response", [])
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


def _statement_key(statement: Any, root: dict[str, Any]) -> str | None:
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
    package = _key_from_ref(target.get("ref"), root, exact=True)
    if package is None:
        return None
    try:
        validate_key(f"{node['id']}::{package}")
    except VexError:
        return None
    return f"{node['id']}::{package}"


def _mentions_key(statement: Any, root: dict[str, Any], key: str) -> bool:
    if not isinstance(statement, dict):
        return False
    node = cast(dict[str, Any], statement)
    if not isinstance(node.get("id"), str) or not isinstance(node.get("affects"), list):
        return False
    for affect in cast(list[Any], node["affects"]):
        if (
            isinstance(affect, dict)
            and f"{node['id']}::{_key_from_ref(cast(dict[str, Any], affect).get('ref'), root)}" == key
        ):
            return True
    return False


def _managed(root: dict[str, Any]) -> dict[str, VulnerabilityTriage]:
    decisions: dict[str, VulnerabilityTriage] = {}
    conflicts: set[str] = set()
    for statement in cast(list[Any], root["vulnerabilities"]):
        key = _statement_key(statement, root)
        if key is not None:
            if key in decisions:
                conflicts.add(key)
            else:
                decisions[key] = cast(
                    VulnerabilityTriage, _read_triage(cast(dict[str, Any], statement).get("analysis"))
                )
        elif isinstance(statement, dict) and isinstance(cast(dict[str, Any], statement).get("id"), str):
            node = cast(dict[str, Any], statement)
            for affect in cast(list[Any], node.get("affects", [])):
                if isinstance(affect, dict):
                    package = _key_from_ref(cast(dict[str, Any], affect).get("ref"), root)
                    if package:
                        conflicts.add(f"{node['id']}::{package}")
    return {key: value for key, value in decisions.items() if key not in conflicts}


def _parse(text: str) -> Any:
    parser = _Parser(text)
    value = parser.value(0)
    parser.ws()
    if parser.i != len(text):
        raise _SyntaxError("trailing data")
    return value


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
    if len(vulnerabilities) > MAX_STATEMENTS:
        raise ValueError("invalid vulnerabilities")
    root["vulnerabilities"] = vulnerabilities
    return root


class _Parser:
    def __init__(self, text: str) -> None:
        self.text, self.i = text, 0

    def ws(self) -> None:
        while self.i < len(self.text) and self.text[self.i] in " \t\r\n":
            self.i += 1

    def value(self, depth: int) -> Any:
        if depth > MAX_DEPTH:
            raise _SyntaxError("nesting is too deep")
        self.ws()
        if self.i >= len(self.text):
            raise _SyntaxError("unexpected end")
        c = self.text[self.i]
        if c == "{":
            return self.obj(depth)
        if c == "[":
            return self.array(depth)
        if c == '"':
            return self.string()
        for token, value in (("true", True), ("false", False), ("null", None)):
            if self.text.startswith(token, self.i):
                self.i += len(token)
                return value
        return self.number()

    def number(self) -> JsonNumber:
        start = self.i
        while self.i < len(self.text) and self.text[self.i] in "-+0123456789.eE":
            self.i += 1
        if start != self.i:
            raw = self.text[start : self.i]
            import re

            if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?", raw):
                return JsonNumber(raw)
        raise _SyntaxError("invalid JSON value")

    def obj(self, depth: int) -> dict[str, Any]:
        self.i += 1
        result: dict[str, Any] = {}
        self.ws()
        if self.take("}"):
            return result
        while True:
            self.ws()
            if self.i >= len(self.text) or self.text[self.i] != '"':
                raise _SyntaxError("expected object key")
            key = self.string()
            if key in result:
                raise _SyntaxError("duplicate object key")
            self.ws()
            if not self.take(":"):
                raise _SyntaxError("expected colon")
            result[key] = self.value(depth + 1)
            self.ws()
            if self.take("}"):
                return result
            if not self.take(","):
                raise _SyntaxError("expected comma")

    def array(self, depth: int) -> list[Any]:
        self.i += 1
        result: list[Any] = []
        self.ws()
        if self.take("]"):
            return result
        while True:
            result.append(self.value(depth + 1))
            self.ws()
            if self.take("]"):
                return result
            if not self.take(","):
                raise _SyntaxError("expected comma")

    def string(self) -> str:
        import json

        start = self.i
        self.i += 1
        escaped = False
        while self.i < len(self.text):
            char = self.text[self.i]
            self.i += 1
            if char == '"' and not escaped:
                try:
                    return json.loads(self.text[start : self.i])
                except ValueError:
                    raise _SyntaxError("invalid string") from None
            escaped = char == "\\" and not escaped
            if char != "\\":
                escaped = False
        raise _SyntaxError("unterminated string")

    def take(self, char: str) -> bool:
        if self.i < len(self.text) and self.text[self.i] == char:
            self.i += 1
            return True
        return False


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
