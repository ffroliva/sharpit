"""``FastApiIntrospector.security_model()``: a static read of middleware and dependency trees, nothing called."""

from __future__ import annotations

import threading
import uuid
from typing import Annotated, Any, cast

import fastapi.params
import fastapi.routing
import pytest
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader, OAuth2PasswordBearer
from fastapi.security.base import SecurityBase
from starlette.applications import Starlette
from starlette.authentication import AuthCredentials, AuthenticationBackend, SimpleUser
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.routing import BaseRoute, Match, Mount
from starlette.testclient import TestClient

from fastapi import APIRouter, Depends, FastAPI, Security
from sharpit import install
from sharpit.engine.collectors.appsecurity import explain
from sharpit.fastapi.introspector import FastApiIntrospector

BEARER = "fastapi.security.oauth2.OAuth2PasswordBearer"
API_KEY = "fastapi.security.api_key.APIKeyHeader"


class TokenBackend(AuthenticationBackend):
    async def authenticate(self, conn: Any) -> tuple[AuthCredentials, SimpleUser] | None:
        pytest.fail("an authentication backend was called")


class TrapScheme(SecurityBase):
    """A user scheme whose call and ``auto_error`` property both fail the test if touched."""

    def __init__(self) -> None:
        self.model = None  # pyright: ignore[reportAttributeAccessIssue]
        self.scheme_name = "trap"

    @property
    def auto_error(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        pytest.fail("a user property was read")

    async def __call__(self) -> str:
        pytest.fail("a security scheme was called")


def _rows(app: object) -> list[tuple[str, tuple[str, ...], tuple[tuple[str, bool, tuple[str, ...]], ...]]]:
    model = FastApiIntrospector(app, "/sharpit").security_model()
    return [(r.path, r.methods, tuple((s.type_name, s.auto_error, s.scopes) for s in r.schemes)) for r in model.routes]


def test_get_never_calls_dependencies():
    def leaf() -> str:
        pytest.fail("a dependency was called")

    def middle(value: str = Depends(leaf), token: str = Depends(TrapScheme())) -> str:
        pytest.fail("a dependency was called")

    app = FastAPI()

    @app.get("/items")
    def items(user: str = Depends(middle)) -> str:  # pyright: ignore[reportUnusedFunction]
        pytest.fail("an endpoint was called")

    trap = f"{__name__}.TrapScheme"
    assert _rows(app) == [("/items", ("GET",), ((trap, True, ()),))]


def test_scheme_found_in_nested_dependency():
    oauth2 = OAuth2PasswordBearer(tokenUrl="token")

    def current_user(token: str = Depends(oauth2)) -> str:
        return token

    def active_user(user: str = Depends(current_user)) -> str:
        return user

    app = FastAPI()

    @app.get("/me")
    def me(user: str = Depends(active_user)) -> str:  # pyright: ignore[reportUnusedFunction]
        return user

    @app.get("/open")
    def open_(key: str | None = Depends(APIKeyHeader(name="x-key", auto_error=False))) -> str:  # pyright: ignore[reportUnusedFunction]
        return "ok"

    assert _rows(app) == [("/me", ("GET",), ((BEARER, True, ()),)), ("/open", ("GET",), ((API_KEY, False, ()),))]


def test_security_scopes_read():
    oauth2 = OAuth2PasswordBearer(tokenUrl="token", scopes={"admin": "", "read": ""})

    def current_user(token: str = Depends(oauth2)) -> str:
        return token

    app = FastAPI()

    @app.delete("/items/{item_id}")
    def delete(item_id: int, user: str = Security(current_user, scopes=["read", "admin"])) -> str:  # pyright: ignore[reportUnusedFunction]
        return user

    assert _rows(app) == [("/items/{item_id}", ("DELETE",), ((BEARER, True, ("admin", "read")),))]


def test_route_level_dependency_without_scheme_is_unknown():
    def verify_header() -> None:
        pytest.fail("a dependency was called")

    def get_db() -> str:
        return "db"

    router = APIRouter(dependencies=[Depends(verify_header)])

    @router.get("/guarded")
    def guarded(db: str = Depends(get_db)) -> str:  # pyright: ignore[reportUnusedFunction]
        return db

    app = FastAPI()
    app.include_router(router)

    @app.get("/plain")
    def plain(db: str = Depends(get_db)) -> str:  # pyright: ignore[reportUnusedFunction]
        return db

    model = FastApiIntrospector(app).security_model()
    assert [(r.path, r.unknown_dependency) for r in model.routes] == [("/guarded", True), ("/plain", False)]


@pytest.mark.skipif(not hasattr(fastapi.params, "Dependency"), reason="FastAPI < 0.167 takes Depends() items only")
def test_annotated_dependency_of_an_included_router_guards_its_routes():
    oauth2 = OAuth2PasswordBearer(tokenUrl="token")
    router = APIRouter()

    @router.get("/items")
    def items() -> str:  # pyright: ignore[reportUnusedFunction]
        return "items"

    def app_with(dependency: Any) -> FastAPI:
        app = FastAPI()
        app.include_router(router, dependencies=[dependency])
        return app

    annotated = app_with(Annotated[str, Depends(oauth2)])
    assert TestClient(annotated).get("/items").status_code == 401  # FastAPI enforces it
    assert _rows(annotated) == [("/items", ("GET",), ((BEARER, True, ()),))]
    assert _rows(annotated) == _rows(app_with(Depends(oauth2)))
    beans = {p.name for p in FastApiIntrospector(annotated).providers()}
    assert "fastapi.security.oauth2:OAuth2PasswordBearer" in beans


def _verdict(app: FastAPI, path: str) -> tuple[str, list[str], bool]:
    result = explain(FastApiIntrospector(app, "/sharpit").security_model(), "GET", path, "/sharpit")
    return result["rule"], result["roles"], result["bestEffort"]


def test_scopes_of_an_included_router_dependency_are_required_roles():
    router = APIRouter()
    router.get("/items")(lambda: "items")
    app = FastAPI()
    app.include_router(router, dependencies=[Security(OAuth2PasswordBearer(tokenUrl="token"), scopes=["admin"])])
    assert _verdict(app, "/items") == ("hasAuthority", ["admin"], False)


@pytest.mark.skipif(not hasattr(fastapi.params, "Dependency"), reason="FastAPI < 0.167 takes Depends() items only")
def test_scopes_of_an_annotated_router_dependency_are_required_roles():
    router = APIRouter()
    router.get("/items")(lambda: "items")
    guard = Annotated[str, Security(OAuth2PasswordBearer(tokenUrl="token"), scopes=["admin"])]
    app = FastAPI()
    app.include_router(router, dependencies=[cast(Any, guard)])
    assert _verdict(app, "/items") == ("hasAuthority", ["admin"], False)


OVERRIDE_SCHEME = OAuth2PasswordBearer(tokenUrl="token")


def _current_user(token: str = Depends(OVERRIDE_SCHEME)) -> str:
    return token


def _unrelated() -> str:
    return "db"


def _guarded_app() -> FastAPI:
    """One scheme on a route, behind a user dependency, and on an included router."""
    app = FastAPI()
    app.get("/scheme", dependencies=[Depends(OVERRIDE_SCHEME)])(lambda: "s")
    app.get("/nested", dependencies=[Depends(_current_user)])(lambda: "n")
    app.get("/other", dependencies=[Depends(APIKeyHeader(name="x-key"))])(lambda: "o")
    router = APIRouter()
    router.get("/included")(lambda: "i")
    app.include_router(router, dependencies=[Depends(_current_user)])
    return app


CERTAIN = ("authenticated", [], False)
UNKNOWN = ("unknown", [], True)


@pytest.mark.parametrize(
    ("overridden", "open_paths"),
    [
        (OVERRIDE_SCHEME, {"/scheme", "/nested", "/included"}),
        (_current_user, {"/nested", "/included"}),
        (_unrelated, set[str]()),
    ],
    ids=["scheme", "dependency-with-the-scheme", "unrelated"],
)
def test_overridden_guard_is_never_certain(overridden: Any, open_paths: set[str]):
    app = _guarded_app()
    app.dependency_overrides[overridden] = lambda: "test-user"
    client = TestClient(app)
    for path in ("/scheme", "/nested", "/included", "/other"):
        is_open = client.get(path).status_code == 200  # what the application really answers
        assert is_open == (path in open_paths)
        assert _verdict(app, path) == (UNKNOWN if is_open else CERTAIN)


def test_override_is_never_called_by_the_report():
    app = _guarded_app()
    app.dependency_overrides[OVERRIDE_SCHEME] = lambda: pytest.fail("an override was called")
    assert _verdict(app, "/scheme") == UNKNOWN


def test_guard_beside_an_overridden_one_still_requires_authentication():
    app = FastAPI()
    guards = [Depends(OVERRIDE_SCHEME), Depends(APIKeyHeader(name="x-key"))]
    app.get("/both", dependencies=guards)(lambda: "b")
    app.dependency_overrides[OVERRIDE_SCHEME] = lambda: "test-user"
    assert TestClient(app).get("/both").status_code in (401, 403)
    assert _verdict(app, "/both") == ("authenticated", [], True)


def test_middleware_and_backend_types_read():
    app = FastAPI()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["internal.example.test"])
    app.add_middleware(CORSMiddleware, allow_origins=["https://example.test"])
    app.add_middleware(AuthenticationMiddleware, backend=TokenBackend())
    model = FastApiIntrospector(app).security_model()
    assert [c.middleware for c in model.chains] == [
        (
            "starlette.middleware.authentication.AuthenticationMiddleware",
            "starlette.middleware.cors.CORSMiddleware",
            "starlette.middleware.trustedhost.TrustedHostMiddleware",
        )
    ]
    assert model.auth_backends == (f"{__name__}.TokenBackend",)


