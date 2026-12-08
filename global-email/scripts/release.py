#!/usr/bin/env python3
"""Release global-email in one command.

    python3 global-email/scripts/release.py patch --notes "Fix Yahoo drafts folder" [--notes "..."]
    python3 global-email/scripts/release.py 0.7.0 --notes "..." --dry-run

Steps: check the repo, set the version (mail_bridge.py + package.json), add a CHANGELOG entry, run the
tests, rebuild the public toolkit ZIP, commit with git-attest, push master (this also updates the public
guide at skills.sb28.ai), publish to pkg.sb28.ai, record the release in the telemetry D1 so installs see
it in their daily update check, and confirm /v1/latest reports it.

Commit provenance comes from the environment (required unless --dry-run):
    RELEASE_PROVIDER, RELEASE_TOOL, RELEASE_MODEL, RELEASE_SESSION   (passed to git-attest)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]          # .../hosted-skills/global-email
REPO = PKG.parent                                   # .../hosted-skills
REGISTRY = Path("~/dev/sv-pkg-registry").expanduser()
TELEMETRY = Path("~/dev/global-email-telemetry").expanduser()
LATEST_URL = "https://global-email.sb28.ai/v1/latest"
ZIP_FILES = ["mail_bridge.py", "global-email", "bin/global-email", "requirements.txt", "accounts.example.json",
             "package.json", "CHANGELOG.md"]
ZIP_NAME = "global-email-toolkit.zip"


def say(msg: str) -> None:
    print(f"[release] {msg}", flush=True)


def run(cmd: list[str], cwd: Path = REPO, env: dict | None = None, capture: bool = False) -> str:
    result = subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})}, text=True,
                            capture_output=capture)
    if result.returncode != 0:
        if capture:
            sys.stderr.write(result.stdout + result.stderr)
        sys.exit(f"[release] failed: {' '.join(cmd[:4])}… (exit {result.returncode})")
    return result.stdout if capture else ""


def current_version() -> str:
    match = re.search(r'^__version__ = "([^"]+)"', (PKG / "mail_bridge.py").read_text(), re.M)
    if not match:
        sys.exit("[release] __version__ not found in mail_bridge.py")
    return match.group(1)


def next_version(current: str, bump: str) -> str:
    if re.fullmatch(r"\d+\.\d+\.\d+", bump):
        return bump
    major, minor, patch = (int(x) for x in current.split("."))
    return {"major": f"{major + 1}.0.0", "minor": f"{major}.{minor + 1}.0", "patch": f"{major}.{minor}.{patch + 1}"}[bump]


def vt(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def check_repo() -> None:
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True).strip()
    if branch != "master":
        sys.exit(f"[release] on branch {branch}; release from master")
    run(["git", "fetch", "--quiet", "origin"])
    behind = run(["git", "rev-list", "--count", "HEAD..origin/master"], capture=True).strip()
    if behind != "0":
        sys.exit(f"[release] master is {behind} commit(s) behind origin; pull first")
    dirty = [line[3:] for line in run(["git", "status", "--porcelain"], capture=True).splitlines()]
    outside = [path for path in dirty if not path.startswith("global-email/")]
    if outside:
        sys.exit(f"[release] uncommitted changes outside global-email/: {', '.join(outside)}")
    if dirty:
        say(f"including {len(dirty)} uncommitted change(s) under global-email/ in the release commit")


def set_version(version: str, notes: list[str]) -> None:
    bridge = PKG / "mail_bridge.py"
    bridge.write_text(re.sub(r'^__version__ = "[^"]+"', f'__version__ = "{version}"', bridge.read_text(), count=1, flags=re.M))
    package = json.loads((PKG / "package.json").read_text())
    package["version"] = version
    (PKG / "package.json").write_text(json.dumps(package, indent=2) + "\n")
    changelog = PKG / "CHANGELOG.md"
    body = changelog.read_text().split("\n", 1)[1].lstrip("\n") if changelog.exists() else ""
    entry = f"## {version} ({dt.date.today().isoformat()})\n\n" + "".join(f"- {n}\n" for n in notes)
    changelog.write_text("# Changelog\n\n" + entry + ("\n" + body if body else ""))


def run_tests() -> None:
    say("running tests")
    run(["uv", "run", "--no-project", "--with", "pytest", "--with-requirements", "requirements.txt",
         "python", "-m", "pytest", "-q", "tests"], cwd=PKG,
        env={"GLOBAL_EMAIL_TELEMETRY": "0", "GLOBAL_EMAIL_UPDATE_CHECK": "0"})


def build_zip() -> None:
    """The public ZIP, plus its sha256 beside it: `global-email update` refuses a ZIP that does not match."""
    path = PKG / ZIP_NAME
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ZIP_FILES:
            archive.write(PKG / name, name)
    (PKG / (ZIP_NAME + ".sha256")).write_text(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {ZIP_NAME}\n")


def pnpm_path() -> str:
    """publish-local packs with pnpm; corepack's pnpm 12 build lacks pnpm.cjs, so pin pnpm 10."""
    pnpm10 = Path("~/.cache/node/corepack/v1/pnpm/10.33.2/bin/pnpm.cjs").expanduser()
    if not pnpm10.exists():
        return os.environ["PATH"]
    shim_dir = Path("~/.cache/global-email-release/pnpm-shim").expanduser()
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "pnpm"
    shim.write_text(f'#!/bin/sh\nexec node {pnpm10} "$@"\n')
    shim.chmod(0o755)
    return f"{shim_dir}:{os.environ['PATH']}"


def sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def main() -> None:
    parser = argparse.ArgumentParser(description="Release global-email (version, changelog, tests, commit, push, publish).")
    parser.add_argument("bump", help="patch, minor, major, or an explicit X.Y.Z")
    parser.add_argument("--notes", action="append", required=True, help="Changelog line (repeat for several).")
    parser.add_argument("--dry-run", action="store_true", help="Check, set version, test and build, then restore; no commit/push/publish.")
    args = parser.parse_args()

    attest = {k: os.environ.get(f"RELEASE_{k.upper()}") for k in ("provider", "tool", "model", "session")}
    if not args.dry_run and not all(attest.values()):
        sys.exit("[release] set RELEASE_PROVIDER, RELEASE_TOOL, RELEASE_MODEL and RELEASE_SESSION for git-attest")

    check_repo()
    old = current_version()
    new = next_version(old, args.bump)
    if vt(new) <= vt(old):
        sys.exit(f"[release] {new} is not newer than {old}")
    say(f"{old} -> {new}")
    touched = [PKG / n for n in ("mail_bridge.py", "package.json", "CHANGELOG.md", ZIP_NAME, ZIP_NAME + ".sha256")]
    saved = {path: path.read_bytes() if path.exists() else None for path in touched}
    set_version(new, args.notes)
    try:
        run_tests()
        build_zip()
    finally:
        if args.dry_run:
            for path, content in saved.items():
                path.write_bytes(content) if content is not None else path.unlink(missing_ok=True)
    if args.dry_run:
        say(f"dry run passed for {new}; version, changelog and ZIP restored, nothing committed")
        return

    message = f"global-email {new}: {args.notes[0]}\n\n" + "".join(f"- {n}\n" for n in args.notes)
    run(["git", "add", "global-email"])
    run(["git-attest", "commit", "--provider", attest["provider"], "--tool", attest["tool"], "--model", attest["model"],
         "--session", attest["session"], "--", "-m", message])
    commit = run(["git", "rev-parse", "HEAD"], capture=True).strip()
    run(["git", "push", "origin", "master"])
    say(f"pushed {commit[:7]}; public guide at skills.sb28.ai updates from GitHub")

    say("publishing to pkg.sb28.ai")
    out = run(["bun", "run", "publish-local", "global-email"], cwd=REGISTRY, capture=True,
              env={"PATH": pnpm_path(), "TMPDIR": str(Path("~/.cache/tmp").expanduser())})
    match = re.search(r"verified \S+/global-email/" + commit + r" -> /global-email/-/([0-9a-f]{64})\.tgz", out)
    if not match or f"global-email@{new} " not in out:
        sys.stderr.write(out)
        sys.exit("[release] publish output did not confirm this version and commit")
    sha = match.group(1)

    notes = "; ".join(args.notes)
    run(["wrangler", "d1", "execute", "global-email-telemetry", "--remote", "--command",
         "INSERT INTO releases (version, git_commit, sha256, notes) VALUES "
         f"({sql_quote(new)}, {sql_quote(commit)}, {sql_quote(sha)}, {sql_quote(notes)})"], cwd=TELEMETRY, capture=True)
    for _ in range(10):
        try:
            with urllib.request.urlopen(urllib.request.Request(LATEST_URL + f"?v={new}", headers={"cache-control": "no-cache", "user-agent": "global-email-release"}), timeout=10) as r:
                if json.loads(r.read()).get("version") == new:
                    break
        except Exception:
            pass
        time.sleep(3)
    else:
        sys.exit("[release] /v1/latest did not report the new version")

    say(f"released global-email {new}")
    print(json.dumps({"version": new, "commit": commit, "sha256": sha,
                      "download": f"https://pkg.sb28.ai/global-email/{commit}",
                      "latest_tag": "https://pkg.sb28.ai/global-email/branch:master",
                      "installs_notified": "within 24h, at their next command"}, indent=2))


if __name__ == "__main__":
    main()
