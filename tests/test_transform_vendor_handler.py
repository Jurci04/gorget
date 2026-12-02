import shutil
import tarfile
from unittest.mock import Mock

import pytest

from gorget.config.schema import ToolchainEntry, VendorModule, VendorStep
from gorget.config.substitution import SubstitutionVars
from gorget.exceptions import GorgetConfigError
from gorget.fetch.base import FetchContext
from gorget.pipeline.source import SourceWorkspace
from gorget.transform.vendor import VendorHandler


def make_ctx(work_dir, source_dir=None, dry_run=False, toolchain=()):
    return FetchContext(
        work_dir=work_dir,
        package_dir=work_dir,
        spec=Mock(),
        vars=SubstitutionVars(
            version="1.2.3", old_version=None, package="foo", spec_file="foo.spec"
        ),
        dry_run=dry_run,
        source_dir=source_dir,
        toolchain=list(toolchain),
    )


def test_vendor_requires_a_preceding_source_dir(tmp_path):
    step = VendorStep(ecosystem="go")
    with pytest.raises(GorgetConfigError, match="preceding 'git' step"):
        VendorHandler().run(step, make_ctx(tmp_path, source_dir=None))


def test_vendor_single_module_produces_archive(tmp_path, mocker):
    """Also a regression test for the single-unnamed-module case wiring
    ecosystem.archive_root_files() through to the archive root: a vendor
    archive containing only "vendor/" gets mis-extracted by
    `go_vendor_license --use-archive` (see GoVendor.archive_root_files), so
    go.sum here must land next to "vendor/", not inside it.
    """
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        module_dir.mkdir(parents=True, exist_ok=True)
        (module_dir / "go.sum").write_text("checksums")
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir()
        (vendor_dir / "modules.txt").write_text("example.com/x v1.0.0")
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(side_effect=lambda module_dir: [module_dir / "go.sum"]),
            )
        },
    )
    step = VendorStep(ecosystem="go")
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))

    assert result.artifacts[0].output_name == "foo-vendor.tar.gz"
    with tarfile.open(result.artifacts[0].path) as tar:
        names = tar.getnames()
    assert any(name.endswith("modules.txt") for name in names)
    assert "go.sum" in names


def test_vendor_multi_submodule_combines_all_modules(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "etcd"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        module_dir.mkdir(parents=True, exist_ok=True)
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir()
        (vendor_dir / f"{module_dir.name}.txt").write_text("x")
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {"go": Mock(vendor=Mock(side_effect=fake_vendor), source_files=Mock(return_value=()))},
    )
    step = VendorStep(
        ecosystem="go",
        archive_name="etcd-vendor.tar.gz",
        modules=[
            VendorModule(path="server", name="server"),
            VendorModule(path="etcdctl", name="etcdctl"),
        ],
    )
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))

    assert result.artifacts[0].output_name == "etcd-vendor.tar.gz"
    with tarfile.open(result.artifacts[0].path) as tar:
        names = set(tar.getnames())
    assert any(n.endswith("server/server.txt") for n in names)
    assert any(n.endswith("etcdctl/etcdctl.txt") for n in names)


def test_vendor_archive_members_use_source_commit_timestamp(tmp_path, mocker):
    """Regression test: vendor archives were stamped with each file's live
    filesystem mtime (module download/install wall-clock time), so re-running
    the same fetch produced a different checksum every time. Members should now
    carry the source checkout's commit timestamp instead.
    """
    mock_commit_timestamp = mocker.patch(
        "gorget.transform.vendor.commit_timestamp", return_value=1700000000
    )
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        module_dir.mkdir(parents=True, exist_ok=True)
        (module_dir / "go.mod").write_text("module example.com/x")
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir(parents=True, exist_ok=True)
        (vendor_dir / "modules.txt").write_text("example.com/x v1.0.0")
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(side_effect=lambda module_dir: [module_dir / "go.mod"]),
            )
        },
    )
    step = VendorStep(ecosystem="go")
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))

    mock_commit_timestamp.assert_called_once_with(source_dir)
    with tarfile.open(result.artifacts[0].path) as tar:
        members = tar.getmembers()
        mtimes = {member.mtime for member in members}
    assert mtimes == {1700000000}
    assert any(m.name == "go.mod" for m in members)


def test_vendor_tar_bz2_archive_name_produces_real_bzip2_file(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "etcd"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        module_dir.mkdir(parents=True, exist_ok=True)
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir()
        (vendor_dir / "modules.txt").write_text("example.com/x v1.0.0")
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )
    step = VendorStep(ecosystem="go", archive_name="etcd-vendor.tar.bz2")
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))

    assert result.artifacts[0].output_name == "etcd-vendor.tar.bz2"
    assert result.artifacts[0].path.read_bytes()[:3] == b"BZh"
    with tarfile.open(result.artifacts[0].path, "r:bz2") as tar:
        names = tar.getnames()
    assert any(name.endswith("modules.txt") for name in names)


