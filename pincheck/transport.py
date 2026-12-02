"""Credential-free Git fetches in disposable repositories, without checkouts.

An unadvertised object fetch refusal alone never establishes unavailability:
we retry in a new repository with the complete advertised heads/tag history.
"""

import contextlib
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
from urllib.parse import urlsplit


class GitError(RuntimeError):
    """A deliberately bounded diagnostic, never containing remote output."""

    def __init__(self, kind: str, detail: str):
        self.kind = kind
        self.detail = detail
        super().__init__(detail)


_CONFIG = (
    "core.hooksPath=/dev/null",
    "credential.helper=",
    "credential.interactive=false",
    "core.askPass=/usr/bin/false",
    "protocol.allow=never",
    "protocol.https.allow=always",
    "http.followRedirects=false",
    "http.extraHeader=",
    "fetch.recurseSubmodules=false",
    "submodule.recurse=false",
    "maintenance.auto=false",
    "gc.auto=0",
)
_MAX_OUTPUT = 16 * 1024 * 1024


def _failure_hint(stderr: bytes) -> str:
    """Map untrusted stderr to fixed labels; never return any source text."""
    lower = stderr.lower()
    groups = (
        ((b"not our ref", b"unadvertised object", b"couldn't find remote ref"), "The server reported that the requested reference was refused or unknown."),
        ((b"authentication failed", b"could not read username", b"repository not found", b"403", b"401", b"404"), "The server reported an access or authentication failure."),
        ((b"redirect", b"301", b"302", b"307", b"308"), "The server reported a redirect, which this tool does not follow."),
        ((b"could not resolve host", b"couldn't resolve host"), "The repository host could not be resolved."),
        ((b"ssl certificate", b"certificate verification", b"ssl peer certificate"), "TLS certificate verification failed."),
        ((b"failed to connect", b"connection refused", b"connection reset", b"unable to access"), "A connection or HTTPS transport failure was reported."),
        ((b"unsupported", b"unknown option", b"mismatched algorithms"), "Git reported an unsupported operation or object format."),
    )
    for needles, message in groups:
        if any(needle in lower for needle in needles):
            return message
    return "Git failed without a recognized diagnostic."


