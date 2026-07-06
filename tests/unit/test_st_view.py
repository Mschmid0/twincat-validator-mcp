"""Tests for the flat ST view over TwinCAT XML (st_view.py).

Covers: export_st produces clean ST with no XML/GUIDs; import_st round-trips
byte-identically when nothing changed; unchanged members keep their exact
original Id; a modified member keeps its Id but is reported "modified"; a
new member gets a fresh, deterministic (repeat-stable) Id; a removed member
disappears; a rename is reported as remove+add with a new Id (the documented
ceiling, not a bug); DUT/GVL/interface (no methods/properties) pass through.
"""

import re
import xml.etree.ElementTree as ET

import pytest

from twincat_validator.st_view import export_st, get_st_outline, import_st

_IDS_RE = re.compile(r'Name="(\w+)" Id="(\{[^}]+\})"')


def _ids(content: str) -> dict:
    return dict(_IDS_RE.findall(content))


@pytest.fixture
def fb_content(fixtures_dir):
    return (fixtures_dir / "fb_with_methods_and_properties.TcPOU").read_text(encoding="utf-8")


def test_export_st_has_no_xml_or_guids(fb_content):
    st = export_st(fb_content, ".TcPOU")

    assert "<" not in st
    assert "CDATA" not in st
    assert "Id=" not in st
    assert "FUNCTION_BLOCK FB_Widget" in st
    assert "METHOD DoWork : BOOL" in st
    assert "END_METHOD" in st
    assert "PROPERTY Value : INT" in st
    assert "GET" in st and "END_GET" in st
    assert "SET" in st and "END_SET" in st
    assert "END_FUNCTION_BLOCK" in st
    # Empty placeholder VAR/END_VAR on Get/Set accessors is noise, not shown.
    assert "VAR\nEND_VAR" not in st


def test_noop_roundtrip_is_byte_identical(fb_content):
    st = export_st(fb_content, ".TcPOU")
    new_content, summary = import_st(fb_content, ".TcPOU", st)

    assert new_content == fb_content
    assert summary["methods"]["unchanged"] == ["DoWork"]
    assert set(summary["properties"]["unchanged"]) == {"Value", "Enabled"}
    assert summary["methods"]["modified"] == summary["methods"]["added"] == []
    assert summary["methods"]["removed"] == []


def test_modified_method_keeps_its_id(fb_content):
    st = export_st(fb_content, ".TcPOU")
    edited = st.replace("_value := _value + 1;", "_value := _value + 2;")

    new_content, summary = import_st(fb_content, ".TcPOU", edited)

    assert summary["methods"]["modified"] == ["DoWork"]
    orig_ids, new_ids = _ids(fb_content), _ids(new_content)
    assert new_ids["DoWork"] == orig_ids["DoWork"]
    assert "_value := _value + 2;" in new_content
    ET.fromstring(new_content)  # still well-formed


def test_added_method_gets_deterministic_id(fb_content):
    st = export_st(fb_content, ".TcPOU")
    edited = st.replace(
        "END_METHOD\n\nPROPERTY Value",
        "END_METHOD\n\nMETHOD NewOne : BOOL\nNewOne := TRUE;\nEND_METHOD\n\nPROPERTY Value",
    )

    new_content_1, summary = import_st(fb_content, ".TcPOU", edited)
    new_content_2, _ = import_st(fb_content, ".TcPOU", edited)

    assert summary["methods"]["added"] == ["NewOne"]
    ids1, ids2 = _ids(new_content_1), _ids(new_content_2)
    assert "NewOne" in ids1
    assert ids1["NewOne"] == ids2["NewOne"]  # deterministic: same edit -> same new Id
    assert ids1["NewOne"] not in set(_ids(fb_content).values())  # genuinely new
    ET.fromstring(new_content_1)


def test_removed_property_disappears_others_untouched(fb_content):
    st = export_st(fb_content, ".TcPOU")
    edited = re.sub(r"PROPERTY Enabled.*?END_PROPERTY\n\n", "", st, flags=re.DOTALL)

    new_content, summary = import_st(fb_content, ".TcPOU", edited)

    assert summary["properties"]["removed"] == ["Enabled"]
    assert "Enabled" not in _ids(new_content)
    orig_ids, new_ids = _ids(fb_content), _ids(new_content)
    assert new_ids["Value"] == orig_ids["Value"]
    assert new_ids["DoWork"] == orig_ids["DoWork"]
    ET.fromstring(new_content)


def test_rename_is_remove_plus_add_not_id_preserving(fb_content):
    """Documented ceiling: renaming looks like delete-old + add-new."""
    st = export_st(fb_content, ".TcPOU")
    renamed = st.replace("METHOD DoWork : BOOL", "METHOD DoWorkRenamed : BOOL").replace(
        "DoWork := TRUE;", "DoWorkRenamed := TRUE;"
    )

    new_content, summary = import_st(fb_content, ".TcPOU", renamed)

    assert summary["methods"]["removed"] == ["DoWork"]
    assert summary["methods"]["added"] == ["DoWorkRenamed"]
    new_ids = _ids(new_content)
    assert "DoWork" not in new_ids
    assert new_ids["DoWorkRenamed"] != _ids(fb_content)["DoWork"]


@pytest.mark.parametrize(
    "fixture_name,suffix",
    [
        ("valid_struct.TcDUT", ".TcDUT"),
        ("valid_gvl.TcGVL", ".TcGVL"),
        ("valid_interface.TcIO", ".TcIO"),
    ],
)
def test_simple_types_roundtrip_identically(fixtures_dir, fixture_name, suffix):
    content = (fixtures_dir / fixture_name).read_text(encoding="utf-8")
    st = export_st(content, suffix)

    assert "<" not in st
    assert "CDATA" not in st

    new_content, _ = import_st(content, suffix, st)
    assert new_content == content


def test_outline_has_signatures_but_no_bodies(fb_content):
    outline = get_st_outline(fb_content, ".TcPOU")

    assert "<" not in outline
    assert "Id=" not in outline
    assert "FUNCTION_BLOCK FB_Widget" in outline
    assert "VAR_INPUT" in outline  # main declaration (signature-relevant) kept
    assert "METHOD DoWork : BOOL" in outline
    assert "PROPERTY Value : INT  [get, set]" in outline
    assert "PROPERTY Enabled : BOOL  [get]" in outline
    assert "END_FUNCTION_BLOCK" in outline

    # No executable code or accessor bodies anywhere.
    assert "_value := _value + 1" not in outline
    assert "DoWork := TRUE" not in outline
    assert "Value := _value" not in outline
    assert "_value := Value" not in outline
    assert "GET" not in outline  # accessor bodies collapsed to a marker, no GET/END_GET block
    assert "SET" not in outline
    assert "END_METHOD" not in outline  # no body means nothing to close


@pytest.mark.parametrize(
    "fixture_name,suffix",
    [
        ("valid_struct.TcDUT", ".TcDUT"),
        ("valid_gvl.TcGVL", ".TcGVL"),
        ("valid_interface.TcIO", ".TcIO"),
    ],
)
def test_outline_of_bodyless_types_matches_export(fixtures_dir, fixture_name, suffix):
    """DUT/GVL/plain interfaces have no bodies to strip -- outline == export."""
    content = (fixtures_dir / fixture_name).read_text(encoding="utf-8")
    assert get_st_outline(content, suffix) == export_st(content, suffix)
