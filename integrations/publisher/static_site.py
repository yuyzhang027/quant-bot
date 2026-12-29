from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from quant_bot.reporting.public_metrics import assert_sanitized_payload


class StaticMetricsPublisher:
    """
    Push-only publisher for sanitized dashboard metrics.

    Writes strictly allowlisted JSON to a target file (such as a standalone
    static site repo for GitHub Pages / Cloudflare Pages) without exposing
    the trading host, credentials, or internal state files.
    """

    def __init__(
        self,
        output_path: Path,
        *,
        git_repo_dir: Path | None = None,
        git_branch: str = "main",
    ) -> None:
        self.output_path = Path(output_path)
        self.git_repo_dir = Path(git_repo_dir) if git_repo_dir else None
        self.git_branch = git_branch

    def write_snapshot(self, payload: dict[str, Any]) -> Path:
        assert_sanitized_payload(payload)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.output_path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.output_path)
        return self.output_path

    def publish(self, payload: dict[str, Any], *, push_git: bool = False) -> Path:
        written = self.write_snapshot(payload)
        if not push_git or self.git_repo_dir is None:
            return written

        repo = self.git_repo_dir.resolve()
        rel = written.resolve().relative_to(repo)
        subprocess.run(["git", "-C", str(repo), "add", str(rel)], check=True, timeout=20)
        diff = subprocess.run(
            ["git", "-C", str(repo), "diff", "--cached", "--quiet"],
            timeout=20,
        )
        if diff.returncode != 0:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "commit",
                    "-m",
                    "chore(metrics): update sanitized live snapshot",
                ],
                check=True,
                timeout=20,
            )
            subprocess.run(
                ["git", "-C", str(repo), "push", "origin", self.git_branch],
                check=True,
                timeout=30,
            )
        return written
