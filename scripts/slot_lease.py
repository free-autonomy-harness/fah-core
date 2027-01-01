#!/usr/bin/env python3
"""Single-flight lease for the shared ``harness:active`` slot.

``dispatch`` and the A/B batch both read ``harness:active`` and then add the
label in a separate API call.  Between those calls another process can observe
the same free slot and both issues become active (incidents #70/#91).  This
module stores a short-lived lease in the repository variable
``HARNESS_SLOT_LEASE``::

    {"holder": "dispatch:run-1:issue-70:...", "issue": 70,
     "at": "2026-12-13T12:00:00+00:00", "ttl_seconds": 5400}

GitHub variables have no compare-and-swap, so acquisition is best effort:
read the variable, write our record, wait a short settling interval and read
it back.  Only the writer whose record is still present may add
``harness:active``, and the owner is checked once more immediately before that
mutation.  A lease of a dead holder expires after ``ttl_seconds`` (never longer
than ``HARNESS_ACTIVE_IDLE_MINUTES``) and may be taken over.
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

SLOT_LEASE_VAR = "HARNESS_SLOT_LEASE"
ACTIVE_IDLE_MINUTES_VAR = "HARNESS_ACTIVE_IDLE_MINUTES"
ACTIVE_LABEL = "harness:active"
DEFAULT_ACTIVE_IDLE_MINUTES = 90.0
# Two contenders that both read an empty variable need time to publish their
# writes before the read-back.  Short enough not to delay dispatch noticeably.
DEFAULT_SETTLE_SECONDS = 0.25
# Hard ceiling for a lease TTL: a finite but absurd HARNESS_ACTIVE_IDLE_MINUTES
# (e.g. 1e308) or a forged record must never overflow datetime arithmetic or
# block the slot indefinitely.  Anything longer is capped (own write) or
# treated as not live / malformed (foreign record).
MAX_LEASE_TTL_SECONDS = 7 * 24 * 60 * 60


class SlotBusyError(RuntimeError):
    """A live lease belongs to another holder; the caller must defer."""

    def __init__(self, message: str, *, issue: int | None = None) -> None:
        super().__init__(message)
        self.issue = issue


@dataclass(frozen=True)
class SlotLease:
    holder: str
    issue: int
    at: str
    ttl_seconds: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "holder": self.holder,
            "issue": self.issue,
            "at": self.at,
            "ttl_seconds": self.ttl_seconds,
        }


def new_holder(source: str, issue: int | None = None) -> str:
    """Unique id for one acquisition attempt (process/run/issue aware)."""
    parts = [str(source or "slot")]
    run_id = str(os.environ.get("GITHUB_RUN_ID") or "").strip()
    if run_id:
        parts.append(run_id)
    if issue is not None:
        parts.append(f"issue-{int(issue)}")
    parts.append(uuid.uuid4().hex)
    return ":".join(parts)


def _parse_timestamp(raw: str) -> datetime | None:
    try:
        value = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def parse_slot_lease(raw: str | None) -> SlotLease | None:
    """Parse the variable value; absent/malformed records mean no lease."""
    if raw is None or not str(raw).strip():
        return None
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        holder = str(data.get("holder") or "").strip()
        issue = int(data.get("issue"))
        at = str(data.get("at") or "").strip()
        ttl_seconds = int(data.get("ttl_seconds"))
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        not holder
        or issue <= 0
        or not at
        or ttl_seconds <= 0
        or ttl_seconds > MAX_LEASE_TTL_SECONDS
    ):
        return None
    if _parse_timestamp(at) is None:
        return None
    return SlotLease(holder=holder, issue=issue, at=at, ttl_seconds=ttl_seconds)


def read_slot_lease(api: Any, repo: str) -> SlotLease | None:
    """Read the current lease (malformed data counts as absent)."""
    return parse_slot_lease(api.get_variable(repo, SLOT_LEASE_VAR))


def active_idle_limit_minutes(api: Any, repo: str) -> float:
    """Watchdog idle limit from the repo variable, env fallback, or default.

    A lease must never outlive the active-idle watchdog: otherwise a dead
    holder could block the slot after its issue is already reset.
    """
    raw = api.get_variable(repo, ACTIVE_IDLE_MINUTES_VAR)
    if raw is None or not str(raw).strip():
        raw = os.environ.get(ACTIVE_IDLE_MINUTES_VAR)
    try:
        value = float(str(raw or "").strip())
    except (TypeError, ValueError):
        return DEFAULT_ACTIVE_IDLE_MINUTES
    return value if math.isfinite(value) and value > 0 else DEFAULT_ACTIVE_IDLE_MINUTES


def lease_ttl_seconds(api: Any, repo: str) -> int:
    """Lease TTL in seconds, capped by ``HARNESS_ACTIVE_IDLE_MINUTES`` and a week."""
    minutes = active_idle_limit_minutes(api, repo)
    if not math.isfinite(minutes) or minutes <= 0:
        minutes = DEFAULT_ACTIVE_IDLE_MINUTES
    if minutes >= MAX_LEASE_TTL_SECONDS / 60:
        return MAX_LEASE_TTL_SECONDS
    return max(1, int(minutes * 60))


def lease_is_live(
    lease: SlotLease | None,
    *,
    max_ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> bool:
    """Whether the record is still within its TTL (never trusting a longer one)."""
    if lease is None:
        return False
    started = _parse_timestamp(lease.at)
    if started is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    ttl = lease.ttl_seconds
    if max_ttl_seconds is not None:
        ttl = min(ttl, max_ttl_seconds)
    if ttl <= 0 or ttl > MAX_LEASE_TTL_SECONDS:
        # Absurd/forged TTL: fail closed instead of overflowing timedelta.
        return False
    try:
        delta = timedelta(seconds=ttl)
        # A timestamp from the future must not extend the lease beyond ``ttl``
        # measured from the current check; a timestamp more than one full TTL
        # ahead is malformed (guards against clock skew/manual edits).
        if started > current:
            if started - current > delta:
                return False
            expires_at = current + delta
        else:
            expires_at = started + delta
        return current < expires_at
    except (OverflowError, ValueError):
        return False


def acquire_slot_lease(
    api: Any,
    repo: str,
    issue: int,
    holder: str,
    *,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> SlotLease:
    """Acquire the slot lease or raise :class:`SlotBusyError`.

    A live foreign lease defers the caller.  An expired/malformed record is
    replaceable.  After writing, the variable is read back: the last writer
    wins and every other contender fails closed instead of dispatching.
    """
    issue = int(issue)
    holder = str(holder or "").strip()
    if issue <= 0 or not holder:
        raise ValueError("slot lease requires a positive issue and a non-empty holder")

    max_ttl = lease_ttl_seconds(api, repo)
    current_time = now or datetime.now(timezone.utc)
    current = read_slot_lease(api, repo)
    if current is not None and lease_is_live(
        current, max_ttl_seconds=max_ttl, now=current_time
    ):
        if current.holder == holder:
            if current.issue == issue:
                return current
            # One dispatch run may fill several key slots; its holder may move
            # the lease to the next issue, but a foreign holder never may.
        else:
            raise SlotBusyError(
                f"slot lease held by {current.holder!r} for issue #{current.issue}",
                issue=current.issue,
            )

    candidate = SlotLease(
        holder=holder,
        issue=issue,
        at=current_time.astimezone(timezone.utc).isoformat(timespec="seconds"),
        ttl_seconds=max_ttl,
    )
    api.set_variable(
        repo, SLOT_LEASE_VAR, json.dumps(candidate.as_dict(), separators=(",", ":"))
    )

    if settle_seconds > 0:
        sleep(max(0.0, float(settle_seconds)))
    observed = read_slot_lease(api, repo)
    if observed != candidate:
        observed_issue = observed.issue if observed is not None else None
        observed_holder = observed.holder if observed is not None else "unknown"
        raise SlotBusyError(
            f"slot lease was taken by {observed_holder!r} for issue #{observed_issue}",
            issue=observed_issue,
        )
    return candidate


def lease_is_owned(api: Any, repo: str, lease: SlotLease) -> bool:
    """Final ownership check, called immediately before adding active."""
    observed = read_slot_lease(api, repo)
    return observed == lease and lease_is_live(
        observed, max_ttl_seconds=lease.ttl_seconds
    )


def release_slot_lease(
    api: Any,
    repo: str,
    issue: int,
    *,
    holder: str | None = None,
) -> bool:
    """Release the lease for ``issue``; never clear another issue's lease.

    ``holder`` is optional because the central ``remove_label`` hook does not
    know the acquirer: removing ``harness:active`` frees the slot regardless.
    """
    current = read_slot_lease(api, repo)
    if current is None or current.issue != int(issue):
        return False
    if holder is not None and current.holder != str(holder):
        return False
    api.delete_variable(repo, SLOT_LEASE_VAR)
    return True
