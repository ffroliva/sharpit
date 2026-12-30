"""The indexes and tables of the selected schema.

Names join the catalog with what other views say about the same object. A name that is missing there is unknown when
the view was not read to its end, and never a zero. A null name, of which the driver could decode a part only, joins
nothing: two objects without a readable name are not one."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from sharpit.engine.collectors.oracle import sql_objects as sql
from sharpit.engine.collectors.oracle.common import CONTAINER, SCHEMA, UNKNOWN, Outcome, State, grant_hint, metric
from sharpit.engine.collectors.oracle.queries import Row, Rows
from sharpit.engine.collectors.oracle.values import counter, integer

_SEGMENTS = 2000
_FOREIGN_KEYS = 2000
_INDEX_COLUMNS = 4000
_USAGE = "SYS.DBA_INDEX_USAGE"
_USAGE_INFO = "SYS.V_$INDEX_USAGE_INFO"
_NO_SEGMENTS = (
    "Segment byte totals are unavailable because SESSION_USER differs from CURRENT_SCHEMA and SYS.DBA_SEGMENTS is "
    "inaccessible."
)
_NO_USAGE = (
    f"{_USAGE} is inaccessible; showing Tier-1 catalog structure, partition status, and foreign-key backing without "
    "sampled access counters."
)


def collect(state: State) -> None:
    schema = state.current_schema
    segments = _Segments(state, schema or "")
    for section, noun, read in (("indexes", "index", _indexes), ("tables", "table", _tables)):
        if state.is_lost(section):
            continue
        if schema is None:
            state.sections[section].skipped = True
            state.sections[section].reason(f"CURRENT_SCHEMA was not reported; {noun} catalog was skipped.")
            continue
        read(state, schema, segments)


def _whole(rows: Rows | None) -> bool:
    """Whether every row was read, so that a name without a row has none."""
    return rows is not None and not rows.truncated and rows.reason is None


def _values(rows: Rows | None) -> list[Row]:
    return [] if rows is None else rows.values


class _Segments:
    """The sizes and statistics of the segments, read once for indexes and tables."""

    def __init__(self, state: State, schema: str) -> None:
        self.state, self.schema = state, schema
        self.tables: dict[str, int] = defaultdict(int)
        self.indexes: dict[str, int] = defaultdict(int)
        self.lobs: dict[str, int] = defaultdict(int)  # and the indexes of LOBs
        self.statistics: dict[tuple[str, str, str], int] = defaultdict(int)
        self.outcomes: list[Outcome] = []

    def read(self, section: str) -> bool:
        """Read them for the first section that asks; tell each one what is missing. Whether every size is known."""
        if not self.outcomes:
            self.outcomes = [self._read_sizes(section), self._read_statistics(section)]
        state = self.state.sections[section]
        sizes = self.outcomes[0]
        if sizes.denied and not self.state.owns_schema:
            state.reason(_NO_SEGMENTS)
            state.suggest(grant_hint("SYS.DBA_SEGMENTS"))
        else:
            state.reason(sizes.reason)
        state.reason(self.outcomes[1].reason)
        for outcome in self.outcomes:
            if outcome.rows is not None:
                state.took(outcome.rows)
        return _whole(sizes.rows)

    def _read_sizes(self, section: str) -> Outcome:
        state, source, binds = self.state, "SYS.DBA_SEGMENTS", {"schema": self.schema}
        outcome = state.query(section, source, sql.DBA_SEGMENT_SIZES, binds, _SEGMENTS, SCHEMA)
        if outcome.rows is None and state.owns_schema:
            own = state.query(section, "SYS.USER_SEGMENTS", sql.USER_SEGMENT_SIZES, {}, _SEGMENTS, SCHEMA)
            if own.rows is not None and outcome.reason:
                state.sections[section].unread.remove(outcome.reason)  # the login's own view says the same
            outcome = own
        for row in _values(outcome.rows):
            self._add(row["segment_name"], str(row["segment_type"]).upper(), counter(row["total_bytes"]))
        return outcome

    def _add(self, name: str | None, kind: str, size: str | None) -> None:
        if name is None or size is None:
            return
        if kind.startswith("TABLE") or "CLUSTER" in kind:
            self.tables[name] += int(size)
        elif kind.startswith("LOB"):
            self.lobs[name] += int(size)
        elif "INDEX" in kind:
            self.indexes[name] += int(size)
            self.lobs[name] += int(size)

    def _read_statistics(self, section: str) -> Outcome:
        """The counters by kind of object, name and statistic. While STATISTICS_LEVEL is unknown a zero may stand for
        "not collected"; with BASIC nothing is."""
        state, source, binds = self.state, "SYS.V_$SEGMENT_STATISTICS", {"schema": self.schema}
        if state.statistics_level == "BASIC":
            return Outcome(None)
        outcome = state.query(section, source, sql.SEGMENT_STATISTICS, binds, _SEGMENTS, SCHEMA)
        for row in _values(outcome.rows):
            name, value = row["object_name"], counter(row["stat_value"])
            if name is not None and value is not None and not (value == "0" and state.statistics_level == UNKNOWN):
                kind = str(row["object_type"]).upper().split(" ")[0]  # INDEX PARTITION counts for its index
                self.statistics[kind, name, str(row["statistic_name"]).lower()] += int(value)
        return outcome

    def statistic(self, kind: str, name: str, statistic: str) -> str | None:
        return _number(self.statistics.get((kind, name, statistic)))


def _number(value: int | None) -> str | None:
    return None if value is None else str(value)


def _flag(value: object) -> bool | None:
    return None if value is None else str(value).upper() == "YES"


def _indexes(state: State, schema: str, segments: _Segments) -> None:
    source, binds = "SYS.ALL_INDEXES", {"schema": schema}
    catalog = state.query("indexes", source, sql.INDEXES_CATALOG, binds, state.limits.max_indexes, SCHEMA)
    if catalog.rows is None:
        state.give_up("indexes", catalog)
        return
    partitions = _unusable_partitions(state, schema)
    supporting, all_keys = _supporting_indexes(state, schema)
    usage = _usage(state, schema)
    segments.read("indexes")
    unusable: list[bool | None] = []
    for row in catalog.rows.values:
        name, table = row["index_name"], row["table_name"]
        partitioned = bool(_flag(row["partitioned"]))
        broken = _broken_parts(row, partitions)
        status = _status(state.text(row["status"]), partitioned, broken)
        unusable.append(None if status is None or status.upper() == "N/A" else status.upper().startswith("UNUSABLE"))
        # An index can belong to another schema than its table; the views below were asked for this one only.
        own = (name if row["schema_name"] == schema else None) or ""  # no name is empty
        used = usage.get(own, {})
        known = all_keys and None not in (table, name)
        if (table, name) in supporting:
            supports_foreign_key: bool | None = True
        elif known:
            supports_foreign_key = False
        else:
            supports_foreign_key = None
        state.indexes.append(
            {
                "schemaName": state.exposed("oracle.schema", row["schema_name"]),
                "tableName": state.text(table),
                "indexName": state.text(name),
                "indexType": state.text(row["index_type"]),
                "uniqueness": state.text(row["uniqueness"]),
                "status": status,
                "visibility": state.text(row["visibility"]),
                "partitioned": partitioned,
                "unusablePartitions": broken,
                "orphanedEntries": _flag(row["orphaned_entries"]),
                "supportsForeignKey": supports_foreign_key,
                "blevel": integer(row["blevel"]),
                "leafBlocks": counter(row["leaf_blocks"]),
                "distinctKeys": counter(row["distinct_keys"]),
                "clusteringFactor": counter(row["clustering_factor"]),
                "segmentBytes": _number(segments.indexes.get(own)),
                "totalAccessCount": counter(used.get("total_access_count")),
                "totalExecCount": counter(used.get("total_exec_count")),
                "totalRowsReturned": counter(used.get("total_rows_returned")),
                "lastUsed": state.text(used.get("last_used_iso")),
                "logicalReads": segments.statistic("INDEX", own, "logical reads"),
                "rowLockWaits": segments.statistic("INDEX", own, "row lock waits"),
            }
        )
    complete = _whole(catalog.rows) and None not in unusable
    total = str(unusable.count(True)) if complete else None
    state.vital_signs.append(
        metric("schema_unusable_indexes", "Unusable schema indexes", total, "count", SCHEMA, source)
    )
    vital = state.sections["vital-signs"]
    vital.skipped = vital.failed = False


def _unusable_partitions(state: State, schema: str) -> tuple[dict[str, int | None], bool]:
    """The unusable partitions of the indexes that have some, and whether the other indexes are known to have none."""
    binds, cap = {"schema": schema}, state.limits.max_indexes
    rows = state.rows("indexes", "SYS.ALL_IND_PARTITIONS", sql.UNUSABLE_INDEX_PARTITIONS, binds, cap, SCHEMA)
    found = _values(rows)
    parts = {row["index_name"]: integer(row["unusable_partitions"]) for row in found if row["index_name"] is not None}
    return parts, _whole(rows)


def _broken_parts(row: Row, partitions: tuple[dict[str, int | None], bool]) -> int | None:
    if not _flag(row["partitioned"]):
        return 0
    found, whole = partitions
    name, left_out = row["index_name"], str(row["index_type"]).upper() == "DOMAIN"  # by the statement
    return found.get(name, 0 if whole and not left_out and name is not None else None)


def _status(status: str | None, partitioned: bool, broken: int | None) -> str | None:
    """A partitioned index has the status N/A: its partitions tell."""
    if not partitioned or status is None or status.upper() != "N/A" or broken is None:
        return status
    return "UNUSABLE_PARTITIONS" if broken else "PARTITIONED_VALID"


def _usage(state: State, schema: str) -> dict[str, Row]:
    section = state.sections["indexes"]
    binds, cap = {"schema": schema}, state.limits.max_indexes
    outcome = state.query("indexes", _USAGE, sql.DBA_INDEX_USAGE_BY_OWNER, binds, cap, SCHEMA)
    if outcome.rows is None:
        section.reason(_NO_USAGE if outcome.denied else outcome.reason)
        if outcome.denied:
            section.suggest(grant_hint(_USAGE, _USAGE_INFO))
        return {}
    info = state.query("indexes", _USAGE_INFO, sql.INDEX_USAGE_INFO, {}, 1, CONTAINER)
    for row in _values(info.rows):
        mode = "ALL" if counter(row["index_stats_collection_type"]) == "0" else "SAMPLED"
        flushed = state.text(row["last_flush_iso"])
        section.suggest(
            f"Index usage counters come from {_USAGE} ({mode} collection, flushed periodically"
            f"{f'; last flush {flushed}' if flushed else ''}). Missing or zero access counts never prove an index is "
            "safe to drop."
        )
    return {row["index_name"]: row for row in outcome.rows.values if row["index_name"] is not None}


def _supporting_indexes(state: State, schema: str) -> tuple[set[tuple[str, str]], bool]:
    """The indexes, by table and name, whose leading columns are those of a foreign key in any order, and whether the
    others are known to support none."""
    binds = {"schema": schema}
    key_rows = state.rows("indexes", "SYS.ALL_CONSTRAINTS", sql.FOREIGN_KEY_COLUMNS, binds, _FOREIGN_KEYS, SCHEMA)
    column_rows = state.rows("indexes", "SYS.ALL_IND_COLUMNS", sql.INDEX_LEADING_COLUMNS, binds, _INDEX_COLUMNS, SCHEMA)
    keys: dict[tuple[Any, Any], set[Any]] = defaultdict(set)  # any of the names can be null
    for row in _values(key_rows):
        keys[row["table_name"], row["constraint_name"]].add(row["column_name"])
    if keys and not _whole(key_rows):
        keys.popitem()  # the last key may have more columns than were read
    by_table: dict[str, set[frozenset[str]]] = defaultdict(set)
    for (table, constraint), columns in keys.items():
        if None not in (table, constraint, *columns):
            by_table[table].add(frozenset(columns))
    leading: dict[tuple[Any, Any], set[Any]] = defaultdict(set)
    supporting: set[tuple[str, str]] = set()
    for row in _values(column_rows):  # in the order of the columns
        index = row["table_name"], row["index_name"]
        leading[index].add(row["column_name"])
        if None not in index and leading[index] in by_table.get(index[0], ()):
            supporting.add(index)
    return supporting, _whole(key_rows) and _whole(column_rows)


def _tables(state: State, schema: str, segments: _Segments) -> None:
    source, binds = "SYS.ALL_TABLES", {"schema": schema}
    catalog = state.query("tables", source, sql.TABLES_CATALOG, binds, state.limits.max_tables, SCHEMA)
    if catalog.rows is None:
        state.give_up("tables", catalog)
        return
    lob_rows = state.rows("tables", "SYS.ALL_LOBS", sql.SCHEMA_LOBS, binds, state.limits.max_tables * 4, SCHEMA)
    lobs: dict[str, list[str]] = defaultdict(list)
    for row in _values(lob_rows):
        if row["table_name"] is not None:
            lobs[row["table_name"]] += [row[column] for column in ("segment_name", "index_name") if row[column]]
    all_sizes = segments.read("tables")
    for row in catalog.rows.values:
        name = row["table_name"]
        lob_sizes = [segments.lobs.get(lob) for lob in lobs.get(name, ())]
        state.tables.append(
            {
                "schemaName": state.exposed("oracle.schema", schema),
                "tableName": state.text(name),
                "organization": _organization(state, row),
                "partitioned": bool(_flag(row["partitioned"])),
                "estimatedRows": counter(row["num_rows"]),
                "blocks": counter(row["blocks"]),
                "segmentBytes": _number(segments.tables.get(name)),
                "lobBytes": _lob_bytes(lob_sizes, _whole(lob_rows), all_sizes),
                "lastAnalyzed": state.text(row["last_analyzed_iso"]),
                "insertsSinceAnalyze": counter(row["inserts"]),
                "updatesSinceAnalyze": counter(row["updates"]),
                "deletesSinceAnalyze": counter(row["deletes"]),
                "truncatedSinceAnalyze": _flag(row["truncated"]),
                "logicalReads": segments.statistic("TABLE", name, "logical reads"),
                "physicalReads": segments.statistic("TABLE", name, "physical reads"),
                "rowLockWaits": segments.statistic("TABLE", name, "row lock waits"),
            }
        )


def _lob_bytes(sizes: list[int | None], all_lobs: bool, all_sizes: bool) -> str | None:
    """The sum, or None when a part of it may be missing. A LOB without a segment has not stored anything yet."""
    known = [size for size in sizes if size is not None]
    if not known or not all_lobs or (len(known) < len(sizes) and not all_sizes):
        return None
    return str(sum(known))


def _organization(state: State, row: Row) -> str:
    return "TEMPORARY" if str(row["temporary"]).upper() == "Y" else state.text(row["iot_type"]) or "HEAP"