def test_vendor_removes_generated_output_after_archiving(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, *_args, **_kwargs):
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir()
        (vendor_dir / "dependency.txt").write_text("complete offline content")
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )

    result = VendorHandler().run(
        VendorStep(ecosystem="go"), make_ctx(tmp_path, source_dir=source_dir)
    )
    artifact = result.artifacts[0]

    assert not (source_dir / "vendor").exists()
    assert (result.modules[0].path / "vendor" / "dependency.txt").is_file()
    with tarfile.open(artifact.path) as tar:
        archived = tar.extractfile("vendor/dependency.txt")
        assert archived is not None
        assert archived.read() == b"complete offline content"


def test_vendor_isolates_all_backend_changes_from_source(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "manifest.txt").write_text("original")

    def fake_vendor(module_dir, *_args, **_kwargs):
        (module_dir / "manifest.txt").write_text("changed by backend")
        (module_dir / "scratch").mkdir()
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir()
        return vendor_dir

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )

    result = VendorHandler().run(
        VendorStep(ecosystem="go"), make_ctx(tmp_path, source_dir=source_dir)
    )

    assert (source_dir / "manifest.txt").read_text() == "original"
    assert not (source_dir / "scratch").exists()
    assert (result.modules[0].path / "manifest.txt").read_text() == "changed by backend"
    assert (result.modules[0].path / "scratch").is_dir()


def test_vendor_removes_failed_disposable_workspace(tmp_path, mocker):
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fail_vendor(module_dir, *_args, **_kwargs):
        (module_dir / "scratch").mkdir()
        raise RuntimeError("vendor failed")

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {"go": Mock(vendor=Mock(side_effect=fail_vendor))},
    )

    with pytest.raises(RuntimeError, match="vendor failed"):
        VendorHandler().run(VendorStep(ecosystem="go"), make_ctx(tmp_path, source_dir=source_dir))

    assert not (source_dir / "scratch").exists()
    assert list(tmp_path.glob("_vendor_source-*")) == []


def test_vendor_preserves_preexisting_output_directory(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    vendor_dir = source_dir / "vendor"
    vendor_dir.mkdir(parents=True)
    (vendor_dir / "upstream.txt").write_text("keep")

    def fake_vendor(module_dir, *_args, **_kwargs):
        return module_dir / "vendor"

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )

    result = VendorHandler().run(
        VendorStep(ecosystem="go"), make_ctx(tmp_path, source_dir=source_dir)
    )

    assert (vendor_dir / "upstream.txt").read_text() == "keep"
    assert (result.modules[0].path / "vendor" / "upstream.txt").read_text() == "keep"


def test_vendor_calls_ecosystem_cleanup_after_archiving(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    store_dir = tmp_path / "temporary-store"
    store_dir.mkdir()
    (store_dir / "package.tgz").write_text("offline package")

    class TemporaryVendor:
        def source_files(self, *, sync_go_modules=False):
            return ()

        def __init__(self):
            self.cleaned = []

        def vendor(self, *_args, **_kwargs):
            return store_dir

        def archive_root_files(self, _module_dir):
            return []

        def cleanup(self, path):
            self.cleaned.append(path)
            shutil.rmtree(path)

    ecosystem = TemporaryVendor()
    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {"pnpm": ecosystem},
    )

    result = VendorHandler().run(
        VendorStep(ecosystem="pnpm", offline_cache=False), make_ctx(tmp_path, source_dir=source_dir)
    )
    artifact = result.artifacts[0]

    assert ecosystem.cleaned == [store_dir]
    assert not store_dir.exists()
    with tarfile.open(artifact.path) as tar:
        assert tar.extractfile("vendor/package.tgz").read() == b"offline package"


def test_vendor_dry_run_skips_ecosystem_and_combine(tmp_path, mocker):
    mock_vendor = Mock()
    mocker.patch("gorget.transform.vendor._ECOSYSTEMS", {"go": Mock(vendor=mock_vendor)})
    step = VendorStep(ecosystem="go")
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=tmp_path, dry_run=True))
    mock_vendor.assert_not_called()
    assert result.artifacts[0].checksum is None
    assert result.modules == ()


