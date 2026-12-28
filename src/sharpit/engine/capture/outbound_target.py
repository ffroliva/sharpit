"""What the journal keeps of an outgoing call's address: scheme, host and the shape of the path.

A webhook's URL is its credential (``/services/T…/B…/…``, ``/bot<token>/sendMessage``, ``/webhook/abcdefghij``), and no
rule tells a short alphabetic secret from a resource name. So the path keeps the words of a fixed list, and a version
such as ``v1``; every other segment is ``{…}``, before anything is stored. A name that is not on the list is hidden too:
that costs a label, never a secret. The query, the fragment and the user information are never read.

The clients and ``urlsplit`` read an odd address differently, so what one takes for the host is a secret to another.
Of an address with a backslash, a control character or white space anywhere, or with ``%`` in its authority, only the
scheme is kept.
"""

from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

HIDDEN = "{…}"
MAX_URL, MAX_SEGMENTS = 8192, 12
_SCHEMES = frozenset({"http", "https", "ws", "wss", "http+unix"})
_OTHER_PROTOCOLS = frozenset({"file", "data", "ftp"})  # ``urllib.request`` opens them too
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT", "QUERY"})
_VERSION = re.compile(r"v\d{1,2}(?:\.\d{1,2})?(?:(?:alpha|beta)\d{0,2})?")
_IPV6 = re.compile(r"[0-9a-f:.]+")
# the authority of an IPv6 address with a zone: the one place where ``%`` is ordinary
_WITH_ZONE = re.compile(r"(?:[^@%]*@)?\[[0-9a-fA-F:.]+%[^\]@]*\](?::\d*)?")
_LABEL = re.compile(r"[a-z0-9_-]+")
_LABEL_PART = re.compile(r"[-_]")
_MANY_DIGITS = re.compile(r"\d\D*\d")
# a part of a host label is an identifier from 8 characters with digits (a number from 10), whatever it is over 20
_LONG_PART, _LONG_NUMBER, _LONGEST_PART = 8, 10, 20
_HEXADECIMAL = re.compile(r"(?=.*\d)[0-9a-f]{12,}")  # the parts of a label together

