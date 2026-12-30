"""``pip install sharpit`` with no ``[fastapi]`` extra (0.5.0 release council): plain Starlette, and the pytest plugin.

Each case runs in a clean interpreter, where ``sys.modules[name] = None`` makes the import fail as an absent package.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ABSENT = """
    import sys
    for name in ("fastapi", "pydantic"):  # pydantic only ever arrives with FastAPI
        sys.modules[name] = None
"""
PANELS = ("overview", "mappings/flat", "beans", "fastapi", "fastapi-security", "security", "rest-api", "http-exchanges")


def _run(script: str, cwd: Path = ROOT, state_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
    code = textwrap.dedent(ABSENT) + textwrap.dedent(script)
    env = os.environ | {"SHARPIT_STATE_DIR": str(state_dir)} if state_dir else None
    return subprocess.run([sys.executable, "-c", code], cwd=cwd, capture_output=True, text=True, timeout=120, env=env)


def test_sharpit_imports_without_fastapi() -> None:
    done = _run("import sharpit; print('imported', sharpit.__version__)")
    assert done.stdout.startswith("imported"), done.stderr[-2000:]


def test_sharpit_installs_on_starlette_without_fastapi(tmp_path: Path) -> None:
    done = _run(
        """
        import sharpit
        from starlette.applications import Starlette
        sharpit.install(Starlette(), enabled="ON", show_banner=False)
        print("installed")
        """,
        state_dir=tmp_path / "state",
    )
    assert done.stdout.strip().endswith("installed"), done.stderr[-2000:]


def test_panels_answer_on_starlette_without_fastapi(tmp_path: Path) -> None:
    done = _run(
        f"""
        import sharpit
        from starlette.applications import Starlette
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        async def owners(_):
            return PlainTextResponse("ok")

        app = Starlette(routes=[Route("/owners/{{owner}}", owners)])
        sharpit.install(app, enabled="ON", show_banner=False)
        client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
        client.get("/owners/1")
        print([client.get("/sharpit/api/" + panel).status_code for panel in {PANELS!r}])
        """,
        state_dir=tmp_path / "state",
    )
    assert done.stdout.strip().splitlines()[-1:] == [str([200] * len(PANELS))], done.stderr[-2000:]


def test_starlette_exceptions_are_recorded_without_fastapi_and_sink_keeps_host_error(
    tmp_path: Path,
) -> None:
    done = _run(
        """
        import logging
        import sharpit
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient
        from sharpit.engine.sources import dispatch

        async def broken_handler(_request: Request, _exc: Exception):
            raise ValueError("handler failure")

        async def route_failure(_request: Request):
            raise RuntimeError("route failure")

        app = Starlette(routes=[Route("/broken", route_failure)])
        app.add_exception_handler(RuntimeError, broken_handler)
        sharpit.install(app, enabled="ON", show_banner=False)
        client = TestClient(
            app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )
        client.get("/broken")
        groups = client.get("/sharpit/api/exceptions").json()["groups"]
        assert {item["exceptionClassName"] for item in groups} == {"RuntimeError", "ValueError"}

        async def plain_failure(_request: Request):
            raise LookupError("host type")
        plain = Starlette(routes=[Route("/plain", plain_failure)])
        sharpit.install(plain, enabled="ON", show_banner=False)
        class Sink:
            facts = type("Facts", (), {"warnings": [], "sources": []})()
            def on_exception(self, exc, *_args):
                raise AssertionError(type(exc).__name__)
            def on_escaped(self, _exc):
                pass
        dispatch.session_sink = lambda: Sink()
        try:
            TestClient(plain, client=("127.0.0.1", 50000)).get("/plain")
        except Exception as exc:
            assert type(exc).__name__ == "LookupError"
        else:
            raise AssertionError("host exception was swallowed")
        print("ok")
        """,
        state_dir=tmp_path / "state",
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]


def test_the_pytest_plugin_loads_without_fastapi(tmp_path: Path) -> None:
    (tmp_path / "test_empty.py").write_text("def test_nothing():\n    pass\n", encoding="utf-8")
    done = _run(
        """
        import pytest
        sys.exit(pytest.main(["-q", "-p", "no:cacheprovider", "test_empty.py"]))
        """,
        tmp_path,
    )
    assert "Error while loading plugin" not in done.stdout + done.stderr


def test_the_pytest_session_passes_without_fastapi(tmp_path: Path) -> None:
    (tmp_path / "test_empty.py").write_text("def test_nothing():\n    pass\n", encoding="utf-8")
    done = _run(
        """
        import pytest
        sys.exit(pytest.main(["-q", "-p", "no:cacheprovider", "test_empty.py"]))
        """,
        tmp_path,
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]


def test_overview_names_starlette_without_fastapi_distribution(tmp_path: Path) -> None:
    done = _run(
        """
        import importlib.metadata as metadata
        import json
        real_version = metadata.version

        def without_fastapi(dist: str) -> str:
            if dist.lower() == "fastapi":
                raise metadata.PackageNotFoundError(dist)
            return real_version(dist)

        metadata.version = without_fastapi
        import sharpit
        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        app = Starlette()
        sharpit.install(app, enabled="ON", show_banner=False, config_scan=False)
        client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
        print(json.dumps(client.get("/sharpit/api/overview").json()))
        """,
        state_dir=tmp_path / "state",
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-2000:]
    body = json.loads(done.stdout.strip().splitlines()[-1])
    assert body["frameworkName"] == "Starlette"
    assert body["frameworkVersion"] == version("starlette")
    assert body.get("securityAdvisorStatus") == "NOT_SCANNED"
    assert body.get("securityAdvisorReason") == (
        "No FastAPI application was found to inspect. A Security scan checks local static analyzer declarations only."
    )
