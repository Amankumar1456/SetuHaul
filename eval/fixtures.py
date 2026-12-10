"""
Seed, reset and tear down the eval fixtures.

Everything the eval writes uses an `EVAL-` id prefix, and teardown deletes only
rows with that prefix, so it can run against a shared Supabase project without
touching real data. A dedicated Supabase project is still the safer choice.

The repository's migrations do not create the core tables (drivers, shipments,
facilities, appointment_slots, appointments, ...), so the exact column set is
not known from the repo. To stay compatible with whatever the live schema has,
each fixture row is cloned from an existing row of the same table and only the
fields the app reads are overwritten.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from eval.scenarios import SCENARIOS

PREFIX = "EVAL-"
FAC_OPEN = "EVAL-FAC-OPEN"
FAC_FULL = "EVAL-FAC-FULL"
SLOT_HOURS = 12          # hourly slots for the next 12 hours
SLOT_MINUTES = 60        # >= expected_unload_min (30) + 15 min buffer
OPEN_DOCKS = ("STANDARD", "REEFER")   # no HEAVY slots on purpose (MECH-05)


def driver_id(i: int) -> str:
    return f"EVAL-DRV-{i:02d}"


def shipment_id(i: int) -> str:
    return f"EVAL-SHP-{i:02d}"


def _template(sb, table: str, exclude_prefix_col: str) -> dict:
    res = sb.table(table).select("*").not_.like(exclude_prefix_col, f"{PREFIX}%").limit(1).execute()
    if not res.data:
        raise RuntimeError(
            f"Table '{table}' has no rows to clone a fixture from. "
            "Load your seed data first (the app's demo data)."
        )
    row = dict(res.data[0])
    for k in ("created_at", "updated_at", "id"):
        row.pop(k, None)
    return row


def _insert(sb, table: str, rows: list[dict]) -> None:
    try:
        sb.table(table).insert(rows).execute()
    except Exception as e:  # make schema mismatches obvious
        raise RuntimeError(f"Insert into '{table}' failed: {e}. First row: {rows[0]}") from e


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def seed(sb, original_status: str = "CONFIRMED") -> dict:
    """Create the facilities, slots, drivers, shipments and original appointments."""
    teardown(sb, redis=None)  # idempotent re-seed

    now = datetime.now(timezone.utc)
    first_slot = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)

    fac_t = _template(sb, "facilities", "facility_id")
    _insert(sb, "facilities", [
        {**fac_t, "facility_id": FAC_OPEN, "facility_name": "SetuHaul Eval Warehouse (open)"},
        {**fac_t, "facility_id": FAC_FULL, "facility_name": "SetuHaul Eval Warehouse (no slots)"},
    ])

    slot_t = _template(sb, "appointment_slots", "slot_id")
    slots = []
    for dock in OPEN_DOCKS:
        for h in range(SLOT_HOURS):
            start = first_slot + timedelta(hours=h)
            slots.append({
                **slot_t,
                "slot_id": f"EVAL-SLOT-{dock[:3]}-{h:02d}",
                "facility_id": FAC_OPEN,
                "dock_id": f"EVAL-DOCK-{dock[:3]}",
                "dock_type": dock,
                "slot_start_ts": _iso(start),
                "slot_end_ts": _iso(start + timedelta(minutes=SLOT_MINUTES)),
                "slot_status": "OPEN",
            })

    drv_t = _template(sb, "drivers", "driver_id")
    shp_t = _template(sb, "shipments", "shipment_id")
    apt_t = _template(sb, "appointments", "appointment_id")

    drivers, shipments, orig_slots, appts = [], [], [], []
    for i, sc in enumerate(SCENARIOS, start=1):
        dock = sc.get("dock", "STANDARD")
        fac = FAC_FULL if sc.get("facility") == "full" else FAC_OPEN
        drivers.append({**drv_t, "driver_id": driver_id(i),
                        "driver_name": f"Eval Driver {i:02d}", "phone": f"90000000{i:02d}"})
        shipments.append({**shp_t, "shipment_id": shipment_id(i), "driver_id": driver_id(i),
                          "destination_facility_id": fac, "required_dock_type": dock,
                          "current_status": "IN_TRANSIT",
                          "priority_code": sc.get("priority", "NORMAL"),
                          "cargo_desc": sc.get("cargo", "General FMCG cartons"),
                          "expected_unload_min": 30})
        # The appointment the driver is about to miss: starts in 15 minutes.
        o_start = now + timedelta(minutes=15)
        orig_slots.append({**slot_t, "slot_id": f"EVAL-SLOT-ORIG-{i:02d}", "facility_id": fac,
                           "dock_id": f"EVAL-DOCK-ORIG-{i:02d}", "dock_type": dock,
                           "slot_start_ts": _iso(o_start),
                           "slot_end_ts": _iso(o_start + timedelta(minutes=SLOT_MINUTES)),
                           "slot_status": "OPEN"})
        appts.append({**apt_t, "appointment_id": f"EVAL-APT-ORIG-{i:02d}",
                      "shipment_id": shipment_id(i), "slot_id": f"EVAL-SLOT-ORIG-{i:02d}",
                      "appointment_status": original_status, "booking_source": "EVAL_SEED",
                      "is_current": 1, "booked_at": _iso(now - timedelta(days=1)),
                      **{k: None for k in ("cancelled_at", "cancellation_reason") if k in apt_t}})

    _insert(sb, "drivers", drivers)
    _insert(sb, "shipments", shipments)
    _insert(sb, "appointment_slots", slots + orig_slots)
    _insert(sb, "appointments", appts)
    return {"first_slot_utc": _iso(first_slot), "open_slots": len(slots),
            "original_appointment_status": original_status}


def reset(sb, r, original_status: str = "CONFIRMED") -> None:
    """Return shared state (slots, holds, caches) to the seeded state between scenarios."""
    sb.table("appointments").delete().like("shipment_id", "EVAL-SHP-%") \
        .not_.like("appointment_id", "EVAL-APT-ORIG-%").execute()
    sb.table("appointments").update({"is_current": 1, "appointment_status": original_status}) \
        .like("appointment_id", "EVAL-APT-ORIG-%").execute()
    sb.table("chat_threads").update({"thread_status": "CLOSED"}).like("driver_id", "EVAL-DRV-%").execute()
    for pattern in ("hold:EVAL-*", "driver_ctx:EVAL-*"):
        for key in r.scan_iter(pattern):
            r.delete(key)


def teardown(sb, redis=None) -> None:
    """Delete every EVAL- row (children first) and EVAL- Redis keys."""
    threads = sb.table("chat_threads").select("thread_id").like("driver_id", "EVAL-DRV-%").execute().data or []
    tids = [t["thread_id"] for t in threads]
    if tids:
        sb.table("chat_messages").delete().in_("thread_id", tids).execute()
    steps = [
        ("driver_exceptions", "driver_id", "EVAL-DRV-%"),
        ("chat_threads", "driver_id", "EVAL-DRV-%"),
        ("eta_updates", "shipment_id", "EVAL-SHP-%"),
        ("decision_audit", "actor_id", "EVAL-%"),
        ("decision_audit", "affected_shipment_id", "EVAL-%"),
        ("appointments", "shipment_id", "EVAL-SHP-%"),
        ("appointment_slots", "slot_id", "EVAL-SLOT-%"),
        ("shipments", "shipment_id", "EVAL-SHP-%"),
        ("drivers", "driver_id", "EVAL-DRV-%"),
        ("facilities", "facility_id", "EVAL-FAC-%"),
    ]
    for table, col, pat in steps:
        sb.table(table).delete().like(col, pat).execute()
    if redis is not None:
        for pattern in ("hold:EVAL-*", "driver_ctx:EVAL-*"):
            for key in redis.scan_iter(pattern):
                redis.delete(key)
        for tid in tids:
            redis.delete(f"conversation:{tid}")
