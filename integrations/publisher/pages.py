"""Read-only companion for existing runners. No exchange or dotenv imports."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from quant_bot.reporting.public_metrics import _iso_utc

from .delayed import ROOT, TAGS, collect
from .scorecard import scorecard

ASSETS = (
    "index.html",
    "assets/app.js",
    "assets/styles.css",
    "data/metrics.sample.json",
)


def build_site(directory, feed):
    for name in ASSETS:
        dest = directory / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(ROOT / "dashboard" / name, dest)
    (directory / ".nojekyll").touch()
    (directory / "data/feed.json").write_text(json.dumps(feed, allow_nan=False))
    (directory / "scorecard.svg").write_text(scorecard(feed))


def push_site(directory, remote):
    """Use an ephemeral repository with an empty index. Never stage the source checkout."""

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=directory,
            text=True,
            check=True,
            timeout=60,
            stdout=subprocess.PIPE,
        ).stdout.strip()

    branch = "refs/heads/gh-pages"
    git("init", "-q", "-b", "gh-pages")
    git("remote", "add", "origin", remote)
    if git("ls-remote", "--heads", "origin", branch):
        git("fetch", "--quiet", "--depth=1", "origin", branch)
        git("reset", "--mixed", "FETCH_HEAD")
        previous = json.loads(git("show", "HEAD:data/feed.json"))
        current = json.loads((directory / "data/feed.json").read_text())
        if (
            previous["mode"] != current["mode"]
            or previous["snapshot"]["ts"] > current["snapshot"]["ts"]
        ):
            raise ValueError("Refusing to switch modes or roll the public feed back")
        if set(git("ls-files").splitlines()) - {
            *ASSETS,
            ".nojekyll",
            "scorecard.svg",
            "data/feed.json",
        }:
            raise ValueError("Refusing to publish over an unrelated gh-pages branch")
    git("add", "-f", "--", *ASSETS, ".nojekyll", "scorecard.svg", "data/feed.json")
    if git("diff", "--cached", "--name-only"):
        git(
            "-c",
            "user.name=100U Journal",
            "-c",
            "user.email=100u@users.noreply.github.com",
            "commit",
            "-q",
            "-m",
            "Refresh delayed 100U report",
        )
        git("push", "origin", f"HEAD:{branch}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--tag", choices=TAGS, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--preview", type=Path)
    target.add_argument(
        "--push-to", help="Dedicated gh-pages branch on this Git remote URL"
    )
    args = parser.parse_args()
    feed = collect(args.state, args.cache, args.tag, int(time.time() * 1000))
    if feed is None:
        print("Waiting for the first snapshot to age one hour.")
        return
    if args.preview:
        preview = args.preview.resolve()
        if any(
            p.resolve().is_relative_to(preview) for p in (args.state, args.cache, ROOT)
        ):
            parser.error("Preview must not contain the cache, trading state or source")
        build_site(preview, feed)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            build_site(Path(tmp), feed)
            push_site(Path(tmp), args.push_to)
    print("Published snapshot", _iso_utc(feed["snapshot"]["ts"]))


if __name__ == "__main__":
    main()
