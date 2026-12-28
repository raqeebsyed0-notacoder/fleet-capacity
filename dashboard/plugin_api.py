"""Read only dashboard backend for the fleet-capacity plugin.

Mounted by the dashboard host at /api/plugins/fleet-capacity/.
Standalone testable: only fastapi and the standard library are used.
The snapshot is opened read-only from
<data root>/euphoria/capacity-control/snapshot.json (override with the
FC_SNAPSHOT_PATH environment variable). No POST/PUT/DELETE routes.
"""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter

router = APIRouter()

DEFAULT_DATA_ROOT = Path.home() / "euphoria-v2" / "work" / "spaces-plugins-2026-12-21" / "data"


def data_root() -> Path:
    """Single data root: SPACES_DATA_DIR, else the staging home's data/ dir."""
    override = os.environ.get("SPACES_DATA_DIR")
    return Path(override) if override else DEFAULT_DATA_ROOT


DEFAULT_SNAPSHOT = data_root() / "euphoria" / "capacity-control" / "snapshot.json"
CAPACITY_DIR = data_root() / "euphoria" / "capacity-control"
RESERVE_PCT_NONCRITICAL = 90.0
CRITICAL_FLOOR_PCT = 95.0
STALE_SECONDS = 3600.0

_gate_mod = None


def snapshot_path() -> Path:
    override = os.environ.get("FC_SNAPSHOT_PATH")
    return Path(override) if override else DEFAULT_SNAPSHOT


def route_matrix_path() -> Path:
    override = os.environ.get("FC_ROUTE_MATRIX_PATH")
    if override:
        return Path(override)
    sibling = snapshot_path().with_name("route-matrix.json")
    if sibling.exists() or snapshot_path().parent == DEFAULT_SNAPSHOT.parent:
        return sibling
    return CAPACITY_DIR / "route-matrix.json"


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_gate():
    global _gate_mod
    if _gate_mod is not None:
        return _gate_mod
    gate_path = CAPACITY_DIR / "gate.py"
    try:
        spec = importlib.util.spec_from_file_location("fleet_capacity_gate_api", str(gate_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _gate_mod = mod
        return mod
    except Exception:
        return None


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _provider_utilisation(entry: Any) -> tuple[float | None, float | None, float | None]:
    """Return (percent_used, limit_usd, remaining_usd) for one provider entry."""
    if not isinstance(entry, dict):
        return None, None, None
    gate = _load_gate()
    if gate is not None:
        try:
            pct, limit, remaining, _src = gate.provider_utilisation(entry)
            return _num(pct), _num(limit), _num(remaining)
        except Exception:
            pass
    pct = _num(entry.get("utilisation_pct")) or _num(entry.get("utilization_pct"))
    eb = entry.get("effective_budget") if isinstance(entry.get("effective_budget"), dict) else {}
    limit = _num(entry.get("limit_usd")) or _num(eb.get("limit_usd"))
    remaining = _num(entry.get("limit_remaining_usd"))
    if remaining is None:
        remaining = _num(eb.get("remaining_usd"))
    if pct is None and limit is not None and remaining is not None and limit > 0:
        pct = round(max(0.0, min(100.0, (1 - remaining / limit) * 100)), 4)
    return pct, limit, remaining


def _gate_state(name: str, entry: Any) -> dict[str, Any]:
    pct, limit, remaining = _provider_utilisation(entry)
    if pct is None:
        decision = "unknown"
    elif pct >= RESERVE_PCT_NONCRITICAL:
        decision = "refuse_noncritical"
    else:
        decision = "allow"
    if pct is not None and pct >= CRITICAL_FLOOR_PCT:
        critical_decision = "refuse_critical"
    elif pct is None:
        critical_decision = "unknown"
    else:
        critical_decision = "allow"
    status = entry.get("status") if isinstance(entry, dict) else None
    note = entry.get("note") if isinstance(entry, dict) else None
    return {
        "provider": name,
        "status": status,
        "percent_used": pct,
        "utilisation_pct": pct,
        "remaining_usd": remaining,
        "limit_usd": limit,
        "remaining_pct": (round(100.0 - pct, 4) if pct is not None else None),
        "gate_noncritical": decision,
        "gate_critical": critical_decision,
        "threshold_noncritical_pct": RESERVE_PCT_NONCRITICAL,
        "threshold_critical_pct": CRITICAL_FLOOR_PCT,
        "note": note,
    }


def _summary_payload() -> dict[str, Any]:
    snap_path = snapshot_path()
    snapshot = _read_json(snap_path)
    if not isinstance(snapshot, dict):
        snapshot = {}
    route_matrix = _read_json(route_matrix_path())
    if not isinstance(route_matrix, dict):
        route_matrix = {}

    thresholds: dict[str, Any] = {
        "noncritical_reserve_line_pct_used": RESERVE_PCT_NONCRITICAL,
        "critical_floor_pct_used": CRITICAL_FLOOR_PCT,
    }
    proposed = route_matrix.get("thresholds_proposed_not_confirmed")
    if isinstance(proposed, dict):
        thresholds["proposed"] = proposed

    providers_raw = snapshot.get("providers") if isinstance(snapshot.get("providers"), dict) else {}
    providers: dict[str, Any] = {}
    gate_state: dict[str, Any] = {}
    for pname in ("openrouter", "nous_portal", "nvidia_nim"):
        entry = providers_raw.get(pname) if isinstance(providers_raw, dict) else None
        state = _gate_state(pname, entry if isinstance(entry, dict) else {})
        providers[pname] = state
        gate_state[pname] = {
            "decision_noncritical": state["gate_noncritical"],
            "decision_critical": state["gate_critical"],
            "percent_used": state["percent_used"],
            "status": state["status"],
        }
    # Include any extra provider keys present in the snapshot.
    if isinstance(providers_raw, dict):
        for pname, entry in providers_raw.items():
            if pname not in providers and isinstance(entry, dict):
                state = _gate_state(pname, entry)
                providers[pname] = state
                gate_state[pname] = {
                    "decision_noncritical": state["gate_noncritical"],
                    "decision_critical": state["gate_critical"],
                    "percent_used": state["percent_used"],
                    "status": state["status"],
                }

    generated_at = snapshot.get("generated_at_utc")
    stale = True
    age_seconds = None
    if isinstance(generated_at, str) and generated_at:
        try:
            dt = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_seconds = (datetime.now(timezone.utc) - dt).total_seconds()
            stale = age_seconds < 0 or age_seconds > STALE_SECONDS
        except ValueError:
            stale = True

    return {
        "ok": True,
        "readonly": True,
        "snapshot": snapshot,
        "snapshot_path": str(snap_path),
        "snapshot_present": bool(snapshot),
        "route_matrix": route_matrix,
        "thresholds": thresholds,
        "providers": providers,
        "gate_state": gate_state,
        "last_refresh": generated_at,
        "generated_at_utc": generated_at,
        "snapshot_age_seconds": age_seconds,
        "snapshot_stale": stale,
        "mode": snapshot.get("mode"),
    }


@router.get("/health")
def health() -> dict[str, Any]:
    payload = _summary_payload()
    return {
        "ok": True,
        "readonly": True,
        "snapshot_path": payload["snapshot_path"],
        "snapshot_present": payload["snapshot_present"],
        "snapshot_stale": payload["snapshot_stale"],
        "last_refresh": payload["last_refresh"],
    }


@router.get("/summary")
def summary() -> dict[str, Any]:
    return _summary_payload()
