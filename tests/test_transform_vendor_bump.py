import json
import subprocess
from pathlib import Path

import pytest

from gorget.config.schema import ToolchainEntry, VendorBumpEntry, VendorBumpStep, VendorModule
from gorget.config.substitution import SubstitutionVars
from gorget.dependencies.update import (
    _STRATEGIES,
    _CargoPin,
    _GoPin,
    _MavenPin,
    _parse_constraint,
)
from gorget.exceptions import GorgetConfigError, GorgetTransientError
from gorget.pipeline.result import PipelineReport
from gorget.pipeline.source import SourceWorkspace
from gorget.pipeline.state import StageState
from gorget.transform.base import TransformContext
from gorget.transform.vendor_bump import VendorBumpHandler

_NPM = _STRATEGIES["npm"]
_PNPM = _STRATEGIES["pnpm"]
_YARN = _STRATEGIES["yarn"]


def _ok():
    return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")


def _fail(stderr="boom"):
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)


def make_ctx(work_dir, source_dir, toolchain=(), dry_run=False):
    return TransformContext(
        work_dir=work_dir,
        source=SourceWorkspace(path=source_dir),
        vars=SubstitutionVars(
            version="1.2.3", old_version=None, package="foo", spec_file="foo.spec"
        ),
        toolchain=list(toolchain),
        dry_run=dry_run,
        package_dir=work_dir,
    )


def make_state(work_dir):
    report = PipelineReport(package="foo", version="1.2.3", old_version=None, dry_run=False)
    return StageState(work_dir=work_dir, spec=None, report=report)


# --- Go ---


def test_go_pin_runs_edit_then_tidy(tmp_path, mocker):
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    entry = VendorBumpEntry(dependency="golang.org/x/net", version="0.23.0")
    _GoPin().apply(tmp_path, entry, [])
    assert mock_run.call_args_list[0].args[0] == [
        "go",
        "mod",
        "edit",
        "-require=golang.org/x/net@0.23.0",
    ]
    assert mock_run.call_args_list[1].args[0] == ["go", "mod", "tidy"]


def test_go_pin_edit_failure_raises(tmp_path, mocker):
    mocker.patch("gorget.dependencies.update.run", return_value=_fail("bad module"))
    entry = VendorBumpEntry(dependency="x", version="1.0.0")
    with pytest.raises(GorgetTransientError, match="bad module"):
        _GoPin().apply(tmp_path, entry, [])


def test_go_pin_tilde_prefix(tmp_path, mocker):
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    entry = VendorBumpEntry(dependency="golang.org/x/text", version="~0.39")
    _GoPin().apply(tmp_path, entry, [])
    assert mock_run.call_args_list[0].args[0] == [
        "go",
        "mod",
        "edit",
        "-require=golang.org/x/text@0.39",
    ]


# --- Maven ---


def test_maven_bump_updates_dependency_version(tmp_path, mocker):
    (tmp_path / "pom.xml").write_text(
        "<project><dependencies><dependency>"
        "<groupId>org.apache.commons</groupId><artifactId>commons-text</artifactId>"
        "<version>1.11.0</version></dependency></dependencies></project>"
    )
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    entry = VendorBumpEntry(dependency="org.apache.commons:commons-text", version="1.12.0")

    _MavenPin().apply(tmp_path, entry, [])

    assert mock_run.call_args.args[0] == [
        "mvn",
        "versions:use-dep-version",
        "-Dincludes=org.apache.commons:commons-text",
        "-DdepVersion=1.12.0",
        "-DforceVersion=true",
        "-DgenerateBackupPoms=false",
    ]


def test_maven_bump_requires_pom(tmp_path):
    entry = VendorBumpEntry(dependency="org.example:lib", version="1.0.0")
    with pytest.raises(GorgetConfigError, match="no pom.xml"):
        _MavenPin().apply(tmp_path, entry, [])


