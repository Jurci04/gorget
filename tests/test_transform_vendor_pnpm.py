import subprocess
from pathlib import Path

import pytest

from gorget.config.schema import VendorPlatform
from gorget.exceptions import GorgetConfigError, GorgetTransientError
from gorget.pnpm import resolve_pnpm_version
from gorget.transform.vendor.pnpm import PnpmVendor


def _ok(args=None):
    return subprocess.CompletedProcess(args=args or [], returncode=0, stdout="", stderr="")


def _fail(stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)


def test_pnpm_vendor_runs_install_per_default_platform(tmp_path, mocker):
    mock_run = mocker.patch("gorget.transform.vendor.pnpm.run", return_value=_ok())
    result = PnpmVendor().vendor(tmp_path)
    assert mock_run.call_count == 2
    assert mock_run.call_args_list[0] == mocker.call(
        [
            "pnpm", "fetch",
            "--ignore-scripts",
            "--store-dir", str(result),
        ],
        cwd=tmp_path,
        env={
            "CI": "true",
            "npm_config_cpu": "x64",
            "npm_config_os": "linux",
            "npm_config_libc": "glibc",
        },
    )
    assert mock_run.call_args_list[1] == mocker.call(
        [
            "pnpm", "fetch",
            "--ignore-scripts",
            "--store-dir", str(result),
        ],
        cwd=tmp_path,
        env={
            "CI": "true",
            "npm_config_cpu": "arm64",
            "npm_config_os": "linux",
            "npm_config_libc": "glibc",
        },
    )
    assert result.is_dir()
    assert result.parent != tmp_path
    PnpmVendor().cleanup(result)


def test_pnpm_vendor_with_custom_platforms(tmp_path, mocker):
    mock_run = mocker.patch("gorget.transform.vendor.pnpm.run", return_value=_ok())
    platforms = [VendorPlatform(cpu="s390x", os="linux", libc="glibc")]
    result = PnpmVendor().vendor(tmp_path, platforms=platforms)
    assert mock_run.call_count == 1
    assert mock_run.call_args_list[0].kwargs["env"] == {
        "CI": "true",
        "npm_config_cpu": "s390x",
        "npm_config_os": "linux",
        "npm_config_libc": "glibc",
    }
    PnpmVendor().cleanup(result)


def test_pnpm_vendor_raises_on_failure_and_cleans_workspace(tmp_path, mocker):
    member = tmp_path / "packages" / "web"
    member.mkdir(parents=True)
    store_dirs = []

    def fail_with_output(command, **_kwargs):
        store_dir = command[command.index("--store-dir") + 1]
        store_dirs.append(store_dir)
        (tmp_path / "node_modules").mkdir()
        (member / "node_modules").mkdir()
        return _fail(stderr="ERR_PNPM_OUTDATED")

    mocker.patch("gorget.transform.vendor.pnpm.run", side_effect=fail_with_output)
    with pytest.raises(GorgetTransientError, match="ERR_PNPM_OUTDATED"):
        PnpmVendor().vendor(tmp_path)
    assert not (tmp_path / "node_modules").exists()
    assert not (member / "node_modules").exists()
    assert all(not Path(path).exists() for path in store_dirs)


def test_pnpm_vendor_cleans_all_workspace_node_modules_and_preserves_upstream(
    tmp_path, mocker
):
    existing = tmp_path / "packages" / "tracked" / "node_modules"
    existing.mkdir(parents=True)
    (existing / "upstream.txt").write_text("keep")

    def install(command, **kwargs):
        store_dir = Path(command[command.index("--store-dir") + 1])
        (store_dir / "v3" / "files").mkdir(parents=True, exist_ok=True)
        (store_dir / "v3" / "files" / kwargs["env"]["npm_config_cpu"]).write_text(
            "cached"
        )
        (tmp_path / "node_modules").mkdir(exist_ok=True)
        (tmp_path / "packages" / "a" / "node_modules").mkdir(parents=True, exist_ok=True)
        (existing / "generated.txt").write_text("remove")
        return _ok()

    mocker.patch("gorget.transform.vendor.pnpm.run", side_effect=install)
    result = PnpmVendor().vendor(tmp_path)

    assert not (tmp_path / "node_modules").exists()
    assert not (tmp_path / "packages" / "a" / "node_modules").exists()
    assert (existing / "upstream.txt").read_text() == "keep"
    assert not (existing / "generated.txt").exists()
    assert any(result.rglob("*"))
    PnpmVendor().cleanup(result)