# fmt: off
_WORDS = frozenset(
    {
        "access", "account", "accounts", "action", "actions", "activate", "activities", "activity", "address",
        "addresses", "admin", "agent", "agents", "alert", "alerts", "all", "analytics", "answer", "answers", "api",
        "apis", "app", "application", "applications", "apps", "archive", "article", "articles", "asset", "assets",
        "assistant", "assistants", "attachment", "attachments", "attribute", "attributes", "audio", "audit", "auth",
        "authorizations", "authorize", "balance", "balances", "batch", "batches", "bill", "billing", "bills", "blob",
        "blobs", "board", "boards", "book", "booking", "bookings", "books", "bot", "bots", "branch", "branches",
        "bucket", "buckets", "bulk", "calendar", "calendars", "callback", "callbacks", "campaign", "campaigns",
        "cancel", "capture", "captures", "card", "cards", "cart", "carts", "catalog", "catalogs", "categories",
        "category", "certs", "channel", "channels", "charge", "charges", "chat", "check", "checkout", "checks",
        "cities", "classify", "client", "clients", "clone", "collection", "collections", "comment", "comments",
        "commit", "commits", "companies", "company", "completion", "completions", "config", "configuration",
        "configurations", "confirm", "connect", "connection", "connections", "contact", "contacts", "content",
        "contents", "conversation", "conversations", "convert", "copy", "count", "countries", "country", "coupon",
        "coupons", "create", "credential", "credentials", "credit", "currencies", "currency", "current", "customer",
        "customers", "dashboard", "dashboards", "data", "database", "databases", "dataset", "datasets", "delete",
        "deliveries", "delivery", "deploy", "deployment", "deployments", "detail", "details", "device", "devices",
        "diff", "discount", "discounts", "discovery", "dispatch", "dispatches", "document", "documents", "domain",
        "domains", "download", "downloads", "draft", "drafts", "echo", "edit", "edits", "email", "emails", "embed",
        "embedding", "embeddings", "employee", "employees", "endpoint", "endpoints", "entities", "entity",
        "environment", "environments", "error", "errors", "estimate", "event", "events", "example", "exchange",
        "execute", "execution", "executions", "export", "exports", "extract", "feature", "features", "feed",
        "feedback", "feeds", "file", "files", "filter", "find", "flag", "flags", "folder", "folders", "forecast",
        "form", "forms", "forward", "fulfillment", "fulfillments", "function", "functions", "generate", "generation",
        "generations", "geocode", "get", "gists", "graph", "graphql", "group", "groups", "health", "healthcheck",
        "healthy", "healthz", "heartbeat", "history", "home", "hook", "hooks", "host", "hosts", "html", "id",
        "identity", "image", "images", "import", "imports", "inbox", "index", "inference", "info", "ingest", "input",
        "instance", "instances", "integration", "integrations", "internal", "introspect", "inventories", "inventory",
        "invite", "invites", "invoice", "invoices", "issue", "issues", "item", "items", "job", "jobs", "json", "jwks",
        "key", "keys", "label", "labels", "language", "languages", "latest", "layer", "layers", "lead", "leads",
        "ledger", "library", "license", "licenses", "line", "lines", "link", "links", "list", "lists", "live",
        "livez", "locale", "locales", "location", "locations", "log", "login", "logout", "logs", "lookup", "mail",
        "manifest", "manifests", "map", "maps", "me", "media", "member", "members", "membership", "memberships",
        "memories", "memory", "merge", "message", "messages", "meta", "metadata", "metric", "metrics", "migrate",
        "mode", "model", "models", "moderation", "moderations", "module", "modules", "monitor", "monitors", "my",
        "name", "names", "namespace", "namespaces", "network", "networks", "new", "news", "next", "node", "nodes",
        "note", "notes", "notification", "notifications", "notify", "oauth", "object", "objects", "offer", "offers",
        "open", "openapi", "operation", "operations", "option", "options", "order", "orders", "org", "organization",
        "organizations", "orgs", "outbox", "output", "overview", "owner", "owners", "package", "packages", "page",
        "pages", "participant", "participants", "partner", "partners", "patch", "path", "pay", "payment", "payments",
        "payout", "payouts", "people", "permission", "permissions", "person", "phone", "photo", "photos", "ping",
        "pipeline", "pipelines", "plan", "plans", "playlist", "playlists", "plugin", "plugins", "pod", "pods",
        "policies", "policy", "pool", "post", "posts", "predict", "prediction", "predictions", "preference",
        "preferences", "preview", "price", "prices", "pricing", "private", "process", "product", "products",
        "profile", "profiles", "project", "projects", "prompt", "prompts", "properties", "property", "provider",
        "providers", "proxy", "public", "publish", "pull", "pulls", "purchase", "purchases", "push", "queries",
        "query", "question", "questions", "queue", "queues", "quota", "quote", "quotes", "raw", "read", "ready",
        "readyz", "realtime", "receipt", "receipts", "recipient", "recipients", "recommendation", "recommendations",
        "record", "records", "redirect", "refresh", "refund", "refunds", "region", "regions", "register", "registry",
        "release", "releases", "reminder", "reminders", "render", "replies", "reply", "report", "reports", "repos",
        "repositories", "repository", "request", "requests", "rerank", "reservation", "reservations", "reset",
        "resource", "resources", "response", "responses", "rest", "restore", "result", "results", "resume", "review",
        "reviews", "revoke", "role", "roles", "root", "route", "routes", "rows", "rpc", "rule", "rules", "run",
        "runs", "sale", "sales", "schedule", "schedules", "schema", "schemas", "scope", "scopes", "score", "search",
        "secret", "secrets", "section", "sections", "segment", "segments", "send", "sendmessage", "server", "servers",
        "service", "services", "session", "sessions", "setting", "settings", "share", "shipment", "shipments",
        "shipping", "shop", "shops", "sign", "signature", "signatures", "signup", "similarity", "site", "sites",
        "sku", "skus", "slug", "snapshot", "snapshots", "source", "sources", "space", "spaces", "speech", "stage",
        "start", "stat", "state", "states", "static", "statistics", "stats", "status", "step", "steps", "stock",
        "stop", "storage", "store", "stores", "story", "stream", "streams", "subject", "subscribe", "subscription",
        "subscriptions", "summary", "support", "survey", "surveys", "swagger", "sync", "system", "table", "tables",
        "tag", "tags", "target", "task", "tasks", "tax", "taxes", "team", "teams", "template", "templates", "tenant",
        "tenants", "test", "tests", "text", "thread", "threads", "ticket", "tickets", "timeline", "timelines",
        "token", "tokenize", "tokens", "tool", "tools", "topic", "topics", "trace", "traces", "track", "tracking",
        "tracks", "transaction", "transactions", "transcriptions", "transfer", "transfers", "translate",
        "translations", "tree", "trees", "trigger", "triggers", "type", "types", "unit", "units", "unsubscribe",
        "update", "updates", "upload", "uploads", "url", "urls", "usage", "user", "userinfo", "users", "validate",
        "value", "values", "variables", "variant", "variants", "vector", "vectors", "vendor", "vendors",
        "verification", "verifications", "verify", "version", "versions", "video", "videos", "view", "views", "visit",
        "visits", "volume", "volumes", "wallet", "wallets", "warehouse", "warehouses", "watch", "weather", "web",
        "webhook", "webhooks", "wiki", "workflow", "workflows", "workspace", "workspaces", "write", "zone", "zones",
    }
)
# fmt: on


