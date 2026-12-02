"""Build one standalone executable from the first-party Python modules."""
import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent.parent


def build(destination):
    destination.mkdir(parents=True, exist_ok=True)
    output = destination / "git-pin-check"
    with output.open("wb") as stream:
        stream.write(b"#!/usr/bin/env python3\n")
        with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
            archive.writestr(ZipInfo("__main__.py"), (ROOT / "git-pin-check").read_bytes())
            for path in sorted((ROOT / "pincheck").glob("*.py")):
                archive.writestr(ZipInfo("pincheck/" + path.name), path.read_bytes())
    output.chmod(0o755)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    (destination / "SHA256SUMS").write_text(f"{digest}  git-pin-check\n", encoding="ascii")
    print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_directory", type=Path)
    build(parser.parse_args().output_directory)
