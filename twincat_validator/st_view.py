"""Flat Structured-Text view over TwinCAT XML files.

`export_st` gives an agent a single, clean ST-only view of a POU/interface/
DUT/GVL -- no XML, no GUIDs, no CDATA wrapper. `import_st` takes an edited
copy of that same view back and patches the ORIGINAL XML in place.

Unlike a from-scratch XML<->ST converter (which must invent a fresh GUID for
every element on every conversion because the intermediate text has nowhere
to keep them), `import_st` never regenerates the file: it matches each
Method/Property/Get/Set by name against the original XML and replaces only
its Declaration/Implementation CDATA text, so the Id attribute is untouched
by construction for anything not renamed or removed. A genuinely new element
(name not found in the original) gets a fresh Id -- it never had one -- and
that Id is *deterministic* (seeded from the container+element name, reusing
`_deterministic_guid`), so re-running the same edit twice yields byte-
identical output, matching this repo's determinism guarantee elsewhere.

Ceiling: a renamed method/property is indistinguishable from "old one
deleted, new one added" under name-matching, so it gets a new Id instead of
keeping its old one. Fixing that would need positional/diff matching, which
is real complexity for a corner case -- not built speculatively.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from twincat_validator._server_helpers import _deterministic_guid
from twincat_validator.oop_index import _extract_header_info

_CONTAINER_TAG = {".TcPOU": "POU", ".TcIO": "Itf", ".TcDUT": "DUT", ".TcGVL": "GVL"}
_FOOTER_KEYWORD = {
    "FUNCTION_BLOCK": "END_FUNCTION_BLOCK",
    "FUNCTION": "END_FUNCTION",
    "PROGRAM": "END_PROGRAM",
    "INTERFACE": "END_INTERFACE",
}
_MEMBER_HEADER_RE = re.compile(
    r"(?i)^\s*(?:METHOD|PROPERTY)\s+"
    r"(?:PUBLIC|PRIVATE|PROTECTED|INTERNAL|ABSTRACT|FINAL|OVERRIDE)*\s*"
    r"([A-Za-z_]\w*)"
)
# Any block-opening header line whose keyword must stay in the declaration
# even when there's no VAR block at all (so _split_decl_impl doesn't sweep it
# into the implementation). Covers both member headers (METHOD/PROPERTY) and
# the top-level POU/interface header (FUNCTION_BLOCK/FUNCTION/PROGRAM/INTERFACE).
_ANY_HEADER_RE = re.compile(
    r"(?i)^\s*(?:METHOD|PROPERTY|FUNCTION_BLOCK|FUNCTION|PROGRAM|INTERFACE)\b"
)


def _decl_span(text: str) -> Optional[tuple]:
    m = re.search(r"<Declaration>\s*<!\[CDATA\[(.*?)\]\]>\s*</Declaration>", text, re.DOTALL)
    return (m.group(1), m.span(1)) if m else None


def _impl_span(text: str) -> Optional[tuple]:
    m = re.search(
        r"<Implementation>\s*<ST>\s*<!\[CDATA\[(.*?)\]\]>\s*</ST>\s*</Implementation>",
        text,
        re.DOTALL,
    )
    return (m.group(1), m.span(1)) if m else None


def _attr(tag_open: str, name: str) -> str:
    m = re.search(rf'{name}="([^"]*)"', tag_open)
    return m.group(1) if m else ""


def _indent_before(content: str, tag: str, default: str) -> str:
    m = re.search(rf"(?m)^([ \t]*)<{tag}\b", content)
    return m.group(1) if m else default


@dataclass
class _Member:
    kind: str  # "Method" or "Property"
    name: str
    id: str
    decl: str
    impl: Optional[str]  # None = no <Implementation> tag in original
    full_span: tuple  # span of the whole <Method>...</Method> block
    get_id: Optional[str] = None
    get_decl: str = ""
    get_impl: Optional[str] = None
    set_id: Optional[str] = None
    set_decl: str = ""
    set_impl: Optional[str] = None


def _parse_members(content: str) -> list[_Member]:
    members: list[_Member] = []
    for m in re.finditer(r"<Method\b([^>]*)>(.*?)</Method>", content, re.DOTALL):
        attrs, body = m.group(1), m.group(2)
        decl = _decl_span(body)
        impl = _impl_span(body)
        members.append(
            _Member(
                kind="Method",
                name=_attr(attrs, "Name"),
                id=_attr(attrs, "Id"),
                decl=decl[0] if decl else "",
                impl=impl[0] if impl else None,
                full_span=m.span(),
            )
        )
    for m in re.finditer(r"<Property\b([^>]*)>(.*?)</Property>", content, re.DOTALL):
        attrs, body = m.group(1), m.group(2)
        # Property's own declaration is bounded to before the first Get/Set tag.
        boundary = len(body)
        for bt in ("Get", "Set"):
            bm = re.search(rf"<{bt}\b", body)
            if bm and bm.start() < boundary:
                boundary = bm.start()
        decl = _decl_span(body[:boundary])
        member = _Member(
            kind="Property",
            name=_attr(attrs, "Name"),
            id=_attr(attrs, "Id"),
            decl=decl[0] if decl else "",
            impl=None,
            full_span=m.span(),
        )
        get_m = re.search(r"<Get\b([^>]*)>(.*?)</Get>", body, re.DOTALL)
        if get_m:
            member.get_id = _attr(get_m.group(1), "Id")
            gd, gi = _decl_span(get_m.group(2)), _impl_span(get_m.group(2))
            member.get_decl = gd[0] if gd else ""
            member.get_impl = gi[0] if gi else None
        set_m = re.search(r"<Set\b([^>]*)>(.*?)</Set>", body, re.DOTALL)
        if set_m:
            member.set_id = _attr(set_m.group(1), "Id")
            sd, si = _decl_span(set_m.group(2)), _impl_span(set_m.group(2))
            member.set_decl = sd[0] if sd else ""
            member.set_impl = si[0] if si else None
        members.append(member)
    return members


def _member_name(text: str) -> str:
    m = _MEMBER_HEADER_RE.match(text)
    return m.group(1) if m else ""


def _split_decl_impl(text: str) -> tuple:
    """Split a flat METHOD/GET/SET body into (declaration, implementation).

    Heuristic: declaration runs through the last END_VAR line encountered
    before any non-blank body line; everything after is implementation.
    Same heuristic class as tc3tools's converter -- a body that itself
    contains the literal text "END_VAR" (e.g. inside a string/comment)
    could misfire; that's a known, accepted ceiling, not silently wrong.
    """
    lines = text.splitlines()
    last_end_var = -1
    for i, line in enumerate(lines):
        if re.match(r"(?i)^\s*END_VAR\b", line):
            last_end_var = i
    if last_end_var == -1 and lines and _ANY_HEADER_RE.match(lines[0]):
        # A block-opening header line with no VAR blocks at all is still
        # part of the declaration, not the implementation. GET/SET bodies
        # have no header line of their own, so this doesn't apply to them.
        last_end_var = 0
    decl = "\n".join(lines[: last_end_var + 1]).strip("\n")
    impl = "\n".join(lines[last_end_var + 1 :]).strip("\n")
    return decl, impl


def _parse_flat_members(text: str) -> list[dict]:
    """Parse METHOD/PROPERTY blocks out of edited flat ST text, in order."""
    blocks = []
    pattern = re.compile(
        r"^[ \t]*(?P<kind>METHOD|PROPERTY)\b(?P<body>.*?)^END_(?P=kind)[ \t]*$",
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    for m in pattern.finditer(text):
        kind = m.group("kind").upper()
        header_and_body = m.group(0)
        # Strip the trailing END_METHOD/END_PROPERTY line back off.
        body_only = header_and_body.rsplit("\n", 1)[0] if "\n" in header_and_body else ""
        name = _member_name(header_and_body)
        if kind == "METHOD":
            decl, impl = _split_decl_impl(body_only)
            blocks.append({"kind": "Method", "name": name, "decl": decl, "impl": impl})
        else:
            get_m = re.search(
                r"^[ \t]*GET\b(?P<gbody>.*?)^END_GET[ \t]*$",
                body_only,
                re.MULTILINE | re.DOTALL | re.IGNORECASE,
            )
            set_m = re.search(
                r"^[ \t]*SET\b(?P<sbody>.*?)^END_SET[ \t]*$",
                body_only,
                re.MULTILINE | re.DOTALL | re.IGNORECASE,
            )
            header_line = body_only.splitlines()[0] if body_only else ""
            get_decl = get_impl = set_decl = set_impl = None
            if get_m:
                get_decl, get_impl = _split_decl_impl(get_m.group("gbody"))
                if not get_decl.strip():
                    get_decl = "VAR\nEND_VAR"  # export_st omits the empty placeholder
            if set_m:
                set_decl, set_impl = _split_decl_impl(set_m.group("sbody"))
                if not set_decl.strip():
                    set_decl = "VAR\nEND_VAR"
            blocks.append(
                {
                    "kind": "Property",
                    "name": name,
                    "decl": header_line.strip(),
                    "has_get": get_m is not None,
                    "get_decl": get_decl or "",
                    "get_impl": get_impl or "",
                    "has_set": set_m is not None,
                    "set_decl": set_decl or "",
                    "set_impl": set_impl or "",
                }
            )
    return blocks


def _is_empty_var_block(decl: str) -> bool:
    """True for a placeholder ``VAR / END_VAR`` with nothing declared inside.

    TwinCAT always writes a Declaration for Get/Set accessors even when they
    have no local variables; the flat ST view omits that noise, and import_st
    re-synthesizes it (see _parse_flat_members) so the XML shape round-trips.
    """
    return bool(re.match(r"(?is)^\s*VAR\s*END_VAR\s*$", decl.strip()))


def _strip_footer(main_text: str) -> str:
    lines = main_text.rstrip().splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and re.match(
        r"(?i)^END_(FUNCTION_BLOCK|FUNCTION|PROGRAM|INTERFACE)\s*$", lines[-1].strip()
    ):
        lines.pop()
    return "\n".join(lines).strip("\n")


# ============================================================================
# get_st_outline
# ============================================================================


def get_st_outline(content: str, suffix: str) -> str:
    """Signature-only view: main declaration plus each Method/Property's
    declaration line -- no main Implementation, no method/GET/SET bodies.

    A Declaration CDATA block never contains executable statements (only the
    header line and VAR blocks), so reusing it verbatim already satisfies
    "no code" for the main section and for Methods (whose VAR_INPUT/VAR_OUTPUT
    blocks *are* the signature). GET/SET accessors take no parameters, so
    their Declaration is just a local-VAR placeholder with nothing
    signature-relevant in it -- shown as a bare [get, set] marker instead.
    """
    tag = _CONTAINER_TAG.get(suffix)
    if tag is None:
        raise ValueError(f"Unsupported file type for ST view: {suffix}")

    main_decl_span = _decl_span(content)
    main_decl = main_decl_span[0] if main_decl_span else ""

    if suffix in (".TcDUT", ".TcGVL"):
        return main_decl.strip() + "\n"

    pou_type, _, _, _ = _extract_header_info(main_decl)
    parts = [main_decl.rstrip()]

    for member in _parse_members(content):
        parts.append("")
        if member.kind == "Method":
            parts.append(member.decl.rstrip())
        else:
            accessors = []
            if member.get_id is not None:
                accessors.append("get")
            if member.set_id is not None:
                accessors.append("set")
            marker = f"  [{', '.join(accessors)}]" if accessors else ""
            parts.append(member.decl.rstrip() + marker)

    footer = _FOOTER_KEYWORD.get(pou_type)
    if footer:
        parts.append("")
        parts.append(footer)

    return "\n".join(parts).strip("\n") + "\n"


# ============================================================================
# export_st
# ============================================================================


def export_st(content: str, suffix: str) -> str:
    """Assemble a single flat ST view of a TwinCAT XML file's content."""
    tag = _CONTAINER_TAG.get(suffix)
    if tag is None:
        raise ValueError(f"Unsupported file type for ST view: {suffix}")

    main_decl_span = _decl_span(content)
    main_decl = main_decl_span[0] if main_decl_span else ""

    if suffix in (".TcDUT", ".TcGVL"):
        return main_decl.strip() + "\n"

    pou_type, _, _, _ = _extract_header_info(main_decl)
    parts = [main_decl.rstrip()]

    if suffix == ".TcPOU":
        # Bound the main <Implementation> search to before the first Method/Property.
        boundary = len(content)
        for bt in ("Method", "Property"):
            bm = re.search(rf"<{bt}\b", content)
            if bm and bm.start() < boundary:
                boundary = bm.start()
        impl = _impl_span(content[:boundary])
        if impl and impl[0].strip():
            parts.append("")
            parts.append(impl[0].strip())

    for member in _parse_members(content):
        parts.append("")
        if member.kind == "Method":
            parts.append(member.decl.rstrip())
            if member.impl and member.impl.strip():
                parts.append(member.impl.strip())
            parts.append("END_METHOD")
        else:
            parts.append(member.decl.rstrip())
            if member.get_id is not None:
                parts.append("GET")
                if member.get_decl.strip() and not _is_empty_var_block(member.get_decl):
                    parts.append(member.get_decl.strip())
                if member.get_impl and member.get_impl.strip():
                    parts.append(member.get_impl.strip())
                parts.append("END_GET")
            if member.set_id is not None:
                parts.append("SET")
                if member.set_decl.strip() and not _is_empty_var_block(member.set_decl):
                    parts.append(member.set_decl.strip())
                if member.set_impl and member.set_impl.strip():
                    parts.append(member.set_impl.strip())
                parts.append("END_SET")
            parts.append("END_PROPERTY")

    footer = _FOOTER_KEYWORD.get(pou_type)
    if footer:
        parts.append("")
        parts.append(footer)

    return "\n".join(parts).strip("\n") + "\n"


