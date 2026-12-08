"""Load a `*.source-pipeline.yaml` file into a `PipelineSpec`.

Sequencing: yaml.safe_load -> substitute (raw dict/list/str tree) -> parse into
dataclasses. Substitution happens before parsing so the schema/parsing code never
has to reason about `${...}` tokens.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import get_args

import yaml

from gorget.config.compat import move_fetch_vendor_steps
from gorget.config.schema import (
    FETCH_STEP_TYPES,
    POST_STEP_TYPES,
    TRANSFORM_STEP_TYPES,
    VERIFY_STEP_TYPES,
    AcceptedChecksumEntry,
    AcceptedChecksumsSection,
    DependencyEcosystem,
    FetchStep,
    LicenseComplianceSection,
    MacroSubstitution,
    PatchesSection,
    PipelineSpec,
    PolicySection,
    PostSection,
    PostStep,
    PublishSection,
    ToolchainEntry,
    ToolchainSection,
    TransformSection,
    TransformStep,
    VendorBumpEntry,
    VendorConstraintEntry,
    VendorModule,
    VendorOutput,
    VendorPlatform,
    VerifySection,
    VerifyStep,
)
from gorget.config.substitution import SubstitutionVars, substitute_string, walk_and_substitute
from gorget.exceptions import GorgetConfigError

logger = logging.getLogger(__name__)

_KNOWN_TOP_LEVEL_KEYS = {
    "package",
    "fetch",
    "transform",
    "toolchain",
    "verify",
    "policy",
    "patches",
    "post",
    "publish",
    "accepted-checksums",
}


class _DependencyLoader(yaml.SafeLoader):
    def compose_mapping_node(self, anchor) -> yaml.MappingNode:
        # Check explicit keys before YAML merge keys are expanded.
        node = super().compose_mapping_node(anchor)
        keys: set[tuple[str, str]] = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            key = (key_node.tag, key_node.value)
            if key in keys:
                raise yaml.MarkedYAMLError(
                    problem=f"duplicate key {key_node.value!r}", problem_mark=key_node.start_mark
                )
            keys.add(key)
        return node


def load_yaml(path: Path, *, loader: type[yaml.SafeLoader] = yaml.SafeLoader) -> dict:
    try:
        text = path.read_text()
    except OSError as exc:
        raise GorgetConfigError(f"Could not read pipeline YAML {path}: {exc}") from exc
    try:
        raw = yaml.load(text, Loader=loader)
    except yaml.YAMLError as exc:
        raise GorgetConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise GorgetConfigError(f"Pipeline YAML {path} must be a mapping at the top level")
    return raw


def _snake_case_keys(raw: dict) -> dict:
    """YAML keys are kebab-case (e.g. `reset-release`); dataclass fields are snake_case."""
    return {key.replace("-", "_"): value for key, value in raw.items()}


def _parse_fetch_step(raw_step: object) -> FetchStep:
    if not isinstance(raw_step, dict):
        raise GorgetConfigError(f"Each fetch step must be a mapping, got: {raw_step!r}")
    step = _snake_case_keys(raw_step)
    step_type = step.pop("type", None)
    if step_type not in FETCH_STEP_TYPES:
        raise GorgetConfigError(
            f"Unknown fetch step type: {step_type!r} (expected one of "
            f"{sorted(FETCH_STEP_TYPES)})"
        )
    step_cls = FETCH_STEP_TYPES[step_type]
    if step_type == "spec-update" and "substitutions" in step:
        step["substitutions"] = [
            MacroSubstitution(**_snake_case_keys(sub)) for sub in step["substitutions"]
        ]
    try:
        return step_cls(**step)
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid {step_type} fetch step: {exc}") from exc


def _pin_fields(raw_pin: object, source: str) -> dict:
    if not isinstance(raw_pin, dict):
        raise GorgetConfigError(f"{source} has a non-mapping pin: {raw_pin!r}")
    return _snake_case_keys(raw_pin)


def _vendor_bump_pin(pin: dict, source: str) -> VendorBumpEntry:
    if not isinstance(pin.get("version"), str):
        raise GorgetConfigError(
            f"{source} pin {pin.get('dependency')!r} needs a string version, "
            f"got {pin.get('version')!r}"
        )
    try:
        return VendorBumpEntry(**pin)
    except TypeError as exc:
        raise GorgetConfigError(f"{source} has an invalid pin: {exc}") from exc


def _load_dependency_file(deps: object, config_dir: Path | None, source: str) -> dict:
    if not isinstance(deps, str) or not deps:
        raise GorgetConfigError(f"{source} deps must be a file name, got {deps!r}")
    if config_dir is None:
        raise GorgetConfigError(
            f"{source} deps {deps!r} needs the pipeline file path to resolve it"
        )
    return load_yaml(config_dir / deps, loader=_DependencyLoader)


def _dependency_pins(
    dependency_file: dict,
    ecosystem: str | None,
    source: str,
    *,
    module: str | None = None,
    variables: SubstitutionVars | None = None,
) -> Iterator[tuple[VendorBumpEntry, str, str | None]]:
    entries = dependency_file.get(ecosystem)
    if not isinstance(entries, list):
        raise GorgetConfigError(f"{source} has no {ecosystem!r} list")
    for entry in entries:
        pin = _pin_fields(entry, source)
        entry_module = pin.pop("module", ".")
        if not isinstance(entry_module, str):
            raise GorgetConfigError(
                f"{source} pin {pin.get('dependency')!r} has a non-string module: {entry_module!r}"
            )
        if variables is not None:
            # Versioned source directories (cryptography-${VERSION}) must select
            # their module the same way the pipeline's own paths do.
            entry_module = substitute_string(entry_module, variables)
        if module is not None and Path(entry_module) != Path(module):
            continue
        reason = pin.pop("reason", None)
        if reason is not None and not isinstance(reason, str):
            raise GorgetConfigError(
                f"{source} pin {pin.get('dependency')!r} has a non-string reason"
            )
        yield _vendor_bump_pin(pin, source), entry_module, reason


def _parse_vendor_bump_pins(
    step: dict, config_dir: Path | None, *, variables: SubstitutionVars | None = None
) -> None:
    """Resolve a `vendor-bump` step's pins, from `deps` or inline.

    `deps` names a YAML file next to the pipeline, grouped by ecosystem, so one
    file can describe every module of a package. Each entry applies to the step
    whose single module matches its optional `module` key (default `.`).
    """
    if "pins" in step:
        if "deps" in step:
            raise GorgetConfigError("vendor-bump accepts either pins or deps, not both")
        source = "vendor-bump step"
        step["pins"] = [_vendor_bump_pin(_pin_fields(pin, source), source) for pin in step["pins"]]
        return
    if "deps" not in step:
        return
    deps = step.pop("deps")
    modules = step.get("modules", [VendorModule(path=".")])
    if len(modules) != 1:
        raise GorgetConfigError("vendor-bump deps requires exactly one module")
    dependency_file = _load_dependency_file(deps, config_dir, "vendor-bump")
    pins = _dependency_pins(
        dependency_file,
        step.get("ecosystem"),
        f"Dependency file {deps}",
        module=modules[0].path,
        variables=variables,
    )
    step["pins"] = [pin for pin, _, _ in pins]


def _parse_transform_step(
    raw_step: object,
    *,
    config_dir: Path | None = None,
    variables: SubstitutionVars | None = None,
) -> TransformStep:
    if not isinstance(raw_step, dict):
        raise GorgetConfigError(f"Each transform step must be a mapping, got: {raw_step!r}")
    step = _snake_case_keys(raw_step)
    step_type = step.pop("type", None)
    if step_type not in TRANSFORM_STEP_TYPES:
        raise GorgetConfigError(
            f"Unknown transform step type: {step_type!r} (expected one of "
            f"{sorted(TRANSFORM_STEP_TYPES)})"
        )
    step_cls = TRANSFORM_STEP_TYPES[step_type]
    if "modules" in step:
        step["modules"] = [VendorModule(**_snake_case_keys(mod)) for mod in step["modules"]]
    if step_type == "vendor-bump":
        _parse_vendor_bump_pins(step, config_dir, variables=variables)
    if step_type == "vendor" and "outputs" in step:
        try:
            step["outputs"] = [VendorOutput(**_snake_case_keys(o)) for o in step["outputs"]]
        except (TypeError, AttributeError) as exc:
            raise GorgetConfigError(f"Invalid vendor outputs: {exc}") from exc
    if step_type == "vendor" and "platforms" in step:
        step["platforms"] = [VendorPlatform(**_snake_case_keys(p)) for p in step["platforms"]]
    try:
        return step_cls(**step)
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid {step_type} transform step: {exc}") from exc


def _parse_post_step(raw_step: object) -> PostStep:
    if not isinstance(raw_step, dict):
        raise GorgetConfigError(f"Each post step must be a mapping, got: {raw_step!r}")
    step = _snake_case_keys(raw_step)
    step_type = step.pop("type", None)
    if step_type not in POST_STEP_TYPES:
        raise GorgetConfigError(
            f"Unknown post step type: {step_type!r} (expected one of {sorted(POST_STEP_TYPES)})"
        )
    step_cls = POST_STEP_TYPES[step_type]
    if step_type == "bundled-provides" and "modules" in step:
        step["modules"] = [VendorModule(**_snake_case_keys(mod)) for mod in step["modules"]]
    try:
        return step_cls(**step)
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid {step_type} post step: {exc}") from exc


def _parse_toolchain_entry(raw_entry: object) -> ToolchainEntry:
    if not isinstance(raw_entry, dict):
        raise GorgetConfigError(f"Each toolchain entry must be a mapping, got: {raw_entry!r}")
    try:
        return ToolchainEntry(**_snake_case_keys(raw_entry))
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid toolchain entry: {exc}") from exc


def _parse_verify_step(raw_step: object) -> VerifyStep:
    if not isinstance(raw_step, dict):
        raise GorgetConfigError(f"Each verify step must be a mapping, got: {raw_step!r}")
    step = _snake_case_keys(raw_step)
    step_type = step.pop("type", None)
    if step_type not in VERIFY_STEP_TYPES:
        raise GorgetConfigError(
            f"Unknown verify step type: {step_type!r} (expected one of "
            f"{sorted(VERIFY_STEP_TYPES)})"
        )
    step_cls = VERIFY_STEP_TYPES[step_type]
    try:
        return step_cls(**step)
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid {step_type} verify step: {exc}") from exc


def _parse_vendor_constraint_entry(raw_entry: object) -> VendorConstraintEntry:
    if not isinstance(raw_entry, dict):
        raise GorgetConfigError(
            f"Each vendor-constraints entry must be a mapping, got: {raw_entry!r}"
        )
    try:
        return VendorConstraintEntry(**_snake_case_keys(raw_entry))
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid vendor-constraints entry: {exc}") from exc


def _parse_vendor_constraints(
    raw_constraints: object,
    config_dir: Path | None,
    *,
    variables: SubstitutionVars | None = None,
) -> list[VendorConstraintEntry]:
    if isinstance(raw_constraints, list):
        return [_parse_vendor_constraint_entry(entry) for entry in raw_constraints]
    if not isinstance(raw_constraints, dict) or raw_constraints.keys() != {"deps"}:
        raise GorgetConfigError(
            "'policy.vendor-constraints' must be a list of entries or a mapping with 'deps'"
        )

    deps = raw_constraints["deps"]
    dependency_file = _load_dependency_file(deps, config_dir, "policy.vendor-constraints")
    source = f"Dependency file {deps}"
    constraints: list[VendorConstraintEntry] = []
    for ecosystem in dependency_file:
        if ecosystem not in get_args(DependencyEcosystem):
            raise GorgetConfigError(f"{source} has unsupported ecosystem {ecosystem!r}")
        constraints.extend(
            VendorConstraintEntry(
                package=pin.dependency,
                ecosystem=ecosystem,
                version=pin.version,
                reason=reason or f"defined in {deps}",
                module=module,
            )
            for pin, module, reason in _dependency_pins(
                dependency_file, ecosystem, source, variables=variables
            )
        )
    if not constraints:
        raise GorgetConfigError(f"{source} has no dependency floors")
    return constraints


def _parse_policy_section(
    raw: dict, config_dir: Path | None, *, variables: SubstitutionVars | None = None
) -> PolicySection:
    raw_policy = raw.get("policy", {})
    if not isinstance(raw_policy, dict):
        raise GorgetConfigError("The 'policy' section must be a mapping")

    vendor_constraints = _parse_vendor_constraints(
        raw_policy.get("vendor-constraints", []), config_dir, variables=variables
    )

    raw_license_compliance = raw_policy.get("license-compliance", {})
    if not isinstance(raw_license_compliance, dict):
        raise GorgetConfigError("'policy.license-compliance' must be a mapping")
    disallowed = raw_license_compliance.get("disallowed", [])
    if not isinstance(disallowed, list):
        raise GorgetConfigError("'policy.license-compliance.disallowed' must be a list")

    return PolicySection(
        vendor_constraints=vendor_constraints,
        audit=bool(raw_policy.get("audit", False)),
        license_compliance=LicenseComplianceSection(disallowed=disallowed),
    )


def _parse_accepted_checksum_entry(raw_entry: object) -> AcceptedChecksumEntry:
    if not isinstance(raw_entry, dict):
        raise GorgetConfigError(
            f"Each accepted-checksums entry must be a mapping, got: {raw_entry!r}"
        )
    try:
        return AcceptedChecksumEntry(**_snake_case_keys(raw_entry))
    except TypeError as exc:
        raise GorgetConfigError(f"Invalid accepted-checksums entry: {exc}") from exc


def _parse_publish_section(raw: dict) -> PublishSection | None:
    if "publish" not in raw:
        return None

    raw_publish = raw["publish"]
    if not isinstance(raw_publish, dict):
        raise GorgetConfigError("The 'publish' section must be a mapping")

    unknown_keys = set(raw_publish) - {"files"}
    if unknown_keys:
        raise GorgetConfigError(
            f"Unknown publish key(s): {', '.join(sorted(unknown_keys))}"
        )

    files = raw_publish.get("files", [])
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        raise GorgetConfigError("'publish.files' must be a list of filenames")
    return PublishSection(files=files)


def parse_pipeline_spec(
    raw: dict,
    *,
    config_dir: Path | None = None,
    variables: SubstitutionVars | None = None,
) -> PipelineSpec:
    raw, moved_vendor_steps = move_fetch_vendor_steps(raw)
    if moved_vendor_steps:
        logger.warning(
            "Deprecated pipeline syntax: moved %d vendor step(s) from fetch to "
            "transform; declare vendor steps under 'transform:' instead",
            moved_vendor_steps,
        )

    unknown_keys = set(raw) - _KNOWN_TOP_LEVEL_KEYS
    for key in sorted(unknown_keys):
        logger.warning("Ignoring unknown top-level pipeline YAML key: %s", key)

    raw_fetch = raw.get("fetch", [])
    if not isinstance(raw_fetch, list):
        raise GorgetConfigError("The 'fetch' section must be a list of steps")
    fetch_steps = [_parse_fetch_step(step) for step in raw_fetch]

    raw_transform = raw.get("transform", [])
    if not isinstance(raw_transform, list):
        raise GorgetConfigError("The 'transform' section must be a list of steps")
    transform_steps = [
        _parse_transform_step(step, config_dir=config_dir, variables=variables)
        for step in raw_transform
    ]

    raw_toolchain = raw.get("toolchain", [])
    if not isinstance(raw_toolchain, list):
        raise GorgetConfigError("The 'toolchain' section must be a list of entries")
    toolchain_entries = [_parse_toolchain_entry(entry) for entry in raw_toolchain]

    raw_verify = raw.get("verify", [])
    if not isinstance(raw_verify, list):
        raise GorgetConfigError("The 'verify' section must be a list of steps")
    verify_steps = [_parse_verify_step(step) for step in raw_verify]

    raw_post = raw.get("post", [])
    if not isinstance(raw_post, list):
        raise GorgetConfigError("The 'post' section must be a list of steps")
    post_steps = [_parse_post_step(step) for step in raw_post]

    raw_accepted_checksums = raw.get("accepted-checksums", [])
    if not isinstance(raw_accepted_checksums, list):
        raise GorgetConfigError("The 'accepted-checksums' section must be a list of entries")
    accepted_checksum_entries = [
        _parse_accepted_checksum_entry(entry) for entry in raw_accepted_checksums
    ]

    return PipelineSpec(
        package=raw.get("package"),
        fetch=fetch_steps,
        transform=TransformSection(steps=transform_steps),
        toolchain=ToolchainSection(entries=toolchain_entries),
        verify=VerifySection(steps=verify_steps),
        policy=_parse_policy_section(raw, config_dir, variables=variables),
        patches=_parse_list_section(raw, "patches", PatchesSection, "entries"),
        post=PostSection(steps=post_steps),
        publish=_parse_publish_section(raw),
        accepted_checksums=AcceptedChecksumsSection(entries=accepted_checksum_entries),
    )


def _parse_list_section(raw: dict, key: str, section_cls: type, field_name: str):
    if key not in raw:
        return section_cls()
    value = raw[key]
    if not isinstance(value, list):
        raise GorgetConfigError(f"The '{key}' section must be a list")
    return section_cls(**{field_name: value})


def build_pipeline_spec(path: Path, *, substitution_vars: SubstitutionVars) -> PipelineSpec:
    raw = load_yaml(path)
    substituted = walk_and_substitute(raw, substitution_vars)
    assert isinstance(substituted, dict)
    return parse_pipeline_spec(substituted, config_dir=path.parent, variables=substitution_vars)


__all__ = [
    "build_pipeline_spec",
    "load_yaml",
    "parse_pipeline_spec",
]
