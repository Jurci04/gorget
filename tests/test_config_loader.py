from pathlib import Path

import pytest

from gorget.config.loader import build_pipeline_spec, load_yaml, parse_pipeline_spec
from gorget.config.schema import (
    BundledProvidesStep,
    ChecksumFileStep,
    GitStep,
    GpgSignatureStep,
    PostRunStep,
    PublishSection,
    RunStep,
    SpecSourceStep,
    SpecUpdateStep,
    StripTarballStep,
    ToolchainEntry,
    UrlStep,
    VendorBumpStep,
    VendorModule,
    VendorStep,
)
from gorget.config.substitution import SubstitutionVars
from gorget.exceptions import GorgetConfigError

FIXTURES = Path(__file__).parent / "fixtures" / "pipelines"
EXAMPLES = Path(__file__).parents[1] / "examples"


def make_vars():
    return SubstitutionVars(
        version="1.2.3", old_version="1.2.2", package="example", spec_file="example.spec"
    )


def test_load_yaml_malformed_raises_config_error():
    with pytest.raises(GorgetConfigError):
        load_yaml(FIXTURES / "malformed.yaml")


def test_build_pipeline_spec_full_schema_round_trips():
    spec = build_pipeline_spec(FIXTURES / "full-schema.yaml", substitution_vars=make_vars())
    assert spec.package == "example"
    assert len(spec.fetch) == 4
    assert isinstance(spec.fetch[0], SpecUpdateStep)
    assert spec.fetch[0].reset_release == "1"
    assert spec.fetch[0].substitutions[0].replacement == "%global forgeurl https://example.com/example"
    assert isinstance(spec.fetch[1], SpecSourceStep)
    assert isinstance(spec.fetch[2], UrlStep)
    assert spec.fetch[2].url == "https://example.com/example-1.2.3-extra.tar.gz"
    assert isinstance(spec.fetch[3], GitStep)
    assert spec.fetch[3].ref == "v1.2.3"
    assert len(spec.transform.steps) == 2
    assert isinstance(spec.transform.steps[0], VendorStep)
    assert spec.transform.steps[0].ecosystem == "go"
    assert isinstance(spec.transform.steps[1], StripTarballStep)
    assert spec.transform.steps[1].paths == ["docs/"]
    assert spec.publish == PublishSection(
        files=["example-1.2.3.tar.gz", "example-vendor.tar.gz"]
    )
    assert len(spec.toolchain.entries) == 1
    assert spec.toolchain.entries[0].name == "go"
    assert spec.toolchain.entries[0].version == "1.22"

    assert len(spec.verify.steps) == 1
    assert isinstance(spec.verify.steps[0], GpgSignatureStep)
    assert spec.verify.steps[0].target == "example-1.2.3.tar.gz"
    assert spec.verify.steps[0].keyring == "example.gpg"

    assert len(spec.accepted_checksums.entries) == 1
    assert spec.accepted_checksums.entries[0].file == "example-1.2.2.tar.gz"
    assert spec.accepted_checksums.entries[0].checksum == "deadbeef"

    assert len(spec.policy.vendor_constraints) == 1
    assert spec.policy.vendor_constraints[0].package == "golang.org/x/crypto"
    assert spec.policy.vendor_constraints[0].ecosystem == "go"
    assert spec.policy.vendor_constraints[0].version == "0.31.0"
    assert spec.policy.audit is True
    assert spec.policy.license_compliance.disallowed == ["GPL-3.0-only"]

    # patches remains inert raw passthrough this story.
    assert len(spec.patches.entries) == 1

    assert len(spec.post.steps) == 1
    assert isinstance(spec.post.steps[0], PostRunStep)
    assert spec.post.steps[0].command == ["./generate-bundled-provides.py", "1.2.3"]
    assert spec.post.steps[0].artifacts == ["extra.tar.gz"]


