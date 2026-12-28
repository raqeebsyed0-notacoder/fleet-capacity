"""fleet-capacity - unified Hermes plugin: capacity gate + snapshot refresh.

Importable without a running Hermes host (stdlib only at import time).
The gate/probe modules are loaded lazily from
<data root>/euphoria/capacity-control/ via importlib file loading, so this
package never needs that directory on sys.path and never shadows other
modules named gate or probe.

Hook policy (pre_tool_call):
- Only delegate_task is gated. Every other tool returns None untouched.
- Blocks delegate_task only when the active provider (openrouter) is at
  or above the 90 percent non-critical reserve line, or when
  gate.decide (estimated cost 0, provider openrouter) would refuse.
- Missing or stale snapshot: fail open and record the event in
  gate-ledger.jsonl.
- HERMES_CAPACITY_BYPASS=1 is the human-cleared exception mechanism: it
  is honoured only as an explicit human-set environment flag, and every
  use is recorded in the ledger. No other bypass is accepted.
- Never prints secrets; tool args are never written to the ledger.

Idle task: refresh-snapshot every 0.5 hour (min_idle_hours 0.25) via
probe.collect_live, written atomically to snapshot.json. Every failure
is caught so a failed refresh never breaks a session.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DATA_ROOT = Path.home() / "euphoria-v2" / "work" / "spaces-plugins-2026-12-21" / "data"


def data_root() -> Path:
    """Single data root: SPACES_DATA_DIR, else the staging home's data/ dir."""
    override = os.environ.get("SPACES_DATA_DIR")
    return Path(override) if override else DEFAULT_DATA_ROOT


CAPACITY_DIR = Path(os.environ.get("FC_CAPACITY_DIR")
                    or (data_root() / "euphoria" / "capacity-control"))
ACTIVE_PROVIDER = "openrouter"
RESERVE_PCT_NONCRITICAL = 90.0
STALE_SECONDS = 3600.0

_gate_mod = None
_probe_mod = None


def snapshot_path() -> Path:
    override = os.environ.get("FC_SNAPSHOT_PATH")
    if override:
        return Path(override)
    return CAPACITY_DIR / "snapshot.json"


def ledger_path() -> Path:
    override = os.environ.get("FC_GATE_LEDGER")
    return Path(override) if override else CAPACITY_DIR / "gate-ledger.jsonl"


def route_matrix_path() -> Path:
    return snapshot_path().with_name("route-matrix.json")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _gate():
    global _gate_mod
    if _gate_mod is None:
        _gate_mod = _load_module("fleet_capacity_gate", CAPACITY_DIR / "gate.py")
    return _gate_mod


def _probe():
    global _probe_mod
    if _probe_mod is None:
        _probe_mod = _load_module("fleet_capacity_probe", CAPACITY_DIR / "probe.py")
    return _probe_mod


def _ledger(event: str, detail: dict[str, Any] | None = None) -> None:
    """Append one JSONL event. Best effort only; never raises, never logs args."""
    try:
        record: dict[str, Any] = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "event": event,
        }
        if detail:
            record.update(detail)
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except Exception:
        pass


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _load_snapshot() -> tuple[dict[str, Any] | None, str | None]:
    """Return (snapshot, None) when fresh, else (None, reason)."""
    path = snapshot_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, "snapshot_missing"
    try:
        snap = json.loads(raw)
    except (TypeError, ValueError):
        return None, "snapshot_invalid_json"
    if not isinstance(snap, dict):
        return None, "snapshot_invalid_json"
    generated = _parse_ts(snap.get("generated_at_utc"))
    if generated is None:
        return None, "snapshot_no_timestamp"
    age = (datetime.now(timezone.utc) - generated).total_seconds()
    if age < 0 or age > STALE_SECONDS:
        return None, "snapshot_stale"
    return snap, None


def _load_route_matrix() -> Any:
    try:
        return json.loads(route_matrix_path().read_text(encoding="utf-8"))
    except Exception:
        return None


