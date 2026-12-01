"""Select one server from the common container image."""

import importlib
import os
import sys

SERVERS = {"work_orders", "parts", "scheduling"}


def main() -> int:
    selected = os.getenv("MCP_SERVER", "work_orders")
    if selected not in SERVERS:
        print("MCP_SERVER must be work_orders, parts, or scheduling", file=sys.stderr)
        return 2
    server = importlib.import_module(f"mcp_servers.{selected}.server")
    return server.main()


if __name__ == "__main__":
    raise SystemExit(main())