def test_full_pipeline_example_declares_node24_toolchain():
    spec = build_pipeline_spec(
        EXAMPLES / "full-pipeline-demo" / "demo.source-pipeline.yaml",
        substitution_vars=make_vars(),
    )

    assert spec.toolchain.entries == [
        ToolchainEntry(name="node", version="24", minimum_version="24.16")
    ]


@pytest.mark.parametrize(
    "pipeline_file",
    sorted(EXAMPLES.glob("*/*.source-pipeline.yaml")),
    ids=lambda path: f"{path.parent.name}/{path.name}",
)
def test_example_pipeline_parses(pipeline_file):
    build_pipeline_spec(pipeline_file, substitution_vars=make_vars())


def test_build_pipeline_spec_fetch_only():
    spec = build_pipeline_spec(FIXTURES / "fetch-only.yaml", substitution_vars=make_vars())
    assert spec.fetch == [SpecSourceStep(index=0)]
    assert spec.publish is None


def test_publish_section_parses_filenames():
    spec = parse_pipeline_spec(
        {"publish": {"files": ["foo-1.2.3.tar.gz", "foo-1.2.3-vendor.tar.xz"]}}
    )

    assert spec.publish == PublishSection(
        files=["foo-1.2.3.tar.gz", "foo-1.2.3-vendor.tar.xz"]
    )


def test_explicit_empty_publish_section_is_not_legacy_default():
    spec = parse_pipeline_spec({"publish": {"files": []}})

    assert spec.publish == PublishSection(files=[])


@pytest.mark.parametrize(
    ("publish", "message"),
    [
        ([], "must be a mapping"),
        ({"files": "foo.tar.gz"}, "must be a list of filenames"),
        ({"files": [1]}, "must be a list of filenames"),
        ({"unknown": []}, "Unknown publish key"),
    ],
)
def test_invalid_publish_section_raises_config_error(publish, message):
    with pytest.raises(GorgetConfigError, match=message):
        parse_pipeline_spec({"publish": publish})


def test_git_fetch_allow_version_change_parses():
    spec = parse_pipeline_spec(
        {
            "fetch": [
                {
                    "type": "git",
                    "repo": "https://example.test/project.git",
                    "ref": "v1.2.3",
                    "archive-name": "project-source.tar.gz",
                    "allow-version-change": True,
                }
            ]
        }
    )

    step = spec.fetch[0]
    assert isinstance(step, GitStep)
    assert step.allow_version_change is True


def test_build_pipeline_spec_vendor_multi_submodule():
    spec = build_pipeline_spec(
        FIXTURES / "vendor-multi-submodule.yaml", substitution_vars=make_vars()
    )
    vendor_step = spec.transform.steps[0]
    assert isinstance(vendor_step, VendorStep)
    assert [m.path for m in vendor_step.modules] == ["server", "etcdctl", "etcdutl"]
    assert vendor_step.archive_name == "example-vendor.tar.gz"


def test_pnpm_vendor_accepts_a_package_manager_version_fallback():
    spec = parse_pipeline_spec(
        {
            "transform": [
                {
                    "type": "vendor",
                    "ecosystem": "pnpm",
                    "package-manager-version": "12.23.0",
                }
            ]
        }
    )
    step = spec.transform.steps[0]
    assert isinstance(step, VendorStep)
    assert step.package_manager_version == "12.23.0"


def test_gradle_vendor_task_defaults_and_parses():
    default_spec = parse_pipeline_spec({"transform": [{"type": "vendor", "ecosystem": "gradle"}]})
    assert default_spec.transform.steps[0].task == "build"

    task = ":distributions-full:binDistributionZip"
    configured_spec = parse_pipeline_spec(
        {"transform": [{"type": "vendor", "ecosystem": "gradle", "task": task}]}
    )
    assert configured_spec.transform.steps[0].task == task


