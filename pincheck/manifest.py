"""Read gitlinks and their committed metadata without checking out a tree.

Only public HTTPS URLs with ASCII DNS names and conservative ASCII paths are
supported. URL validation here is lexical; the caller enforces its trusted-host
policy. These helpers do not resolve DNS or provide IP-level network isolation.
"""

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

from .transport import GitError, run_local


@dataclass(frozen=True)
class Pin:
    path: str
    sha: str
    url: Optional[str]
    problem: Optional[str] = None


_PATH = re.compile(r"[A-Za-z0-9._~/-]+\Z")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_SHA = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_LOCAL_SUFFIXES = (
    "localhost", "local", "localdomain", "internal", "intranet", "lan",
    "home", "home.arpa", "test", "invalid", "example", "onion", "arpa",
)
_BAD_URL = "Unsupported repository URL; use a public HTTPS URL without credentials, ports, query, or fragment"


def _https_url(spec: str) -> str:
    # Reject before parsing: urlsplit silently strips some whitespace/control
    # characters, which would otherwise make rejected input appear trustworthy.
    if not isinstance(spec, str) or not spec or any(ord(c) <= 32 or ord(c) >= 127 for c in spec):
        raise ValueError(_BAD_URL)
    if "\\" in spec or "%" in spec or "?" in spec or "#" in spec:
        raise ValueError(_BAD_URL)
    try:
        parsed = urlsplit(spec)
    except ValueError:
        raise ValueError(_BAD_URL) from None
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(_BAD_URL)
    # A colon also excludes ports and IPv6 literals. '@' excludes userinfo.
    if any(c in parsed.netloc for c in "@:[]"):
        raise ValueError(_BAD_URL)
    host = parsed.netloc.lower()
    labels = host.split(".")
    if len(host) > 253 or len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels):
        raise ValueError(_BAD_URL)
    if not re.fullmatch(r"[a-z]{2,63}", labels[-1]):
        raise ValueError(_BAD_URL)
    if any(host == suffix or host.endswith("." + suffix) for suffix in _LOCAL_SUFFIXES):
        raise ValueError(_BAD_URL)
    if "//" in parsed.path:
        raise ValueError(_BAD_URL)
    path = parsed.path.rstrip("/")
    if not path.startswith("/") or not _PATH.fullmatch(path):
        raise ValueError(_BAD_URL)
    if any(segment in ("", ".", "..") for segment in path[1:].split("/")):
        raise ValueError(_BAD_URL)
    return urlunsplit(("https", host, path, "", ""))


