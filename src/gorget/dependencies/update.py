"""`vendor-bump` transform step: bump a vendored dependency to a minimum version by
editing the ecosystem's lockfile/manifest -- before a later `vendor` step (also a
legal step type under `transform:`) re-vendors against the updated constraint.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import yaml
from semantic_version import NpmSpec, Version

from gorget.config.schema import ToolchainEntry, VendorBumpEntry
from gorget.dependencies import DependencyInventory, read_inventory
from gorget.dependencies.cargo_updates import bump_cargo_requirements, cargo_manifests
from gorget.dependencies.js_updates import (
    js_target,
    parent_updates,
    version_floor,
)
from gorget.exceptions import GorgetConfigError, GorgetTransientError
from gorget.package_manager import PackageManager, yarn_is_berry
from gorget.pnpm import install_pnpm_cli, resolve_pnpm_version
from gorget.util.subprocess_run import run


def _parse_constraint(version: str) -> tuple[str, str]:
    """Parse version into (mode, version).

    Returns ("minimum", "0.39.0") for plain versions,
    or ("prefix", "4.18") for tilde-prefixed versions.
    """
    if version.startswith("~"):
        return ("prefix", version[1:])
    return ("minimum", version)


class _PinStrategy(Protocol):
    source_files: tuple[str, ...]

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None: ...


class _SequentialPins:
    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        raise NotImplementedError

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None:
        for entry in entries:
            self.apply(module_dir, entry, toolchain)


class _GoPin:
    source_files: tuple[str, ...] = ("go.mod", "go.sum", "go.work", "go.work.sum")

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        self.apply_many(module_dir, [entry], toolchain)

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None:
        requirements = [
            f"-require={entry.dependency}@{_parse_constraint(entry.version)[1]}"
            for entry in entries
        ]
        result = PackageManager(module_dir, toolchain, runner=run, use_workspace=False).run(
            ["go", "mod", "edit", *requirements]
        )
        if result.returncode != 0:
            raise GorgetTransientError(
                f"go mod edit failed in {module_dir}: {result.stderr.strip()}"
            )

        result = PackageManager(module_dir, toolchain, runner=run, use_workspace=False).run(
            ["go", "mod", "tidy"]
        )
        if result.returncode != 0:
            raise GorgetTransientError(
                f"go mod tidy failed in {module_dir}: {result.stderr.strip()}"
            )


def _specifier(version: str) -> str:
    mode, ver = _parse_constraint(version)
    return f"~{ver}" if mode == "prefix" else f">={ver}"


def _set_nested(data: dict, path: Sequence[str], key: str, value: str) -> None:
    node = data
    for part in path:
        node = node.setdefault(part, {})
    node[key] = value


def _set_npm_override(overrides: dict, key: str, specifier: str) -> None:
    existing = overrides.get(key)
    if isinstance(existing, dict):
        existing["."] = specifier
    else:
        overrides[key] = specifier


_yarn_is_berry = yarn_is_berry


def _yarn_install_cmd(module_dir: Path) -> list[str]:
    # Berry updates the lockfile from `resolutions` without a full fetch;
    # v1 regenerates yarn.lock honoring `resolutions` on a plain install.
    if _yarn_is_berry(module_dir):
        return ["yarn", "install", "--mode", "update-lockfile"]
    return ["yarn", "install"]


@dataclass(frozen=True, kw_only=True)
class _YarnSelectorPin(VendorBumpEntry):
    selector: str
    resolution: str


def _yarn_branch_pins(
    pins: Sequence[VendorBumpEntry], inventory: DependencyInventory, module_dir: Path,
) -> list[VendorBumpEntry]:
    """Expand one name@range target into the current lockfile's descriptors."""
    manifest = json.loads((module_dir / "package.json").read_text())
    resolutions = manifest.get("resolutions", {})
    expanded: list[VendorBumpEntry] = []
    for entry in pins:
        name, branch = js_target(entry.dependency)
        if branch is None:
            expanded.append(entry)
            continue
        target = version_floor(entry.version)
        if not branch.match(target):
            raise GorgetConfigError(
                f"{entry.version} is outside {entry.dependency}'s version range"
            )
        descriptors: set[str] = set()
        for copy in inventory.find(name):
            if not branch.match(Version(copy.version)):
                continue
            descriptors.update(
                descriptor for descriptor in copy.location.split(", ")
                if "@patch:" not in descriptor
            )
            for selector, resolution in resolutions.items():
                protocol = "" if resolution.startswith(("patch:", "npm:")) else "npm:"
                if f"{name}@{protocol}{resolution}" in copy.location.split(", "):
                    descriptors.add(selector)
        for descriptor in sorted(descriptors):
            expanded.append(_YarnSelectorPin(
                dependency=name, version=entry.version, selector=descriptor,
                resolution=f"{_specifier(entry.version)} {entry.dependency.rpartition('@')[2]}",
            ))
    return expanded


