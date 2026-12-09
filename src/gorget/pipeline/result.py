"""Dataclasses backing `report.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gorget.constants import REPORT_FILENAME
from gorget.pipeline.artifact import Artifact, artifact_report_dict


@dataclass(frozen=True, kw_only=True)
class StageResult:
    name: str
    status: str  # "success" | "skipped" | "failed"
    reason: str | None = None
    # Per-check results from Verify and Policy -- None for stages that only
    # report at the whole-stage granularity. A failing stage keeps them so
    # report.json still shows what failed.
    details: list[dict] | None = None

    def to_dict(self) -> dict:
        result: dict[str, Any] = {
            "name": self.name,
            "status": self.status,
            "reason": self.reason,
        }
        if self.details is not None:
            result["details"] = self.details
        return result


@dataclass(kw_only=True)
class PipelineReport:
    package: str
    version: str
    old_version: str | None
    dry_run: bool
    stages: list[StageResult] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "package": self.package,
            "version": self.version,
            "old_version": self.old_version,
            "dry_run": self.dry_run,
            "stages": [stage.to_dict() for stage in self.stages],
            "artifacts": [artifact_report_dict(artifact) for artifact in self.artifacts],
        }


def write_report_json(output_dir: Path, report_dict: dict) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / REPORT_FILENAME).write_text(json.dumps(report_dict, indent=2) + "\n")
