"""Tests for .plcproj inventory and membership editing (project_handler.py).

Uses a real-world .plcproj (copied into a tmp dir, never mutated in place)
from node-ads-plc-testproject as ground truth for the MSBuild schema.
"""

import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from twincat_validator.project_handler import TwinCATProject, find_plcproj

_REAL_PROJECT_SRC = Path(
    r"C:\Users\X9\Documents\Repos\node-ads-plc-testproject\nodeAdsPlayground"
)

pytestmark = pytest.mark.skipif(
    not _REAL_PROJECT_SRC.exists(), reason="node-ads-plc-testproject not available"
)

_NEW_POU_CONTENT = """<?xml version="1.0" encoding="utf-8"?>
<TcPlcObject Version="1.1.0.1">
  <POU Name="FB_NewThing" Id="{12345678-1234-1234-1234-123456789012}" SpecialFunc="None">
    <Declaration><![CDATA[FUNCTION_BLOCK FB_NewThing
VAR
END_VAR
]]></Declaration>
    <Implementation>
      <ST><![CDATA[]]></ST>
    </Implementation>
  </POU>
</TcPlcObject>"""


@pytest.fixture
def project_copy(tmp_path):
    """Copy the real test project into a tmp dir and return its .plcproj path."""
    dest = tmp_path / "nodeAdsPlayground"
    shutil.copytree(_REAL_PROJECT_SRC, dest)
    plcproj = next(dest.glob("*.plcproj"))
    return plcproj


def test_find_plcproj_from_nested_file(project_copy):
    nested = project_copy.parent / "Trampoline" / "Tests" / "FailLeaf.TcPOU"
    assert find_plcproj(nested) == project_copy


def test_scan_matches_disk_with_no_discrepancies(project_copy):
    result = TwinCATProject(project_copy).scan()

    assert result["total_compile_items"] == sum(result["inventory"].values())
    assert result["dangling"] == []
    assert result["orphaned"] == []
    assert any(f["include"] == "POUs\\MAIN.TcPOU" for f in result["files"])
    assert result["inventory"][".TcPOU"] > 0
    assert result["inventory"][".TcDUT"] > 0
    assert result["inventory"][".TcGVL"] > 0
    assert result["inventory"][".TcIO"] > 0
    assert result["inventory"]["other"] >= 1  # PlcTask.TcTTO


def test_scan_detects_dangling_and_orphaned_files(project_copy):
    root = project_copy.parent
    (root / "POUs" / "RPCTest.TcPOU").unlink()
    (root / "DUTs" / "ST_Untracked.TcDUT").write_text("<TcPlcObject/>", encoding="utf-8")

    result = TwinCATProject(project_copy).scan()

    assert any(d["include"] == "POUs\\RPCTest.TcPOU" for d in result["dangling"])
    assert any(o.endswith("ST_Untracked.TcDUT") for o in result["orphaned"])


def test_add_file_creates_nested_folders_and_is_idempotent(project_copy):
    root = project_copy.parent
    new_file = root / "NewFeature" / "Sub" / "FB_NewThing.TcPOU"
    new_file.parent.mkdir(parents=True)
    new_file.write_text(_NEW_POU_CONTENT, encoding="utf-8")

    project = TwinCATProject(project_copy)
    outcome = project.add_compile_item(new_file)
    project.save()

    assert outcome["changed"] is True
    assert outcome["added_folders"] == ["NewFeature", "NewFeature\\Sub"]

    reloaded = TwinCATProject(project_copy)
    assert reloaded.find_compile_item("NewFeature\\Sub\\FB_NewThing.TcPOU") is not None
    assert "NewFeature" in reloaded.folder_items()
    assert "NewFeature\\Sub" in reloaded.folder_items()

    # Idempotent: adding again is a no-op.
    outcome2 = reloaded.add_compile_item(new_file)
    assert outcome2 == {
        "changed": False,
        "reason": "already_in_project",
        "include": "NewFeature\\Sub\\FB_NewThing.TcPOU",
    }

    # File stays valid XML, and CRLF is preserved (every \n is part of \r\n).
    content = project_copy.read_text(encoding="utf-8", newline="")
    ET.fromstring(content)
    assert content.count("\n") == content.count("\r\n")


def test_remove_file_prunes_only_its_own_empty_folder_chain(project_copy):
    root = project_copy.parent
    new_file = root / "NewFeature" / "Sub" / "FB_NewThing.TcPOU"
    new_file.parent.mkdir(parents=True)
    new_file.write_text(_NEW_POU_CONTENT, encoding="utf-8")

    project = TwinCATProject(project_copy)
    project.add_compile_item(new_file)
    project.save()

    project = TwinCATProject(project_copy)
    outcome = project.remove_compile_item(new_file)
    project.save()

    assert outcome["changed"] is True
    assert outcome["removed_folders"] == ["NewFeature\\Sub", "NewFeature"]

    reloaded = TwinCATProject(project_copy)
    assert reloaded.find_compile_item("NewFeature\\Sub\\FB_NewThing.TcPOU") is None
    assert "NewFeature" not in reloaded.folder_items()
    assert "NewFeature\\Sub" not in reloaded.folder_items()
    # Pre-existing empty virtual folder elsewhere must be untouched.
    assert "VISUs" in reloaded.folder_items()
    # A folder still in use by other files must survive.
    assert "Trampoline" in reloaded.folder_items()
    assert "Trampoline\\Tests" in reloaded.folder_items()

    # Idempotent: removing again is a no-op.
    outcome2 = reloaded.remove_compile_item(new_file)
    assert outcome2 == {
        "changed": False,
        "reason": "not_in_project",
        "include": "NewFeature\\Sub\\FB_NewThing.TcPOU",
    }

    content = project_copy.read_text(encoding="utf-8", newline="")
    ET.fromstring(content)
    assert content.count("\n") == content.count("\r\n")


def test_remove_does_not_prune_folder_still_used_by_sibling_file(project_copy):
    root = project_copy.parent
    # Trampoline\Tests already has 4 files; removing one must not prune the folder.
    project = TwinCATProject(project_copy)
    outcome = project.remove_compile_item(root / "Trampoline" / "Tests" / "FailLeaf.TcPOU")
    project.save()

    assert outcome["changed"] is True
    assert outcome["removed_folders"] == []

    reloaded = TwinCATProject(project_copy)
    assert "Trampoline\\Tests" in reloaded.folder_items()
    assert reloaded.find_compile_item("Trampoline\\Tests\\FailLeaf.TcPOU") is None
    assert reloaded.find_compile_item("Trampoline\\Tests\\TestSequence.TcPOU") is not None
