#!/usr/bin/env python3
import json, os, re, sys, urllib.error, urllib.parse, urllib.request

HOST = os.environ.get("HOST", "https://opencommit.eu").rstrip("/")
OWNER = os.environ.get("OWNER", "Jonas8272")
OUT = os.environ.get("OUT", "bundles")
NAME = "patches-bundle.json"


def fetch(url):
    """Return the body, or None on 404. Other errors raise."""
    req = urllib.request.Request(url, headers={"User-Agent": "latest-bundles/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def list_repos():
    repos, page = [], 1
    while True:
        body = fetch(f"{HOST}/api/v1/users/{OWNER}/repos?limit=50&page={page}")
        if body is None:
            sys.exit(f"user or API not found at {HOST}")
        batch = json.loads(body)
        if not batch:
            return repos
        repos += batch
        page += 1


def release_bundle(release):
    for asset in release.get("assets") or []:
        if asset["name"] == NAME:
            data = fetch(asset["browser_download_url"])
            if data is None:
                raise RuntimeError("release lists the file but download is 404")
            return data, release["tag_name"]
    return None


def find_bundle(repo, channel):
    """stable: latest stable release. prerelease: newest release of any kind
    (pre-releases included) that has the file. Both fall back to the default branch."""
    base = f"{OWNER}/{repo['name']}"
    if channel == "stable":
        body = fetch(f"{HOST}/api/v1/repos/{base}/releases/latest")
        releases = [json.loads(body)] if body is not None else []
    else:
        body = fetch(f"{HOST}/api/v1/repos/{base}/releases?draft=false&limit=10")
        releases = [r for r in (json.loads(body) if body is not None else []) if not r.get("draft")]
    for release in releases:
        found = release_bundle(release)
        if found:
            return found
    branch = urllib.parse.quote(repo["default_branch"])
    return fetch(f"{HOST}/{base}/raw/branch/{branch}/{NAME}"), "default branch"


GITHUB = ("github.com", "githubusercontent.com", "github.io", "ghcr.io")
URL = re.compile(r"https?://[^\s()<>\[\]\"'\\]*[^\s()<>\[\]\"'\\.,;:!?]")
MD_LINK = re.compile(r"!?\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\((https?://[^()\s]+)\)")
HISTORY = re.compile(r"https?://(?:www\.)?github\.com/([^/]+/[^/]+)/((?:compare|commit)/[^\s]+)")


class NeedsGitHub(Exception):
    pass


def on_github(url):
    host = (urllib.parse.urlsplit(str(url)).hostname or "").rstrip(".")
    return any(host == d or host.endswith("." + d) for d in GITHUB)


def has_github(info):
    return any(on_github(u) for u in URL.findall(json.dumps(info, ensure_ascii=False)))


def find_asset(repo_name, tags, filename):
    """URL of a release file hosted here (not on GitHub), or None."""
    for tag in dict.fromkeys(tags):
        tag = urllib.parse.quote(tag, safe="")
        body = fetch(f"{HOST}/api/v1/repos/{OWNER}/{repo_name}/releases/tags/{tag}")
        if body is None:
            continue
        for asset in json.loads(body).get("assets") or []:
            url = asset.get("browser_download_url")
            if asset.get("name") == filename and url and not on_github(url):
                return url
    return None


def not_found(url):
    """True only on a definite 404. Outages and other errors give False."""
    req = urllib.request.Request(url, headers={"User-Agent": "latest-bundles/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            return False
    except urllib.error.HTTPError as e:
        return e.code == 404
    except OSError:
        return False


def replace_download_links(repo_name, info):
    """Swap GitHub file links for the same files here."""
    for key in ("download_url", "signature_download_url"):
        url = info.get(key)
        if not url or not on_github(url):
            continue
        parts = [urllib.parse.unquote(x) for x in urllib.parse.urlsplit(url).path.split("/")]
        filename = parts[-1]
        version = str(info["version"]).removeprefix("v")
        tags = ["v" + version, version]
        if "download" in parts[:-2]:  # .../releases/download/<tag>/<file>
            tags.insert(0, "/".join(parts[parts.index("download") + 1:-1]))
        local = find_asset(repo_name, tags, filename)
        if local is None and key == "signature_download_url" and not_found(url):
            print(f"  note {repo_name}: {filename} does not exist at the source, signature link left blank")
            local = ""
        if local is None:
            raise NeedsGitHub(f"{filename} is not attached to a matching release on {HOST}")
        info[key] = local


def replace_page_url(repo_name, info):
    """Point page_url at the same release page here, or drop it if there is none."""
    url = info.get("page_url")
    if not url or not on_github(url):
        return
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    if "/releases/tag/" in path:
        tag = path.split("/releases/tag/", 1)[1].strip("/")
        quoted = urllib.parse.quote(tag, safe="")
        if fetch(f"{HOST}/api/v1/repos/{OWNER}/{repo_name}/releases/tags/{quoted}") is not None:
            info["page_url"] = f"{HOST}/{OWNER}/{repo_name}/releases/tag/{urllib.parse.quote(tag)}"
            return
    del info["page_url"]


def upstream_of(info):
    """The GitHub owner/repo this bundle came from, or None."""
    m = re.match(r"https?://(?:www\.)?github\.com/([^/]+/[^/]+)/", str(info.get("download_url", "")))
    if m:
        return m[1].lower()
    repos = [m[1].lower() for u in URL.findall(str(info.get("description", "")))
             if (m := HISTORY.match(u))]
    return max(repos, key=repos.count) if repos else None


def clean_description(repo_name, text, upstream):
    """Point compare/commit links here; drop other GitHub links, keep their text."""
    def local(url):
        m = HISTORY.match(url)
        if m and m[1].lower() == upstream:
            return f"{HOST}/{OWNER}/{repo_name}/{m[2]}"
        return None

    def markdown_link(m):
        if not on_github(m[2]):
            return m[0]
        new = local(m[2])
        return f"[{m[1]}]({new})" if new else m[1]

    def bare_url(m):
        if not on_github(m[0]):
            return m[0]
        return local(m[0]) or ""

    return URL.sub(bare_url, MD_LINK.sub(markdown_link, text))


def remove_github(repo_name, info):
    """Make info free of GitHub links, or raise NeedsGitHub."""
    upstream = upstream_of(info)  # read before links are swapped
    replace_download_links(repo_name, info)
    replace_page_url(repo_name, info)
    if isinstance(info.get("description"), str):
        info["description"] = clean_description(repo_name, info["description"], upstream)
    left = [f"{key}: {url}" for key, value in info.items()  # final check on every field
            for url in URL.findall(json.dumps(value, ensure_ascii=False)) if on_github(url)]
    if left or has_github(info):
        raise NeedsGitHub("GitHub link left in " + ("; ".join(left[:3]) or "a field name"))


CHANNELS = ("stable", "prerelease")


def drop_github_copy(channel, repo_name):
    """Delete a previously saved copy only if it still has GitHub links."""
    path = os.path.join(OUT, channel, repo_name, NAME)
    try:
        with open(path, "rb") as f:
            old = json.load(f)
    except FileNotFoundError:
        return
    if has_github(old):
        os.remove(path)
        print(f"  removed old {channel} copy of {repo_name} that had GitHub links")


def save(channel, repo_name, data):
    folder = os.path.join(OUT, channel, repo_name)
    path = os.path.join(folder, NAME)
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except FileNotFoundError:
        pass
    os.makedirs(folder, mode=0o755, exist_ok=True)
    tmp = os.path.join(folder, ".new")
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)  # atomic: readers never see half a file
    return True


def process(channel, repo):
    """Returns 'saved', 'missing' or 'skipped'. Raises on errors."""
    name = repo["name"]
    data, source = find_bundle(repo, channel)
    if data is None:
        return "skipped"
    info = json.loads(data)
    # an empty template file must not be published
    if not isinstance(info, dict) or not info.get("version") or not info.get("download_url"):
        print(f"skip {channel}/{name}: no version/download_url in {NAME}")
        return "skipped"
    try:
        original = dict(info)
        remove_github(name, info)
        if info != original:
            data = (json.dumps(info, indent=2, ensure_ascii=False) + "\n").encode()
            source += ", GitHub links removed"
    except NeedsGitHub as e:
        print(f"NOT SAVED {channel}/{name}: {e}")
        drop_github_copy(channel, name)
        return "missing"
    changed = save(channel, name, data)
    print(f"{channel}/{name}: {info['version']} from {source} ({'updated' if changed else 'unchanged'})")
    return "saved"


def main():
    counts = {c: {"saved": 0, "missing": [], "failed": 0} for c in CHANNELS}
    for repo in list_repos():
        name = repo["name"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or name in (".", ".."):
            continue
        for channel in CHANNELS:  # one channel failing never blocks the other
            try:
                result = process(channel, repo)
            except Exception as e:  # keep the old copy, carry on
                counts[channel]["failed"] += 1
                print(f"ERROR {channel}/{name}: {e}", file=sys.stderr)
                continue
            if result == "saved":
                counts[channel]["saved"] += 1
            elif result == "missing":
                counts[channel]["missing"].append(name)
    if os.path.isdir(OUT):  # copies from the old layout (bundles/<repo>/...)
        for d in sorted(os.listdir(OUT)):
            if d not in CHANNELS and os.path.exists(os.path.join(OUT, d, NAME)):
                print(f"note: old-layout copy {OUT}/{d}/{NAME} is no longer updated, you can delete it")
    failed = 0
    for channel, c in counts.items():
        if c["missing"]:
            print(f"not saved in {channel} ({len(c['missing'])}): {', '.join(c['missing'])}")
        print(f"done {channel}: {c['saved']} bundle(s), {len(c['missing'])} not saved, {c['failed']} error(s)")
        failed += c["failed"]
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()