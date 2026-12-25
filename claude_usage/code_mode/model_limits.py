import sys
from datetime import datetime, timezone

from .shared_data_dir import sanitize_text

_LEGACY_FIELDS = (("Sonnet", "seven_day_sonnet"), ("Opus", "seven_day_opus"))


def model_limits(usage_data):
    limits = usage_data.get("limits")
    if not isinstance(limits, list):
        limits = []
    scoped = [row for row in map(_scoped_row, limits) if row]
    scoped_names = {name.casefold() for name, _ in scoped}

    rows = []
    for name, key in _LEGACY_FIELDS:
        data = usage_data.get(key)
        if not isinstance(data, dict) or not data:
            continue
        utilization = data.get("utilization", 0)
        if _is_number(utilization) and name.casefold() not in scoped_names:
            rows.append((name, data))
    return rows + scoped


def parse_reset_time(value):
    if not isinstance(value, str):
        return None
    # ^ external Python < 3.11 `datetime.fromisoformat` => rejects "Z"
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _scoped_row(entry):
    if not isinstance(entry, dict) or entry.get("kind") != "weekly_scoped":
        return None
    scope = entry.get("scope")
    model = scope.get("model") if isinstance(scope, dict) else None
    name = model.get("display_name") if isinstance(model, dict) else None
    if not isinstance(name, str):
        return None
    # ^ hazard lone surrogate => UnicodeEncodeError on terminal write
    name = sanitize_text(name.encode("utf-8", "ignore").decode("utf-8"))
    for key in ("percent_precise", "percent"):
        if name and _is_number(entry.get(key)):
            data = {"utilization": entry[key], "resets_at": entry.get("resets_at")}
            return name, data
    return None


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    # ^ why <= float max, not `math.isfinite`; isfinite(10**400) raises OverflowError
    return abs(value) <= sys.float_info.max
