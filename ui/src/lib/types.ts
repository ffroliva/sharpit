/** Contract DTOs (docs/reference/BOOTUI-CONTRACT-MVP.md), only the fields the views read. */
import type { PANEL_04_IMPLEMENTED } from './panels04';

/** A 0.4 panel id (one flag module each under `lib/panels04/`). */
export type Panel04Id = keyof typeof PANEL_04_IMPLEMENTED;

export interface Panel {
  id: string;
  title: string;
  available: boolean;
  unavailableReason: string | null;
  enabled: boolean;
  readOnly: boolean;
  readOnlyReason: string | null;
}

export interface Overview {
  bootUiVersion: string;
  applicationName: string | null;
  frameworkName: string;
  frameworkVersion: string | null;
  javaVersion: string | null;
  javaVendor: string | null;
  activeProfiles: string[];
  defaultProfiles: string[];
  webApplicationType: string | null;
  serverPort: number | null;
  managementPort: number | null;
  contextPath: string | null;
  startupTimeMillis: number | null;
  activation: { enabled: boolean; localhostOnly: boolean; reason: string; warnings: string[] };
  openApiUrl: string | null;
}

export interface Property {
  name: string;
  value: unknown;
  source: string;
  origin: string | null;
  masked: boolean;
  override: boolean;
  description: string | null;
  defaultValue: unknown;
}

/** A key the app declares or reads but nobody set; `description` is a field's text or the `file.py:line` reading it. */
export interface PropertySuggestion {
  name: string;
  type: string | null;
  description: string | null;
  defaultValue: unknown;
}

export interface Logger {
  name: string;
  configuredLevel: string | null;
  effectiveLevel: string | null;
}

export interface Mapping {
  method: string;
  pattern: string;
  handler: string | null;
  produces: string | null;
  consumes: string | null;
}

export interface BeanRow {
  name: string;
  type: string | null;
  scope: string | null;
  resource: string | null;
  dependencies: string[];
  aliases: string[];
  classification: string;
}

export interface Vulnerability {
  id: string;
  summary: string | null;
  severity: string;
  score: number | null;
  cvssVersion: string | null;
  aliases: string[];
  references: string[];
  fixedVersions: string[];
  fixAvailable: boolean;
  dismissed: boolean;
  details?: string | null;
  triage?: { state: string; vexState: string | null; justification: string | null } | null;
  epssScore?: number | null;
  epssPercentile?: number | null;
  advisorySymbols?: string[];
  advisorySymbolSource?: string | null;
  runtimeReach?: Record<string, unknown> | null;
}

export interface DependencyLicenseEntry {
  value: string;
  spdxId: string | null;
  category: string;
  source: string;
}

export interface DependencyLicense {
  entries: DependencyLicenseEntry[];
  incomplete: boolean;
}

export interface DependencyAssessment {
  queryComplete: boolean;
  detailAssessmentComplete: boolean;
  unassessedAdvisoryIds: string[];
  unassessedAdvisoryCount: number;
}

export interface Dependency {
  packageName: string;
  version: string;
  vulnerabilityCount: number;
  highestSeverity: string;
  vulnerabilities: Vulnerability[];
  assessment?: DependencyAssessment;
  license?: DependencyLicense | null;
  groupId?: string;
  artifactId?: string;
  source?: string;
  runtimeReach?: Record<string, unknown> | null;
}

export interface VulnReport {
  scanningEnabled: boolean;
  total: number;
  vulnerable: number;
  severityCounts: { severity: string; count: number }[];
  scan: {
    scanner: string;
    status: string;
    message: string;
    scannedAt: number | null;
    packagesScanned: number;
    packagesSkipped: number;
    vulnerabilitiesFound: number;
  };
  dependencies: Dependency[];
  evidence?: { usable: boolean; coverageComplete: boolean; limitations: string[] } | null;
  coverage?: {
    status: string;
    archivesFound: number;
    archivesIdentified: number;
    archivesUnidentified: number;
    unidentifiedArchives: string[];
    unidentifiedArchivesTruncated: boolean;
    archivesFirstParty: number;
    firstPartyArchives: string[];
    firstPartyArchivesTruncated: boolean;
  } | null;
  runtimeReach?: Record<string, unknown> | null;
}