def test_maven_bump_requires_full_coordinates(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>")
    entry = VendorBumpEntry(dependency="lib", version="1.0.0")
    with pytest.raises(GorgetConfigError, match="groupId:artifactId"):
        _MavenPin().apply(tmp_path, entry, [])


def test_maven_bump_reports_command_failure(tmp_path, mocker):
    (tmp_path / "pom.xml").write_text(
        "<project><dependencies><dependency>"
        "<groupId>org.example</groupId><artifactId>lib</artifactId><version>0.9</version>"
        "</dependency></dependencies></project>"
    )
    mocker.patch("gorget.dependencies.update.run", return_value=_fail("plugin failed"))
    entry = VendorBumpEntry(dependency="org.example:lib", version="1.0.0")
    with pytest.raises(GorgetTransientError, match="plugin failed"):
        _MavenPin().apply(tmp_path, entry, [])


def test_maven_bump_manages_transitive_dependency(tmp_path, mocker):
    (tmp_path / "pom.xml").write_text(
        '<project xmlns="http://maven.apache.org/POM/4.0.0">'
        "<modelVersion>4.0.0</modelVersion>"
        "<groupId>org.example</groupId><artifactId>app</artifactId><version>1</version>"
        "</project>"
    )
    mock_run = mocker.patch("gorget.dependencies.update.run")

    _MavenPin().apply(
        tmp_path,
        VendorBumpEntry(dependency="org.example:transitive-lib", version="2.1.0"),
        [],
    )

    text = (tmp_path / "pom.xml").read_text()
    assert "<dependencyManagement>" in text
    assert "<groupId>org.example</groupId>" in text
    assert "<artifactId>transitive-lib</artifactId>" in text
    assert "<version>2.1.0</version>" in text
    mock_run.assert_not_called()


def test_maven_bump_updates_existing_dependency_management_entry(tmp_path, mocker):
    (tmp_path / "pom.xml").write_text(
        "<project><dependencyManagement><dependencies><dependency>"
        "<groupId>org.example</groupId><artifactId>lib</artifactId><version>1.0</version>"
        "</dependency></dependencies></dependencyManagement></project>"
    )
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())

    _MavenPin().apply(tmp_path, VendorBumpEntry(dependency="org.example:lib", version="2.0"), [])

    assert mock_run.call_args.args[0][0:2] == ["mvn", "versions:use-dep-version"]


# --- npm (direct + transitive via overrides) ---


def test_npm_direct_bumps_dependency_and_adds_override(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"left-pad": "^1.0.0"}}))
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _NPM.apply(tmp_path, VendorBumpEntry(dependency="left-pad", version="1.3.0"), [])

    data = json.loads((tmp_path / "package.json").read_text())
    # Direct declaration reconciled AND override added (forces every copy).
    assert data["dependencies"]["left-pad"] == ">=1.3.0"
    assert data["overrides"]["left-pad"] == ">=1.3.0"
    # Full install (not --package-lock-only) -- only a real resolve applies the
    # override to a pruned transitive.
    assert mock_run.call_args.args[0] == [
        "npm",
        "install",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    ]


def test_npm_transitive_only_adds_override_no_error(tmp_path, mocker):
    # Dependency is NOT a direct dep -- the common CVE case. Must not error;
    # forces it via overrides.
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"express": "^4.0.0"}}))
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _NPM.apply(tmp_path, VendorBumpEntry(dependency="minimist", version="1.2.6"), [])

    data = json.loads((tmp_path / "package.json").read_text())
    assert data["overrides"]["minimist"] == ">=1.2.6"
    assert "minimist" not in data.get("dependencies", {})  # not fabricated as direct


def test_npm_bump_preserves_nested_override(tmp_path, mocker):
    manifest = tmp_path / "package.json"
    manifest.write_text(json.dumps({"overrides": {"parent": {".": "1.0.0", "child": "2.0.0"}}}))
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())

    _NPM.apply(tmp_path, VendorBumpEntry(dependency="parent", version="1.1.0"), [])

    assert json.loads(manifest.read_text())["overrides"]["parent"] == {
        ".": ">=1.1.0",
        "child": "2.0.0",
    }


def test_npm_prunes_target_and_dependents_from_lock(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"react-router-dom": "^7"}}))
    (tmp_path / "package-lock.json").write_text(
        json.dumps(
            {
                "packages": {
                    "": {"name": "root"},
                    "mantine-ui": {
                        "dependencies": {"react-router-dom": "^7.17.0"}
                    },  # workspace root, keep
                    "node_modules/react-router": {"version": "7.17.0"},  # target -> prune
                    "node_modules/react-router-dom": {
                        "version": "7.17.0",
                        "dependencies": {"react-router": "7.17.0"},
                    },  # dependent -> prune
                    "node_modules/unrelated": {"version": "1.0.0"},  # keep
                }
            }
        )
    )
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _NPM.apply(tmp_path, VendorBumpEntry(dependency="react-router", version="~7.18"), [])

    pkgs = json.loads((tmp_path / "package-lock.json").read_text())["packages"]
    assert "node_modules/react-router" not in pkgs  # target pruned
    assert "node_modules/react-router-dom" not in pkgs  # dependent pruned
    assert "node_modules/unrelated" in pkgs  # untouched
    assert "mantine-ui" in pkgs and "" in pkgs  # roots never pruned


def test_npm_tilde_prefix(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.0.0"}}))
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _NPM.apply(tmp_path, VendorBumpEntry(dependency="lodash", version="~4.18"), [])
    data = json.loads((tmp_path / "package.json").read_text())
    assert data["dependencies"]["lodash"] == "~4.18"
    assert data["overrides"]["lodash"] == "~4.18"


def test_npm_removes_node_modules_after_install(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"x": "^1.0.0"}}))

    def _install(args, cwd=None):
        (tmp_path / "node_modules").mkdir(exist_ok=True)
        return _ok()

    mocker.patch("gorget.dependencies.update.run", side_effect=_install)
    _NPM.apply(tmp_path, VendorBumpEntry(dependency="x", version="1.0.0"), [])
    assert not (tmp_path / "node_modules").exists()