def test_mounted_sub_app_middleware_is_its_own_chain():
    admin = FastAPI()
    admin.add_middleware(GZipMiddleware)

    @admin.get("/users")
    def users() -> str:  # pyright: ignore[reportUnusedFunction]
        return "u"

    app = FastAPI()
    app.mount("/admin", admin)

    @app.get("/")
    def root() -> str:  # pyright: ignore[reportUnusedFunction]
        return "r"

    model = FastApiIntrospector(app).security_model()
    assert [(c.prefix, c.middleware) for c in model.chains] == [
        (None, ()),
        ("/admin", ("starlette.middleware.gzip.GZipMiddleware",)),
    ]
    assert [(r.path, r.chain) for r in model.routes] == [("/admin/users", 1), ("/", 0)]


def test_sharpit_mount_hidden():
    # ported: SpringSecurityControllerTests.bootUiSecurityChainsAreHiddenByDefault
    app = FastAPI()

    @app.get("/items")
    def items() -> str:  # pyright: ignore[reportUnusedFunction]
        return "i"

    install(app, enabled="ON", show_banner=False, config_scan=False)
    model = FastApiIntrospector(app, "/sharpit").security_model()
    assert [r.path for r in model.routes] == ["/items"]
    assert [m for c in model.chains for m in c.middleware if m.startswith("sharpit.")] == []