def test_vendor_threads_toolchain_to_ecosystem(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir(parents=True)
        (vendor_dir / "x.txt").write_text("x")
        return vendor_dir

    mock_vendor = Mock(side_effect=fake_vendor)
    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=mock_vendor,
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )
    step = VendorStep(ecosystem="go")
    toolchain = [ToolchainEntry(name="go", version="1.22.0")]
    result = VendorHandler().run(
        step, make_ctx(tmp_path, source_dir=source_dir, toolchain=toolchain)
    )
    mock_vendor.assert_called_once_with(result.modules[0].path, toolchain, tmp_path, True, ())


def test_vendor_threads_use_workspace_false_to_ecosystem(tmp_path, mocker):
    """Regression test: a module can have its own go.work but still need
    GOWORK=off forced (e.g. prometheus deliberately excludes workspace
    members like compliance/internal/tools from its vendor archive).
    VendorModule.use_workspace=False must reach the ecosystem's vendor() call.
    """
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, toolchain=(), package_dir=None, use_workspace=True, platforms=()):
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir(parents=True)
        (vendor_dir / "x.txt").write_text("x")
        return vendor_dir

    mock_vendor = Mock(side_effect=fake_vendor)
    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "go": Mock(
                vendor=mock_vendor,
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )
    step = VendorStep(ecosystem="go", modules=[VendorModule(path=".", use_workspace=False)])
    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))
    mock_vendor.assert_called_once_with(result.modules[0].path, [], tmp_path, False, ())


@pytest.mark.parametrize("max_workers", [None, 1])
def test_vendor_threads_gradle_task_to_ecosystem(tmp_path, mocker, max_workers):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_vendor(module_dir, *_args, **_kwargs):
        vendor_dir = module_dir / "vendor"
        vendor_dir.mkdir(parents=True)
        (vendor_dir / "gradle-cache.bin").write_text("cache")
        return vendor_dir

    mock_vendor = Mock(side_effect=fake_vendor)
    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "gradle": Mock(
                vendor=mock_vendor,
                source_files=Mock(return_value=()),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )
    task = ":distributions-full:binDistributionZip"
    step = VendorStep(ecosystem="gradle", task=task, max_workers=max_workers)

    result = VendorHandler().run(step, make_ctx(tmp_path, source_dir=source_dir))

    mock_vendor.assert_called_once_with(
        result.modules[0].path, [], tmp_path, True, (), task=task, max_workers=max_workers
    )


def test_yarn_vendor_syncs_lock_and_config_but_keeps_cache_separate(tmp_path, mocker):
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "yarn.lock").write_text("original")
    (source_dir / ".yarnrc.yml").write_text("original")

    def fake_vendor(module_dir, *_args, **_kwargs):
        (module_dir / "yarn.lock").write_text("new checksums")
        (module_dir / ".yarnrc.yml").write_text("compressionLevel: 0")
        cache = module_dir / ".yarn/cache"
        cache.mkdir(parents=True)
        (cache / "foo.zip").write_text("cache")
        return cache

    mocker.patch(
        "gorget.transform.vendor._ECOSYSTEMS",
        {
            "yarn": Mock(
                vendor=Mock(side_effect=fake_vendor),
                source_files=Mock(return_value=("yarn.lock", ".yarnrc.yml")),
                archive_root_files=Mock(return_value=[]),
            )
        },
    )
    result = VendorHandler().run(
        VendorStep(ecosystem="yarn"), make_ctx(tmp_path, source_dir=source_dir)
    )
    assert (source_dir / "yarn.lock").read_text() == "original"
    workspace = SourceWorkspace(path=source_dir)
    workspace.apply_changes(result.source_changes)
    assert workspace.dirty
    assert (source_dir / "yarn.lock").read_text() == "new checksums"
    assert (source_dir / ".yarnrc.yml").read_text() == "compressionLevel: 0"
    assert not (source_dir / ".yarn/cache").exists()
    with tarfile.open(result.artifacts[0].path) as archive:
        assert "vendor/foo.zip" in archive.getnames()



def test_pnpm_offline_cache_rejects_empty_module_list(tmp_path):
    with pytest.raises(GorgetConfigError, match="at least one module"):
        VendorHandler().run(VendorStep(ecosystem="pnpm", modules=[]), make_ctx(tmp_path))


def test_package_manager_version_rejects_non_pnpm_vendoring(tmp_path):
    with pytest.raises(GorgetConfigError, match="only supported for pnpm"):
        VendorHandler().run(
            VendorStep(ecosystem="npm", package_manager_version="12.23.0"),
            make_ctx(tmp_path),
        )


def test_package_manager_version_requires_the_pnpm_offline_cache(tmp_path):
    with pytest.raises(GorgetConfigError, match="requires pnpm offline-cache"):
        VendorHandler().run(
            VendorStep(
                ecosystem="pnpm",
                offline_cache=False,
                package_manager_version="12.23.0",
            ),
            make_ctx(tmp_path),
        )
