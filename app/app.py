"""Network Scenario Studio — FastAPI backend.

Reads the network/demand baseline from Unity Catalog, solves scenarios live with the same
HiGHS engine the Databricks jobs use (netopt_core.py), persists every run back to Delta,
and launches distributed sensitivity sweeps as Databricks Jobs.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
from databricks import sql
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import netopt_core as core
from registry import DECISIONS, Registry

log = logging.getLogger("studio")
logging.basicConfig(level=logging.INFO)

CAT = os.getenv("CATALOG", "main")
SCH = os.getenv("SCHEMA", "netopt")
FQ = f"{CAT}.{SCH}"
WH = os.getenv("DATABRICKS_WAREHOUSE_ID", "")
SWEEP_JOB_ID = os.getenv("SWEEP_JOB_ID", "")
PIPELINE_JOB_ID = os.getenv("PIPELINE_JOB_ID", "")
LLM = os.getenv("LLM_ENDPOINT", "databricks-claude-sonnet-5-5")
GENIE = os.getenv("GENIE_SPACE_ID", "")
REG_SCHEMA = os.getenv("REGISTRY_SCHEMA", "scenario_studio")
VOL = f"/Volumes/{CAT}/{SCH}/raw/app_runs"

cfg = Config()
w = WorkspaceClient()
HOST = cfg.host.rstrip("/")
STATIC = os.path.join(os.path.dirname(__file__), "static")


# ---------------------------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------------------------
def query(q: str) -> pd.DataFrame:
    with sql.connect(server_hostname=re.sub(r"^https?://", "", HOST), http_path=f"/sql/1.0/warehouses/{WH}",
                     credentials_provider=lambda: cfg.authenticate) as conn:
        with conn.cursor() as cur:
            cur.execute(q)
            return cur.fetchall_arrow().to_pandas()


def execute(q: str) -> None:
    with sql.connect(server_hostname=re.sub(r"^https?://", "", HOST), http_path=f"/sql/1.0/warehouses/{WH}",
                     credentials_provider=lambda: cfg.authenticate) as conn:
        with conn.cursor() as cur:
            cur.execute(q)


def records(df: pd.DataFrame) -> list[dict]:
    return json.loads(df.to_json(orient="records", date_format="iso"))


class Store:
    """In-memory copy of the baseline network — the solver's inputs."""

    def __init__(self):
        self.ready = False
        self.error = None
        self.loaded_at = None
        self.cells = self.nodes = self.lanes = self.markets = None
        self.cache: dict[str, dict] = {}

    def load(self):
        try:
            t0 = time.time()
            self.markets = query(f"SELECT * FROM {FQ}.markets")
            self.nodes = query(f"SELECT * FROM {FQ}.nodes")
            self.cells = query(f"SELECT cell_id, market_id, state, lat, lon, population, ecom_orders_day FROM {FQ}.demand_cells")
            self.lanes = query(f"SELECT cell_id, node_id, mode, distance_mi, zone, transit_days, delivery_days, ship_cost FROM {FQ}.lanes")
            self.loaded_at = dt.datetime.utcnow().isoformat()
            self.ready = True
            log.info("baseline loaded in %.1fs: %d cells, %d lanes", time.time() - t0, len(self.cells), len(self.lanes))
        except Exception as ex:  # surfaced in /api/health
            self.error = str(ex)
            log.exception("baseline load failed")


S = Store()
REG = Registry(w, cfg.client_id)
_sync = {"t": 0.0}


def sync_registry(force=False):
    """Register job-created scenarios (demo pipeline, sweeps) in Lakebase; throttled."""
    if not REG.ready or (not force and time.time() - _sync["t"] < 60):
        return
    _sync["t"] = time.time()
    try:
        n = REG.upsert_from_delta(delta_scenarios())
        if n:
            log.info("registered %d job scenarios in Lakebase", n)
    except Exception:
        log.exception("registry sync failed")


def startup():
    S.load()
    REG.init()
    sync_registry(force=True)


threading.Thread(target=startup, daemon=True).start()

app = FastAPI(title="Network Scenario Studio")