class _JsPin(_SequentialPins):
    """yarn: force a dependency's version across the whole tree via `resolutions`.

    `resolutions` pins *every* copy of a package -- including nested transitive
    ones, the common CVE-remediation case a plain `dependencies` edit can't
    reach. When the dependency is also declared directly, its declared range is
    reconciled to the same specifier so the manifest doesn't contradict the
    resolution. yarn then regenerates the lockfile (with integrity) from the
    result. (npm and pnpm have their own handlers -- npm because its lockfile
    won't re-apply an override to an already-resolved transitive without a
    targeted re-resolve, pnpm because overrides moved to pnpm-workspace.yaml.)
    """

    source_files: tuple[str, ...] = ("package.json", "yarn.lock")

    def __init__(
        self,
        *,
        overrides_path: tuple[str, ...],
        install_cmd: Callable[[Path], list[str]],
    ) -> None:
        self._overrides_path = overrides_path
        self._install_cmd = install_cmd

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        self.apply_many(module_dir, [entry], toolchain)

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None:
        for entry in entries:
            self._edit(module_dir, entry)
        self._resolve(module_dir, toolchain)

    def _edit(self, module_dir: Path, entry: VendorBumpEntry) -> None:
        package_json = module_dir / "package.json"
        if not package_json.is_file():
            raise GorgetConfigError(f"vendor-bump: no package.json found in {module_dir}")

        specifier = entry.resolution if isinstance(entry, _YarnSelectorPin) else (
            _specifier(entry.version)
        )
        data = json.loads(package_json.read_text())
        # Remove specific Yarn selectors that can override a package-wide floor.
        selector = entry.selector if isinstance(entry, _YarnSelectorPin) else None
        if self._overrides_path == ("resolutions",) and selector is None:
            resolutions = data.setdefault("resolutions", {})
            for existing_selector in list(resolutions):
                if re.fullmatch(
                    rf"(?:.*/)?{re.escape(entry.dependency)}(?:@.*)?", existing_selector
                ):
                    del resolutions[existing_selector]
        # Reconcile the direct declaration if present (keeps the manifest honest).
        for key in ("dependencies", "devDependencies"):
            if selector is None and key in data and entry.dependency in data[key]:
                data[key][entry.dependency] = specifier
        # Force every copy (direct + transitive) via the override mechanism.
        _set_nested(data, self._overrides_path, selector or entry.dependency, specifier)
        package_json.write_text(json.dumps(data, indent=2) + "\n")

    def _resolve(self, module_dir: Path, toolchain: Sequence[ToolchainEntry]) -> None:
        cmd = self._install_cmd(module_dir)
        result = PackageManager(module_dir, toolchain, runner=run).run(cmd, lockfile_only=True)
        if result.returncode != 0:
            raise GorgetTransientError(
                f"{cmd[0]} install failed in {module_dir}: {result.stderr.strip()}"
            )


def _npm_basename(lock_key: str) -> str:
    return lock_key.rsplit("node_modules/", 1)[-1] if "node_modules/" in lock_key else lock_key


def _npm_workspace_override_parents(packages: dict, name: str, branch: NpmSpec) -> set[str]:
    parents = set()
    for location, package in packages.items():
        parent, separator, child = location.rpartition("/node_modules/")
        if not separator or child != name or package.get("link"):
            continue
        version = package.get("version")
        if isinstance(version, str) and branch.match(Version(version)):
            parent_name = (
                _npm_basename(parent) if parent.startswith("node_modules/") else
                packages.get(parent, {}).get("name", Path(parent).name)
            )
            parents.add(parent_name)
    return parents


