"""Deterministic growth profiles for the grow light.

Revision 2 of the lighting spec (``docs/smart_lighting_implementation.md``)
replaced a dedicated Bayesian network with three clear growth profiles plus
a seasonal rotation for Capsicum grown in Montecchio Emilia (RE). Everything
in this module is pure and side-effect free so the rotation edge cases
(28/29 Feb -> 1 Mar, 31 May -> 1 Jun, 31 Oct -> 1 Nov and the OVERWINTERING
year wrap) and the thermal hysteresis can be unit-tested without a clock,
a database or a network.
"""

import math
from datetime import datetime, timedelta

PROFILE_NAMES = ("ADULT_VEGETATIVE", "FLOWERING_FRUITING", "OVERWINTERING")

# Human-readable labels used by the portal badges (spec table §4.1).
PROFILE_LABELS = {
    "ADULT_VEGETATIVE": "Crescita",
    "FLOWERING_FRUITING": "Fioritura",
    "OVERWINTERING": "Svernamento",
}

# Defaults mirrored from config.yaml so a config without a ``lighting:``
# section (e.g. TEST_CONFIG, older installs) still works. config.yaml wins
# when present; service_config overrides both (watering_plan pattern).
DEFAULT_PROFILES: dict[str, dict] = {
    "ADULT_VEGETATIVE": {
        "photoperiod_hours": 15,
        "intensity_percent": 80.0,
        "intensity_range": [75, 85],
    },
    "FLOWERING_FRUITING": {
        "photoperiod_hours": 15,
        "intensity_percent": 95.0,
        "intensity_range": [85, 100],
    },
    "OVERWINTERING": {
        "photoperiod_hours": 11,
        "intensity_percent": 50.0,
        "intensity_range": [40, 60],
    },
}

# Seasonal windows: profile -> start date (``MM-DD``). A window runs until
# the day before the next profile's start date; OVERWINTERING wraps the year
# (1 Nov -> Dec -> Jan -> 28/29 Feb), which is why the lookup compares dates
# cyclically instead of assuming a single contiguous range.
DEFAULT_SEASONAL_WINDOWS: dict[str, str] = {
    "OVERWINTERING": "11-01",
    "ADULT_VEGETATIVE": "03-01",
    "FLOWERING_FRUITING": "06-01",
}

DEFAULT_LONGITUDE = 10.72       # Montecchio Emilia (RE)
DEFAULT_TZ_LONGITUDE = 15.0     # Europe/Rome standard meridian


def _mmdd(month_day: str) -> tuple[int, int]:
    """``"03-01"`` -> ``(3, 1)``. Raises ValueError on malformed input."""
    month_str, day_str = month_day.split("-")
    return int(month_str), int(day_str)


def profile_for_date(month_day: str, windows: dict[str, str] | None = None) -> str:
    """Active profile for a local ``MM-DD`` date.

    Windows are start dates: the active one is the latest start <= the date,
    wrapping to the latest start of all when the date precedes every start
    (that is exactly how OVERWINTERING covers Nov -> Feb).
    """
    windows = windows or DEFAULT_SEASONAL_WINDOWS
    starts = sorted((_mmdd(md), name) for name, md in windows.items())
    if not starts:
        return "ADULT_VEGETATIVE"
    date = _mmdd(month_day)
    active = None
    for start, name in starts:
        if start <= date:
            active = name
    # Before the first start of the year -> the window that wraps from the
    # previous year (the last start in calendar order).
    return active if active is not None else starts[-1][1]


def next_switch(month_day: str, windows: dict[str, str] | None = None,
                year: int | None = None) -> datetime:
    """Local midnight of the next profile rotation after ``month_day``.

    Returns a naive datetime at 00:00 of the switch date (the caller makes
    it explicit in the API as an ISO string). Wraps into ``year + 1`` when
    the date is after every start.
    """
    windows = windows or DEFAULT_SEASONAL_WINDOWS
    starts = sorted((_mmdd(md), name) for name, md in windows.items())
    if not starts:
        raise ValueError("seasonal_windows is empty")
    date = _mmdd(month_day)
    ref_year = year if year is not None else 2000
    for (month, day), _name in starts:
        if date < (month, day):
            return datetime(ref_year, month, day)
    (month, day), _ = starts[0]
    return datetime(ref_year + 1, month, day)


def solar_noon(date: datetime, longitude: float = DEFAULT_LONGITUDE,
               tz_longitude: float = DEFAULT_TZ_LONGITUDE) -> datetime:
    """Local wall-clock time of solar noon for ``date``.

    Combines the equation of time (Spencer series, driven by the day of the
    year) with the offset between the site longitude and the timezone
    meridian, so the photoperiod window stays symmetric around the actual
    solar noon instead of artificially extending the night at the edges.
    """
    day_of_year = date.timetuple().tm_yday
    gamma = 2 * math.pi / 365.0 * (day_of_year - 1)
    eot = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    # Minutes from local midnight: 12:00 shifted east/west of the standard
    # meridian (4 min per degree) and by the equation of time.
    noon_minutes = 720.0 - 4.0 * (longitude - tz_longitude) - eot
    base = date.replace(hour=0, minute=0, second=0, microsecond=0)
    return base + timedelta(minutes=noon_minutes)


