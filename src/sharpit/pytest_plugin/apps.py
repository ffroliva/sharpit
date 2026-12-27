"""Application loading and advisor assessment for the pytest adapter."""

from __future__ import annotations

import importlib
import inspect
import os
import sys
import sysconfig
from collections.abc import Callable, Sequence
from dataclasses import replace
from fnmatch import fnmatch
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from sharpit.engine.advisors.findings import AdvisorRun
from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.advisors.rules import Severity
from sharpit.engine.advisors.scan import mask
from sharpit.engine.collectors.restapi.rules import application_routes
from sharpit.engine.masking import Masker
from sharpit.engine.spi import ApiModel, ApiRouteInfo
from sharpit.engine.testsession.outcome import AUTODETECT, NO_APPLICATION
from sharpit.engine.testsession.sink import report_masker
from sharpit.fastapi.introspector import FastApiIntrospector, inspectable

__all__ = [
    "AUTODETECT",
    "DETECTED_BY",
    "DETECTED_FROM",
    "TEST_FILES",
    "advisor_assessors",
    "autodetect_apps",
    "bare_app_run",
    "no_app_run",
    "skip_reason",
    "load_app",
    "model_of",
    "run_advisors",
    "reconcile_workers",
    "select_app",
    "_load_app",
    "_model_of",
    "_run_advisors",
]


_HINT = "pass --sharpit-app module:attr"
_MISSING = object()
_NOT_FOUND = (
    "no application found among the modules the tests imported "
    "(conftest, test modules and installed packages are not searched)"
)
DETECTED_FROM = "detectedFrom"  # evidence key of an assessed run: its app was found in the imported modules
DETECTED_BY = "detectedBy"  # evidence key under xdist: the workers whose imports held the app
IMPORTS = "imports"
_UNINSPECTABLE = "application routes cannot be inspected"
_EXPECTED = "expected an app, a router or a zero-argument factory"
TEST_FILES = ("test_*.py", "*_test.py")  # pytest's python_files default


def skip_reason(names: Sequence[str], bare: str | None = None) -> str:
    """The one text for an autodetect skip: the report reason and the terminal line."""
    if bare is not None:
        return f"app {bare} has no application routes; rest-api skipped ({_HINT})"
    if names:
        return f"several apps found in the modules the tests imported ({', '.join(names)}); {_HINT}"
    return (
        f"{_NOT_FOUND}; rest-api skipped ({_HINT} to assess the same app on any selection; "
        "--sharpit-require-app makes a missing app an error instead of a skip)"
    )


def _classes(module: str, *names: str) -> frozenset[type]:
    found = sys.modules.get(module)
    if type(found) is not ModuleType:
        return frozenset()
    return frozenset(c for c in (vars(found).get(name) for name in names) if isinstance(c, type))


def _project_module(name: str, module: ModuleType, test_files: Sequence[str], skip_roots: tuple[str, ...]) -> bool:
    if name.partition(".")[0] == "sharpit" or name.rpartition(".")[2] == "conftest":
        return False
    file = vars(module).get("__file__")
    if not isinstance(file, str):
        return True  # built in memory: nothing says it is a library
    path = os.path.normcase(os.path.abspath(file))
    if {"site-packages", "dist-packages"} & set(Path(path).parts):
        return False
    base = os.path.basename(path)
    return not path.startswith(skip_roots) and not any(fnmatch(base, pattern) for pattern in test_files)


def _unwrap(app: object) -> list[int]:
    ids: list[int] = []
    for _ in range(16):  # middleware chains are short; the bound stops a cycle
        if app is None:
            break
        ids.append(id(app))
        try:
            app = vars(app).get("app")
        except TypeError:
            break
    return ids


def _mounted(app: object, mounts: frozenset[type]) -> list[int]:
    """Apps reachable through the candidate's Mount/Host routes (subclasses, middleware wrappers included)."""
    try:
        routes = list(cast("Any", app).routes)
    except Exception:  # noqa: BLE001 - introspection is defensive
        return []
    # shortcut: one route level; a mount nested inside a mounted app is not followed
    return [i for r in routes if not mounts.isdisjoint(type(r).__mro__) for i in _unwrap(getattr(r, "app", None))]


