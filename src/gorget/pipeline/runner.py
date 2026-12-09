"""Orchestrates fetch -> transform -> verify -> policy -> post -> emit.

`--dry-run` runs only `FetchStage` and `TransformStage`; `verify`, `policy`,
`post`, and `emit` are skipped, so nothing writes to `--package-dir` or
`--output-dir`. Each fetch-step handler already knows how to resolve/validate
without touching the network or filesystem under dry-run (see
`fetch/base.py`'s `build_artifact`).
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from gorget import toolchain
from gorget.config.schema import PipelineSpec
from gorget.context import RunContext
from gorget.exceptions import GorgetError
from gorget.pipeline.result import PipelineReport, StageResult
from gorget.pipeline.stages.base import Stage
from gorget.pipeline.stages.emit import EmitStage
from gorget.pipeline.stages.fetch import FetchStage
from gorget.pipeline.stages.policy import PolicyStage
from gorget.pipeline.stages.post import PostStage
from gorget.pipeline.stages.transform import TransformStage
from gorget.pipeline.stages.verify import VerifyStage
from gorget.pipeline.state import StageState
from gorget.specfile import SpecFile

STAGE_ORDER: list[type[Stage]] = [
    FetchStage,
    TransformStage,
    VerifyStage,
    PolicyStage,
    PostStage,
    EmitStage,
]

logger = logging.getLogger("gorget.pipeline")


class PipelineRunner:
    def __init__(self, ctx: RunContext, spec: PipelineSpec):
        self.ctx = ctx
        self.spec = spec

    def run(self) -> PipelineReport:
        report = PipelineReport(
            package=self.ctx.vars.package,
            version=self.ctx.vars.version,
            old_version=self.ctx.vars.old_version,
            dry_run=self.ctx.dry_run,
        )

        # Wrapped so a failure anywhere here (toolchain check or any stage)
        # still leaves report.json writable -- cli.main() reads exc.partial_report
        # off whatever gets raised, so report.json isn't silently lost on failure.
        current_stage_name = "toolchain"
        try:
            with toolchain.activate(self.spec.toolchain.entries):
                # Checked once, up front -- including under --dry-run. Activation
                # is also pipeline-wide so child scripts inherit the selected PATH.
                toolchain.verify_installed(self.spec.toolchain.entries)

                with tempfile.TemporaryDirectory(prefix="gorget-") as tmp_dir:
                    state = self._build_initial_state(Path(tmp_dir), report)

                    for stage_cls in STAGE_ORDER:
                        current_stage_name = getattr(stage_cls, "name", str(stage_cls))
                        logger.debug("stage %s: starting", current_stage_name)
                        result = stage_cls().run(self.ctx, self.spec, state)
                        logger.debug("stage %s: %s", result.name, result.status)
                        report.stages.append(result)
        except GorgetError as exc:
            report.stages.append(
                StageResult(
                    name=current_stage_name,
                    status="failed",
                    reason=str(exc),
                    details=getattr(exc, "details", None),
                )
            )
            exc.partial_report = report
            raise

        return report

    def _build_initial_state(self, work_dir: Path, report: PipelineReport) -> StageState:
        # spec-update mutates a writable copy under the scratch work dir,
        # never the real package directory in place -- PostStage is the one
        # stage that writes to --package-dir for real, deliberately, after
        # everything else has run.
        work_spec_path = work_dir / self.ctx.spec_path.name
        work_spec_path.write_text(self.ctx.spec_path.read_text())
        spec = SpecFile(work_spec_path, sourcedir=self.ctx.package_dir)
        return StageState(work_dir=work_dir, spec=spec, report=report)
