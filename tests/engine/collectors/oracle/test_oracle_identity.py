"""Which servers the panel reads. ``BANNER``, the product row and the OceanBase banner are those of BootUI's
``OracleInsightServiceTests``. The other banners are constructed for one rule each; no server answered here."""

from __future__ import annotations

import time
from typing import Any

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget, oracle_error, undecodable

from sharpit.engine.collectors.oracle import identity, queries
from sharpit.engine.masking import Exposure, Masker

BANNER = "Oracle Database 23ai Free Release 23.0.0.0.0"
PRODUCT = ("product", "version", "version_full")
CONTEXT = (("CURRENT_SCHEMA", "SESSION_USER", "CON_ID"), (("APP", "APP_USER", "3"),))
DENIED = oracle_error("ORA-00942")


def _identify(answers: dict[str, Any], looks: int = 1_000_000) -> tuple[identity.Server, list[str]]:
    conn = FakeOracleConnection({queries.SESSION_CONTEXT: CONTEXT} | answers)
    server = identity.identify(conn, budget(looks), Masker(Exposure.MASKED, True))
    return server, [sql for sql, _binds in conn.sent]


def _banner(*banners: str) -> dict[str, Any]:
    return {queries.VERSION_V_DOLLAR: (("BANNER",), [(banner,) for banner in banners])}


def test_the_banner_gives_the_version_and_the_session_is_read() -> None:
    server, sent = _identify(_banner("PL/SQL Release 23.0.0.0.0", BANNER))
    assert (server.refused, server.version, server.banner) == (None, "23.0.0.0.0", BANNER)
    assert server.context == {"current_schema": "APP", "session_user": "APP_USER", "con_id": "3"}
    assert sent == [queries.VERSION_V_DOLLAR, queries.SESSION_CONTEXT]


# ported: OracleInsightServiceTests.degradesGracefullyForTier1UserAndSkipsUserViewsWhenLoginDiffersFromCurrentSchema
def test_a_denied_version_view_falls_back_to_the_product_component() -> None:
    component = (PRODUCT, [(BANNER, "23.0.0.0.0", "23.26.0.0.0")])
    server, sent = _identify({queries.VERSION_V_DOLLAR: DENIED, queries.VERSION_PRODUCT_COMPONENT: component})
    assert (server.version, server.banner) == ("23.26.0.0.0", f"{BANNER} 23.26.0.0.0")
    assert sent == [queries.VERSION_V_DOLLAR, queries.VERSION_PRODUCT_COMPONENT, queries.SESSION_CONTEXT]


def test_a_server_without_the_full_version_column_is_asked_in_the_legacy_form() -> None:
    legacy = (PRODUCT[:2], [("Oracle Database 19c Enterprise Edition", "19.0.0.0.0")])
    server, sent = _identify(
        {
            queries.VERSION_V_DOLLAR: DENIED,
            queries.VERSION_PRODUCT_COMPONENT: oracle_error("ORA-00904"),
            queries.VERSION_PRODUCT_COMPONENT_LEGACY: legacy,
        }
    )
    assert (server.refused, server.version) == (None, "19.0.0.0.0")
    assert sent[1:3] == [queries.VERSION_PRODUCT_COMPONENT, queries.VERSION_PRODUCT_COMPONENT_LEGACY]


def test_the_legacy_form_is_not_sent_when_the_view_is_denied() -> None:
    server, sent = _identify({queries.VERSION_V_DOLLAR: DENIED, queries.VERSION_PRODUCT_COMPONENT: DENIED})
    assert server.refused == identity.NOT_ORACLE
    assert sent == [queries.VERSION_V_DOLLAR, queries.VERSION_PRODUCT_COMPONENT]


@pytest.mark.parametrize(
    ("banner", "version"),
    [
        ("Oracle Database 11g Enterprise Edition Release 11.2.0.4.0 - 64bit Production", "11.2.0.4.0"),
        ("Oracle Database 18c Express Edition Release 18.0.0.0.0 - Production", "18.0.0.0.0"),
        ("Oracle Database Release 9.2.0.1.0", "9.2.0.1.0"),
    ],
)
def test_a_server_before_19c_is_refused_and_its_session_is_not_read(banner: str, version: str) -> None:
    server, sent = _identify(_banner(banner))
    assert server.refused == (
        "Oracle Database before 19c is not supported by the Oracle panel; this datasource was skipped."
    )
    assert server.version == version
    assert sent == [queries.VERSION_V_DOLLAR]


# ported: OracleInsightServiceTests.refusesManualCommitSkipsImpostorServersAndQuarantinesUnrestorableConnection
@pytest.mark.parametrize(
    "banner", ["OceanBase Database 4.2.1 (Oracle Compatible Mode)", "DM Database Server 8.1.2", "Oracle 19.0", ""]
)
def test_a_server_that_only_imitates_oracle_is_refused(banner: str) -> None:
    server, sent = _identify(_banner(banner))
    assert server.refused == (
        "This datasource did not confirm a genuine Oracle Database 19c+ server (Oracle compatibility modes and "
        "non-Oracle servers are skipped)."
    )
    assert queries.SESSION_CONTEXT not in sent


