"""Lets the site's page templates run read-only queries against the archive:
{% set rows = sql("select ...", {"pid": pid}) %}. Also adds small helpers."""
from datetime import date, timedelta

from datasette import hookimpl

WINDOWS = {"30": ("Last 30 days", 30), "365": ("Last 12 months", 365), "all": ("All 3 years", None)}


@hookimpl
def extra_template_vars(datasette, request):
    async def sql(query, params=None, database="archive"):
        db = datasette.get_database(database)
        return (await db.execute(query, params or {})).rows

    def window():
        key = (request.args.get("w") if request else None) or "365"
        if key not in WINDOWS:
            key = "365"
        label, days = WINDOWS[key]
        since = (date.today() - timedelta(days=days)).isoformat() if days else "0000-00-00"
        return {"key": key, "label": label, "since": since, "options": WINDOWS}

    def hours(h):
        if h is None:
            return ""
        if h < 48:
            return f"{h:.1f} h"
        return f"{h / 24:.1f} days"

    def money(v):
        return "" if v is None else f"${v:,.0f}"

    return {"sql": sql, "window": window, "hours": hours, "money": money}
