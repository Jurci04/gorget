"""Real integration tests for npm, pnpm, yarn, and cargo vendor steps.

Uses actual package manager binaries — skipped automatically if the
required tool is missing. Each test creates a minimal project, runs
the vendor step through the real PipelineRunner, and verifies the
output archive contains the expected cache/vendor content.

Run just these tests:
    pytest tests/test_integration_npm_pnpm_yarn_cargo.py -v -s
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from gorget.cli import resolve_pipeline_spec
from gorget.context import build_run_context
from gorget.pipeline.runner import PipelineRunner

requires_git = pytest.mark.skipif(
    shutil.which("git") is None, reason="requires git on PATH"
)
requires_npm = pytest.mark.skipif(
    shutil.which("npm") is None, reason="requires npm on PATH"
)
requires_pnpm = pytest.mark.skipif(
    shutil.which("pnpm") is None, reason="requires pnpm on PATH"
)
requires_yarn = pytest.mark.skipif(
    shutil.which("yarn") is None, reason="requires yarn on PATH"
)
requires_cargo = pytest.mark.skipif(
    shutil.which("cargo") is None, reason="requires cargo on PATH"
)


def _run_git(args: list[str], cwd: Path) -> None:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _make_git_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    for name, content in files.items():
        p = repo_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _run_git(["init", "-b", "main"], repo_dir)
    _run_git(["config", "user.email", "test@example.com"], repo_dir)
    _run_git(["config", "user.name", "Test"], repo_dir)
    _run_git(["add", "."], repo_dir)
    _run_git(["commit", "-m", "initial"], repo_dir)
    return repo_dir


def _make_ctx(package_dir: Path, output_dir: Path, pipeline_yaml: str):
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "test.spec").write_text("Name: test\nVersion: 1.0.0\nRelease: 1\n")
    pipeline_file = package_dir.parent / "pipeline.yaml"
    pipeline_file.write_text(pipeline_yaml)
    args = argparse.Namespace(
        pkg_version="1.0.0",
        old_version=None,
        dry_run=False,
        package_dir=str(package_dir),
        pipeline_file=str(pipeline_file),
        gpg_keys_dir=str(package_dir.parent / "gpg-keys"),
        output_dir=str(output_dir),
        upstream_repo=None,
    )
    return build_run_context(args)


# --- npm ---


NPM_PACKAGE_JSON = """{
  "name": "test-app",
  "version": "1.0.0",
  "dependencies": {
    "is-odd": "3.0.1"
  }
}
"""

NPM_PIPELINE = """
fetch:
  - type: git
    repo: "{repo}"
    ref: "main"
transform:
  - type: vendor
    ecosystem: npm
    archive_name: "test-npm-cache.tar.bz2"
"""


@pytest.mark.integration
@requires_git
@requires_npm
def test_npm_vendor_cache_supports_offline_ci(tmp_path):
    repo = _make_git_repo(tmp_path, {"package.json": NPM_PACKAGE_JSON})
    subprocess.run(
        ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"],
        cwd=repo, capture_output=True, check=True,
    )
    _run_git(["add", "."], repo)
    _run_git(["commit", "-m", "add lockfile"], repo)

    ctx = _make_ctx(
        tmp_path / "pkg", tmp_path / "output",
        NPM_PIPELINE.format(repo=str(repo)),
    )
    spec = resolve_pipeline_spec(ctx)
    report = PipelineRunner(ctx, spec).run()

    stage_status = {s.name: s.status for s in report.stages}
    assert stage_status["fetch"] == "success"

    output_dir = Path(ctx.output_dir)
    archive = output_dir / "test-npm-cache.tar.bz2"
    assert archive.exists()

    with tarfile.open(archive, "r:bz2") as tar:
        names = tar.getnames()
        # npm cache uses _cacache content-addressable store
        assert any("_cacache" in n for n in names), f"No _cacache in archive: {names[:10]}"

    offline = tmp_path / "offline"
    shutil.copytree(repo, offline, ignore=shutil.ignore_patterns(".git"))
    with tarfile.open(archive, "r:bz2") as tar:
        tar.extractall(offline, filter="data")
    result = subprocess.run(
        ["npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
         "--cache", str(offline / "vendor")],
        cwd=offline, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (offline / "node_modules" / "is-odd" / "package.json").is_file()


# --- pnpm ---


PNPM_PIPELINE = """
fetch:
  - type: git
    repo: "{repo}"
    ref: "main"