export interface ToolInfo {
  name: string;
  description: string;
  panel: string;
  action: boolean;
  panelEnabled: boolean;
  panelReadOnly: boolean;
  command?: string;
}

/** `McpServerStatus` and `CliServerStatus` share these fields. */
export interface ServerStatus {
  enabled: boolean;
  configuredMode?: string;
  overridden?: boolean;
  serverName: string;
  serverVersion: string;
  endpoint: string;
  protocolVersion?: string;
  maxResults: number;
  callCount: number;
  totalLatencyMillis: number;
  capacityRefusals: number;
  timeouts: number;
  responseLimitRefusals?: number;
  toolCount: number;
  tools: ToolInfo[];
}

/** HttpExchangeDto (spec 7.1); `timestamp` is an ISO-8601 string. */
export interface HttpHeader { name: string; values: string[]; masked: boolean }
export interface HttpExchange {
  id: string;
  timestamp: string;
  method: string;
  path: string;
  query: string | null;
  uri: string;
  status: number;
  statusFamily: string;
  durationMs: number;
  responseSizeBytes: number | null;
  remoteAddress: string | null;
  principal: string | null;
  traceId: string | null;
  requestHeaders: HttpHeader[];
  responseHeaders: HttpHeader[];
}

export interface ExceptionGroup {
  id: string;
  exceptionClassName: string;
  message: string | null;
  count: number;
  firstSeen: number;
  lastSeen: number;
  location: string | null;
  applicationException: boolean;
  lastRequestMethod: string | null;
  lastRequestPath: string | null;
  status: 'OPEN' | 'ACKNOWLEDGED' | 'RESOLVED';
  regressionCount: number;
}
export interface ExceptionFrame { declaringClass: string; methodName: string; fileName: string | null; lineNumber: number; applicationFrame: boolean }
export interface ExceptionDetail {
  group: ExceptionGroup;
  frames: ExceptionFrame[];
  causes: { exceptionClassName: string; message: string | null; frames: ExceptionFrame[]; commonFrames: number }[];
  occurrences: { timestamp: number; thread: string | null; requestMethod: string | null; requestPath: string | null; handler: string | null; source: string; traceId: string | null }[];
}

export interface ActivityEntry {
  id: string;
  type: 'REQUEST' | 'SQL' | 'EXCEPTION';
  timestamp: number;
  severity: 'OK' | 'WARN' | 'SLOW' | 'ERROR';
  summary: string;
  detail: string | null;
  durationMs: number | null;
  method: string | null;
  path: string | null;
  status: number | null;
  profileable: boolean;
  sqlNPlusOneSuspected: boolean;
}
export interface ActivitySampling {
  aboveThreshold: boolean | null;
  thresholdPerSecond: number | null;
  sampledRequests: number | null;
  unsampledRequests: number | null;
}
export interface ActivityReport {
  available: boolean;
  entries: ActivityEntry[];
  kpis: Record<string, number | string | null>;
  sources: string[];
  warnings: string[];
  sampling?: ActivitySampling | null; // null: sampling is off; missing: not known
}
export interface SqlGroup { sql: string; category: string; executions: number; totalDurationMillis: number; maxDurationMillis: number; potentialNPlusOne: boolean; callSites: string[] }
export interface RequestProfile {
  available: boolean;
  unavailableReason: string | null;
  request: (Partial<ActivityEntry> & { method?: string | null; path?: string | null; summary?: string | null; requestId?: string | null }) | null;
  sqlGroups: SqlGroup[];
  sqlCorrelationApproximate: boolean;
  exceptions: { exceptionClassName?: string; message?: string | null }[];
  timing: { totalMs: number | null; sqlMs: number | null; sqlCount: number | null; sqlPercent: number | null } | null;
  notes: string[];
  childrenSampled?: boolean | null;
}

export interface RequestTimelineItem {
  source: string;
  label: string;
  detail: string | null;
  offsetMillis: number;
  durationMicros: number | null;
  severity: string;
  thread: string | null;
  threadKind: string | null;
}

export interface RequestGcPause {
  collector: string;
  gcId: number;
  retained: boolean;
  offsetMillis: number | null;
  pauseMillis: number | null;
  cause: string | null;
}