def test_plain_starlette_app_not_present():
    # ported: SpringSecurityControllerTests.absentFilterChainProxyReturnsDisabledReport
    model = FastApiIntrospector(Starlette()).security_model()
    assert model.present is False
    assert model.limitations == ("FastAPI security dependencies are not available: the app is not a FastAPI app",)


class _DriftedDependant:
    @property
    def dependencies(self) -> list[object]:
        raise RuntimeError("internals moved")


def test_internals_drift_degrades():
    app = FastAPI()

    @app.get("/items")
    def items() -> str:  # pyright: ignore[reportUnusedFunction]
        return "i"

    route = next(r for r in app.routes if isinstance(r, APIRoute))
    route.dependant = _DriftedDependant()  # pyright: ignore[reportAttributeAccessIssue]
    model = FastApiIntrospector(app).security_model()
    assert [(r.path, r.opaque) for r in model.routes] == [("/items", True)]
    assert model.limitations == ("Route /items could not be inspected (RuntimeError).",)


CORS = "starlette.middleware.cors.CORSMiddleware"
GZIP = "starlette.middleware.gzip.GZipMiddleware"
TRUSTED = "starlette.middleware.trustedhost.TrustedHostMiddleware"


class TrapRoute(BaseRoute):
    """A custom route class: every property read and method call on it is recorded."""

    def __init__(self) -> None:
        self.touched: list[str] = []

    @property
    def path(self) -> str:
        self.touched.append("path")
        return "/trap"

    @property
    def endpoint(self) -> object:
        self.touched.append("endpoint")
        return None

    @property
    def methods(self) -> set[str]:
        self.touched.append("methods")
        return {"GET"}

    def effective_candidates(self) -> list[object]:
        self.touched.append("effective_candidates")
        return []

    def effective_low_priority_routes(self) -> list[object]:
        self.touched.append("effective_low_priority_routes")
        return []

    def matches(self, scope: Any) -> tuple[Match, dict[str, Any]]:
        self.touched.append("matches")
        return Match.NONE, {}


