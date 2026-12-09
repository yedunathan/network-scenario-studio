"""Scenario registry on Lakebase Postgres — the system of record for every scenario, keyed by scenario_id.

Delta (Unity Catalog) keeps the heavy result sets (cell/node/market/flow tables) for analytics and Genie;
Lakebase holds the operational record planners interact with: parameters, solve status, KPIs, decision
status, notes, run history and an audit trail. Lakehouse Sync streams these tables back into Unity Catalog.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

log = logging.getLogger("registry")

ENDPOINT = os.getenv("LAKEBASE_ENDPOINT", "projects/netopt/branches/production/endpoints/primary")
PGHOST = os.getenv("PGHOST", "")
PGDATABASE = os.getenv("PGDATABASE", "databricks_postgres")
SCHEMA = os.getenv("REGISTRY_SCHEMA", "scenario_studio")
DECISIONS = ("draft", "shortlisted", "proposed", "approved", "rejected", "archived")

DDL = f"""
CREATE SCHEMA IF NOT EXISTS {SCHEMA};
CREATE TABLE IF NOT EXISTS {SCHEMA}.scenario_registry (
  scenario_id      text PRIMARY KEY,
  scenario_name    text NOT NULL,
  description      text,
  scenario_group   text NOT NULL,                 -- Demo | User | Sweep
  sweep_id         text,
  params           jsonb NOT NULL,
  solve_status     text NOT NULL,                 -- queued | solving | solved | failed
  decision_status  text NOT NULL DEFAULT 'draft', -- draft | shortlisted | proposed | approved | rejected | archived
  kpis             jsonb,
  cost_per_order   numeric, ops_cost_annual numeric, two_day_pct numeric, on_target_pct numeric,
  sfs_share        numeric, air_share numeric, dc_utilization numeric, unmet_orders numeric,
  solver           text, solve_seconds numeric,
  delta_results    boolean NOT NULL DEFAULT false, -- result sets landed in Unity Catalog
  notes            text,
  display_order    integer NOT NULL DEFAULT 500,
  created_by       text, created_at timestamptz NOT NULL DEFAULT now(),
  updated_by       text, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS {SCHEMA}.scenario_runs (
  run_id        text PRIMARY KEY,
  scenario_id   text NOT NULL,
  run_type      text NOT NULL,                    -- in-app | job | backfill
  job_run_id    bigint,
  requested_by  text,
  stage         text NOT NULL,
  solver        text, solve_seconds numeric, n_arcs integer,
  error         text,
  started_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz
);
CREATE TABLE IF NOT EXISTS {SCHEMA}.scenario_audit (
  event_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  scenario_id  text NOT NULL,
  at           timestamptz NOT NULL DEFAULT now(),
  actor        text,
  action       text NOT NULL,
  detail       jsonb
);
CREATE INDEX IF NOT EXISTS scenario_runs_sid ON {SCHEMA}.scenario_runs (scenario_id);
CREATE INDEX IF NOT EXISTS scenario_audit_sid ON {SCHEMA}.scenario_audit (scenario_id, at DESC);
ALTER TABLE {SCHEMA}.scenario_registry REPLICA IDENTITY FULL;
ALTER TABLE {SCHEMA}.scenario_runs REPLICA IDENTITY FULL;
ALTER TABLE {SCHEMA}.scenario_audit REPLICA IDENTITY FULL;
"""

KPI_COLS = ("cost_per_order", "ops_cost_annual", "two_day_pct", "on_target_pct", "sfs_share", "air_share",
            "dc_utilization", "unmet_orders")


class Registry:
    def __init__(self, w, user: str):
        self.w, self.user = w, user
        self._tok, self._exp = None, 0.0
        self._lock = threading.Lock()
        self.ready = False
        self.error = None

    # -- connection ---------------------------------------------------------------------------
    def _token(self) -> str:
        with self._lock:
            if not self._tok or time.time() > self._exp:
                self._tok = self.w.postgres.generate_database_credential(endpoint=ENDPOINT).token
                self._exp = time.time() + 45 * 60  # tokens live 1h
            return self._tok

    def conn(self):
        for attempt in range(3):  # scale-to-zero wake-up / token refresh
            try:
                return psycopg.connect(host=PGHOST, dbname=PGDATABASE, user=self.user, password=self._token(),
                                       sslmode="require", row_factory=dict_row, connect_timeout=15, autocommit=True)
            except psycopg.OperationalError:
                if attempt == 2:
                    raise
                self._tok = None
                time.sleep(1.5 * (attempt + 1))

    def init(self):
        try:
            with self.conn() as c:
                c.execute(DDL)
            self.ready = True
            log.info("Lakebase registry ready (%s / %s)", ENDPOINT, SCHEMA)
        except Exception as ex:
            self.error = str(ex)
            log.exception("Lakebase registry init failed")

    # -- writes ---------------------------------------------------------------------------
    def audit(self, c, sid, actor, action, detail=None):
        c.execute(f"INSERT INTO {SCHEMA}.scenario_audit (scenario_id, actor, action, detail) VALUES (%s,%s,%s,%s)",
                  (sid, actor, action, Jsonb(detail or {})))

    def create(self, sid, name, description, group, params, actor, run_id, run_type="in-app", sweep_id=None):
        with self.conn() as c:
            c.execute(f"""INSERT INTO {SCHEMA}.scenario_registry
                          (scenario_id, scenario_name, description, scenario_group, sweep_id, params, solve_status,
                           created_by, updated_by)
                          VALUES (%s,%s,%s,%s,%s,%s,'queued',%s,%s)""",
                      (sid, name, description, group, sweep_id, Jsonb(params), actor, actor))
            c.execute(f"""INSERT INTO {SCHEMA}.scenario_runs (run_id, scenario_id, run_type, requested_by, stage)
                          VALUES (%s,%s,%s,%s,'queued')""", (run_id, sid, run_type, actor))
            self.audit(c, sid, actor, "created", {"run_id": run_id, "params": params})

    def stage(self, sid, run_id, stage, **kw):
        with self.conn() as c:
            c.execute(f"UPDATE {SCHEMA}.scenario_runs SET stage=%s, solver=COALESCE(%s::text, solver), "
                      f"solve_seconds=COALESCE(%s::numeric, solve_seconds), n_arcs=COALESCE(%s::int, n_arcs), error=%s::text, "
                      f"finished_at=CASE WHEN %s::text IN ('done','error') THEN now() END WHERE run_id=%s",
                      (stage, kw.get("solver"), kw.get("solve_seconds"), kw.get("n_arcs"), kw.get("error"), stage, run_id))
            status = {"solving": "solving", "persisting": "solved", "done": "solved", "error": "failed"}.get(stage)
            if status:
                c.execute(f"UPDATE {SCHEMA}.scenario_registry SET solve_status=%s, updated_at=now(), "
                          f"delta_results = delta_results OR %s::boolean WHERE scenario_id=%s", (status, stage == "done", sid))

    def set_kpis(self, sid, kpis: dict):
        vals = [kpis.get(k) for k in KPI_COLS]
        with self.conn() as c:
            c.execute(f"""UPDATE {SCHEMA}.scenario_registry SET kpis=%s, {", ".join(f"{k}=%s" for k in KPI_COLS)},
                          solver=%s, solve_seconds=%s, updated_at=now() WHERE scenario_id=%s""",
                      (Jsonb(kpis), *vals, kpis.get("solver"), kpis.get("solve_seconds"), sid))
            self.audit(c, sid, "engine", "solved", {k: kpis.get(k) for k in ("status", "solver", "solve_seconds", "cost_per_order", "two_day_pct")})

    def update(self, sid, actor, decision_status=None, notes=None, scenario_name=None):
        if decision_status and decision_status not in DECISIONS:
            raise ValueError(f"decision_status must be one of {DECISIONS}")
        with self.conn() as c:
            before = c.execute(f"SELECT decision_status, notes, scenario_name FROM {SCHEMA}.scenario_registry "
                               f"WHERE scenario_id=%s", (sid,)).fetchone()
            if not before:
                raise KeyError(sid)
            c.execute(f"""UPDATE {SCHEMA}.scenario_registry SET
                            decision_status=COALESCE(%s::text, decision_status), notes=COALESCE(%s::text, notes),
                            scenario_name=COALESCE(%s::text, scenario_name), updated_by=%s, updated_at=now()
                          WHERE scenario_id=%s""", (decision_status, notes, scenario_name, actor, sid))
            changes = {k: {"from": before[k], "to": v} for k, v in
                       (("decision_status", decision_status), ("notes", notes), ("scenario_name", scenario_name))
                       if v is not None and v != before[k]}
            if changes:
                self.audit(c, sid, actor, "decision" if "decision_status" in changes else "edited", changes)

    def upsert_from_delta(self, rows: list[dict]):
        """Backfill scenarios that were created by jobs (demo pipeline, sweeps) — keeps decisions & notes."""
        if not rows:
            return 0
        with self.conn() as c:
            existing = {r["scenario_id"] for r in c.execute(f"SELECT scenario_id FROM {SCHEMA}.scenario_registry")}
            new = [r for r in rows if r["scenario_id"] not in existing]
            with c.cursor() as cur:  # keep job-defined ordering in step; no-op updates are skipped (no CDC noise)
                for r in rows:
                    if r["scenario_id"] in existing and r.get("display_order") is not None and r["scenario_group"] != "User":
                        cur.execute(f"UPDATE {SCHEMA}.scenario_registry SET display_order=%s WHERE scenario_id=%s "
                                    f"AND display_order IS DISTINCT FROM %s", (int(r["display_order"]), r["scenario_id"], int(r["display_order"])))
            with c.cursor() as cur:
                for r in new:
                    k = {kk: v for kk, v in r.items() if kk not in ("scenario_name", "description", "scenario_group",
                                                                    "sweep_id", "params_json", "created_by", "created_at",
                                                                    "display_order")}
                    cur.execute(f"""INSERT INTO {SCHEMA}.scenario_registry
                        (scenario_id, scenario_name, description, scenario_group, sweep_id, params, solve_status,
                         decision_status, kpis, {", ".join(KPI_COLS)}, solver, solve_seconds, delta_results,
                         display_order, created_by, created_at, updated_by)
                        VALUES (%s,%s,%s,%s,%s,%s,'solved',%s,%s,{",".join(["%s"] * len(KPI_COLS))},%s,%s,true,%s,%s,%s,'backfill')
                        ON CONFLICT (scenario_id) DO NOTHING""",
                                (r["scenario_id"], r["scenario_name"], r.get("description"), r["scenario_group"],
                                 r.get("sweep_id"), Jsonb(json.loads(r["params_json"])),
                                 "shortlisted" if r["scenario_group"] == "Demo" else "draft", Jsonb(k),
                                 *[r.get(x) for x in KPI_COLS], r.get("solver"), r.get("solve_seconds"),
                                 int(r["display_order"]) if r.get("display_order") is not None else 500, r.get("created_by") or "job", r.get("created_at")))
                    cur.execute(f"""INSERT INTO {SCHEMA}.scenario_runs (run_id, scenario_id, run_type, requested_by, stage,
                                    solver, solve_seconds, n_arcs, started_at, finished_at)
                                    VALUES (%s,%s,'job',%s,'done',%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                (f"job-{r['scenario_id']}", r["scenario_id"], r.get("created_by") or "job", r.get("solver"),
                                 r.get("solve_seconds"), int(r["n_arcs"]) if r.get("n_arcs") else None,
                                 r.get("created_at"), r.get("created_at")))
                    self.audit(c, r["scenario_id"], r.get("created_by") or "job", "registered",
                               {"source": "Delta results (job)", "sweep_id": r.get("sweep_id")})
            return len(new)

    # -- reads ----------------------------------------------------------------------------
    def list(self, include_archived=False):
        with self.conn() as c:
            rows = c.execute(f"""SELECT r.*, (SELECT count(*) FROM {SCHEMA}.scenario_runs x WHERE x.scenario_id=r.scenario_id) AS n_runs
                                 FROM {SCHEMA}.scenario_registry r
                                 {"" if include_archived else "WHERE decision_status <> 'archived'"}
                                 ORDER BY display_order, created_at""").fetchall()
        return rows

    def get(self, sid):
        with self.conn() as c:
            row = c.execute(f"SELECT * FROM {SCHEMA}.scenario_registry WHERE scenario_id=%s", (sid,)).fetchone()
            if not row:
                return None
            runs = c.execute(f"SELECT * FROM {SCHEMA}.scenario_runs WHERE scenario_id=%s ORDER BY started_at DESC", (sid,)).fetchall()
            audit = c.execute(f"SELECT * FROM {SCHEMA}.scenario_audit WHERE scenario_id=%s ORDER BY at DESC LIMIT 50", (sid,)).fetchall()
        return {"scenario": row, "runs": runs, "audit": audit}

    def stats(self):
        with self.conn() as c:
            by = c.execute(f"SELECT decision_status, count(*) n FROM {SCHEMA}.scenario_registry GROUP BY 1").fetchall()
            tot = c.execute(f"""SELECT (SELECT count(*) FROM {SCHEMA}.scenario_registry) scenarios,
                                       (SELECT count(*) FROM {SCHEMA}.scenario_runs) runs,
                                       (SELECT count(*) FROM {SCHEMA}.scenario_audit) events,
                                       (SELECT max(at) FROM {SCHEMA}.scenario_audit) last_event""").fetchone()
        return {"by_decision": by, **tot}
