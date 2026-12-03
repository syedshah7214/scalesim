<div align="center">

# 📈 ScaleSim

**Autoscaling looks fine — until the flash sale.**
ScaleSim replays a day of traffic through the real Kubernetes HPA v2 algorithm and finds the cheapest configuration
that keeps dropped or slow requests inside your SLO budget.

`HPA v2 algorithm` · `pod start-up delay` · `scale-down stabilisation` · `queueing latency model` · `grid search + Pareto front` · `HPA YAML` · `CLI + API + dashboard`

![Dashboard](docs/screenshots/dashboard.png)

</div>

## What is simulated (every 15 s)

- **HPA v2 controller**: `desired = ceil(ready × utilisation / target)`, no change within the ±10 % tolerance, utilisation averaged over **ready** pods only, scale-up limited by policies (max of 100 % or N pods per 15 s), scale-down by a **stabilisation window** (highest recommendation in the window wins), min/max replicas.
- **Pod start-up**: new pods serve traffic only after `startup_s` (scheduling + image pull + readiness).
- **Service**: each pod serves `capacity_rps` at 100 % CPU; latency follows `base / (1 − ρ)`; requests above capacity are dropped; requests slower than the SLO count as violations.
- **Cost**: pod-hours; compared with static peak sizing.

The **tuner** grid-searches target CPU, scale-up step, scale-down window and max replicas and returns the cheapest
configuration within the SLO budget (or the least-bad one), plus every result for a cost-vs-violations chart.

Findings: `MAX_REPLICAS_TOO_LOW`, `SLOW_STARTUP`, `FLAPPING`, `SLO_AT_RISK`, `NO_CONFIG_MEETS_BUDGET`.

## Example (synthetic 24 h trace with a 3-minute flash-sale ramp at 19:00)

| | Pod-hours/day | Requests dropped or > 300 ms |
|---|---:|---:|
| Current HPA (target 80 %, max 20, 60 s start-up) | 167.7 | **13.2 %** |
| Best HPA found (target 50 %, max 43) | 288.6 | 0.41 % |
| Static peak sizing (30 pods all day) | 720.0 | — |

No HPA setting reaches the 0.1 % budget while pods take 60 s to start — the spike is faster than the pods. With a
**15 s start-up**, a configuration inside the budget exists. That is the real lesson: fix start-up time or pre-scale
on a schedule before events.

## Quick start

```bash
cd backend
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn scalesim.api:app --port 8406                  # dashboard: http://localhost:8406
```

### CLI

```bash
python -m scalesim run --trace flash-sale --max 20 --target 80 --startup 60
python -m scalesim run --csv traffic.csv --capacity 120 --slo-ms 250 --manifest hpa.yaml
```

`traffic.csv` needs an `rps` column (optional ISO `timestamp`, resampled to 15 s). Exit codes: `0` current config within budget, `1` not, `2` invalid input.

### API

`POST /api/simulate` with `{trace | csv, hpa: {...}, service: {...}, budget_pct}`.

## Quality

pytest (scale-up with start-up delay, stabilisation, tolerance, bounds, trace parsing, tuning, the start-up lesson, CLI, API) — 97 % coverage. ruff, pip-audit, Dependabot.

## Honest limits

- A model, not a load test: CPU is assumed proportional to RPS and latency follows a simple queueing curve. Calibrate `capacity_rps` from a real load test.
- No cluster-autoscaler node delays are modelled; add them to `startup_s` if nodes must be added first.

## Author

**Masum Ali** — Cloud & DevOps · [github.com/syedshah7214](https://github.com/syedshah7214) · MIT License