def test_custom_route_class_is_never_read_or_called():
    trap = TrapRoute()
    app = FastAPI()
    app.router.routes.append(trap)
    FastApiIntrospector(app).security_model()
    assert trap.touched == []


def test_custom_route_class_is_unknown():
    app = FastAPI()
    app.router.routes.append(TrapRoute())
    model = FastApiIntrospector(app).security_model()
    assert [(r.opaque, r.path_regex) for r in model.routes] == [(True, None)]


def test_route_chain_is_every_enclosing_stack():
    def endpoint() -> str:
        return "x"

    inner = FastAPI()
    inner.add_middleware(GZipMiddleware)
    inner.get("/x")(endpoint)
    outer = FastAPI()
    outer.add_middleware(TrustedHostMiddleware, allowed_hosts=["a.example.test"])
    outer.mount("/inner", inner)
    outer.get("/y")(endpoint)
    by_host = FastAPI()
    by_host.add_middleware(GZipMiddleware)
    by_host.get("/h")(endpoint)
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=["https://example.test"])
    app.mount("/outer", outer)
    app.router.routes.append(Mount("/m", routes=[APIRoute("/z", endpoint)], middleware=[Middleware(GZipMiddleware)]))
    app.host("api.example.test", by_host)
    app.get("/outer/late")(endpoint)  # after the mount, at the top level: only the app's own stack wraps it
    model = FastApiIntrospector(app).security_model()
    stacks = {r.path: model.chains[r.chain].middleware for r in model.routes}
    assert stacks == {
        "/outer/inner/x": (CORS, TRUSTED, GZIP),
        "/outer/y": (CORS, TRUSTED),
        "/m/z": (CORS, GZIP),
        "/h": (CORS, GZIP),
        "/outer/late": (CORS,),
    }


def test_unexpandable_include_router_limitation_says_so():
    lazy = getattr(fastapi.routing, "_IncludedRouter", None)
    if lazy is None:
        pytest.skip("this FastAPI includes routers eagerly")
    router = APIRouter()
    router.get("/a")(lambda: "a")
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    included = next(r for r in app.router.routes if type(r) is lazy)
    included.original_router = object()  # pyright: ignore[reportAttributeAccessIssue]
    model = FastApiIntrospector(app).security_model()
    assert model.limitations == ("Included router at /v1 could not be expanded.",)


def _scoped_app() -> FastAPI:
    oauth2 = OAuth2PasswordBearer(tokenUrl="token", scopes={"read": "r", "admin": "a"})

    def user(token: str = Security(oauth2, scopes=["read"])) -> str:
        pytest.fail("a dependency was called")

    app = FastAPI()

    @app.get("/a")
    def a(u: str = Security(user, scopes=["admin"])) -> str:  # pyright: ignore[reportUnusedFunction]
        return u

    return app


def test_apiroute_in_plain_starlette_subapp_is_unknown():
    router = APIRouter()
    router.get("/secret")(lambda: "s")
    app = FastAPI()
    app.mount("/sub", Starlette(routes=router.routes, middleware=[Middleware(GZipMiddleware)]))
    model = FastApiIntrospector(app, "/sharpit").security_model()
    assert [(r.path, r.opaque) for r in model.routes] == [("/sub/secret", True)]


async def _legacy_asgi(scope: Any, receive: Any, send: Any) -> None:
    pytest.fail("a mounted application was called")


