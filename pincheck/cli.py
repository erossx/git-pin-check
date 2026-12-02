"""Check the exact Git submodule commits pinned by a release tag."""
import argparse
from collections import Counter
import json
import re
import sys
import unicodedata
from urllib.parse import urlsplit

from . import __version__
from .check import check
from .manifest import normalize_repo
from .transport import GitError, Transport


def printable(text):
    return "".join(c if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp") else ascii(c)[1:-1] for c in text)


def duration(value):
    try:
        value = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a whole number of seconds")
    if not 1 <= value <= 300:
        raise argparse.ArgumentTypeError("timeout must be between 1 and 300 seconds")
    return value


def trusted_host(value):
    try:
        host = urlsplit(normalize_repo(f"https://{value}/repository")).hostname
    except ValueError:
        host = None
    if not host or host != value.lower():
        raise argparse.ArgumentTypeError("use a public DNS hostname without a scheme, port, or path")
    return host


def valid_tag(value):
    # Git refname rules for a short tag. Prefixing refs/tags/ allows slashes in names.
    invalid = ("..", "@{", "//")
    forbidden = set(" ~^:?*[\\")
    return (bool(value) and value != "@" and not value.startswith(("-", "/")) and not value.endswith((".", "/"))
            and not any(s in value for s in invalid)
            and not any(ord(c) < 32 or ord(c) == 127 or c in forbidden for c in value)
            and not any(part.startswith(".") or part.endswith(".lock") for part in value.split("/")))


def render(report):
    lines = [f"{report['repository']}  {report['ref_type']} {printable(report['ref'])}"]
    if report["root_commit"]:
        lines.append("Commit  " + report["root_commit"])
    if "root_error" in report:
        lines.append("Could not check this target: " + printable(report["root_error"]))
        return "\n".join(lines)
    for row in report["pins"]:
        fields = [row["status"].upper(), printable(row["path"]), row["sha"], row["remote"] or "(no usable remote)"]
        if row["detail"]:
            fields.append(printable(row["detail"]))
        lines.append("  ".join(fields))
    lines.extend("Warning: " + printable(message) for message in report["warnings"])
    counts = Counter(row["status"] for row in report["pins"])
    if not counts:
        lines.append("No submodules pinned in this tree.")
    else:
        lines.append(f"{counts['available']} available, {counts['unavailable']} unavailable, "
                     f"{counts['indeterminate']} indeterminate")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="git-pin-check", description=__doc__)
    parser.add_argument("repository", help="GitHub OWNER/REPO or an HTTPS Git URL")
    parser.add_argument("ref", help="exact release tag (or full object ID with --commit)")
    parser.add_argument("--commit", action="store_true", help="inspect a full commit ID instead of a tag")
    parser.add_argument("--direct", action="store_true", help="check only direct submodules")
    parser.add_argument("--allow-host", type=trusted_host, action="append", default=[], metavar="HOST",
                        help="also allow submodules on this HTTPS host (repeatable)")
    parser.add_argument("--timeout", type=duration, default=30, metavar="SECONDS", help="per Git fetch or remote lookup (default 30)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__)
    args = parser.parse_args(argv)
    try:
        repo = normalize_repo(args.repository)
    except ValueError:
        parser.error("expected GitHub OWNER/REPO or a credential-free HTTPS Git URL")
    if args.commit:
        if not re.fullmatch(r"[a-fA-F0-9]{40}", args.ref):
            parser.error("--commit needs a full 40-character hexadecimal Git commit ID")
        ref = args.ref.lower()
    else:
        if not valid_tag(args.ref):
            parser.error("invalid short tag name")
        ref = args.ref
    try:
        transport = Transport(timeout=args.timeout)
        report = check(transport, repo, ref, tag=not args.commit, recursive=not args.direct,
                       extra_hosts=args.allow_host)
    except GitError as error:
        print(f"git-pin-check: {printable(str(error))}", file=sys.stderr)
        return 2
    except OSError:
        print("git-pin-check: failed to create or read temporary Git data. Check available disk space and permissions.",
              file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=True, indent=2) if args.json else render(report))
    return report["exit_code"]
