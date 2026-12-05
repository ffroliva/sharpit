"""Read local Git remotes without invoking git or contacting the remote."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

_SCP_REMOTE = re.compile(r"(?:[^@]+@)?([^:]+):(.+)")
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)
_HOSTNAME_GRAMMAR = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)*[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.?\Z",
    re.ASCII,
)
_JAVA_LINE_BREAK = re.compile(r"\r\n|[\n\x0b\x0c\r\x85\u2028\u2029]")
NO_REPOSITORY = "No local git repository was detected"
NO_ORIGIN = "No GitHub origin remote was detected"
_NOT_GITHUB = "Origin remote host is not github.com or an allowed GitHub Enterprise host"
NO_UPSTREAM = "No valid, allowed GitHub upstream remote was detected; upstream context is unknown."
_MAX_CONFIG_BYTES = 256 * 1024
_MAX_METADATA_BYTES = 8192
_MAX_WALK_DEPTH = 64
_MAX_SEGMENT_LENGTH = 100
_JAVA_TRIM_CHARS = "".join(map(chr, range(0x21)))
_INVALID_URI_CHARS = frozenset('\\"<>^`{|}')
_GITHUB_HOST = "github.com"
_GITHUB_SSH_HOST = "ssh.github.com"
_GITHUB_HOSTS = frozenset({_GITHUB_HOST, _GITHUB_SSH_HOST})


@dataclass(frozen=True)
class Repository:
    owner: str
    name: str
    full_name: str
    host: str
    api_base_uri: str
    html_url: str
    local_branch: str | None
    upstream_branch: str | None


@dataclass(frozen=True)
class Remotes:
    origin: Repository | None
    upstream: Repository | None
    upstream_unavailable_reason: str | None
    origin_unavailable_reason: str | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class _GitLayout:
    git_dir: Path
    config_paths: tuple[Path, ...]


def detect_repository(start: Path, allowed_hosts: frozenset[str]) -> Repository | str:
    layout = _find_git_layout(start)
    if layout is None:
        return NO_REPOSITORY
    config = _read_config(layout.config_paths)
    return _build_repository(layout, config, allowed_hosts, "origin")


def detect_remotes(start: Path, allowed_hosts: frozenset[str]) -> Remotes:
    layout = _find_git_layout(start)
    if layout is None:
        return Remotes(None, None, NO_REPOSITORY, NO_REPOSITORY)
    config = _read_config(layout.config_paths)
    origin_result = _build_repository(layout, config, allowed_hosts, "origin")
    upstream_result = _build_repository(layout, config, allowed_hosts, "upstream")
    origin = origin_result if isinstance(origin_result, Repository) else None
    upstream = upstream_result if isinstance(upstream_result, Repository) else None
    reason = None if upstream is not None else NO_UPSTREAM
    origin_reason = None if isinstance(origin_result, Repository) else origin_result
    return Remotes(origin, upstream, reason, origin_reason)


def _build_repository(
    layout: _GitLayout,
    config: dict[tuple[str, str], str],
    allowed_hosts: frozenset[str],
    remote_name: str,
) -> Repository | str:
    remote = _parse_remote(config.get((f'remote "{remote_name}"', "url")))
    if remote is None:
        return NO_ORIGIN
    host, owner, name = remote
    host = host.lower()
    allowed = {value.lower() for value in allowed_hosts}
    if host not in _GITHUB_HOSTS | allowed:
        return _NOT_GITHUB
    github = host in _GITHUB_HOSTS
    html_host = credential_host(host)
    branch = _read_branch(layout.git_dir)
    merge = config.get((f'branch "{branch}"', "merge")) if branch is not None else None
    upstream = merge.removeprefix("refs/heads/") if merge is not None else None
    return Repository(
        owner,
        name,
        f"{owner}/{name}",
        host,
        "https://api.github.com/" if github else f"https://{host}/api/v3/",
        f"https://{html_host}/{owner}/{name}",
        branch,
        upstream,
    )


def credential_host(host: str | None) -> str:
    """BootUI ``credentialHost``: trimmed, lower-cased, ``ssh.github.com`` as ``github.com``; ``""`` for none."""
    normalized = "" if host is None else _java_trim(host).lower()
    return _GITHUB_HOST if normalized == _GITHUB_SSH_HOST else normalized


def _java_trim(value: str) -> str:
    """Trim leading and trailing characters <= U+0020, matching Java ``String.trim``."""
    return value.strip(_JAVA_TRIM_CHARS)


def _find_git_layout(start: Path) -> _GitLayout | None:
    current = _resolve(start)
    for _ in range(_MAX_WALK_DEPTH):
        if current is None:
            break
        git_dir = _git_dir(current / ".git")
        if git_dir is False:
            return None
        if git_dir is not None:
            paths = [git_dir / "config"]
            common = _read_pointer(git_dir / "commondir")
            if common is not None and common / "config" not in paths:
                paths.append(common / "config")
            return _GitLayout(git_dir, tuple(paths))
        current = current.parent if current.parent != current else None
    return None


def _git_dir(dot_git: Path) -> Path | Literal[False] | None:
    """Path = found, False = stop the walk, None = not a git folder."""
    if dot_git.is_dir():
        return dot_git
    raw = _read_bounded(dot_git, _MAX_METADATA_BYTES)
    line = _java_trim(raw) if raw is not None else ""
    if not line.startswith("gitdir:"):
        return None
    target = _java_trim(line[len("gitdir:") :])
    if not target:
        return dot_git.parent
    if _is_unsafe_pointer_target(target):
        return False
    path = Path(target)
    return _resolve(path if path.is_absolute() else dot_git.parent / path)


def _resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):  # a symlink loop or bad path degrades to "not found", never an error
        return None


def _read_bounded(path: Path, limit: int) -> str | None:
    """A regular file of at most ``limit`` UTF-8 bytes as text, else ``None``."""
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        return data.decode("utf-8", errors="replace") if len(data) <= limit else None
    except OSError:
        return None


def _is_unsafe_pointer_target(raw_target: str) -> bool:
    """Reject NUL-bearing, UNC, backslash-rooted, or Windows device targets before filesystem calls."""
    if "\x00" in raw_target:
        return True
    return raw_target.startswith(("\\", "//", "/\\"))


def _read_pointer(path: Path) -> Path | None:
    """A ``.git`` file's ``gitdir:`` or a ``commondir`` file's path, resolved against the file's own directory."""
    raw = _read_bounded(path, _MAX_METADATA_BYTES)
    line = _java_trim(raw) if raw is not None else ""
    if not line:
        return None
    raw_target = _java_trim(line)
    if not raw_target or _is_unsafe_pointer_target(raw_target):
        return None
    target = Path(raw_target)
    return _resolve(target if target.is_absolute() else path.parent / target)