@pytest.mark.parametrize(
    "mount",
    [
        lambda: Mount("/legacy", app=_legacy_asgi, middleware=[Middleware(GZipMiddleware)]),
        lambda: Mount("/legacy", app=GZipMiddleware(Starlette())),
    ],
    ids=["mount-middleware", "wrapped-starlette-app"],
)
def test_opaque_sub_app_behind_middleware_is_unknown_on_its_own_chain(mount: Any):
    # council R-fastapi-security (Gemini, high): the wrapper's ``starlette.`` name made the mount framework code
    app = FastAPI()
    app.router.routes.append(mount())
    model = FastApiIntrospector(app, "/sharpit").security_model()
    rows = [(r.path, r.opaque, r.chain) for r in model.routes if r.path.startswith("/legacy")]
    assert rows == [("/legacy/{path}", True, 1)]
    assert "Mounted application at /legacy has no inspectable routes." in model.limitations


def test_opaque_mount_inside_sub_app_is_explained():
    admin = FastAPI()
    admin.get("/users")(lambda: "u")
    admin.mount("/legacy", _legacy_asgi)
    app = FastAPI()
    app.mount("/admin", admin)
    result = explain(FastApiIntrospector(app, "/sharpit").security_model(), "GET", "/admin/legacy/x", "/sharpit")
    assert result["pattern"] == "/admin/legacy/{path}"


class _PosingAsFastAPI:
    @property
    def __class__(self) -> type:  # pyright: ignore[reportIncompatibleMethodOverride]  # isinstance() reads it
        return FastAPI


def test_object_posing_as_fastapi_is_not_present():
    # council R-fastapi-security #5: isinstance() read a user ``__class__``
    assert FastApiIntrospector(_PosingAsFastAPI()).security_model().present is False


def test_route_two_mounts_deep_is_explained():
    # found in fix round 1: each mount's pattern is matched against the path its parent left, as Starlette does
    inner = FastAPI()
    inner.get("/c")(lambda: "c")
    middle = FastAPI()
    middle.mount("/b", inner)
    app = FastAPI()
    app.mount("/a", middle)
    result = explain(FastApiIntrospector(app, "/sharpit").security_model(), "GET", "/a/b/c", "/sharpit")
    assert result["pattern"] == "/a/b/c"


def test_mount_without_middleware_keeps_its_parent_chain():
    # council round 2 (Claude #7): a mount adding no middleware took the chain appended last (a sibling's)
    from starlette.staticfiles import StaticFiles

    api = FastAPI()
    api.get("/ping")(lambda: "p")
    app = FastAPI()
    app.router.routes.append(Mount("/legacy", app=_legacy_asgi, middleware=[Middleware(GZipMiddleware)]))
    app.mount("/api", api)
    app.mount("/static", StaticFiles(directory="unused", check_dir=False))
    model = FastApiIntrospector(app, "/sharpit").security_model()
    rows = [(r.path, r.chain) for r in model.routes if not r.path.startswith("/legacy")]
    assert rows == [("/api/ping", 0), ("/static/{path}", 0)]
    assert explain(model, "GET", "/static/x", "/sharpit")["filters"] == []


def test_mount_nested_in_a_middleware_mount_keeps_that_middleware():
    # council round 3 (Claude #9): the walk stopped at the mount's middleware wrapper, so nested mounts fell to chain 0
    inner = FastAPI()
    inner.get("/x")(lambda: "x")
    outer = FastAPI()
    outer.mount("/inner", inner)
    app = FastAPI()
    app.router.routes.append(Mount("/a", app=outer, middleware=[Middleware(GZipMiddleware)]))
    model = FastApiIntrospector(app, "/sharpit").security_model()
    [row] = [r for r in model.routes if r.path == "/a/inner/x"]
    assert model.chains[row.chain].middleware == ("starlette.middleware.gzip.GZipMiddleware",)
    assert explain(model, "GET", "/a/inner/x", "/sharpit")["filters"] == ["GZipMiddleware"]


