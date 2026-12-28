"""What the plugin writes to the terminal or to stderr ends with ``masking.more``, as its reports and its summary do."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules

from sharpit import pytest_plugin
from sharpit.engine.masking import MASK
from sharpit.pytest_plugin import marker, report_io, secret_output, session

SECRET = "a1B2" * 6
GLUED = f"pool_{'gh'}p_{SECRET}_0"
HIDDEN = f"pool_{MASK}"
BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
PEM = f"BEGIN {'PRIVATE'} KEY-----{BODY}"


def test_a_usage_error_hides_a_joined_key() -> None:
    assert str(secret_output.usage_error(f"no {GLUED}", ())) == f"no {HIDDEN}"
    assert str(secret_output.usage_error(f"no {GLUED}", (("label", "made-up-value"),))) == f"no {HIDDEN}"


def test_a_require_reason_error_keeps_the_reason_when_the_id_holds_a_private_key() -> None:
    item = SimpleNamespace(
        own_markers=[SimpleNamespace(name="sharpit", kwargs={"allow_swallowed": True})],
        nodeid=f"test_a.py::test_x[{PEM}]",
    )
    item.listchain = lambda: [item]
    with pytest.raises(pytest.UsageError) as exc_info:
        marker.budget_for(item, None, require_reason=True)
    shown = str(secret_output.usage_error(str(exc_info.value), ()))
    assert "@pytest.mark.sharpit requires a reason for accepted findings" in shown
    assert BODY not in shown
    assert MASK in shown


def test_the_failure_text_of_a_gate_hides_a_joined_key() -> None:
    report = SimpleNamespace(longrepr=None, failed=False, outcome="passed", when="call")
    session._apply_gate_failures(SimpleNamespace(redact=None), SimpleNamespace(outcome=None), report, [f"ran {GLUED}"])
    assert report.longrepr == f"ran {HIDDEN}"


def test_a_private_key_in_one_gate_message_leaves_later_messages_shown() -> None:
    report = SimpleNamespace(longrepr=None, failed=False, outcome="passed", when="call")
    messages = [f"sharpit: first: {PEM}", "sharpit: second: exceeded query budget"]
    session._apply_gate_failures(SimpleNamespace(redact=None), SimpleNamespace(outcome=None), report, messages)
    assert report.longrepr == f"sharpit: first: {MASK}\nsharpit: second: exceeded query budget"


@pytest.mark.parametrize("workers", [(), ("-n1",)], ids=["one process", "xdist"])
def test_the_marker_error_on_stderr_hides_a_joined_key(pytester: pytest.Pytester, workers: tuple[str, ...]) -> None:
    pytester.makepyfile(f"import pytest\n@pytest.mark.sharpit({GLUED}=1)\ndef test_a(): pass")
    result = pytester.runpytest_subprocess("--sharpit", "-q", *workers)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert f"unknown argument '{HIDDEN}'" in result.stderr.str()
    assert SECRET not in result.stderr.str() + result.stdout.str()


def test_the_marker_error_a_worker_sent_is_read_where_it_is_written(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = SimpleNamespace(**{pytest_plugin._STATE_ATTR: SimpleNamespace(marker_usage_error=f"no {GLUED}")})
    with monkeypatch.context() as patch:
        patch.setattr(session, "_record_missing_unbounded_read_capture", lambda _state: None)
        patch.setattr(session.swallowed, "detach_session", lambda _state: None)
        session.pytest_sessionfinish(SimpleNamespace(config=config), 0)
    assert capsys.readouterr().err == f"ERROR: no {HIDDEN}\n"


def test_a_refused_baseline_on_stderr_hides_a_joined_key(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    without_driver_modules(monkeypatch)
    monkeypatch.setattr(report_io, "_baseline_refusal", lambda *_: f"refused: {GLUED}")
    pytester.makepyfile("def test_a(): assert False")
    result = pytester.runpytest_inprocess("--sharpit", "--sharpit-write-baseline=b.json", "-q")
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert f"ERROR: refused: {HIDDEN}\n" in result.stderr.str() + "\n"
