from mcp.server.fastmcp import FastMCP

server = FastMCP("lab")


@server.tool()
def twice(n: int) -> int:
    """Double the input."""
    return n * 2


if __name__ == "__main__":
    server.run(transport="stdio")