def test_npm_missing_package_json_raises(tmp_path):
    with pytest.raises(GorgetConfigError, match="no package.json"):
        _NPM.apply(tmp_path, VendorBumpEntry(dependency="x", version="1.0.0"), [])


def test_npm_install_failure_raises(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"x": "^1.0.0"}}))
    mocker.patch("gorget.dependencies.update.run", return_value=_fail("npm error"))
    with pytest.raises(GorgetTransientError, match="npm error"):
        _NPM.apply(tmp_path, VendorBumpEntry(dependency="x", version="1.0.0"), [])


# --- pnpm ---


def test_pnpm_writes_overrides_to_workspace_yaml(tmp_path, mocker):
    import yaml

    # pnpm v10+ ignores package.json's `pnpm` field -- overrides must land in
    # pnpm-workspace.yaml (created here if absent).
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"react": "^18.0.0"}}))
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _PNPM.apply(tmp_path, VendorBumpEntry(dependency="nanoid", version="3.3.8"), [])

    ws = yaml.safe_load((tmp_path / "pnpm-workspace.yaml").read_text())
    assert ws["overrides"]["nanoid"] == ">=3.3.8"
    # Not written to the ignored package.json `pnpm` field.
    assert "pnpm" not in json.loads((tmp_path / "package.json").read_text())
    assert mock_run.call_args.args[0][:2] == ["pnpm", "install"]
    assert "--lockfile-only" in mock_run.call_args.args[0]


def test_pnpm_merges_existing_workspace_yaml(tmp_path, mocker):
    import yaml

    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"react": "^18.0.0"}}))
    (tmp_path / "pnpm-workspace.yaml").write_text('packages:\n  - "mantine-ui"\n')
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _PNPM.apply(tmp_path, VendorBumpEntry(dependency="nanoid", version="3.3.8"), [])

    ws = yaml.safe_load((tmp_path / "pnpm-workspace.yaml").read_text())
    assert ws["packages"] == ["mantine-ui"]  # preserved
    assert ws["overrides"]["nanoid"] == ">=3.3.8"


# --- yarn (v1 vs Berry) ---


def test_yarn_v1_uses_resolutions_and_plain_install(tmp_path, mocker):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"react": "^17.0.0"}}))
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _YARN.apply(tmp_path, VendorBumpEntry(dependency="minimist", version="1.2.6"), [])

    data = json.loads((tmp_path / "package.json").read_text())
    assert data["resolutions"]["minimist"] == ">=1.2.6"
    assert mock_run.call_args.args[0] == ["yarn", "install"]


def test_yarn_berry_uses_update_lockfile_mode(tmp_path, mocker):
    (tmp_path / "package.json").write_text(
        json.dumps({"packageManager": "yarn@4.15.0", "dependencies": {"react": "^18.0.0"}})
    )
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _YARN.apply(tmp_path, VendorBumpEntry(dependency="minimist", version="1.2.6"), [])
    assert mock_run.call_args.args[0] == ["yarn", "install", "--mode", "update-lockfile"]


# --- cargo (direct in Cargo.toml, transitive via --precise) ---


def test_cargo_direct_bumps_toml_and_updates(tmp_path, mocker):
    (tmp_path / "Cargo.toml").write_text('[dependencies]\nserde = "1.0.0"\nlibc = "0.2.0"\n')
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _CargoPin().apply(tmp_path, VendorBumpEntry(dependency="serde", version="1.0.190"), [])

    text = (tmp_path / "Cargo.toml").read_text()
    assert 'serde = ">=1.0.190"' in text
    assert 'libc = "0.2.0"' in text  # untouched
    assert mock_run.call_args.args[0] == ["cargo", "update", "-p", "serde"]


def test_cargo_transitive_uses_precise(tmp_path, mocker):
    # Not a direct dependency in Cargo.toml -> pin exact version in the lockfile.
    (tmp_path / "Cargo.toml").write_text('[dependencies]\nlibc = "0.2.0"\n')
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _CargoPin().apply(tmp_path, VendorBumpEntry(dependency="smallvec", version="1.13.2"), [])
    assert mock_run.call_args.args[0] == [
        "cargo",
        "update",
        "-p",
        "smallvec",
        "--precise",
        "1.13.2",
    ]


def test_cargo_missing_toml_raises(tmp_path):
    with pytest.raises(GorgetConfigError, match="no Cargo.toml"):
        _CargoPin().apply(tmp_path, VendorBumpEntry(dependency="serde", version="1.0.0"), [])


def test_cargo_update_failure_raises(tmp_path, mocker):
    (tmp_path / "Cargo.toml").write_text('[dependencies]\nserde = "1.0.0"\n')
    mocker.patch("gorget.dependencies.update.run", return_value=_fail("cargo error"))
    with pytest.raises(GorgetTransientError, match="cargo error"):
        _CargoPin().apply(tmp_path, VendorBumpEntry(dependency="serde", version="1.0.190"), [])


# --- VendorBumpHandler ---