export interface RequestOrmSummary {
  sessions: number;
  statementsIncomplete: boolean;
  statements: number | null;
  statementMicros: number | null;
  connectionAcquisitions: number | null;
  flushes: number | null;
  autoFlushes: number | null;
  unknownFlushes: number | null;
  flushMicros: number | null;
  autoFlushMicros: number | null;
  unknownFlushMicros: number | null;
  dirtyEntities: number | null;
  entitiesInContext: number | null;
  entitiesLowerBound: boolean;
  l2Hits: number | null;
  l2Misses: number | null;
  l2Puts: number | null;
}

export interface RequestRouteComparison {
  route: string;
  requests: number;
  p50Micros: number | null;
  p95Micros: number | null;
  durationMicros: number;
  standing: string | null;
  minimumRequests: number;
}

export interface RequestTouchedResources {
  tables: string[];
  dataSources: string[];
  transactions: string[];
  caches: string[];
  messages: string[];
  restCalls: string[];
  logTemplates: string[];
  models: string[];
}

export interface RequestJournalProfile {
  available: boolean;
  unavailableReason: string | null;
  requestId: string | null;
  route: string | null;
  startedAt: number | null;
  durationMicros: number | null;
  status: number | null;
  timeline: RequestTimelineItem[];
  gcPauses: RequestGcPause[];
  routeComparison: RequestRouteComparison | null;
  touched: RequestTouchedResources;
  notes: string[];
  orm: RequestOrmSummary | null;
}

export interface LogLine { timestamp: number; level: string; logger: string; message: string; thread: string | null }

export interface StartupTag { key: string; value: string }
export interface StartupStep { id: number; parentId: number | null; name: string; durationMs: number; tags: StartupTag[] }
export interface StartupReport { steps: StartupStep[] }

export interface ScheduledTask { runnable: string | null; triggerType: string; expression: string | null; initialDelayMs: number | null; timeUnit: string | null }
export interface ScheduledReport { schedulingPresent: boolean; total: number; tasks: ScheduledTask[] }

export interface MetricTag { key: string; values?: string[]; value?: string; truncated?: boolean }
export interface MetricMeasurement { statistic: string; value: number | null }
export interface MetricMeter { name: string; description: string | null; baseUnit: string | null; type: string; availableTags: MetricTag[]; provenance: unknown }
export interface MetricGroup { id: string; label: string; contributor: string | null; summary: string | null; interpretation: string | null; meterCount: number; describedMeterCount: number; families: string[]; commonTagKeys: string[]; baseUnits: string[] }
export interface MetricPage { total: number; matched: number; offset: number; limit: number; returned: number; hasMore: boolean }
export interface MetricsReport { metricsAvailable: boolean; total: number; meters: MetricMeter[]; availableTypes: string[]; page: MetricPage; groups: MetricGroup[]; catalogueVersion: string | null }
export interface MetricSample { tags: { key: string; value: string }[]; measurements: MetricMeasurement[] }
export interface MetricDetail { metricsAvailable: boolean; name: string; description: string | null; baseUnit: string | null; type: string; measurements: MetricMeasurement[]; availableTags: MetricTag[]; samples: MetricSample[]; totalSamples: number; samplePage: MetricPage; samplesTruncated: boolean; provenance: unknown }

export interface RuntimeInsightCheck { kind: string; title: string; status: string; eligibleRequests: number; findings: number; reason: string | null }
export interface RuntimeInsightObservation { id: string; kind: string; subject: string; status: string; sentence: string; eligible: number | null; affected: number; minimumTier: string; whatToCheck: string[]; exemplarRequestIds: string[]; evidenceRows: number; limitations: string[]; listed: boolean; unlistedReason: string | null }
export interface RuntimeInsightCoverage { source: string; events: number; byRequestId: number; byExecutionId: number; byTraceId: number; unlinked: number; dropped: number }
export interface RuntimeInsightWindow {
  runId: string | null;
  firstEventAt: number | null;
  lastEventAt: number | null;
  retainedEvents: number | null;
  requests: number | null;
  evictedEvents: number | null;
  droppedEvents: number | null;
  recordingClears?: number;
  captureInterrupted?: boolean;
  unsampledRequests?: number | null;
}
export interface RuntimeInsightsReport { available: boolean; unavailableReason: string | null; window: RuntimeInsightWindow | null; coverage: RuntimeInsightCoverage[]; checks: RuntimeInsightCheck[]; observations: RuntimeInsightObservation[]; limitations: string[]; notExercised: string[]; notExercisedOmitted: number }
export interface RuntimeInsightEvidence { available: boolean; unavailableReason: string | null; observation: RuntimeInsightObservation | null; columns: string[]; rows: { cells: string[] }[]; truncated: number | boolean }