def autodetect_apps(test_files: Sequence[str] = TEST_FILES) -> tuple[tuple[str, object], ...]:
    """Flask/FastAPI/Starlette instances in loaded project-module globals; imports nothing, runs no module hook."""
    apps = (
        _classes("starlette.applications", "Starlette")
        | _classes("fastapi.applications", "FastAPI")
        | _classes("flask.app", "Flask")
        | _classes("flask.sansio.app", "Flask")
    )
    if not apps:
        return ()
    paths = sysconfig.get_paths()
    roots = tuple(os.path.normcase(os.path.abspath(paths[k])) for k in ("stdlib", "platstdlib") if k in paths)
    best: dict[int, tuple[tuple[int, str, int], str, object]] = {}
    for module_name, module in tuple(sys.modules.items()):
        if type(module) is not ModuleType or not _project_module(module_name, module, test_files, roots):
            continue
        for order, (attr, value) in enumerate(tuple(vars(module).items())):
            # type() and its MRO never run instance code; classes compare by identity
            if apps.isdisjoint(type(value).__mro__):
                continue
            key = (len(module_name), module_name, order)  # the same app gets the same name in every worker
            if id(value) not in best or key < best[id(value)][0]:
                best[id(value)] = (key, f"{module_name}:{attr}", value)
    mounts = _classes("starlette.routing", "Mount", "Host")
    mounted = {child for _, _, app in best.values() for child in _mounted(app, mounts)}
    return tuple(sorted(((n, v) for key, (_, n, v) in best.items() if key not in mounted), key=lambda c: c[0]))


def select_app(candidates: Sequence[tuple[str, object]]) -> tuple[str, object] | None:
    """Only a unique candidate is used (an explicit --sharpit-app never reaches autodetect)."""
    return candidates[0] if len(candidates) == 1 else None


def _marked(names: Sequence[str], require_app: bool, app: str | None = None, bare: str | None = None) -> AdvisorRun:
    if require_app and not names and bare is None:  # the contract text, with the basis appended
        return AdvisorRun("rest-api", "UNKNOWN", (), {AUTODETECT: True}, f"{NO_APPLICATION}; {_NOT_FOUND}", None)
    status = "UNKNOWN" if require_app else "SKIPPED"
    evidence = {AUTODETECT: True, **({DETECTED_FROM: IMPORTS} if app else {})}
    return AdvisorRun("rest-api", status, (), evidence, skip_reason(names, bare), app)


def no_app_run(names: Sequence[str], require_app: bool) -> AdvisorRun | None:
    """The rest-api run when autodetect chose no app; None when it chose one."""
    if len(names) == 1:
        return None
    return _marked(names, require_app)


def bare_app_run(name: str, require_app: bool) -> AdvisorRun:
    """An autodetected app with no application routes: skipped, not the install path's unknown."""
    return _marked((), require_app, app=name, bare=name)


def _placeholder(run: AdvisorRun) -> bool:
    return run.app is None and run.evidence.get(AUTODETECT) is True


def reconcile_workers(parts: Sequence[Any], names: Sequence[str], require_app: bool, snapshot: bool = False) -> None:
    """xdist controller: the union of worker candidates decides; an installed-app snapshot suppresses autodetect."""
    dropped = set(names) if snapshot or len(names) > 1 else set[str]()
    for part in parts:
        part.advisor_runs[:] = [r for r in part.advisor_runs if not _placeholder(r) and r.app not in dropped]
    _name_detecting_workers(parts)
    if snapshot or any(r.advisor == "rest-api" for part in parts for r in part.advisor_runs):
        return
    if parts and (run := no_app_run(names, require_app)) is not None:
        parts[0].advisor_runs.append(run)


def _name_detecting_workers(parts: Sequence[Any]) -> None:
    """Every kept run of an autodetected app lists the workers that found it (any one of them may be the merged run)."""
    seen = sorted(
        {p.worker for p in parts for r in p.advisor_runs if r.evidence.get(DETECTED_FROM) == IMPORTS},
        key=lambda worker: (len(worker), worker),  # gw2 before gw10
    )
    for part in parts:
        part.advisor_runs[:] = [
            replace(r, evidence={**r.evidence, DETECTED_BY: [*seen]}) if r.evidence.get(DETECTED_FROM) == IMPORTS else r
            for r in part.advisor_runs
        ]


