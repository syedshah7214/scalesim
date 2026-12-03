"""Kubernetes Horizontal Pod Autoscaler simulator and tuner.

The controller logic follows the HPA v2 algorithm:
  desired = ceil(current × currentUtilisation / targetUtilisation)
  - no change while the ratio is within the tolerance (default 0.1),
  - utilisation is averaged over *ready* pods only,
  - scale-up is limited by policies (default: max(100 % of current, 4 pods) per 15 s),
  - scale-down uses a stabilisation window (default 300 s): the highest recommendation
    in the window wins, so replicas do not flap,
  - new pods only take traffic after a start-up delay (scheduling + image pull + readiness).

The service is modelled as a pool of pods each serving `capacity_rps` at 100 % CPU. Latency
follows an M/M/1-style curve base / (1 − ρ); requests above the pool's capacity, or slower
than the SLO, count as SLO violations. Cost is pod-hours.
"""

from __future__ import annotations

import csv
import io
import math
import random
from dataclasses import asdict, dataclass
from datetime import datetime

STEP_S = 15


class SimError(ValueError):
    pass


@dataclass
class HPA:
    min_replicas: int = 2
    max_replicas: int = 40
    target_cpu: float = 70.0
    tolerance: float = 0.10
    up_percent: float = 100.0
    up_pods: int = 4
    down_window_s: int = 300
    down_percent: float = 100.0

    def validate(self) -> None:
        if not 1 <= self.min_replicas <= self.max_replicas <= 1000:
            raise SimError("need 1 <= min_replicas <= max_replicas <= 1000")
        if not 10 <= self.target_cpu <= 100:
            raise SimError("target_cpu must be 10-100")
        if not 0 <= self.tolerance <= 0.5 or self.up_pods < 1 or self.up_percent <= 0 or self.down_percent <= 0:
            raise SimError("invalid tolerance or scaling policy")
        if not 0 <= self.down_window_s <= 3600:
            raise SimError("down_window_s must be 0-3600")


@dataclass
class Service:
    capacity_rps: float = 50.0  # per pod at 100 % CPU
    base_cpu: float = 5.0  # idle CPU % per pod
    startup_s: int = 60
    base_latency_ms: float = 40.0
    slo_ms: float = 300.0

    def validate(self) -> None:
        if self.capacity_rps <= 0 or not 0 <= self.base_cpu < 50 or not 0 <= self.startup_s <= 1800:
            raise SimError("invalid service model")
        if self.base_latency_ms <= 0 or self.slo_ms <= self.base_latency_ms:
            raise SimError("slo_ms must be above base_latency_ms")