# ============================================================================
# import_st
# ============================================================================


def _replace_span(text: str, span: tuple, new_inner: str) -> str:
    start, end = span
    return text[:start] + new_inner + text[end:]


def _build_method_xml(indent: str, name: str, guid: str, decl: str, impl: str) -> str:
    child = indent + "  "
    lines = [f'{indent}<Method Name="{name}" Id="{guid}">']
    lines.append(f"{child}<Declaration><![CDATA[{decl}]]></Declaration>")
    lines.append(f"{child}<Implementation>")
    lines.append(f"{child}  <ST><![CDATA[{impl}]]></ST>")
    lines.append(f"{child}</Implementation>")
    lines.append(f"{indent}</Method>")
    return "\n".join(lines)


def _build_property_xml(indent: str, name: str, ids: dict, block: dict) -> str:
    child = indent + "  "
    lines = [f'{indent}<Property Name="{name}" Id="{ids["property"]}">']
    lines.append(f"{child}<Declaration><![CDATA[{block['decl']}]]></Declaration>")
    if block.get("has_get"):
        lines.append(f'{child}<Get Name="Get" Id="{ids["get"]}">')
        lines.append(f"{child}  <Declaration><![CDATA[{block['get_decl']}]]></Declaration>")
        lines.append(f"{child}  <Implementation>")
        lines.append(f"{child}    <ST><![CDATA[{block['get_impl']}]]></ST>")
        lines.append(f"{child}  </Implementation>")
        lines.append(f"{child}</Get>")
    if block.get("has_set"):
        lines.append(f'{child}<Set Name="Set" Id="{ids["set"]}">')
        lines.append(f"{child}  <Declaration><![CDATA[{block['set_decl']}]]></Declaration>")
        lines.append(f"{child}  <Implementation>")
        lines.append(f"{child}    <ST><![CDATA[{block['set_impl']}]]></ST>")
        lines.append(f"{child}  </Implementation>")
        lines.append(f"{child}</Set>")
    lines.append(f"{indent}</Property>")
    return "\n".join(lines)