def test_handler_applies_pins_per_module(tmp_path, mocker):
    source_dir = tmp_path / "src"
    (source_dir / "server").mkdir(parents=True)
    (source_dir / "server" / "go.mod").write_text("module example\n")
    calls = 0

    def command(args, cwd=None, env=None):
        nonlocal calls
        calls += 1
        if args[:2] == ["go", "list"] and "-m" in args:
            version = "v1.0.0" if calls > 2 else "v0.1.0"
            return subprocess.CompletedProcess(args, 0, json.dumps({"Version": version}), "")
        if "edit" in args:
            (Path(cwd) / "go.mod").write_text("module example\nrequire x v1.0.0\n")
        return _ok()

    mock_run = mocker.patch("gorget.dependencies.update.run", side_effect=command)

    ctx = make_ctx(tmp_path / "work", source_dir=source_dir)
    state = make_state(tmp_path / "work")
    step = VendorBumpStep(
        ecosystem="go",
        pins=[VendorBumpEntry(dependency="x", version="1.0.0")],
        modules=[VendorModule(path="server")],
    )
    VendorBumpHandler().run(step, ctx, state)

    assert mock_run.call_args_list[0].kwargs["cwd"].name == "server"
    assert mock_run.call_args_list[0].kwargs["cwd"] != source_dir / "server"
    assert state.source.dirty is True
    bumped, = state.bumped_modules
    assert bumped.ecosystem == "go"
    assert bumped.path == state.source.path / "server"
    assert bumped.source_root == state.source.path
    assert bumped.use_vendor is True


def test_handler_dry_run_does_nothing(tmp_path, mocker):
    mock_run = mocker.patch("gorget.dependencies.update.run")
    ctx = make_ctx(tmp_path / "work", source_dir=None, dry_run=True)
    state = make_state(tmp_path / "work")
    step = VendorBumpStep(ecosystem="go", pins=[VendorBumpEntry(dependency="x", version="1.0.0")])
    VendorBumpHandler().run(step, ctx, state)
    mock_run.assert_not_called()


# --- Skip-if-satisfied ---


def test_handler_skips_when_version_already_satisfies_minimum(tmp_path, mocker):
    source = tmp_path / "src"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.17.21"}}))
    (source / "package-lock.json").write_text(
        json.dumps({"packages": {"node_modules/lodash": {"version": "4.18.0"}}})
    )
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    step = VendorBumpStep(
        ecosystem="npm",
        pins=[VendorBumpEntry(dependency="lodash", version="4.17.21")],
        modules=[VendorModule(path=".")],
    )
    VendorBumpHandler().run(step, make_ctx(tmp_path, source), make_state(tmp_path))
    mock_run.assert_not_called()


def test_handler_skips_when_version_matches_prefix(tmp_path, mocker):
    source = tmp_path / "src"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.18.0"}}))
    (source / "package-lock.json").write_text(
        json.dumps({"packages": {"node_modules/lodash": {"version": "4.18.2"}}})
    )
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    step = VendorBumpStep(
        ecosystem="npm",
        pins=[VendorBumpEntry(dependency="lodash", version="~4.18")],
        modules=[VendorModule(path=".")],
    )
    VendorBumpHandler().run(step, make_ctx(tmp_path, source), make_state(tmp_path))
    mock_run.assert_not_called()


def test_handler_applies_when_version_does_not_satisfy(tmp_path, mocker):
    source = tmp_path / "src"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.17.0"}}))
    lock = source / "package-lock.json"
    lock.write_text(json.dumps({"packages": {"node_modules/lodash": {"version": "4.17.0"}}}))

    # Simulate `npm install` updating the lockfile to the bumped version, so the
    # post-apply verification sees the new version.
    def _install(args, cwd=None):
        (Path(cwd) / "package-lock.json").write_text(
            json.dumps({"packages": {"node_modules/lodash": {"version": "4.18.0"}}})
        )
        return _ok()

    mock_run = mocker.patch("gorget.dependencies.update.run", side_effect=_install)
    step = VendorBumpStep(
        ecosystem="npm",
        pins=[VendorBumpEntry(dependency="lodash", version="4.18.0")],
        modules=[VendorModule(path=".")],
    )
    VendorBumpHandler().run(step, make_ctx(tmp_path, source), make_state(tmp_path))
    mock_run.assert_called_once()


# --- Post-apply verification ---


def test_handler_raises_when_dependency_absent_after_bump(tmp_path, mocker):
    source = tmp_path / "src"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"dependencies": {"express": "^4.0.0"}}))
    (source / "package-lock.json").write_text(json.dumps({"packages": {}}))  # dep never appears
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    step = VendorBumpStep(
        ecosystem="npm",
        pins=[VendorBumpEntry(dependency="not-in-tree", version="1.0.0")],
        modules=[VendorModule(path=".")],
    )
    with pytest.raises(GorgetConfigError, match="not present in the dependency tree"):
        VendorBumpHandler().run(step, make_ctx(tmp_path, source), make_state(tmp_path))