def _block(message: str) -> dict[str, Any]:
    return {"action": "block", "message": message}


def on_pre_tool_call(tool_name: str = "", args: dict | None = None, **kw: Any) -> dict | None:
    """Gate delegate_task on the openrouter 90 percent reserve line. Fail open when stale/missing."""
    name = tool_name or kw.get("tool_name") or kw.get("name") or ""
    if name != "delegate_task":
        return None

    # Human-cleared exception only: explicit env flag, recorded in the ledger.
    if os.environ.get("HERMES_CAPACITY_BYPASS") == "1":
        _ledger("bypass_human_cleared", {"tool": name})
        return None

    snap, problem = _load_snapshot()
    if snap is None:
        _ledger("fail_open", {"tool": name, "reason": problem})
        return None

    try:
        gate = _gate()
        providers = snap.get("providers") if isinstance(snap.get("providers"), dict) else {}
        entry = providers.get(ACTIVE_PROVIDER) if isinstance(providers, dict) else None
        pct = None
        if isinstance(entry, dict):
            utilisation, _limit, _remaining, _src = gate.provider_utilisation(entry)
            pct = utilisation

        at_reserve = pct is not None and pct >= RESERVE_PCT_NONCRITICAL
        decision = None
        if not at_reserve:
            result = gate.decide(
                snap,
                provider=ACTIVE_PROVIDER,
                estimated_cost_usd=0.0,
                critical=False,
                reserve_line=RESERVE_PCT_NONCRITICAL,
                routes=_load_route_matrix(),
            )
            decision = result.get("decision")
            if decision == "refuse":
                _ledger("blocked_gate_refuse", {"tool": name, "decision": decision,
                                                 "utilisation_pct": pct,
                                                 "reasons": result.get("reasons")})
                return _block(
                    "fleet-capacity: delegate_task refused by capacity gate "
                    f"(provider={ACTIVE_PROVIDER}, decision=refuse, "
                    f"utilisation_pct={pct}, reasons={result.get('reasons')}). "
                    "Set HERMES_CAPACITY_BYPASS=1 only as a human-cleared exception."
                )
            return None

        _ledger("blocked_reserve_line", {"tool": name, "provider": ACTIVE_PROVIDER,
                                         "utilisation_pct": pct,
                                         "threshold_pct": RESERVE_PCT_NONCRITICAL})
        return _block(
            "fleet-capacity: delegate_task blocked because the active provider "
            f"(openrouter) is at {pct}% used, at or above the "
            "90 percent non-critical reserve line. "
            "Set HERMES_CAPACITY_BYPASS=1 only as a human-cleared exception."
        )
    except Exception as exc:  # fail open, but leave a ledger trail
        _ledger("fail_open", {"tool": name, "reason": "gate_error",
                              "error_type": type(exc).__name__})
        return None


def refresh_snapshot(run: Any = None) -> str:
    """Idle task body: refresh snapshot.json via probe.collect_live. Never raises."""
    try:
        probe = _probe()
        snap = probe.collect_live()
        if not isinstance(snap, dict):
            raise ValueError("collect_live returned non-dict")
        path = snapshot_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".snapshot-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(snap, fh, indent=2, default=str)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        _ledger("snapshot_refreshed", {"mode": snap.get("mode")})
        return f"snapshot refreshed at {snap.get('generated_at_utc')}"
    except Exception as exc:
        _ledger("refresh_failed", {"error_type": type(exc).__name__})
        return f"snapshot refresh failed ({type(exc).__name__}); keeping previous snapshot"


def register(ctx) -> None:
    """Register the pre_tool_call gate and the 30 minute snapshot refresh idle task."""
    try:
        if hasattr(ctx, "register_hook"):
            ctx.register_hook("pre_tool_call", on_pre_tool_call)
    except Exception:
        pass
    try:
        if hasattr(ctx, "register_idle_task"):
            ctx.register_idle_task(
                "refresh-snapshot",
                refresh_snapshot,
                interval_hours=0.5,
                min_idle_hours=0.25,
            )
    except Exception:
        pass
