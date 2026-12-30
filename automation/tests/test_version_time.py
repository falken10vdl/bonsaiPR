# This file was generated with the assistance of an AI coding tool.
"""The add-on's version: date only by default, date and time with BONSAIPR_VERSION_TIME=1."""

import importlib.util
import os
import subprocess
import sys
import zipfile
from datetime import datetime

import pytest

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")
sys.path.insert(0, SCRIPTS)


def load(name):
    spec = importlib.util.spec_from_file_location(name.split("_")[0] + "_stage", os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_zip(folder, version, name="bonsaiPR_py313-0.9.0-alpha261230-windows-x64.zip"):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name)
    with zipfile.ZipFile(path, "w") as z:
        if version:
            z.writestr("bonsaiPR/blender_manifest.toml", f'schema_version = "1.0.0"\nversion = "{version}"\n')
    return path


@pytest.fixture
def stage1(tmp_path, monkeypatch):
    module = load("01_build_bonsaiPR_addons")
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "Frankenstein_build-0.9.0-alpha2612301628"], cwd=source, check=True)
    monkeypatch.setattr(module, "SOURCE_DIR", str(source))
    monkeypatch.setattr(module, "BUILD_BASE_DIR", str(tmp_path / "build"))
    monkeypatch.setattr(module, "SOURCE_BASE_BRANCH", "v0.9.0")
    monkeypatch.delenv("BONSAIPR_VERSION_TIME", raising=False)
    module.dist = str(tmp_path / "build" / "src" / "bonsaiPR" / "dist")
    return module


def test_date_only_by_default(stage1):
    assert stage1.get_version_stamp() == datetime.now().strftime("%y%m%d")


def test_time_comes_from_the_build_branch(stage1, monkeypatch):
    monkeypatch.setenv("BONSAIPR_VERSION_TIME", "1")
    assert stage1.get_version_stamp() == "2612301628"


def test_time_needs_a_build_branch(stage1, monkeypatch):
    monkeypatch.setenv("BONSAIPR_VERSION_TIME", "1")
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/v0.9.0"], cwd=stage1.SOURCE_DIR, check=True)
    with pytest.raises(RuntimeError):
        stage1.get_version_stamp()


@pytest.mark.parametrize(
    "version, ok",
    [("0.9.0-alpha2612301628", True), ("0.9.0-alpha261230", False), ("0.9.1-alpha2612301628", False), (None, False)],
)
def test_zip_check_compares_the_whole_version(stage1, monkeypatch, version, ok):
    monkeypatch.setenv("BONSAIPR_VERSION_TIME", "1")
    make_zip(stage1.dist, version)
    assert stage1.check_zip_versions() is ok


@pytest.mark.parametrize("version", ["0.9.0-alpha261230", "0.9.0-alpha2612301628"])
def test_feed_states_the_version_in_the_zip(tmp_path, version):
    stage2 = load("02_upload_to_falken10vdl")
    path = make_zip(tmp_path, version)
    assert stage2.feed_version(path, "Frankenstein_bonsaiPR_py313-0.9.0-alpha2612301628-windows-x64.zip") == version


def test_feed_falls_back_to_the_asset_name(tmp_path):
    stage2 = load("02_upload_to_falken10vdl")
    path = make_zip(tmp_path, None)
    name = "Frankenstein_bonsaiPR_py313-0.9.0-alpha2612301628-windows-x64.zip"
    assert stage2.feed_version(path, name) == "0.9.0-alpha261230"
