import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from pincheck.transport import GitError, Transport, run_local


URL = "https://example.invalid/project.git"


class FixtureTransport(Transport):
    """File access is explicitly enabled only in this local test adapter."""

    def __init__(self, source, refuse_direct=False, refuse_all=False):
        super().__init__()
        self.source = source
        self.refuse_direct = refuse_direct
        self.refuse_all = refuse_all
        self.commands = []

    def _execute(self, path, *args):
        self.commands.append((path, args))
        if args[0] == "fetch":
            direct = "--depth=1" in args
            if self.refuse_all or (self.refuse_direct and direct):
                return 128, b""
        args = tuple(self.source.as_uri() if arg == URL else arg for arg in args)
        return super()._execute(path, "-c", "protocol.file.allow=always", *args)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pincheck-test-")
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "source.git"
        transport = Transport()
        transport._init(self.source)
        transport._checked(self.source, "config", "user.name", "Fixture")
        transport._checked(self.source, "config", "user.email", "fixture@example.invalid")
        tree = run_local(self.source, "mktree").strip().decode()
        self.old = run_local(self.source, "commit-tree", tree, "-m", "old").strip().decode()
        self.new = run_local(self.source, "commit-tree", tree, "-p", self.old, "-m", "new").strip().decode()
        run_local(self.source, "update-ref", "refs/heads/main", self.new)
        run_local(self.source, "tag", "-a", "v1", self.old, "-m", "release")
        run_local(self.source, "tag", "lightweight", self.new)

    def test_direct_commit_has_no_checkout_and_is_cleaned(self):
        with FixtureTransport(self.source).snapshot(URL, self.old) as repo:
            self.assertEqual(run_local(repo, "rev-parse", "FETCH_HEAD^{commit}").strip().decode(), self.old)
            self.assertEqual(run_local(repo, "rev-parse", "--is-bare-repository").strip(), b"true")
            self.assertFalse((repo / ".git").exists())
        self.assertFalse(repo.exists())

    def test_annotated_and_lightweight_tag_use_explicit_refs(self):
        for tag, expected in (("v1", self.old), ("lightweight", self.new)):
            transport = FixtureTransport(self.source)
            with transport.snapshot(URL, tag, is_tag=True) as repo:
                self.assertEqual(run_local(repo, "rev-parse", "FETCH_HEAD^{commit}").strip().decode(), expected)
            fetches = [args for _, args in transport.commands if args[0] == "fetch"]
            self.assertEqual(fetches[0][-1], "refs/tags/" + tag)

    def test_old_advertised_ancestor_survives_direct_refusal(self):
        transport = FixtureTransport(self.source, refuse_direct=True)
        with transport.snapshot(URL, self.old) as repo:
            self.assertEqual(repo.name, "history.git")
            self.assertIn("found in advertised history", transport.last_diagnostic)
            self.assertEqual(run_local(repo, "rev-parse", "FETCH_HEAD^{commit}").strip().decode(), self.old)
            self.assertFalse((repo / "shallow").exists())
        fetches = [(path, args) for path, args in transport.commands if args[0] == "fetch"]
        self.assertEqual(len(fetches), 2)
        self.assertNotEqual(fetches[0][0], fetches[1][0])
        self.assertNotIn("--depth=1", fetches[1][1])
        self.assertIn("+refs/tags/*:refs/tags/*", fetches[1][1])

    def test_large_blobs_are_omitted_without_lazy_fetch(self):
        run_local(self.source, "config", "uploadpack.allowFilter", "true")
        blob_file = Path(self.directory.name) / "large-blob"
        blob_file.write_bytes(b"x" * 70000)
        blob = run_local(self.source, "hash-object", "-w", str(blob_file)).strip().decode()
        tree_file = Path(self.directory.name) / "tree-object"
        tree_file.write_bytes(b"100644 large.bin\0" + bytes.fromhex(blob))
        tree = run_local(self.source, "hash-object", "-t", "tree", "-w", str(tree_file)).strip().decode()
        commit = run_local(self.source, "commit-tree", tree, "-p", self.new, "-m", "large file").strip().decode()
        run_local(self.source, "update-ref", "refs/heads/main", commit)
        transport = FixtureTransport(self.source)
        with transport.snapshot(URL, commit) as repo:
            self.assertEqual(run_local(repo, "rev-parse", "FETCH_HEAD^{commit}").strip().decode(), commit)
            status, _ = transport._execute(repo, "cat-file", "-t", blob)
            self.assertNotEqual(status, 0)

    def test_shallow_source_cannot_prove_old_commit_absent(self):
        run_local(self.source, "update-ref", "-d", "refs/tags/v1")
        (self.source / "shallow").write_text(self.new + "\n", encoding="ascii")
        transport = FixtureTransport(self.source, refuse_direct=True)
        with self.assertRaises(GitError) as caught:
            with transport.snapshot(URL, self.old):
                self.fail("old commit should not be present in shallow history")
        self.assertEqual(caught.exception.kind, "indeterminate")
        self.assertIn("shallow", caught.exception.detail)
        fetches = [args for _, args in transport.commands if args[0] == "fetch"]
        self.assertIn("--update-shallow", fetches[-1])

    def test_commit_present_in_shallow_source_still_passes(self):
        run_local(self.source, "update-ref", "-d", "refs/tags/v1")
        (self.source / "shallow").write_text(self.new + "\n", encoding="ascii")
        with FixtureTransport(self.source, refuse_direct=True).snapshot(URL, self.new) as repo:
            self.assertEqual(run_local(repo, "rev-parse", "--is-shallow-repository").strip(), b"true")
            self.assertEqual(run_local(repo, "rev-parse", "FETCH_HEAD^{commit}").strip().decode(), self.new)

    def test_skipped_shallow_refs_cannot_prove_absence(self):
        class SkippingTransport(FixtureTransport):
            def _execute(self, path, *args):
                if args[0] == "fetch" and "--depth=1" not in args:
                    self._last_shallow_rejection = True
                    return 0, b""
                return super()._execute(path, *args)

        with self.assertRaises(GitError) as caught:
            with SkippingTransport(self.source, refuse_direct=True).snapshot(URL, self.old):
                pass
        self.assertEqual(caught.exception.kind, "indeterminate")

    def test_missing_commit_only_after_completed_history_fetch(self):
        transport = FixtureTransport(self.source, refuse_direct=True)
        with self.assertRaises(GitError) as caught:
            with transport.snapshot(URL, "1" * 40):
                self.fail("missing commit yielded a repository")
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("advertised", caught.exception.detail)

    def test_failed_fallback_is_indeterminate(self):
        transport = FixtureTransport(self.source, refuse_all=True)
        with self.assertRaises(GitError) as caught:
            with transport.snapshot(URL, self.old):
                pass
        self.assertEqual(caught.exception.kind, "indeterminate")
        self.assertLess(len(str(caught.exception)), 200)
        for path, _ in transport.commands:
            self.assertFalse(path.exists())

    def test_missing_tag_is_actionable(self):
        with self.assertRaises(GitError) as caught:
            with FixtureTransport(self.source).snapshot(URL, "missing", is_tag=True):
                pass
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("tag", caught.exception.detail)

    def test_branch_name_cannot_substitute_for_tag(self):
        with self.assertRaises(GitError) as caught:
            with FixtureTransport(self.source).snapshot(URL, "main", is_tag=True):
                pass
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_tag_object_id_is_not_accepted_as_commit_pin(self):
        tag_object = run_local(self.source, "rev-parse", "refs/tags/v1").strip().decode()
        with self.assertRaises(GitError) as caught:
            with FixtureTransport(self.source).snapshot(URL, tag_object):
                pass
        self.assertEqual(caught.exception.kind, "unavailable")

    def test_caller_exception_removes_repository(self):
        with self.assertRaisesRegex(RuntimeError, "caller failure"):
            with FixtureTransport(self.source).snapshot(URL, self.old) as repo:
                raise RuntimeError("caller failure")
        self.assertFalse(repo.exists())

    def test_url_rejection_does_not_echo_secrets(self):
        for url in ("https://user:secret@example.invalid/repo", "http://example.invalid/repo", "file:///tmp/repo", "https://example.invalid/repo?token=secret"):
            with self.assertRaises(GitError) as caught:
                with Transport().snapshot(url, self.old):
                    pass
            self.assertNotIn("secret", str(caught.exception))
            self.assertNotIn(url, str(caught.exception))

    def test_invalid_refs_are_rejected(self):
        for ref, tag in (("HEAD", False), ("-x", False), ("../main", True), ("v1\nsecret", True)):
            with self.assertRaises(GitError):
                with FixtureTransport(self.source).snapshot(URL, ref, is_tag=tag):
                    pass

    def test_sha256_is_explicitly_indeterminate(self):
        with self.assertRaises(GitError) as caught:
            with FixtureTransport(self.source).snapshot(URL, "a" * 64):
                pass
        self.assertEqual(caught.exception.kind, "indeterminate")
        self.assertIn("SHA-256", caught.exception.detail)