def photoperiod_window(date: datetime, photoperiod_hours: float,
                       longitude: float = DEFAULT_LONGITUDE,
                       tz_longitude: float = DEFAULT_TZ_LONGITUDE,
                       start_override: str | None = None
                       ) -> tuple[datetime, datetime]:
    """Light window for ``date``: symmetric around solar noon, or an
    explicit ``photoperiod_start`` (``"HH:MM"``) when configured."""
    if start_override:
        hour_str, minute_str = start_override.split(":")
        start = date.replace(hour=int(hour_str), minute=int(minute_str),
                             second=0, microsecond=0)
        return start, start + timedelta(hours=photoperiod_hours)
    noon = solar_noon(date, longitude, tz_longitude)
    half = timedelta(hours=photoperiod_hours / 2.0)
    return noon - half, noon + half


def in_window(now: datetime, start: datetime, end: datetime) -> bool:
    """True when ``now`` is inside [start, end), handling midnight wrap."""
    if end <= start:
        return now >= start or now < end
    return start <= now < end


def apply_derating(target_percent: float, temperature_c: float | None,
                   lighting_cfg: dict,
                   emergency_active: bool) -> tuple[float, str, bool]:
    """Thermal derating with hysteresis (spec §4.1).

    Returns ``(effective_percent, thermal_state, emergency_active)``:

    - ``T > temp_derating_start_c`` (30)  -> proportional throttle down to 0
      at ``temp_emergency_c`` (34);
    - ``T > temp_emergency_c``            -> emergency off;
    - recovery from emergency only when ``T < temp_resume_c`` (29) — the
      hysteresis band prevents rapid on/off cycling around the threshold;
    - thermal protection applies to *every* command, manual or Google too.

    ``emergency_active`` is the persisted hysteresis flag owned by the
    caller (AppState); the new value must be stored back.
    """
    if temperature_c is None:
        # No usable reading: keep the previous flag, do not throttle.
        return target_percent, ("emergency_off" if emergency_active else "normal"), emergency_active

    start = float(lighting_cfg.get("temp_derating_start_c", 30.0))
    emergency = float(lighting_cfg.get("temp_emergency_c", 34.0))
    resume = float(lighting_cfg.get("temp_resume_c", 29.0))

    if emergency_active:
        if temperature_c < resume:
            emergency_active = False  # recovered — fall through to normal checks
        else:
            return 0.0, "emergency_off", True

    if temperature_c > emergency:
        return 0.0, "emergency_off", True
    if temperature_c > start:
        span = emergency - start
        factor = 0.0 if span <= 0 else max(0.0, min(1.0, (emergency - temperature_c) / span))
        return round(target_percent * factor, 1), "throttle", False
    return target_percent, "normal", False


def resolve_profile(lighting_cfg: dict, now: datetime) -> tuple[str, str]:
    """Effective ``(profile, source)``: manual selection or seasonal rotation."""
    mode = lighting_cfg.get("profile_mode", "auto")
    if mode == "manual":
        name = lighting_cfg.get("profile", "ADULT_VEGETATIVE")
        if name not in DEFAULT_PROFILES:
            name = "ADULT_VEGETATIVE"
        return name, "manual"
    windows = lighting_cfg.get("seasonal_windows") or DEFAULT_SEASONAL_WINDOWS
    try:
        return profile_for_date(now.strftime("%m-%d"), windows), "seasonal_rotation"
    except (ValueError, KeyError):
        logger_safe = lighting_cfg.get("profile", "ADULT_VEGETATIVE")
        name = logger_safe if logger_safe in DEFAULT_PROFILES else "ADULT_VEGETATIVE"
        return name, "manual"