def test_scopes_read_at_the_installed_fastapi():
    # fix round 4: holds on both CI legs (0.115 ``security_scopes``, >= 0.120 ``own_oauth_scopes``) without a simulation
    assert _rows(_scoped_app()) == [("/a", ("GET",), ((BEARER, True, ("admin", "read")),))]


def test_https_only_false_flag_is_read_from_keyword_only():
    secret = uuid.uuid4().hex * 2

    def read(**options: Any) -> tuple[tuple[str, ...], str]:
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key=secret, **options)
        facts = FastApiIntrospector(app).security_facts()
        (session,) = [item for item in facts.middleware if item.name.endswith("SessionMiddleware")]
        return session.flags, repr(facts)

    explicit, shown = read(https_only=False)
    absent, _ = read()
    secure, _ = read(https_only=True)
    lax, _ = read(https_only=False, same_site="lax")

    assert "https_only_false" in explicit  # only a keyword passed as False is an explicit false
    assert "https_only" not in explicit
    assert "https_only_false" not in absent  # Starlette's default is not an explicit false
    assert "https_only_false" not in secure
    assert "https_only" in secure
    assert "https_only_false" in lax
    assert "same_site_none" not in lax
    assert secret not in shown  # no option value, secret_key included, appears in the facts


@pytest.mark.parametrize(
    "kind",
    ["include_router", "router_nested", "app_with_router", "mounted_app_with_router", "mounted_include_router"],
)
def test_inherited_security_dependency_reports_scheme_urls_and_auth(kind: str):
    oauth2 = OAuth2PasswordBearer(tokenUrl="http://auth.example.com/token")
    router = APIRouter()
    router.get("/items")(lambda: "items")
    if kind == "include_router":
        app = FastAPI()
        app.include_router(router, dependencies=[Depends(oauth2)])
    elif kind == "router_nested":
        parent = APIRouter(dependencies=[Depends(oauth2)])
        parent.include_router(router)
        app = FastAPI()
        app.include_router(parent)
    elif kind == "app_with_router":
        app = FastAPI(dependencies=[Depends(oauth2)])
        app.include_router(router)
    elif kind == "mounted_app_with_router":
        sub = FastAPI(dependencies=[Depends(oauth2)])
        sub.include_router(router)
        app = FastAPI()
        app.mount("/sub", sub)
    else:
        sub = FastAPI()
        sub.include_router(router, dependencies=[Depends(oauth2)])
        app = FastAPI()
        app.mount("/sub", sub)

    intro = FastApiIntrospector(app, "/sharpit")
    facts = intro.security_facts()
    api_routes = [route for route in intro.api_model().routes if route.path.endswith("/items")]

    assert any(url.field == "tokenUrl" and url.insecure for url in facts.scheme_urls)
    assert [route.authentication_auto_error for route in api_routes] == [True]


def test_overridden_and_optional_inherited_guards_stay_unknown_for_rest_api():
    required = OAuth2PasswordBearer(tokenUrl="https://auth.example.com/token")
    optional = OAuth2PasswordBearer(tokenUrl="https://auth.example.com/token", auto_error=False)

    def wrapped(token: str = Depends(required)) -> str:
        return token

    r_overridden = APIRouter()
    r_overridden.get("/overridden")(lambda: "o")
    r_wrapped = APIRouter()
    r_wrapped.get("/wrapped")(lambda: "w")
    r_optional = APIRouter()
    r_optional.get("/optional")(lambda: "opt")

    app = FastAPI()
    app.include_router(r_overridden, dependencies=[Depends(required)])
    app.include_router(r_wrapped, dependencies=[Depends(wrapped)])
    app.include_router(r_optional, dependencies=[Depends(optional)])
    app.dependency_overrides[required] = lambda: "test-token"

    auth = {route.path: route.authentication_auto_error for route in FastApiIntrospector(app).api_model().routes}
    assert auth["/overridden"] is None
    assert auth["/wrapped"] is None
    assert auth["/optional"] is None


