#!/usr/bin/env python3
"""Check that Homebrew formulae only point at published calyptia-cli releases.

A formula in this tap holds a version, download URLs and sha256 hashes; the
tarballs themselves live in chronosphereio/calyptia-cli releases, which only a
product release creates. GoReleaser opens a formula PR for every backend tag,
so merging one before its product release publishes the CLI breaks
`brew install calyptia` with a 404. For each formula given, this checks:

  1. its file name agrees with its version (calyptia@3.152.0.rb is 3.152.0,
     calyptia@3.rb is some 3.x);
  2. every url is a calyptia-cli release download for that same version;
  3. that release is published in chronosphereio/calyptia-cli;
  4. it has an asset of each url's file name;
  5. each sha256 matches that asset's digest.

When calyptia.rb is checked, it also checks the major alias for its version
(calyptia@3.rb for 3.x) exists and carries the same version: both are "latest".
A path given that is not a file fails, so deleting a formula can't pass silently.

Usage: check_formulae.py [--all] [Formula/<name>.rb ...]
Reads GH_TOKEN (optional) from the environment for the GitHub API.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

CLI_REPO = "chronosphereio/calyptia-cli"
URL_RE = re.compile(
    r"^https://github\.com/chronosphereio/calyptia-cli/releases/download/"
    r"v(?P<tag>[^/]+)/(?P<name>[^/]+)$"
)
TOKEN_RE = re.compile(r'^\s*(version|url|sha256)\s+"([^"]+)"', re.MULTILINE)
VERSIONED_RE = re.compile(r"^calyptia@(\d+\.\d+\.\d+)\.rb$")
MAJOR_RE = re.compile(r"^calyptia@(\d+)\.rb$")
LATEST = "Formula/calyptia.rb"

_release_cache = {}


def fetch(req, attempts=3):
    """urlopen with retries on 5xx and network errors; any other HTTP error raises at once."""
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            if err.code < 500 or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** (attempt + 1))


def api_get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "calyptia-tap-ci"})
    token = os.environ.get("GH_TOKEN", "")
    if len(token) > 0:
        req.add_header("Authorization", "Bearer " + token)
    return fetch(req)


def release_digests(version):
    """Return {asset name: sha256} for calyptia-cli v<version>, or None when unpublished."""
    if version in _release_cache:
        return _release_cache[version]
    try:
        release = json.loads(api_get(f"https://api.github.com/repos/{CLI_REPO}/releases/tags/v{version}"))
    except urllib.error.HTTPError as err:
        if err.code == 404:
            _release_cache[version] = None
            return None
        raise
    digests = {}
    missing = []
    for asset in release.get("assets", []):
        digest = asset.get("digest") or ""
        if digest.startswith("sha256:"):
            digests[asset["name"]] = digest[len("sha256:"):]
        else:
            missing.append(asset)
    if missing:
        # Older assets carry no API digest: fall back to GoReleaser's checksums file.
        sums = next((a for a in release.get("assets", []) if a["name"].endswith("_checksums.txt")), None)
        if sums is not None:
            # The public download URL, unauthenticated: urllib would carry the token
            # across the redirect to the storage host.
            req = urllib.request.Request(sums["browser_download_url"], headers={"User-Agent": "calyptia-tap-ci"})
            body = fetch(req).decode()
            for line in body.splitlines():
                parts = line.split()
                if len(parts) == 2:
                    digests.setdefault(parts[1], parts[0])
        for asset in missing:
            digests.setdefault(asset["name"], None)
    _release_cache[version] = digests
    return digests


def check_formula(path):
    errors = []
    text = Path(path).read_text()
    tokens = TOKEN_RE.findall(text)
    versions = [v for k, v in tokens if k == "version"]
    if not versions:
        return None, ["no version line"]
    version = versions[0]

    base = Path(path).name
    m = VERSIONED_RE.match(base)
    if m and m.group(1) != version:
        errors.append(f"file name says {m.group(1)} but version is {version}")
    m = MAJOR_RE.match(base)
    if m and version.split(".")[0] != m.group(1):
        errors.append(f"file name says major {m.group(1)} but version is {version}")

    pairs = []
    pending_url = None
    for key, value in tokens:
        if key == "url":
            if pending_url is not None:
                errors.append(f"url without a sha256: {pending_url}")
            pending_url = value
        elif key == "sha256":
            if pending_url is None:
                errors.append(f"sha256 without a url: {value}")
            else:
                pairs.append((pending_url, value))
                pending_url = None
    if pending_url is not None:
        errors.append(f"url without a sha256: {pending_url}")
    if not pairs:
        errors.append("no url/sha256 pairs")

    digests = None
    for url, sha in pairs:
        m = URL_RE.match(url)
        if not m:
            errors.append(f"url is not a {CLI_REPO} release download: {url}")
            continue
        if m.group("tag") != version:
            errors.append(f"url is for v{m.group('tag')} but version is {version}: {url}")
            continue
        if digests is None:
            digests = release_digests(version)
            if digests is None:
                errors.append(
                    f"{CLI_REPO} has no published release v{version}: merge this formula only "
                    f"after the product release that ships CLI {version} has run"
                )
                break
        name = m.group("name")
        if name not in digests:
            errors.append(f"release v{version} has no asset {name}")
        elif digests[name] is None:
            # Some early 3.x releases have neither an API digest nor a checksums file.
            # The asset exists, which is what brew needs; its hash can't be compared.
            print(f"::warning file={path}::release v{version} asset {name} has no digest to compare")
        elif digests[name] != sha:
            errors.append(f"sha256 mismatch for {name}: formula {sha}, release {digests[name]}")
    return version, errors


def main(argv):
    paths = [a for a in argv if a != "--all"]
    if "--all" in argv:
        paths = sorted(str(p) for p in Path("Formula").glob("*.rb"))
    paths = list(dict.fromkeys(paths))
    if not paths:
        print("::error::no formulae to check")
        return 1

    failed = 0
    versions = {}
    for path in paths:
        if not Path(path).is_file():
            print(f"::error file={path}::formula is missing")
            print(f"FAIL {path} (missing)")
            failed += 1
            continue
        version, errors = check_formula(path)
        versions[path] = version
        for err in errors:
            print(f"::error file={path}::{err}")
        status = "FAIL" if errors else "ok"
        print(f"{status:4} {path} ({version})")
        failed += bool(errors)

    latest = versions.get(LATEST)
    if latest:
        alias = f"Formula/calyptia@{latest.split('.')[0]}.rb"
        if alias not in versions:
            # Check it too: it ships alongside calyptia.rb and must be valid.
            if Path(alias).is_file():
                versions[alias], errors = check_formula(alias)
                for err in errors:
                    print(f"::error file={alias}::{err}")
                failed += bool(errors)
                print(f"{'FAIL' if errors else 'ok':4} {alias} ({versions[alias]})")
            else:
                versions[alias] = None
        if versions[alias] != latest:
            print(f"::error file={LATEST}::calyptia.rb is {latest} but {alias} is {versions[alias] or 'missing'}")
            failed += 1

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"Checked {len(versions)} formulae: {failed} failing.\n")
    print(f"checked {len(versions)} formulae, {failed} failing")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
