"""Cold lockfile verification for pnpm file-index caches."""

from __future__ import annotations

import base64
import json
import re
import subprocess
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from semantic_version import validate

from gorget.config.schema import ToolchainEntry
from gorget.dependencies.lockfiles import read_pnpm_lockfile
from gorget.exceptions import GorgetConfigError, GorgetTransientError
from gorget.package_manager import PackageManager

if TYPE_CHECKING:
    from gorget.transform.vendor.pnpm import PnpmVendor


_MISSING = re.compile(
    r"ERR_PNPM_NO_OFFLINE_META: Failed to resolve "
    r"((?:@[\w~.-]+/)?[\w~-][\w~.-]*) in package mirror ([^\r\n]+)",
    re.ASCII,
)


def _canonicalize(path: Path) -> None:
    raw = path.read_bytes()
    if not raw.startswith(b"pnpm-meta-v1 "):
        return  # pnpm also reads two-record (headers + packument) mirrors here.
    try:
        lead, body = raw.split(b"\n", 1)
        _, header_len, index_len = lead.split()
        start, size = int(header_len), int(index_len)
        if start < 0 or size < 0 or start + size > len(body):
            raise ValueError("invalid record length")
        index = json.loads(body[start : start + size])
        for field in ("distTags", "time"):
            if field in index:
                index[field] = dict(sorted(index[field].items()))
        encoded = json.dumps(index, ensure_ascii=False, separators=(",", ":")).encode()
        if encoded != body[start : start + size]:
            path.write_bytes(
                b"pnpm-meta-v1 %d %d\n" % (start, len(encoded))
                + body[:start]
                + encoded
                + body[start + size :]
            )
    except (AttributeError, ValueError, TypeError) as exc:
        raise GorgetConfigError(f"Invalid pnpm metadata mirror: {path}") from exc


def _locked_versions(
    packages: dict,
    name: str,
    prefix: str | None,
    matches_scope: bool,
) -> dict[str, str]:
    pins = {}
    for key, package in packages.items():
        pkg, _, version = key.rpartition("@")
        if prefix and version.startswith(f"{prefix}:"):
            version = version.removeprefix(f"{prefix}:")
        elif not matches_scope:
            continue
        resolution = package.get("resolution", {})
        if (
            pkg == name
            and validate(version)
            and resolution.get("integrity")
            and not resolution.get("type")
        ):
            pins[version] = resolution["integrity"]
    return pins


def _check_packument(path: Path, name: str, pins: dict[str, str]) -> None:
    with path.open("rb") as stream:
        stream.readline()  # HTTP cache headers
        doc = json.load(stream)
    if doc.get("name") != name:
        raise GorgetConfigError(f"Registry metadata name does not match {name}")
    for version, integrity in pins.items():
        dist = doc["versions"].get(version, {}).get("dist", {})
        candidates = [dist, *(dist.get("revisions") or [])]
        for record in candidates:
            actual = record.get("integrity")
            if not actual and re.fullmatch("[0-9a-fA-F]{40}", record.get("shasum") or ""):
                actual = "sha1-" + base64.b64encode(bytes.fromhex(record["shasum"])).decode()
            if actual == integrity:
                break
        else:
            raise GorgetConfigError(
                f"Registry integrity does not match lockfile for {name}@{version}"
            )


def _hydrate(
    vendor: PnpmVendor,
    name: str,
    dest: Path,
    full_root: Path,
    registries: dict,
    packages: dict,
) -> None:
    if not dest.resolve().is_relative_to(full_root.resolve()):
        raise GorgetConfigError(f"Missing pnpm mirror for {name} is outside the metadata cache")
    scope = name.partition("/")[0] if name.startswith("@") else "@"
    if not any(scope in settings.get("scopes", []) for settings in registries.values()):
        scope = "@"
    for registry, settings in registries.items():
        url = urlsplit(registry)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
        ):
            continue
        if vendor._metadata_path(full_root, registry, name, True) != dest:
            continue
        pins = _locked_versions(
            packages, name, settings.get("prefix"), scope in settings.get("scopes", [])
        )
        if not pins:
            continue
        vendor._download_packument(registry.rstrip("/"), name, dest)
        _check_packument(dest, name, pins)
        return
    raise GorgetConfigError(f"Missing pnpm mirror for {name} does not match a registry pin")