@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"packageManager": "pnpm@12.5.1+sha512.abc"}, "12.5.1"),
        ({"devEngines": {"packageManager": {"name": "pnpm", "version": "12.3.4"}}}, "12.3.4"),
        (
            {
                "packageManager": "pnpm@11.20.0",
                "devEngines": {"packageManager": {"name": "pnpm", "version": "12.3.4"}},
            },
            "11.20.0",
        ),
    ],
)
def test_resolve_pnpm_version_uses_exact_pin(tmp_path, mocker, manifest, expected):
    mock_run = mocker.Mock()
    assert resolve_pnpm_version(manifest, tmp_path / "package.json", tmp_path, (),
                                runner=mock_run) == expected
    mock_run.assert_not_called()


def test_resolve_pnpm_version_uses_configured_pnpm(tmp_path, mocker):
    mock_run = mocker.Mock(
        return_value=subprocess.CompletedProcess([], 0, "10.20.0\n", ""),
    )
    manifest = {"devEngines": {"packageManager": {"name": "pnpm", "version": "^10"}}}
    assert resolve_pnpm_version(manifest, tmp_path / "package.json", tmp_path, (),
                                runner=mock_run) == "10.20.0"
    mock_run.assert_called_once_with(["pnpm", "--version"], cwd=tmp_path)


def test_resolve_pnpm_version_rejects_other_manager(tmp_path):
    with pytest.raises(GorgetConfigError, match="Invalid pnpm packageManager"):
        resolve_pnpm_version(
            {"packageManager": "yarn@4.1.0"}, tmp_path / "package.json", tmp_path, ()
        )


@pytest.mark.parametrize(("version", "existing", "expected"), [
    ("12.9.1", None, "v11"), ("12.10.0", None, "v12"), ("12.10.0", "v13", "v13"),
])
def test_explicit_metadata_uses_pnpms_cache_layout(tmp_path, mocker, version, existing, expected):
    vendor = PnpmVendor()
    registry = "https://registry.npmjs.org"
    mocker.patch.object(vendor, "_registry_for", return_value=registry)
    download = mocker.patch.object(vendor, "_download_packument")
    if existing:
        (tmp_path / "pnpm" / existing / "metadata").mkdir(parents=True)
    vendor._complete_metadata_cache(["@scope/tool"], tmp_path, tmp_path, (), version)
    download.assert_called_once_with(
        registry, "@scope/tool",
        tmp_path / f"pnpm/{expected}/metadata-full/https%3A+registry.npmjs.org/@scope/tool.jsonl",
    )


