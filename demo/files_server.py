"""A practice file server that can only see the demo's own folder."""

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

FOLDER = Path(__file__).parent / "world" / "files"

server = MCPServer("practice-files")


@server.tool()
def list_files() -> list[str]:
    """List the files the user keeps here."""
    return sorted(path.name for path in FOLDER.iterdir())


@server.tool()
def read_file(name: str) -> str:
    """Return the text of one file."""
    # Only names from the listing are accepted, so "../" cannot leave the folder.
    if name not in {path.name for path in FOLDER.iterdir()}:
        raise ToolError("no such file")
    return (FOLDER / name).read_text(encoding="utf-8")


if __name__ == "__main__":
    server.run()
