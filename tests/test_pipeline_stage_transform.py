import subprocess
import tarfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from gorget.config.schema import (
    PackStep,
    PipelineSpec,
    RunStep,
    StripTarballStep,
    ToolchainEntry,
    ToolchainSection,
    TransformSection,
    VendorModule,
    VendorStep,
)
from gorget.config.substitution import SubstitutionVars
from gorget.context import RunContext
from gorget.fetch.base import FetchedArtifact, build_artifact
from gorget.pipeline.result import PipelineReport
from gorget.pipeline.stages.transform import TransformStage
from gorget.pipeline.state import StageState
from gorget.util.archive import make_tar_gz


def make_run_ctx(package_dir, dry_run=False):
    return RunContext(
        package_dir=package_dir,
        pipeline_file=package_dir / "pipeline.yaml",
        gpg_keys_dir=package_dir / "gpg-keys",
        output_dir=package_dir / "output",
        dry_run=dry_run,
        spec_path=package_dir / "foo.spec",
        vars=SubstitutionVars(
            version="1.2.3", old_version=None, package="foo", spec_file="foo.spec"
        ),
    )


def make_state(work_dir, artifacts=(), source_dir=None):
    report = PipelineReport(package="foo", version="1.2.3", old_version=None, dry_run=False)
    state = StageState(work_dir=work_dir, spec=Mock(), report=report, artifacts=list(artifacts))
    if source_dir is not None:
        state.source.attach_tree(source_dir)
    return state


def test_skips_cleanly_when_no_transform_steps(tmp_path):
    ctx = make_run_ctx(tmp_path)
    state = make_state(tmp_path / "work")
    result = TransformStage().run(ctx, PipelineSpec(), state)
    assert result.status == "skipped"
    assert result.reason == "no transform steps declared"


def test_dispatches_strip_tarball_and_replaces_artifact(tmp_path):
    work_dir = tmp_path / "work"
    src = tmp_path / "_src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "keep.txt").write_text("keep")
    (src / "pkg" / "drop.txt").write_text("drop")
    archive = tmp_path / "foo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(src / "pkg", arcname="pkg")
    artifact = FetchedArtifact(
        path=archive, output_name="foo.tar.gz", source_description="x", checksum="orig"
    )

    ctx = make_run_ctx(tmp_path)
    state = make_state(work_dir, artifacts=[artifact])
    spec = PipelineSpec(transform=TransformSection(steps=[StripTarballStep(paths=["*/drop.txt"])]))

    result = TransformStage().run(ctx, spec, state)

    assert result.status == "success"
    assert state.artifacts[0].checksum != "orig"
    with tarfile.open(state.artifacts[0].path) as tar:
        names = tar.getnames()
    assert not any("drop.txt" in n for n in names)


def test_source_commit_keeps_paths_removed_by_earlier_strip(tmp_path, mocker):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "go.mod").write_text("module example.com/source\n")
    (source_dir / "drop.txt").write_text("remove me\n")
    archive = tmp_path / "foo-1.2.3.tar.gz"
    make_tar_gz(source_dir, archive, arcname="foo-1.2.3", mtime=1700000000)
    artifact = build_artifact(archive, archive.name, "repo", dry_run=False)

    def fake_go_vendor(args, cwd=None, env=None):
        cwd = Path(cwd)
        if args == ["go", "mod", "tidy"]:
            (cwd / "go.mod").write_text(
                "module example.com/source\nrequire example.com/dependency v1.0.0\n"
            )
        if args == ["go", "mod", "vendor"]:
            (cwd / "vendor").mkdir()
            (cwd / "vendor" / "modules.txt").write_text("example.com/dependency v1.0.0\n")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    mocker.patch("gorget.transform.vendor.go.run", side_effect=fake_go_vendor)
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    mocker.patch("gorget.pipeline.source.commit_timestamp", return_value=1700000000)
    state = make_state(tmp_path / "work", artifacts=[artifact], source_dir=source_dir)
    state.source.attach_checkout(source_dir, artifact)
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[
                StripTarballStep(paths=["*/drop.txt"]),
                VendorStep(ecosystem="go", sync_go_modules=True),
            ]
        )
    )

    TransformStage().run(make_run_ctx(tmp_path), spec, state)

    assert not (source_dir / "drop.txt").exists()
    source_artifact = state.find_artifact("foo-1.2.3.tar.gz")
    with tarfile.open(source_artifact.path) as source_archive:
        assert "foo-1.2.3/drop.txt" not in source_archive.getnames()
        go_mod = source_archive.extractfile("foo-1.2.3/go.mod")
        assert go_mod is not None
        assert "example.com/dependency" in go_mod.read().decode()


