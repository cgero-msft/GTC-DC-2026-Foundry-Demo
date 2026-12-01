"""Date-only analysis clock, independent of UTC audit and event timestamps."""

import json
from datetime import date
from functools import cache
from importlib.resources import files


@cache
def demo_date() -> date:
    value = json.loads(files("diagnosis_cache").joinpath("demo_config.json").read_text("utf-8"))
    if not isinstance(value, dict) or set(value) != {"DEMO_DATE"}:
        raise ValueError("The packaged demo clock requires one DEMO_DATE.")
    text = value["DEMO_DATE"]
    if not isinstance(text, str):
        raise TypeError("DEMO_DATE must be an ISO calendar date.")
    result = date.fromisoformat(text)
    if result.isoformat() != text:
        raise ValueError("DEMO_DATE must be an ISO calendar date.")
    return result


def today_statement() -> str:
    return f"Today is {demo_date().isoformat()}."
