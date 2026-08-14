"""Finance MCP Server.

Composes three purpose-built MCP servers into a single process and tool
namespace:

- dart/      (structured data)   -- official filings, financial statements,
                                    shareholders, dividends, disclosures.
- toss/      (execution layer)   -- prices, order book, candles, account
                                    holdings, and live order placement.
- telegram/  (unstructured data) -- reads channels/messages from a personal
                                    account, e.g. the running commentary
                                    analysts and investors post daily.

See README.md for why these three specifically.

Each source's server.py registers its own tools on its own module-level
`mcp` instance via `@mcp.tool()`. Rather than forking that code, this file
imports each server.py as an isolated module (so nothing here has to be
kept in sync by hand) and copies its registered tools onto one shared
MCPServer. The three source projects are untouched and keep working
standalone.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from mcp.server import MCPServer

BASE_DIR = Path(__file__).resolve().parent

DART_SERVER_PATH = BASE_DIR / "dart" / "server.py"
TOSS_SERVER_PATH = BASE_DIR / "toss" / "server.py"
TELEGRAM_SERVER_PATH = BASE_DIR / "telegram" / "server.py"


def _load_server_module(module_name: str, source_path: Path) -> ModuleType:
    """Import a sibling MCP server's server.py as an isolated module.

    Tool registration happens at import time via `@mcp.tool()` decorators
    on that module's own `mcp` instance, so importing is enough to collect
    its tools. Each source's `mcp.run()` call is guarded by
    `if __name__ == "__main__":`, so nothing here starts a second server.
    `Path(__file__)` inside the imported module still resolves to its real
    location, so it loads credentials from its own sibling .env file.
    """

    if not source_path.exists():
        raise FileNotFoundError(
            f"Expected an MCP server at {source_path}, but it does not exist."
        )

    spec = importlib.util.spec_from_file_location(module_name, source_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load a module spec for {source_path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


dart = _load_server_module("finance_mcp._dart", DART_SERVER_PATH)
toss = _load_server_module("finance_mcp._toss", TOSS_SERVER_PATH)
telegram = _load_server_module("finance_mcp._telegram", TELEGRAM_SERVER_PATH)

mcp = MCPServer("Finance MCP Server")

# All three sources ship their own `test_connection` smoke-test tool, which
# is the only name collision across them; everything else is already
# unique, so only these get a domain prefix.
_RENAMES: dict[int, dict[str, str]] = {
    id(dart.mcp): {"test_connection": "dart_test_connection"},
    id(toss.mcp): {"test_connection": "toss_test_connection"},
    id(telegram.mcp): {"test_connection": "telegram_test_connection"},
}


def _copy_tools(source: MCPServer) -> None:
    renames = _RENAMES.get(id(source), {})

    for tool in source._tool_manager.list_tools():
        mcp.add_tool(
            tool.fn,
            name=renames.get(tool.name, tool.name),
            title=tool.title,
            description=tool.description,
            annotations=tool.annotations,
            icons=tool.icons,
            meta=tool.meta,
        )


for _source in (dart.mcp, toss.mcp, telegram.mcp):
    _copy_tools(_source)


@mcp.tool()
async def finance_test_connection() -> dict[str, Any]:
    """Check DART, Toss, and Telegram credentials/connectivity in one call."""

    results: dict[str, Any] = {}

    try:
        results["dart"] = dart.check_dart_api_key()
    except Exception as exc:  # noqa: BLE001 - surface any source's failure, not just expected ones
        results["dart"] = {"error": str(exc)}

    try:
        results["toss"] = toss.check_toss_api_credentials()
    except Exception as exc:  # noqa: BLE001
        results["toss"] = {"error": str(exc)}

    try:
        results["telegram"] = await telegram.test_connection()
    except Exception as exc:  # noqa: BLE001
        results["telegram"] = {"error": str(exc)}

    return results


if __name__ == "__main__":
    mcp.run(transport="stdio")
