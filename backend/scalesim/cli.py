"""ScaleSim command line.

    python -m scalesim run --trace flash-sale --max 20 --target 80
    python -m scalesim run --csv traffic.csv --startup 30 --manifest hpa.yaml

Exit codes: 0 = current config meets the SLO budget, 1 = it does not, 2 = invalid input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .sim import HPA, Service, SimError, compare, parse_trace, synthetic_trace


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="scalesim", description="Simulate and tune a Kubernetes HPA against a traffic trace"
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    src = r.add_mutually_exclusive_group()
    src.add_argument("--trace", choices=["flash-sale", "diurnal", "steady"], default="flash-sale")
    src.add_argument("--csv", help="CSV with an 'rps' column (optional 'timestamp')")
    r.add_argument("--min", type=int, default=2)
    r.add_argument("--max", type=int, default=20)
    r.add_argument("--target", type=float, default=80)
    r.add_argument("--down-window", type=int, default=60)
    r.add_argument("--capacity", type=float, default=50, help="RPS one pod handles at 100%% CPU")
    r.add_argument("--startup", type=int, default=60, help="seconds until a new pod takes traffic")
    r.add_argument("--slo-ms", type=float, default=300)
    r.add_argument("--budget", type=float, default=0.1, help="allowed %% of requests dropped or slower than the SLO")
    r.add_argument("--format", choices=["text", "json"], default="text")
    r.add_argument("--manifest", help="write the recommended HPA YAML here")
    args = p.parse_args(argv)
    try:
        rps = parse_trace(Path(args.csv).read_text(encoding="utf-8")) if args.csv else synthetic_trace(args.trace)
        cur = HPA(min_replicas=args.min, max_replicas=args.max, target_cpu=args.target, down_window_s=args.down_window)
        svc = Service(capacity_rps=args.capacity, startup_s=args.startup, slo_ms=args.slo_ms)
        res = compare(rps, cur, svc, args.budget)
    except (OSError, SimError) as exc:
        print(f"scalesim: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        out = {k: v for k, v in res.items() if k not in ("current", "recommended")}
        out["current"] = {k: v for k, v in res["current"].items() if k != "series"}
        out["recommended"] = {k: v for k, v in res["recommended"].items() if k != "series"}
        print(json.dumps(out, indent=2))
    else:
        c, b, s = res["current"], res["recommended"], res["static_peak"]
        print(f"ScaleSim: {len(rps) * 15 / 3600:.0f} h of traffic, peak {max(rps):.0f} rps")
        print(
            f"  current      {c['pod_hours']:>7} pod-h  {c['violation_pct']:>7}% SLO violations  p95 {c['p95_latency_ms']} ms"
        )
        print(
            f"  recommended  {b['pod_hours']:>7} pod-h  {b['violation_pct']:>7}% SLO violations  p95 {b['p95_latency_ms']} ms   "
            f"target {b['config']['target_cpu']:.0f}% · max {b['config']['max_replicas']} · down {b['config']['down_window_s']}s"
        )
        print(f"  static peak  {s['pod_hours']:>7} pod-h  ({s['pods']} pods all day)")
        for f in res["findings"]:
            print(f"  ! {f['kind']}: {f['detail']}")
    if args.manifest:
        Path(args.manifest).write_text(res["manifest"], encoding="utf-8")
    return 0 if res["current"]["violation_pct"] <= args.budget else 1
