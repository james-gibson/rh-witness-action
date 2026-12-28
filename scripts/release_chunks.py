#!/usr/bin/env python3
"""Restore/upload witness chunk checkpoints as GitHub Release assets.

The base image intentionally carries no upstream or chunk artifacts. Each run
restores prior delta tarballs from a single GitHub Release (`rh-chunks`), replays
them with `chunk.py replay`, builds one frontier slice, then publishes its own
delta tarball to the same release. Uses only the Python standard library (the
base image has no `gh` CLI), with `GITHUB_TOKEN` from Actions.
"""

import argparse
import io
import json
import os
import pathlib
import sys
import tarfile
import urllib.error
import urllib.request

API = "https://api.github.com"
PREFIX = "rh-chunk-base-"


def die(message):
    sys.exit("release_chunks: " + message)


def env():
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        die("GITHUB_TOKEN and GITHUB_REPOSITORY are required")
    return token, repo


def api(token, method, path, data=None, content_type="application/json"):
    url = path if path.startswith("https://") else API + path
    body = None
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + token,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "rh-witness-action",
    }
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw and "json" in (resp.headers.get("Content-Type") or "") else raw)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def get_release(token, repo, tag):
    status, data = api(token, "GET", f"/repos/{repo}/releases/tags/{tag}")
    if status == 404:
        return None
    if status != 200:
        die(f"GET release {tag} failed ({status}): {data}")
    return data


def download_release_asset(repo, tag, name):
    """Fetch a release asset from its public download URL (no API auth header,
    which must not be forwarded across the CDN redirect)."""
    url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
    req = urllib.request.Request(url, headers={"User-Agent": "rh-witness-action"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace")


def restore(args):
    token, repo = env()
    release = get_release(token, repo, args.tag)
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if release is not None:
        names = [a.get("name", "") for a in release.get("assets", [])
                 if a.get("name", "").startswith(args.prefix)
                 and a.get("name", "").endswith(".tar.gz")]
    else:
        # No release (or API unavailable): probe the direct download URL pattern.
        names = [f"{args.prefix}{n}.tar.gz" for n in range(1, args.max_run + 1)]
    count = 0
    for name in names:
        status, raw = download_release_asset(repo, args.tag, name)
        if status == 404 and release is None:
            continue
        if status != 200:
            die(f"download {name} failed ({status}): {raw}")
        target = out / name[: -len(".tar.gz")]
        target.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
            tf.extractall(target)
        count += 1
    print(json.dumps({"release": args.tag, "assets": count, "out": str(out)}))


def upload(args):
    token, repo = env()
    release = get_release(token, repo, args.tag)
    if release is None:
        status, data = api(token, "POST", f"/repos/{repo}/releases", {
            "tag_name": args.tag,
            "name": "rh-witness chunk checkpoints",
            "body": "Source-built witness chunk deltas from rh-witness-chunk runs.",
            "draft": False,
            "prerelease": False,
        })
        if status != 201:
            die(f"create release {args.tag} failed ({status}): {data}")
        release = data
    name = args.name or (f"{PREFIX}{os.environ.get('GITHUB_RUN_NUMBER', '0')}.tar.gz")
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            status, data = api(token, "DELETE", f"/repos/{repo}/releases/assets/{asset['id']}")
            if status != 204:
                die(f"delete old asset {name} failed ({status}): {data}")
    delta = pathlib.Path(args.delta)
    if not delta.is_dir():
        if args.allow_missing:
            print(json.dumps({"release": args.tag, "skipped": f"delta directory missing: {delta}"}))
            return
        die(f"delta directory missing: {delta}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(delta, arcname=".")
    upload_url = release["upload_url"].split("{", 1)[0] + "?name=" + name
    status, data = api(token, "POST", upload_url, buf.getvalue(), "application/gzip")
    if status != 201:
        die(f"upload {name} failed ({status}): {data}")
    print(json.dumps({"release": args.tag, "asset": name, "size": buf.tell()}))


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("restore")
    r.add_argument("--tag", default="rh-chunks")
    r.add_argument("--prefix", default=PREFIX)
    r.add_argument("--max-run", type=int, default=60,
                   help="upper run number for direct-URL fallback when the release API has no entry")
    r.add_argument("--out", required=True)
    r.set_defaults(func=restore)
    u = sub.add_parser("upload")
    u.add_argument("--tag", default="rh-chunks")
    u.add_argument("--name")
    u.add_argument("--delta", required=True)
    u.add_argument("--allow-missing", action="store_true",
                   help="skip cleanly when the build produced no delta directory")
    u.set_defaults(func=upload)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