def test_unknown_fetch_type_raises_config_error():
    with pytest.raises(GorgetConfigError, match="Unknown fetch step type"):
        build_pipeline_spec(FIXTURES / "unknown-fetch-type.yaml", substitution_vars=make_vars())


def test_legacy_fetch_vendor_moves_to_transform_and_warns(caplog):
    with caplog.at_level("WARNING", logger="gorget.config.loader"):
        spec = parse_pipeline_spec(
            {
                "fetch": [
                    {
                        "type": "git",
                        "repo": "https://example.test/project.git",
                        "ref": "v1.2.3",
                    },
                    {"type": "vendor", "ecosystem": "go"},
                ]
            }
        )

    assert len(spec.fetch) == 1
    assert isinstance(spec.fetch[0], GitStep)
    assert spec.transform.steps == [VendorStep(ecosystem="go")]
    assert "Deprecated pipeline syntax" in caplog.text


def test_transform_strip_tarball_step_parses():
    spec = build_pipeline_spec(
        FIXTURES / "transform-strip-tarball.yaml", substitution_vars=make_vars()
    )
    step = spec.transform.steps[0]
    assert isinstance(step, StripTarballStep)
    assert step.target == "foo-1.2.3.tar.gz"
    assert step.paths == ["*/deps/bundled-openssl"]


def test_transform_vendor_bump_then_vendor_sequencing():
    spec = build_pipeline_spec(
        FIXTURES / "transform-vendor-bump.yaml", substitution_vars=make_vars()
    )
    assert isinstance(spec.transform.steps[0], VendorBumpStep)
    assert spec.transform.steps[0].pins[0].dependency == "golang.org/x/net"
    assert spec.transform.steps[0].pins[0].version == "0.23.0"
    assert isinstance(spec.transform.steps[1], VendorStep)
    assert spec.toolchain.entries == [ToolchainEntry(name="go", version="1.22.0")]


def test_vendor_bump_and_policy_share_dependency_floors(tmp_path):
    (tmp_path / "example.dependencies.yaml").write_text(
        """\
go:
  - &root
    dependency: golang.org/x/net
    version: 0.23.0
  - <<: *root
    dependency: golang.org/x/text
    version: 0.39.0
    module: examples/sub
    reason: security fix
pnpm:
  - dependency: follow-redirects
    version: 1.16.2
"""
    )
    pipeline = tmp_path / "example.source-pipeline.yaml"
    pipeline.write_text(
        """\
transform:
  - type: vendor-bump
    ecosystem: go
    deps: example.dependencies.yaml
  - type: vendor-bump
    ecosystem: go
    modules:
      - path: ./examples/sub/
    deps: example.dependencies.yaml
policy:
  vendor-constraints:
    deps: example.dependencies.yaml
"""
    )

    spec = build_pipeline_spec(pipeline, substitution_vars=make_vars())

    root, sub = spec.transform.steps
    assert isinstance(root, VendorBumpStep) and isinstance(sub, VendorBumpStep)
    assert [(pin.dependency, pin.version) for pin in root.pins] == [("golang.org/x/net", "0.23.0")]
    assert [(pin.dependency, pin.version) for pin in sub.pins] == [("golang.org/x/text", "0.39.0")]
    constraints = spec.policy.vendor_constraints
    assert [(c.ecosystem, c.module, c.package, c.version) for c in constraints] == [
        ("go", ".", "golang.org/x/net", "0.23.0"),
        ("go", "examples/sub", "golang.org/x/text", "0.39.0"),
        ("pnpm", ".", "follow-redirects", "1.16.2"),
    ]
    assert constraints[1].reason == "security fix"
    assert "example.dependencies.yaml" in constraints[0].reason


