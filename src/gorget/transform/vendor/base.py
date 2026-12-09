"""Shared interfaces for dependency vendor archive generation."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from gorget.config.schema import ToolchainEntry, VendorPlatform, VendorStep
from gorget.config.substitution import SubstitutionVars
from gorget.pipeline.artifact import Artifact
from gorget.pipeline.source import SourceChange
from gorget.policy.base import VendoredModule


@dataclass(frozen=True, kw_only=True)
class VendorResult:
    artifacts: tuple[Artifact, ...]
    modules: tuple[VendoredModule, ...]
    source_changes: tuple[SourceChange, ...] = ()


def resolve_vendored_modules(
    step: VendorStep,
    source_dir: Path,
    toolchain: Sequence[ToolchainEntry] = (),
    *,
    source_root: Path | None = None,
) -> tuple[VendoredModule, ...]:
    """Resolve one vendor step's modules against the workspace it used."""
    return tuple(
        VendoredModule(
            ecosystem=step.ecosystem,
            path=source_dir / module.path,
            relative_path=module.path,
            source_root=source_root,
            use_workspace=module.use_workspace,
            toolchain=tuple(toolchain),
        )
        for module in step.modules
    )


class VendorRunContext(Protocol):
    work_dir: Path
    vars: SubstitutionVars
    dry_run: bool

    @property
    def source_dir(self) -> Path | None: ...

    toolchain: list[ToolchainEntry]
    package_dir: Path


class VendorEcosystem(Protocol):
    def source_files(self, *, sync_go_modules: bool = False) -> tuple[str, ...]:
        """Declare metadata that vendoring must publish into the source archive."""
        ...

    def vendor(
        self,
        module_dir: Path,
        toolchain: Sequence[ToolchainEntry] = (),
        package_dir: Path | None = None,
        use_workspace: bool = True,
        platforms: Sequence[VendorPlatform] = (),
        task: str = "build",
    ) -> Path:
        """Run the ecosystem's vendor command against `module_dir` and return the
        path to the produced vendor directory.

        `package_dir` is the RPM package directory (containing the spec,
        go-vendor-tools.toml, etc.) -- distinct from `module_dir`, the freshly
        acquired upstream checkout being vendored. Only the `go` ecosystem
        currently uses it (to read go-vendor-tools.toml); other ecosystems
        accept and ignore it.

        `use_workspace` is also go-specific: when `module_dir` has its own
        go.work, `False` forces GOWORK=off (isolated single-module vendor)
        instead of `go work vendor` (combined workspace vendor) -- e.g.
        prometheus deliberately excludes workspace members like
        compliance/internal/tools from its vendor archive.

        `task` is Gradle-specific and selects the Gradle task to run. Other
        ecosystems accept and ignore it.
        """
        ...

    def archive_root_files(self, module_dir: Path) -> list[Path]:
        """Return files that must sit alongside `vendor/` at a *bare*
        single-module archive's top level (see combine.py's `bare_vendor`) --
        empty for ecosystems with no such requirement.

        Cargo includes vendor-config.toml with the registry and Git source
        replacements that offline builds need. Go includes its module files:
        go-vendor-tools' own
        `go_vendor_archive` always packs go.mod/go.sum (or go.work/go.work.sum
        for a workspace) alongside vendor/, and `go_vendor_license
        --use-archive` depends on that layout, not just on convention -- see
        `GoVendor.archive_root_files`.
        """
        ...