transform:
  - type: vendor
    ecosystem: pnpm
    archive_name: "test-pnpm-store.tar.bz2"
    modules:
      - path: app
      - path: tools
"""

PNPM_BUMP_PIPELINE = """
fetch:
  - type: git
    repo: "{repo}"
    ref: "main"
transform:
  - type: vendor-bump
    ecosystem: pnpm
    pins:
      - dependency: is-number
        version: "7.0.0"
  - type: vendor
    ecosystem: pnpm
    archive_name: "test-pnpm-store.tar.bz2"
    offline-cache: false
"""


@pytest.mark.integration
@requires_git
@requires_npm
@pytest.mark.parametrize(
    ("version", "isolated"), [("12.15.0", False), ("12.23.0", True)],
    ids=["offline", "network-isolated"],
)
def test_pnpm_full_cache_offline_install_and_republication(
    tmp_path, monkeypatch, version, isolated,
):
    isolate = ["unshare", "-Urn"] if isolated else []
    if isolated and (not shutil.which("unshare") or subprocess.run(
        [*isolate, "true"], capture_output=True,
    ).returncode):
        pytest.skip("network-isolated consumer requires unshare -Urn")
    # Exact tarball URLs keep the fixture independent of changes to package metadata.
    projects = {"app": "7.0.0", "tools": "6.0.0"}
    repo = _make_git_repo(tmp_path, {
        f"{project}/package.json": json.dumps({
            "name": project, "version": "1.0.0", "packageManager": f"pnpm@{version}",
            "dependencies": {"is-number": f"https://registry.npmjs.org/is-number/-/is-number-{v}.tgz"},
        }) for project, v in projects.items()
    })
    for project in projects:
        subprocess.run(
            ["npm", "exec", "--yes", f"--package=pnpm@{version}", "--", "pnpm", "install",
             "--lockfile-only", "--ignore-scripts"], cwd=repo / project, check=True,
        )
    _run_git(["add", "."], repo)
    _run_git(["commit", "-m", "add lockfile"], repo)

    for n in range(2):
        root = tmp_path / str(n)
        ctx = _make_ctx(root / "pkg", root / "output", PNPM_PIPELINE.format(repo=repo))
        home = root / "producer-home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
        if n:
            shutil.copyfile(tmp_path / "0/output/sources", ctx.package_dir / "sources")
        PipelineRunner(ctx, resolve_pipeline_spec(ctx)).run()

        cases = [(project, False) for project in projects]
        if n == 1:
            cases.append(("app", True))
        for project, corrupt in cases:
            consumer = root / project
            with tarfile.open(ctx.output_dir / "test-pnpm-store.tar.bz2") as tar:
                tar.extractall(consumer, filter="data")
            (index,) = (consumer / ".pnpm-store").glob("v*/index")
            assert any(index.glob("*/*"))
            assert not index.with_suffix(".db").exists()
            for name in (".pnpm", ".pnpm-store", ".pnpm-cache"):
                assert (consumer / name).is_dir()
            assert not (consumer / ".pnpm-cache/pnpm/lockfile-verified.jsonl").exists()
            source = consumer / "source"
            shutil.copytree(repo / project, source)
            cli = consumer / ".pnpm/node_modules/pnpm/bin/pnpm.mjs"
            (consumer / "home").mkdir()
            env = dict(os.environ, HOME=str(consumer / "home"), CI="true",
                       XDG_CACHE_HOME=str(consumer / ".pnpm-cache"))
            cli_version = subprocess.check_output(
                ["node", cli, "--version"], cwd=source, env=env, text=True,
            )
            assert cli_version.strip() == version
            install = [*isolate, "node", cli, "install", "--offline", "--frozen-lockfile",
                       "--ignore-scripts", "--store-dir", consumer / ".pnpm-store"]
            if corrupt:
                # Keep the size and archive mtime: pnpm must still hash the store file.
                for blob in (index.parent / "files").glob("*/*"):
                    st = blob.stat()
                    blob.write_bytes(b"!" * st.st_size)
                    os.utime(blob, ns=(st.st_atime_ns, st.st_mtime_ns))
                result = subprocess.run(
                    install, cwd=source, env=env, capture_output=True, text=True,
                )
                assert result.returncode != 0
                assert "ERR_PNPM_NO_OFFLINE_TARBALL" in result.stdout + result.stderr
            else:
                subprocess.run(install, cwd=source, env=env, check=True)
                assert (source / "pnpm-lock.yaml").read_bytes() == (
                    repo / project / "pnpm-lock.yaml"
                ).read_bytes()
                installed = source / "node_modules/is-number"
                manifest = json.loads((installed / "package.json").read_text())
                assert manifest["version"] == projects[project]
            shutil.rmtree(consumer)


@pytest.mark.integration
@requires_git
@requires_pnpm
def test_pnpm_workspace_bump_vendor_cleanup_and_reproducibility(tmp_path):
    repo = _make_git_repo(
        tmp_path,
        {
            "package.json": '{"name":"workspace-root","private":true}\n',
            "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
            "packages/app/package.json": (
                '{"name":"app","version":"1.0.0","dependencies":{"is-odd":"3.0.1"}}\n'
            ),
            "packages/tools/package.json": (
                '{"name":"tools","version":"1.0.0","dependencies":{"is-even":"1.0.0"}}\n'
            ),
        },
    )
    result = subprocess.run(
        ["pnpm", "install", "--lockfile-only", "--ignore-scripts"],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    _run_git(["add", "."], repo)
    _run_git(["commit", "-m", "add pnpm lockfile"], repo)

    for run_number in range(2):
        output_dir = tmp_path / f"output-{run_number}"
        ctx = _make_ctx(
            tmp_path / f"pkg-{run_number}",
            output_dir,
            PNPM_BUMP_PIPELINE.format(repo=str(repo)),
        )
        if run_number:
            shutil.copyfile(tmp_path / "output-0/sources", ctx.package_dir / "sources")
        report = PipelineRunner(ctx, resolve_pipeline_spec(ctx)).run()
        assert {stage.name: stage.status for stage in report.stages}["transform"] == "success"

        source = output_dir / "test-1.0.0.tar.gz"
        vendor = output_dir / "test-pnpm-store.tar.bz2"
        with tarfile.open(source) as tar:
            names = tar.getnames()
            assert not any(".pnpm-store" in Path(name).parts for name in names)
            assert not any("node_modules" in Path(name).parts for name in names)
            workspace_name = next(name for name in names if name.endswith("pnpm-workspace.yaml"))
            lock_name = next(name for name in names if name.endswith("pnpm-lock.yaml"))
            assert "is-number: '>=7.0.0'" in tar.extractfile(workspace_name).read().decode()
            assert "7.0.0" in tar.extractfile(lock_name).read().decode()
        with tarfile.open(vendor, "r:bz2") as tar:
            vendor_names = tar.getnames()
            assert any("/files/" in name for name in vendor_names)

        if run_number == 0:
            offline = tmp_path / "offline-check"
            with tarfile.open(source) as tar:
                tar.extractall(offline / "source", filter="data")
            with tarfile.open(vendor, "r:bz2") as tar:
                tar.extractall(offline / "store", filter="data")
            source_root = next((offline / "source").iterdir())
            offline_install = subprocess.run(
                [
                    "pnpm", "install", "--offline", "--frozen-lockfile", "--ignore-scripts",
                    "--store-dir", str(offline / "store" / "vendor"),
                ],
                cwd=source_root,
                capture_output=True,
                text=True,
            )
            assert offline_install.returncode == 0, offline_install.stderr


# --- yarn ---


YARN_PIPELINE = """
fetch:
  - type: git
    repo: "{repo}"
    ref: "main"