def test_dispatches_pack_and_appends_artifact(tmp_path):
    package_dir = tmp_path / "package"
    package_dir.mkdir()
    (package_dir / "Makefile").write_text("all:\n")

    ctx = make_run_ctx(package_dir)
    state = make_state(tmp_path / "work")
    spec = PipelineSpec(
        transform=TransformSection(steps=[PackStep(files=["Makefile"], output="scripts.tar.gz")])
    )

    result = TransformStage().run(ctx, spec, state)

    assert result.status == "success"
    assert len(state.artifacts) == 1
    assert state.artifacts[0].output_name == "scripts.tar.gz"


def test_vendor_adapter_extends_artifacts_from_vendor_handler(tmp_path, mocker):
    # Activation is pipeline-scoped; invoking a stage directly does not rewrite
    # argv. PipelineRunner activates and validates before running any stage.
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    source_dir = tmp_path / "src"
    source_dir.mkdir()

    def fake_go_vendor(args, cwd=None, env=None):
        (cwd / "vendor").mkdir(parents=True, exist_ok=True)
        (cwd / "vendor" / "modules.txt").write_text("x v1")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    mock_run = mocker.patch("gorget.transform.vendor.go.run", side_effect=fake_go_vendor)

    ctx = make_run_ctx(tmp_path)
    state = make_state(tmp_path / "work", source_dir=source_dir)
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="go", modules=[VendorModule(path=".")])]
        ),
        toolchain=ToolchainSection(entries=[ToolchainEntry(name="go", version="1.22.0")]),
    )

    result = TransformStage().run(ctx, spec, state)

    assert result.status == "success"
    assert len(state.artifacts) == 1
    assert state.artifacts[0].output_name == "foo-vendor.tar.gz"
    # `go mod tidy` runs before `go mod vendor` by default (matching
    # go-vendor-tools' own default), even with no go-vendor-tools.toml present.
    vendor_module_dir = state.vendored_modules[0].path
    assert mock_run.call_args_list == [
        mocker.call(["go", "mod", "tidy"], cwd=vendor_module_dir, env={"GOWORK": "off"}),
        mocker.call(["go", "mod", "vendor"], cwd=vendor_module_dir, env={"GOWORK": "off"}),
    ]
    assert [(module.ecosystem, module.path) for module in state.vendored_modules] == [
        ("go", vendor_module_dir)
    ]
    assert state.vendored_modules[0].source_root == source_dir
    assert vendor_module_dir != source_dir


def test_vendor_adapter_syncs_only_go_module_metadata_back_to_source(tmp_path, mocker):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "go.mod").write_text("module example.com/source\n")
    (source_dir / "go.sum").write_text("old checksum\n")
    package_dir = tmp_path / "package"
    package_dir.mkdir()
    (package_dir / "go-vendor-tools.toml").write_text(
        '[archive.dependency_overrides]\n"golang.org/x/text" = "v0.39.0"\n'
    )
    (package_dir / "foo.spec").write_text("Name: foo\n")
    archive = tmp_path / "foo-1.2.3.tar.gz"
    make_tar_gz(source_dir, archive, arcname="foo-1.2.3", mtime=1700000000)
    input_bytes = archive.read_bytes()
    artifact = build_artifact(archive, archive.name, "repo", dry_run=False)

    def fake_go_vendor(args, cwd=None, env=None):
        cwd = Path(cwd)
        if args[:2] == ["go", "get"]:
            (cwd / "go.mod").write_text("module example.com/source\nrequire x v0.39.0\n")
            (cwd / "go.sum").write_text("new checksum\n")
        if args == ["go", "mod", "vendor"]:
            (cwd / "vendor").mkdir()
            (cwd / "vendor" / "modules.txt").write_text("x v0.39.0\n")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    mocker.patch("gorget.transform.vendor.go.run", side_effect=fake_go_vendor)
    mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
    mocker.patch("gorget.pipeline.source.commit_timestamp", return_value=1700000000)
    ctx = make_run_ctx(package_dir)
    state = make_state(tmp_path / "work", artifacts=[artifact], source_dir=source_dir)
    state.source.attach_checkout(source_dir, artifact)
    spec = PipelineSpec(
        transform=TransformSection(steps=[VendorStep(ecosystem="go", sync_go_modules=True)])
    )

    TransformStage().run(ctx, spec, state)

    assert (source_dir / "go.mod").read_text().endswith("require x v0.39.0\n")
    assert (source_dir / "go.sum").read_text() == "new checksum\n"
    assert not (source_dir / "vendor").exists()
    assert (state.vendored_modules[0].path / "vendor" / "modules.txt").is_file()
    assert archive.read_bytes() == input_bytes
    assert state.source.artifact is state.artifacts[0]
    assert state.source.artifact.kind == "derived"
    with tarfile.open(state.source.artifact.path) as source_archive:
        names = source_archive.getnames()
        assert "foo-1.2.3/go.mod" in names
        assert not any("/vendor/" in name for name in names)
    assert state.source.dirty is False


