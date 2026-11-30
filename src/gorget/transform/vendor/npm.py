"""Generate npm vendor trees."""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from pathlib import Path

from gorget.config.schema import _DEFAULT_NPM_PLATFORMS, ToolchainEntry, VendorPlatform
from gorget.exceptions import GorgetTransientError
from gorget.package_manager import PackageManager
from gorget.util.subprocess_run import run


class NpmVendor:
    def source_files(self, *, sync_go_modules: bool = False) -> tuple[str, ...]:
        return ()

    def vendor(
        self,
        module_dir: Path,
        toolchain: Sequence[ToolchainEntry] = (),
        package_dir: Path | None = None,
        use_workspace: bool = True,
        platforms: Sequence[VendorPlatform] = (),
        task: str = "build",
    ) -> Path:
        resolved = platforms or _DEFAULT_NPM_PLATFORMS
        cache_dir = module_dir / ".npm-cache"
        cache_dir.mkdir(exist_ok=True)
        # Use the same lockfile-driven install as an offline npm ci consumer.
        has_lockfile = any(
            (module_dir / name).is_file() for name in ("package-lock.json", "npm-shrinkwrap.json")
        )
        install_command = "ci" if has_lockfile else "install"
        for platform in resolved:
            cmd = [
                "npm", install_command,
                "--ignore-scripts", "--no-audit", "--no-fund",
                "--cache", str(cache_dir),
                "--cpu", platform.cpu,
                "--os", platform.os,
                "--libc", platform.libc,
            ]
            result = PackageManager(module_dir, toolchain, runner=run).run(cmd)
            if result.returncode != 0:
                raise GorgetTransientError(
                    f"npm {install_command} failed for "
                    f"{platform.cpu}/{platform.os}/{platform.libc} "
                    f"in {module_dir}: {result.stderr.strip()}"
                )
            # Clean node_modules between platform iterations
            node_modules = module_dir / "node_modules"
            if node_modules.exists():
                shutil.rmtree(node_modules)
        return cache_dir

    def archive_root_files(self, module_dir: Path) -> list[Path]:
        return []
