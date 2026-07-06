"""TwinCAT PLC project (.plcproj) inventory and membership management.

Parses .plcproj as MSBuild XML using targeted text/regex edits, never a full
ElementTree round-trip. Two reasons:

1. The default `xmlns=".../msbuild/2003"` on <Project> makes ElementTree
   rewrite every tag as `ns0:Compile` on serialization, corrupting the file.
2. TwinCAT XAE re-sorts and reformats the whole file on its own next save
   (SubObjectsSortedByName), so byte-matching its serializer is a wasted
   effort anyway. Our only obligations are: emit XML TwinCAT loads without
   complaint, and keep the git diff to the lines that actually changed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_SOURCE_EXTENSIONS = {".TcPOU", ".TcDUT", ".TcGVL", ".TcIO"}

_COMPILE_ITEM_RE = re.compile(
    r'[ \t]*<Compile\s+Include="(?P<include>[^"]+)"\s*(?:/>|>(?P<body>.*?)</Compile>)',
    re.IGNORECASE | re.DOTALL,
)
_FOLDER_ITEM_RE = re.compile(
    r'[ \t]*<Folder\s+Include="(?P<include>[^"]+)"\s*/>',
    re.IGNORECASE,
)


def _norm(rel: str) -> str:
    """Normalize a project-relative path for case/separator-insensitive comparison."""
    return rel.replace("/", "\\").strip("\\").lower()


@dataclass
class CompileItem:
    include: str  # raw, backslash-separated, project-relative path
    subtype: str
    span: tuple[int, int]  # offset in file content (includes leading indent)
    raw: str


def find_plcproj(start: Path) -> Optional[Path]:
    """Locate the nearest .plcproj by walking start and its ancestors.

    If start is itself a .plcproj file, it is returned directly.
    """
    start = start.resolve()
    if start.is_file() and start.suffix == ".plcproj":
        return start
    search_dir = start if start.is_dir() else start.parent
    for candidate_dir in [search_dir, *search_dir.parents]:
        matches = sorted(candidate_dir.glob("*.plcproj"))
        if matches:
            return matches[0]
    return None


class TwinCATProject:
    """Value object wrapping a .plcproj file for inventory and membership edits."""

    def __init__(self, plcproj_path: Path):
        self.path = plcproj_path
        self._content: Optional[str] = None

    @property
    def root(self) -> Path:
        """Directory the .plcproj lives in; all Include paths are relative to this."""
        return self.path.parent

    @property
    def content(self) -> str:
        if self._content is None:
            # newline="" disables universal-newline translation so the file's
            # original line ending (TwinCAT/MSBuild projects are CRLF) is
            # preserved verbatim instead of being silently flipped to LF.
            self._content = self.path.read_text(encoding="utf-8", newline="")
        return self._content

    @content.setter
    def content(self, value: str) -> None:
        self._content = value

    def save(self) -> None:
        self.path.write_text(self.content, encoding="utf-8", newline="")

    def _newline(self) -> str:
        return "\r\n" if "\r\n" in self.content else "\n"

    def compile_items(self) -> list[CompileItem]:
        items = []
        for m in _COMPILE_ITEM_RE.finditer(self.content):
            body = m.group("body") or ""
            subtype_match = re.search(r"<SubType>([^<]*)</SubType>", body, re.IGNORECASE)
            items.append(
                CompileItem(
                    include=m.group("include"),
                    subtype=subtype_match.group(1) if subtype_match else "",
                    span=m.span(),
                    raw=m.group(0),
                )
            )
        return items

    def folder_items(self) -> list[str]:
        return [m.group("include") for m in _FOLDER_ITEM_RE.finditer(self.content)]

    def abs_path(self, include: str) -> Path:
        return self.root / include.replace("\\", "/")

    def rel_path(self, file_path: Path) -> str:
        rel = os.path.relpath(file_path.resolve(), self.root)
        return rel.replace("/", "\\")

    def find_compile_item(self, rel: str) -> Optional[CompileItem]:
        target = _norm(rel)
        for item in self.compile_items():
            if _norm(item.include) == target:
                return item
        return None

    def _infer_indent(self) -> str:
        items = self.compile_items()
        if items:
            indent_match = re.match(r"[ \t]*", items[-1].raw)
            if indent_match:
                return indent_match.group(0)
        return "    "

    def _infer_child_indent(self, item_indent: str) -> str:
        items = self.compile_items()
        if items:
            child_match = re.search(r"\n([ \t]+)<", items[-1].raw)
            if child_match:
                return child_match.group(1)
        return item_indent + "  "

    # ------------------------------------------------------------------
    # Membership edits
    # ------------------------------------------------------------------

    def add_compile_item(self, file_path: Path) -> dict:
        """Add a Compile item (and any missing ancestor Folder items). Idempotent."""
        rel = self.rel_path(file_path)
        if self.find_compile_item(rel) is not None:
            return {"changed": False, "reason": "already_in_project", "include": rel}

        added_folders = self._ensure_folders(rel)

        item_indent = self._infer_indent()
        child_indent = self._infer_child_indent(item_indent)
        # Build with plain "\n" and convert to the file's actual newline exactly
        # once at the end -- converting twice would mangle an already-CRLF chunk
        # (each "\r\n" contains a literal "\n" that a second pass would re-hit).
        block = (
            f'\n{item_indent}<Compile Include="{rel}">'
            f"\n{child_indent}<SubType>Code</SubType>"
            f"\n{item_indent}</Compile>"
        )

        content = self.content
        items = self.compile_items()
        if items:
            insert_at = items[-1].span[1]
            inserted = block
        else:
            # No existing Compile items: create a fresh top-level ItemGroup before
            # </Project>. Top-level ItemGroup/PropertyGroup are always 2-space
            # indented per MSBuild convention, regardless of child indentation.
            insert_at = content.index("</Project>")
            inserted = f"  <ItemGroup>{block}\n  </ItemGroup>\n"

        nl = self._newline()
        if nl != "\n":
            inserted = inserted.replace("\n", nl)
        self.content = content[:insert_at] + inserted + content[insert_at:]

        return {"changed": True, "include": rel, "added_folders": added_folders}

    def remove_compile_item(self, file_path: Path, prune_empty_folders: bool = True) -> dict:
        """Remove a Compile item and, if now empty, its trailing ancestor Folder chain.

        Only prunes folders on the removed file's own ancestor chain, stopping at the
        first ancestor still referenced by another remaining file -- pre-existing empty
        virtual folders elsewhere in the project (e.g. an intentionally empty "VISUs")
        are never touched.
        """
        rel = self.rel_path(file_path)
        item = self.find_compile_item(rel)
        if item is None:
            return {"changed": False, "reason": "not_in_project", "include": rel}

        content = self.content
        start, end = item.span
        end = self._consume_trailing_newline(content, end)
        self.content = content[:start] + content[end:]

        removed_folders: list[str] = []
        if prune_empty_folders:
            parts = rel.split("\\")[:-1]
            ancestors = ["\\".join(parts[: i + 1]) for i in range(len(parts))]
            remaining = set()
            for ci in self.compile_items():
                dir_parts = ci.include.split("\\")[:-1]
                for i in range(len(dir_parts)):
                    remaining.add(_norm("\\".join(dir_parts[: i + 1])))
            for ancestor in reversed(ancestors):
                if _norm(ancestor) in remaining:
                    break
                if self._remove_folder_entry(ancestor):
                    removed_folders.append(ancestor)

        return {"changed": True, "include": rel, "removed_folders": removed_folders}

    def _ensure_folders(self, rel: str) -> list[str]:
        parts = rel.split("\\")[:-1]
        if not parts:
            return []
        existing = {_norm(f) for f in self.folder_items()}
        ancestors = ["\\".join(parts[: i + 1]) for i in range(len(parts))]
        missing = [a for a in ancestors if _norm(a) not in existing]
        if not missing:
            return []

        indent = self._infer_indent()
        new_lines = "".join(f'\n{indent}<Folder Include="{f}" />' for f in missing)

        content = self.content
        folder_matches = list(_FOLDER_ITEM_RE.finditer(content))
        if folder_matches:
            insert_at = folder_matches[-1].end()
            inserted = new_lines
        else:
            compile_items = self.compile_items()
            inserted = f"  <ItemGroup>{new_lines}\n  </ItemGroup>\n"
            if compile_items:
                close_idx = content.index("</ItemGroup>", compile_items[-1].span[1])
                insert_at = close_idx + len("</ItemGroup>")
                insert_at = self._consume_trailing_newline(content, insert_at)
            else:
                insert_at = content.index("</Project>")

        nl = self._newline()
        if nl != "\n":
            inserted = inserted.replace("\n", nl)
        self.content = content[:insert_at] + inserted + content[insert_at:]

        return missing

    def _remove_folder_entry(self, folder: str) -> bool:
        target = _norm(folder)
        content = self.content
        for m in _FOLDER_ITEM_RE.finditer(content):
            if _norm(m.group("include")) == target:
                start, end = m.span()
                end = self._consume_trailing_newline(content, end)
                self.content = content[:start] + content[end:]
                return True
        return False

    @staticmethod
    def _consume_trailing_newline(content: str, end: int) -> int:
        if content[end : end + 2] == "\r\n":
            return end + 2
        if content[end : end + 1] == "\n":
            return end + 1
        return end

    # ------------------------------------------------------------------
    # Inventory
    # ------------------------------------------------------------------

    def scan(self) -> dict:
        """Inventory Compile items against disk, plus inheritance graph for TcPOU items."""
        from .file_handler import TwinCATFile
        from .oop_index import parse_interface_symbol, parse_pou_symbol

        items = self.compile_items()
        project_entries: list[dict] = []
        dangling: list[dict] = []
        included_abs: set[Path] = set()

        inventory = {".TcPOU": 0, ".TcDUT": 0, ".TcGVL": 0, ".TcIO": 0, "other": 0}
        pou_subtypes = {"function_block": 0, "function": 0, "program": 0, "unknown": 0}
        interface_count = 0
        pou_symbols: dict[str, object] = {}
        interface_names: set[str] = set()

        for item in items:
            abs_p = self.abs_path(item.include)
            exists = abs_p.is_file()
            ext = abs_p.suffix
            entry = {"include": item.include, "abs_path": str(abs_p), "exists": exists, "ext": ext}
            project_entries.append(entry)
            if not exists:
                dangling.append(entry)
                continue
            included_abs.add(abs_p.resolve())
            inventory[ext if ext in inventory else "other"] += 1

            if ext == ".TcPOU":
                try:
                    sym = parse_pou_symbol(TwinCATFile.from_path(abs_p))
                except Exception:
                    sym = None
                if sym is not None and sym.name:
                    pou_symbols[sym.name] = sym
                    key = sym.pou_type.lower() if sym.pou_type else ""
                    pou_subtypes[key if key in pou_subtypes else "unknown"] += 1
            elif ext == ".TcIO":
                try:
                    itf = parse_interface_symbol(abs_p)
                except Exception:
                    itf = None
                if itf is not None and itf.name:
                    interface_names.add(itf.name)
                    interface_count += 1

        orphaned: list[str] = []
        for ext in _SOURCE_EXTENSIONS:
            for f in self.root.rglob(f"*{ext}"):
                if f.resolve() not in included_abs:
                    orphaned.append(str(f))

        known_names = set(pou_symbols) | interface_names
        inheritance: list[dict] = []
        unresolved_bases: list[dict] = []
        for name, sym in pou_symbols.items():
            inheritance.append(
                {"name": name, "extends": sym.extends, "implements": sym.implements}
            )
            if sym.extends and sym.extends not in known_names:
                unresolved_bases.append(
                    {"name": name, "missing_base": sym.extends, "kind": "extends"}
                )
            for itf in sym.implements:
                if itf not in known_names:
                    unresolved_bases.append(
                        {"name": name, "missing_base": itf, "kind": "implements"}
                    )

        return {
            "plcproj_path": str(self.path),
            "project_root": str(self.root),
            "total_compile_items": len(items),
            "inventory": inventory,
            "pou_subtypes": pou_subtypes,
            "interface_count": interface_count,
            "files": project_entries,
            "dangling": dangling,
            "orphaned": sorted(orphaned),
            "inheritance": inheritance,
            "unresolved_bases": unresolved_bases,
        }
