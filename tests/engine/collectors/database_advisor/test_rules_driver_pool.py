"""Driver and pool rules DB-DRIVER-007/008, DB-POOL-001..004 and the facts they read (plan A-dbadv-1 Task 3)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from sharpit.engine.collectors.database_advisor import rules_driver_pool
from sharpit.engine.collectors.database_advisor.catalog import Outcome, Pool, Source, engine_facts

QUEUE = Pool("QueuePool", max_size=15, unbounded=False, recycle=-1, pre_ping=False)
PG_SERVER = {"max_connections": "100", "superuser_reserved_connections": "3", "reserved_connections": "0"}


def _source(
    dialect: str = "postgresql",
    *,
    driver: str = "psycopg",
    pool: Pool | None = QUEUE,
    server: dict[str, str] | None = None,
    url_keys: frozenset[str] = frozenset(),
    echo: bool | str | None = False,
    hide_parameters: bool | None = None,
    logger_level: int | None = logging.WARNING,
) -> Source:
    catalog: dict[str, Any] = {"dialect": dialect, "tables": [], "tableCount": 0, "truncated": False,
                               "complete": True, "diagnostics": [], "server": dict(PG_SERVER if server is None
                                                                                   else server)}  # fmt: skip
    echo_mode = "debug" if echo == "debug" else ("info" if echo else None)
    return Source(
        "db", dialect, driver, "AVAILABLE", None, catalog, pool, url_keys, echo_mode, hide_parameters, logger_level
    )


def _pin_logger(monkeypatch: pytest.MonkeyPatch, level: int = logging.WARNING) -> None:
    monkeypatch.setitem(
        logging.Logger.manager.loggerDict, "sqlalchemy.engine", logging.Logger("sqlalchemy.engine", level=level)
    )


def _source_from_engine(engine: Any) -> Source:
    dialect, driver, pool, url_keys, *rest = engine_facts(engine)
    catalog: dict[str, Any] = {"dialect": dialect, "tables": [], "tableCount": 0, "truncated": False,
                               "complete": True, "diagnostics": [], "server": dict(PG_SERVER)}  # fmt: skip
    return Source("db", dialect, driver, "AVAILABLE", None, catalog, pool, url_keys, *rest)


def _pool(**changes: Any) -> Pool:
    return Pool(**{**vars(QUEUE), **changes})


def _check(rule_id: str, source: Source) -> Outcome:
    rule = next(r for r in rules_driver_pool.RULES if r.definition.id == rule_id)
    return rule.check(source)


def _identities(outcome: Outcome) -> list[str] | str:
    return [identity for _target, _message, identity in outcome] if isinstance(outcome, list) else outcome


def test_engine_echo_is_reported() -> None:
    # ported: DatabaseAdvisorDriverSettingsRulesTests (a diagnostic setting that is on is one finding)
    assert _identities(_check("DB-DRIVER-007", _source(echo=True))) == ["ds=db|setting=echo"]


def test_engine_without_echo_passes() -> None:
    assert _identities(_check("DB-DRIVER-007", _source())) == []


def test_echo_with_exposed_parameters_reports_values_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: HibernateAdvisorObservationTests
    #   .jdbcValueLoggingKeepsIndependentFindingsAndCoverageForKnownAndUnknownLoggerStates
    sa = pytest.importorskip("sqlalchemy")
    _pin_logger(monkeypatch)
    engine = sa.create_engine("sqlite://", echo=True, hide_parameters=False)

    outcome = _check("DB-DRIVER-007", _source_from_engine(engine))

    assert isinstance(outcome, list)
    assert _identities(outcome) == ["ds=db|setting=echo", "ds=db|setting=echo-values"]


def test_echo_with_hidden_parameters_omits_values_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: HibernateAdvisorObservationTests
    #   .jdbcValueLoggingKeepsIndependentFindingsAndCoverageForKnownAndUnknownLoggerStates
    sa = pytest.importorskip("sqlalchemy")
    _pin_logger(monkeypatch)
    engine = sa.create_engine("sqlite://", echo=True, hide_parameters=True)

    outcome = _check("DB-DRIVER-007", _source_from_engine(engine))

    assert isinstance(outcome, list)
    assert _identities(outcome) == ["ds=db|setting=echo"]


def test_echo_debug_values_finding_names_result_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: HibernateAdvisorObservationTests
    #   .jdbcValueLoggingKeepsIndependentFindingsAndCoverageForKnownAndUnknownLoggerStates
    sa = pytest.importorskip("sqlalchemy")
    _pin_logger(monkeypatch)
    engine = sa.create_engine("sqlite://", echo="debug")

    outcome = _check("DB-DRIVER-007", _source_from_engine(engine))

    assert isinstance(outcome, list)
    values = [msg for _target, msg, identity in outcome if identity == "ds=db|setting=echo-values"]
    assert len(values) == 1
    assert "result rows" in values[0].lower()


def test_registered_sqlalchemy_engine_debug_logger_reports_values_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: HibernateAdvisorObservationTests
    #   .jdbcValueLoggingKeepsIndependentFindingsAndCoverageForKnownAndUnknownLoggerStates
    parent = logging.Logger("sqlalchemy", level=logging.DEBUG)
    logger = logging.Logger("sqlalchemy.engine", level=logging.NOTSET)
    logger.parent = parent
    monkeypatch.setitem(logging.Logger.manager.loggerDict, "sqlalchemy.engine", logger)
    engine = type("Engine", (), {"dialect": None, "url": None, "pool": None, "echo": False, "hide_parameters": False})()

    outcome = _check("DB-DRIVER-007", _source_from_engine(engine))

    assert isinstance(outcome, list)
    assert _identities(outcome) == ["ds=db|setting=echo-values"]


def test_unreadable_logger_level_skips_values_check_rather_than_passing(monkeypatch: pytest.MonkeyPatch) -> None:
    # adapted from: HibernateRulesTests.jdbcValueLoggingCannotConcludeFromMissingBindDeclarationsAlone
    class _UnreadableLogger(logging.Logger):
        def getEffectiveLevel(self) -> int:
            raise RuntimeError("logger level unreadable")

    monkeypatch.setitem(logging.Logger.manager.loggerDict, "sqlalchemy.engine", _UnreadableLogger("sqlalchemy.engine"))
    engine = type("Engine", (), {"dialect": None, "url": None, "pool": None, "echo": False, "hide_parameters": False})()

    outcome = _check("DB-DRIVER-007", _source_from_engine(engine))

    assert isinstance(outcome, str)
    assert "logger" in outcome.lower()


def test_reading_echo_evidence_does_not_register_sqlalchemy_engine_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(logging.Logger.manager.loggerDict, "sqlalchemy.engine", raising=False)
    engine = type("Engine", (), {"dialect": None, "url": None, "pool": None, "echo": False, "hide_parameters": False})()

    source = _source_from_engine(engine)
    _check("DB-DRIVER-007", source)

    assert "sqlalchemy.engine" not in logging.Logger.manager.loggerDict


def test_missing_connect_timeout_is_reported_for_libpq_style_drivers() -> None:
    # ported: DatabaseAdvisorDriverSettingsRulesTests (an absent timeout is reported, keyed by setting, not value)
    assert _identities(_check("DB-DRIVER-008", _source())) == ["ds=db|setting=connect_timeout"]


def test_configured_connect_timeout_passes() -> None:
    source = _source(url_keys=frozenset({"connect_timeout"}))

    assert _identities(_check("DB-DRIVER-008", source)) == []


def test_connect_timeout_rule_skips_drivers_with_their_own_default() -> None:
    outcomes = [
        _check("DB-DRIVER-008", _source(d, driver=v)) for d, v in (("mysql", "pymysql"), ("sqlite", "pysqlite"))
    ]

    assert [isinstance(o, str) for o in outcomes] == [True, True]


def test_idle_limit_fires_when_nothing_retires_or_pings_the_connection() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.idleLimitFiresWhenNothingRetiresOrPingsTheConnectionBeforeTheServerCloses
    source = _source("mysql", driver="pymysql", server={"wait_timeout": "600", "max_connections": "151"})

    assert _identities(_check("DB-POOL-001", source)) == ["ds=db|pool=idle-limit"]


def test_idle_limit_fires_when_the_lifetime_is_not_shorter_than_the_server_limit() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.idleLimitFiresWhenTheLifetimeIsNotShorterThanTheServerLimit
    source = _source("mysql", pool=_pool(recycle=600), server={"wait_timeout": "600", "max_connections": "151"})

    assert _identities(_check("DB-POOL-001", source)) == ["ds=db|pool=idle-limit"]


def test_idle_limit_is_covered_by_a_shorter_lifetime_or_pre_ping() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.idleLimitIsCoveredByAShorterLifetimeAKeepaliveOrIdleRetirement
    server = {"wait_timeout": "600", "max_connections": "151"}
    outcomes = [_check("DB-POOL-001", _source("mysql", pool=p, server=server))
                for p in (_pool(recycle=300), _pool(pre_ping=True))]  # fmt: skip

    assert outcomes == [[], []]


def test_postgres_uses_idle_session_timeout_in_milliseconds_and_ignores_it_when_disabled() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.postgresUsesIdleSessionTimeoutInItsUnitAndIgnoresItWhenDisabled
    fires = _source(server={**PG_SERVER, "idle_session_timeout": "60000"}, pool=_pool(recycle=120))
    disabled = _source(server={**PG_SERVER, "idle_session_timeout": "0"})

    assert _identities(_check("DB-POOL-001", fires)) == ["ds=db|pool=idle-limit"]
    assert _identities(_check("DB-POOL-001", disabled)) == []


def test_idle_limit_is_skipped_when_the_server_limit_is_unknown() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.idleLimitIsSkippedWithTheSpecificReasonWhenThePoolOrServerIsUnknown
    outcome = _check("DB-POOL-001", _source("mysql", server={"max_connections": "151"}))

    assert isinstance(outcome, str)


def test_pool_rules_ignore_dialects_they_do_not_judge() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.poolRulesIgnoreDialectsTheyDoNotJudge
    outcomes = [rule.check(_source("sqlite", driver="pysqlite", server={})) for rule in rules_driver_pool.RULES[2:5]]

    assert [isinstance(o, str) for o in outcomes] == [True, True, True]


def test_an_unbounded_overflow_exceeds_any_server_limit() -> None:
    source = _source(pool=_pool(max_size=None, unbounded=True))

    assert _identities(_check("DB-POOL-002", source)) == ["ds=db|pool=maximum-size"]


def test_the_capacity_rules_need_a_readable_server_limit() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.theCapacityRulesNeedAReadablePoolSizeAndServerLimit
    source = _source(server={"max_connections": "100"})  # superuser_reserved_connections missing

    assert isinstance(_check("DB-POOL-002", source), str)


def test_an_unlimited_lifetime_is_reported_when_the_idle_limit_rule_does_not_own_the_datasource() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.anUnlimitedLifetimeIsReportedWhenTheServerHasNoIdleLimitToCompareWith
    assert _identities(_check("DB-POOL-003", _source())) == ["ds=db|pool=max-lifetime"]


def test_an_unlimited_lifetime_is_not_reported_twice_when_the_idle_limit_rule_fires() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.anUnlimitedLifetimeIsNotReportedTwiceWhenTheIdleLimitRuleFires
    source = _source("mysql", server={"wait_timeout": "600", "max_connections": "151"})

    assert _identities(_check("DB-POOL-003", source)) == []


def test_an_unlimited_lifetime_is_undecided_while_ownership_is_unsettled() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.anUnlimitedLifetimeIsUndecidedWhileOwnershipByTheIdleLimitRuleIsUnsettled
    source = _source("mysql", server={"max_connections": "151"})

    assert isinstance(_check("DB-POOL-003", source), str)


def test_a_limited_lifetime_is_not_reported() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.aLimitedLifetimeIsNotReported
    assert _identities(_check("DB-POOL-003", _source(pool=_pool(recycle=1800)))) == []


def test_acquisition_timeout_fires_when_disabled_or_above_five_minutes() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.acquisitionTimeoutFiresWhenDisabledOrAboveFiveMinutes
    rule = next(r for r in rules_driver_pool.RULES if r.definition.id == "DB-POOL-005")
    assert rule.definition.severity == "MEDIUM"

    server = {"wait_timeout": "600", "max_connections": "151"}
    hikari_disabled = _source("mysql", pool=_pool(timeout=None), server=server)
    res_none = rule.check(hikari_disabled)
    assert isinstance(res_none, list)
    assert _identities(res_none) == ["ds=db|pool=connection-timeout"]
    assert "timeout is 0 (disabled)" in res_none[0][1]

    excessive = _source("mysql", pool=_pool(timeout=600.0), server=server)
    res_excessive = rule.check(excessive)
    assert isinstance(res_excessive, list)
    assert _identities(res_excessive) == ["ds=db|pool=connection-timeout"]
    assert "timeout is 10 min (above 5 min)" in res_excessive[0][1]

    five_minutes = _source("mysql", pool=_pool(timeout=300.0), server=server)
    assert rule.check(five_minutes) == []

    thirty_seconds = _source("mysql", pool=_pool(timeout=30.0), server=server)
    assert rule.check(thirty_seconds) == []

    unreadable = _source("mysql", pool=None, server=server)
    assert isinstance(rule.check(unreadable), str)


def test_pool_without_a_timeout_is_a_gap_not_a_finding() -> None:
    class NullPool:
        _recycle = -1
        _pre_ping = False

    engine = type("Engine", (), {"dialect": None, "url": None, "pool": NullPool(), "echo": False})()
    _, _, pool, _, _, _, _ = engine_facts(engine)
    source = _source("mysql", pool=pool, server={"wait_timeout": "600", "max_connections": "151"})

    outcome = _check("DB-POOL-005", source)

    assert isinstance(outcome, str)
    assert outcome == "the pool (NullPool) has no acquisition timeout to check, so it is not evaluated."


# review finding (0.9.0): pool_timeout=float("inf") raised OverflowError, an analysis error for every datasource
def test_an_infinite_timeout_is_an_unbounded_wait_and_fires() -> None:
    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.QueuePool, pool_timeout=float("inf"))
    _, _, pool, _, _, _, _ = engine_facts(engine)
    source = _source("mysql", pool=pool, server={"wait_timeout": "600", "max_connections": "151"})

    try:
        outcome = _check("DB-POOL-005", source)
    except OverflowError as exc:  # the defect: the runner turns it into an analysis error for the datasource
        outcome = f"raised {exc}"

    assert isinstance(outcome, list)
    assert _identities(outcome) == ["ds=db|pool=connection-timeout"]
    assert "callers wait indefinitely" in outcome[0][1]


# review finding (0.9.0): a finite timeout too large for milliseconds overflowed as the infinite one did
def test_a_timeout_too_large_for_milliseconds_is_an_unbounded_wait_and_fires() -> None:
    server = {"wait_timeout": "600", "max_connections": "151"}
    try:
        outcome = _check("DB-POOL-005", _source("mysql", pool=_pool(timeout=1e308), server=server))
    except OverflowError as exc:
        outcome = f"raised {exc}"

    assert isinstance(outcome, list)
    assert _identities(outcome) == ["ds=db|pool=connection-timeout"]


def test_zero_timeout_fails_fast_and_does_not_fire() -> None:
    server = {"wait_timeout": "600", "max_connections": "151"}
    zero = _source("mysql", pool=_pool(timeout=0.0), server=server)

    assert _check("DB-POOL-005", zero) == []


def test_password_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # spec §5.8: the driver/pool facts never read url.password
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg")
    url_class = sa.engine.URL
    engine = sa.create_engine("postgresql+psycopg://app:s3cret-pw@localhost:5432/app?connect_timeout=3")
    reads: list[str] = []
    position = url_class._fields.index("password")
    monkeypatch.setattr(
        url_class, "password", property(lambda u: reads.append("password") or tuple.__getitem__(u, position))
    )

    facts = engine_facts(engine)

    assert reads == []
    assert facts[3] == frozenset({"connect_timeout"})


def test_query_string_values_are_never_kept() -> None:
    # spec §5.8: the allow-list keeps key names only; a secret's value is never read into the facts
    sa = pytest.importorskip("sqlalchemy")
    pytest.importorskip("psycopg")
    engine = sa.create_engine("postgresql+psycopg://app@localhost/app?password=qs-x1&sslpassword=qs-y2&token=qs-z3")

    facts = engine_facts(engine)

    assert "qs-" not in repr(facts)
    assert facts[3] == frozenset()


def test_pool_006_null_pool_is_reported_as_disabled_pooling() -> None:
    # ported: DatabaseAdvisorPoolRulesTests.poolValidationDisabledRuleFlagsAgroalPoolingAndValidationAndHikariMisconfigurations  # noqa: E501
    source = _source("mysql", pool=Pool("NullPool", None, False, None, None, None, True, False))

    outcome = _check("DB-POOL-006", source)

    assert isinstance(outcome, list)
    assert [(target, identity) for target, _text, identity in outcome] == [("db", "ds=db|pool=validation")]
    assert outcome[0][1] == (
        "Datasource `db`: connection pooling is disabled (NullPool), opening a physical connection per operation, "
        "unless an external pooler (PgBouncer, RDS Proxy, ProxySQL) multiplexes them. Evidence: effective."
    )


@pytest.mark.parametrize("kind", ["QueuePool", "AsyncAdaptedQueuePool", "StaticPool", "SingletonThreadPool"])
def test_pool_006_a_pool_that_keeps_connections_passes(kind: str) -> None:
    # ported: DatabaseAdvisorPoolRulesTests.poolValidationDisabledRuleFlagsAgroalPoolingAndValidationAndHikariMisconfigurations  # noqa: E501
    assert _check("DB-POOL-006", _source(pool=_pool(kind=kind))) == []


def test_pool_006_pre_ping_off_is_left_to_pool_001() -> None:
    # derived: BootUI judges validation of its own pool settings; SQLAlchemy's pre_ping is judged by DB-POOL-001
    assert _check("DB-POOL-006", _source(pool=_pool(pre_ping=False, recycle=-1))) == []


def test_pool_006_unreadable_pool_is_not_evaluated() -> None:
    # derived: BootUI skips a datasource whose pool settings were not reported, never a pass
    assert isinstance(_check("DB-POOL-006", _source(pool=None)), str)


def test_pool_006_sqlite_is_not_judged() -> None:
    # derived: BootUI applies the rule to PostgreSQL, MySQL and MariaDB only
    source = _source("sqlite", pool=Pool("NullPool", None, False, None, None, None, True, False))

    assert isinstance(_check("DB-POOL-006", source), str)
