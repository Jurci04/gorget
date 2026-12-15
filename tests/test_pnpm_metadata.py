import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from gorget.exceptions import GorgetConfigError
from gorget.transform.vendor.pnpm import PnpmVendor
from gorget.transform.vendor.pnpm_metadata import (
    _canonicalize,
    _check_packument,
    _hydrate,
    complete_cold_metadata,
)


def test_canonicalize_index_preserves_headers_offsets_and_fragment_bytes(tmp_path):
    path = tmp_path / "pkg.jsonl"
    header = b'{"etag":"W/abc"}'
    fragment = '{"description":"olá"}'.encode()
    index = {
        "name": "pkg",
        "distTags": {"z": "1", "a": "2"},
        "time": {"b": "x", "a": "y"},
        "versions": [["1", 0, len(fragment)]],
    }
    encoded = json.dumps(index).encode()
    path.write_bytes(
        b"pnpm-meta-v1 %d %d\n" % (len(header), len(encoded)) + header + encoded + fragment
    )
    _canonicalize(path)
    canonical = path.read_bytes()
    lead, body = canonical.split(b"\n", 1)
    _, hlen, ilen = lead.split()
    start, end = int(hlen), int(hlen) + int(ilen)
    assert body[:start] == header
    assert body[end:] == fragment
    decoded = json.loads(body[start:end])
    assert decoded == index
    assert list(decoded["distTags"]) == ["a", "z"]
    assert list(decoded["time"]) == ["a", "b"]
    _canonicalize(path)
    assert path.read_bytes() == canonical


def test_warm_then_verify_each_lockfile_without_verdict_and_fill_only_exact_miss(tmp_path, mocker):
    vendor = PnpmVendor()
    name = "@acme/widget"
    registry = "https://example.test/npm/"
    cache = tmp_path / "cache"
    verdict = cache / "pnpm/lockfile-verified.jsonl"
    verdict.parent.mkdir(parents=True)
    verdict.write_text("cached")
    full = cache / "pnpm/v13/metadata-full"
    dest = vendor._metadata_path(full, registry, name, True)
    modules = [tmp_path / "one", tmp_path / "two"]
    for module in modules:
        module.mkdir()
        (module / "pnpm-lock.yaml").write_text(
            json.dumps(
                {
                    "packages": {
                        "@acme/widget@1.2.3": {"resolution": {"integrity": "sha512-abc"}},
                    }
                }
            )
        )
    checks = []

    def run(manager, command, *, env=None):
        if "config" in command:
            return CompletedProcess(command, 0, json.dumps({registry: {"scopes": ["@acme"]}}), "")
        assert not verdict.exists()
        assert env["XDG_CACHE_HOME"] == str(cache)
        assert env["NO_GRAPHICS"] == "1"
        assert {"--no-trust-lockfile", "--ignore-scripts", "--frozen-lockfile"} <= set(command)
        offline = "--offline" in command
        checks.append((manager.workspace, offline))
        if offline and manager.workspace == modules[1] and not dest.exists():
            return CompletedProcess(
                command,
                1,
                "",
                (f"ERR_PNPM_NO_OFFLINE_META: Failed to resolve {name} in package mirror {dest}\n"),
            )
        verdict.write_text("cached")
        return CompletedProcess(command, 0, "", "")

    def download(url, pkg, path):
        assert (url, pkg, path) == (registry.rstrip("/"), name, dest)
        path.parent.mkdir(parents=True)
        path.write_text(
            "{}\n"
            + json.dumps(
                {
                    "name": name,
                    "versions": {
                        "1.2.3": {"dist": {"integrity": "sha512-abc"}},
                        "1.2.2": {"dist": {"integrity": "sha512-history"}},
                    },
                }
            )
        )

    mocker.patch(
        "gorget.transform.vendor.pnpm_metadata.PackageManager.run", autospec=True, side_effect=run
    )
    fetched = mocker.patch.object(vendor, "_download_packument", side_effect=download)
    complete_cold_metadata(vendor, modules, cache, tmp_path / "store", ["pnpm"])
    assert checks == [
        (modules[0], False),
        (modules[1], False),
        (modules[0], True),
        (modules[1], True),
        (modules[1], True),
        (modules[0], True),
    ]
    assert not verdict.exists()
    assert "sha512-history" in dest.read_text()
    fetched.assert_called_once()


@pytest.mark.parametrize(
    ("registry", "key"),
    [
        ("https://user:secret@example.test", "lib@1.2.3"),
        ("https://other.test", "lib@1.2.3"),
        ("https://example.test", "lib@file:../archive.tgz"),
        ("https://example.test", "lib@https://other.test/archive.tgz"),
    ],
)
def test_unmatched_registry_and_nonregistry_pins_never_fetch(tmp_path, mocker, registry, key):
    vendor = PnpmVendor()
    download = mocker.patch.object(vendor, "_download_packument")
    dest = vendor._metadata_path(tmp_path, "https://example.test", "lib", True)
    with pytest.raises(GorgetConfigError, match="does not match a registry pin") as error:
        _hydrate(
            vendor,
            "lib",
            dest,
            tmp_path,
            {registry: {"scopes": ["@"]}},
            {key: {"resolution": {"integrity": "sha512-abc"}}},
        )
    assert "secret" not in str(error.value)
    download.assert_not_called()


@pytest.mark.parametrize('prefix_first', [True, False])
def test_hydrate_uses_matching_route_for_same_mirror(tmp_path, mocker, prefix_first):
    vendor = PnpmVendor()
    registry = 'http://[::1]:8080'
    routes = [(registry, {'prefix': 'corp'}), (registry + '/', {'scopes': ['@']})]
    dest = tmp_path / 'http%3A+%5B%3A%3A1%5D+8080/lib.jsonl'
    download = mocker.patch.object(vendor, '_download_packument')
    check = mocker.patch('gorget.transform.vendor.pnpm_metadata._check_packument')
    _hydrate(vendor, 'lib', dest, tmp_path, dict(routes if prefix_first else reversed(routes)),
             {'lib@1.2.3': {'resolution': {'integrity': 'sha512-pin'}}})
    download.assert_called_once_with(registry, 'lib', dest)
    check.assert_called_once_with(dest, 'lib', {'1.2.3': 'sha512-pin'})


def test_scoped_miss_never_fetches_private_package_from_default_registry(tmp_path, mocker):
    vendor = PnpmVendor()
    download = mocker.patch.object(vendor, "_download_packument")
    name = "@acme/widget"
    default = "https://example.test"
    dest = vendor._metadata_path(tmp_path, default, name, True)
    with pytest.raises(GorgetConfigError, match="does not match a registry pin"):
        _hydrate(
            vendor,
            name,
            dest,
            tmp_path,
            {
                default: {"scopes": ["@"]},
                "https://private.test": {"scopes": ["@acme"]},
            },
            {f"{name}@1.2.3": {"resolution": {"integrity": "sha512-abc"}}},
        )
    download.assert_not_called()


@pytest.mark.parametrize("version", ["1.0.0", "2.0.0"])
def test_missing_or_changed_registry_pin_fails_closed(tmp_path: Path, version):
    path = tmp_path / "lib.jsonl"
    path.write_text('{}\n{"name":"lib","versions":{"1.0.0":{"dist":{"integrity":"sha512-A"}}}}')
    with pytest.raises(GorgetConfigError, match=f"Registry integrity.*lib@{version}"):
        _check_packument(path, "lib", {version: "sha512-B"})
