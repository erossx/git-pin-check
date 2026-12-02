"""Offline CLI regression using real repositories and committed submodule trees."""
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from pincheck.cli import main
from pincheck.transport import Transport


@unittest.skipUnless(shutil.which("git"), "Git is required")
class IntegrationTests(unittest.TestCase):
    def test_release_tree_and_nested_missing_commit_through_real_cli(self):
        root_url = "https://github.com/pincheck-fixture/app.git"
        lib_url = "https://github.com/pincheck-fixture/lib.git"
        leaf_url = "https://github.com/pincheck-fixture/leaf.git"
        git = Transport()

        def run(repo, *args):
            return git._checked(repo, *args).decode("utf-8").strip()

        def init(directory, name):
            repo = directory / name
            repo.mkdir()
            run(repo, "init", "--quiet", "--template=")
            return repo

        def commit(repo, message):
            run(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty", "-m", message)
            return run(repo, "rev-parse", "HEAD")

        def add_pin(repo, path, sha, relative_url):
            (repo / ".gitmodules").write_text(
                '[submodule "fixture"]\n\tpath = ' + path + '\n\turl = ' + relative_url + '\n',
                encoding="utf-8",
            )
            run(repo, "add", ".gitmodules")
            run(repo, "update-index", "--add", "--cacheinfo", "160000," + sha + "," + path)

        with tempfile.TemporaryDirectory(prefix="pincheck-integration-") as temporary:
            directory = Path(temporary)
            root = init(directory, "app")
            lib = init(directory, "lib")
            leaf = init(directory, "leaf")
            other = init(directory, "other")
            commit(leaf, "Advertised leaf history")
            missing_sha = commit(other, "Commit absent from the declared leaf remote")
            add_pin(lib, "nested leaf", missing_sha, "../leaf.git")
            lib_sha = commit(lib, "Library release with a missing nested pin")
            add_pin(root, "vendor/lib", lib_sha, "../lib.git")
            release_sha = commit(root, "Application release")
            run(root, "tag", "release/1")
            run(root, "update-index", "--force-remove", "vendor/lib")
            run(root, "rm", "--quiet", ".gitmodules")
            head_sha = commit(root, "HEAD no longer has submodules")
            self.assertNotEqual(release_sha, head_sha)
            remotes = {root_url: root, lib_url: lib, leaf_url: leaf}
            fetches = []

            class FixtureTransport(Transport):
                def _execute(self, path, *args):
                    # Keep HTTPS validation and every real fetch/parser operation;
                    # only these three literal test remotes can reach local files.
                    if args and args[0] in ("fetch", "ls-remote"):
                        remote_index = args.index("--") + 1
                        remote = args[remote_index]
                        if remote not in remotes:
                            raise AssertionError("Unexpected fixture remote: " + remote)
                        fetches.append((remote, args))
                        rewritten = list(args)
                        rewritten[remote_index] = remotes[remote].as_uri()
                        return super()._execute(path, "-c", "protocol.file.allow=always", *rewritten)
                    return super()._execute(path, *args)

            output = io.StringIO()
            with patch("pincheck.cli.Transport", FixtureTransport), redirect_stdout(output):
                exit_code = main([root_url, "release/1", "--json"])
            report = json.loads(output.getvalue())
            self.assertEqual(exit_code, 1)
            self.assertEqual(report["exit_code"], exit_code)
            self.assertEqual(report["root_commit"], release_sha)
            self.assertEqual(report["ref_type"], "tag")
            self.assertEqual(report["warnings"], [])
            self.assertEqual(
                [(row["path"], row["sha"], row["remote"], row["status"]) for row in report["pins"]],
                [("vendor/lib", lib_sha, lib_url, "available"),
                 ("vendor/lib/nested leaf", missing_sha, leaf_url, "unavailable")],
            )
            self.assertIn("absent from the fetched advertised heads and tags", report["pins"][1]["detail"])
            self.assertEqual(fetches[0][0], root_url)
            self.assertEqual(fetches[0][1][-1], "refs/tags/release/1")
            leaf_fetches = [args for remote, args in fetches if remote == leaf_url]
            self.assertEqual(len(leaf_fetches), 2)
            self.assertIn("--depth=1", leaf_fetches[0])
            self.assertNotIn("--depth=1", leaf_fetches[1])
            self.assertEqual(leaf_fetches[1][-2:],
                             ("+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"))
