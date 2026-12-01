"""Asset evidence reads and explicitly enabled cloud-only diagnosis."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_servers.common.models import (
    GetAssetArgs,
    GetVibrationTrendArgs,
    GetWorkOrdersArgs,
    ToolError,
)
from mcp_servers.common.runtime import ServerContext, ToolSpec, run_server


def create_tools(context: ServerContext) -> list[ToolSpec]:
    """Keep the three reads; add diagnosis only for the gated cloud service."""

    def get_asset(args: GetAssetArgs) -> dict[str, object]:
        """Return the exact asset record, or an explicit not-found error."""
        asset = context.store.get("assets", {"asset_id": args.asset_id})
        if asset is None:
            raise ToolError("not_found", f"Unknown asset: {args.asset_id}")
        return asset

    def get_work_orders(args: GetWorkOrdersArgs) -> dict[str, object]:
        """Return chronological history, including orders on the since date."""
        get_asset(GetAssetArgs(asset_id=args.asset_id))
        filters = {"asset_id": args.asset_id}
        if args.fault_code is not None:
            filters["fault_code"] = args.fault_code
        rows = context.store.list_rows("workorders", filters)
        if args.since is not None:
            rows = [row for row in rows if str(row["date"]) >= args.since.isoformat()]
        rows.sort(key=lambda row: (str(row["date"]), str(row["wo_id"])))
        fields = ("wo_id", "date", "fault_code", "summary", "tech_notes", "parts_used", "status")
        return {
            "items": [{field: row[field] for field in fields} for row in rows],
            "as_of": context.store.snapshot_at,
        }

    def get_vibration_trend(args: GetVibrationTrendArgs) -> dict[str, object]:
        """Return the latest requested monthly readings in chronological order."""
        get_asset(GetAssetArgs(asset_id=args.asset_id))
        rows = context.store.list_rows("vibration", {"asset_id": args.asset_id})
        rows.sort(key=lambda row: str(row["month"]))
        return {
            "asset_id": args.asset_id,
            "unit": "mm/s RMS",
            "points": [{"month": row["month"], "avg": row["avg"]} for row in rows[-args.months :]],
            "as_of": context.store.snapshot_at,
        }

    tools = [
        ToolSpec(
            "get_asset",
            "Look up an exact asset ID to obtain its model, site, installation date, and manual.",
            GetAssetArgs,
            get_asset,
        ),
        ToolSpec(
            "get_work_orders",
            "Read an asset's maintenance history in chronological order. Optionally filter by "
            "exact fault code and an inclusive ISO since date to investigate repeated faults.",
            GetWorkOrdersArgs,
            get_work_orders,
        ),
        ToolSpec(
            "get_vibration_trend",
            "Read the latest monthly vibration averages for an asset, oldest first, in mm/s RMS. "
            "The default is six readings; as_of identifies the local snapshot, not live data.",
            GetVibrationTrendArgs,
            get_vibration_trend,
        ),
    ]
    if context.settings.diagnosis_enabled:
        from mcp_servers.work_orders.diagnosis import create_tool

        tools.append(create_tool(context.settings, context.store))
    return tools


def main(argv: Sequence[str] | None = None) -> int:
    from mcp_servers.work_orders.telemetry import service_lifespan

    async def diagnostics(settings):
        from mcp_servers.work_orders.diagnosis import diagnostics

        return await diagnostics(settings)

    return run_server(
        "work-orders", create_tools, argv, service_lifespan=service_lifespan,
        service_diagnostics=diagnostics,
    )


if __name__ == "__main__":
    raise SystemExit(main())
