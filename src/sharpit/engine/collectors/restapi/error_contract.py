"""REST API error-contract catalogue built from exception-handler declarations."""

from __future__ import annotations

import ast
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sharpit.engine.appsource import ModuleInfo, SourceIndex
from sharpit.engine.collectors.restapi.rules_common import FRAMEWORK_MODULES
from sharpit.engine.paging import paged
from sharpit.engine.spi import ApiModel, ErrorHandlerInfo

DEFAULT_MAX_ENTRIES = 500
_FRAMEWORK_MAPPED_EXCEPTIONS = frozenset(
    {"starlette.exceptions.HTTPException", "fastapi.exceptions.RequestValidationError"}
)


@dataclass(frozen=True)
class ErrorContractEntry:
    id: str
    exception_type: str
    exception_simple_name: str
    component: str
    component_simple_name: str
    method: str
    source: str
    scope: str
    scope_target: str | None
    precedence: int
    precedence_source: str
    status: str | None
    status_source: str
    body_category: str
    body_type: str | None
    produces: tuple[str, ...]
    retry_after: bool | None = False  # a literal Retry-After header; None: headers built at runtime; not in the DTO
    exception_mro: tuple[str, ...] = ()
    framework_mapped: bool = False

    def dto(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "exceptionType": self.exception_type,
            "exceptionSimpleName": self.exception_simple_name,
            "component": self.component,
            "componentSimpleName": self.component_simple_name,
            "method": self.method,
            "source": self.source,
            "scope": self.scope,
            "scopeTarget": self.scope_target,
            "precedence": self.precedence,
            "precedenceSource": self.precedence_source,
            "status": self.status,
            "statusSource": self.status_source,
            "bodyCategory": self.body_category,
            "bodyType": self.body_type,
            "produces": list(self.produces),
        }


def _simple(name: str) -> str:
    return name.rpartition(".")[2]


def _split_handler(handler: str, index: SourceIndex | None) -> tuple[str, str]:
    if index is not None:
        module = next(
            (name for name in sorted(index.modules, key=len, reverse=True) if handler.startswith(name + ".")), None
        )
        if module is not None:
            return module, handler[len(module) + 1 :]
    return handler.rpartition(".")[0], handler.rpartition(".")[2]


def _handler_node(
    handler: str, index: SourceIndex | None
) -> tuple[ModuleInfo | None, ast.FunctionDef | ast.AsyncFunctionDef | None]:
    if index is None:
        return None, None
    module_name, qualname = _split_handler(handler, index)
    module = index.modules.get(module_name)
    if module is None:
        return None, None
    parts = [p for p in qualname.split(".") if p != "<locals>"]
    body = module.tree.body
    node = None
    for part in parts:
        node = next(
            (
                item
                for item in body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and item.name == part
            ),
            None,
        )
        if node is None:
            break
        body = node.body
    if isinstance(node, ast.ClassDef):
        node = None
    return module, node


