from contextvars import ContextVar
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

recife = timezone(timedelta(hours=-3))
client_zone = ContextVar("orb_billing_zone", default=recife)

def local_zone(value):
    if value and len(value) <= 64 and value.isascii() and all(c.isalnum() or c in "_+-/" for c in value):
        try:
            return ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return recife

def released(plan, now=None):
    local = (now or datetime.now(timezone.utc)).astimezone(client_zone.get()).replace(tzinfo=None)
    if plan == "duo":
        return local >= datetime(2026, 12, 24, 5)
    if plan == "family":
        return local >= datetime(2027, 1, 3, 7)
    return plan == "individual"
