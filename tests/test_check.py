"""Exercise release reporting boundaries independently of the network."""
import io
import json
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

from pincheck.check import Snapshot, check
from pincheck.cli import main, printable, render
from pincheck.manifest import Pin
from pincheck.transport import GitError


ROOT = "https://github.com/acme/app.git"
LIB = "https://github.com/acme/lib.git"
NESTED = "https://codeberg.org/team/leaf.git"
SHA = "a" * 40
LIB_SHA = "b" * 40
LEAF_SHA = "c" * 40


class ReportTests(unittest.TestCase):
    def run_check(self, graph, **options):
        calls = []

        def inspect(transport, url, ref, **kwargs):
            calls.append((url, ref, kwargs))
            return graph[(url, ref)]

        with patch("pincheck.check.inspect", side_effect=inspect):
            result = check(None, ROOT, "release/1", **options)
        return result, calls

    def test_relative_remote_nested_paths_and_cache(self):
        pin = Pin("sub", LEAF_SHA, NESTED)
        graph = {
            (ROOT, "release/1"): Snapshot("available", "", SHA, (
                Pin("one", LIB_SHA, "../lib.git"), Pin("two", LIB_SHA, "../lib.git"))),
            (LIB, LIB_SHA): Snapshot("available", "", LIB_SHA, (pin,)),
            (NESTED, LEAF_SHA): Snapshot("available", "", LEAF_SHA, ()),
        }
        result, calls = self.run_check(graph)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual([r["path"] for r in result["pins"]], ["one", "one/sub", "two", "two/sub"])
        self.assertEqual(calls[0][2]["tag"], True)
        self.assertTrue(all(c[2]["discover"] for c in calls[1:]))

    def test_direct_checks_target_but_does_not_discover_children(self):
        graph = {
            (ROOT, "release/1"): Snapshot("available", "", SHA, (Pin("one", LIB_SHA, "../lib.git"),)),
            (LIB, LIB_SHA): Snapshot("available", "", LIB_SHA, (Pin("bad", LEAF_SHA, NESTED),)),
        }
        result, calls = self.run_check(graph, recursive=False)
        self.assertEqual(len(result["pins"]), 1)
        self.assertFalse(calls[1][2]["discover"])

    def test_mixed_missing_and_access_error_preserves_all_evidence(self):
        graph = {
            (ROOT, "release/1"): Snapshot("available", "", SHA, (
                Pin("missing", LIB_SHA, LIB), Pin("unknown", LEAF_SHA, NESTED))),
            (LIB, LIB_SHA): Snapshot("unavailable", "Not in advertised history."),
            (NESTED, LEAF_SHA): Snapshot("indeterminate", "Timed out."),
        }
        result, _ = self.run_check(graph)
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual([r["status"] for r in result["pins"]], ["unavailable", "indeterminate"])
        graph[(NESTED, LEAF_SHA)] = Snapshot("available", "", LEAF_SHA, ())
        self.assertEqual(self.run_check(graph)[0]["exit_code"], 1)

    def test_untrusted_or_malformed_remotes_are_not_contacted(self):
        third = "https://src.example.org/group/lib.git"
        graph = {(ROOT, "release/1"): Snapshot("available", "", SHA, (
            Pin("unknown", LIB_SHA, third), Pin("invalid", LEAF_SHA, "file:///private/no"),
            Pin("unmapped", LEAF_SHA, None, "No matching committed metadata.")))}
        result, calls = self.run_check(graph)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["exit_code"], 2)
        self.assertNotIn("file:///private", json.dumps(result))
        self.assertIn("--allow-host src.example.org", render(result))
        graph[(third, LIB_SHA)] = Snapshot("available", "", LIB_SHA, ())
        allowed, calls = self.run_check(graph, extra_hosts=["src.example.org"])
        self.assertEqual(allowed["pins"][0]["status"], "available")
        self.assertEqual(len(calls), 2)

    def test_available_with_bad_nested_metadata_is_incomplete(self):
        graph = {(ROOT, "release/1"): Snapshot("available", "", SHA, (Pin("one", LIB_SHA, LIB),)),
                 (LIB, LIB_SHA): Snapshot("available", "Could not read its submodule metadata.", LIB_SHA)}
        result, _ = self.run_check(graph)
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["pins"][0]["status"], "available")
        self.assertTrue(result["warnings"])

    def test_root_errors_and_empty_tree(self):
        for status in ("indeterminate", "unavailable"):
            with self.subTest(status=status):
                result, _ = self.run_check({(ROOT, "release/1"): Snapshot(status, "Root ref lookup failed.")})
                self.assertEqual(result["exit_code"], 2)
                self.assertIn("Root ref lookup failed", render(result))
        result, _ = self.run_check({(ROOT, "release/1"): Snapshot("available", "", SHA, ())})
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("No submodules", render(result))

    def test_cycle_and_count_limit_are_incomplete(self):
        graph = {(ROOT, "release/1"): Snapshot("available", "", SHA, (Pin("loop", SHA, ROOT),))}
        result, calls = self.run_check(graph)
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(len(calls), 1)
        with patch("pincheck.check.MAX_ROWS", 0):
            result, _ = self.run_check(graph)
        self.assertTrue(result["warnings"])
        self.assertEqual(result["exit_code"], 2)


class CliTests(unittest.TestCase):
    def test_render_escapes_controls_line_breaks_and_surrogates(self):
        self.assertEqual(printable("a\nb\x1b\udcff\u2028"), r"a\nb\x1b\udcff\u2028")

    def test_invalid_targets_do_not_fetch(self):
        for args in (["org/r", "refs:bad"], ["org/r", "main", "--commit"],
                     ["https://user:secret@github.com/o/r", "v1"],
                     ["org/r", "v1", "--timeout", "0"], ["org/r", "v1", "--allow-host", "foo/bar"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), patch("pincheck.cli.Transport") as create:
                with self.assertRaises(SystemExit) as cm:
                    main(args)
                self.assertEqual(cm.exception.code, 2)
                create.assert_not_called()

    def test_json_and_process_code_agree(self):
        result = {"schema_version": 1, "exit_code": 1}
        out = io.StringIO()
        with redirect_stdout(out), patch("pincheck.cli.check", return_value=result) as do_check:
            self.assertEqual(main(["acme/app", SHA, "--commit", "--direct", "--json"]), 1)
        self.assertEqual(json.loads(out.getvalue()), result)
        self.assertEqual(do_check.call_args.args[1:], (ROOT, SHA))
        self.assertFalse(do_check.call_args.kwargs["tag"])
        self.assertFalse(do_check.call_args.kwargs["recursive"])

    def test_missing_git_has_no_traceback(self):
        err = io.StringIO()
        with redirect_stderr(err), patch("pincheck.cli.Transport", side_effect=GitError("indeterminate", "Missing Git.")):
            self.assertEqual(main(["org/r", "v1"]), 2)
        self.assertIn("Missing Git", err.getvalue())