def test_dependency_module_selectors_expand_pipeline_variables(tmp_path):
    (tmp_path / "example.dependencies.yaml").write_text(
        """\
cargo:
  - dependency: pyo3
    version: 0.29.0
    module: cryptography-${VERSION}
"""
    )
    pipeline = tmp_path / "example.source-pipeline.yaml"
    pipeline.write_text(
        """\
transform:
  - type: vendor-bump
    ecosystem: cargo
    modules:
      - path: cryptography-${VERSION}
    deps: example.dependencies.yaml
policy:
  vendor-constraints:
    deps: example.dependencies.yaml
"""
    )

    spec = build_pipeline_spec(pipeline, substitution_vars=make_vars())

    bump, = spec.transform.steps
    assert isinstance(bump, VendorBumpStep)
    assert [pin.dependency for pin in bump.pins] == ["pyo3"]
    constraint, = spec.policy.vendor_constraints
    assert constraint.module == "cryptography-1.2.3"


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("go: []\n", "has no dependency floors"),
        ("golang: []\n", "unsupported ecosystem"),
        ("go: not-a-list\n", "has no 'go' list"),
        ("go: [{dependency: x, version: '1.0.0', reason: 42}]\n", "non-string reason"),
    ],
)
def test_policy_rejects_invalid_dependency_file(tmp_path, contents, message):
    (tmp_path / "example.dependencies.yaml").write_text(contents)

    with pytest.raises(GorgetConfigError, match=message):
        parse_pipeline_spec(
            {"policy": {"vendor-constraints": {"deps": "example.dependencies.yaml"}}},
            config_dir=tmp_path,
        )


@pytest.mark.parametrize(
    "pipeline",
    [
        {"transform": [{"type": "vendor-bump", "ecosystem": "go", "deps": "deps.yaml"}]},
        {"policy": {"vendor-constraints": {"deps": "deps.yaml"}}},
    ],
)
@pytest.mark.parametrize(
    ("contents", "key"),
    [
        ("go: [{dependency: x, version: '1.2.0'}]\ngo: []\n", "go"),
        ("go: [{dependency: x, version: '1.2.0', version: '1.0.0'}]\n", "version"),
    ],
)
def test_dependency_file_rejects_duplicate_keys(tmp_path, pipeline, contents, key):
    (tmp_path / "deps.yaml").write_text(contents)

    with pytest.raises(GorgetConfigError, match=f"duplicate key '{key}'"):
        parse_pipeline_spec(pipeline, config_dir=tmp_path)


def test_transform_vendor_bump_rejects_pins_with_deps(tmp_path):
    (tmp_path / "example.dependencies.yaml").write_text("go: []\n")

    with pytest.raises(GorgetConfigError, match="either pins or deps"):
        parse_pipeline_spec(
            {
                "transform": [
                    {
                        "type": "vendor-bump",
                        "ecosystem": "go",
                        "pins": [],
                        "deps": "example.dependencies.yaml",
                    }
                ]
            },
            config_dir=tmp_path,
        )


def test_transform_vendor_bump_deps_requires_the_step_ecosystem(tmp_path):
    (tmp_path / "example.dependencies.yaml").write_text(
        "pnpm:\n  - dependency: follow-redirects\n    version: 1.16.2\n"
    )

    with pytest.raises(GorgetConfigError, match="has no 'go' list"):
        parse_pipeline_spec(
            {
                "transform": [
                    {"type": "vendor-bump", "ecosystem": "go", "deps": "example.dependencies.yaml"}
                ]
            },
            config_dir=tmp_path,
        )


def test_transform_vendor_bump_deps_requires_one_module(tmp_path):
    (tmp_path / "example.dependencies.yaml").write_text("go: []\n")

    with pytest.raises(GorgetConfigError, match="exactly one module"):
        parse_pipeline_spec(
            {
                "transform": [
                    {
                        "type": "vendor-bump",
                        "ecosystem": "go",
                        "modules": [{"path": "."}, {"path": "examples/sub"}],
                        "deps": "example.dependencies.yaml",
                    }
                ]
            },
            config_dir=tmp_path,
        )