_RESPONSES = frozenset({"JSONResponse", "Response", "PlainTextResponse"})


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _dict_category(value: ast.Dict) -> str:
    keys = {key.value for key in value.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    return "PROBLEM_DETAIL" if {"type", "title", "status"} <= keys else "CUSTOM_OBJECT"


def _body(value: ast.expr) -> tuple[str, str | None]:
    if not isinstance(value, ast.Call):
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return "STRING", "str"
        if isinstance(value, ast.Dict):
            return _dict_category(value), "dict"
        return "DYNAMIC", None
    name = _call_name(value.func)
    keywords = {keyword.arg: keyword.value for keyword in value.keywords if keyword.arg}
    content = keywords.get("content") or (value.args[0] if value.args else None)
    if name == "JSONResponse" and isinstance(content, ast.Dict):
        return _dict_category(content), "dict"
    if name == "PlainTextResponse" or isinstance(content, ast.Constant) and isinstance(content.value, str):
        return "STRING", "str"
    if name == "Response" and content is None:
        return "EMPTY", None
    return "DYNAMIC", None


def _status(value: ast.expr, current: str | None, source: str) -> tuple[str | None, str]:
    if not isinstance(value, ast.Call):
        return current, source
    declared = next((keyword.value for keyword in value.keywords if keyword.arg == "status_code"), None)
    if declared is None and _call_name(value.func) in _RESPONSES and len(value.args) > 1:
        declared = value.args[1]
    if isinstance(declared, ast.Constant) and type(declared.value) is int:
        return str(declared.value), "ANNOTATION"
    return (None, "DYNAMIC") if declared is not None else (current, source)


def _retry_after(value: ast.expr) -> bool | None:
    """True for a literal ``Retry-After`` header key, None when the headers are built at runtime, else False."""
    if not isinstance(value, ast.Call):
        return False
    headers = next((keyword.value for keyword in value.keywords if keyword.arg == "headers"), None)
    if headers is None and _call_name(value.func) in _RESPONSES and len(value.args) > 2:
        headers = value.args[2]
    if headers is None:
        return False
    if not isinstance(headers, ast.Dict):  # a name or a call
        return None
    literal = [
        key.value.lower() for key in headers.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]
    if "retry-after" in literal:
        return True
    return None if len(literal) < len(headers.keys) else False  # a ``**spread`` or computed key may carry it


def _declaration(
    info: ErrorHandlerInfo, index: SourceIndex | None
) -> tuple[str | None, str, str, str | None, bool | None]:
    if getattr(info, "is_partial", False):
        return None, "UNRESOLVED", "UNRESOLVED", None, False
    _, function = _handler_node(info.handler, index)
    status = str(info.key_status) if info.key_status is not None else None
    status_source = "ANNOTATION" if status is not None else "UNRESOLVED"  # BootUI: no visible status is UNRESOLVED
    if function is None:
        return status, status_source, "UNRESOLVED", None, False
    category, body_type = "UNRESOLVED", None
    returns = [node.value for node in ast.walk(function) if isinstance(node, ast.Return) and node.value is not None]
    statuses = {_status(value, status, status_source) for value in returns}
    retries = {_retry_after(value) for value in returns}
    for value in returns:
        category, body_type = _body(value)
        if category != "DYNAMIC" or isinstance(value, ast.Call):
            break
    if len(statuses) > 1:  # branches that disagree are unknown, whatever their order
        status, status_source = None, "DYNAMIC"
    elif statuses:
        status, status_source = statuses.pop()
    retry_after: bool | None = False  # no Retry-After seen
    if retries:
        retry_after = retries.pop() if len(retries) == 1 else None  # branches that disagree are unknown
    return status, status_source, category, body_type, retry_after


def _scope_rank(scope: str) -> int:
    return 1 if scope == "SCOPED" else 2


def _rank_group(
    candidates: list[tuple[ErrorHandlerInfo, str, str, str]],
    index: SourceIndex | None,
) -> list[ErrorContractEntry]:
    ordered = sorted(
        candidates,
        key=lambda c: (_scope_rank(c[0].scope), c[2], c[3]),
    )
    ranked: list[ErrorContractEntry] = []
    i = 0
    while i < len(ordered):
        end = i + 1
        while end < len(ordered) and _scope_rank(ordered[i][0].scope) == _scope_rank(ordered[end][0].scope):
            end += 1
        rank = i + 1
        for pos in range(i, end):
            info, exception_type, component, method = ordered[pos]
            status, status_source, category, body_type, retry_after = _declaration(info, index)
            ranked.append(
                ErrorContractEntry(
                    f"{component}#{method}({exception_type})",
                    exception_type,
                    _simple(exception_type),
                    component,
                    _simple(component),
                    method,
                    "STARLETTE_EXCEPTION_HANDLER",
                    info.scope,
                    info.scope_target,
                    rank,
                    "DEFAULT",
                    status,
                    status_source,
                    category,
                    body_type,
                    (),
                    retry_after,
                    getattr(info, "key_mro", ()) or ((exception_type,) if info.key_type is not None else ()),
                    any(name in _FRAMEWORK_MAPPED_EXCEPTIONS for name in getattr(info, "key_mro", ())),
                )
            )
        i = end
    return ranked


def index_for_handlers(handlers: Sequence[ErrorHandlerInfo]) -> SourceIndex:
    """Build a minimal SourceIndex from the modules defining each handler, read from disk."""
    modules: dict[str, ModuleInfo] = {}
    for info in handlers:
        mod_name = _loaded_module_of(info.handler)
        if mod_name is not None and mod_name not in modules:
            parsed = _parsed_module(mod_name)
            if parsed is not None:
                modules[mod_name] = parsed
    return SourceIndex(modules=modules)


def _loaded_module_of(handler: str) -> str | None:
    """The longest dotted prefix of ``handler`` that is an already-imported module (nothing is imported here)."""
    parts = handler.split(".")
    return next((name for i in range(len(parts), 0, -1) if (name := ".".join(parts[:i])) in sys.modules), None)


def _parsed_module(mod_name: str) -> ModuleInfo | None:
    filename = getattr(sys.modules[mod_name], "__file__", None)
    if not (isinstance(filename, str) and filename.endswith(".py")):
        return None
    try:
        return ModuleInfo(mod_name, Path(filename), ast.parse(Path(filename).read_text("utf-8")), (), ())
    except (OSError, SyntaxError, ValueError):
        return None


def entries(model: ApiModel, index: SourceIndex | None = None) -> list[ErrorContractEntry]:
    """One sorted entry per declared key, with all handler details derived from source AST only."""
    if index is None:
        index = index_for_handlers(model.error_handlers)
    by_exception: dict[str, list[tuple[ErrorHandlerInfo, str, str, str]]] = {}
    for info in model.error_handlers:
        component, method = _split_handler(info.handler, index)
        if component.split(".", 1)[0] in FRAMEWORK_MODULES:
            continue
        exception_type = info.key_type or (f"status={info.key_status}" if info.key_status is not None else "unknown")
        by_exception.setdefault(exception_type, []).append((info, exception_type, component, method))
    result: list[ErrorContractEntry] = []
    for group in by_exception.values():
        result.extend(_rank_group(group, index))
    result.sort(
        key=lambda entry: (
            entry.exception_simple_name,
            entry.exception_type,
            entry.precedence,
            entry.component,
            entry.method,
        )
    )
    return result


def error_contract_report(
    model: ApiModel, index: SourceIndex | None, q: str | None, offset: int, limit: int | None
) -> dict[str, Any]:
    """Return the BootUI-shaped bounded catalogue and a server-side filtered page."""
    all_entries = entries(model, index)
    truncated = len(all_entries) > DEFAULT_MAX_ENTRIES
    bounded = all_entries[:DEFAULT_MAX_ENTRIES]
    page, metadata = paged(
        bounded,
        q,
        offset,
        limit,
        lambda entry: (
            entry.exception_type,
            entry.component,
            entry.method,
            entry.status,
            entry.scope,
            entry.body_category,
            entry.body_type,
            ", ".join(entry.produces),
        ),
    )
    return {
        "available": True,
        "unavailableReason": None,
        "total": len(bounded),
        "handlerCount": len({f"{entry.component}#{entry.method}" for entry in bounded}),
        "componentCount": len({entry.component for entry in bounded}),
        "exceptionTypeCount": len({entry.exception_type for entry in bounded}),
        "truncated": truncated,
        "maxEntries": DEFAULT_MAX_ENTRIES,
        "entries": [entry.dto() for entry in page],
        "page": metadata,
        "limitations": list(index.limitations) if index is not None else [],
    }
