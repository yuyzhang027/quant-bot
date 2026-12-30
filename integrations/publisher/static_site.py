from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from quant_bot.reporting.public_metrics import assert_sanitized_payload


class StaticMetricsPublisher:
    """Private, undelayed compatibility export. Public delivery lives in delayed.py."""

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
        if push_git:
            raise ValueError("Direct Git publication disabled. Use integrations.publisher.delayed.")
        return self.write_snapshot(payload)
