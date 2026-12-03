"""Classify full account telemetry and calculate bounded quota rechecks."""

from dataclasses import dataclass, replace
import math

from .worker import AccountCapacity, AccountState, CapacityIdentity


FRESH_SECONDS = 60
RESET_SKEW_SECONDS = 2
BACKOFF_SECONDS = (15, 30, 60)
MAX_RESUMES = 2
WindowKey = tuple[str | None, str]


@dataclass(frozen=True)
class CapacityAssessment:
    state: str
    blocker: str | None
    snapshot_at: float | None = None
    latest_reset: float | None = None
    all_resets_known: bool = False
    retryable: bool = True
    telemetry_at: float | None = None
    known_windows: frozenset[WindowKey] | None = None


def assess_capacity(
    capacity: AccountCapacity | None, identity: CapacityIdentity, now: float, *,
    required_after: float | None, previous_telemetry: float | None, metadata_error: str | None,
    known_windows: set[WindowKey], reset_floor: float | None, previously_blocked: bool,
) -> CapacityAssessment:
    if metadata_error == "authentication_failure":
        return CapacityAssessment("unavailable", metadata_error, retryable=False)
    if capacity is None:
        state = "unknown" if metadata_error == "capacity_unknown" else "unavailable"
        return CapacityAssessment(state, metadata_error or "capacity_unavailable")
    if capacity.identity != identity:
        return CapacityAssessment("unknown", "capacity_identity_mismatch", retryable=False)
    if capacity.account is AccountState.SIGNED_OUT:
        return CapacityAssessment("unavailable", "authentication_failure", retryable=False)
    if capacity.account is not AccountState.HOSTED_ACCOUNT:
        return CapacityAssessment("unknown", "capacity_unknown")
    if capacity.observed_at.utcoffset() is None:
        return CapacityAssessment("unknown", "capacity_stale")
    stamp = capacity.observed_at.timestamp()
    if not 0 <= now - stamp <= FRESH_SECONDS or (previous_telemetry is not None and stamp < previous_telemetry):
        return CapacityAssessment("unknown", "capacity_stale")

    bucket_ids = [bucket.bucket_id for bucket in capacity.buckets]
    if len(set(bucket_ids)) != len(bucket_ids):
        return CapacityAssessment("unknown", "capacity_bucket_conflict")
    windows_seen = {
        (bucket.bucket_id, kind)
        for bucket in capacity.buckets
        for kind in ("primary", "secondary") if getattr(bucket, kind) is not None
    }
    bucket_coverage = {(bucket_id, "bucket") for bucket_id, _ in windows_seen}
    retired = set(capacity.retired_windows)
    if retired and (
        (previous_telemetry is not None and stamp <= previous_telemetry)
        or not retired.issubset(known_windows) or retired.intersection(windows_seen | bucket_coverage)
    ):
        return CapacityAssessment("unknown", "capacity_retirement_conflict")
    required = known_windows - retired
    covered = bool(windows_seen) and required.issubset(windows_seen | bucket_coverage)
    limiting_windows: set[WindowKey] = set()
    resets: list[float] = []
    limiting = False
    complete = True
    for bucket in capacity.buckets:
        windows = tuple((kind, window) for kind, window in (
            ("primary", bucket.primary), ("secondary", bucket.secondary),
        ) if window is not None)
        if any(not math.isfinite(window.used_percent) or window.used_percent < 0 for _, window in windows):
            return CapacityAssessment("unknown", "capacity_invalid_window")
        exhausted = tuple((kind, window) for kind, window in windows if window.used_percent >= 100)
        applicable = exhausted or (windows if bucket.limit_reached is True else ())
        limiting |= bool(applicable) or bucket.limit_reached is True
        if bucket.limit_reached is True and not applicable:
            complete = False
            limiting_windows.add((bucket.bucket_id, "bucket"))
        for kind, window in applicable:
            limiting_windows.add((bucket.bucket_id, kind))
            reset = window.resets_at
            if reset is None or reset.utcoffset() is None or reset.timestamp() <= now:
                complete = False
            else:
                resets.append(reset.timestamp())

    retained = frozenset(required | limiting_windows | (windows_seen if covered else set()))
    if any(bucket.spend_control_reached is True for bucket in capacity.buckets):
        assessment = CapacityAssessment("unavailable", "spend_control", stamp if covered else None, retryable=False)
    elif limiting or capacity.ordinary_usage_allowed is False:
        reason = "capacity_conflict" if capacity.ordinary_usage_allowed is True else "account_capacity"
        assessment = CapacityAssessment("exhausted", reason, stamp if covered else None,
                                        max(resets, default=None), limiting and complete and covered)
    elif capacity.ordinary_usage_allowed is not True or not covered:
        assessment = CapacityAssessment("unknown", "capacity_unknown", stamp if covered else None)
    elif ((required_after is not None and stamp <= required_after)
            or (reset_floor is not None and stamp < reset_floor)
            or (previously_blocked and previous_telemetry is not None and stamp <= previous_telemetry)):
        return CapacityAssessment("unknown", "capacity_stale")
    else:
        assessment = CapacityAssessment("available", None, stamp)
    return replace(assessment, telemetry_at=stamp, known_windows=retained)


def next_check(
    assessment: CapacityAssessment, now: float, reset_floor: float | None, rechecks: int,
) -> tuple[float | None, float | None]:
    if assessment.latest_reset is not None:
        floor = assessment.latest_reset + RESET_SKEW_SECONDS
        reset_floor = max(floor, reset_floor or floor)
    if not assessment.retryable or rechecks >= len(BACKOFF_SECONDS):
        return None, reset_floor
    if assessment.all_resets_known and reset_floor is not None and reset_floor > now:
        return reset_floor, reset_floor
    return max(now + BACKOFF_SECONDS[rechecks], reset_floor or now), reset_floor