export type ResourceProfileState = 'IDLE' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'UNAVAILABLE';
export type ResourceProfileDiffStatus = 'GREW' | 'SHRANK' | 'UNCHANGED' | 'NEW' | 'GONE';
export type ResourceProfileBaselineSource = 'PINNED' | 'PREVIOUS_RECORDING';

export interface RuntimeResourceProfileFrame {
  frame: string;
  samples: number;
}

export interface RuntimeResourceProfileRoute {
  route: string;
  requests: number;
  cpuSamples: number;
  allocatedBytes: number | null;
  virtualThreads: boolean;
  hotFrames: RuntimeResourceProfileFrame[];
  pinnedEvents: number | null;
  pinnedDurationMicros: number | null;
  pinnedFrames: RuntimeResourceProfileFrame[];
}

export interface RuntimeResourceProfileFrameDiff {
  frame: string;
  status: ResourceProfileDiffStatus | string;
  baselineSamples: number;
  currentSamples: number;
  deltaSamples: number;
  baselineShare: number;
  currentShare: number;
  deltaShare: number;
}

export interface RuntimeResourceProfileRouteDiff {
  route: string;
  status: ResourceProfileDiffStatus | string;
  baselineRequests: number;
  currentRequests: number;
  deltaRequests: number;
  baselineCpuSamples: number;
  currentCpuSamples: number;
  deltaCpuSamples: number;
  baselineCpuShare: number;
  currentCpuShare: number;
  deltaCpuShare: number;
  baselineAllocatedBytes: number | null;
  currentAllocatedBytes: number | null;
  deltaAllocatedBytes: number | null;
  baselinePinnedEvents: number | null;
  currentPinnedEvents: number | null;
  deltaPinnedEvents: number | null;
  baselinePinnedDurationMicros: number | null;
  currentPinnedDurationMicros: number | null;
  deltaPinnedDurationMicros: number | null;
  frameChanges: RuntimeResourceProfileFrameDiff[];
}

export interface RuntimeResourceProfileComparison {
  baselineSource: ResourceProfileBaselineSource;
  baselineSampler: string | null;
  baselineStartedAt: number | null;
  baselineFinishedAt: number | null;
  baselineCpuSamples: number;
  deltaCpuSamples: number;
  baselineRequests: number;
  deltaRequests: number;
  baselinePinnedEvents: number | null;
  deltaPinnedEvents: number | null;
  baselinePinnedDurationMicros: number | null;
  deltaPinnedDurationMicros: number | null;
  routes: RuntimeResourceProfileRouteDiff[];
  routesOmitted: number;
}

export interface RuntimeResourceProfile {
  state: ResourceProfileState;
  reason: string | null;
  sampler: string | null;
  startedAt: number | null;
  endsAt: number | null;
  finishedAt: number | null;
  maxDurationSeconds: number;
  cpuSamples: number;
  outsideSamples: number;
  requests: number;
  virtualThreadPinningSupported: boolean;
  pinnedEvents: number | null;
  outsidePinnedEvents: number | null;
  pinnedDurationMicros: number | null;
  routes: RuntimeResourceProfileRoute[];
  routesOmitted: number;
  limitations: string[];
  baselinePinned?: boolean;
  baselineStartedAt?: number | null;
  baselineFinishedAt?: number | null;
  comparison?: RuntimeResourceProfileComparison | null;
}

export interface PentestingFinding { id: string; title: string; owaspCategory: string; severity: string; confidence: string; target: string; evidence: string; recommendation: string; learnMoreUrl: string | null; heuristic: boolean; dismissed: boolean }
export interface PentestingReport { localOnly: boolean; disclaimer: string; checksRun: number; findingsFound: number; severityCounts: { severity: string; count: number }[]; scan: { scanner: string; status: string; message: string; scannedAt: number | null; checksRun: number; findingsFound: number }; coverage: { category: string; status: string; description: string }[]; findings: PentestingFinding[]; evidence: { usable: boolean; coverageComplete: boolean; limitations: string[] } }