def synthetic_trace(kind: str = "flash-sale", hours: int = 24, seed: int = 3) -> list[float]:
    """Requests/second every 15 s. Kinds: diurnal, flash-sale, steady."""
    if kind not in ("diurnal", "flash-sale", "steady"):
        raise SimError(f"unknown trace '{kind}'")
    r = random.Random(seed)
    out = []
    for i in range(hours * 3600 // STEP_S):
        h = i * STEP_S / 3600
        base = 300 if kind == "steady" else 120 + 380 * max(0.0, math.sin((h - 6) / 24 * 2 * math.pi)) ** 1.5
        if kind == "flash-sale" and 19 <= h < 19.75:
            ramp = min(1.0, (h - 19) * 60 / 3)  # 3-minute ramp
            base += 900 * ramp
        out.append(max(1.0, base * (1 + r.gauss(0, 0.06))))
    return out


def parse_trace(text: str) -> list[float]:
    """CSV with a 'rps' column (optionally 'timestamp'); resampled to 15 s steps if timestamps are given."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "rps" not in reader.fieldnames:
        raise SimError("CSV needs an 'rps' column (and optionally 'timestamp')")
    rows = []
    for n, row in enumerate(reader, start=2):
        try:
            v = float(row["rps"])
        except (TypeError, ValueError) as exc:
            raise SimError(f"line {n}: rps must be a number") from exc
        if not math.isfinite(v) or v < 0:
            raise SimError(f"line {n}: rps must be >= 0")
        ts = None
        if row.get("timestamp"):
            try:
                ts = datetime.fromisoformat(row["timestamp"].strip().replace("Z", "+00:00")).timestamp()
            except ValueError as exc:
                raise SimError(f"line {n}: invalid timestamp") from exc
        rows.append((ts, v))
    if len(rows) < 8:
        raise SimError("need at least 8 rows")
    if all(t is not None for t, _ in rows):
        rows.sort()
        t0, t1 = rows[0][0], rows[-1][0]
        steps = int((t1 - t0) // STEP_S) + 1
        if steps > 7 * 24 * 240:
            raise SimError("trace longer than 7 days")
        out, j = [], 0
        for k in range(steps):
            t = t0 + k * STEP_S
            while j + 1 < len(rows) and rows[j + 1][0] <= t:
                j += 1
            out.append(rows[j][1])
        return out
    if len(rows) > 7 * 24 * 240:
        raise SimError("trace longer than 7 days")
    return [v for _, v in rows]


def simulate(rps: list[float], hpa: HPA, svc: Service, keep_series: bool = True) -> dict:
    hpa.validate()
    svc.validate()
    start_pods = max(
        hpa.min_replicas, min(hpa.max_replicas, math.ceil(rps[0] / (svc.capacity_rps * hpa.target_cpu / 100)))
    )
    ready_at: list[int] = [0] * start_pods  # step index at which each pod becomes ready
    window = max(1, hpa.down_window_s // STEP_S)
    recs: list[int] = []
    total = violated = dropped = 0.0
    pod_steps = 0
    lat_hist = []
    series = {"rps": [], "replicas": [], "ready": [], "cpu": [], "latency_ms": [], "capacity": []}
    scale_events = 0
    for i, load in enumerate(rps):
        ready = sum(1 for t in ready_at if t <= i)
        ready = max(ready, 1) if ready_at else 0
        cap = ready * svc.capacity_rps
        rho = min(load / cap, 0.999) if cap else 0.999
        cpu = min(100.0, svc.base_cpu + rho * (100 - svc.base_cpu))
        served = min(load, cap * 0.98)
        lat = min(svc.base_latency_ms / max(1 - rho, 1e-3), 30_000.0)
        over = max(0.0, load - served)
        slow = served if lat > svc.slo_ms else 0.0
        reqs = load * STEP_S
        total += reqs
        dropped += over * STEP_S
        violated += (over + slow) * STEP_S
        pod_steps += len(ready_at)
        lat_hist.append(lat)
        # HPA decision (every sync period = every step)
        cur = len(ready_at)
        ratio = cpu / hpa.target_cpu
        desired = cur if abs(ratio - 1) <= hpa.tolerance else math.ceil(ready * ratio) if ready else cur
        desired = max(hpa.min_replicas, min(hpa.max_replicas, desired))
        recs.append(desired)
        if desired > cur:
            limit = max(math.ceil(cur * (1 + hpa.up_percent / 100)), cur + hpa.up_pods)
            new = min(desired, limit)
        else:
            stab = max(recs[-window:])
            limit = math.floor(cur * (1 - hpa.down_percent / 100))
            new = max(stab, limit, hpa.min_replicas) if stab < cur else cur
        new = max(hpa.min_replicas, min(hpa.max_replicas, new))
        if new > cur:
            ready_at += [i + 1 + math.ceil(svc.startup_s / STEP_S)] * (new - cur)
            scale_events += 1
        elif new < cur:
            ready_at.sort()
            ready_at = ready_at[:new]  # newest (not yet ready) pods are removed first
            scale_events += 1
        if keep_series:
            series["rps"].append(round(load, 1))
            series["replicas"].append(cur)
            series["ready"].append(ready)
            series["cpu"].append(round(cpu, 1))
            series["latency_ms"].append(round(lat, 1))
            series["capacity"].append(round(cap, 1))
    lat_sorted = sorted(lat_hist)
    pod_hours = pod_steps * STEP_S / 3600
    return {
        "config": asdict(hpa),
        "pod_hours": round(pod_hours, 1),
        "violation_pct": round(100 * violated / total, 3) if total else 0.0,
        "dropped_pct": round(100 * dropped / total, 3) if total else 0.0,
        "p95_latency_ms": round(lat_sorted[int(0.95 * (len(lat_sorted) - 1))], 1),
        "max_replicas_used": max(series["replicas"]) if keep_series and series["replicas"] else None,
        "scale_events": scale_events,
        "series": series if keep_series else None,
    }


def static_peak(rps: list[float], svc: Service, target_cpu: float = 70.0) -> dict:
    pods = math.ceil(max(rps) / (svc.capacity_rps * target_cpu / 100))
    hours = len(rps) * STEP_S / 3600
    return {"pods": pods, "pod_hours": round(pods * hours, 1)}


def tune(rps: list[float], svc: Service, base: HPA, slo_budget_pct: float = 0.1) -> dict:
    """Grid search over target CPU, scale-up step and scale-down window; cheapest config inside the SLO budget."""
    results = []
    needed = min(1000, math.ceil(max(rps) / (svc.capacity_rps * 0.55)))
    max_options = sorted({base.max_replicas, max(base.max_replicas, needed)})
    for target in (50, 60, 65, 70, 75, 80, 85):
        for up_pods in (4, 20):
            for down in (60, 300, 600):
                for min_r in (base.min_replicas,):
                    for max_r in max_options:
                        h = HPA(
                            min_replicas=min_r,
                            max_replicas=max_r,
                            target_cpu=target,
                            tolerance=base.tolerance,
                            up_percent=base.up_percent,
                            up_pods=up_pods,
                            down_window_s=down,
                            down_percent=base.down_percent,
                        )
                        results.append(simulate(rps, h, svc, keep_series=False))
    ok = [r for r in results if r["violation_pct"] <= slo_budget_pct]
    best = (
        min(ok, key=lambda r: (r["pod_hours"], r["violation_pct"]))
        if ok
        else min(results, key=lambda r: (r["violation_pct"], r["pod_hours"]))
    )
    # Pareto front for the chart: cost vs violations
    front = []
    for r in sorted(results, key=lambda r: (r["pod_hours"], r["violation_pct"])):
        if not front or r["violation_pct"] < front[-1]["violation_pct"]:
            front.append({"pod_hours": r["pod_hours"], "violation_pct": r["violation_pct"], "config": r["config"]})
    return {
        "evaluated": len(results),
        "within_budget": len(ok),
        "best": best["config"],
        "pareto": front,
        "cloud": [{"pod_hours": r["pod_hours"], "violation_pct": r["violation_pct"]} for r in results],
    }


def compare(rps: list[float], current: HPA, svc: Service, slo_budget_pct: float = 0.1) -> dict:
    if not rps:
        raise SimError("trace is empty")
    if len(rps) > 7 * 24 * 240:
        raise SimError("trace longer than 7 days")
    now = simulate(rps, current, svc)
    t = tune(rps, svc, current, slo_budget_pct)
    rec = simulate(rps, HPA(**t["best"]), svc)
    peak = static_peak(rps, svc, current.target_cpu)
    findings = []
    ser = now["series"]
    at_max = sum(
        1
        for n, c in zip(ser["replicas"], ser["cpu"], strict=True)
        if n >= current.max_replicas and c > current.target_cpu * 1.1
    )
    if at_max:
        findings.append(
            {
                "kind": "MAX_REPLICAS_TOO_LOW",
                "detail": f"pinned at maxReplicas={current.max_replicas} while overloaded for {at_max * STEP_S // 60} min",
            }
        )
    if svc.startup_s >= 60:
        findings.append(
            {
                "kind": "SLOW_STARTUP",
                "detail": f"pods need {svc.startup_s} s before they take traffic — spikes faster than that hit the existing pods; pre-pull images, trim init, or scale on a leading metric (queue length, RPS)",
            }
        )
    if now["scale_events"] > len(rps) / 40:
        findings.append(
            {
                "kind": "FLAPPING",
                "detail": f"{now['scale_events']} scale changes in {len(rps) * STEP_S / 3600:.0f} h — lengthen the scale-down stabilisation window",
            }
        )
    if not t["within_budget"]:
        findings.append(
            {
                "kind": "NO_CONFIG_MEETS_BUDGET",
                "detail": f"no HPA setting keeps violations under {slo_budget_pct}% — the spike is faster than pods start; use scheduled pre-scaling (e.g. KEDA cron) or faster start-up",
            }
        )
    if now["violation_pct"] > slo_budget_pct:
        findings.append(
            {
                "kind": "SLO_AT_RISK",
                "detail": f"{now['violation_pct']}% of requests are dropped or slower than {svc.slo_ms:.0f} ms (budget {slo_budget_pct}%)",
            }
        )
    return {
        "findings": findings,
        "steps": len(rps),
        "step_s": STEP_S,
        "service": asdict(svc),
        "slo_budget_pct": slo_budget_pct,
        "current": now,
        "recommended": rec,
        "static_peak": peak,
        "tuning": t,
        "manifest": manifest(HPA(**t["best"])),
    }


def manifest(h: HPA, name: str = "web") -> str:
    return f"""apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: {name}
spec:
  scaleTargetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: {name}
  minReplicas: {h.min_replicas}
  maxReplicas: {h.max_replicas}
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: {int(h.target_cpu)}
  behavior:
    scaleUp:
      stabilizationWindowSeconds: 0
      selectPolicy: Max
      policies:
        - type: Percent
          value: {int(h.up_percent)}
          periodSeconds: 15
        - type: Pods
          value: {h.up_pods}
          periodSeconds: 15
    scaleDown:
      stabilizationWindowSeconds: {h.down_window_s}
      policies:
        - type: Percent
          value: {int(h.down_percent)}
          periodSeconds: 15
"""
