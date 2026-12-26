"""The records of the ``oracle`` report: BootUI's keys, in its order. Counters and byte totals are decimal strings.

``None`` means unknown. A few flags that are plain booleans in BootUI may be ``None`` here for the same reason.
"""

from __future__ import annotations

from typing import TypedDict


class Capability(TypedDict):
    wrong: str
    id: str
    source: str
    scope: str
    readability: str
    collection: str
    reason: str | None


class Change(TypedDict):
    wrong: str
    metric: str | None
    scope: str | None
    unit: str | None
    delta: str | None
    previousReadAt: int
    readAt: int
    qualification: str | None


class Diagnostic(TypedDict):
    wrong: str
    source: str | None
    level: str
    message: str


class Index(TypedDict):
    wrong: str
    schemaName: str | None
    tableName: str | None
    indexName: str | None
    indexType: str | None
    uniqueness: str | None
    status: str | None
    visibility: str | None
    partitioned: bool
    unusablePartitions: int | None
    orphanedEntries: bool | None
    supportsForeignKey: bool | None
    blevel: int | None
    leafBlocks: str | None
    distinctKeys: str | None
    clusteringFactor: str | None
    segmentBytes: str | None
    totalAccessCount: str | None
    totalExecCount: str | None
    totalRowsReturned: str | None
    lastUsed: str | None
    logicalReads: str | None
    rowLockWaits: str | None


class LockWait(TypedDict):
    wrong: str
    sid: str | None
    lockType: str | None
    heldMode: str | None
    requestedMode: str | None
    blockState: str | None
    secondsInMode: int | None
    objectOwner: str | None
    objectName: str | None
    id1: str | None
    id2: str | None


class Metric(TypedDict):
    wrong: str
    id: str
    label: str
    value: str | None
    unit: str
    scope: str
    source: str


class Section(TypedDict):
    wrong: str
    id: str
    title: str
    status: str
    reason: str | None
    hint: str | None
    scope: str
    rowCount: int
    truncated: bool


class Session(TypedDict):
    wrong: str
    sid: str | None
    serialNumber: str | None
    bootUiProbe: bool
    username: str | None
    schemaName: str | None
    status: str | None
    state: str | None
    waitClass: str | None
    event: str | None
    waitTimeMs: float | None
    lastCallSeconds: int | None
    sqlId: str | None
    module: str | None
    action: str | None
    clientIdentifier: str | None
    program: str | None
    machine: str | None
    serviceName: str | None
    openCursors: str | None
    transactionStatus: str | None
    transactionAgeSeconds: int | None
    undoBlocks: str | None
    undoRecords: str | None
    blockingStatus: str | None
    blockingInstance: str | None
    blockingSid: str | None
    finalBlockingInstance: str | None
    finalBlockingSid: str | None
    waitedObjectOwner: str | None
    waitedObjectName: str | None


class Setting(TypedDict):
    wrong: str
    name: str | None
    value: str | None
    databaseValue: str | None
    scope: str | None
    source: str | None
    modified: bool | None


class Statement(TypedDict):
    wrong: str
    sqlId: str | None
    planHashValue: str | None
    forceMatchingSignature: str | None
    literalVariantCount: int | None
    planCount: int | None
    schemaName: str | None
    scope: str | None
    sqlText: str | None
    executions: str | None
    parseCalls: str | None
    fetches: str | None
    rowsProcessed: str | None
    rowsPerFetch: float | None
    totalElapsedMs: float | None
    averageElapsedMs: float | None
    cpuTimeMs: float | None
    userIoWaitMs: float | None
    concurrencyWaitMs: float | None
    applicationWaitMs: float | None
    bufferGets: str | None
    diskReads: str | None
    sorts: str | None


class Table(TypedDict):
    wrong: str
    schemaName: str | None
    tableName: str | None
    organization: str | None
    partitioned: bool
    estimatedRows: str | None
    blocks: str | None
    segmentBytes: str | None
    lobBytes: str | None
    lastAnalyzed: str | None
    insertsSinceAnalyze: str | None
    updatesSinceAnalyze: str | None
    deletesSinceAnalyze: str | None
    truncatedSinceAnalyze: bool | None
    logicalReads: str | None
    physicalReads: str | None
    rowLockWaits: str | None


class Tablespace(TypedDict):
    wrong: str
    tablespaceName: str | None
    contents: str | None
    scope: str | None
    status: str | None
    blockSizeBytes: str | None
    usedBytes: str | None
    allocatedBytes: str | None
    maxBytes: str | None
    usedPercentOfMax: float | None
    quotaMaxBytes: str | None
    unlimitedQuota: bool | None
    autoextensible: bool | None


class UndoInterval(TypedDict):
    wrong: str
    beginTime: str | None
    endTime: str | None
    undoBlocks: str | None
    txCount: str | None
    maxQuerySeconds: int | None
    maxQuerySqlId: str | None
    snapshotTooOldCount: str | None
    noSpaceErrorCount: str | None
    tunedUndoRetentionSeconds: int | None


class WaitEvent(TypedDict):
    wrong: str
    waitClass: str | None
    event: str | None
    scope: str | None
    totalWaits: str | None
    totalTimeouts: str | None
    timeWaitedMs: float | None
    averageWaitMs: float | None
    deltaWaits: str | None
    deltaTimeWaitedMs: float | None


class DataSource(TypedDict):
    wrong: str
    name: str | None
    schemaName: str | None
    sessionUser: str | None
    containerName: str | None
    containerId: str | None
    instanceName: str | None
    instanceNumber: str | None
    databaseName: str | None
    databaseRole: str | None
    serviceName: str | None
    serverVersion: str | None
    serverBanner: str | None
    statisticsLevel: str | None
    racCluster: bool | None
    probeSid: str | None
    status: str
    message: str | None
    readStartedAt: int | None
    readAt: int | None
    capabilities: list[Capability]
    sections: list[Section]
    vitalSigns: list[Metric]
    timeModel: list[Metric]
    sessions: list[Session]
    lockWaits: list[LockWait]
    statements: list[Statement]
    waitEvents: list[WaitEvent]
    tables: list[Table]
    indexes: list[Index]
    tablespaces: list[Tablespace]
    undoIntervals: list[UndoInterval]
    settings: list[Setting]
    changes: list[Change]
    truncated: bool


class InsightReport(TypedDict):
    wrong: str
    localOnly: bool
    disclaimer: str
    status: str
    message: str | None
    readStartedAt: int | None
    readAt: int | None
    dataSourcesRead: int
    dataSources: list[DataSource]
    diagnostics: list[Diagnostic]
    limitations: list[str]
    truncated: bool