def decide(lighting_cfg: dict, now: datetime, temperature_c: float | None,
           override: dict | None, emergency_active: bool) -> dict:
    """Full lighting decision for one instant (pure; no I/O).

    ``override`` is ``{"source": "panel"|"google", "on": bool,
    "percent": float, "expires_at": datetime|None}`` or None. An expired
    override is ignored (the caller should also drop it from its state).

    The returned dict is the contract consumed by the API status endpoint,
    the ESP push payload and the history writer.
    """
    cfg = lighting_cfg or {}
    profiles = cfg.get("profiles") or DEFAULT_PROFILES
    windows = cfg.get("seasonal_windows") or DEFAULT_SEASONAL_WINDOWS
    longitude = float(cfg.get("longitude", DEFAULT_LONGITUDE))
    tz_longitude = float(cfg.get("tz_longitude", DEFAULT_TZ_LONGITUDE))
    use_location = cfg.get("useLocation", "indoor")
    auto_enabled = use_location != "outdoor"
    auto_suppressed = not auto_enabled

    profile, source = resolve_profile(cfg, now)
    profile_cfg = profiles.get(profile) or DEFAULT_PROFILES[profile]
    label = PROFILE_LABELS.get(profile, profile)
    # Top-level ``photoperiod_hours`` (single "duration" field in Settings)
    # overrides the per-profile duration when set; otherwise the profile's
    # own value wins (spec §4.4: profiles are the source of truth).
    hours = float(cfg.get("photoperiod_hours") or profile_cfg.get("photoperiod_hours", 15))

    start, end = photoperiod_window(
        now, hours, longitude, tz_longitude, cfg.get("photoperiod_start")
    )
    in_photo = in_window(now, start, end)

    # Auto intent: profile intensity inside the photoperiod, off otherwise.
    # Outdoor suppresses the automatic side entirely (manual + Google stay).
    base_percent = (
        float(profile_cfg.get("intensity_percent", 0.0))
        if in_photo and auto_enabled
        else 0.0
    )

    # Manual override (panel or Google) wins over the automatic intent but
    # never over the thermal protection.
    mode = "auto"
    target_before_thermal = base_percent
    state = "active" if base_percent > 0 else ("suspended" if auto_suppressed else "off")
    decision = None

    if override is not None:
        expired = override.get("expires_at") is not None and now >= override["expires_at"]
        if not expired:
            mode = "manual" if override.get("on") else "off"
            target_before_thermal = (
                float(override.get("percent", 100.0)) if override.get("on") else 0.0
            )
            state = "override"
            src = override.get("source", "panel")
            decision = (
                f"Override {src} — {target_before_thermal:.0f}%"
                if override.get("on")
                else f"Override {src} — spenta"
            )

    if decision is None:
        if auto_suppressed:
            decision = "Automatica sospesa — all'aperto c'è già la luce del sole"
        elif target_before_thermal > 0:
            decision = f"Profilo {label} ({'auto' if source == 'seasonal_rotation' else 'manuale'}) – {target_before_thermal:.0f}%"
        else:
            decision = f"Notte — fuori fotoperiodo ({start.strftime('%H:%M')}–{end.strftime('%H:%M')})"

    target, thermal_state, emergency = apply_derating(
        target_before_thermal, temperature_c, cfg, emergency_active
    )
    if thermal_state == "emergency_off":
        state = "emergency_off"
        decision = f"Protezione termica: {temperature_c:.1f} °C — luce spenta"
    elif thermal_state == "throttle":
        state = "thermal_throttle"
        decision = f"Derating termico: {temperature_c:.1f} °C → {target:.0f}%"

    switch_at = None
    if source == "seasonal_rotation":
        switch_at = next_switch(now.strftime("%m-%d"), windows, year=now.year)

    return {
        "profile": profile,
        "profile_label": label,
        "profile_source": source,
        "profile_mode": cfg.get("profile_mode", "auto"),
        "next_switch_at": switch_at.isoformat() if switch_at else None,
        "useLocation": use_location,
        "autoSuppressed": auto_suppressed,
        "suppression_reason": "useLocation: outdoor" if auto_suppressed else None,
        "autoEnabled": auto_enabled,
        "photoperiod_start": start.strftime("%H:%M"),
        "photoperiod_end": end.strftime("%H:%M"),
        "inPhotoperiod": in_photo,
        "basePercent": round(base_percent, 1),
        "targetPercent": round(target, 1),
        "thermalState": thermal_state,
        "emergencyActive": emergency,
        "temperature_c": temperature_c,
        "mode": mode,
        "state": state,
        "decision": decision,
        "rampMinutes": int(cfg.get("ramp_minutes", 20)),
    }


def light_payload(decision: dict) -> dict:
    """ESP ``POST /light`` payload built from a decision (spec §3.4).

    The profile/season logic stays server-side: the firmware only receives
    the already-resolved window, target and ``autoEnabled`` flag.

    Manual overrides (portal switch/slider, Google) are wall-switch style:
    they go out with ``rampMinutes: 0``, which the firmware resolves as
    "jump straight to the target" (the 500 ms relay settle and the 120 s
    anti-chattering still apply). The configured multi-minute ramp is kept
    for the automatic side only — applying the soft sunrise/sunset ramp to
    an "off" tap would otherwise take ``ramp_minutes`` minutes before the
    relay actually opens (spec §3.3).
    """
    ramp = 0 if decision.get("state") == "override" else int(decision["rampMinutes"])
    payload = {
        "mode": decision["mode"] if decision["mode"] in ("auto", "manual", "off") else "auto",
        "autoEnabled": bool(decision["autoEnabled"]),
        "targetPercent": float(decision["targetPercent"]),
        "photoperiodStart": decision["photoperiod_start"],
        "photoperiodEnd": decision["photoperiod_end"],
        "rampMinutes": ramp,
    }
    return payload
