#!/usr/bin/env python3
"""Mirror GitHub and GitLab releases (notes + downloadable assets) into Forgejo.

Missing destination repositories are skipped. HTTP errors include response details.

repos.txt accepts source repositories, optionally mapped to a Forgejo repo:
  owner/repo
  https://github.com/owner/repo
  https://gitlab.com/group/project
  https://gitlab.com/group/subgroup/project
  https://gitlab.example.com/group/project
  https://github.com/owner/repo -> destination-repo-name

Without a mapping, the destination name defaults to the source project name.
Plain owner/repo entries mean GitHub. Destination Forgejo repositories must
already exist.

Environment:
  FORGEJO_URL, FORGEJO_TOKEN, FORGEJO_OWNER  required destination settings
  GITHUB_TOKEN  optional GitHub read token
  GITLAB_TOKEN  optional GitLab read token (read_api)
  TARGET_SUFFIX optional suffix for destination repository names
  GITHUB_API    optional GitHub API override

Defaults: all releases, keep all, no script-side asset size limit, 3 concurrent
asset transfers. Use --workers 1 for sequential asset transfers.
"""
import argparse
import concurrent.futures
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request

GH_API = os.environ.get("GITHUB_API", "https://api.github.com").rstrip("/")
UA = "forgejo-release-sync/2.2"
PRINT_LOCK = threading.Lock()
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
MAX_RETRIES = 3  # retries after the initial attempt


def log(message, *, error=False):
    with PRINT_LOCK:
        print(message, file=sys.stderr if error else sys.stdout, flush=True)


def retry_delay(attempt, error=None):
    if isinstance(error, urllib.error.HTTPError):
        value = error.headers.get("Retry-After") if error.headers else None
        if value:
            try:
                return min(60.0, max(1.0, float(value)))
            except ValueError:
                pass
    return min(30.0, 2.0 ** attempt)


def is_transient(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in RETRYABLE_HTTP
    if isinstance(error, urllib.error.URLError):
        reason = error.reason
        return isinstance(reason, (TimeoutError, socket.timeout, ConnectionError, OSError))
    return isinstance(error, (TimeoutError, socket.timeout, ConnectionError))


def http(url, headers=None, method="GET", data=None, timeout=120, retry=True):
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=data)
    attempts = MAX_RETRIES + 1 if retry and method.upper() == "GET" else 1
    for attempt in range(attempts):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except Exception as error:
            if attempt + 1 >= attempts or not is_transient(error):
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            delay = retry_delay(attempt, error)
            log(f"   ! temporary {type(error).__name__} opening {url}; "
                f"retry {attempt + 1}/{MAX_RETRIES} in {delay:g}s")
            time.sleep(delay)