class Target(NamedTuple):
    scheme: str
    host: str  # with the port the address states; not ``authority``, a name the masking withholds
    path: str


def method_of(value: object) -> str:
    """A method the HTTP standards name; the caller chooses the text, so any other is hidden."""
    name = value.upper() if isinstance(value, str) else ""
    return name if name in _METHODS else HIDDEN


def _segment(segment: str) -> str:
    word = segment.lower()
    return segment if not segment or word in _WORDS or _VERSION.fullmatch(word) else HIDDEN


def path_shape(path: str) -> str:
    """``path`` with each segment that is not an ordinary word as ``{…}``."""
    segments = path.split("/")
    shown = [_segment(segment) for segment in segments[: MAX_SEGMENTS + 1]]
    return "/".join(shown) + (f"/{HIDDEN}" if len(segments) > len(shown) else "")


def _opaque(part: str) -> bool:
    if len(part) > _LONGEST_PART:
        return True
    return len(part) >= (_LONG_NUMBER if part.isdigit() else _LONG_PART) and _MANY_DIGITS.search(part) is not None


def _host_label(label: str) -> str:
    parts = _LABEL_PART.split(label)
    if not _LABEL.fullmatch(label) or _HEXADECIMAL.fullmatch("".join(parts)) or any(_opaque(part) for part in parts):
        return HIDDEN
    return label


def _host(host: str) -> str:
    if ":" in host:
        return f"[{host}]" if _IPV6.fullmatch(host) else HIDDEN  # a zone index is free text
    return ".".join(_host_label(label) for label in host.split("."))


def _scheme(url: str) -> str:
    return url.partition(":")[0].strip().lower()


def is_other_protocol(url: str) -> bool:
    """Whether ``url`` is the address of no HTTP call, so that nothing is lost when it is not recorded."""
    return _scheme(url) in _OTHER_PROTOCOLS


def _has_odd_character(url: str) -> bool:
    # ``isprintable`` refuses every control, format and white-space character of Unicode but the space
    return "\\" in url or " " in url or not url.isprintable()


def _hidden(url: str) -> Target | None:
    if is_other_protocol(url):
        return None
    scheme = _scheme(url)
    return Target(scheme if scheme in _SCHEMES else "http", HIDDEN, f"/{HIDDEN}")


def target_of(url: str, base: str = "") -> Target | None:
    """What is kept of ``url``, the text the client got, relative to ``base``; ``None`` when it does not name the host
    of an HTTP call."""
    odd = _has_odd_character(base + url)  # before ``urljoin``, which drops some of them, as ``urlsplit`` does
    url = urljoin(base, url)
    if odd:
        return _hidden(url)
    parts = urlsplit(url[:MAX_URL])
    if "%" in parts.netloc and not _WITH_ZONE.fullmatch(parts.netloc):
        return _hidden(url)
    if parts.scheme not in _SCHEMES:
        return None
    path = parts.path
    if len(url) > MAX_URL and not (parts.query or parts.fragment):  # cut in the host or the path: that part is hidden
        if not path:  # the text before the cut can be a user name or a password
            return _hidden(url)
        path = f"{path.rpartition('/')[0]}/{HIDDEN}"
    if not parts.hostname:
        return None
    port = "" if parts.port is None else f":{parts.port}"
    return Target(parts.scheme, _host(parts.hostname) + port, path_shape(path))