def test_handler_raises_when_bump_did_not_take(tmp_path, mocker):
    # Lockfile still shows the old version after install (e.g. npm too old to
    # honor overrides) -> the tool must fail loudly, not ship a vulnerable dep.
    source = tmp_path / "src"
    source.mkdir()
    (source / "package.json").write_text(json.dumps({"dependencies": {"minimist": "^1.2.0"}}))
    lock = source / "package-lock.json"
    lock.write_text(json.dumps({"packages": {"node_modules/minimist": {"version": "1.2.0"}}}))

    # Simulate npm reinstalling the OLD version (override not honored): the
    # handler must fail closed on the version, not silently pass.
    def _install(args, cwd=None):
        (Path(cwd) / "package-lock.json").write_text(
            json.dumps({"packages": {"node_modules/minimist": {"version": "1.2.0"}}})
        )
        return _ok()

    mocker.patch("gorget.dependencies.update.run", side_effect=_install)
    step = VendorBumpStep(
        ecosystem="npm",
        pins=[VendorBumpEntry(dependency="minimist", version="1.2.6")],
        modules=[VendorModule(path=".")],
    )
    with pytest.raises(GorgetTransientError, match="does not satisfy"):
        VendorBumpHandler().run(step, make_ctx(tmp_path, source), make_state(tmp_path))


# --- _parse_constraint ---


def test_parse_constraint_plain_version():
    assert _parse_constraint("0.39.0") == ("minimum", "0.39.0")


def test_parse_constraint_tilde_prefix():
    assert _parse_constraint("~4.18") == ("prefix", "4.18")


def test_toolchain_param_does_not_change_command(tmp_path, mocker):
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    entry = VendorBumpEntry(dependency="golang.org/x/net", version="0.23.0")
    _GoPin().apply(tmp_path, entry, [ToolchainEntry(name="go", version="1.22.0")])
    assert mock_run.call_args_list[0].args[0][:3] == ["go", "mod", "edit"]


def test_go_pins_are_applied_before_one_tidy(tmp_path, mocker):
    mock_run = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    pins = [
        VendorBumpEntry(dependency="example.org/a", version="v1.2.0"),
        VendorBumpEntry(dependency="example.org/b", version="v1.3.0"),
    ]
    _GoPin().apply_many(tmp_path, pins, [])
    assert mock_run.call_args_list[0].args[0] == [
        "go",
        "mod",
        "edit",
        "-require=example.org/a@v1.2.0",
        "-require=example.org/b@v1.3.0",
    ]
    assert mock_run.call_args_list[1].args[0] == ["go", "mod", "tidy"]
    assert mock_run.call_count == 2


def test_yarn_global_pin_removes_older_parent_and_descriptor_resolutions(tmp_path, mocker):
    manifest = tmp_path / "package.json"
    manifest.write_text(
        json.dumps(
            {
                "packageManager": "yarn@4.0.0",
                "resolutions": {"foo@npm:^1": "1.0.0", "parent/foo": "1.0.0", "other": "2.0.0"},
            }
        )
    )
    mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _YARN.apply(tmp_path, VendorBumpEntry(dependency="foo", version="2.0.0"), [])
    assert json.loads(manifest.read_text())["resolutions"] == {"foo": ">=2.0.0", "other": "2.0.0"}


def test_go_workspace_member_is_checked_without_workspace_mvs(tmp_path, mocker):
    source = tmp_path / "src"
    member = source / "apps/member"
    member.mkdir(parents=True)
    calls = []
    updated = False

    def fake_run(args, cwd=None, env=None):
        nonlocal updated
        calls.append((args, cwd, env))
        if args[:2] == ["go", "list"] and "-m" in args:
            version = "v2.0.0" if updated else "v1.0.0"
            return subprocess.CompletedProcess(args, 0, json.dumps({"Version": version}), "")
        if args[:3] == ["go", "mod", "tidy"]:
            updated = True
        return _ok()

    mocker.patch("gorget.dependencies.update.run", side_effect=fake_run)
    step = VendorBumpStep(
        ecosystem="go",
        modules=[VendorModule(path="apps/member")],
        pins=[VendorBumpEntry(dependency="example.org/a", version="v2.0.0")],
    )
    state = make_state(tmp_path)
    VendorBumpHandler().run(step, make_ctx(tmp_path, source), state)
    queries = [call for call in calls if call[0][:2] == ["go", "list"] and "-m" in call[0]]
    assert len(queries) == 2
    assert all(
        cwd.parts[-2:] == ("apps", "member") and env == {"GOWORK": "off"} for _, cwd, env in queries
    )
    assert any(args[:3] == ["go", "mod", "edit"] for args, _, _ in calls)


def test_yarn_bump_keeps_install_state_outside_source(tmp_path, mocker):
    from pathlib import Path

    (tmp_path / "package.json").write_text('{"packageManager":"yarn@4.0.0"}')
    state_paths = []

    def install(args, cwd=None, env=None):
        state_path = Path(env["YARN_INSTALL_STATE_PATH"])
        assert not state_path.is_relative_to(tmp_path)
        state_path.write_bytes(b"absolute cache paths and generated state")
        state_paths.append(state_path)
        return _ok()

    mocker.patch("gorget.dependencies.update.run", side_effect=install)
    _YARN.apply(tmp_path, VendorBumpEntry(dependency="foo", version="2.0.0"), [])
    assert not state_paths[0].exists()
    assert not (tmp_path / ".yarn/install-state.gz").exists()


