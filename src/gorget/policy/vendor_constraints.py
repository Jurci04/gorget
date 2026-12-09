"""Validate every resolved dependency copy against its required version."""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from semantic_version import Version

from gorget.config.schema import VendorConstraintEntry
from gorget.dependencies import read_inventory
from gorget.dependencies.js_updates import js_target, version_floor
from gorget.exceptions import GorgetConfigError
from gorget.policy.base import CheckResult, VendoredModule
from gorget.util.subprocess_run import run
from gorget.util.version import satisfies_constraint


def _resolve_version(ecosystem: str, module_dir: Path, package: str) -> str | None:
    copies = read_inventory(ecosystem, module_dir, [package], runner=run).find(package)
    return min(
        (copy.version for copy in copies),
        key=lambda version: tuple(int(p) for p in re.findall(r"\d+", version)[:3]),
        default=None,
    )


def _resolve_go_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("go", module_dir, package)


def _resolve_npm_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("npm", module_dir, package)


def _resolve_pnpm_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("pnpm", module_dir, package)


def _resolve_yarn_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("yarn", module_dir, package)


def _resolve_cargo_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("cargo", module_dir, package)


def _resolve_maven_version(module_dir: Path, package: str) -> str | None:
    return _resolve_version("maven", module_dir, package)


def check_vendor_constraints(
    entries: list[VendorConstraintEntry],
    modules: list[VendoredModule],
    bumped_modules: Sequence[VendoredModule] = (),
) -> list[CheckResult]:
    """Check floors on vendored trees, or on the tree a bump produced.

    Checking the recorded bump tree keeps a later source switch from satisfying
    the floor with different content.
    """
    results = []
    for entry in entries:
        name, branch = (
            js_target(entry.package) if entry.ecosystem in ("npm", "pnpm", "yarn")
            else (entry.package, None)
        )
        if branch is not None and not branch.match(version_floor(entry.version)):
            raise GorgetConfigError(f"{entry.version} is outside {entry.package}'s range")

        module_path = Path(entry.module) if entry.module is not None else None
        vendored_paths = {
            (module.source_root, Path(module.relative_path))
            for module in modules
            if module.ecosystem == entry.ecosystem
        }
        matching = [
            module for module in modules
            if module.ecosystem == entry.ecosystem
            and (module_path is None or Path(module.relative_path) == module_path)
        ]
        matching.extend(
            module for module in bumped_modules
            if module.ecosystem == entry.ecosystem
            and (module_path is None or Path(module.relative_path) == module_path)
            and (module.source_root, Path(module.relative_path)) not in vendored_paths
        )
        if not matching:
            scope = f" for module {entry.module!r}" if entry.module is not None else ""
            raise GorgetConfigError(
                f"policy vendor-constraints references ecosystem {entry.ecosystem!r} for "
                f"package {entry.package!r}, but no {entry.ecosystem!r} vendor step or "
                f"vendor-bump{scope} was found in fetch:/transform:"
            )

        for module in matching:
            inventory = read_inventory(
                entry.ecosystem,
                module.path,
                [name],
                runner=run,
                toolchain=module.toolchain,
                use_workspace=module.use_workspace,
                use_vendor=module.use_vendor,
            )
            copies = inventory.find(name)
            if branch is not None:
                copies = tuple(copy for copy in copies if branch.match(Version(copy.version)))
            failures = [
                copy for copy in copies if not satisfies_constraint(copy.version, entry.version)
            ]
            scope = f"module {entry.module!r}" if entry.module is not None else (
                f"module {module.relative_path!r}"
            )
            # A removed dependency branch no longer needs its floor.
            if not copies and branch is None:
                results.append(
                    CheckResult(
                        type="vendor-constraints",
                        target=entry.package,
                        status="failed",
                        reason=(
                            f"{entry.package} not found in vendored {entry.ecosystem} "
                            f"module at {module.path}"
                        ),
                    )
                )
            elif not copies:
                results.append(
                    CheckResult(
                        type="vendor-constraints",
                        target=entry.package,
                        status="passed",
                        reason=f"no copy at {scope} matches {entry.package}; nothing to check",
                    )
                )
            elif not failures:
                results.append(
                    CheckResult(
                        type="vendor-constraints",
                        target=entry.package,
                        status="passed",
                        reason=f"{scope} resolves " + ", ".join(
                            f"{copy.name}@{copy.version}"
                            + ("" if copy.location == str(module.path) else f" at {copy.location}")
                            for copy in copies
                        ),
                    )
                )
            else:
                results.append(
                    CheckResult(
                        type="vendor-constraints",
                        target=entry.package,
                        status="failed",
                        reason=(
                            f"{entry.package} is {failures[0].version}, need >= {entry.version} "
                            f"({entry.reason}); offending copies: "
                            + ", ".join(f"{copy.location}={copy.version}" for copy in failures)
                        ),
                    )
                )
    return results
