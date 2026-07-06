"""MCP tool handlers: flat Structured-Text view over TwinCAT XML files.

Tools registered here:
- export_st
- import_st
- get_st_outline
"""

import time
from pathlib import Path

from twincat_validator import TwinCATFile
from twincat_validator.mcp_app import config, mcp
from twincat_validator.mcp_responses import _tool_error, _with_meta
from twincat_validator.st_view import export_st as _export_st
from twincat_validator.st_view import get_st_outline as _get_st_outline
from twincat_validator.st_view import import_st as _import_st


def register_st_view_tools() -> None:
    """Register export_st / import_st / get_st_outline with the mcp instance."""

    @mcp.tool()
    def get_st_outline(file_path: str) -> str:
        """Return a signature-only outline of a TwinCAT XML file: no bodies.

        The main declaration (header + VAR blocks) plus each Method's full
        declaration (its signature) and each Property's declaration line with
        a [get, set] accessor marker -- no main Implementation, no method
        bodies, no GET/SET bodies, no XML, no GUIDs. For a full read (with
        bodies) use export_st instead.

        Args:
            file_path: Path to a .TcPOU/.TcDUT/.TcGVL/.TcIO file.
        """
        _t0 = time.monotonic()
        try:
            path = Path(file_path)
            if not path.exists():
                return _tool_error(
                    f"File not found: {file_path}",
                    file_path=file_path,
                    start_time=_t0,
                    error_type="FileNotFoundError",
                )
            if path.suffix not in config.supported_extensions:
                return _tool_error(
                    f"Unsupported file type: {path.suffix}",
                    file_path=file_path,
                    start_time=_t0,
                    supported_types=config.supported_extensions,
                )
            file = TwinCATFile.from_path(path)
            outline = _get_st_outline(file.content, file.suffix)
            return _with_meta(
                {"success": True, "file_path": file_path, "outline": outline}, _t0
            )
        except Exception as e:
            return _tool_error(
                str(e), file_path=file_path, start_time=_t0, error_type=type(e).__name__
            )

    @mcp.tool()
    def export_st(file_path: str) -> str:
        """Return a single clean Structured Text view of a TwinCAT XML file.

        Declaration, main Implementation, and every Method/Property (with
        GET/SET) are concatenated into plain IEC 61131-3 ST text -- no XML,
        no CDATA, no GUIDs. Read-only; does not modify the file. Pair with
        import_st to write an edited copy back while preserving GUIDs.

        Args:
            file_path: Path to a .TcPOU/.TcDUT/.TcGVL/.TcIO file.
        """
        _t0 = time.monotonic()
        try:
            path = Path(file_path)
            if not path.exists():
                return _tool_error(
                    f"File not found: {file_path}",
                    file_path=file_path,
                    start_time=_t0,
                    error_type="FileNotFoundError",
                )
            if path.suffix not in config.supported_extensions:
                return _tool_error(
                    f"Unsupported file type: {path.suffix}",
                    file_path=file_path,
                    start_time=_t0,
                    supported_types=config.supported_extensions,
                )
            file = TwinCATFile.from_path(path)
            st_text = _export_st(file.content, file.suffix)
            return _with_meta({"success": True, "file_path": file_path, "st": st_text}, _t0)
        except Exception as e:
            return _tool_error(
                str(e), file_path=file_path, start_time=_t0, error_type=type(e).__name__
            )

    @mcp.tool()
    def import_st(file_path: str, st_content: str, create_backup: bool = True) -> str:
        """Patch a TwinCAT XML file in place from an edited flat ST view.

        Matches each Method/Property/Get/Set by name against the file's
        current XML and replaces only its Declaration/Implementation text,
        so GUIDs are untouched for anything not renamed or removed. A method
        or property whose name doesn't exist yet gets a newly-created,
        deterministically-seeded Id. A method/property present in the file
        but absent from st_content is deleted -- st_content is treated as
        the complete new contents, the same "full sync" contract as
        autofix_file/generate_skeleton use elsewhere in this server.

        Note: renaming a method/property is indistinguishable from deleting
        the old one and adding a new one, so it gets a fresh Id, not its
        original one. Call validate_file afterward to check the result.

        Args:
            file_path: Path to the .TcPOU/.TcDUT/.TcGVL/.TcIO file to update.
            st_content: The complete new flat ST text (as returned/edited
                from export_st).
            create_backup: Write a .bak file before overwriting (default True).
        """
        _t0 = time.monotonic()
        try:
            path = Path(file_path)
            if not path.exists():
                return _tool_error(
                    f"File not found: {file_path}",
                    file_path=file_path,
                    start_time=_t0,
                    error_type="FileNotFoundError",
                )
            if path.suffix not in config.supported_extensions:
                return _tool_error(
                    f"Unsupported file type: {path.suffix}",
                    file_path=file_path,
                    start_time=_t0,
                    supported_types=config.supported_extensions,
                )
            file = TwinCATFile.from_path(path)
            new_content, summary = _import_st(file.content, file.suffix, st_content)
            content_changed = new_content != file.content
            if content_changed:
                file.content = new_content
                file.save(create_backup=create_backup)

            result = {
                "success": True,
                "file_path": file_path,
                "content_changed": content_changed,
                **summary,
            }
            return _with_meta(result, _t0)
        except Exception as e:
            return _tool_error(
                str(e), file_path=file_path, start_time=_t0, error_type=type(e).__name__
            )