@pytest.mark.parametrize("ecosystem", ["npm", "pnpm", "yarn"])
def test_node_pin_set_resolves_once_after_all_manifest_edits(tmp_path, mocker, ecosystem):
    import yaml

    from gorget.dependencies.update import _STRATEGIES

    (tmp_path / "package.json").write_text('{"dependencies":{"foo":"1","bar":"1"}}')

    def resolve(args, cwd=None, env=None):
        manifest = json.loads((tmp_path / "package.json").read_text())
        assert manifest["dependencies"] == {"foo": ">=2.0.0", "bar": ">=3.0.0"}
        if ecosystem == "pnpm":
            overrides = yaml.safe_load((tmp_path / "pnpm-workspace.yaml").read_text())["overrides"]
        else:
            overrides = manifest["resolutions" if ecosystem == "yarn" else "overrides"]
        assert overrides == {"foo": ">=2.0.0", "bar": ">=3.0.0"}
        return _ok()

    runner = mocker.patch("gorget.dependencies.update.run", side_effect=resolve)
    _STRATEGIES[ecosystem].apply_many(
        tmp_path,
        [
            VendorBumpEntry(dependency="foo", version="2.0.0"),
            VendorBumpEntry(dependency="bar", version="3.0.0"),
        ],
        [],
    )
    assert runner.call_count == 1


def test_yarn_range_target_expands_all_matching_descriptors(tmp_path):
    from gorget.dependencies import DependencyCopy, DependencyInventory
    from gorget.dependencies.update import _yarn_branch_pins

    (tmp_path / "package.json").write_text(json.dumps({
        "resolutions": {"joi@npm:^17.11.0": "17.13.8"},
    }))
    inventory = DependencyInventory("yarn", tmp_path, (
        DependencyCopy("joi", "17.13.8", "joi@npm:17.13.8, joi@npm:^17.12.0"),
        DependencyCopy("joi", "18.2.1", "joi@npm:^18.2.1"),
    ))
    pins = _yarn_branch_pins(
        [VendorBumpEntry(dependency="joi@^17", version="~17.13.9")], inventory, tmp_path,
    )
    assert {pin.selector for pin in pins} == {
        "joi@npm:17.13.8", "joi@npm:^17.12.0", "joi@npm:^17.11.0",
    }
    assert all(pin.dependency == "joi" for pin in pins)
    manifest = tmp_path / "package.json"
    for pin in pins:
        _YARN._edit(tmp_path, pin)
    assert json.loads(manifest.read_text())["resolutions"] == {
        "joi@npm:17.13.8": "~17.13.9 ^17",
        "joi@npm:^17.12.0": "~17.13.9 ^17",
        "joi@npm:^17.11.0": "~17.13.9 ^17",
    }


def test_yarn_range_target_for_scoped_package_and_absent_branch(tmp_path):
    from gorget.dependencies import DependencyCopy, DependencyInventory
    from gorget.dependencies.update import _yarn_branch_pins

    (tmp_path / "package.json").write_text("{}")
    inventory = DependencyInventory("yarn", tmp_path, (
        DependencyCopy("@scope/lib", "2.1.0", "@scope/lib@npm:^2"),
    ))
    pins = _yarn_branch_pins([
        VendorBumpEntry(dependency="@scope/lib@^2", version="2.2.0"),
        VendorBumpEntry(dependency="@scope/lib@^1", version="1.9.0"),
    ], inventory, tmp_path)
    assert len(pins) == 1
    assert pins[0].dependency == "@scope/lib"
    assert pins[0].selector == "@scope/lib@npm:^2"


def test_yarn_range_target_rejects_out_of_branch_version(tmp_path):
    from gorget.dependencies import DependencyInventory
    from gorget.dependencies.update import _yarn_branch_pins

    (tmp_path / "package.json").write_text("{}")
    with pytest.raises(GorgetConfigError, match="outside"):
        _yarn_branch_pins(
            [VendorBumpEntry(dependency="joi@^17", version="18.3.1")],
            DependencyInventory("yarn", tmp_path, ()), tmp_path,
        )


@pytest.mark.parametrize("dependency,minimum,current", [
    ("github.com/getkin/kin-openapi", "v0.149.0", "v0.151.0"),
    ("github.com/klauspost/compress", "v1.20.2", "v1.21.0"),
])
def test_grafana_go_security_floors_preserve_newer_upstream_versions(
    tmp_path, mocker, dependency, minimum, current,
):
    source = tmp_path / "src"
    source.mkdir()
    original = f"module grafana.example\n\nrequire {dependency} {current}\n"
    (source / "go.mod").write_text(original)

    def query(args, cwd=None, env=None):
        assert args == ["go", "list", "-mod=readonly", "-m", "-json", dependency]
        return subprocess.CompletedProcess(args, 0, json.dumps({"Version": current}), "")

    runner = mocker.patch("gorget.dependencies.update.run", side_effect=query)
    state = make_state(tmp_path)
    VendorBumpHandler().run(
        VendorBumpStep(ecosystem="go", pins=[
            VendorBumpEntry(dependency=dependency, version=minimum),
        ]), make_ctx(tmp_path, source), state,
    )
    runner.assert_called_once()
    assert (source / "go.mod").read_text() == original
    assert state.source.dirty is False


