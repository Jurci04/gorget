import json
import subprocess

import pytest

from gorget.config.schema import (
    LicenseComplianceSection,
    PipelineSpec,
    PolicySection,
    TransformSection,
    VendorConstraintEntry,
    VendorModule,
    VendorStep,
)
from gorget.config.substitution import SubstitutionVars
from gorget.context import RunContext
from gorget.exceptions import GorgetPolicyViolation
from gorget.pipeline.result import PipelineReport
from gorget.pipeline.stages.policy import PolicyStage
from gorget.pipeline.state import StageState
from gorget.policy.base import VendoredModule


def make_ctx(package_dir, dry_run=False):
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


def make_state(work_dir, source_dir=None, ecosystem=None):
    report = PipelineReport(package="foo", version="1.2.3", old_version=None, dry_run=False)
    state = StageState(work_dir=work_dir, spec=None, report=report)
    if source_dir is not None:
        state.source.attach_tree(source_dir)
    if source_dir is not None and ecosystem is not None:
        state.vendored_modules.append(VendoredModule(ecosystem=ecosystem, path=source_dir))
    return state


def write_npm_lock(source_dir, package, version):
    (source_dir / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {f"node_modules/{package}": {"version": version}},
            }
        )
    )


def write_npm_package(source_dir, package, license_value, version="2.17.5"):
    pkg_dir = source_dir / "node_modules" / package
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.json").write_text(
        json.dumps({"name": package, "version": version, "license": license_value})
    )


def test_dry_run_skips_entirely(tmp_path):
    ctx = make_ctx(tmp_path, dry_run=True)
    state = make_state(tmp_path)
    spec = PipelineSpec(policy=PolicySection(audit=True))
    result = PolicyStage().run(ctx, spec, state)
    assert result.status == "skipped"
    assert result.reason == "dry-run"


def test_no_policy_configured_skips_with_warning(tmp_path):
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path)
    result = PolicyStage().run(ctx, PipelineSpec(), state)
    assert result.status == "skipped"
    assert result.reason == "no policy configured"


def test_vendor_constraints_success(tmp_path):
    write_npm_package(tmp_path, "sanitize-html", "MIT", version="2.17.5")
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="npm")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="npm", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(
            vendor_constraints=[
                VendorConstraintEntry(
                    package="sanitize-html", ecosystem="npm", version="2.17.5", reason="CVE fix"
                )
            ]
        ),
    )
    result = PolicyStage().run(ctx, spec, state)
    assert result.status == "success"
    detail, = result.details
    assert detail["target"] == "sanitize-html"
    assert detail["status"] == "passed"
    assert "sanitize-html@2.17.5" in detail["reason"]


def test_vendor_constraints_use_the_bumped_tree_not_a_later_archive(tmp_path):
    bumped, switched = tmp_path / "bumped", tmp_path / "switched"
    bumped.mkdir()
    switched.mkdir()
    write_npm_lock(bumped, "sanitize-html", "2.16.0")
    write_npm_lock(switched, "sanitize-html", "2.17.5")

    ctx = make_ctx(tmp_path)
    # The active source was switched to another archive with the same module path.
    state = make_state(tmp_path, source_dir=switched)
    state.bumped_modules.append(
        VendoredModule(ecosystem="npm", path=bumped, use_workspace=False, use_vendor=False)
    )
    spec = PipelineSpec(
        policy=PolicySection(
            vendor_constraints=[
                VendorConstraintEntry(
                    package="sanitize-html", ecosystem="npm", version="2.17.5", reason="CVE fix"
                )
            ]
        )
    )

    with pytest.raises(GorgetPolicyViolation, match="Policy violation") as exc_info:
        PolicyStage().run(ctx, spec, state)
    assert "2.16.0" in exc_info.value.details[0]["reason"]

    write_npm_lock(bumped, "sanitize-html", "2.17.5")
    result = PolicyStage().run(ctx, spec, state)
    assert "sanitize-html@2.17.5" in result.details[0]["reason"]