export interface ThreadRow {
  id: number; name: string; state: string; priority: number; daemon: boolean; virtual: boolean;
  cpuTimeMillis: number | null; userTimeMillis: number | null; blockedCount: number; waitedCount: number;
  inNative: boolean; suspended: boolean; deadlocked: boolean; lockName: string | null;
  lockOwnerId: number | null; lockOwnerName: string | null; stackTrace: string[];
}
export interface AsyncTask { name: string; coroutine: string | null; state: string; stackTrace: string[]; request: { method: string; path: string; ageMs: number } | null }
export interface ThreadReport {
  available: boolean;
  unavailableReason: string | null;
  capturedAt: number | null;
  totalThreads: number;
  daemonThreads: number;
  peakThreads: number;
  startedThreadCount: number;
  virtualThreadsSupported: boolean;
  cpuTimeSupported: boolean;
  deadlockDetected: boolean;
  deadlockedThreadIds: number[];
  stateCounts: { state: string; count: number }[];
  threads: ThreadRow[];
  page: { total: number; matched: number; offset: number; limit: number; returned: number; hasMore: boolean };
  tasks: AsyncTask[];
  taskCount: number;
  warnings: string[];
}

export interface SetupStep { title: string; description: string; snippets: string[] }
export interface HealthNode {
  name: string;
  status: string;
  details: Record<string, unknown> | null;
  components: HealthNode[];
  available: boolean;
  unavailableReason: string | null;
  guidanceReason: string | null;
  setup: SetupStep[];
}

export interface ProbeResult {
  status: number;
  statusText: string;
  headers: Record<string, string>;
  body: string | null;
  durationMs: number;
  error: string | null;
  truncated: boolean;
}

export interface SqlTraceEntry {
  id: number;
  timestamp: number;
  sql: string;
  statementType: string;
  category: string;
  durationMillis: number;
  success: boolean;
  errorMessage: string | null;
  affectedRows: number | null;
  slow: boolean;
  traceId: string | null;
  callSite: string | null;
}
export interface SqlTraceReport {
  available: boolean;
  unavailableReason: string | null;
  capturing: boolean;
  captureParameters: boolean;
  bufferSize: number;
  totalCaptured: number;
  slowQueryThresholdMillis: number;
  dataSources: string[];
  entries: SqlTraceEntry[];
  topStatements: SqlGroup[];
  warnings: string[];
}

export interface PoolSnapshot { timestamp: number; active: number; idle: number; total: number; pending: number | null }
export interface Pool {
  poolName: string;
  username: string | null;
  driverClassName: string;
  maximumPoolSize: number | null;
  connectionTimeoutMs: number | null;
  maxLifetimeMs: number | null;
  autoCommit: boolean;
  available: boolean;
  unavailableReason: string | null;
  snapshot: PoolSnapshot | null;
}
export interface PoolsReport { hikariPresent: boolean; total: number; pools: Pool[] }

/** What was recorded of a pool's checkouts. Null: not measured, never zero. */
export interface PoolSizingObserved {
  captureActive: boolean;
  staleOrIncomplete: boolean;
  completedCheckouts: number | null;
  inFlightCheckouts: number | null;
  poolTimeoutFailures: number | null;
  connectionErrors: number | null;
  peakActiveConnections: number | null;
  p99ActiveConnections: number | null;
  meanActiveConnections: number | null;
  peakQueuedWaiters: number | null;
  p99QueueWaitMs: number | null;
  nonSqlHoldPercent: number | null;
  outboundCallHoldPercent: number | null;
  maxConcurrentConnectionsPerRequest: number | null;
}
export interface PoolSizing {
  poolName: string;
  implementation: string;
  currentMaximumPoolSize: number | null;
  connectionTimeoutMs: number | null;
  status: string;
  headline: string;
  explanation: string | null;
  runtimeInsightsObservationId: string | null;
  observed: PoolSizingObserved;
  configuration: { mappingNote: string; reloadRequirement: string };
  limitations: string[];
  validationSteps: string[];
}
export interface PoolSizingReport { poolLibraryPresent: boolean; framework: string; total: number; pools: PoolSizing[] }