def _signature(target: Callable[..., object]) -> inspect.Signature:
    """The call signature, annotations left unevaluated: only the parameters are read."""
    if sys.version_info >= (3, 14):  # deferred annotations (PEP 649): evaluating one may name a TYPE_CHECKING import
        from annotationlib import Format  # noqa: PLC0415 - Python 3.14+ only

        return inspect.signature(target, annotation_format=Format.FORWARDREF)
    return inspect.signature(target)


def _zero_argument_callable(target: object) -> bool:
    """Whether ``--sharpit-app`` names something to call for the app: it accepts no arguments and is no app itself.

    Accepting no arguments does not prove it is a factory; an object that cannot be told apart is not called.
    """
    if inspectable(target) or not callable(target):
        return False
    if inspect.getattr_static(target, "router", _MISSING) is not _MISSING:
        return False
    try:
        _signature(target).bind()
    except (TypeError, ValueError):  # it needs arguments, or its signature cannot be read
        return False
    return True


def _type_name(target: object) -> str:
    """``module.qualname`` of the object's class; a part that is not a plain string is ``?``, never formatted."""
    kind = type(target)
    try:
        parts = (type.__getattribute__(kind, "__module__"), type.__getattribute__(kind, "__qualname__"))
    except Exception:  # noqa: BLE001 - a host metaclass never breaks the report
        return "?"
    return ".".join(part if type(part) is str else "?" for part in parts)


def load_app(spec: str) -> tuple[str, object]:
    module_name, separator, attr = spec.partition(":")
    if not separator:
        raise ValueError("--sharpit-app must be MOD:ATTR")
    app = getattr(importlib.import_module(module_name), attr)
    return spec, app() if _zero_argument_callable(app) and not _is_flask_app(app) else app


def _is_flask_app(app: object) -> bool:
    return not (_classes("flask.app", "Flask") | _classes("flask.sansio.app", "Flask")).isdisjoint(type(app).__mro__)


def _app_model(app: object, masker: Masker | None = None) -> ApiModel | None:
    shown = (masker or report_masker()).mask_request_path
    if _is_flask_app(app):
        from sharpit.flask import FlaskIntrospector

        routes = FlaskIntrospector(app).routes()
        if routes is None:
            return None
        return ApiModel(
            tuple(ApiRouteInfo(r.methods, shown(r.path), r.handler, declared=r.path) for r in routes), (), ()
        )
    return FastApiIntrospector(app, shown=shown).api_model()


def model_of(app: object, masker: Masker | None = None) -> ApiModel:
    model = _app_model(app, masker)
    return model if model is not None else ApiModel((), (), ())


def _configured_models(
    state: Any, load_app: Callable[[str], tuple[str, object]] | None
) -> list[tuple[str, ApiModel]] | None:
    try:
        name, app = (load_app or _load_app)(state.options.app)
        if not _is_flask_app(app) and not inspectable(app):  # an empty model here would read as a confirmed-empty pass
            reason = mask(state.sink.masker, f"{_UNINSPECTABLE} ({_type_name(app)}); {_EXPECTED}")
            state.sink.facts.advisor_runs.append(AdvisorRun("rest-api", "UNKNOWN", (), {}, reason, state.options.app))
            return None
        model = _app_model(app, state.sink.masker)
        if model is None:
            state.sink.facts.advisor_runs.append(
                AdvisorRun(
                    "rest-api",
                    "UNKNOWN",
                    (),
                    {},
                    "application routes cannot be inspected (Flask URL map)",
                    name,
                )
            )
            return None
        return [(name, model)]
    except Exception as exc:  # noqa: BLE001
        state.sink.facts.advisor_runs.append(
            AdvisorRun(
                "rest-api",
                "UNKNOWN",
                (),
                {},
                f"application could not load ({type(exc).__name__})",
                state.options.app,
            )
        )
        return None