@pytest.mark.parametrize(
    ("entry", "match"),
    [
        ("- dependency: x\n", "needs a string version"),
        ("- dependency: x\n  version: [1.0.0]\n", "needs a string version"),
        ("- dependency: x\n  version: 1.0.0\n  module: 3\n", "non-string module"),
        ("- 3\n", "non-mapping pin"),
    ],
)
def test_transform_vendor_bump_rejects_malformed_pins(tmp_path, entry, match):
    (tmp_path / "example.dependencies.yaml").write_text(f"go:\n{entry}")

    with pytest.raises(GorgetConfigError, match=match):
        parse_pipeline_spec(
            {
                "transform": [
                    {"type": "vendor-bump", "ecosystem": "go", "deps": "example.dependencies.yaml"}
                ]
            },
            config_dir=tmp_path,
        )


def test_transform_vendor_bump_deps_must_be_a_file_name():
    with pytest.raises(GorgetConfigError, match="deps must be a file name"):
        parse_pipeline_spec(
            {"transform": [{"type": "vendor-bump", "ecosystem": "go", "deps": 42}]},
            config_dir=Path("."),
        )


def test_transform_vendor_bump_inline_pins_are_validated():
    with pytest.raises(GorgetConfigError, match="has an invalid pin"):
        parse_pipeline_spec(
            {
                "transform": [
                    {
                        "type": "vendor-bump",
                        "ecosystem": "go",
                        "pins": [{"dependency": "x", "version": "1.0", "bogus": 1}],
                    }
                ]
            }
        )


def test_transform_vendor_can_sync_go_modules_to_source():
    spec = parse_pipeline_spec(
        {
            "transform": [
                {"type": "vendor", "ecosystem": "go", "sync-go-modules": True}
            ]
        }
    )
    step = spec.transform.steps[0]
    assert isinstance(step, VendorStep)
    assert step.sync_go_modules is True


def test_transform_run_step_parses():
    spec = build_pipeline_spec(FIXTURES / "transform-run.yaml", substitution_vars=make_vars())
    step = spec.transform.steps[0]
    assert isinstance(step, RunStep)
    assert step.command == ["make", "generate"]
    assert step.outputs == ["generated/"]
    assert step.target == "example-1.2.3.tar.gz"
    assert step.discovered_outputs == "gorget-discovered.tsv"
    assert step.artifacts == ["checksums.txt"]


def test_unknown_transform_type_raises_config_error():
    with pytest.raises(GorgetConfigError, match="Unknown transform step type"):
        build_pipeline_spec(
            FIXTURES / "unknown-transform-type.yaml", substitution_vars=make_vars()
        )


def test_unknown_post_type_raises_config_error():
    with pytest.raises(GorgetConfigError, match="Unknown post step type"):
        build_pipeline_spec(FIXTURES / "unknown-post-type.yaml", substitution_vars=make_vars())


def test_post_run_step_parses():
    spec = build_pipeline_spec(FIXTURES / "post-run.yaml", substitution_vars=make_vars())
    step = spec.post.steps[0]
    assert isinstance(step, PostRunStep)
    assert step.command == ["./refresh-provides.py", "1.2.3"]
    assert step.artifacts == ["foo-1.2.3.tar.gz"]


def test_post_run_step_artifacts_defaults_to_empty_list():
    spec = parse_pipeline_spec(
        {"post": [{"type": "run", "command": ["./refresh-provides.py"]}]}
    )
    assert spec.post.steps[0].artifacts == []


def test_post_bundled_provides_step_parses():
    spec = parse_pipeline_spec(
        {
            "post": [
                {
                    "type": "bundled-provides",
                    "ecosystem": "npm",
                    "scope": "all",
                    "output": "provides.inc",
                    "modules": [{"path": "ui"}],
                }
            ]
        }
    )
    step = spec.post.steps[0]
    assert isinstance(step, BundledProvidesStep)
    assert step.ecosystem == "npm"
    assert step.scope == "all"
    assert step.output == "provides.inc"
    assert step.modules == [VendorModule(path="ui")]