def _npm_prune_dependents(
    lock: dict, dependency: str, branch: NpmSpec | None = None,
) -> int:
    """Remove the target package and its direct dependents from a package-lock.

    npm treats an existing lock as authoritative: it won't re-apply a new
    `overrides` entry to a transitive dependency that's already resolved. Pruning
    the target -- and every installed package that directly depends on it, so no
    stale pin to the old version survives -- forces npm to re-resolve exactly
    that gap on the next install (honoring the override), while leaving every
    unrelated pin untouched. Only `node_modules/` entries are pruned; project and
    workspace-member roots (no `node_modules/` in the key) are never removed.
    """
    packages = lock.get("packages", {})
    _DEP_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
    to_remove = []
    for key, meta in packages.items():
        if "node_modules/" not in key or meta.get("link"):
            continue  # Keep project roots, workspace members, and local links.
        if _npm_basename(key) == dependency:
            version = meta.get("version")
            if branch is None or (isinstance(version, str) and branch.match(Version(version))):
                to_remove.append(key)
            continue
        deps: dict = {}
        for field in _DEP_FIELDS:
            deps.update(meta.get(field, {}))
        if dependency in deps:
            to_remove.append(key)  # a direct dependent -> re-resolve it too
    for key in to_remove:
        del packages[key]
    return len(to_remove)


class _NpmPin(_SequentialPins):
    """npm: force a dependency (direct or nested transitive) across the tree.

    Writes an `overrides` entry (and reconciles a direct declaration when
    present), then prunes the target + its direct dependents from
    package-lock.json and runs a full `npm install` so npm re-resolves just that
    gap under the override. A plain `npm install --package-lock-only` (or a full
    install without pruning) leaves an already-locked transitive untouched, and
    deleting the whole lock re-resolves *everything*; this keeps the change
    surgical. node_modules is removed afterward -- the later `vendor` step
    rebuilds the offline cache.
    """

    source_files: tuple[str, ...] = ("package.json", "package-lock.json")

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        self.apply_many(module_dir, [entry], toolchain)

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None:
        for entry in entries:
            self._edit(module_dir, entry)
        self._resolve(module_dir, toolchain)

    def _edit(self, module_dir: Path, entry: VendorBumpEntry) -> None:
        package_json = module_dir / "package.json"
        if not package_json.is_file():
            raise GorgetConfigError(f"vendor-bump: no package.json found in {module_dir}")

        name, branch = js_target(entry.dependency)
        specifier = _specifier(entry.version)
        if branch is not None:
            if not branch.match(version_floor(entry.version)):
                raise GorgetConfigError(
                    f"{entry.version} is outside {entry.dependency}'s version range"
                )
            specifier += f" {entry.dependency.rpartition('@')[2]}"
        data = json.loads(package_json.read_text())
        lockfile = module_dir / "package-lock.json"
        lock = json.loads(lockfile.read_text()) if lockfile.is_file() else {}
        packages = lock.get("packages", {})
        direct = packages.get(f"node_modules/{name}", {})
        direct_version = direct.get("version")
        reconcile_direct = branch is None or bool(
            direct_version and branch.match(Version(direct_version))
        )
        for key in ("dependencies", "devDependencies"):
            if reconcile_direct and key in data and name in data[key]:
                data[key][name] = specifier
        overrides = data.setdefault("overrides", {})
        if branch is not None and direct.get("link"):
            # npm applies root overrides to workspace links regardless of the range.
            for parent in sorted(_npm_workspace_override_parents(packages, name, branch)):
                parent_override = overrides.setdefault(parent, {})
                if isinstance(parent_override, str):
                    parent_override = overrides[parent] = {".": parent_override}
                _set_npm_override(parent_override, entry.dependency, specifier)
        else:
            _set_npm_override(overrides, entry.dependency, specifier)
        package_json.write_text(json.dumps(data, indent=2) + "\n")

        if lockfile.is_file():
            _npm_prune_dependents(lock, name, branch)
            lockfile.write_text(json.dumps(lock, indent=2) + "\n")

    def _resolve(self, module_dir: Path, toolchain: Sequence[ToolchainEntry]) -> None:
        # A full install (not --package-lock-only) is required: only a real
        # resolve re-adds the pruned entries and applies the override.
        cmd = ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund"]
        result = PackageManager(module_dir, toolchain, runner=run).run(cmd)
        if result.returncode != 0:
            raise GorgetTransientError(
                f"npm install failed in {module_dir}: {result.stderr.strip()}"
            )
        node_modules = module_dir / "node_modules"
        if node_modules.exists():
            shutil.rmtree(node_modules)