def _discovered_models(state: Any) -> list[tuple[str, ApiModel]] | None:
    candidates = autodetect_apps(getattr(state, "test_files", TEST_FILES))
    state.autodetected = [name for name, _ in candidates]
    chosen = select_app(candidates)
    if chosen is None:
        if (run := no_app_run(state.autodetected, state.options.require_app)) is not None:
            state.sink.facts.advisor_runs.append(run)
        return None
    model = _app_model(chosen[1], state.sink.masker)
    if model is None:
        state.sink.facts.advisor_runs.append(
            AdvisorRun(
                "rest-api",
                "UNKNOWN",
                (),
                {},
                "application routes cannot be inspected (Flask URL map)",
                chosen[0],
            )
        )
        return None
    if not application_routes(model.routes):
        state.sink.facts.advisor_runs.append(bare_app_run(chosen[0], state.options.require_app))
        return None
    return [(chosen[0], model)]


def _models_to_assess(
    state: Any, load_app: Callable[[str], tuple[str, object]] | None
) -> list[tuple[str, ApiModel]] | None:
    models = state.sink.app_snapshots()
    if state.options.app:
        return _configured_models(state, load_app)
    return models or _discovered_models(state)


def _assessor(module: str) -> Callable[..., AdvisorRun] | None:
    try:
        return importlib.import_module(module).assess
    except ModuleNotFoundError as exc:
        if exc.name and f"{module}.".startswith(f"{exc.name}."):
            return None  # the advisor ships no pytest assessment (yet); any other missing module is a real error
        raise


def advisor_assessors() -> list[tuple[str, Callable[..., AdvisorRun]]]:
    """Each implemented advisor's pytest assessment: the ``assess`` of the module its registry row names."""
    found = ((spec.id, _assessor(spec.assess)) for spec in ADVISORS if spec.implemented and spec.assess)
    return [(advisor, assess) for advisor, assess in found if assess is not None]


def run_advisors(
    state: Any,
    *,
    load_app: Callable[[str], tuple[str, object]] | None = None,
    assess_fn: Callable[..., AdvisorRun] | None = None,
) -> None:
    if not state.options.advisors:
        return
    models = _models_to_assess(state, load_app)
    if models is None:
        return
    detected = getattr(state, "autodetected", None) or ()
    for name, model in models:
        if not application_routes(model.routes) and not state.options.app:
            state.sink.facts.advisor_runs.append(
                AdvisorRun("rest-api", "UNKNOWN", (), {}, "no routes seen after install", name)
            )
        else:
            state.sink.facts.advisor_runs.extend(_assess_model(state, name, model, assess_fn, name in detected))


def _assess_model(
    state: Any, name: str, model: Any, assess_fn: Callable[..., AdvisorRun] | None, autodetected: bool
) -> list[AdvisorRun]:
    """Every implemented advisor's run on one app; an app found through the tests' imports says so."""
    runs: list[AdvisorRun] = []
    for advisor, discovered in advisor_assessors():
        run = (assess_fn if assess_fn and advisor == "rest-api" else discovered)(
            model,
            state.sink.masker,
            fail_on=cast("Severity", state.options.fail_on),
            app=name,
            dismissed=state.dismissed,
            **_assessment_options(state),
        )
        if autodetected:  # found through the tests' imports, not named by --sharpit-app or install()
            run = replace(run, evidence={**run.evidence, DETECTED_FROM: IMPORTS})
        runs.append(run)
    return runs


def _assessment_options(state: Any) -> dict[str, Any]:
    options: dict[str, Any] = {}
    pairs: set[tuple[str, str]] = getattr(state, "dismissed_pairs", set())
    if pairs:
        options["dismissed_pairs"] = pairs
    baseline: dict[str, int | None] | None = getattr(state, "baseline_observed", None)
    if baseline is not None:
        options["baseline"] = baseline
    settings = getattr(state, "settings", None)
    if settings is not None:
        options.update(
            extra_action_words=settings.rest_api_naming_extra_action_words,
            ignored_words=settings.rest_api_naming_ignored_words,
            naming_configuration_warnings=tuple(
                warning
                for warning in settings.warnings
                if warning.startswith(
                    (
                        "Ignoring invalid SHARPIT_REST_API_NAMING_EXTRA_ACTION_WORDS value",
                        "Ignoring invalid SHARPIT_REST_API_NAMING_IGNORED_WORDS value",
                    )
                )
            ),
        )
    return options


_load_app = load_app
_model_of = model_of
_run_advisors = run_advisors