def need_ready():
    if not S.ready:
        raise HTTPException(503, S.error or "Network baseline is still loading")


def user_of(req: Request) -> str:
    return req.headers.get("x-forwarded-email") or req.headers.get("x-forwarded-user") or "planner"


# ---------------------------------------------------------------------------------------------
# Bootstrap & reference data
# ---------------------------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ready": S.ready, "error": S.error, "loaded_at": S.loaded_at,
            "registry": {"ready": REG.ready, "error": REG.error, "endpoint": os.getenv("LAKEBASE_ENDPOINT")}}


@app.get("/api/bootstrap")
def bootstrap(req: Request):
    need_ready()
    n = S.nodes
    fac = n[n.node_type != "STORE"][["node_id", "node_name", "node_type", "role", "status", "city", "state", "region",
                                     "lat", "lon", "ship_capacity_day"]]
    st = n[n.node_type == "STORE"]
    m = S.markets.sort_values("demand_rank")
    return {
        "user": user_of(req),
        "host": HOST, "catalog": CAT, "schema": SCH,
        "sweep_job_id": SWEEP_JOB_ID, "pipeline_job_id": PIPELINE_JOB_ID, "llm": LLM,
        "defaults": core.DEFAULTS,
        "markets": records(m[["market_id", "market_name", "market_type", "state", "region", "lat", "lon",
                              "ecom_orders_day", "demand_rank", "metro_rank", "population"]]),
        "facilities": records(fac),
        "stores": st[["node_id", "lat", "lon", "sfs_enabled", "ship_capacity_day", "market_id", "volume_class"]].values.tolist(),
        "cells": S.cells[["cell_id", "market_id", "ecom_orders_day"]].round(2).values.tolist(),
        "scenarios": scenario_list(),
        "stats": {"cells": int(len(S.cells)), "lanes": int(len(S.lanes)), "nodes": int(len(S.nodes)),
                  "stores": int(len(st)), "sfs_stores": int(st.sfs_enabled.sum()), "markets": int(len(S.markets)),
                  "orders_day": float(S.cells.ecom_orders_day.sum()),
                  "pixels": int(query(f"SELECT COUNT(*) n FROM {FQ}.demand_pixels").n.iloc[0])},
    }


def delta_scenarios() -> list[dict]:
    df = query(f"""SELECT s.scenario_id, s.scenario_name, s.description, s.scenario_group, s.sweep_id, s.params_json,
                          s.created_by, s.created_at, s.display_order, k.* EXCEPT (scenario_id)
                   FROM {FQ}.scenarios s JOIN {FQ}.scenario_kpis k USING (scenario_id)
                   ORDER BY s.display_order, s.created_at""")
    return records(df)


def reg_row(r: dict) -> dict:
    """Lakebase registry row → the flat shape the UI uses (KPIs inlined)."""
    out = {**(r.get("kpis") or {}), **{k: v for k, v in r.items() if k not in ("kpis", "params")}}
    out["params_json"] = json.dumps(r["params"])
    for k, v in list(out.items()):
        if isinstance(v, (dt.datetime, dt.date)):
            out[k] = v.isoformat()
        elif v.__class__.__name__ == "Decimal":
            out[k] = float(v)
    return out


def scenario_list() -> list[dict]:
    if REG.ready:  # Lakebase is the system of record for the scenario registry
        sync_registry()
        return [reg_row(r) for r in REG.list() if r["solve_status"] == "solved" and r["kpis"]]
    return delta_scenarios()


@app.get("/api/scenarios")
def scenarios():
    return scenario_list()