export interface AlembicMigration { version: string; description: string | null; script: string | null; state: string }
export interface AlembicDatabase {
  name: string;
  currentVersion: string | null;
  applied: number;
  pending: number;
  total: number;
  migrations: AlembicMigration[];
  checkedAt: number | null;
  unavailableReason: string | null;
}
export interface AlembicReport { alembicPresent: boolean; configPath: string | null; total: number; heads: string[]; databases: AlembicDatabase[] }

/** `RuleResult` (spec 8); REST API reports list only failing rules, dismissed ones included. */
export interface AdvisorRule {
  id: string;
  name: string;
  category: string;
  severity: string;
  description: string;
  status: string;
  violationCount: number;
  sampleViolations: string[];
  recommendation: string | null;
  learnMoreUrl: string | null;
  dismissed: boolean;
}
/** What every advisor report shares; `results` is absent on Vulnerabilities, whose view lists findings itself. */
export interface AdvisorReport {
  scan: { status: string; message: string; scannedAt: number | null };
  severityCounts: { severity: string; count: number }[];
  evidence?: { usable: boolean; coverageComplete: boolean; limitations: string[] };
  results?: AdvisorRule[];
  violationDetails?: { scanId: string | null };
  exposure?: RestApiExposure | null;
}

export interface RestApiExposureEndpoint {
  method: string;
  path: string;
  documentation: string;
  authentication: string;
  undocumented: boolean;
  unauthenticatedMutation: boolean;
}

export interface RestApiExposure {
  status: string;
  source: string;
  message: string;
  undocumentedCount: number | null;
  unauthenticatedMutationCount: number | null;
  unclassifiedRoutes: number | null;
  truncated: boolean | null;
  endpoints: RestApiExposureEndpoint[] | null;
}
export interface RestApiReport extends AdvisorReport {
  localOnly: boolean;
  disclaimer: string;
  basePackages: string[];
  controllersAnalyzed: number;
  handlersAnalyzed: number;
  rulesEvaluated: number;
  violationsFound: number;
  scan: {
    analyzer: string;
    status: string;
    message: string;
    scannedAt: number | null;
    rulesEvaluated: number;
    controllersAnalyzed: number;
    handlersAnalyzed: number;
    violationsFound: number;
  };
  evidence: { usable: boolean; coverageComplete: boolean; limitations: string[] };
  results: AdvisorRule[];
  violationDetails: {
    scanId: string | null;
    total: number;
    retained: number;
    retentionLimit: number;
    truncated: boolean;
    locationNotes: string[];
    changes: Record<string, unknown> | null;
  };
  exposure: RestApiExposure | null;
}
export interface ViolationsPage { scanId?: string; violations: string[]; fingerprints?: string[]; page: { offset: number; returned: number; hasMore: boolean } }

export interface SideEffectsHook {
  id: string;
  type: string;
  transformed?: boolean | null;
  selfTest?: boolean | null;
  recorded?: number | null;
}

export interface SideEffectsSensor {
  id: string;
  group: string;
  label: string;
  state: string;
  reason: string | null;
  rows: number;
  occurrences: number;
  dropped: number;
  hooks: SideEffectsHook[];
  toggle?: { id: string; state: string; overridden: boolean } | null;
}

export interface SideEffectsReport {
  available: boolean;
  unavailableReason: string | null;
  sensors: SideEffectsSensor[];
  limitations: string[];
  requestsNotSampled?: number | null;
}

export interface SideEffectsRow {
  scope: string;
  attribution: string | null;
  sensor: string;
  kind: string | null;
  target: string | null;
  callSite: string | null;
  insideMethod: string | null;
  origin: string | null;
  location: string | null;
  count: number;
  failed: number;
  completed: number;
  nonZeroExits: number;
  lastExitStatus: number | null;
  totalMillis: number;
  maxMillis: number;
  firstSeen: number;
  lastSeen: number;
  exemplarRequestIds: string[];
  client: string | null;
  capture: string | null;
  capturedBy: string | null;
  leftRunning: number;
  requests: number;
  parameter: string | null;
  detail: string | null;
}

export interface SideEffectsSensorReport {
  available: boolean;
  unavailableReason: string | null;
  sensor: SideEffectsSensor | null;
  rows: SideEffectsRow[];
  page: { total: number; matched: number; offset: number; limit: number; returned: number; hasMore: boolean };
  limitations: string[];
  requestsNotSampled?: number | null;
}