def normalize_repo(spec: str) -> str:
    """Normalize OWNER/REPO shorthand or a supported absolute public HTTPS URL.

    Percent escapes, Unicode URL components, explicit ports, and paths needing
    URL escaping are deliberately unsupported. No DNS lookup occurs here.
    """
    if isinstance(spec, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", spec):
        owner, repo = spec.split("/")
        if owner in (".", "..") or repo in (".", ".."):
            raise ValueError(_BAD_URL)
        return _https_url("https://github.com/" + spec + ("" if repo.endswith(".git") else ".git"))
    return _https_url(spec)


def _relative_segments(value: str) -> List[str]:
    if not isinstance(value, str) or not value.startswith(("./", "../")) or not _PATH.fullmatch(value):
        raise ValueError(_BAD_URL)
    parts = value.split("/")
    if any(part == "" for part in parts) or parts[-1] in (".", ".."):
        raise ValueError(_BAD_URL)
    return parts


def resolve_remote(base_url: str, value: str) -> str:
    """Resolve Git-style ./ or ../ URLs, treating the parent URL as a directory."""
    base = _https_url(base_url)
    if isinstance(value, str) and value.startswith(("./", "../")):
        parsed = urlsplit(base)
        parts = parsed.path[1:].split("/")
        for part in _relative_segments(value):
            if part == ".":
                continue
            if part == "..":
                if not parts:
                    raise ValueError(_BAD_URL)
                parts.pop()
            else:
                parts.append(part)
        if not parts:
            raise ValueError(_BAD_URL)
        return _https_url(urlunsplit(("https", parsed.netloc, "/" + "/".join(parts), "", "")))
    return _https_url(value)


def _valid_path(path: str) -> bool:
    return bool(path) and not path.startswith("/") and all(p not in ("", ".", "..") for p in path.split("/"))


def _non_utf8(value: str) -> bool:
    return any(0xDC80 <= ord(char) <= 0xDCFF for char in value)


def read_pins(repo: Path, commit: str) -> List[Pin]:
    """Read every gitlink and the root .gitmodules from exactly ``commit``.

    Non-UTF-8 path bytes are preserved using surrogateescape, and their rows are
    uncheckable. Consumers should escape these strings when displaying them.
    Duplicate paths or URLs are never resolved by first/last-value precedence.
    """
    if not isinstance(commit, str) or not _SHA.fullmatch(commit):
        raise ValueError("A full commit object ID is required")
    try:
        tree = run_local(repo, "ls-tree", "-r", "-t", "-z", "--full-tree", commit)
    except GitError:
        raise ValueError("Unable to read the committed tree") from None
    links = []
    modules_mode = None
    seen = set()
    for entry in tree.split(b"\0"):
        if not entry:
            continue
        try:
            metadata, raw_path = entry.split(b"\t", 1)
            mode, kind, raw_sha = metadata.split(b" ")
            sha = raw_sha.decode("ascii")
            path = raw_path.decode("utf-8", "surrogateescape")
        except (ValueError, UnicodeError):
            raise ValueError("Invalid committed tree metadata") from None
        if not _SHA.fullmatch(sha) or not _valid_path(path) or path in seen:
            raise ValueError("Invalid committed tree metadata")
        seen.add(path)
        if path == ".gitmodules":
            modules_mode = mode if kind == b"blob" else b"invalid"
        if mode == b"160000":
            if kind != b"commit":
                raise ValueError("Invalid gitlink metadata")
            links.append((path, sha))
    modules: Dict[str, Dict[str, List[str]]] = {}
    if modules_mode is not None:
        if modules_mode not in (b"100644", b"100755"):
            raise ValueError("Committed .gitmodules must be a regular file")
        try:
            config = run_local(repo, "config", "--null", "--no-includes", "--blob=" + commit + ":.gitmodules", "--list")
        except GitError:
            raise ValueError("Unable to parse committed .gitmodules") from None
        for entry in config.split(b"\0"):
            if not entry:
                continue
            key_bytes, separator, value_bytes = entry.partition(b"\n")
            key = key_bytes.decode("utf-8", "surrogateescape")
            if not key.startswith("submodule.") or "." not in key[len("submodule."):]:
                continue
            name, field = key[len("submodule."):].rsplit(".", 1)
            if field not in ("path", "url"):
                continue
            if not name or not separator:
                raise ValueError("Invalid submodule metadata in committed .gitmodules")
            value = value_bytes.decode("utf-8", "surrogateescape")
            if field == "path" and not _valid_path(value):
                raise ValueError("Invalid submodule path in committed .gitmodules")
            module = modules.setdefault(name, {"path": [], "url": []})
            module[field].append(value)
    by_path: Dict[str, List[Dict[str, List[str]]]] = {}
    for module in modules.values():
        if not module["path"]:
            raise ValueError("Submodule metadata is missing a path in committed .gitmodules")
        for path in set(module["path"]):
            by_path.setdefault(path, []).append(module)
    pins = []
    for path, sha in links:
        matching = by_path.get(path, [])
        problem = None
        url = None
        if _non_utf8(path):
            problem = "Submodule path is not valid UTF-8"
        elif not matching:
            problem = "No matching path in committed .gitmodules"
        elif len(matching) != 1 or len(matching[0]["path"]) != 1:
            problem = "Ambiguous submodule path in committed .gitmodules"
        elif len(matching[0]["url"]) != 1:
            problem = "Missing or ambiguous submodule URL in committed .gitmodules"
        else:
            candidate = matching[0]["url"][0]
            try:
                if candidate.startswith(("./", "../")):
                    _relative_segments(candidate)
                    url = candidate
                else:
                    url = _https_url(candidate)
            except ValueError:
                problem = "Unsupported or unsafe submodule URL"
        pins.append(Pin(path=path, sha=sha, url=url, problem=problem))
    return pins
