#!/usr/bin/env python3
"""Verification for fleet-capacity (named verify_*, not test_*).

Runs against the staging data root (SPACES_DATA_DIR, default
~/euphoria-v2/work/spaces-plugins-2026-12-21/data).

Two modes are always reported separately, because this host has no live quota
source:

1. REAL data - the snapshot.json that actually exists. On this host it is
   absent, so the checks assert that the API reports "no snapshot" instead of
   inventing one, and that the route matrix and thresholds still serve.
2. SYNTHETIC FIXTURES - generated at run time into a temp dir, clearly marked
   _fixture, used to prove the gate blocks at 96 percent and allows at 37
   percent, and to exercise the API aggregation. They are not live numbers.

Run: python3 verify_capacity_space.py
Exit 0 only when every check passes.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = Path.home() / "euphoria-v2" / "work" / "spaces-plugins-2026-12-21" / "data"
DATA = Path(os.environ.get("SPACES_DATA_DIR") or DEFAULT_DATA)
CAP = DATA / "euphoria" / "capacity-control"
FIXTURES = Path(tempfile.mkdtemp(prefix="fc-fixtures-"))
failures: list[str] = []
infos: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {label}" + (f" :: {detail}" if detail else ""))
    if not ok:
        failures.append(label)


def info(label: str, detail: str = "") -> None:
    print(f"[INFO] {label}" + (f" :: {detail}" if detail else ""))
    infos.append(label)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_fixture(pct: float, name: str) -> Path:
    """Write a clearly marked synthetic snapshot. Never presented as live."""
    snap = {
        "_fixture": True,
        "note": "synthetic fixture for verify_capacity_space.py - not a live reading",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "live",
        "providers": {
            "openrouter": {
                "status": "ok",
                "utilisation_pct": pct,
                "limit_usd": 100.0,
                "limit_remaining_usd": round(100.0 - pct, 6),
            },
            "nous_portal": {"status": "ok", "utilisation_pct": 41.0,
                            "limit_usd": None, "limit_remaining_usd": None},
            "nvidia_nim": {"status": "no_public_quota_api", "utilisation_pct": None,
                           "limit_usd": None, "limit_remaining_usd": None},
        },
    }
    path = FIXTURES / name
    path.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    return path


def set_paths(snapshot: Path | None, ledger: Path) -> None:
    if snapshot is None:
        os.environ.pop("FC_SNAPSHOT_PATH", None)
    else:
        os.environ["FC_SNAPSHOT_PATH"] = str(snapshot)
    os.environ["FC_ROUTE_MATRIX_PATH"] = str(CAP / "route-matrix.json")
    os.environ["FC_GATE_LEDGER"] = str(ledger)


def main() -> int:
    os.environ["SPACES_DATA_DIR"] = str(DATA)
    print(f"data root: {DATA}")
    print(f"capacity dir: {CAP}")
    live_snapshot = CAP / "snapshot.json"
    if live_snapshot.exists():
        info("live snapshot present", str(live_snapshot))
    else:
        info("no live snapshot on this host (expected: no quota source configured)",
             "real-data checks assert an explicit absent snapshot; fixtures are synthetic")

    # --- API: real data state (absent snapshot) -----------------------------
    fastapi_present = True
    try:
        import fastapi  # noqa: F401
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except Exception as exc:
        fastapi_present = False
        print(f"[INFO] fastapi unavailable ({type(exc).__name__}); using source checks only")

    api = load_module("fleet_capacity_plugin_api", PLUGIN_DIR / "dashboard" / "plugin_api.py")
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)

    if fastapi_present:
        set_paths(None, FIXTURES / "ledger-absent.jsonl")
        health = client.get("/health")
        check("GET /health 200 (real data state)", health.status_code == 200,
              f"status={health.status_code} body={health.text[:200]}")
        hb = health.json()
        check("real-data /health reports no snapshot instead of inventing one",
              hb.get("snapshot_present") is False and hb.get("last_refresh") is None,
              f"snapshot_present={hb.get('snapshot_present')} last_refresh={hb.get('last_refresh')}")

        summary = client.get("/summary")
        check("GET /summary 200 (real data state)", summary.status_code == 200,
              f"status={summary.status_code}")
        body = summary.json() if summary.status_code == 200 else {}
        check("summary has providers.openrouter/nous_portal/nvidia_nim",
              all(p in (body.get("providers") or {}) for p in
                  ("openrouter", "nous_portal", "nvidia_nim")),
              f"providers={list((body.get('providers') or {}).keys())}")
        nim = (body.get("providers") or {}).get("nvidia_nim") or {}
        check("real-data nvidia_nim carries no invented percent (never zero)",
              nim.get("percent_used") is None,
              f"status={nim.get('status')} percent_used={nim.get('percent_used')}")
        check("summary has thresholds 90/95",
              (body.get("thresholds") or {}).get("noncritical_reserve_line_pct_used") == 90.0
              and (body.get("thresholds") or {}).get("critical_floor_pct_used") == 95.0,
              f"thresholds={body.get('thresholds')}")
        lanes = len(((body.get("route_matrix") or {}).get("lanes")) or [])
        check("summary serves the 7-lane route matrix", lanes == 7, f"lanes={lanes}")
        check("summary last_refresh is None when no snapshot exists",
              body.get("last_refresh") is None, f"last_refresh={body.get('last_refresh')}")
        check("summary snapshot_stale true when no snapshot exists",
              bool(body.get("snapshot_stale")), f"snapshot_stale={body.get('snapshot_stale')}")

        for method in ("post", "put", "delete"):
            fn = getattr(client, method)
            resp = fn("/summary")
            check(f"{method.upper()} /summary rejected (no write route)",
                  resp.status_code in (404, 405), f"status={resp.status_code}")
            resp_h = fn("/health")
            check(f"{method.upper()} /health rejected (no write route)",
                  resp_h.status_code in (404, 405), f"status={resp_h.status_code}")
        routes_seen = sorted({tuple(sorted(getattr(r, "methods", []) or [])) for r in api.router.routes})
        check("router exposes only GET methods", all(set(m) <= {"GET", "HEAD"} for m in routes_seen),
              f"methods={routes_seen}")

        # --- API with a synthetic 37% fixture -------------------------------
        set_paths(make_fixture(37.0, "snapshot.fixture-37.json"), FIXTURES / "ledger-37.jsonl")
        low = client.get("/summary")
        low_body = low.json() if low.status_code == 200 else {}
        low_prov = (low_body.get("providers") or {}).get("openrouter") or {}
        check("fixture 37%: /summary reports the fixture timestamp as last_refresh",
              bool(low_body.get("last_refresh")), f"last_refresh={low_body.get('last_refresh')}")
        check("fixture 37%: openrouter percent_used 37.0",
              low_prov.get("percent_used") == 37.0, f"percent_used={low_prov.get('percent_used')}")
        check("fixture 37%: gate_noncritical allow",
              low_prov.get("gate_noncritical") == "allow",
              f"gate_noncritical={low_prov.get('gate_noncritical')}")
        check("fixture 37%: snapshot_stale false",
              low_body.get("snapshot_stale") is False,
              f"snapshot_stale={low_body.get('snapshot_stale')}")
        nim_low = (low_body.get("providers") or {}).get("nvidia_nim") or {}
        check("fixture 37%: nvidia_nim reported no_public_quota_api with no percent",
              nim_low.get("status") == "no_public_quota_api"
              and nim_low.get("percent_used") is None,
              f"status={nim_low.get('status')} percent_used={nim_low.get('percent_used')}")

        # --- API with a synthetic 96% fixture -------------------------------
        set_paths(make_fixture(96.0, "snapshot.fixture-96.json"), FIXTURES / "ledger-96.jsonl")
        high = client.get("/summary")
        high_body = high.json() if high.status_code == 200 else {}
        high_prov = (high_body.get("providers") or {}).get("openrouter") or {}
        check("fixture 96%: openrouter percent_used 96.0",
              high_prov.get("percent_used") == 96.0, f"percent_used={high_prov.get('percent_used')}")
        check("fixture 96%: gate_noncritical refuse_noncritical",
              high_prov.get("gate_noncritical") == "refuse_noncritical",
              f"gate_noncritical={high_prov.get('gate_noncritical')}")
    else:
        src = (PLUGIN_DIR / "dashboard" / "plugin_api.py").read_text(encoding="utf-8")
        check("plugin_api source has no write route decorators",
              ("@router.post" not in src and "@router.put" not in src and "@router.delete" not in src),
              "fastapi unavailable, so TestClient checks were not run")

    # --- Backend __init__: hook + idle registration --------------------------
    plugin = load_module("fleet_capacity_plugin_init", PLUGIN_DIR / "__init__.py")

    class FakeCtx:
        def __init__(self):
            self.hooks = {}
            self.idle = {}

        def register_hook(self, name, cb):
            self.hooks[name] = cb

        def register_idle_task(self, name, fn, **kw):
            self.idle[name] = (fn, kw)

    ctx = FakeCtx()
    plugin.register(ctx)
    check("pre_tool_call hook registered", "pre_tool_call" in ctx.hooks, f"hooks={list(ctx.hooks)}")
    idle_fn, idle_kw = ctx.idle.get("refresh-snapshot", (None, {}))
    check("idle task refresh-snapshot every 0.5h, min_idle 0.25",
          idle_fn is not None and idle_kw.get("interval_hours") == 0.5
          and idle_kw.get("min_idle_hours") == 0.25,
          f"idle={list(ctx.idle)} kw={idle_kw}")

    hook = ctx.hooks.get("pre_tool_call") or plugin.on_pre_tool_call
    check("read-only tool untouched by gate", hook("read_file", {}) is None)
    check("unrelated tool untouched by gate", hook("terminal", {"command": "ls"}) is None)

    # --- Gate behaviour with synthetic fixtures ------------------------------
    ledger = FIXTURES / "ledger-gate.jsonl"
    if ledger.exists():
        ledger.unlink()

    set_paths(make_fixture(37.0, "snapshot.fixture-37-gate.json"), ledger)
    check("delegate_task allowed at 37 percent (fixture)", hook("delegate_task", {}) is None,
          f"result={hook('delegate_task', {})!r}")

    set_paths(make_fixture(96.0, "snapshot.fixture-96-gate.json"), ledger)
    blocked = hook("delegate_task", {})
    check("delegate_task blocked at/above 90 percent (fixture)",
          bool(blocked and blocked.get("action") == "block"), f"result={blocked!r}")

    os.environ["HERMES_CAPACITY_BYPASS"] = "1"
    bypassed = hook("delegate_task", {})
    check("HERMES_CAPACITY_BYPASS=1 human-cleared exception allows",
          bypassed is None, f"result={bypassed!r}")
    os.environ.pop("HERMES_CAPACITY_BYPASS", None)

    set_paths(None, ledger)
    failed_open = hook("delegate_task", {})
    check("missing snapshot fails open", failed_open is None, f"result={failed_open!r}")

    ledger_text = ledger.read_text(encoding="utf-8") if ledger.exists() else ""
    check("gate ledger recorded blocked_reserve_line and fail_open",
          "blocked_reserve_line" in ledger_text and "fail_open" in ledger_text,
          f"ledger_lines={len(ledger_text.splitlines())}")

    # --- gate.py unit checks (pure logic, no snapshot timing) ----------------
    gate = load_module("fleet_capacity_gate_unit", CAP / "gate.py")

    def snap_with(pct: float | None, status: str = "ok") -> dict:
        return {"providers": {"openrouter": {"status": status, "utilisation_pct": pct}}}

    cases = [
        ("allow at 89 percent", snap_with(89.0), False, "allow"),
        ("refuse at exactly 90 percent", snap_with(90.0), False, "refuse"),
        ("refuse at 95 percent non-critical", snap_with(95.0), False, "refuse"),
        ("allow at 95 percent critical", snap_with(95.0), True, "allow"),
        ("refuse when quota unknown", snap_with(None), False, "refuse"),
        ("allow unmanaged no_public_quota_api route",
         snap_with(None, "no_public_quota_api"), False, "allow"),
    ]
    for label, snap, critical, expected in cases:
        result = gate.decide(snap, provider="openrouter", critical=critical, reserve_line=90.0,
                             critical_floor=95.0)
        check(f"gate: {label}", result.get("decision") == expected,
              f"decision={result.get('decision')} reasons={result.get('reasons')}")

    check("gate: pure and deterministic (same input twice)",
          gate.decide(snap_with(91.0)) == gate.decide(snap_with(91.0)))
    blocked_routes = gate.decide(snap_with(10.0), routes={"lanes": [
        {"name": "crafty", "state": "unavailable"}]})
    check("gate: unavailable route refuses",
          blocked_routes.get("decision") == "refuse",
          f"reasons={blocked_routes.get('reasons')}")

    # --- Desktop plugin static checks ----------------------------------------
    js = (PLUGIN_DIR / "desktop" / "plugin.js").read_text(encoding="utf-8")
    check("desktop registers /fleet-capacity route",
          "'/fleet-capacity'" in js or '"/fleet-capacity"' in js)
    check("desktop registers Fleet Capacity nav with pulse codicon",
          "Fleet Capacity" in js and "pulse" in js and "SIDEBAR_NAV_AREA" in js)
    check("desktop fetches ctx.rest('/summary') with no query string",
          "ctx.rest('/summary')" in js and "ctx.rest('/summary?" not in js)
    check("desktop has no em/en dashes", "\u2014" not in js and "\u2013" not in js)

    print()
    if infos:
        for line in infos:
            print(f"note: {line}")
        print()
    print(f"{'ALL PASS' if not failures else 'FAILURES: ' + ', '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())