class _PnpmPin(_SequentialPins):
    """pnpm: force a dependency across the tree.

    Unlike npm/yarn, pnpm v10+ no longer reads settings from package.json's
    `pnpm` field -- `overrides` now live in `pnpm-workspace.yaml`. Write them
    there (creating the file if needed), and still reconcile a direct
    declaration in package.json when present. pnpm then regenerates the lockfile.
    """

    source_files: tuple[str, ...] = ("package.json", "pnpm-workspace.yaml", "pnpm-lock.yaml")

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        self.apply_many(module_dir, [entry], toolchain)

    def apply_many(
        self,
        module_dir: Path,
        entries: Sequence[VendorBumpEntry],
        toolchain: Sequence[ToolchainEntry],
    ) -> None:
        for entry in entries:
            self._edit(module_dir, entry)
        self._resolve(module_dir, toolchain)

    def _edit(self, module_dir: Path, entry: VendorBumpEntry) -> None:
        package_json = module_dir / "package.json"
        if not package_json.is_file():
            raise GorgetConfigError(f"vendor-bump: no package.json found in {module_dir}")

        name, branch = js_target(entry.dependency)
        specifier = _specifier(entry.version)
        if branch is not None:
            if not branch.match(version_floor(entry.version)):
                raise GorgetConfigError(
                    f"{entry.version} is outside {entry.dependency}'s version range"
                )
            specifier += f" {entry.dependency.rpartition('@')[2]}"
        data = json.loads(package_json.read_text())
        reconciled = False
        for key in ("dependencies", "devDependencies"):
            if branch is None and key in data and name in data[key]:
                data[key][name] = specifier
                reconciled = True
        if reconciled:
            package_json.write_text(json.dumps(data, indent=2) + "\n")

        # Overrides go in pnpm-workspace.yaml (pnpm v10+); package.json's `pnpm`
        # field is ignored by modern pnpm.
        workspace = module_dir / "pnpm-workspace.yaml"
        ws_data = yaml.safe_load(workspace.read_text()) if workspace.is_file() else None
        ws_data = ws_data or {}
        ws_data.setdefault("overrides", {})[entry.dependency] = specifier
        workspace.write_text(yaml.dump(ws_data, default_flow_style=False, sort_keys=False))

    def _resolve(self, module_dir: Path, toolchain: Sequence[ToolchainEntry]) -> None:
        manifest_path = module_dir / "package.json"
        manifest = json.loads(manifest_path.read_text())
        with tempfile.TemporaryDirectory(prefix="gorget-pnpm-bump-") as temporary:
            command = ["pnpm"]
            if (manifest.get("packageManager")
                    or manifest.get("devEngines", {}).get("packageManager")):
                version = resolve_pnpm_version(
                    manifest, manifest_path, module_dir, toolchain, runner=run,
                )
                command = install_pnpm_cli(
                    Path(temporary) / ".pnpm", module_dir, version, toolchain, runner=run,
                )
            result = PackageManager(module_dir, toolchain, runner=run).run(
                [*command, "install", "--lockfile-only", "--ignore-scripts"]
            )
            if result.returncode != 0:
                raise GorgetTransientError(
                    f"pnpm install --lockfile-only failed in {module_dir}: {result.stderr.strip()}"
                )


class _CargoPin(_SequentialPins):
    source_files: tuple[str, ...] = ("Cargo.toml", "Cargo.lock")

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        if bump_cargo_requirements(module_dir, entry.dependency, _specifier(entry.version)):
            # Direct dependency: bump its declared requirement, then let Cargo
            # re-resolve it in the lockfile.
            cmd = ["cargo", "update", "-p", entry.dependency]
        else:
            # Transitive dependency: Cargo has no override mechanism, so pin the
            # exact version of the offending crate directly in Cargo.lock. The
            # version is treated as exact here (prefix/minimum semantics don't
            # apply to `--precise`).
            _mode, ver = _parse_constraint(entry.version)
            cmd = ["cargo", "update", "-p", entry.dependency, "--precise", ver]
        result = PackageManager(module_dir, toolchain, runner=run).run(cmd)
        if result.returncode != 0:
            raise GorgetTransientError(
                f"cargo update failed in {module_dir}: {result.stderr.strip()}"
            )