class IsolationTests(unittest.TestCase):
    def test_remote_diagnostic_is_classified_without_echoing_payload(self):
        process = mock.Mock(returncode=128)

        def start(*args, **kwargs):
            kwargs["stderr"].write(b"fatal: remote error: not our ref secret-token\nAuthorization: top-secret\n\x1b[31m")
            return process

        with mock.patch("pincheck.transport.subprocess.Popen", side_effect=start):
            with self.assertRaises(GitError) as caught:
                Transport()._checked(Path("/tmp"), "fetch", URL)
        self.assertEqual(str(caught.exception), "The server reported that the requested reference was refused or unknown.")
        self.assertNotIn("secret", str(caught.exception))
        self.assertNotIn("\x1b", str(caught.exception))

    def test_git_environment_and_config_are_isolated(self):
        hostile = {
            "GIT_DIR": "/secret/repo", "GIT_WORK_TREE": "/secret/work",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/secret/objects",
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: secret",
            "GIT_CONFIG_GLOBAL": "/secret/config", "GIT_SSH_COMMAND": "secret-command",
            "HTTPS_PROXY": "https://user:secret@proxy.invalid",
            "GIT_ASKPASS": "/secret/askpass", "GIT_TRACE": "/secret/trace",
        }
        process = mock.Mock(returncode=0)
        with mock.patch.dict(os.environ, hostile), mock.patch("pincheck.transport.subprocess.Popen", return_value=process) as popen:
            Transport()._execute(Path("/tmp"), "status")
        env = popen.call_args.kwargs["env"]
        for key, value in hostile.items():
            self.assertNotEqual(env.get(key), value)
        command = popen.call_args.args[0]
        self.assertIn("protocol.allow=never", command)
        self.assertIn("protocol.https.allow=always", command)
        self.assertIn("http.followRedirects=false", command)
        self.assertIn("credential.helper=", command)
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_SYSTEM"], os.devnull)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertFalse(Path(env["HOME"]).exists())

    @unittest.skipUnless(os.name == "posix", "process group cleanup is POSIX-specific")
    def test_timeout_kills_group_and_has_safe_diagnostic(self):
        process = mock.Mock(pid=123456, returncode=-9)
        process.wait.side_effect = [subprocess.TimeoutExpired("secret-command", 1), -9]
        with mock.patch("pincheck.transport.subprocess.Popen", return_value=process), mock.patch("pincheck.transport.os.killpg") as kill:
            with self.assertRaises(GitError) as caught:
                Transport(timeout=1)._execute(Path("/tmp"), "fetch", URL)
        kill.assert_called_once_with(123456, 9)
        self.assertEqual(caught.exception.kind, "indeterminate")
        self.assertEqual(str(caught.exception), "Git operation timed out.")

    def test_invalid_timeout(self):
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                Transport(timeout=timeout)


if __name__ == "__main__":
    unittest.main()
