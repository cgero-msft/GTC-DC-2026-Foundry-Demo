"""CSV boundary shared by the synthetic-data generator and snapshot importer."""

SEED_COLUMNS: dict[str, tuple[str, ...]] = {
    "assets": ("asset_id", "name", "model", "site", "installed", "manual"),
    "workorders": (
        "wo_id",
        "asset_id",
        "date",
        "fault_code",
        "summary",
        "tech_notes",
        "parts_used",
        "status",
    ),
    "parts": ("part_number", "description", "fits", "unit_price"),
    "stock": ("part_number", "location", "qty"),
    "crew": ("tech_id", "tech", "skills", "site", "location_id", "shift_start", "shift_end"),
    "jobs": (
        "job_id",
        "asset_id",
        "work",
        "site",
        "location_id",
        "date",
        "minutes",
        "required_skill",
        "earliest",
        "latest",
        "initial_tech",
        "initial_start",
    ),
    "travel": ("from_id", "to_id", "minutes"),
    "vibration": ("asset_id", "month", "avg", "unit"),
}

PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "assets": ("asset_id",),
    "workorders": ("wo_id",),
    "parts": ("part_number",),
    "stock": ("part_number", "location"),
    "crew": ("tech_id",),
    "jobs": ("job_id",),
    "travel": ("from_id", "to_id"),
    "vibration": ("asset_id", "month"),
}

INTEGER_COLUMNS = {
    ("stock", "qty"),
    ("crew", "location_id"),
    ("crew", "shift_start"),
    ("crew", "shift_end"),
    ("jobs", "location_id"),
    ("jobs", "minutes"),
    ("jobs", "earliest"),
    ("jobs", "latest"),
    ("jobs", "initial_start"),
    ("travel", "from_id"),
    ("travel", "to_id"),
    ("travel", "minutes"),
}
REAL_COLUMNS = {("parts", "unit_price"), ("vibration", "avg")}
JSON_COLUMNS = {("crew", "skills"), ("workorders", "parts_used")}
NULLABLE_COLUMNS = {("jobs", "initial_tech"), ("jobs", "initial_start")}

LOCATIONS: dict[int, str] = {
    0: "Riverside Substation",
    1: "Ridgeline Wind Farm",
    2: "Depot B",
}