@pytest.mark.parametrize("ecosystem", ["npm", "pnpm"])
def test_js_range_target_preserves_other_majors(tmp_path, mocker, ecosystem):
    import yaml

    from gorget.dependencies.update import update_dependencies

    (tmp_path / "package.json").write_text('{"dependencies":{"parent":"1.0.0"}}')
    def lock(version):
        if ecosystem == "npm":
            return json.dumps({"packages": {
                "node_modules/nanoid": {"version": version},
                "node_modules/other/node_modules/nanoid": {"version": "5.1.0"},
            }})
        return yaml.safe_dump({"snapshots": {f"nanoid@{version}": {}, "nanoid@5.1.0": {}}})
    filename = "package-lock.json" if ecosystem == "npm" else "pnpm-lock.yaml"
    (tmp_path / filename).write_text(lock("3.3.8"))

    def resolve(args, **kwargs):
        if ecosystem == "npm":
            data = json.loads((tmp_path / "package.json").read_text())
            # The unrelated branch stays locked during targeted pruning.
            pruned = json.loads((tmp_path / filename).read_text())["packages"]
            assert pruned == {"node_modules/other/node_modules/nanoid": {"version": "5.1.0"}}
        else:
            data = yaml.safe_load((tmp_path / "pnpm-workspace.yaml").read_text())
        assert data["overrides"] == {"nanoid@^3": "~3.3.12 ^3"}
        (tmp_path / filename).write_text(lock("3.3.12"))
        return _ok()

    runner = mocker.patch("gorget.dependencies.update.run", side_effect=resolve)
    update_dependencies(ecosystem, tmp_path, [
        VendorBumpEntry(dependency="nanoid@^3", version="~3.3.12"),
    ])
    runner.assert_called_once()
    assert "5.1.0" in (tmp_path / filename).read_text()


@pytest.mark.parametrize("direct,expected", [("3.3.8", "~3.3.12 ^3"), ("5.1.0", "5.1.0")])
def test_npm_range_override_reconciles_only_a_matching_direct_dependency(
    tmp_path, direct, expected,
):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"nanoid": direct}}))
    (tmp_path / "package-lock.json").write_text(json.dumps({
        "packages": {"node_modules/nanoid": {"version": direct}},
    }))
    _NPM._edit(tmp_path, VendorBumpEntry(dependency="nanoid@^3", version="~3.3.12"))
    data = json.loads((tmp_path / "package.json").read_text())
    assert data["dependencies"]["nanoid"] == expected
    assert data["overrides"] == {"nanoid@^3": "~3.3.12 ^3"}


def test_npm_range_override_prunes_registry_copy_and_keeps_workspace_link(tmp_path):
    manifest = tmp_path / "package.json"
    manifest.write_text(json.dumps({
        "dependencies": {"nanoid": "^5"},
        "overrides": {"parent": "1.0.0"},
    }))
    lockfile = tmp_path / "package-lock.json"
    packages = {
        "packages/nanoid": {"version": "5.1.0"},
        "node_modules/nanoid": {"resolved": "packages/nanoid", "link": True},
        "node_modules/parent": {"version": "1.0.0", "dependencies": {"nanoid": "^3"}},
        "node_modules/parent/node_modules/nanoid": {"version": "3.3.8"},
    }
    lockfile.write_text(json.dumps({"packages": packages}))

    _NPM._edit(tmp_path, VendorBumpEntry(dependency="nanoid@^3", version="~3.3.12"))

    data = json.loads(manifest.read_text())
    assert data["dependencies"] == {"nanoid": "^5"}
    assert data["overrides"] == {"parent": {".": "1.0.0", "nanoid@^3": "~3.3.12 ^3"}}
    assert json.loads(lockfile.read_text())["packages"] == {
        key: packages[key] for key in ("packages/nanoid", "node_modules/nanoid")
    }



def test_maven_bump_updates_shared_version_property_instead_of_a_literal(tmp_path, mocker):
    (tmp_path / "pom.xml").write_text(
        '<project><properties><asmVersion>9.9.1</asmVersion></properties>'
        '<dependencyManagement><dependencies><dependency>'
        '<groupId>org.ow2.asm</groupId><artifactId>asm</artifactId>'
        '<version>${asmVersion}</version></dependency></dependencies></dependencyManagement>'
        '</project>'
    )
    runner = mocker.patch("gorget.dependencies.update.run", return_value=_ok())
    _MavenPin().apply(tmp_path, VendorBumpEntry(dependency="org.ow2.asm:asm", version="9.11.1"), [])
    assert runner.call_args.args[0] == [
        "mvn", "-N", "versions:set-property", "-Dproperty=asmVersion",
        "-DnewVersion=9.11.1", "-DgenerateBackupPoms=false",
    ]