class Transport:
    """Each Git command has a timeout; no repository-controlled code is run.

    Repositories use Git's SHA-1 default. A SHA-256 server that cannot fetch into
    this format produces an indeterminate result. Fetches request omission of
    blobs at least 64 KiB; servers without filtering may transfer full blobs.
    """

    def __init__(self, timeout: float = 30):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.timeout = timeout
        self._last_error = "Git failed without a recognized diagnostic."
        self._last_shallow_rejection = False
        self.last_diagnostic = ""
        self._git = shutil.which("git")
        if self._git is None:
            raise GitError("indeterminate", "Git is not installed or is unavailable.")

    def _execute(self, path: Path, *args: str):
        """Return (status, stdout). Only fixed classifications of stderr escape."""
        with tempfile.TemporaryDirectory(prefix="pincheck-env-") as home:
            # An allowlist also excludes proxy credentials, GIT_CONFIG_COUNT,
            # alternate object stores, replacement refs, and external helpers.
            env = {
                "PATH": os.defpath,
                "HOME": home,
                "XDG_CONFIG_HOME": home,
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ASKPASS": "/usr/bin/false",
                "GCM_INTERACTIVE": "never",
                "GIT_NO_REPLACE_OBJECTS": "1",
                "GIT_NO_LAZY_FETCH": "1",
                "GIT_OPTIONAL_LOCKS": "0",
            }
            if os.name == "nt":
                for name in ("SYSTEMROOT", "WINDIR"):
                    if name in os.environ:
                        env[name] = os.environ[name]
            command = [self._git]
            for setting in _CONFIG:
                command.extend(("-c", setting))
            command.extend(("-C", str(path), *args))
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                try:
                    process = subprocess.Popen(
                        command, stdin=subprocess.DEVNULL, stdout=output,
                        stderr=errors, env=env,
                        start_new_session=(os.name == "posix"),
                    )
                except OSError:
                    raise GitError("indeterminate", "Git could not be started.") from None
                try:
                    process.wait(timeout=self.timeout)
                except BaseException as exc:
                    # Killing the process group also terminates git-remote-https.
                    if os.name == "posix":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        process.kill()
                    process.wait()
                    if isinstance(exc, subprocess.TimeoutExpired):
                        raise GitError("indeterminate", "Git operation timed out.") from None
                    raise
                output.seek(0)
                data = output.read(_MAX_OUTPUT + 1)
                if len(data) > _MAX_OUTPUT:
                    raise GitError("indeterminate", "Git metadata exceeded the output limit.")
                errors.seek(0)
                error_text = errors.read(65536)
                self._last_error = _failure_hint(error_text)
                lower = error_text.lower()
                self._last_shallow_rejection = b"shallow" in lower and any(
                    marker in lower for marker in (b"not allowed", b"rejected", b"refusing")
                )
                return process.returncode, data

    def _checked(self, path: Path, *args: str) -> bytes:
        status, data = self._execute(path, *args)
        if status != 0:
            raise GitError("indeterminate", self._last_error)
        return data

    def _init(self, path: Path) -> None:
        path.mkdir()
        self._checked(path, "init", "--bare", "--quiet", "--template=")

    def _validate_url(self, url: str) -> None:
        try:
            parsed = urlsplit(url)
            valid = (
                parsed.scheme == "https" and parsed.hostname
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and not any(ord(char) <= 32 or ord(char) == 127 for char in url)
                and "\\" not in url
            )
            parsed.port  # Reject malformed ports before invoking Git.
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise GitError("indeterminate", "Only credential-free HTTPS repository URLs are supported.")

    def _resolve_commit(self, path: Path, revision: str):
        status, data = self._execute(path, "rev-parse", "--verify", revision + "^{commit}")
        if status != 0:
            return None
        object_id = data.strip().decode("ascii", errors="replace")
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", object_id) is None:
            raise GitError("indeterminate", "Git returned an invalid object identifier.")
        return object_id

    @contextlib.contextmanager
    def snapshot(self, url: str, ref: str, *, is_tag: bool = False):
        """Yield a temporary bare repo with the target at FETCH_HEAD^{commit}.

        The caller supplies a trusted host and normalized URL. For a commit,
        only a completed full advertised-history fetch plus an absent object is
        reported as unavailable. Authentication, redirects, timeouts and failed
        fallbacks remain indeterminate. Temporary repositories are always removed.
        """
        self._validate_url(url)
        self.last_diagnostic = ""
        if not is_tag and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", ref) is None:
            raise GitError("indeterminate", "A full commit object identifier is required.")
        if not is_tag and len(ref) == 64:
            raise GitError("indeterminate", "SHA-256 object identifiers are not supported by this version.")
        with tempfile.TemporaryDirectory(prefix="pincheck-") as directory:
            repo = Path(directory) / "direct.git"
            self._init(repo)
            if is_tag:
                target = "refs/tags/" + ref
                status, _ = self._execute(repo, "check-ref-format", target)
                if not ref or status != 0:
                    raise GitError("indeterminate", "The release tag name is invalid.")
            else:
                target = ref.lower()
            status, _ = self._execute(
                repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                "--filter=blob:limit=65536", "--depth=1", "--", url, target,
            )
            if status == 0:
                if not is_tag:
                    object_type = self._checked(repo, "cat-file", "-t", target).strip()
                    if object_type != b"commit":
                        raise GitError("unavailable", "The pinned object is not a commit.")
                resolved = self._resolve_commit(repo, "FETCH_HEAD")
                if resolved is None:
                    raise GitError("indeterminate", "The fetched reference does not resolve to a commit.")
                if not is_tag:
                    if resolved != target:
                        raise GitError("unavailable", "The pinned object is not the requested commit.")
                yield repo
                return
            direct_hint = self._last_error
            if is_tag:
                # Exit 2 is Git's explicit successful-query/no-matching-ref result.
                status, _ = self._execute(repo, "ls-remote", "--exit-code", "--refs", "--", url, target)
                if status == 2:
                    raise GitError("unavailable", "The requested release tag is not advertised by the repository.")
                raise GitError("indeterminate", "The release tag could not be fetched. " + direct_hint)

            # Never reuse a partly fetched or shallow object database for proof.
            fallback = Path(directory) / "history.git"
            self._init(fallback)
            status, _ = self._execute(
                fallback, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                "--filter=blob:limit=65536", "--update-shallow", "--", url,
                "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*",
            )
            if status != 0:
                raise GitError("indeterminate", "Direct fetch: " + direct_hint + " History fallback: " + self._last_error)
            skipped_shallow_refs = self._last_shallow_rejection
            resolved = self._resolve_commit(fallback, target)
            if resolved is None:
                shallow = self._checked(fallback, "rev-parse", "--is-shallow-repository").strip()
                if shallow != b"false" or skipped_shallow_refs:
                    raise GitError("indeterminate", "The advertised history is shallow or incomplete; absence of the pinned commit cannot be established.")
                raise GitError("unavailable", "The pinned commit is absent from the fetched advertised heads and tags. Direct fetch: " + direct_hint)
            object_type = self._checked(fallback, "cat-file", "-t", target).strip()
            if resolved != target or object_type != b"commit":
                raise GitError("unavailable", "The pinned object is not a commit.")
            # FETCH_HEAD is a multi-record pseudoref, not an update-ref target.
            # The identifier has been checked against the actual commit above.
            (fallback / "FETCH_HEAD").write_text(target + "\t\tpincheck verified commit\n", encoding="ascii")
            self.last_diagnostic = "The commit was found in advertised history. Direct fetch: " + direct_hint
            yield fallback


def run_local(path: Path, *args: str) -> bytes:
    """Run metadata-only Git commands with the same isolated configuration."""
    return Transport()._checked(Path(path), *args)