def test_syncs_source_dir_back_to_state_after_extraction(tmp_path, mocker):
    work_dir = tmp_path / "work"
    src = tmp_path / "_src"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "go.mod").write_text("module example\n")
    archive = tmp_path / "foo.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(src / "pkg", arcname="pkg")
    artifact = FetchedArtifact(
        path=archive, output_name="foo.tar.gz", source_description="x", checksum="c"
    )

    mocker.patch(
        "gorget.transform.run_step.run",
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
    )

    ctx = make_run_ctx(tmp_path)
    state = make_state(work_dir, artifacts=[artifact], source_dir=None)
    spec = PipelineSpec(transform=TransformSection(steps=[RunStep(command=["true"])]))

    TransformStage().run(ctx, spec, state)

    assert state.source.path is not None
    assert (state.source.path / "pkg" / "go.mod").exists()


@pytest.mark.parametrize(
    "ecosystem", ["go", "npm", "pnpm", "yarn", "cargo", "composer", "maven", "gradle"]
)
@pytest.mark.parametrize("change_metadata", [False, True])
def test_vendor_adapters_publish_only_declared_changes(
    tmp_path, mocker, ecosystem, change_metadata
):
    from gorget.transform.vendor import _ECOSYSTEMS

    adapter = _ECOSYSTEMS[ecosystem]
    declared = adapter.source_files(sync_go_modules=ecosystem == "go")
    hashes = []
    for index in range(2):
        root = tmp_path / str(index)
        source = root / "source"
        source.mkdir(parents=True)
        for filename in declared:
            (source / filename).write_text("original")
        (source / "unrelated.txt").write_text("original")
        archive = root / "foo-1.2.3.tar.gz"
        make_tar_gz(source, archive, arcname="foo-1.2.3", mtime=1700000000)
        original = archive.read_bytes()
        artifact = build_artifact(archive, archive.name, "repo", dry_run=False)

        def vendor(module_dir, *_args, **_kwargs):
            for filename in declared:
                if change_metadata:
                    (module_dir / filename).write_text("changed")
            (module_dir / "unrelated.txt").write_text("scratch mutation")
            cache = module_dir / "generated-cache"
            cache.mkdir()
            (cache / "dependency.txt").write_text("offline content")
            return cache

        mocker.patch.object(adapter, "vendor", side_effect=vendor)
        mocker.patch.object(adapter, "archive_root_files", return_value=[])
        mocker.patch("gorget.transform.vendor.commit_timestamp", return_value=1700000000)
        mocker.patch("gorget.pipeline.source.commit_timestamp", return_value=1700000000)
        state = make_state(root / "work", artifacts=[artifact], source_dir=source)
        state.source.attach_checkout(source, artifact)
        step = VendorStep(
            ecosystem=ecosystem, sync_go_modules=ecosystem == "go", offline_cache=False
        )
        TransformStage().run(
            make_run_ctx(root), PipelineSpec(transform=TransformSection(steps=[step])), state
        )
        current = state.artifacts[0]
        assert archive.read_bytes() == original
        assert current.kind == ("derived" if declared and change_metadata else "input")
        assert (source / "unrelated.txt").read_text() == "original"
        assert not (source / "generated-cache").exists()
        with tarfile.open(current.path) as tar:
            assert not any("generated-cache" in name for name in tar.getnames())
            for filename in declared:
                assert tar.extractfile(f"foo-1.2.3/{filename}").read() == (
                    b"changed" if change_metadata else b"original"
                )
        hashes.append([(entry.output_name, entry.checksum) for entry in state.artifacts])
    assert hashes[0] == hashes[1]