@app.get("/api/scenarios/{sid}")
def scenario(sid: str):
    if sid in S.cache:
        return S.cache[sid]
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", sid):
        raise HTTPException(400, "bad id")
    k = query(f"SELECT * FROM {FQ}.scenario_kpis WHERE scenario_id = '{sid}'")
    if k.empty:
        raise HTTPException(404, "scenario not found")
    meta = query(f"SELECT * FROM {FQ}.scenarios WHERE scenario_id = '{sid}'")
    out = {
        "meta": records(meta)[0], "kpis": records(k)[0],
        "params": json.loads(meta.params_json.iloc[0]),
        "markets": records(query(f"SELECT * EXCEPT (scenario_id) FROM {FQ}.scenario_market_results WHERE scenario_id = '{sid}'")),
        "facilities": records(query(f"""SELECT * EXCEPT (scenario_id) FROM {FQ}.scenario_node_results
                                        WHERE scenario_id = '{sid}' AND node_type <> 'STORE'""")),
        "stores": query(f"""SELECT node_id, orders, capacity, utilization FROM {FQ}.scenario_node_results
                            WHERE scenario_id = '{sid}' AND node_type = 'STORE' AND active""").round(3).values.tolist(),
        "flows": records(query(f"SELECT * EXCEPT (scenario_id) FROM {FQ}.scenario_flows WHERE scenario_id = '{sid}'")),
        "lane_flows": records(query(f"""SELECT node_id, market_id, source, orders FROM {FQ}.scenario_lane_flows
                                        WHERE scenario_id = '{sid}' AND source <> 'SFS' AND orders >= 5""")),
        "cells": query(f"""SELECT cell_id, primary_source, avg_days, cost_per_order, on_target_pct, two_day_pct,
                                  sfs_share, air_share, unmet, demand FROM {FQ}.scenario_cell_results
                           WHERE scenario_id = '{sid}'""").round(3).values.tolist(),
    }
    S.cache[sid] = out
    return out


# ---------------------------------------------------------------------------------------------
# Live scenario runs (in-app HiGHS solve → Delta)
# ---------------------------------------------------------------------------------------------
class RunReq(BaseModel):
    name: str
    description: str = ""
    params: dict


RUNS: dict[str, dict] = {}
SOLVE_LOCK = threading.Lock()


def pack(r: dict, sid: str, meta: dict) -> dict:
    """Shape an engine result like /api/scenarios/{sid}."""
    nodes = r["nodes"]
    fac = nodes[nodes.node_type != "STORE"]
    st = nodes[(nodes.node_type == "STORE") & nodes.active]
    return {
        "meta": meta, "kpis": {"scenario_id": sid, **r["kpis"]}, "params": r["params"],
        "markets": records(r["markets"]), "facilities": records(fac),
        "stores": st[["node_id", "orders", "capacity", "utilization"]].round(3).values.tolist(),
        "flows": records(r["flows"]),
        "lane_flows": records(r["lane_flows"][(r["lane_flows"].source != "SFS") & (r["lane_flows"].orders >= 5)]
                              [["node_id", "market_id", "source", "orders"]]),
        "cells": r["cells"][["cell_id", "primary_source", "avg_days", "cost_per_order", "on_target_pct", "two_day_pct",
                             "sfs_share", "air_share", "unmet", "demand"]].round(3).values.tolist(),
    }


def persist(sid: str, r: dict, meta: dict):
    """Write the run's result sets to the raw volume as parquet, then INSERT BY NAME into the Delta tables."""
    k = {kk: (v if kk in ("status", "solver") else float(np.nan if v is None else v)) for kk, v in r["kpis"].items()}
    for kk in ("n_cells", "n_arcs", "n_active_nodes", "stores_shipping", "nodes_at_capacity"):
        k[kk] = int(k[kk])
    frames = {
        "scenarios": pd.DataFrame([{**meta, "params_json": json.dumps(r["params"]), "baseline_id": "S00_BASELINE",
                                    "created_at": pd.Timestamp.utcnow().tz_localize(None), "status": "solved",
                                    "display_order": 500}]),
        "scenario_kpis": pd.DataFrame([{"scenario_id": sid, **k}]),
        "scenario_node_results": r["nodes"].assign(scenario_id=sid),
        "scenario_market_results": r["markets"].assign(scenario_id=sid),
        "scenario_flows": r["flows"].assign(scenario_id=sid),
        "scenario_lane_flows": r["lane_flows"].assign(scenario_id=sid),
        "scenario_cell_results": r["cells"].assign(scenario_id=sid),
    }
    frames["scenarios"]["sweep_id"] = frames["scenarios"]["sweep_id"].astype("string")

    def write(t, df):
        buf = io.BytesIO()
        df.attrs = {}
        df.to_parquet(buf, index=False, coerce_timestamps="us", allow_truncated_timestamps=True)
        buf.seek(0)
        path = f"{VOL}/{sid}/{t}.parquet"
        w.files.upload(path, buf, overwrite=True)
        execute(f"DELETE FROM {FQ}.{t} WHERE scenario_id = '{sid}'")
        execute(f"INSERT INTO {FQ}.{t} BY NAME SELECT * EXCEPT (_rescued_data) FROM read_files('{path}', format => 'parquet')")

    with ThreadPoolExecutor(max_workers=7) as ex:  # independent tables → write concurrently
        list(ex.map(lambda kv: write(*kv), frames.items()))