def import_st(content: str, suffix: str, new_st: str, container_name: str = "") -> tuple:
    """Patch `content` in place from an edited flat ST view. Returns (new_content, summary).

    `container_name` seeds deterministic Ids for newly-added members (falls
    back to the POU/Itf/DUT/GVL Name attribute already in `content` if omitted).
    """
    if suffix not in _CONTAINER_TAG:
        raise ValueError(f"Unsupported file type for ST view: {suffix}")

    if not container_name:
        cm = re.search(rf'<{_CONTAINER_TAG[suffix]}\b[^>]*\bName="([^"]+)"', content)
        container_name = cm.group(1) if cm else ""

    if suffix in (".TcDUT", ".TcGVL"):
        decl = _decl_span(content)
        new_content = _replace_span(content, decl[1], new_st.strip()) if decl else content
        return new_content, {"main_changed": bool(decl and decl[0].strip() != new_st.strip())}

    original_members = {m.name: m for m in _parse_members(content)}

    boundary = len(new_st)
    top_pattern = re.compile(
        r"^[ \t]*(?:METHOD|PROPERTY)\b", re.MULTILINE | re.IGNORECASE
    )
    tm = top_pattern.search(new_st)
    if tm:
        boundary = tm.start()
    main_text = _strip_footer(new_st[:boundary])
    new_main_decl, new_main_impl = _split_decl_impl(main_text)

    summary: dict = {"methods": {"modified": [], "added": [], "removed": [], "unchanged": []}}
    summary["properties"] = {"modified": [], "added": [], "removed": [], "unchanged": []}

    # --- main declaration / implementation ---
    main_decl_span = _decl_span(content)
    old_main_decl = main_decl_span[0] if main_decl_span else ""
    summary["main_changed"] = old_main_decl.strip() != new_main_decl.strip()
    new_content = content
    if main_decl_span:
        new_content = _replace_span(new_content, main_decl_span[1], new_main_decl)

    if suffix == ".TcPOU":
        impl_boundary = len(new_content)
        for bt in ("Method", "Property"):
            bm = re.search(rf"<{bt}\b", new_content)
            if bm and bm.start() < impl_boundary:
                impl_boundary = bm.start()
        impl_span = _impl_span(new_content[:impl_boundary])
        if impl_span:
            new_content = _replace_span(new_content, impl_span[1], new_main_impl)

    # --- members ---
    flat_members = _parse_flat_members(new_st)
    new_names = {b["name"] for b in flat_members}

    method_indent = _indent_before(new_content, "Method", "    ")
    property_indent = _indent_before(new_content, "Property", "    ")

    for block in flat_members:
        name = block["name"]
        original = original_members.get(name)

        if block["kind"] == "Method":
            if original is not None and original.kind == "Method":
                changed = (
                    original.decl.strip() != block["decl"].strip()
                    or (original.impl or "").strip() != block["impl"].strip()
                )
                new_content = _reparse_and_replace_method(
                    new_content, name, block["decl"], block["impl"]
                )
                summary["methods"]["modified" if changed else "unchanged"].append(name)
            else:
                guid = _deterministic_guid(f"{container_name}.Method.{name}")
                xml = _build_method_xml(method_indent, name, guid, block["decl"], block["impl"])
                new_content = _insert_before_close(new_content, suffix, xml)
                summary["methods"]["added"].append(name)
        else:
            if original is not None and original.kind == "Property":
                changed = (
                    original.decl.strip() != block["decl"].strip()
                    or (original.get_id is not None) != block["has_get"]
                    or original.get_decl.strip() != block["get_decl"].strip()
                    or (original.get_impl or "").strip() != block["get_impl"].strip()
                    or (original.set_id is not None) != block["has_set"]
                    or original.set_decl.strip() != block["set_decl"].strip()
                    or (original.set_impl or "").strip() != block["set_impl"].strip()
                )
                get_id = original.get_id or _deterministic_guid(
                    f"{container_name}.Property.{name}.Get"
                )
                set_id = original.set_id or _deterministic_guid(
                    f"{container_name}.Property.{name}.Set"
                )
                new_content = _reparse_and_replace_property(
                    new_content, name, block, get_id, set_id
                )
                summary["properties"]["modified" if changed else "unchanged"].append(name)
            else:
                ids = {
                    "property": _deterministic_guid(f"{container_name}.Property.{name}"),
                    "get": _deterministic_guid(f"{container_name}.Property.{name}.Get"),
                    "set": _deterministic_guid(f"{container_name}.Property.{name}.Set"),
                }
                xml = _build_property_xml(property_indent, name, ids, block)
                new_content = _insert_before_close(new_content, suffix, xml)
                summary["properties"]["added"].append(name)

    for name, original in original_members.items():
        if name in new_names:
            continue
        if original.kind == "Method":
            new_content = _remove_named_block(new_content, "Method", name)
            summary["methods"]["removed"].append(name)
        else:
            new_content = _remove_named_block(new_content, "Property", name)
            summary["properties"]["removed"].append(name)

    return new_content, summary