def test_a_version_that_no_text_states_is_not_called_an_old_one() -> None:
    server, _sent = _identify(_banner("Oracle Database Free"))
    assert server.refused == identity.NOT_ORACLE


@pytest.mark.parametrize("code", ["ORA-03113", "DPY-4024"])
def test_a_lost_connection_and_a_timeout_do_not_deny_that_the_server_is_oracle(code: str) -> None:
    error = oracle_error(code)
    with pytest.raises(Exception, match=code) as caught:
        _identify({queries.VERSION_V_DOLLAR: error})
    assert caught.value is error


def test_an_error_without_an_oracle_code_is_raised() -> None:
    error = ValueError("a defect")
    with pytest.raises(ValueError, match="a defect") as caught:
        _identify({queries.VERSION_V_DOLLAR: error})
    assert caught.value is error


def test_an_invalidated_connection_raises_even_on_a_non_lost_oracle_code() -> None:
    error = oracle_error("ORA-02396")
    conn = FakeOracleConnection({queries.VERSION_V_DOLLAR: error, queries.SESSION_CONTEXT: CONTEXT})
    conn.invalidated = True
    with pytest.raises(Exception, match="ORA-02396") as caught:
        identity.identify(conn, budget(), Masker(Exposure.MASKED, True))
    assert caught.value is error
    assert [sql for sql, _binds in conn.sent] == [queries.VERSION_V_DOLLAR]


def test_the_end_of_the_time_budget_does_not_deny_that_the_server_is_oracle() -> None:
    conn = FakeOracleConnection(_banner(BANNER) | {queries.SESSION_CONTEXT: CONTEXT})
    with pytest.raises(TimeoutError, match="missing rows are unknown"):
        identity.identify(conn, budget(0), Masker(Exposure.MASKED, True))
    assert conn.sent == []


def test_a_spent_budget_stops_the_fallback_after_a_denied_version_view() -> None:
    conn = FakeOracleConnection({queries.VERSION_V_DOLLAR: DENIED, queries.SESSION_CONTEXT: CONTEXT})
    with pytest.raises(TimeoutError, match="missing rows are unknown"):
        identity.identify(conn, budget(1), Masker(Exposure.MASKED, True))
    assert [sql for sql, _binds in conn.sent] == [queries.VERSION_V_DOLLAR]


@pytest.mark.parametrize("rows", [(), (("APP",), ("OTHER",))], ids=["empty", "multiple"])
def test_a_session_that_does_not_return_one_row_is_an_error(rows: tuple[tuple[str], ...]) -> None:
    expected = "Required Oracle metadata was not reported; no safety or identity value was inferred."
    answers = _banner(BANNER) | {queries.SESSION_CONTEXT: (("CURRENT_SCHEMA",), rows)}
    with pytest.raises(identity.IdentityError, match=expected) as caught:
        _identify(answers)
    assert (caught.value.reason, str(caught.value)) == (expected, expected)


@pytest.mark.parametrize("statement", [queries.VERSION_V_DOLLAR, queries.SESSION_CONTEXT])
def test_a_version_or_session_that_cannot_be_decoded_is_an_error_without_its_text(statement: str) -> None:
    answers = _banner(BANNER) | {statement: undecodable("hunter2")}
    with pytest.raises(identity.IdentityError) as caught:
        _identify(answers)
    error = caught.value
    assert "hunter2" not in repr(error)
    assert (error.__cause__, error.__context__) == (None, None)
    assert (error.reason, str(error)) == (queries.UNDECODED, queries.UNDECODED)


def test_a_session_decoded_in_part_is_no_timeout_when_the_time_ends_too() -> None:
    raised: Exception | None = None
    try:
        rows = (("caf\ufffd",), ("OTHER",))
        _identify(_banner(BANNER) | {queries.SESSION_CONTEXT: (("CURRENT_SCHEMA",), rows)}, looks=4)
    except (identity.IdentityError, TimeoutError) as error:
        raised = error
    assert type(raised) is identity.IdentityError
    assert queries.DECODED_IN_PART in str(raised)


def test_a_password_in_a_banner_is_hidden() -> None:
    secret = "tiger" + "9" * 6
    server, _sent = _identify(_banner(f"{BANNER} scott/{secret}@db"))
    assert server.banner == f"{BANNER} ******@db"


def test_a_long_run_of_digits_is_searched_in_linear_time() -> None:
    started = time.perf_counter()
    assert identity._VERSION.search("1" * 512_000) is None  # pyright: ignore[reportPrivateUsage]
    assert time.perf_counter() - started < 1.0
