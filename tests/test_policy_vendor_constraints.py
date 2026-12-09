import json
import subprocess

import pytest

from gorget.config.loader import parse_pipeline_spec
from gorget.config.schema import VendorConstraintEntry, VendorModule, VendorStep
from gorget.exceptions import GorgetConfigError, GorgetTransientError
from gorget.policy.base import VendoredModule
from gorget.policy.vendor_constraints import check_vendor_constraints
from gorget.transform.vendor.base import resolve_vendored_modules


def _ok(stdout=""):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")


def _fail(stderr="not found"):
    return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr=stderr)


def make_entry(
    package="golang.org/x/crypto", ecosystem="go", version="0.31.0", reason="CVE fix"
):
    return VendorConstraintEntry(
        package=package, ecosystem=ecosystem, version=version, reason=reason
    )


# --- Go ---


def test_go_constraint_passes(tmp_path, mocker):
    mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_ok(json.dumps({"Path": "golang.org/x/crypto", "Version": "v0.31.0"})),
    )
    entry = make_entry()
    modules = [VendoredModule(ecosystem="go", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "passed"
    assert "golang.org/x/crypto@v0.31.0" in results[0].reason


def test_go_constraint_fails_when_below_minimum(tmp_path, mocker):
    mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_ok(json.dumps({"Path": "golang.org/x/crypto", "Version": "v0.30.0"})),
    )
    entry = make_entry()
    modules = [VendoredModule(ecosystem="go", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"
    assert "0.30.0" in results[0].reason
    assert "0.31.0" in results[0].reason


def test_go_constraint_fails_when_not_found(tmp_path, mocker):
    mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_fail("go: module golang.org/x/crypto: not a known dependency"),
    )
    entry = make_entry()
    modules = [VendoredModule(ecosystem="go", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"
    assert "not found" in results[0].reason


def test_go_constraint_checks_same_module_replacement_version(tmp_path, mocker):
    package = "golang.org/x/crypto"
    module = {
        "Path": package,
        "Version": "v0.31.0",
        "Replace": {"Path": package, "Version": "v0.30.0"},
    }
    mocker.patch("gorget.policy.vendor_constraints.run", return_value=_ok(json.dumps(module)))

    modules = [VendoredModule(ecosystem="go", path=tmp_path)]
    result, = check_vendor_constraints([make_entry()], modules)

    assert result.status == "failed"
    assert "v0.30.0" in result.reason


@pytest.mark.parametrize("replacement", [
    {"Path": "../local"},
    {"Path": "example.org/crypto-fork", "Version": "v0.31.0"},
])
def test_go_constraint_rejects_unverifiable_replacement(tmp_path, mocker, replacement):
    module = {"Path": "golang.org/x/crypto", "Version": "v0.31.0", "Replace": replacement}
    mocker.patch("gorget.policy.vendor_constraints.run", return_value=_ok(json.dumps(module)))

    with pytest.raises(GorgetConfigError, match="cannot verify.*replacement"):
        check_vendor_constraints([make_entry()], [VendoredModule(ecosystem="go", path=tmp_path)])


# --- npm ---


def test_npm_constraint_passes(tmp_path):
    pkg_dir = tmp_path / "node_modules" / "sanitize-html"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(json.dumps({"version": "2.17.5"}))
    entry = make_entry(package="sanitize-html", ecosystem="npm", version="2.17.5")
    modules = [VendoredModule(ecosystem="npm", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "passed"


def test_npm_constraint_fails_when_below_minimum(tmp_path):
    pkg_dir = tmp_path / "node_modules" / "sanitize-html"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(json.dumps({"version": "2.16.0"}))
    entry = make_entry(package="sanitize-html", ecosystem="npm", version="2.17.5")
    modules = [VendoredModule(ecosystem="npm", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"


def test_npm_constraint_handles_scoped_package(tmp_path):
    pkg_dir = tmp_path / "node_modules" / "@scope" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(json.dumps({"version": "1.0.0"}))
    entry = make_entry(package="@scope/pkg", ecosystem="npm", version="1.0.0")
    modules = [VendoredModule(ecosystem="npm", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "passed"


def test_npm_constraint_fails_when_not_found(tmp_path):
    entry = make_entry(package="sanitize-html", ecosystem="npm", version="2.17.5")
    modules = [VendoredModule(ecosystem="npm", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"
    assert "not found" in results[0].reason


# --- Cargo ---


def test_cargo_constraint_passes(tmp_path):
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "tokio"\nversion = "1.38.1"\n'
    )
    entry = make_entry(package="tokio", ecosystem="cargo", version="1.38.1")
    modules = [VendoredModule(ecosystem="cargo", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "passed"


def test_cargo_constraint_fails_when_below_minimum(tmp_path):
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "tokio"\nversion = "1.30.0"\n'
    )
    entry = make_entry(package="tokio", ecosystem="cargo", version="1.38.1")
    modules = [VendoredModule(ecosystem="cargo", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"


def test_cargo_constraint_checks_lowest_of_multiple_resolved_versions(tmp_path):
    (tmp_path / "Cargo.lock").write_text(
        '[[package]]\nname = "tokio"\nversion = "1.20.0"\n\n'
        '[[package]]\nname = "tokio"\nversion = "1.38.1"\n'
    )
    entry = make_entry(package="tokio", ecosystem="cargo", version="1.38.1")
    modules = [VendoredModule(ecosystem="cargo", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"


def test_cargo_constraint_fails_when_not_found(tmp_path):
    (tmp_path / "Cargo.lock").write_text('[[package]]\nname = "other"\nversion = "1.0.0"\n')
    entry = make_entry(package="tokio", ecosystem="cargo", version="1.0.0")
    modules = [VendoredModule(ecosystem="cargo", path=tmp_path)]
    results = check_vendor_constraints([entry], modules)
    assert results[0].status == "failed"


def test_shared_policy_floor_checks_only_the_declared_module(tmp_path):
    (tmp_path / "deps.yaml").write_text(
        "cargo: [{dependency: tokio, version: '1.38.1', module: server}]\n"
    )
    spec = parse_pipeline_spec(
        {"policy": {"vendor-constraints": {"deps": "deps.yaml"}}}, config_dir=tmp_path
    )
    vendor = VendorStep(
        ecosystem="cargo", modules=[VendorModule(path="./server/"), VendorModule(path=".")]
    )
    modules = list(resolve_vendored_modules(vendor, tmp_path))
    for path, version in ((tmp_path, "1.40.0"), (tmp_path / "server", "1.30.0")):
        path.mkdir(exist_ok=True)
        (path / "Cargo.lock").write_text(f'[[package]]\nname = "tokio"\nversion = "{version}"\n')

    constraints = spec.policy.vendor_constraints
    assert [r.status for r in check_vendor_constraints(constraints, modules)] == ["failed"]
    with pytest.raises(GorgetConfigError, match="module 'server'"):
        check_vendor_constraints(constraints, modules[1:])

    inline = make_entry(package="tokio", ecosystem="cargo", version="1.38.1")
    assert [r.status for r in check_vendor_constraints([inline], modules)] == ["failed", "passed"]


# --- Maven ---


def test_maven_constraint_passes(tmp_path, mocker):
    mock_run = mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_ok("[INFO] +- org.apache.commons:commons-text:jar:1.12.0:compile\n"),
    )
    entry = make_entry(
        package="org.apache.commons:commons-text", ecosystem="maven", version="1.12.0"
    )
    results = check_vendor_constraints(
        [entry], [VendoredModule(ecosystem="maven", path=tmp_path)]
    )
    assert results[0].status == "passed"
    assert mock_run.call_args.args[0] == [
        "mvn",
        "dependency:tree",
        "-Dincludes=org.apache.commons:commons-text",
        "-DoutputType=text",
    ]


def test_maven_constraint_uses_vendor_repository_offline(tmp_path, mocker):
    (tmp_path / "vendor").mkdir()
    mock_run = mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_ok("[INFO] \\- org.example:lib:jar:2.0.0:runtime\n"),
    )
    entry = make_entry(package="org.example:lib", ecosystem="maven", version="2.0.0")
    results = check_vendor_constraints(
        [entry], [VendoredModule(ecosystem="maven", path=tmp_path)]
    )
    assert results[0].status == "passed"
    assert mock_run.call_args.args[0][:3] == [
        "mvn",
        "-o",
        f"-Dmaven.repo.local={tmp_path / 'vendor'}",
    ]


def test_maven_constraint_fails_when_not_found(tmp_path, mocker):
    mocker.patch("gorget.policy.vendor_constraints.run", return_value=_ok("[INFO] BUILD SUCCESS"))
    entry = make_entry(package="org.example:lib", ecosystem="maven", version="1.0.0")
    results = check_vendor_constraints(
        [entry], [VendoredModule(ecosystem="maven", path=tmp_path)]
    )
    assert results[0].status == "failed"


# --- module discovery / dispatch ---


def test_no_matching_ecosystem_module_raises_config_error(tmp_path):
    entry = make_entry(ecosystem="npm")
    modules = [VendoredModule(ecosystem="go", path=tmp_path)]
    with pytest.raises(GorgetConfigError, match="npm"):
        check_vendor_constraints([entry], modules)


def test_checks_across_all_modules_for_ecosystem(tmp_path, mocker):
    mocker.patch(
        "gorget.policy.vendor_constraints.run",
        side_effect=[_ok(json.dumps({"Version": v})) for v in ("v0.31.0", "v0.20.0")],
    )
    entry = make_entry()
    modules = [
        VendoredModule(ecosystem="go", path=tmp_path / "server"),
        VendoredModule(ecosystem="go", path=tmp_path / "etcdctl"),
    ]
    results = check_vendor_constraints([entry], modules)
    assert len(results) == 2
    assert results[0].status == "passed"
    assert results[1].status == "failed"


def test_unscoped_floor_checks_bumped_only_modules_and_prefers_vendored_output(tmp_path):
    modules = {}
    for name, version in (
        ("vendored", "2.17.5"),
        ("stale-bump", "2.16.0"),
        ("bumped-only", "2.16.0"),
    ):
        module_dir = tmp_path / name
        package_dir = module_dir / "node_modules" / "sanitize-html"
        package_dir.mkdir(parents=True)
        (package_dir / "package.json").write_text(
            json.dumps({"name": "sanitize-html", "version": version})
        )
        modules[name] = module_dir

    entry = make_entry(package="sanitize-html", ecosystem="npm", version="2.17.5")
    source_a, source_b = tmp_path / "source-a", tmp_path / "source-b"
    vendored = [
        VendoredModule(
            ecosystem="npm",
            path=modules["vendored"],
            relative_path="app",
            source_root=source_b,
        )
    ]
    bumped = [
        VendoredModule(
            ecosystem="npm",
            path=modules["stale-bump"],
            relative_path="app",
            source_root=source_b,
        ),
        VendoredModule(
            ecosystem="npm",
            path=modules["bumped-only"],
            relative_path="app",
            source_root=source_a,
        ),
    ]

    results = check_vendor_constraints([entry], vendored, bumped)

    assert [result.status for result in results] == ["passed", "failed"]
    assert "module 'app'" in results[0].reason
    assert str(modules["bumped-only"]) in results[1].reason


def test_bumped_go_constraint_uses_default_build_mode(tmp_path, mocker):
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.14\n")
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "modules.txt").write_text("stale vendoring\n")
    mock_run = mocker.patch(
        "gorget.policy.vendor_constraints.run",
        return_value=_fail("go: inconsistent vendoring"),
    )
    module = VendoredModule(
        ecosystem="go", path=tmp_path, use_workspace=False, use_vendor=True,
    )

    with pytest.raises(GorgetTransientError, match="inconsistent vendoring"):
        check_vendor_constraints([make_entry()], [], [module])

    assert "-mod=readonly" not in mock_run.call_args.args[0]


def test_npm_constraint_rejects_old_nested_copy(tmp_path):
    import json

    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": {
        "node_modules/foo": {"version": "2.0.0"},
        "node_modules/parent/node_modules/foo": {"version": "1.0.0"}}}))
    entry = make_entry(package="foo", ecosystem="npm", version="2.0.0")
    results = check_vendor_constraints([entry], [VendoredModule(ecosystem="npm", path=tmp_path)])
    assert results[0].status == "failed"


def test_pnpm_constraint_rejects_old_snapshot(tmp_path):
    (tmp_path / "pnpm-lock.yaml").write_text("snapshots:\n  foo@2.0.0: {}\n  foo@1.0.0: {}\n")
    entry = make_entry(package="foo", ecosystem="pnpm", version="2.0.0")
    results = check_vendor_constraints([entry], [VendoredModule(ecosystem="pnpm", path=tmp_path)])
    assert results[0].status == "failed"


@pytest.mark.parametrize(
    ("versions", "expected"),
    [
        (["1.2.1", "0.9.0", "2.0.0"], "passed"),
        (["1.2.1", "1.1.0", "2.0.0"], "failed"),
        (["2.0.0"], "passed"),
    ],
)
def test_shared_javascript_floor_checks_only_the_selected_branch(tmp_path, versions, expected):
    (tmp_path / "deps.yaml").write_text(
        "pnpm: [{dependency: '@example/foo@^1', version: '1.2.0'}]\n"
    )
    spec = parse_pipeline_spec(
        {"policy": {"vendor-constraints": {"deps": "deps.yaml"}}}, config_dir=tmp_path
    )
    (tmp_path / "pnpm-lock.yaml").write_text(
        "snapshots:\n" + "".join(f"  '@example/foo@{version}': {{}}\n" for version in versions)
    )

    modules = [VendoredModule(ecosystem="pnpm", path=tmp_path)]
    result, = check_vendor_constraints(spec.policy.vendor_constraints, modules)
    assert result.status == expected
    assert result.target == "@example/foo@^1"
    if expected == "failed":
        assert "@example/foo@1.1.0=1.1.0" in result.reason


def test_javascript_floor_must_be_in_the_selected_branch(tmp_path):
    entry = make_entry(package="foo@^1", ecosystem="pnpm", version="2.0.0")
    modules = [VendoredModule(ecosystem="pnpm", path=tmp_path)]

    with pytest.raises(GorgetConfigError, match=r"2\.0\.0 is outside foo@\^1's range"):
        check_vendor_constraints([entry], modules)


def test_npm_v1_constraint_rejects_old_nested_copy(tmp_path):
    import json

    (tmp_path / "package-lock.json").write_text(json.dumps({"dependencies": {
        "foo": {"version": "2.0.0"}, "parent": {"version": "1.0.0",
        "dependencies": {"foo": {"version": "1.0.0"}}}}}))
    entry = make_entry(package="foo", ecosystem="npm", version="2.0.0")
    results = check_vendor_constraints([entry], [VendoredModule(ecosystem="npm", path=tmp_path)])
    assert results[0].status == "failed"