def test_post_bundled_provides_defaults():
    spec = parse_pipeline_spec(
        {"post": [{"type": "bundled-provides", "ecosystem": "pnpm"}]}
    )
    step = spec.post.steps[0]
    assert isinstance(step, BundledProvidesStep)
    assert step.scope == "production"
    assert step.output == "bundled-npm-provides.inc"
    assert step.modules == [VendorModule(path=".")]


def test_post_bundled_provides_unknown_field_raises():
    with pytest.raises(GorgetConfigError, match="Invalid bundled-provides post step"):
        parse_pipeline_spec(
            {"post": [{"type": "bundled-provides", "ecosystem": "npm", "bogus": 1}]}
        )


def test_verify_gpg_signature_step_parses():
    spec = build_pipeline_spec(
        FIXTURES / "verify-gpg-signature.yaml", substitution_vars=make_vars()
    )
    step = spec.verify.steps[0]
    assert isinstance(step, GpgSignatureStep)
    assert step.target == "foo-1.2.3.tar.gz"
    assert step.signature == "foo-1.2.3.tar.gz.asc"
    assert step.keyring == "example-project.gpg"


def test_verify_checksum_file_step_parses():
    spec = build_pipeline_spec(
        FIXTURES / "verify-checksum-file.yaml", substitution_vars=make_vars()
    )
    step = spec.verify.steps[0]
    assert isinstance(step, ChecksumFileStep)
    assert step.target == "foo-1.2.3.tar.gz"
    assert step.checksums_file == "SHASUMS256.txt"
    assert step.algorithm == "sha256"


def test_unknown_verify_type_raises_config_error():
    with pytest.raises(GorgetConfigError, match="Unknown verify step type"):
        build_pipeline_spec(FIXTURES / "unknown-verify-type.yaml", substitution_vars=make_vars())


def test_verify_section_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'verify' section must be a list"):
        parse_pipeline_spec({"verify": {"type": "gpg-signature"}})


def test_accepted_checksums_section_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'accepted-checksums' section must be a list"):
        parse_pipeline_spec({"accepted-checksums": {"file": "x"}})


def test_transform_section_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'transform' section must be a list"):
        parse_pipeline_spec({"transform": {"type": "run"}})


def test_toolchain_section_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'toolchain' section must be a list"):
        parse_pipeline_spec({"toolchain": {"name": "go"}})


def test_unknown_top_level_key_is_ignored_not_fatal():
    spec = parse_pipeline_spec({"totally-unknown-section": {"x": 1}})
    assert spec.fetch == []


def test_fetch_section_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'fetch' section must be a list"):
        parse_pipeline_spec({"fetch": {"type": "url"}})


def test_missing_pipeline_file_raises_config_error():
    with pytest.raises(GorgetConfigError):
        load_yaml(FIXTURES / "does-not-exist.yaml")


def test_policy_section_must_be_a_mapping():
    with pytest.raises(GorgetConfigError, match="'policy' section must be a mapping"):
        parse_pipeline_spec({"policy": ["not-a-mapping"]})


def test_policy_vendor_constraints_must_be_a_list():
    with pytest.raises(GorgetConfigError, match="'policy.vendor-constraints' must be a list"):
        parse_pipeline_spec({"policy": {"vendor-constraints": {"package": "x"}}})


def test_policy_license_compliance_must_be_a_mapping():
    with pytest.raises(GorgetConfigError, match="'policy.license-compliance' must be a mapping"):
        parse_pipeline_spec({"policy": {"license-compliance": ["GPL-3.0-only"]}})


def test_policy_defaults_when_section_absent():
    spec = parse_pipeline_spec({})
    assert spec.policy.vendor_constraints == []
    assert spec.policy.audit is False
    assert spec.policy.license_compliance.disallowed == []
