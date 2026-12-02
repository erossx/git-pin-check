# git-pin-check

Can someone building an old release still download its submodules? Give `git-pin-check` a repository and a tag. It reads the submodule paths and commit IDs from that exact revision and tries to fetch each commit from the URL recorded there. It checks nested submodules by default.

```sh
git-pin-check nanomsg/nng v1.7.3
```

```text
https://github.com/nanomsg/nng.git  tag v1.7.3
Commit  85fbe7f9e4642b554d0d97f2e3ff2aa12978691a
AVAILABLE  extern/nng-wolfssl  288d545b92720e3fc38df400419a043cfadb840b  https://github.com/staysail/nng-wolfssl
1 available, 0 unavailable, 0 indeterminate
```

Use it before shipping a source release, when reproducing an old build, or when a recursive clone fails and you need the path and SHA to report. [한국어 사용 안내](사용%20안내.txt)

## Install

Requires a recent Git and Python 3.9 or newer on macOS or Linux. Download the standalone executable and its checksum into an empty directory.

```sh
release=https://github.com/erossx/git-pin-check/releases/download/v0.1.0
curl -fLO "$release/git-pin-check"
curl -fLO "$release/SHA256SUMS"
shasum -a 256 -c SHA256SUMS     # On Linux, use sha256sum -c SHA256SUMS
```

After the checksum passes, install the executable in a directory on your PATH.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 git-pin-check "$HOME/.local/bin/git-pin-check"
export PATH="$HOME/.local/bin:$PATH"
git-pin-check --version
```

To update, repeat the download and checksum check for the desired release. To run from a source checkout, use `./git-pin-check` directly. [Releases](https://github.com/erossx/git-pin-check/releases)

## Usage

```sh
# Check all four direct and three nested paths in this release.
git-pin-check ThrowTheSwitch/Ceedling v0.31.1

# Save a report about direct dependencies only.
git-pin-check ThrowTheSwitch/Ceedling v0.31.1 --direct --json > pins.json

# Check an exact 40-character SHA from a repository without release tags.
git-pin-check richservo/comfyui-mova 75a3fe5426e968120c73df3a04a32249250e33b9 --commit

# Allow a submodule on another trusted HTTPS host. Allow 90 seconds per Git network command.
git-pin-check https://git.example.org/team/project.git v1.0 --allow-host deps.example.org --timeout 90
```

In the third example, the parent commit records `mova_src` at `eaeaa9276fcfc046e72debae7391cd0191c4a5de`. During release testing, the upstream refused a direct fetch and the tool could not find that commit in the branch or tag history it fetched. The command returned 1. Remote availability can change. [Original build report](https://github.com/richservo/comfyui-mova/issues/1)

## Interpreting a result

| Exit | Meaning |
| --- | --- |
| 0 | Every checked pin was fetchable. A tree with no submodules also returns 0. |
| 1 | At least one pin was unavailable and the check completed. |
| 2 | The check was incomplete. Check individual rows for confirmed failures as well. |

A server may refuse a request for an individual SHA even when the commit is reachable from a branch or tag. After a direct refusal, the tool fetches the advertised branches and tags into a fresh bare repository and checks the exact object again. An `unavailable` row means the declared remote did not supply the pinned commit by either route, or the pinned object had the wrong type. An `indeterminate` row means the tool lacked enough evidence to decide, for example because of a timeout, denied access or an unsupported URL.

The JSON report includes the resolved parent commit, full submodule paths, pinned SHAs, remotes, individual results, warnings and the process exit code. A missing parent tag returns 2. Argument errors go to stderr.

## Scope

- Checks are anonymous over HTTPS. Git runs in temporary bare repositories with isolated configuration and no checkout. The tool never executes project code.
- Submodules on the input repository's host, GitHub, GitLab, Bitbucket and Codeberg are allowed by default. Use `--allow-host HOST` for each additional host you trust. Relative Git URLs resolve against the immediate parent repository.
- This version supports SHA-1 repositories, conservative ASCII URL paths and direct HTTPS endpoints. SSH, private credentials and redirects are unsupported.
- The default timeout is 30 seconds per network command. A history fallback on a large repository can transfer substantial data. The tool asks servers to omit blobs of 64 KiB or larger. If required metadata is unavailable, or the check reaches its 500-path or 32-level traversal limit, it reports an incomplete check.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 scripts/build_zipapp.py dist
./dist/git-pin-check --version
```

The test suite uses disposable local Git repositories and runs offline. The release executable uses the Python standard library. [MIT license](LICENSE)
