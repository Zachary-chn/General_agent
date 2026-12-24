"""Local LangChain tools bound to the current lead or worker's file view."""

import asyncio

from langchain_core.tools import tool

from .artifacts import HISTORY, RESULTS
from .files import apply_edit, grep_lines, matching_names


def file_tools(ws, artifacts, skills):
    @tool
    async def list_files(pattern: str = "*") -> list[str]:
        """List visible files. Optional case-sensitive filename glob, e.g. *.csv."""
        return matching_names(ws, pattern)

    @tool
    async def grep(
        query: str,
        pattern: str = "*",
        limit: int = 50,
        ignore_case: bool = False,
        context_lines: int = 0,
    ) -> list[dict]:
        """Find a single-line literal in UTF-8 files matching a case-sensitive glob.
        ignore_case affects text only. Return up to limit (1-100) hits with name,
        1-based line and text (240 chars). context_lines (0-3 per side) adds
        deduplicated neighboring lines and is_match flags when positive.
        """
        return await asyncio.to_thread(
            grep_lines, ws, query, pattern, limit, ignore_case, context_lines
        )

    @tool
    async def read_file(name: str, offset: int = 0, length: int = 4000) -> str:
        """Read UTF-8 by character offset, max 8000.
        Private history and large result references return JSON with content,
        next_offset and eof. Pass next_offset to continue reading.
        """
        if name.startswith((HISTORY, RESULTS)):
            return artifacts.read(name, offset, length)
        if name.startswith("/"):
            return skills.read(name, offset, length)
        return ws.read(name, offset, length)

    if skills and skills.index:
        read_file.description += " Skills use /skills/name/SKILL.md."

    @tool
    async def write_file(name: str, content: str) -> str:
        """Atomically write or replace one UTF-8 file in this workspace."""
        return ws.write(name, content.encode())

    @tool
    async def edit_file(name: str, old_string: str, new_string: str) -> str:
        """Replace exactly one nonempty literal in a UTF-8 workspace file.
        Include surrounding text to disambiguate. Use an empty new_string to delete.
        """
        return apply_edit(ws, name, old_string, new_string)

    return [list_files, read_file, write_file, grep, edit_file]