def test_vendor_constraints_failure_raises_policy_violation(tmp_path):
    write_npm_package(tmp_path, "sanitize-html", "MIT", version="2.16.0")
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="npm")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="npm", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(
            vendor_constraints=[
                VendorConstraintEntry(
                    package="sanitize-html", ecosystem="npm", version="2.17.5", reason="CVE fix"
                )
            ]
        ),
    )
    with pytest.raises(GorgetPolicyViolation, match="Policy violation") as exc_info:
        PolicyStage().run(ctx, spec, state)
    detail, = exc_info.value.details
    assert detail["status"] == "failed"
    assert "2.16.0" in detail["reason"]


def test_audit_go_mod_verify_fails_closed(tmp_path, mocker):
    mocker.patch(
        "gorget.policy.audit.run",
        return_value=subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="checksum mismatch"
        ),
    )
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="go")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="go", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(audit=True),
    )
    with pytest.raises(GorgetPolicyViolation, match="checksum mismatch"):
        PolicyStage().run(ctx, spec, state)


def test_audit_npm_warning_does_not_raise(tmp_path, mocker):
    audit_stdout = json.dumps({"metadata": {"vulnerabilities": {"high": 1}}})
    mocker.patch(
        "gorget.policy.audit.run",
        return_value=subprocess.CompletedProcess(
            args=[], returncode=1, stdout=audit_stdout, stderr=""
        ),
    )
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="npm")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="npm", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(audit=True),
    )
    result = PolicyStage().run(ctx, spec, state)
    assert result.status == "success"
    assert result.details[0]["status"] == "warning"


def test_license_compliance_failure_raises(tmp_path):
    write_npm_package(tmp_path, "bad-pkg", "GPL-3.0-only")
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="npm")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="npm", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(
            license_compliance=LicenseComplianceSection(disallowed=["GPL-3.0-only"])
        ),
    )
    with pytest.raises(GorgetPolicyViolation, match="license-compliance"):
        PolicyStage().run(ctx, spec, state)


def test_policy_uses_recorded_vendor_workspace_instead_of_source(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    vendor_workspace = tmp_path / "vendor-workspace"
    write_npm_package(vendor_workspace, "bad-pkg", "GPL-3.0-only")
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=source_dir)
    state.vendored_modules.append(
        VendoredModule(ecosystem="npm", path=vendor_workspace)
    )
    spec = PipelineSpec(
        fetch=[VendorStep(ecosystem="npm")],
        policy=PolicySection(
            license_compliance=LicenseComplianceSection(disallowed=["GPL-3.0-only"])
        ),
    )

    with pytest.raises(GorgetPolicyViolation, match="bad-pkg"):
        PolicyStage().run(ctx, spec, state)


def test_multiple_failures_are_all_reported_together(tmp_path):
    write_npm_package(tmp_path, "sanitize-html", "MIT", version="2.16.0")
    write_npm_package(tmp_path, "bad-pkg", "GPL-3.0-only")
    ctx = make_ctx(tmp_path)
    state = make_state(tmp_path, source_dir=tmp_path, ecosystem="npm")
    spec = PipelineSpec(
        transform=TransformSection(
            steps=[VendorStep(ecosystem="npm", modules=[VendorModule(path=".")])]
        ),
        policy=PolicySection(
            vendor_constraints=[
                VendorConstraintEntry(
                    package="sanitize-html", ecosystem="npm", version="2.17.5", reason="CVE fix"
                )
            ],
            license_compliance=LicenseComplianceSection(disallowed=["GPL-3.0-only"]),
        ),
    )
    with pytest.raises(GorgetPolicyViolation) as exc_info:
        PolicyStage().run(ctx, spec, state)
    message = str(exc_info.value)
    assert "sanitize-html" in message
    assert "bad-pkg" in message
    assert "2 check(s)" in message