transform:
  - type: vendor
    ecosystem: yarn
    archive_name: "test-yarn-cache.tar.bz2"
"""


@pytest.mark.integration
@requires_git
@requires_yarn
def test_yarn_vendor_produces_cache_archive(tmp_path):
    repo = _make_git_repo(tmp_path, {"package.json": NPM_PACKAGE_JSON})
    subprocess.run(["yarn", "install"], cwd=repo, capture_output=True)
    _run_git(["add", "."], repo)
    _run_git(["commit", "-m", "add lockfile"], repo)

    ctx = _make_ctx(
        tmp_path / "pkg", tmp_path / "output",
        YARN_PIPELINE.format(repo=str(repo)),
    )
    spec = resolve_pipeline_spec(ctx)
    report = PipelineRunner(ctx, spec).run()

    stage_status = {s.name: s.status for s in report.stages}
    assert stage_status["fetch"] == "success"

    output_dir = Path(ctx.output_dir)
    archive = output_dir / "test-yarn-cache.tar.bz2"
    assert archive.exists()

    with tarfile.open(archive, "r:bz2") as tar:
        names = tar.getnames()
        assert len(names) > 0, "yarn cache archive is empty"


# --- cargo ---


CARGO_TOML = """[package]
name = "test-crate"
version = "0.1.0"
edition = "2021"