def reg_safe(fn, *a, **kw):
    if not REG.ready:
        return
    try:
        fn(*a, **kw)
    except Exception:
        log.exception("registry write failed")


def do_run(run_id: str, sid: str, req: RunReq, user: str):
    run = RUNS[run_id]
    try:
        with SOLVE_LOCK:
            run.update(stage="solving", t_solve=time.time())
            reg_safe(REG.stage, sid, run_id, "solving")
            r = core.solve_scenario(S.cells, S.nodes, S.lanes, S.markets, req.params)
        reg_safe(REG.set_kpis, sid, r["kpis"])
        reg_safe(REG.stage, sid, run_id, "persisting", solver=r["kpis"]["solver"],
                 solve_seconds=r["kpis"]["solve_seconds"], n_arcs=r["kpis"]["n_arcs"])
        meta = {"scenario_id": sid, "scenario_name": req.name, "description": req.description,
                "scenario_group": "User", "sweep_id": None, "created_by": user}
        S.cache[sid] = pack(r, sid, {**meta, "created_at": dt.datetime.utcnow().isoformat()})
        run.update(stage="persisting", kpis=r["kpis"])
        persist(sid, r, meta)
        reg_safe(REG.stage, sid, run_id, "done")
        run.update(stage="done", t_done=time.time())
    except Exception as ex:
        log.exception("run failed")
        reg_safe(REG.stage, sid, run_id, "error", error=str(ex)[:2000])
        run.update(stage="error", error=str(ex))