def test_router_included_twice_keeps_public_and_guarded_routes_apart():
    oauth2 = OAuth2PasswordBearer(tokenUrl="https://auth.example.com/token")
    shared = APIRouter()
    shared.get("/items")(lambda: "items")
    app = FastAPI()
    app.include_router(shared, prefix="/public")
    app.include_router(shared, prefix="/private", dependencies=[Depends(oauth2)])

    intro = FastApiIntrospector(app, "/sharpit")
    sec_rows = {route.path: route.schemes for route in intro.security_model().routes}
    api_rows = {route.path: route.authentication_auto_error for route in intro.api_model().routes}

    assert sec_rows["/public/items"] == ()
    assert len(sec_rows["/private/items"]) == 1
    assert api_rows["/public/items"] is None
    assert api_rows["/private/items"] is True


@pytest.mark.skipif(not hasattr(FastAPI, "frontend"), reason="older FastAPI has no app.frontend()")
def test_frontend_route_security_priority_and_inherited_guard(tmp_path: Any):
    (tmp_path / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    oauth2 = OAuth2PasswordBearer(tokenUrl="http://auth.example.com/token")

    router = APIRouter()
    router.frontend("/", directory=tmp_path)
    app = FastAPI()
    app.include_router(router)
    app.get("/after", dependencies=[Depends(oauth2)])(lambda: "ok")

    model = FastApiIntrospector(app, "/sharpit").security_model()
    assert explain(model, "GET", "/after", "/sharpit")["pattern"] == "/after"
    assert explain(model, "GET", "/after", "/sharpit")["rule"] == "authenticated"
    assert explain(model, "GET", "/index.html", "/sharpit")["pattern"] == "/{path}"
    assert explain(model, "GET", "/index.html", "/sharpit")["rule"] == "unsecured"
    assert explain(model, "POST", "/index.html", "/sharpit")["matched"] is False

    guarded_router = APIRouter()
    guarded_router.frontend("/admin", directory=tmp_path)
    guarded = FastAPI()
    guarded.include_router(guarded_router, dependencies=[Depends(oauth2)])
    guarded_intro = FastApiIntrospector(guarded, "/sharpit")

    assert _verdict(guarded, "/admin/index.html") == ("authenticated", [], False)
    assert any(url.field == "tokenUrl" and url.insecure for url in guarded_intro.security_facts().scheme_urls)
    assert "fastapi.security.oauth2:OAuth2PasswordBearer" in {p.name for p in guarded_intro.providers()}


def test_facts_of_a_dropped_row_do_not_pass_to_a_later_route():
    """The facts of a row are kept under its ``id``, so every row has to live as long as they do."""
    app = FastAPI()
    for n in range(50):
        app.add_api_route(f"/plain{n}", lambda: None)
    inner = FastAPI()  # below a plain Starlette application: its dependencies do not count for this console
    for n in range(50):
        inner.add_api_route(f"/inner{n}", lambda: None, dependencies=[Depends(OAuth2PasswordBearer(f"token{n}"))])
    app.mount("/outer", Starlette(routes=[Mount("/fast", inner)]))
    introspector = FastApiIntrospector(app)
    assert not any(route.schemes for route in introspector.security_model().routes)
    assert introspector.security_facts().scheme_urls == ()


@pytest.mark.parametrize("read", ["security_model", "api_model", "security_facts", "providers"])
def test_a_second_read_during_the_first_changes_nothing(read: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Panels that load together share one introspector: each read keeps the facts of its own walk."""
    router = APIRouter()

    @router.get("/orders")
    def orders() -> list[int]:
        return []

    app, shop = FastAPI(), FastAPI()
    shop.include_router(router, dependencies=[Depends(OAuth2PasswordBearer("token"))])
    app.mount("/shop", shop)
    shared = FastApiIntrospector(app, "/sharpit")
    undisturbed = getattr(FastApiIntrospector(app, "/sharpit"), read)()
    walk, walks = FastApiIntrospector._entries, list[int]()

    def walk_then_another_read(self: FastApiIntrospector) -> Any:
        entries = walk(self)
        walks.append(1)
        if len(walks) == 1:  # the first read has its rows and not yet used them
            other = threading.Thread(target=shared.routes)
            other.start()
            other.join()
        return entries

    monkeypatch.setattr(FastApiIntrospector, "_entries", walk_then_another_read)
    disturbed = getattr(shared, read)()
    assert len(walks) >= 2
    assert disturbed == undisturbed
