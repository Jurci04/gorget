"""Build from Gorget's published Go archives, using only a local module proxy."""

import json
import shutil
import subprocess
import tarfile
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from gorget.cli import main

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not shutil.which("git") or not shutil.which("go"), reason="requires git and go"
    ),
]

MODULE = "example.org/message"


@pytest.fixture
def demo_go_repo(tmp_path, monkeypatch):
    proxy = tmp_path / "proxy"
    versions = proxy / MODULE / "@v"
    versions.mkdir(parents=True)
    module_file = f"module {MODULE}\n\ngo 1.21\n"
    for version, message in [("v1.0.0", "old"), ("v1.5.2", "fixed")]:
        (versions / f"{version}.mod").write_text(module_file)
        (versions / f"{version}.info").write_text(
            json.dumps(
                {
                    "Version": version,
                    "Time": "2024-01-01T00:00:00Z",
                }
            )
        )
        with ZipFile(versions / f"{version}.zip", "w") as archive:
            prefix = f"{MODULE}@{version}/"
            archive.writestr(prefix + "go.mod", module_file)
            archive.writestr(prefix + "message.go", f'package message\nconst Text = "{message}"\n')
    (versions / "list").write_text("v1.0.0\nv1.5.2\n")
    monkeypatch.setenv("GOPROXY", proxy.as_uri())
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "modcache"))
    monkeypatch.setenv("GOSUMDB", "off")
    monkeypatch.setenv("GOTOOLCHAIN", "local")
    monkeypatch.setenv("GOWORK", "off")

    repo = tmp_path / "upstream"
    repo.mkdir()
    (repo / "go.mod").write_text(f"module example.org/demo\n\ngo 1.21\n\nrequire {MODULE} v1.0.0\n")
    (repo / "main.go").write_text(
        f'package main\nimport ("fmt"; "{MODULE}")\nfunc main() {{ fmt.Println(message.Text) }}\n'
    )
    subprocess.run(["go", "mod", "tidy"], cwd=repo, check=True)
    subprocess.run(["go", "mod", "vendor"], cwd=repo, check=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-m",
            "Ship the old vendor tree",
        ],
        cwd=repo,
        check=True,
    )
    return repo


def run_pipeline(tmp_path: Path, repo: Path, *, bump: bool) -> int:
    package = tmp_path / "package"
    package.mkdir()
    (package / "demo.spec").write_text("Name: demo\nVersion: 1.0.0\nRelease: 1\n")
    deps = "demo.dependencies.yaml"
    (tmp_path / deps).write_text(
        yaml.safe_dump(
            {
                "go": [{"dependency": MODULE, "version": "v1.5.2"}],
            }
        )
    )
    steps = [{"type": "vendor", "ecosystem": "go"}]
    if bump:
        steps.insert(0, {"type": "vendor-bump", "ecosystem": "go", "deps": deps})
    pipeline = tmp_path / "pipeline.yaml"
    pipeline.write_text(
        yaml.safe_dump(
            {
                "fetch": [{"type": "git", "repo": str(repo), "ref": "main"}],
                "transform": steps,
                "policy": {"vendor-constraints": {"deps": deps}},
            }
        )
    )
    return main(
        [
            "--version",
            "1.0.0",
            "--old-version",
            "1.0.0",
            "--package-dir",
            str(package),
            "--pipeline-file",
            str(pipeline),
            "--output-dir",
            str(tmp_path / "output"),
        ]
    )


def test_git_fetch_vendor_bump_vendor_with_real_tools(tmp_path, demo_go_repo, monkeypatch):
    assert run_pipeline(tmp_path, demo_go_repo, bump=True) == 0

    output = tmp_path / "output"
    build = tmp_path / "build"
    with tarfile.open(output / "demo-1.0.0.tar.gz") as source:
        source.extractall(build, filter="data")
    root = build / "demo-1.0.0"
    # Model RPM %prep: use the separately published vendor tree, not upstream's copy.
    if (root / "vendor").exists():
        shutil.rmtree(root / "vendor")
    with tarfile.open(output / "demo-vendor.tar.gz") as vendor:
        vendor.extractall(root, filter="data")

    monkeypatch.setenv("GOPROXY", "off")
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "empty-modcache"))
    binary = build / "demo"
    subprocess.run(
        ["go", "build", "-buildvcs=false", "-mod=vendor", "-o", binary, "."], cwd=root, check=True
    )
    info = subprocess.check_output(["go", "version", "-m", binary], text=True)
    assert ["dep", MODULE, "v1.5.2"] in [line.split()[:3] for line in info.splitlines()]
    assert subprocess.check_output([binary], text=True).strip() == "fixed"


def test_unapplied_go_floor_blocks_publication(tmp_path, demo_go_repo):
    assert run_pipeline(tmp_path, demo_go_repo, bump=False) == 2

    output = tmp_path / "output"
    assert {path.name for path in output.iterdir()} == {"report.json"}
    report = json.loads((output / "report.json").read_text())
    policy = next(stage for stage in report["stages"] if stage["name"] == "policy")
    assert policy["status"] == "failed"
    (check,) = policy["details"]
    assert (check["type"], check["target"], check["status"]) == (
        "vendor-constraints",
        MODULE,
        "failed",
    )
    assert "v1.0.0" in check["reason"] and "v1.5.2" in check["reason"]