def get_bytes(url, headers, timeout=120):
    """Fetch a complete GET response, retrying if the connection drops mid-body."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            request = urllib.request.Request(url, headers=headers, method="GET")
            response = urllib.request.urlopen(request, timeout=timeout)
            try:
                return response.read()
            finally:
                response.close()
        except Exception as error:
            if attempt >= MAX_RETRIES or not is_transient(error):
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            delay = retry_delay(attempt, error)
            log("   ! temporary GET failure for " + url + ": " + str(error) +
                "; retry " + str(attempt + 1) + "/" + str(MAX_RETRIES) +
                " in " + str(delay) + "s")
            time.sleep(delay)


def json_get(url, headers):
    return json.loads(get_bytes(url, headers).decode("utf-8"))


def describe_http_error(error, provider=None):
    """Return an actionable HTTP error description, including API response details."""
    status = error.code
    headers = error.headers or {}
    raw = error.read().decode("utf-8", errors="replace").strip()
    message = ""
    if raw:
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                message = (payload.get("message") or payload.get("error_description")
                           or payload.get("error") or "")
            else:
                message = raw
        except (ValueError, TypeError):
            message = raw
    message = " ".join(str(message).split())[:1000]
    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")
    retry_after = headers.get("Retry-After")
    request_id = headers.get("X-GitHub-Request-Id") or headers.get("X-Request-Id")
    hints = []
    if status == 403:
        lower = message.lower()
        if remaining == "0" or "rate limit" in lower or "secondary rate limit" in lower:
            hints.append("likely API rate limit; check X-RateLimit-Remaining and Retry-After")
        elif ("resource not accessible" in lower or "permission" in lower
              or "must have" in lower or "access denied" in lower):
            hints.append("likely token scope or repository access permission")
        else:
            hints.append("forbidden; could be repository permissions, abuse protection, or asset access")
    elif status == 404:
        hints.append("not found; the repository, release, or asset may be unavailable to this token")
    elif status == 429:
        hints.append("rate limited; wait before retrying")
    details = [f"HTTP {status} {error.reason}"]
    if message:
        details.append(f"response: {message}")
    if hints:
        details.append("diagnosis: " + "; ".join(hints))
    if remaining is not None:
        details.append(f"rate-limit remaining: {remaining}")
    if reset is not None:
        details.append(f"rate-limit reset (Unix): {reset}")
    if retry_after is not None:
        details.append(f"retry-after: {retry_after}")
    if request_id:
        details.append(f"request-id: {request_id}")
    return " | ".join(details)


def fj(base, token, path, method="GET", body=None):
    headers = {"Authorization": "token " + token, "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    url = base + "/api/v1" + path
    if method.upper() == "GET":
        raw = get_bytes(url, headers)
    else:
        with http(url, headers, method, data) as response:
            raw = response.read()
    return json.loads(raw) if raw else None


def upload(base, token, owner, repo, release_id, name, filename):
    boundary = uuid.uuid4().hex
    safe_name = name.replace('"', "_").replace("\r", "_").replace("\n", "_")
    head = (f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; '
            f'filename="{safe_name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    size = os.path.getsize(filename)
    with tempfile.TemporaryFile() as body:
        body.write(head)
        with open(filename, "rb") as source:
            while chunk := source.read(1024 * 1024):
                body.write(chunk)
        body.write(tail)
        body.seek(0)
        headers = {
            "Authorization": "token " + token,
            "Content-Type": "multipart/form-data; boundary=" + boundary,
            "Content-Length": str(size + len(head) + len(tail)),
        }
        query = urllib.parse.urlencode({"name": name})
        url = f"{base}/api/v1/repos/{owner}/{repo}/releases/{release_id}/assets?{query}"
        req = urllib.request.Request(url, method="POST", headers=headers, data=body)
        # Do not automatically retry POST uploads: the server may have accepted
        # the asset before a connection was interrupted, creating duplicates.
        with urllib.request.urlopen(req, timeout=600) as response:
            response.read()


def parse_repo(line):
    value = line.strip()
    target = None
    if "->" in value:
        value, target = [part.strip() for part in value.rsplit("->", 1)]
        if not target or "/" in target or not re.fullmatch(r"[\w.-]+", target):
            return None
    if "://" not in value:
        match = re.fullmatch(r"([\w.-]+)/([\w.-]+?)(?:\.git)?", value)
        if not match:
            return None
        repo = ("github", "github.com", match.group(1), match.group(2).removesuffix(".git"))
        return repo + (target,)
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if parts and parts[-1].endswith(".git"):
        parts[-1] = parts[-1][:-4]
    if len(parts) < 2:
        return None
    if host == "github.com":
        if len(parts) != 2:
            return None
        repo = ("github", host, parts[0], parts[1])
    else:
        repo = ("gitlab", host, "/".join(parts[:-1]), parts[-1])
    return repo + (target,)


def gh_headers(token):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": UA}
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def gl_headers(token):
    headers = {"User-Agent": UA}
    if token:
        headers["PRIVATE-TOKEN"] = token
    return headers


def get_releases(repo, token, limit=0):
    provider, host, namespace, name = repo[:4]
    releases, page = [], 1
    while True:
        if provider == "github":
            url = (f"{GH_API}/repos/{urllib.parse.quote(namespace, safe='')}/"
                   f"{urllib.parse.quote(name, safe='')}/releases?per_page=100&page={page}")
            batch = json_get(url, gh_headers(token))
            batch = [item for item in batch if not item.get("draft")]
        else:
            project = urllib.parse.quote(namespace + "/" + name, safe="")
            url = f"https://{host}/api/v4/projects/{project}/releases?per_page=100&page={page}"
            batch = json_get(url, gl_headers(token))
            batch = [item for item in batch if not item.get("upcoming_release")]
        if not batch:
            break
        releases.extend(batch)
        if (limit and len(releases) >= limit) or len(batch) < 100:
            break
        page += 1
    return releases[:limit] if limit else releases


def assets_for(provider, release):
    if provider == "github":
        return [{
            "name": item.get("name") or "asset",
            "url": item.get("browser_download_url"),
            "size": item.get("size") or 0,
        } for item in release.get("assets", []) if item.get("state", "uploaded") == "uploaded"]
    result = []
    for item in release.get("assets", {}).get("links", []):
        url = item.get("direct_asset_url") or item.get("url")
        if url:
            result.append({
                "name": item.get("name") or os.path.basename(urllib.parse.urlparse(url).path) or "asset",
                "url": url,
                "size": item.get("size") or 0,
            })
    return result


def download(asset, filename, provider, token, source_host):
    headers = {"User-Agent": UA}
    asset_host = urllib.parse.urlparse(asset["url"]).hostname or ""
    # Only send source credentials to that provider's own host. Release assets
    # may redirect to a separate CDN, which must not receive a private token.
    if token and asset_host.lower() == source_host.lower():
        if provider == "github":
            headers["Authorization"] = "Bearer " + token
        else:
            headers["PRIVATE-TOKEN"] = token

    # Retry the whole download if the connection drops mid-stream. Reopen the
    # destination in write mode each time so a partial file is never retained.
    for attempt in range(MAX_RETRIES + 1):
        try:
            with http(asset["url"], headers, timeout=600, retry=False) as response:
                with open(filename, "wb") as output:
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
            return
        except Exception as error:
            if attempt >= MAX_RETRIES or not is_transient(error):
                raise
            delay = retry_delay(attempt, error)
            log(f"      ! interrupted download of {asset['name']}: {error}; "
                f"retry {attempt + 1}/{MAX_RETRIES} in {delay:g}s")
            time.sleep(delay)


def transfer_asset(asset, tag, release_id, existing_names, provider, source_token,
                   host, env, target, args):
    name = asset["name"]
    if not asset["url"] or name in existing_names:
        return 0
    size = asset["size"]
    mb = size / 1048576
    if args.max_mb and size and mb > args.max_mb:
        log(f"      SKIP asset {name} ({mb:.1f} MB exceeds {args.max_mb} MB limit)")
        return 0
    size_text = f"{mb:.1f} MB" if size else "size unknown"
    started = time.monotonic()
    log(f"      START asset: {name} ({size_text})")
    if args.dry_run:
        log(f"      DRY RUN: would download and upload {name}")
        return 0

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False) as temp:
            temp_path = temp.name
        download(asset, temp_path, provider, source_token, host)
        downloaded = os.path.getsize(temp_path)
        log(f"      DOWNLOADED: {name} ({downloaded / 1048576:.1f} MB); uploading")
        upload(env["url"], env["token"], env["owner"], target,
               release_id, name, temp_path)
        elapsed = time.monotonic() - started
        log(f"      SUCCESS asset: {name} ({elapsed:.1f}s total)")
        return 0
    except urllib.error.HTTPError as error:
        log(f"      FAILED asset: {name}: {describe_http_error(error, provider)}", error=True)
    except Exception as error:
        log(f"      FAILED asset: {name}: {type(error).__name__}: {error}", error=True)
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
    log(f"      Asset elapsed before failure: {time.monotonic() - started:.1f}s", error=True)
    return 1


def prune(repo, args, env, target):
    provider = repo[0]
    source_token = env["github_token"] if provider == "github" else env["gitlab_token"]
    tags = {item["tag_name"] for item in get_releases(repo, source_token)}
    mine, page = [], 1
    while True:
        batch = fj(env["url"], env["token"], f"/repos/{env['owner']}/{target}/releases?limit=50&page={page}")
        if not batch:
            break
        mine.extend(batch)
        if len(batch) < 50:
            break
        page += 1
    mine.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    for release in mine[args.keep:]:
        if release.get("tag_name") in tags:
            log(f"   - delete old release {release['tag_name']}")
            if not args.dry_run:
                fj(env["url"], env["token"],
                   f"/repos/{env['owner']}/{target}/releases/{release['id']}", "DELETE")


def get_destination_releases(env, target):
    """Fetch destination releases once, indexed by tag, instead of one GET per tag."""
    releases_by_tag = {}
    page = 1
    while True:
        batch = fj(
            env["url"], env["token"],
            f"/repos/{env['owner']}/{target}/releases?limit=50&page={page}",
        )
        if not batch:
            break
        for release in batch:
            tag = release.get("tag_name")
            if tag:
                releases_by_tag[tag] = release
        if len(batch) < 50:
            break
        page += 1
    return releases_by_tag


def sync_repo(repo, args, env, repo_index, repo_total):
    provider, host, namespace, name, mapped_target = repo
    target = mapped_target or (name + env["suffix"])
    label = f"{host}/{namespace}/{name}"
    started = time.monotonic()
    log(f"\n[{repo_index}/{repo_total}] START repository: {label} -> {env['owner']}/{target}")
    try:
        info = fj(env["url"], env["token"], f"/repos/{env['owner']}/{target}")
        branch = info.get("default_branch") or ""
    except urllib.error.HTTPError as error:
        if error.code == 404:
            log(f"[{repo_index}/{repo_total}] SKIP: destination repository {env['owner']}/{target} does not exist")
            return 0
        raise

    source_token = env["github_token"] if provider == "github" else env["gitlab_token"]
    releases = get_releases(repo, source_token, args.limit)
    log(f"[{repo_index}/{repo_total}] Found {len(releases)} source releases")
    log(f"[{repo_index}/{repo_total}] Fetching destination releases for local comparison")
    existing_by_tag = get_destination_releases(env, target)
    log(f"[{repo_index}/{repo_total}] Loaded {len(existing_by_tag)} destination releases")
    failures = 0
    for release_index, release in enumerate(reversed(releases), 1):
        tag = release["tag_name"]
        log(f"   [{repo_index}/{repo_total} | release {release_index}/{len(releases)}] "
            f"Checking release: {tag}")
        existing = existing_by_tag.get(tag)

        if existing is None:
            log(f"      CREATE release: {tag}")
            if args.dry_run:
                existing = {"id": 0, "assets": []}
            else:
                body = release.get("body")
                if body is None:
                    body = release.get("description") or ""
                existing = fj(env["url"], env["token"],
                              f"/repos/{env['owner']}/{target}/releases", "POST", {
                    "tag_name": tag,
                    "target_commitish": branch,
                    "name": release.get("name") or tag,
                    "body": body or "",
                    "prerelease": bool(release.get("prerelease", False)),
                    "draft": False,
                })
            # Keep the in-memory index current for the rest of this run.
            existing_by_tag[tag] = existing
        else:
            log(f"      EXISTING release: {tag}")

        assets = assets_for(provider, release)
        existing_assets = {item.get("name") for item in existing.get("assets", [])}
        pending = [asset for asset in assets
                   if asset.get("url") and asset["name"] not in existing_assets
                   and not (args.max_mb and asset.get("size")
                            and asset["size"] / 1048576 > args.max_mb)]
        log(f"      Assets: {len(assets)} source, {len(pending)} to transfer, "
            f"{len(assets) - len(pending)} already present or skipped")
        if args.workers == 1 or len(pending) < 2:
            for asset in assets:
                failures += transfer_asset(asset, tag, existing["id"], existing_assets,
                                           provider, source_token, host, env, target, args)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = [pool.submit(transfer_asset, asset, tag, existing["id"],
                                       existing_assets, provider, source_token, host,
                                       env, target, args) for asset in assets]
                for future in concurrent.futures.as_completed(futures):
                    try:
                        failures += future.result()
                    except Exception as error:
                        failures += 1
                        log(f"      FAILED asset worker: {type(error).__name__}: {error}", error=True)

    if args.keep:
        log(f"   Pruning destination releases (keep newest {args.keep})")
        try:
            prune(repo, args, env, target)
        except urllib.error.HTTPError as error:
            failures += 1
            log(f"   ! prune failed: {describe_http_error(error, provider)}", error=True)
        except Exception as error:
            failures += 1
            log(f"   ! prune failed: {type(error).__name__}: {error}", error=True)

    elapsed = time.monotonic() - started
    status = "COMPLETED WITH ERRORS" if failures else "COMPLETED"
    log(f"[{repo_index}/{repo_total}] {status}: {label} | "
        f"{len(releases)} releases | {failures} failed operations | {elapsed:.1f}s")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repos", nargs="?", default="repos.txt")
    parser.add_argument("--limit", type=int, default=0, help="newest N releases (0 = all)")
    parser.add_argument("--keep", type=int, default=0, help="keep newest N on Forgejo (0 = keep all)")
    parser.add_argument("--max-mb", type=int, default=0, help="skip assets above N MB (0 = unlimited)")
    parser.add_argument("--workers", type=int, default=3,
                        help="maximum concurrent asset transfers (default: 3; use 1 for sequential)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if min(args.limit, args.keep, args.max_mb) < 0:
        parser.error("--limit, --keep and --max-mb must be zero or greater")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.keep and (not args.limit or args.limit > args.keep):
        args.limit = args.keep

    env = {
        "url": os.environ.get("FORGEJO_URL", "").rstrip("/"),
        "token": os.environ.get("FORGEJO_TOKEN", ""),
        "owner": os.environ.get("FORGEJO_OWNER", ""),
        "github_token": os.environ.get("GITHUB_TOKEN", ""),
        "gitlab_token": os.environ.get("GITLAB_TOKEN", ""),
        "suffix": os.environ.get("TARGET_SUFFIX", ""),
    }
    if not all(env[key] for key in ("url", "token", "owner")):
        sys.exit("Set FORGEJO_URL, FORGEJO_TOKEN and FORGEJO_OWNER.")

    repos = []
    with open(args.repos, encoding="utf-8") as repo_file:
        for line_number, line in enumerate(repo_file, 1):
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            repo = parse_repo(value)
            if not repo:
                log(f"Skipping unreadable repository line {line_number}: {value}", error=True)
                continue
            repos.append((value, repo))

    total = len(repos)
    log(f"Starting release sync: {total} repositories | {args.workers} asset worker(s) | "
        f"HTTP timeouts unchanged (120s API, 600s asset transfer)")
    failures = 0
    overall_started = time.monotonic()
    for index, (value, repo) in enumerate(repos, 1):
        try:
            failures += sync_repo(repo, args, env, index, total)
        except urllib.error.HTTPError as error:
            failures += 1
            log(f"[{index}/{total}] FAILED repository {value}: {describe_http_error(error, repo[0])}",
                error=True)
        except Exception as error:
            failures += 1
            log(f"[{index}/{total}] FAILED repository {value}: {type(error).__name__}: {error}",
                error=True)
        if index < total:
            time.sleep(1)

    elapsed = time.monotonic() - overall_started
    log(f"\nSYNC FINISHED: {total} repositories | {failures} failed operations | {elapsed:.1f}s")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
