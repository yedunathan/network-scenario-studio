# Databricks notebook source
# MAGIC %md
# MAGIC # 04 · On-demand sensitivity sweep (launched from the Scenario Studio app)
# MAGIC
# MAGIC A planner picks a base scenario and one or two levers with a list of values in the app; the app calls
# MAGIC `jobs.run_now` with those parameters. Each grid point is one HiGHS solve, distributed across Spark tasks.
# MAGIC Results land in the same `scenario_*` tables with a `sweep_id`, so the app, Genie and dashboards see them at once.

# COMMAND ----------

# MAGIC %pip install "highspy>=1.7" --quiet

# COMMAND ----------

for k, v in {"catalog": "main", "schema": "netopt", "sweep_id": "SW_ADHOC", "sweep_name": "Ad-hoc sweep",
             "base_params": '{"tier1_markets": 25}', "x_param": "ecom_multiplier", "x_values": "1,1.5,2",
             "y_param": "", "y_values": "", "requested_by": ""}.items():
    dbutils.widgets.text(k, v)
W = {k: dbutils.widgets.get(k) for k in ["catalog", "schema", "sweep_id", "sweep_name", "base_params", "x_param",
                                         "x_values", "y_param", "y_values", "requested_by"]}
FQ = f"{W['catalog']}.{W['schema']}"

import json, os, sys, time, datetime as dt
import pandas as pd
from pyspark.sql import functions as F

nb_dir = os.path.dirname(dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get())
CORE_SRC = open("/Workspace" + nb_dir + "/netopt_core.py").read()

base = json.loads(W["base_params"] or "{}")
xs = [float(v) for v in W["x_values"].split(",") if v.strip()]
ys = [float(v) for v in W["y_values"].split(",") if v.strip()] if W["y_param"] else [None]
SW = W["sweep_id"]

def setp(p, name, val):
    p = json.loads(json.dumps(p))
    if name.startswith("sfs_market_caps:"):           # e.g. sfs_market_caps:M008 → cap one market's SFS
        p.setdefault("sfs_market_caps", {})[name.split(":", 1)[1]] = val
    elif name in ("tier1_markets",):
        p[name] = int(val)
    else:
        p[name] = val
    return p

grid = []
for x in xs:
    for y in ys:
        p = setp(base, W["x_param"], x)
        if y is not None:
            p = setp(p, W["y_param"], y)
        tag = f"X{x:g}" + (f"_Y{y:g}" if y is not None else "")
        grid.append({"scenario_id": f"{SW}_{tag}", "x": x, "y": y, "params_json": json.dumps(p)})
print(len(grid), "grid points")

# COMMAND ----------

stage = f"/Volumes/{W['catalog']}/{W['schema']}/raw/solver_inputs"
os.makedirs(stage, exist_ok=True)
for nm, t in [("cells", "demand_cells"), ("nodes", "nodes"), ("lanes", "lanes"), ("markets", "markets")]:
    df = spark.table(f"{FQ}.{t}").toPandas(); df.attrs = {}
    df.to_parquet(f"{stage}/{nm}.parquet", index=False)

def solve_group(pdf: pd.DataFrame) -> pd.DataFrame:
    import pandas as pd, json
    ns = {"__name__": "netopt_core_udf"}
    exec(CORE_SRC, ns)
    ins = {nm: pd.read_parquet(f"{stage}/{nm}.parquet") for nm in ("cells", "nodes", "lanes", "markets")}
    out = []
    for row in pdf.itertuples():
        r = ns["solve_scenario"](ins["cells"], ins["nodes"], ins["lanes"], ins["markets"], json.loads(row.params_json))
        out.append({"scenario_id": row.scenario_id, "kpis": json.dumps(r["kpis"]),
                    "nodes": r["nodes"].to_json(orient="records"), "markets": r["markets"].to_json(orient="records"),
                    "flows": r["flows"].to_json(orient="records"), "params": json.dumps(r["params"])})
    return pd.DataFrame(out)

g = pd.DataFrame(grid)
t0 = time.time()
try:
    res = (spark.createDataFrame(g[["scenario_id", "params_json"]]).repartition(len(g), "scenario_id")
           .groupBy("scenario_id").applyInPandas(solve_group,
               "scenario_id string, kpis string, nodes string, markets string, flows string, params string").toPandas())
except Exception as ex:
    print("applyInPandas unavailable, solving on driver:", str(ex)[:300])
    res = solve_group(g[["scenario_id", "params_json"]])
print(f"{len(res)} solves in {time.time()-t0:.0f}s")

# COMMAND ----------

now = dt.datetime.utcnow()
gx = g.set_index("scenario_id")
xlab, ylab = W["x_param"], W["y_param"]
scen, kp, nd, mk, fl = [], [], [], [], []
for i, row in enumerate(res.sort_values("scenario_id").itertuples()):
    x, y = gx.loc[row.scenario_id, "x"], gx.loc[row.scenario_id, "y"]
    nm = f"{W['sweep_name']} · {xlab}={x:g}" + (f" · {ylab}={y:g}" if ylab else "")
    scen.append(dict(scenario_id=row.scenario_id, scenario_name=nm, description=f"Sweep {SW}: {xlab} × {ylab or '—'}",
                     scenario_group="Sweep", sweep_id=SW, params_json=row.params, baseline_id="S00_BASELINE",
                     created_by=W["requested_by"] or "job", created_at=now, status="solved", display_order=1000 + i))
    kp.append({"scenario_id": row.scenario_id, **json.loads(row.kpis)})
    for key, acc in (("nodes", nd), ("markets", mk), ("flows", fl)):
        acc.append(pd.read_json(getattr(row, key), orient="records").assign(scenario_id=row.scenario_id))

ids = ",".join(f"'{s['scenario_id']}'" for s in scen)
for t in ["scenarios", "scenario_kpis", "scenario_node_results", "scenario_market_results", "scenario_flows"]:
    spark.sql(f"DELETE FROM {FQ}.{t} WHERE scenario_id IN ({ids}) OR scenario_id LIKE '{SW}\\_%'")

def append(pdf, name):
    tgt = spark.table(f"{FQ}.{name}").schema
    sdf = spark.createDataFrame(pdf)
    sdf = sdf.select(*[(sdf[f.name] if f.name in sdf.columns else F.lit(None)).cast(f.dataType).alias(f.name)
                       for f in tgt])
    sdf.write.mode("append").saveAsTable(f"{FQ}.{name}")

append(pd.DataFrame(scen), "scenarios")
append(pd.DataFrame(kp), "scenario_kpis")
append(pd.concat(nd, ignore_index=True), "scenario_node_results")
append(pd.concat(mk, ignore_index=True), "scenario_market_results")
append(pd.concat(fl, ignore_index=True), "scenario_flows")
dbutils.notebook.exit(json.dumps({"sweep_id": SW, "n": len(scen), "seconds": round(time.time() - t0)}))
