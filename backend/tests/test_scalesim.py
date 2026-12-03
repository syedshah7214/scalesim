import math

import pytest
import yaml
from fastapi.testclient import TestClient

from scalesim.api import app
from scalesim.cli import main
from scalesim.sim import HPA, Service, SimError, compare, parse_trace, simulate, static_peak, synthetic_trace


def test_hpa_scales_up_with_startup_delay_and_down_after_window():
    rps = [100.0] * 40 + [400.0] * 80 + [100.0] * 120
    svc = Service(capacity_rps=50, startup_s=60, base_cpu=0)
    r = simulate(rps, HPA(min_replicas=2, max_replicas=50, target_cpu=50, down_window_s=300), svc)
    reps = r["series"]["replicas"]
    ready = r["series"]["ready"]
    assert reps[39] == 4  # 100 rps / (50 × 50 %) = 4
    assert max(reps) >= 16
    jump = next(i for i, v in enumerate(reps) if v > 4)
    assert ready[jump + 1] < reps[jump + 1]  # new pods are not ready yet
    end_high = 40 + 80
    assert reps[end_high + 5] == max(reps[end_high - 5 : end_high + 5])  # stabilisation keeps replicas up
    assert reps[-1] == 4


def test_tolerance_prevents_tiny_changes():
    r = simulate([105.0] * 50, HPA(min_replicas=4, max_replicas=10, target_cpu=50, tolerance=0.1), Service(base_cpu=0))
    assert r["scale_events"] == 0


def test_bounds_and_validation():
    r = simulate([5000.0] * 30, HPA(min_replicas=1, max_replicas=3), Service())
    assert max(r["series"]["replicas"]) == 3 and r["dropped_pct"] > 50
    for bad in (HPA(min_replicas=5, max_replicas=2), HPA(target_cpu=5), HPA(down_window_s=99999)):
        with pytest.raises(SimError):
            simulate([1.0] * 10, bad, Service())
    with pytest.raises(SimError):
        simulate([1.0] * 10, HPA(), Service(slo_ms=10))


def test_synthetic_traces():
    fs = synthetic_trace("flash-sale")
    assert len(fs) == 24 * 240 and max(fs) > 1000
    assert max(synthetic_trace("steady")) < 450
    with pytest.raises(SimError):
        synthetic_trace("nope")


def test_parse_trace():
    plain = "rps\n" + "\n".join(str(10 + i) for i in range(20))
    assert parse_trace(plain)[:2] == [10.0, 11.0]
    timed = "timestamp,rps\n" + "\n".join(f"2026-12-01T00:{m:02d}:00Z,{m}" for m in range(10))
    out = parse_trace(timed)
    assert len(out) == 9 * 4 + 1 and out[4] == 1.0
    for bad in ("x\n1\n", "rps\n1\n", "rps\n" + "a\n" * 10, "rps\n" + "-1\n" * 10, "timestamp,rps\n" + "bad,1\n" * 10):
        with pytest.raises(SimError):
            parse_trace(bad)


def test_compare_flash_sale_findings_and_tuning():
    r = compare(synthetic_trace("flash-sale"), HPA(max_replicas=20, target_cpu=80, down_window_s=60), Service())
    kinds = {f["kind"] for f in r["findings"]}
    assert {"MAX_REPLICAS_TOO_LOW", "SLOW_STARTUP", "SLO_AT_RISK", "NO_CONFIG_MEETS_BUDGET"} <= kinds
    assert r["recommended"]["violation_pct"] < r["current"]["violation_pct"] / 10
    assert r["recommended"]["pod_hours"] < r["static_peak"]["pod_hours"]
    hpa = yaml.safe_load(r["manifest"])
    assert (
        hpa["kind"] == "HorizontalPodAutoscaler" and hpa["spec"]["maxReplicas"] == r["tuning"]["best"]["max_replicas"]
    )


def test_faster_startup_makes_the_budget_reachable():
    r = compare(
        synthetic_trace("flash-sale"), HPA(max_replicas=20, target_cpu=80, down_window_s=60), Service(startup_s=15)
    )
    assert r["tuning"]["within_budget"] > 0 and r["recommended"]["violation_pct"] <= 0.1


def test_static_peak():
    s = static_peak([100.0, 350.0], Service(capacity_rps=50), 70)
    assert s["pods"] == math.ceil(350 / 35)


def test_cli(tmp_path, capsys):
    assert main(["run", "--trace", "flash-sale", "--manifest", str(tmp_path / "hpa.yaml")]) == 1
    assert "recommended" in capsys.readouterr().out and (tmp_path / "hpa.yaml").exists()
    assert main(["run", "--trace", "steady", "--max", "30", "--target", "60", "--budget", "2", "--format", "json"]) == 0
    bad = tmp_path / "t.csv"
    bad.write_text("nope\n")
    assert main(["run", "--csv", str(bad)]) == 2


def test_api():
    c = TestClient(app)
    assert c.get("/health").json()["status"] == "ok"
    r = c.post("/api/simulate", json={"trace": "diurnal"})
    assert r.status_code == 200 and len(r.json()["current"]["series"]["rps"]) == 24 * 60
    csv = "rps\n" + "\n".join(str(100 + (i % 50) * 5) for i in range(400))
    up = c.post("/api/simulate", json={"csv": csv, "hpa": {"max_replicas": 30}})
    assert up.status_code == 200 and up.json()["source"] == "upload"
    assert c.post("/api/simulate", json={"csv": "x\n"}).status_code == 422
    assert c.post("/api/simulate", json={"trace": "bogus"}).status_code == 422
    assert c.post("/api/simulate", json={"service": {"slo_ms": 10}}).status_code == 422
    assert "ScaleSim" in c.get("/").text