def _reparse_and_replace_method(content: str, name: str, decl: str, impl: str) -> str:
    for m in re.finditer(r"<Method\b([^>]*)>(.*?)</Method>", content, re.DOTALL):
        if _attr(m.group(1), "Name") == name:
            body = m.group(2)
            new_body = body
            d = _decl_span(body)
            if d:
                new_body = _replace_span(new_body, d[1], decl)
            i = _impl_span(new_body)
            if i:
                new_body = _replace_span(new_body, i[1], impl)
            return content[: m.start(2)] + new_body + content[m.end(2) :]
    return content


def _reparse_and_replace_property(
    content: str, name: str, block: dict, get_id: str, set_id: str
) -> str:
    for m in re.finditer(r"<Property\b([^>]*)>(.*?)</Property>", content, re.DOTALL):
        if _attr(m.group(1), "Name") != name:
            continue
        body = m.group(2)
        boundary = len(body)
        for bt in ("Get", "Set"):
            bm = re.search(rf"<{bt}\b", body)
            if bm and bm.start() < boundary:
                boundary = bm.start()
        new_body = body
        d = _decl_span(new_body[:boundary])
        if d:
            new_body = _replace_span(new_body, d[1], block["decl"])

        indent = _indent_before(body, "Declaration", "      ") + "  "
        get_m = re.search(r"<Get\b[^>]*>.*?</Get>", new_body, re.DOTALL)
        if block["has_get"]:
            if get_m:
                gd = _decl_span(get_m.group(0))
                get_block = get_m.group(0)
                if gd:
                    get_block = _replace_span(get_block, gd[1], block["get_decl"])
                gi2 = _impl_span(get_block)
                if gi2:
                    get_block = _replace_span(get_block, gi2[1], block["get_impl"])
                new_body = new_body[: get_m.start()] + get_block + new_body[get_m.end() :]
            else:
                new_get = (
                    f'{indent}<Get Name="Get" Id="{get_id}">\n'
                    f"{indent}  <Declaration><![CDATA[{block['get_decl']}]]></Declaration>\n"
                    f"{indent}  <Implementation>\n"
                    f"{indent}    <ST><![CDATA[{block['get_impl']}]]></ST>\n"
                    f"{indent}  </Implementation>\n"
                    f"{indent}</Get>\n"
                )
                new_body = new_body.rstrip("\n") + "\n" + new_get
        elif get_m:
            new_body = new_body[: get_m.start()] + new_body[get_m.end() :]

        set_m = re.search(r"<Set\b[^>]*>.*?</Set>", new_body, re.DOTALL)
        if block["has_set"]:
            if set_m:
                sd = _decl_span(set_m.group(0))
                set_block = set_m.group(0)
                if sd:
                    set_block = _replace_span(set_block, sd[1], block["set_decl"])
                si2 = _impl_span(set_block)
                if si2:
                    set_block = _replace_span(set_block, si2[1], block["set_impl"])
                new_body = new_body[: set_m.start()] + set_block + new_body[set_m.end() :]
            else:
                new_set = (
                    f'{indent}<Set Name="Set" Id="{set_id}">\n'
                    f"{indent}  <Declaration><![CDATA[{block['set_decl']}]]></Declaration>\n"
                    f"{indent}  <Implementation>\n"
                    f"{indent}    <ST><![CDATA[{block['set_impl']}]]></ST>\n"
                    f"{indent}  </Implementation>\n"
                    f"{indent}</Set>\n"
                )
                new_body = new_body.rstrip("\n") + "\n" + new_set
        elif set_m:
            new_body = new_body[: set_m.start()] + new_body[set_m.end() :]

        return content[: m.start(2)] + new_body + content[m.end(2) :]
    return content


def _insert_before_close(content: str, suffix: str, xml_block: str) -> str:
    close_tag = f"</{_CONTAINER_TAG[suffix]}>"
    idx = content.rindex(close_tag)
    return content[:idx] + xml_block + "\n" + content[idx:]


def _remove_named_block(content: str, tag: str, name: str) -> str:
    for m in re.finditer(rf"[ \t]*<{tag}\b([^>]*)>.*?</{tag}>\s*\r?\n?", content, re.DOTALL):
        if _attr(m.group(1), "Name") == name:
            return content[: m.start()] + content[m.end() :]
    return content
