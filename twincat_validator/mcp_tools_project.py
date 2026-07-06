"""MCP tool handlers: TwinCAT .plcproj project awareness.

Tools registered here:
- scan_project
- add_file_to_project
- remove_file_from_project
"""

import time
from pathlib import Path

from twincat_validator.mcp_app import config, mcp
from twincat_validator.mcp_responses import _tool_error, _with_meta
from twincat_validator.project_handler import TwinCATProject, find_plcproj


def _resolve_project(file_path: str, project_path: str) -> tuple:
    """Resolve a TwinCATProject from an explicit project_path or nearest ancestor.

    Returns:
        (TwinCATProject, None) on success, or (None, error_message) on failure.
    """
    if project_path:
        candidate = Path(project_path)
        plcproj = find_plcproj(candidate)
        if plcproj is None:
            return None, f".plcproj not found at or above: {project_path}"
        return TwinCATProject(plcproj), None

    plcproj = find_plcproj(Path(file_path))
    if plcproj is None:
        return None, f"No .plcproj found at or above: {file_path}"
    return TwinCATProject(plcproj), None


def register_project_tools() -> None:
    """Register all .plcproj project tool handlers with the mcp instance."""

    @mcp.tool()
    def scan_project(target_path: str = ".") -> str:
        """Inventory a TwinCAT .plcproj: membership, dangling refs, orphaned files, inheritance.

        Args:
            target_path: A .plcproj file, or any file/directory inside the project
                (the nearest ancestor .plcproj is located automatically).
        """
        _t0 = time.monotonic()
        try:
            plcproj = find_plcproj(Path(target_path))
            if plcproj is None:
                return _tool_error(
                    f"No .plcproj found at or above: {target_path}",
                    start_time=_t0,
                    error_type="FileNotFoundError",
                )
            result = TwinCATProject(plcproj).scan()
            result["success"] = True
            return _with_meta(result, _t0)
        except Exception as e:
            return _tool_error(str(e), start_time=_t0, error_type=type(e).__name__)

    @mcp.tool()
    def add_file_to_project(file_path: str, project_path: str = "") -> str:
        """Add a TwinCAT source file to its .plcproj as a Compile item. Idempotent.

        Also inserts any missing ancestor Folder entries so the file's virtual
        folder shows up in the TwinCAT tree. No-op if the file is already a
        project member.

        Args:
            file_path: Path to the .TcPOU/.TcDUT/.TcGVL/.TcIO file to add.
            project_path: Optional explicit .plcproj (or a path inside its
                project); defaults to the nearest ancestor .plcproj of file_path.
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

            project, error = _resolve_project(file_path, project_path)
            if error:
                return _tool_error(error, file_path=file_path, start_time=_t0)

            outcome = project.add_compile_item(path)
            if outcome["changed"]:
                project.save()

            result = {
                "success": True,
                "plcproj_path": str(project.path),
                **outcome,
            }
            return _with_meta(result, _t0)
        except Exception as e:
            return _tool_error(
                str(e), file_path=file_path, start_time=_t0, error_type=type(e).__name__
            )

    @mcp.tool()
    def remove_file_from_project(
        file_path: str,
        project_path: str = "",
        delete_from_disk: bool = False,
    ) -> str:
        """Remove a TwinCAT source file from its .plcproj. Idempotent.

        Also prunes the file's now-empty ancestor Folder chain (stopping at the
        first ancestor still used by another remaining file). Pre-existing empty
        virtual folders elsewhere in the project are never touched.

        Args:
            file_path: Path to the file to remove (need not exist on disk).
            project_path: Optional explicit .plcproj (or a path inside its
                project); defaults to the nearest ancestor .plcproj of file_path.
            delete_from_disk: If True, also deletes the file from disk after
                removing it from the project (default: False, project-only).
        """
        _t0 = time.monotonic()
        try:
            path = Path(file_path)
            project, error = _resolve_project(file_path, project_path)
            if error:
                return _tool_error(error, file_path=file_path, start_time=_t0)

            outcome = project.remove_compile_item(path)
            if outcome["changed"]:
                project.save()

            deleted_from_disk = False
            if delete_from_disk and path.exists():
                path.unlink()
                deleted_from_disk = True

            result = {
                "success": True,
                "plcproj_path": str(project.path),
                "deleted_from_disk": deleted_from_disk,
                **outcome,
            }
            return _with_meta(result, _t0)
        except Exception as e:
            return _tool_error(
                str(e), file_path=file_path, start_time=_t0, error_type=type(e).__name__
            )