[dependencies]
itoa = "1.0.0"
"""

CARGO_PIPELINE = """
fetch:
  - type: git
    repo: "{repo}"
    ref: "main"
transform:
  - type: vendor
    ecosystem: cargo
    archive_name: "test-cargo-vendor.tar.bz2"
"""


@pytest.mark.integration
@requires_git
@requires_cargo
def test_cargo_vendor_produces_vendor_archive(tmp_path):
    repo = _make_git_repo(tmp_path, {
        "Cargo.toml": CARGO_TOML,
        "src/lib.rs": "",
    })
    # Generate Cargo.lock
    subprocess.run(["cargo", "generate-lockfile"], cwd=repo, capture_output=True)
    _run_git(["add", "."], repo)
    _run_git(["commit", "-m", "add lockfile"], repo)

    ctx = _make_ctx(
        tmp_path / "pkg", tmp_path / "output",
        CARGO_PIPELINE.format(repo=str(repo)),
    )
    spec = resolve_pipeline_spec(ctx)
    report = PipelineRunner(ctx, spec).run()

    stage_status = {s.name: s.status for s in report.stages}
    assert stage_status["fetch"] == "success"

    output_dir = Path(ctx.output_dir)
    archive = output_dir / "test-cargo-vendor.tar.bz2"
    assert archive.exists()

    with tarfile.open(archive, "r:bz2") as tar:
        names = tar.getnames()
        assert any("itoa" in n for n in names), f"No itoa in cargo vendor: {names[:10]}"


@pytest.mark.integration
@requires_git
@requires_cargo
def test_cargo_vendor_config_supports_relocated_offline_git_build(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "vendor-cargo-home"))
    dependency_root = tmp_path / "dependency"
    dependency_root.mkdir()
    dependency = _make_git_repo(dependency_root, {
        "Cargo.toml": '[package]\nname = "git-dep"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "pub fn value() -> u32 { 42 }\n",
    })
    manifest = CARGO_TOML.replace(
        'itoa = "1.0.0"',
        f'git-dep = {{ git = "{dependency.as_uri()}", branch = "main" }}',
    )
    repo = _make_git_repo(tmp_path, {
        "Cargo.toml": manifest,
        "src/lib.rs": "pub fn value() -> u32 { git_dep::value() }\n",
    })
    subprocess.run(["cargo", "generate-lockfile"], cwd=repo, capture_output=True, check=True)
    _run_git(["add", "Cargo.lock"], repo)
    _run_git(["commit", "-m", "add lockfile"], repo)
    ctx = _make_ctx(
        tmp_path / "pkg", tmp_path / "output", CARGO_PIPELINE.format(repo=str(repo)),
    )
    report = PipelineRunner(ctx, resolve_pipeline_spec(ctx)).run()
    assert {s.name: s.status for s in report.stages}["transform"] == "success"

    build_dir = tmp_path / "relocated-build"
    shutil.copytree(repo, build_dir, ignore=shutil.ignore_patterns(".git"))
    with tarfile.open(tmp_path / "output/test-cargo-vendor.tar.bz2") as archive:
        archive.extractall(build_dir, filter="data")
    config = (build_dir / "vendor-config.toml").read_text()
    assert tomllib.loads(config)["source"]["vendored-sources"]["directory"] == "vendor"
    assert dependency.as_uri() in config
    (build_dir / ".cargo").mkdir()
    (build_dir / ".cargo/config.toml").write_text(config)

    # Remove the Git source and use an empty cache to test the archive alone.
    shutil.rmtree(dependency_root)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "offline-cargo-home"))
    result = subprocess.run(
        ["cargo", "build", "--frozen"], cwd=build_dir, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