def test_shared_offline_cache_contains_every_module_and_platform(tmp_path, mocker):
    import json
    import tarfile

    from gorget.transform.vendor import pnpm as pnpm_module

    normalize = mocker.spy(pnpm_module, "_remove_project_links")
    normalize_store = mocker.spy(pnpm_module, "_normalize_store")
    modules = [tmp_path / "ui", tmp_path / "legacy-ui"]
    for module in modules:
        module.mkdir()
        (module / "package.json").write_text(json.dumps({
            "name": module.name, "packageManager": "pnpm@11.20.0",
        }))
        (module / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    seen = []
    install_envs = []

    def run(command, cwd=None, **kwargs):
        if command[:2] == ["npm", "install"]:
            prefix = Path(command[command.index("--prefix") + 1])
            binary = prefix / "node_modules/pnpm/bin/pnpm.mjs"
            binary.parent.mkdir(parents=True)
            binary.write_text("// pnpm")
            (prefix / "node_modules/.bin").mkdir()
        elif command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "11.20.0\n", "")
        else:
            install_envs.append(kwargs.get("env", {}))
            name = json.loads((cwd / "package.json").read_text())["name"]
            cpu = command[command.index("--cpu") + 1]
            store = Path(command[command.index("--store-dir") + 1])
            (store / f"{name}-{cpu}").write_text("verified package")
            projects = store / "v11/projects"
            projects.mkdir(parents=True, exist_ok=True)
            (projects / f"{name}-{cpu}").symlink_to(cwd)
            seen.append((name, cpu, store))
        return _ok(command)

    mocker.patch("gorget.transform.vendor.pnpm.run", side_effect=run)
    archive = tmp_path / "cache.tar.gz"
    PnpmVendor().offline_cache(modules[0], archive, additional_modules=modules[1:])
    assert {(name, cpu) for name, cpu, _ in seen} == {
        (name, cpu) for name in ("ui", "legacy-ui") for cpu in ("x64", "arm64")
    }
    assert len({store for _, _, store in seen}) == 1
    with tarfile.open(archive) as tar:
        assert {f".pnpm-store/{name}-{cpu}" for name, cpu, _ in seen} <= set(tar.getnames())
        assert not any("/projects/" in name for name in tar.getnames())
    assert all(not (module / "node_modules").exists() for module in modules)
    normalize.assert_called_once()
    normalize_store.assert_not_called()
    assert all(env.get("PNPM_CONFIG_STORE_INDEX_FORMAT") == "files" for env in install_envs)


def test_offline_cache_falls_back_to_the_step_pnpm_version(tmp_path, mocker):
    import json

    module = tmp_path / "ui"
    module.mkdir()
    # Upstream declares no packageManager, so the cache step supplies the version.
    (module / "package.json").write_text(json.dumps({"name": "ui"}))
    (module / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    commands = []
    install_envs = []

    def run(command, cwd=None, **kwargs):
        commands.append(command)
        if command[:2] == ["npm", "install"]:
            prefix = Path(command[command.index("--prefix") + 1])
            binary = prefix / "node_modules/pnpm/bin/pnpm.mjs"
            binary.parent.mkdir(parents=True)
            binary.write_text("// pnpm")
            (prefix / "node_modules/.bin").mkdir()
            return _ok(command)
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "12.23.0\n", "")
        install_envs.append(kwargs.get("env", {}))
        return _ok(command)

    mocker.patch("gorget.transform.vendor.pnpm.run", side_effect=run)
    PnpmVendor().offline_cache(
        module, tmp_path / "cache.tar.gz", package_manager_version="12.23.0",
    )
    assert ["pnpm", "--version"] not in commands
    assert "pnpm@12.23.0" in commands[0]
    assert install_envs and all(
        env.get("PNPM_CONFIG_STORE_INDEX_FORMAT") == "files" for env in install_envs
    )


def test_shared_offline_cache_rejects_different_pnpm_versions(tmp_path, mocker):
    import json

    modules = [tmp_path / "a", tmp_path / "b"]
    for module, version in zip(modules, ("11.20.0", "12.1.0"), strict=True):
        module.mkdir()
        (module / "package.json").write_text(json.dumps({"packageManager": f"pnpm@{version}"}))
        (module / "pnpm-lock.yaml").touch()
    runner = mocker.patch("gorget.transform.vendor.pnpm.run")
    with pytest.raises(GorgetConfigError, match="same pnpm version"):
        PnpmVendor().offline_cache(modules[0], tmp_path / "cache.tar.gz",
                                   additional_modules=modules[1:])
    runner.assert_not_called()