def test_cargo_workspace_bump_persists_member_and_shared_requirements(tmp_path, mocker):
    source = tmp_path / "src"
    source.mkdir()
    root = ('[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/excluded"]\n'
            '[workspace.dependencies]\n# Keep shared features\n'
            'russh = { version = "0.62", features = ["ring"] }\n')
    (source / "Cargo.toml").write_text(root)
    for name in ("a", "b", "excluded"):
        member = source / "crates" / name
        member.mkdir(parents=True)
        (member / "Cargo.toml").write_text('[dependencies]\nrussh = "0.62" # security target\n')
    inherited = source / "crates" / "inherited"
    inherited.mkdir()
    (inherited / "Cargo.toml").write_text('[dependencies]\nrussh = { workspace = true }\n')
    def lock(version):
        return f'[[package]]\nname = "russh"\nversion = "{version}"\n'
    (source / "Cargo.lock").write_text(lock("0.62.0"))

    def resolve(args, cwd=None, **kwargs):
        assert args == ["cargo", "update", "-p", "russh"]
        (cwd / "Cargo.lock").write_text(lock("0.63.3"))
        return _ok()

    mocker.patch("gorget.dependencies.update.run", side_effect=resolve)
    state = make_state(tmp_path)
    VendorBumpHandler().run(VendorBumpStep(ecosystem="cargo", pins=[
        VendorBumpEntry(dependency="russh", version="~0.63.3"),
    ]), make_ctx(tmp_path, source), state)
    tree = state.source.path
    assert tree is not None
    assert 'version = "~0.63.3", features = ["ring"]' in (tree / "Cargo.toml").read_text()
    for name in ("a", "b"):
        assert 'russh = "~0.63.3" # security target' in (
            tree / "crates" / name / "Cargo.toml"
        ).read_text()
    assert 'russh = "0.62"' in (tree / "crates/excluded/Cargo.toml").read_text()
    assert 'workspace = true' in (tree / "crates/inherited/Cargo.toml").read_text()
    assert state.source.dirty



def test_cargo_metadata_dependency_uses_transitive_update_and_preserves_manifest(tmp_path, mocker):
    manifest = tmp_path / "Cargo.toml"
    original = (
        '[package.metadata.tool.dependencies]\nsmallvec = "tool-specific"\n'
        '[workspace.metadata.tool.dependencies]\nsmallvec = "workspace-specific"\n'
    )
    manifest.write_text(original)
    runner = mocker.patch("gorget.dependencies.update.run", return_value=_ok())

    _CargoPin().apply(tmp_path, VendorBumpEntry(dependency="smallvec", version="1.13.2"), [])

    assert manifest.read_text() == original
    assert runner.call_args.args[0] == ["cargo", "update", "-p", "smallvec", "--precise", "1.13.2"]


def test_cargo_renamed_target_dependency_keeps_features_and_local_sources(tmp_path):
    from gorget.dependencies.cargo_updates import bump_cargo_requirements

    (tmp_path / "Cargo.toml").write_text(
        '[target.\'cfg(unix)\'.dependencies]\n'
        'ssh = { package = "russh", version = "0.62", features = ["ring"] }\n'
        '[dev-dependencies]\n'
        'russh = { path = "local-russh", version = "0.62" }\n'
    )
    assert bump_cargo_requirements(tmp_path, "russh", "~0.63.3")
    text = (tmp_path / "Cargo.toml").read_text()
    assert 'package = "russh", version = "~0.63.3", features = ["ring"]' in text
    assert 'path = "local-russh", version = "0.62"' in text



@pytest.mark.parametrize("declared,expected", [
    (None, "pnpm@11.28.11"),
    ("pnpm@12.1.0", "pnpm@12.1.0"),
    ("pnpm@12.1.0+sha512.abc", "pnpm@12.1.0+sha512.abc"),
])
def test_pnpm_fallback_manager_is_recorded_without_overriding_upstream(
    tmp_path, mocker, declared, expected,
):
    source = tmp_path / "src"
    source.mkdir()
    data = {"name": "application"}
    if declared:
        data["packageManager"] = declared
    original = json.dumps(data)
    (source / "package.json").write_text(original)
    (source / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    state = make_state(tmp_path)
    runner = mocker.patch("gorget.dependencies.update.run")
    VendorBumpHandler().run(VendorBumpStep(
        ecosystem="pnpm", package_manager_version="11.28.11",
        pins=[VendorBumpEntry(dependency="absent@^1", version="~1.2.3")],
    ), make_ctx(tmp_path, source), state)
    assert state.source.path is not None
    manifest = (state.source.path / "package.json").read_text()
    assert json.loads(manifest)["packageManager"] == expected
    if declared:
        assert manifest == original
    runner.assert_not_called()  # An absent dependency branch remains absent.