class _MavenPin(_SequentialPins):
    source_files: tuple[str, ...] = ("pom.xml",)

    def apply(
        self, module_dir: Path, entry: VendorBumpEntry, toolchain: Sequence[ToolchainEntry]
    ) -> None:
        if not (module_dir / "pom.xml").is_file():
            raise GorgetConfigError(f"vendor-bump: no pom.xml found in {module_dir}")
        if entry.dependency.count(":") != 1:
            raise GorgetConfigError(
                "vendor-bump: Maven dependencies must use groupId:artifactId coordinates"
            )

        group_id, artifact_id = entry.dependency.split(":")
        _mode, version = _parse_constraint(entry.version)
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        tree = ET.parse(module_dir / "pom.xml", parser=parser)
        root = tree.getroot()
        namespace = root.tag.removesuffix("project").strip("{}")
        prefix = f"{{{namespace}}}" if namespace else ""
        if namespace:
            ET.register_namespace("", namespace)

        def child_text(node: ET.Element, name: str) -> str | None:
            child = node.find(f"{prefix}{name}")
            return child.text.strip() if child is not None and child.text else None

        direct = root.findall(f"{prefix}dependencies/{prefix}dependency")
        managed = root.findall(
            f"{prefix}dependencyManagement/{prefix}dependencies/{prefix}dependency"
        )
        matching = [
            dep for dep in [*direct, *managed]
            if child_text(dep, "groupId") == group_id
            and child_text(dep, "artifactId") == artifact_id
        ]

        if not matching:
            dependency_management = root.find(f"{prefix}dependencyManagement")
            if dependency_management is None:
                dependency_management = ET.Element(f"{prefix}dependencyManagement")
                later_sections = {
                    "dependencies",
                    "repositories",
                    "pluginRepositories",
                    "build",
                    "reports",
                    "reporting",
                    "profiles",
                }
                insertion_index = next(
                    (
                        index
                        for index, child in enumerate(root)
                        if child.tag.rsplit("}", 1)[-1] in later_sections
                    ),
                    len(root),
                )
                root.insert(insertion_index, dependency_management)
            dependencies = dependency_management.find(f"{prefix}dependencies")
            if dependencies is None:
                dependencies = ET.SubElement(dependency_management, f"{prefix}dependencies")
            dependency = ET.SubElement(dependencies, f"{prefix}dependency")
            ET.SubElement(dependency, f"{prefix}groupId").text = group_id
            ET.SubElement(dependency, f"{prefix}artifactId").text = artifact_id
            ET.SubElement(dependency, f"{prefix}version").text = version
            ET.indent(tree, space="  ")
            tree.write(module_dir / "pom.xml", encoding="unicode", xml_declaration=True)
            return

        properties = {
            match[1] for dep in matching
            if (match := re.fullmatch(r"\$\{([^}]+)\}", child_text(dep, "version") or ""))
            and root.find(f"{prefix}properties/{prefix}{match[1]}") is not None
        }
        if properties:
            for name in sorted(properties):
                result = PackageManager(module_dir, toolchain, runner=run).run([
                    "mvn", "-N", "versions:set-property", f"-Dproperty={name}",
                    f"-DnewVersion={version}", "-DgenerateBackupPoms=false",
                ])
                if result.returncode != 0:
                    raise GorgetTransientError(
                        f"mvn versions:set-property failed in {module_dir}: {result.stderr.strip()}"
                    )
            if all(child_text(dep, "version") in {f"${{{p}}}" for p in properties}
                   for dep in matching):
                return

        cmd = [
            "mvn",
            "versions:use-dep-version",
            f"-Dincludes={entry.dependency}",
            f"-DdepVersion={version}",
            "-DforceVersion=true",
            "-DgenerateBackupPoms=false",
        ]
        result = PackageManager(module_dir, toolchain, runner=run).run(cmd)
        if result.returncode != 0:
            raise GorgetTransientError(
                f"mvn versions:use-dep-version failed in {module_dir}: {result.stderr.strip()}"
            )


_STRATEGIES: dict[str, _PinStrategy] = {
    "go": _GoPin(),
    "npm": _NpmPin(),
    "pnpm": _PnpmPin(),
    "yarn": _JsPin(overrides_path=("resolutions",), install_cmd=_yarn_install_cmd),
    "cargo": _CargoPin(),
    "maven": _MavenPin(),
}