def complete_cold_metadata(
    vendor: PnpmVendor,
    modules: Sequence[Path],
    cache_dir: Path,
    store_dir: Path,
    pnpm_command: Sequence[str],
    toolchain: Sequence[ToolchainEntry] = (),
) -> None:
    """Run after producer installs, in their disposable module copies.

    The non-materializing verifier fills native mirrors without the tarball HEAD
    shortcut. A registry attestation can still satisfy an online age check without
    leaving its timestamp on disk; fill only mirrors pnpm actually misses offline.
    """
    cache_dir = cache_dir.resolve()
    cache = cache_dir / "pnpm"
    verdict = cache / "lockfile-verified.jsonl"
    # Older pnpm renderers wrap the missing package and mirror path across lines.
    env = {"CI": "true", "XDG_CACHE_HOME": str(cache_dir), "NO_GRAPHICS": "1"}
    cmd = [
        *pnpm_command,
        "install",
        "--lockfile-only",
        "--frozen-lockfile",
        "--ignore-scripts",
        "--no-trust-lockfile",
        "--store-dir",
        str(store_dir.resolve()),
    ]
    managers = [(module, PackageManager(module, toolchain)) for module in modules]
    for module, manager in managers:
        verdict.unlink(missing_ok=True)
        warm = manager.run([*cmd, "--prefer-offline"], env=env)
        if warm.returncode:
            raise GorgetTransientError(f"pnpm lockfile verification failed in {module}")

    hydrated: set[Path] = set()
    for module, manager in managers:
        registries: dict | None = None
        packages: dict = {}
        while True:
            verdict.unlink(missing_ok=True)
            cold = manager.run([*cmd, "--offline"], env=env)
            if not cold.returncode:
                break
            missing = _MISSING.search(cold.stderr)
            if not missing:
                raise GorgetConfigError(f"pnpm cold lockfile verification failed in {module}")
            name, location = missing.groups()
            dest = Path(location)
            parts = dest.relative_to(cache).parts if dest.is_relative_to(cache) else ()
            if (
                dest in hydrated or len(parts) < 3 or not re.fullmatch(r"v[0-9]+", parts[0])
                or parts[1] != "metadata-full" or not dest.resolve().is_relative_to(cache)
            ):
                raise GorgetConfigError(f"Cannot hydrate missing pnpm full metadata for {name}")
            full_root = cache / parts[0] / "metadata-full"
            if registries is None:
                # Registry URLs can contain credentials. The common runner logs stdout at DEBUG.
                quiet = PackageManager(
                    module,
                    toolchain,
                    runner=partial(
                        subprocess.run,
                        capture_output=True,
                        text=True,
                        check=False,
                    ),
                )
                config = quiet.run([*pnpm_command, "config", "get", "registries"])
                if config.returncode:
                    raise GorgetConfigError("Could not resolve configured pnpm registries")
                registries = json.loads(config.stdout)
                packages = read_pnpm_lockfile(module / "pnpm-lock.yaml").get("packages", {})
            _hydrate(vendor, name, dest, full_root, registries, packages)
            hydrated.add(dest)

    # A later module can add a shared full mirror after an earlier one was verified.
    if hydrated:
        for module, manager in managers[:-1]:
            verdict.unlink(missing_ok=True)
            if manager.run([*cmd, "--offline"], env=env).returncode:
                raise GorgetConfigError(f"pnpm cold lockfile verification failed in {module}")
    verdict.unlink(missing_ok=True)
    for path in cache.glob("v[0-9]*/**/*.jsonl"):
        _canonicalize(path)
