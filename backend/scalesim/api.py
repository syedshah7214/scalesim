"""ScaleSim HTTP API + dashboard.  Run: uvicorn scalesim.api:app --port 8406"""

from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .sim import HPA, Service, SimError, compare, parse_trace, synthetic_trace

HERE = Path(__file__).resolve().parent
MAX_BODY = 5_000_000

app = FastAPI(title="ScaleSim", version=__version__, description="Kubernetes HPA simulator and tuner.")


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return JSONResponse({"detail": "request is too large (max 5 MB)"}, status_code=413)
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path == "/":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
        )
    return response


class HPAIn(BaseModel):
    min_replicas: int = Field(default=2, ge=1, le=1000)
    max_replicas: int = Field(default=20, ge=1, le=1000)
    target_cpu: float = Field(default=80, ge=10, le=100)
    down_window_s: int = Field(default=60, ge=0, le=3600)
    up_pods: int = Field(default=4, ge=1, le=100)


class ServiceIn(BaseModel):
    capacity_rps: float = Field(default=50, gt=0, le=100_000)
    startup_s: int = Field(default=60, ge=0, le=1800)
    slo_ms: float = Field(default=300, gt=40, le=60_000)


class SimRequest(BaseModel):
    trace: Literal["flash-sale", "diurnal", "steady"] = "flash-sale"
    csv: str | None = Field(default=None, max_length=MAX_BODY)
    hpa: HPAIn = Field(default_factory=HPAIn)
    service: ServiceIn = Field(default_factory=ServiceIn)
    budget_pct: float = Field(default=0.1, ge=0, le=50)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.post("/api/simulate")
def simulate_endpoint(body: SimRequest) -> dict:
    try:
        rps = parse_trace(body.csv) if body.csv else synthetic_trace(body.trace)
        res = compare(rps, HPA(**body.hpa.model_dump()), Service(**body.service.model_dump()), body.budget_pct)
    except SimError as exc:
        raise HTTPException(422, str(exc)) from exc
    # thin the series for the browser (every 4th point = 1 minute)
    for k in ("current", "recommended"):
        res[k]["series"] = {name: vals[::4] for name, vals in res[k]["series"].items()}
    res["source"] = "upload" if body.csv else f"synthetic '{body.trace}' trace"
    return res


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")