def update_dependencies(
    ecosystem: str,
    module_dir: Path,
    pins: Sequence[VendorBumpEntry],
    toolchain: Sequence[ToolchainEntry] = (),
) -> None:
    """Apply a complete pin set and validate every resolved copy afterward."""
    strategy = _STRATEGIES[ecosystem]
    names = [
        js_target(entry.dependency)[0] if ecosystem in ("yarn", "npm", "pnpm")
        else entry.dependency for entry in pins
    ]
    inventory = read_inventory(
        ecosystem,
        module_dir,
        names,
        toolchain=toolchain,
        runner=run,
        use_workspace=False,
        use_vendor=False,
    )
    requested = pins
    automatic: list[VendorBumpEntry] = []
    if ecosystem == "yarn":
        if any(js_target(entry.dependency)[1] is not None for entry in pins) and not (
            _yarn_is_berry(module_dir)
        ):
            raise GorgetConfigError("Range-qualified Yarn targets require Yarn Berry")
        def metadata(name: str, constraint: str) -> dict:
            result = PackageManager(module_dir, toolchain, runner=run).run([
                "yarn", "npm", "info", f"{name}@{constraint}",
                "--fields", "version,dependencies,optionalDependencies", "--json",
            ])
            if result.returncode != 0:
                raise GorgetTransientError(f"Yarn metadata lookup failed: {result.stderr.strip()}")
            records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            candidates = [record for record in records if "version" in record]
            if len(candidates) != 1:
                raise GorgetTransientError(f"Expected one Yarn metadata record for {name}")
            return candidates[0]

        if _yarn_is_berry(module_dir):
            automatic = parent_updates(requested, inventory, metadata)
        for entry in automatic:
            logging.getLogger("gorget.pipeline").info("vendor-bump: co-update %s", entry)
        pins = _yarn_branch_pins([*pins, *automatic], inventory, module_dir)
    def needs_update(entry: VendorBumpEntry) -> bool:
        if isinstance(entry, _YarnSelectorPin):
            return True
        name, branch = js_target(entry.dependency) if ecosystem in ("yarn", "npm", "pnpm") else (
            entry.dependency, None
        )
        copies = inventory.find(name)
        if branch is not None:
            if not branch.match(version_floor(entry.version)):
                raise GorgetConfigError(f"{entry.version} is outside {entry.dependency}'s range")
            copies = tuple(copy for copy in copies if branch.match(Version(copy.version)))
            if not copies:
                return False
        return not copies or bool(DependencyInventory(
            inventory.ecosystem, inventory.workspace, copies,
        ).violations(name, entry.version))

    pending = [entry for entry in pins if needs_update(entry)]
    if not pending:
        return
    strategy.apply_many(module_dir, pending, toolchain)
    resolved = read_inventory(
        ecosystem, module_dir, names, toolchain=toolchain, runner=run, use_workspace=False,
        use_vendor=False,
    )
    for entry in [*requested, *automatic]:
        name, branch = js_target(entry.dependency) if ecosystem in ("yarn", "npm", "pnpm") else (
            entry.dependency, None
        )
        copies = resolved.find(name)
        if branch is not None:
            copies = tuple(copy for copy in copies if branch.match(Version(copy.version)))
            # A removed dependency branch is not reintroduced by a carried pin.
            if not copies:
                continue
        if not copies:
            raise GorgetConfigError(
                f"vendor-bump: {name} is not present in the dependency tree "
                f"at {module_dir} after the bump -- nothing to pin "
                "(check the dependency name)"
            )
        scoped = DependencyInventory(resolved.ecosystem, resolved.workspace, copies)
        failures = scoped.violations(name, entry.version)
        if failures:
            locations = ", ".join(f"{copy.location}={copy.version}" for copy in failures)
            raise GorgetTransientError(
                f"vendor-bump: {entry.dependency} does not satisfy {entry.version} "
                f"after the bump: {locations}"
            )


def update_source_files(ecosystem: str, module_dir: Path | None = None) -> tuple[str, ...]:
    if ecosystem == "cargo" and module_dir is not None:
        return ("Cargo.lock", *(str(path.relative_to(module_dir.resolve()))
                                for path in cargo_manifests(module_dir)))
    return _STRATEGIES[ecosystem].source_files