def _read_config(paths: tuple[Path, ...]) -> dict[tuple[str, str], str]:
    values: dict[tuple[str, str], str] = {}
    for path in paths:
        if not path.is_file():
            continue
        text = _read_bounded(path, _MAX_CONFIG_BYTES)
        if text is None:
            return {}
        values.update(_parse_config(text))
    return values


def _parse_config(text: str) -> dict[tuple[str, str], str]:
    values: dict[tuple[str, str], str] = {}
    section: str | None = None
    for raw in _JAVA_LINE_BREAK.split(text):
        line = _java_trim(raw)
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
        elif section is not None and (equals := line.find("=")) > 0:
            values[(section, _java_trim(line[:equals]))] = _java_trim(line[equals + 1 :])
    return values


def _read_branch(git_dir: Path) -> str | None:
    raw = _read_bounded(git_dir / "HEAD", _MAX_METADATA_BYTES)
    value = _java_trim(raw) if raw is not None else ""
    prefix = "ref: refs/heads/"
    return value.removeprefix(prefix) if value.startswith(prefix) else None


def _parse_remote(value: str | None) -> tuple[str, str, str] | None:
    if value is None:
        return None
    trimmed = _java_trim(value)
    if not trimmed:
        return None
    if trimmed.startswith(("http://", "https://", "ssh://")):
        return _parse_uri_remote(trimmed)
    match = _SCP_REMOTE.fullmatch(trimmed)
    if match is None:
        return None
    return _parse_remote_path(match.group(1), match.group(2))


def _parse_uri_remote(trimmed: str) -> tuple[str, str, str] | None:
    if "?" in trimmed or "#" in trimmed:
        return None
    if _has_invalid_uri_chars(trimmed):
        return None
    authority = trimmed.partition("://")[2].partition("/")[0]
    if authority.count("@") > 1:
        return None
    try:
        parsed = urlsplit(trimmed)
    except ValueError:
        return None
    authority = parsed.netloc.rsplit("@", 1)[-1]
    if not _valid_uri_port(authority):
        return None
    hostname = parsed.hostname
    if hostname is not None and ":" not in hostname and not _valid_uri_hostname(hostname):
        return None
    try:
        path = unquote(parsed.path, errors="strict")
    except UnicodeDecodeError:
        return None
    return _parse_remote_path(hostname, path)


def _valid_uri_port(authority: str) -> bool:
    if authority.startswith("["):
        closing_bracket = authority.find("]")
        suffix = authority[closing_bracket + 1 :] if closing_bracket >= 0 else "!"
        port = suffix[1:] if suffix.startswith(":") else ""
        return not suffix or (suffix.startswith(":") and port.isascii() and (not port or port.isdigit()))
    if ":" not in authority:
        return True
    port = authority.rsplit(":", 1)[1]
    return authority.count(":") == 1 and (not port or port.isascii() and port.isdigit())


def _valid_uri_hostname(hostname: str) -> bool:
    if _HOSTNAME_GRAMMAR.fullmatch(hostname) is not None:
        return True
    octets = hostname.split(".")
    return len(octets) == 4 and all(octet.isascii() and octet.isdigit() and int(octet) <= 255 for octet in octets)


def _has_invalid_uri_chars(value: str) -> bool:
    return (
        any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in value)
        or any(ch in _INVALID_URI_CHARS for ch in value)
        or re.search(r"%(?![0-9A-Fa-f]{2})", value) is not None
    )


def _parse_remote_path(host: str | None, path: str | None) -> tuple[str, str, str] | None:
    if not host or path is None:
        return None
    normalized = path.strip("/").removesuffix(".git")
    segments = normalized.split("/")
    if len(segments) != 2 or not _valid_segment(segments[0]) or not _valid_segment(segments[1]):
        return None
    return host, segments[0], segments[1]


def _valid_segment(value: str) -> bool:
    return len(value) <= _MAX_SEGMENT_LENGTH and _PATH_SEGMENT.fullmatch(value) is not None and value not in (".", "..")
