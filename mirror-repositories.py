#!/usr/bin/env python3
"""Mirror GitHub/GitLab branches, tags, and Git history into Forgejo."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


FORGEJO_URL = os.environ.get("FORGEJO_URL", "").rstrip("/")
FORGEJO_TOKEN = os.environ.get("FORGEJO_TOKEN", "")
FORGEJO_OWNER = os.environ.get("FORGEJO_OWNER", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITLAB_TOKEN = os.environ.get("GITLAB_TOKEN", "")
REPO_FILE = Path(os.environ.get("REPO_LIST", "repos.txt"))


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)


def parse_source(value: str) -> tuple[str, str, str]:
    """Return (clone URL, hostname, source repository name)."""
    value = value.strip()
    if "://" not in value:
        value = "https://github.com/" + value

    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise ValueError(f"unsupported repository URL: {value}")

    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"could not determine repository name from: {value}")

    # GitLab subgroups are supported; the final path component is the repo.
    repo_name = parts[-1]
    clone_url = f"https://{parsed.netloc}/{'/'.join(parts)}.git"
    return clone_url, parsed.hostname.lower(), repo_name


def read_repositories() -> list[tuple[str, str]]:
    if not REPO_FILE.is_file():
        raise FileNotFoundError(f"{REPO_FILE} was not found")

    entries: list[tuple[str, str]] = []
    for line_number, raw in enumerate(
        REPO_FILE.read_text(encoding="utf-8").splitlines(), 1
    ):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "->" in line:
            source, destination = (part.strip() for part in line.split("->", 1))
        else:
            source, destination = line, ""
        if not source:
            print(f"Skipping empty source on line {line_number}")
            continue
        entries.append((source, destination))
    return entries


def basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return f"AUTHORIZATION: basic {token}"


def git_env(host: str, username: str, token: str) -> dict[str, str]:
    env = os.environ.copy()
    if token:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.https://{host}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = basic_header(username, token)
    else:
        env.pop("GIT_CONFIG_COUNT", None)
        env.pop("GIT_CONFIG_KEY_0", None)
        env.pop("GIT_CONFIG_VALUE_0", None)
    return env


def forgejo_repo_exists(owner: str, repo: str) -> bool:
    url = (
        f"{FORGEJO_URL}/api/v1/repos/"
        f"{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"token {FORGEJO_TOKEN}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(
            f"Forgejo API returned HTTP {exc.code}: {detail}"
        ) from exc


def run_git(
    args: list[str],
    env: dict[str, str],
    cwd: Path | None = None,
) -> None:
    printable = " ".join(args)
    print(f"$ git {printable}")
    result = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.stdout:
        print(result.stdout.rstrip())
    if result.returncode:
        raise RuntimeError(
            f"git command failed with exit code {result.returncode}"
        )


def mirror_one(source: str, destination: str) -> None:
    clone_url, source_host, source_name = parse_source(source)
    target_name = destination or source_name
    print(f"\n== {source} -> {FORGEJO_OWNER}/{target_name}")

    if not forgejo_repo_exists(FORGEJO_OWNER, target_name):
        print(
            f"SKIP: destination repository "
            f"{FORGEJO_OWNER}/{target_name} does not exist"
        )
        return

    if source_host == "github.com":
        source_token, source_user = GITHUB_TOKEN, "x-access-token"
    else:
        source_token, source_user = GITLAB_TOKEN, "oauth2"

    source_env = git_env(source_host, source_user, source_token)
    forgejo_host = urllib.parse.urlparse(FORGEJO_URL).hostname
    if not forgejo_host:
        raise RuntimeError("FORGEJO_URL is invalid")
    destination_env = git_env(forgejo_host, FORGEJO_OWNER, FORGEJO_TOKEN)

    destination_url = (
        f"{FORGEJO_URL}/{urllib.parse.quote(FORGEJO_OWNER)}/"
        f"{urllib.parse.quote(target_name)}.git"
    )

    # Keep the working copy temporary: no persistent cache is stored on the runner.
    with tempfile.TemporaryDirectory(prefix="forgejo-git-mirror-") as temp:
        bare_repo = Path(temp) / "source.git"

        # Initialise an empty bare repo, then fetch branches and tags in one
        # operation instead of cloning and immediately fetching again.
        run_git(["init", "--bare", str(bare_repo)], source_env)
        run_git(
            ["--git-dir", str(bare_repo), "remote", "add", "origin", clone_url],
            source_env,
        )

        fetch_started = time.perf_counter()
        run_git(
            [
                "--git-dir", str(bare_repo),
                "fetch", "--force", "--prune", "origin",
                "+refs/heads/*:refs/heads/*",
                "+refs/tags/*:refs/tags/*",
            ],
            source_env,
        )
        fetch_elapsed = time.perf_counter() - fetch_started

        push_started = time.perf_counter()
        run_git(
            [
                "--git-dir", str(bare_repo),
                "push", "--force", "--prune",
                destination_url,
                "+refs/heads/*:refs/heads/*",
                "+refs/tags/*:refs/tags/*",
            ],
            destination_env,
        )
        push_elapsed = time.perf_counter() - push_started

    print(
        f"OK: mirrored branches, tags, and commit history to "
        f"{FORGEJO_OWNER}/{target_name} "
        f"(fetch {fetch_elapsed:.1f}s, push {push_elapsed:.1f}s)"
    )


def main() -> int:
    if not all((FORGEJO_URL, FORGEJO_TOKEN, FORGEJO_OWNER)):
        fail("set FORGEJO_URL, FORGEJO_TOKEN, and FORGEJO_OWNER")
        return 2

    try:
        entries = read_repositories()
    except Exception as exc:
        fail(str(exc))
        return 2

    failures = 0
    workers = 2
    print(f"Starting {len(entries)} repositories with up to {workers} running at once.")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(mirror_one, source, destination): (source, destination)
            for source, destination in entries
        }

        for future in as_completed(futures):
            source, destination = futures[future]
            try:
                future.result()
            except Exception as exc:
                failures += 1
                fail(
                    f"{source} -> "
                    f"{destination or '(same repository name)'}: {exc}"
                )

    print(
        f"\\nFinished: {len(entries) - failures} successful/skipped, "
        f"{failures} failed."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