@app.post("/api/runs")
def start_run(req: RunReq, request: Request):
    need_ready()
    sid = "U_" + dt.datetime.utcnow().strftime("%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
    run_id = uuid.uuid4().hex[:12]
    RUNS[run_id] = {"run_id": run_id, "scenario_id": sid, "stage": "queued", "t0": time.time(),
                    "n_cells": int(len(S.cells)), "n_lanes": int(len(S.lanes)), "lakebase": REG.ready}
    reg_safe(REG.create, sid, req.name, req.description, "User", core.resolve_params(req.params), user_of(request), run_id)
    threading.Thread(target=do_run, args=(run_id, sid, req, user_of(request)), daemon=True).start()
    return RUNS[run_id]


@app.get("/api/runs/{run_id}")
def run_status(run_id: str):
    if run_id not in RUNS:
        raise HTTPException(404, "unknown run")
    r = dict(RUNS[run_id])
    r["elapsed"] = round(time.time() - r["t0"], 1)
    return r


@app.delete("/api/scenarios/{sid}")
def delete_scenario(sid: str, request: Request):
    """Archive (soft-delete) in the Lakebase registry; Delta results are kept for audit."""
    if not re.fullmatch(r"U_[A-Za-z0-9_]+", sid):
        raise HTTPException(400, "only user scenarios can be archived")
    if REG.ready:
        REG.update(sid, user_of(request), decision_status="archived")
    else:
        for t in ("scenarios", "scenario_kpis", "scenario_node_results", "scenario_market_results", "scenario_flows",
                  "scenario_lane_flows", "scenario_cell_results"):
            execute(f"DELETE FROM {FQ}.{t} WHERE scenario_id = '{sid}'")
    S.cache.pop(sid, None)
    return {"archived": sid}


# ---------------------------------------------------------------------------------------------
# Scenario registry (Lakebase Postgres)
# ---------------------------------------------------------------------------------------------
def need_registry():
    if not REG.ready:
        raise HTTPException(503, REG.error or "Lakebase registry not ready")


@app.get("/api/registry")
def registry_list(include_archived: bool = False):
    need_registry()
    sync_registry()
    return {"rows": [reg_row(r) for r in REG.list(include_archived)], "stats": jsonable(REG.stats()),
            "endpoint": os.getenv("LAKEBASE_ENDPOINT"), "schema": REG_SCHEMA, "decisions": DECISIONS}


@app.get("/api/registry/{sid}")
def registry_get(sid: str):
    need_registry()
    r = REG.get(sid)
    if not r:
        raise HTTPException(404, "scenario not in registry")
    return {"scenario": reg_row(r["scenario"]), "runs": jsonable(r["runs"]), "audit": jsonable(r["audit"])}


class RegUpdate(BaseModel):
    decision_status: str | None = None
    notes: str | None = None
    scenario_name: str | None = None


@app.patch("/api/registry/{sid}")
def registry_update(sid: str, body: RegUpdate, request: Request):
    need_registry()
    try:
        REG.update(sid, user_of(request), body.decision_status, body.notes, body.scenario_name)
    except KeyError:
        raise HTTPException(404, "scenario not in registry")
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return registry_get(sid)


def jsonable(x):
    return json.loads(json.dumps(x, default=lambda v: v.isoformat() if hasattr(v, "isoformat") else float(v)))


# ---------------------------------------------------------------------------------------------
# Sweeps (Databricks Job, Spark-parallel solves)
# ---------------------------------------------------------------------------------------------
class SweepReq(BaseModel):
    name: str
    base_params: dict
    x_param: str
    x_values: list[float]
    y_param: str = ""
    y_values: list[float] = []


@app.post("/api/sweeps")
def launch_sweep(req: SweepReq, request: Request):
    if not SWEEP_JOB_ID:
        raise HTTPException(400, "sweep job not configured")
    sweep_id = "SWU_" + dt.datetime.utcnow().strftime("%m%d_%H%M%S")
    run = w.jobs.run_now(job_id=int(SWEEP_JOB_ID), job_parameters={
        "sweep_id": sweep_id, "sweep_name": req.name, "base_params": json.dumps(req.base_params),
        "x_param": req.x_param, "x_values": ",".join(f"{v:g}" for v in req.x_values),
        "y_param": req.y_param, "y_values": ",".join(f"{v:g}" for v in req.y_values) if req.y_param else "",
        "requested_by": user_of(request)})
    def log_launch():
        with REG.conn() as c:
            c.execute(f"""INSERT INTO {REG_SCHEMA}.scenario_runs (run_id, scenario_id, run_type, job_run_id, requested_by, stage)
                         VALUES (%s,%s,'job',%s,%s,'launched')""", (f"sweep-{run.run_id}", sweep_id, run.run_id, user_of(request)))
            REG.audit(c, sweep_id, user_of(request), "sweep_launched",
                      {"job_run_id": run.run_id, "x": [req.x_param, req.x_values], "y": [req.y_param, req.y_values]})
    reg_safe(log_launch)
    return {"sweep_id": sweep_id, "run_id": run.run_id,
            "url": f"{HOST}/jobs/{SWEEP_JOB_ID}/runs/{run.run_id}"}


@app.get("/api/jobs/runs/{run_id}")
def job_run(run_id: int):
    r = w.jobs.get_run(run_id)
    st = r.state
    return {"run_id": run_id, "life_cycle_state": st.life_cycle_state.value if st.life_cycle_state else None,
            "result_state": st.result_state.value if st.result_state else None, "state_message": st.state_message,
            "start_time": r.start_time, "end_time": r.end_time, "url": r.run_page_url}


@app.get("/api/sweeps")
def sweeps():
    sync_registry(force=True)
    df = query(f"""SELECT s.sweep_id, MIN(s.scenario_name) AS example_name, COUNT(*) n, MAX(s.created_at) created_at,
                          MAX(s.created_by) created_by
                   FROM {FQ}.scenarios s WHERE s.sweep_id IS NOT NULL GROUP BY s.sweep_id ORDER BY created_at DESC""")
    return records(df)


@app.get("/api/sweeps/{sweep_id}")
def sweep(sweep_id: str):
    if not re.fullmatch(r"[A-Za-z0-9_]+", sweep_id):
        raise HTTPException(400, "bad id")
    df = query(f"""SELECT s.scenario_id, s.scenario_name, s.params_json, k.* EXCEPT (scenario_id)
                   FROM {FQ}.scenarios s JOIN {FQ}.scenario_kpis k USING (scenario_id)
                   WHERE s.sweep_id = '{sweep_id}' ORDER BY s.display_order""")
    return records(df)


# ---------------------------------------------------------------------------------------------
# Omnichannel demo scenario
# ---------------------------------------------------------------------------------------------
@app.get("/api/omni")
def omni():
    t = f"{FQ}.oos_recovery_events"
    agg = lambda by: records(query(f"""
        SELECT {by} AS k, COUNT(*) events, ROUND(SUM(revenue_at_risk)) at_risk,
               ROUND(SUM(expected_recovered_revenue)) recovered, ROUND(SUM(asis_recovered_revenue)) asis
        FROM {t} GROUP BY 1 ORDER BY at_risk DESC"""))
    tot = records(query(f"""SELECT COUNT(*) events, COUNT(DISTINCT store_id) stores, ROUND(SUM(revenue_at_risk)) at_risk,
                                   ROUND(SUM(expected_recovered_revenue)) recovered, ROUND(SUM(asis_recovered_revenue)) asis,
                                   ROUND(SUM(expected_recovered_margin)) margin, MIN(event_date) d0, MAX(event_date) d1
                            FROM {t}"""))[0]
    ev = records(query(f"""SELECT e.event_id, e.event_date, e.store_id, e.category, e.sku_id, e.intent, e.units,
                                  e.revenue_at_risk, e.recommended_option, e.promise_days, e.acceptance_prob,
                                  e.fulfillment_cost, e.expected_recovered_revenue, e.alt_store_id, e.alt_store_mi,
                                  e.sfs_store_id, e.sfs_store_mi, e.dc_id, e.dc_zone, m.market_name
                           FROM {t} e LEFT JOIN {FQ}.markets m USING (market_id)
                           ORDER BY e.event_date DESC, e.revenue_at_risk DESC LIMIT 300"""))
    return {"total": tot, "by_option": agg("recommended_option"), "by_category": agg("category"),
            "by_intent": agg("intent"), "by_region": agg("region"), "events": ev}


# ---------------------------------------------------------------------------------------------
# Pipeline / automation status
# ---------------------------------------------------------------------------------------------
@app.get("/api/pipeline")
def pipeline():
    tables = records(query(f"""
        SELECT table_name, comment, last_altered, created
        FROM {CAT}.information_schema.tables WHERE table_schema = '{SCH}' ORDER BY table_name"""))
    counts = query(" UNION ALL ".join(f"SELECT '{t['table_name']}' t, COUNT(*) n FROM {FQ}.{t['table_name']}" for t in tables))
    cn = dict(zip(counts.t, counts.n))
    for t in tables:
        t["rows"] = int(cn.get(t["table_name"], 0))
    jobs = []
    for jid in (PIPELINE_JOB_ID, SWEEP_JOB_ID):
        if not jid:
            continue
        try:
            j = w.jobs.get(int(jid))
            runs = []
            for r in w.jobs.list_runs(job_id=int(jid), limit=5):
                runs.append({"run_id": r.run_id, "start_time": r.start_time, "end_time": r.end_time,
                             "state": (r.state.result_state.value if r.state and r.state.result_state else
                                       r.state.life_cycle_state.value if r.state else None), "url": r.run_page_url})
            sch = j.settings.schedule
            jobs.append({"job_id": jid, "name": j.settings.name, "tasks": [t.task_key for t in j.settings.tasks or []],
                         "schedule": ({"cron": sch.quartz_cron_expression, "tz": sch.timezone_id,
                                       "paused": bool(sch.pause_status and sch.pause_status.value == "PAUSED")} if sch else None),
                         "url": f"{HOST}/jobs/{jid}", "runs": runs})
        except Exception as ex:
            jobs.append({"job_id": jid, "error": str(ex)})
    return {"tables": tables, "jobs": jobs, "catalog_url": f"{HOST}/explore/data/{CAT}/{SCH}"}


# ---------------------------------------------------------------------------------------------
# AI assistant: natural language → scenario parameters, and result narratives
# ---------------------------------------------------------------------------------------------
class AskReq(BaseModel):
    message: str
    current: dict = {}


def llm(messages: list[dict], max_tokens: int = 900) -> str:
    resp = w.api_client.do("POST", f"/serving-endpoints/{LLM}/invocations",
                           body={"messages": messages, "max_tokens": max_tokens})
    content = resp["choices"][0]["message"]["content"]
    if isinstance(content, list):  # reasoning models return typed content blocks
        content = "".join(b.get("text", "") for b in content if b.get("type") == "text")
    return content


PARAM_DOC = """Scenario parameters (JSON):
- tier1_markets (int 0-120): number of top metros (by e-com demand) on the fast promise
- tier1_target_days (1-3), tier2_target_days (2-5): delivery promise in days for tier 1 / everyone else
- ecom_multiplier (0.5-4): e-commerce demand vs today's baseline (1.5 = +50%)
- market_multipliers ({market_id: x}): extra demand multiplier for specific markets
- sfs_enabled (bool): ship-from-store on/off
- sfs_capacity_multiplier (0.25-3): store ship capacity vs today, all stores
- sfs_market_caps ({market_id: x}): store ship capacity multiplier for specific markets (0.5 = halve)
- sfs_max_share (0.2-1): max share of a cell's orders whose basket is fully in store
- dc_capacity_multiplier (0.5-2): DC capacity vs today
- nodes_on (list): candidate FCs to open: FC-LKL Lakeland FL, FC-KNT Kent WA, FC-AUR Aurora CO, FC-WOR Worcester MA
- nodes_off (list): DCs to close: DC-ROM Romeoville IL, DC-PHX Phoenix AZ, DC-CHB Chambersburg PA, DC-GWD Greenwood IN, DC-FRS Fresno CA, DC-DFW Dallas TX, DC-JAX Jacksonville FL
- air_enabled (bool), air_cost_multiplier (0.5-2)
- dc_pick_cost ($/order, default 1.85), store_pick_cost ($/order, default 4.20)
- late_penalty ($/order/day late, default 12), unmet_penalty ($/order, default 40)"""


@app.post("/api/assistant/scenario")
def assistant_scenario(req: AskReq):
    need_ready()
    mk = S.markets.sort_values("demand_rank").head(60)
    mlist = "; ".join(f"{r.market_id}={r.market_name}" for r in mk.itertuples())
    sys_p = f"""You configure supply-chain network scenarios for a national retailer's network planners.
{PARAM_DOC}
Market ids (top 60 by demand): {mlist}
Return ONLY a JSON object: {{"name": short scenario name (<=60 chars), "description": one sentence,
"params": full parameter object (start from the current params and change only what the user asks),
"explanation": 1-2 sentences on what you changed and why it matters}}."""
    out = llm([{"role": "system", "content": sys_p},
               {"role": "user", "content": f"Current params: {json.dumps(req.current)}\n\nRequest: {req.message}"}])
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        raise HTTPException(502, "assistant returned no JSON")
    res = json.loads(m.group(0))
    res["params"] = core.resolve_params(res.get("params"))
    return res


class ExplainReq(BaseModel):
    scenario_id: str
    compare_id: str = "S00_BASELINE"


@app.post("/api/assistant/explain")
def assistant_explain(req: ExplainReq):
    a, b = scenario(req.scenario_id), scenario(req.compare_id)
    keys = ["cost_per_order", "ops_cost_annual", "two_day_pct", "on_target_pct", "tier1_two_day_pct", "dc_ground_share",
            "air_share", "sfs_share", "dc_utilization", "sfs_utilization", "unmet_orders", "demand_orders"]
    ma = pd.DataFrame(a["markets"]).set_index("market_id")
    mb = pd.DataFrame(b["markets"]).set_index("market_id")
    d = (ma.cost_per_order - mb.cost_per_order.reindex(ma.index)).dropna().sort_values()
    movers = ma.loc[list(d.index[-5:][::-1]), ["market_name", "cost_per_order", "two_day_pct", "sfs_share", "air_share"]]
    fac = pd.DataFrame(a["facilities"])[["node_name", "utilization", "orders"]].dropna()
    prompt = f"""Scenario A: {a['meta'].get('scenario_name')} — params {json.dumps(a['params'])}
KPIs A: {json.dumps({k: a['kpis'].get(k) for k in keys})}
Scenario B (reference): {b['meta'].get('scenario_name')}
KPIs B: {json.dumps({k: b['kpis'].get(k) for k in keys})}
Markets where cost/order rose most (A): {movers.to_json(orient='records')}
DC/FC utilization (A): {fac.to_json(orient='records')}"""
    txt = llm([{"role": "system", "content": "You are a supply-chain network strategist briefing the SVP of "
               "supply chain. Explain how the network responded in A vs B: service, flow mix (DC ground / 2-day air / "
               "ship-from-store), capacity and cost. Use specific numbers. Format: a one-line headline in bold, then 3-4 "
               "short bullets, then one line 'Decision to make:'. Costs are $/day unless annual. Markdown, <=170 words."},
              {"role": "user", "content": prompt}], max_tokens=700)
    return {"markdown": txt}


# ---------------------------------------------------------------------------------------------
# Genie agent: "Ask the network" (Conversation API)
# ---------------------------------------------------------------------------------------------
class GenieAsk(BaseModel):
    question: str
    conversation_id: str | None = None


def genie_api(method, path, body=None):
    return w.api_client.do(method, f"/api/2.0/genie/spaces/{GENIE}{path}", body=body)


@app.get("/api/genie")
def genie_info():
    if not GENIE:
        raise HTTPException(400, "Genie space not configured")
    meta = json.load(open(os.path.join(os.path.dirname(__file__), "genie_meta.json")))  # written by genie/build_space.py
    return {"space_id": GENIE, "url": f"{HOST}/genie/rooms/{GENIE}", **meta}


@app.post("/api/genie/ask")
def genie_ask(req: GenieAsk):
    if req.conversation_id:
        m = genie_api("POST", f"/conversations/{req.conversation_id}/messages", {"content": req.question})
        return {"conversation_id": req.conversation_id, "message_id": m.get("message_id") or m.get("id")}
    m = genie_api("POST", "/start-conversation", {"content": req.question})
    return {"conversation_id": m["conversation_id"], "message_id": m["message_id"]}


@app.get("/api/genie/{cid}/{mid}")
def genie_poll(cid: str, mid: str):
    m = genie_api("GET", f"/conversations/{cid}/messages/{mid}")
    out = {"status": m.get("status"), "error": (m.get("error") or {}).get("error"), "text": None, "sql": None,
           "sql_description": None, "columns": [], "rows": [], "suggested": []}
    for a in m.get("attachments") or []:
        if a.get("text"):
            out["text"] = a["text"].get("content")
        if a.get("suggested_questions"):
            out["suggested"] = a["suggested_questions"].get("questions", [])
        if a.get("query"):
            out["sql"] = a["query"].get("query")
            out["sql_description"] = a["query"].get("description")
            if m.get("status") == "COMPLETED":
                try:
                    res = genie_api("GET", f"/conversations/{cid}/messages/{mid}/attachments/{a['attachment_id']}/query-result")
                    sr = res.get("statement_response", {})
                    out["columns"] = [c["name"] for c in sr.get("manifest", {}).get("schema", {}).get("columns", [])]
                    out["rows"] = (sr.get("result", {}).get("data_array") or [])[:200]
                except Exception as ex:
                    log.warning("genie result fetch failed: %s", ex)
    return out


# ---------------------------------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("DATABRICKS_APP_PORT", "8000")))
