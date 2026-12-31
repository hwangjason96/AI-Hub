"""What each service says about its limits, brought into one form.

A reading is {observed_at, weekly, five_hour, status, message}. A window is {used_percent, reset_at}.
Totals are the account's own, so they include use outside the hub.
"""

import math
from datetime import UTC, datetime

CAP = 80.0  # percent of the week that Automate may use
UNKNOWN = {
    "observed_at": None, "weekly": None, "five_hour": None, "status": "unknown",
    "message": "Not checked yet.",
}  # fmt: skip
MESSAGES = {
    "unknown": "The service did not report its weekly usage.",
    "sign_in_required": "A new sign-in on the Pi is needed.",
    "limit_reached": "The usage limit is reached.",
    "overage": "Paid extra usage is active on this account. Turn it off in the account's settings.",
}


def utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def window(percent, reset) -> dict | None:
    """None if the percentage is not usable. A missing reset time is fine."""
    if type(percent) not in (int, float) or not math.isfinite(percent) or percent < 0:
        return None
    try:
        if isinstance(reset, str):
            moment = datetime.fromisoformat(reset)
            reset = moment.timestamp() if moment.tzinfo else None
        reset_at = utc(reset) if reset else None
    except (TypeError, ValueError, OverflowError, OSError):
        reset_at = None
    return {"used_percent": min(float(percent), 100.0), "reset_at": reset_at}


def reading(weekly: dict | None, five_hour: dict | None, status: str | None = None) -> dict:
    if not status:
        full = any(w and w["used_percent"] >= 100 for w in (weekly, five_hour))
        status = "limit_reached" if full else "known" if weekly else "unknown"
    at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return {
        "observed_at": at, "weekly": weekly, "five_hour": five_hour, "status": status,
        "message": MESSAGES.get(status),
    }  # fmt: skip


def codex(limits: dict) -> dict:
    found = {}
    for one in (limits.get("primary"), limits.get("secondary")):
        if isinstance(one, dict):
            found[one.get("windowDurationMins")] = window(one.get("usedPercent"), one.get("resetsAt"))
    return reading(found.get(10080), found.get(300))


def agy(usage: dict) -> dict:
    found = {}
    for group in usage["command"]["data"]["groups"]:
        for bucket in group["buckets"]:
            left = bucket.get("remaining_fraction")
            if bucket.get("id") in ("gemini-weekly", "gemini-5h") and type(left) in (int, float):
                found[bucket["id"]] = window(max(0.0, 100 * (1 - left)), bucket.get("reset_time"))
    return reading(found.get("gemini-weekly"), found.get("gemini-5h"))


def claude(events: list[dict]) -> dict | None:
    """From the events of any call. None if it sent none."""
    info = None
    for event in events:
        if event.get("type") == "rate_limit_event" and isinstance(event.get("rate_limit_info"), dict):
            info = event["rate_limit_info"]
    if info is None:
        return None
    windows = info.get("unifiedWindows")
    found = {}
    for name in ("seven_day", "five_hour"):
        one = windows.get(name) if isinstance(windows, dict) else None
        share = one.get("utilization") if isinstance(one, dict) else None
        found[name] = (
            window(100 * share, one.get("resetsAt")) if type(share) in (int, float) else None
        )
    status = None
    if info.get("isUsingOverage"):
        status = "overage"
    elif info.get("status") == "rejected":
        status = "limit_reached"
    return reading(found["seven_day"], found["five_hour"], status)
