import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from pincheck.manifest import normalize_repo, read_pins, resolve_remote


class URLTests(unittest.TestCase):
    def test_shorthand_and_https(self):
        self.assertEqual(normalize_repo("owner/repo"), "https://github.com/owner/repo.git")
        self.assertEqual(normalize_repo("owner/repo.git"), "https://github.com/owner/repo.git")
        self.assertEqual(normalize_repo("https://GitHub.COM/Owner/repo/"), "https://github.com/Owner/repo")
        self.assertEqual(normalize_repo("https://git.sr.ht/~owner/repo"), "https://git.sr.ht/~owner/repo")

    def test_reject_unsafe_urls_without_echoing_them(self):
        bad = [
            "http://github.com/a/b", "ssh://git@github.com/a/b", "git@github.com:a/b",
            "/tmp/repo", "file:///tmp/repo", "https://secret@github.com/a/b",
            "https://a:secret@github.com/a/b", "https://github.com:443/a/b",
            "https://github.com/a/b?secret", "https://github.com/a/b#secret",
            "https://127.0.0.1/a", "https://127.1/a", "https://2130706433/a",
            "https://0x7f000001/a", "https://[::1]/a", "https://git.local/a",
            "https://localhost/a", "https://git.internal/a", "https://git.home.arpa/a",
            "https://github.com./a/b", "https://github.com/a/../secret",
            "https://github.com/a/%2e%2e/secret", "https://github.com/a%2fb",
            "https://github.com/a%5cb", "https://github.com/a\\b",
            "https://github.com/a//b", "https://github.com/a/b///",
            " https://github.com/a/b", "https://git\nhub.com/a/b", "https://github.com/a/b\t",
            "https://github.com/a/b?", "https://github.com/a/b#", "./repo", "../repo",
        ]
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError) as error:
                normalize_repo(value)
            self.assertNotIn("secret", str(error.exception))

    def test_git_relative_urls_treat_parent_as_directory(self):
        base = "https://github.com/owner/project.git"
        self.assertEqual(resolve_remote(base, "../sibling.git"), "https://github.com/owner/sibling.git")
        self.assertEqual(resolve_remote(base, "./nested.git"), "https://github.com/owner/project.git/nested.git")
        self.assertEqual(resolve_remote(base, "../../other/sibling.git"), "https://github.com/other/sibling.git")
        self.assertEqual(resolve_remote(base, "https://gitlab.com/group/repo.git"), "https://gitlab.com/group/repo.git")
        for value in ("sibling.git", "//evil.com/repo", "../../../repo", "../%2e%2e/repo", "../repo?key", "../", "../a//b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                resolve_remote(base, value)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.git("commit", "--allow-empty", "-qm", "base")
        self.pin_sha = self.git("rev-parse", "HEAD").decode().strip()

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout

    def commit(self, modules=None, paths=("vendor/library",)):
        if modules is not None:
            (self.repo / ".gitmodules").write_bytes(modules if isinstance(modules, bytes) else modules.encode())
            self.git("add", ".gitmodules")
        for path in paths:
            self.git("update-index", "--add", "--cacheinfo", "160000," + self.pin_sha + "," + path)
        self.git("commit", "-qm", "pins")
        return self.git("rev-parse", "HEAD").decode().strip()

    def test_reads_commit_not_worktree_and_matches_path_not_name(self):
        sha = self.commit('[submodule "arbitrary.section.name"]\n path = vendor/library\n url = ../library.git\n')
        (self.repo / ".gitmodules").write_text("invalid worktree contents")
        pin, = read_pins(self.repo, sha)
        self.assertEqual((pin.path, pin.sha, pin.url, pin.problem), ("vendor/library", self.pin_sha, "../library.git", None))

    def test_paths_with_spaces_and_nested_gitlinks(self):
        sha = self.commit('[submodule "different"]\n path = "some directory/my library"\n url = https://github.com/owner/library.git\n', ("some directory/my library",))
        pin, = read_pins(self.repo, sha)
        self.assertEqual(pin.path, "some directory/my library")
        self.assertIsNone(pin.problem)

    def test_missing_manifest_and_missing_matching_path(self):
        sha = self.commit(paths=("vendor/library", "another"))
        pins = read_pins(self.repo, sha)
        self.assertEqual(len(pins), 2)
        self.assertTrue(all(pin.url is None and pin.problem for pin in pins))

    def test_duplicate_paths_and_urls_are_uncheckable(self):
        variants = [
            '[submodule "one"]\n path=vendor/library\n url=../one.git\n[submodule "two"]\n path=vendor/library\n url=../two.git\n',
            '[submodule "one"]\n path=vendor/library\n path=vendor/library\n url=../one.git\n',
            '[submodule "one"]\n path=vendor/library\n url=../one.git\n url=../one.git\n',
            '[submodule "one"]\n path=vendor/library\n',
        ]
        for modules in variants:
            with self.subTest(modules=modules):
                sha = self.commit(modules)
                pin, = read_pins(self.repo, sha)
                self.assertIsNone(pin.url)
                self.assertIsNotNone(pin.problem)

    def test_rejected_url_never_survives_in_pin(self):
        for index, url in enumerate(("https://user:TOP_SECRET@github.com/a/b", "git://github.com/a/b", "git@github.com:a/b", "/tmp/TOP_SECRET", "https://127.0.0.1/TOP_SECRET")):
            sha = self.commit('[submodule "one"]\n path=vendor/library\n url=' + url + '\n')
            pin, = read_pins(self.repo, sha)
            self.assertIsNone(pin.url)
            self.assertIsNotNone(pin.problem)
            self.assertNotIn("TOP_SECRET", repr(pin))

    def test_include_files_are_not_followed(self):
        outside = self.repo / "outside-config"
        outside.write_text('[submodule "one"]\n path=vendor/library\n url=https://github.com/owner/library.git\n')
        sha = self.commit('[include]\n path=' + str(outside) + '\n')
        pin, = read_pins(self.repo, sha)
        self.assertIsNone(pin.url)
        self.assertIsNotNone(pin.problem)

    def test_symlink_manifest_rejected_without_following(self):
        blob = self.git("hash-object", "-w", "--stdin", data=b"/tmp/private-manifest").decode().strip()
        entries = ("120000 blob " + blob + "\t.gitmodules\0" + "160000 commit " + self.pin_sha + "\tlibrary\0").encode()
        tree = self.git("mktree", "-z", data=entries).decode().strip()
        sha = self.git("commit-tree", tree, "-m", "symlink").decode().strip()
        with self.assertRaisesRegex(ValueError, "regular file"):
            read_pins(self.repo, sha)

    def test_malformed_manifest_has_safe_error(self):
        sha = self.commit("[malformed TOP_SECRET\n")
        with self.assertRaises(ValueError) as error:
            read_pins(self.repo, sha)
        self.assertNotIn("TOP_SECRET", str(error.exception))

    def test_non_utf8_path_bytes_preserved_and_marked(self):
        path = os.fsdecode(b"vendor/invalid-\xff")
        modules = b'[submodule "one"]\n path=vendor/invalid-\xff\n url=../one.git\n'
        sha = self.commit(modules, (path,))
        pin, = read_pins(self.repo, sha)
        self.assertEqual(os.fsencode(pin.path), b"vendor/invalid-\xff")
        self.assertIsNone(pin.url)
        self.assertIn("UTF-8", pin.problem)

    def test_invalid_commit_argument_rejected(self):
        with self.assertRaises(ValueError):
            read_pins(self.repo, "--help")


if __name__ == "__main__":
    unittest.main()
