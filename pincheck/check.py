"""Inspect a release and check each pinned dependency from its declared remote."""
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urlsplit

from .manifest import read_pins, resolve_remote
from .transport import GitError, run_local


PUBLIC_FORGES = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"}
MAX_ROWS = 500
MAX_DEPTH = 32


@dataclass(frozen=True)
class Snapshot:
    status: str
    detail: str
    commit: Optional[str] = None
    pins: Optional[Tuple] = None


def inspect(transport, url, ref, *, tag=False, discover=True):
    try:
        with transport.snapshot(url, ref, is_tag=tag) as directory:
            commit = run_local(directory, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode("ascii").strip()
            if not discover:
                return Snapshot("available", transport.last_diagnostic, commit, ())
            try:
                pins = tuple(read_pins(directory, commit))
            except (GitError, ValueError):
                return Snapshot("available", "Fetched the commit, but could not read its submodule metadata.", commit)
            return Snapshot("available", transport.last_diagnostic, commit, pins)
    except GitError as error:
        return Snapshot(error.kind, str(error))


def check(transport, repo, ref, *, tag=True, recursive=True, extra_hosts=()):
    allowed_hosts = PUBLIC_FORGES | {urlsplit(repo).hostname} | set(extra_hosts)
    root = inspect(transport, repo, ref, tag=tag)
    report = {
        "schema_version": 1, "repository": repo, "ref": ref,
        "ref_type": "tag" if tag else "commit", "root_commit": root.commit,
        "recursive": recursive, "pins": [], "warnings": [],
    }
    if root.pins is None:
        report["root_error"] = root.detail or "Could not inspect the requested release."
        report["exit_code"] = 2
        return report

    cache = {}
    rows = report["pins"]
    warnings = report["warnings"]

    def visit(pins, parent_url, prefix, ancestors):
        for pin in pins:
            if len(rows) >= MAX_ROWS:
                if not warnings or warnings[-1] != "Submodule count limit reached; inspection is incomplete.":
                    warnings.append("Submodule count limit reached; inspection is incomplete.")
                return
            path = prefix + "/" + pin.path if prefix else pin.path
            row = {"path": path, "sha": pin.sha, "remote": None, "status": "indeterminate", "detail": ""}
            rows.append(row)
            if pin.problem or not pin.url:
                row["detail"] = pin.problem or "No remote URL for this gitlink."
                continue
            try:
                remote = resolve_remote(parent_url, pin.url)
            except ValueError:
                row["detail"] = "Unsupported submodule URL. Use a credential-free HTTPS URL or a relative Git URL."
                continue
            row["remote"] = remote
            host = urlsplit(remote).hostname
            if host not in allowed_hosts:
                row["detail"] = f"Cross-host fetch was skipped. To trust this host, add --allow-host {host}."
                continue
            key = (remote, pin.sha)
            if key in ancestors or len(ancestors) >= MAX_DEPTH:
                row["detail"] = "Dependency cycle or depth limit reached; inspection is incomplete."
                continue
            if key not in cache:
                cache[key] = inspect(transport, remote, pin.sha, discover=recursive)
            result = cache[key]
            row.update(status=result.status, detail=result.detail)
            if result.pins is None and result.status == "available":
                warnings.append(f"Could not inspect nested pins under {path}.")
            elif recursive and result.pins:
                visit(result.pins, remote, path, ancestors | {key})

    visit(root.pins, repo, "", {(repo, root.commit)})
    if warnings or any(row["status"] == "indeterminate" for row in rows):
        report["exit_code"] = 2
    elif any(row["status"] == "unavailable" for row in rows):
        report["exit_code"] = 1
    else:
        report["exit_code"] = 0
    return report
