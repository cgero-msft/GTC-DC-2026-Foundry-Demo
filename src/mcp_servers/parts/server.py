"""Parts facts and durable purchase requests without cloud access."""

from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from datetime import timedelta
from decimal import ROUND_HALF_EVEN, Decimal, DecimalException, localcontext
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcp_servers.common.models import (
    CheckStockArgs,
    FindPartArgs,
    OrderPartsArgs,
    ToolError,
)
from mcp_servers.common.runtime import ServerContext, ToolSpec, run_server


def create_tools(context: ServerContext) -> list[ToolSpec]:
    """Create parts tools using a read-only snapshot and a separate write store."""

    def part_record(part_number: str) -> dict[str, object]:
        part = context.store.get("parts", {"part_number": part_number})
        if part is None:
            raise ToolError("not_found", f"Unknown part: {part_number}")
        return part

    def validate_locations(locations: Sequence[str]) -> None:
        known = {str(row["location"]) for row in context.store.list_rows("stock")}
        unknown = sorted(set(locations) - known)
        if unknown:
            raise ToolError("invalid_location", f"Unknown location: {', '.join(unknown)}")

    def find_part(args: FindPartArgs) -> dict[str, object]:
        """Search descriptions or part numbers for an exact catalog or asset model."""
        model = args.asset_model.casefold()
        keyword = args.keyword.casefold()
        asset_models = {str(row["model"]).casefold() for row in context.store.list_rows("assets")}
        items = []
        for part in context.store.list_rows("parts"):
            fits = str(part["fits"]).casefold()
            matches_model = fits == model or (model in asset_models and model.endswith(" " + fits))
            if matches_model and (
                keyword in str(part["description"]).casefold()
                or keyword in str(part["part_number"]).casefold()
            ):
                items.append(
                    {field: part[field] for field in ("part_number", "description", "unit_price")}
                )
        items.sort(key=lambda part: str(part["part_number"]))
        return {"items": items}

    def check_stock(args: CheckStockArgs) -> dict[str, object]:
        """Return stock facts only; an explicitly empty location list selects no rows."""
        part = part_record(args.part_number)
        if args.locations is not None:
            validate_locations(args.locations)
        rows = context.store.list_rows("stock", {"part_number": args.part_number})
        if args.locations is not None:
            rows = [row for row in rows if row["location"] in args.locations]
        rows.sort(key=lambda row: str(row["location"]))
        return {
            "part_number": part["part_number"],
            "description": part["description"],
            "unit_price": part["unit_price"],
            "stock": [{"location": row["location"], "qty": row["qty"]} for row in rows],
            "as_of": context.store.snapshot_at,
        }

    def order_parts(args: OrderPartsArgs) -> dict[str, object]:
        """Replay first; otherwise queue or place a purchase within the approval limit.

        Totals round to cents with ties to even. Execute-mode ETA is the demo
        date plus one day. An unrepresentable ETA raises invalid_date, and a
        total outside finite JSON numbers raises invalid_total, without writes.
        """
        payload = args.model_dump(mode="json", exclude={"idempotency_key"})
        previous = context.writes.replay("order_parts", args.idempotency_key, payload)
        if previous is not None:
            return previous
        part = part_record(args.part_number)
        validate_locations([args.deliver_to])
        unit_price = Decimal(str(part["unit_price"]))
        quantity_digits = len(Decimal(args.qty).as_tuple().digits)
        try:
            with localcontext() as currency:
                currency.prec = max(
                    28,
                    len(unit_price.as_tuple().digits) + quantity_digits,
                    unit_price.adjusted() + quantity_digits + 3,
                )
                total = (unit_price * args.qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
            amount = float(total)
        except (DecimalException, OverflowError) as error:
            raise ToolError("invalid_total", "Order total cannot be represented safely") from error
        if not math.isfinite(amount):
            raise ToolError("invalid_total", "Order total cannot be represented safely")
        if total > Decimal("1000.00"):
            return {"status": "needs_approval", "total": amount}
        if context.settings.write_mode == "queue":
            return context.writes.queue(
                "order_parts", args.idempotency_key, payload, {"total": amount}
            )
        try:
            eta = (context.settings.demo_date + timedelta(days=1)).isoformat()
        except OverflowError as error:
            raise ToolError(
                "invalid_date", "Delivery ETA exceeds the supported calendar"
            ) from error
        return context.writes.record_order(args.idempotency_key, payload, total=amount, eta=eta)

    return [
        ToolSpec(
            "find_part",
            "Find parts that fit an exact equipment model such as P-300 or its registered "
            "full asset model HydroFlow P-300. Match a keyword in description or part number, "
            "case-insensitively; no fuzzy part aliases.",
            FindPartArgs,
            find_part,
        ),
        ToolSpec(
            "check_stock",
            "Read a part's description, unit price, and stock quantities by canonical location "
            "ID. Omit locations for all locations, or pass [] for none. Reports snapshot as_of; "
            "this facts tool does not reserve stock or place orders.",
            CheckStockArgs,
            check_stock,
        ),
        ToolSpec(
            "order_parts",
            "Request a positive whole-number quantity of an exact part for a canonical stock "
            "location. Include a reason and idempotency key; identical retries return the same "
            "result. Totals over $1,000 need approval and write nothing. Otherwise queue locally "
            "or place the purchase in execute mode; execute ETA is the demo date plus one day.",
            OrderPartsArgs,
            order_parts,
            write=True,
        ),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    return run_server("parts", create_tools, argv)


if __name__ == "__main__":
    raise SystemExit(main())
