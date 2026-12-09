# Databricks notebook source
# MAGIC %md
# MAGIC # 02 · Scenario engine — differentiated service, stress tests & sensitivity sweeps (HiGHS)
# MAGIC
# MAGIC Answers the planning scenario end to end:
# MAGIC 1. **Baseline** — today's network, one-size 3-day promise.
# MAGIC 2. **Differentiated service** — top-25 metros on a 2-day promise, everyone else 3-day.
# MAGIC 3. **Stress tests** — e-com demand +50%, SFS capacity constraint in a top market, and both combined.
# MAGIC 4. **Network option** — the same stress with a candidate fulfillment center switched on.
# MAGIC
# MAGIC Then the work that's run and compiled by hand today, done in parallel on Spark:
# MAGIC * **Stress sweep** — e-com demand 1×–3× × SFS capacity 0.5×–2× (16 solves)
# MAGIC * **Cost-vs-speed frontier** — how many markets get a 2-day promise (0 → all metros)
# MAGIC * **Candidate FC enumeration** — each candidate site under the stress case
# MAGIC
# MAGIC Every solve is the same fulfillment-flow LP (`netopt_core.py`), solved with open-source **HiGHS**.

# COMMAND ----------

# MAGIC %pip install "highspy>=1.7" --quiet

# COMMAND ----------

dbutils.widgets.text("catalog", "main")
dbutils.widgets.text("schema", "netopt")
CAT, SCH = dbutils.widgets.get("catalog"), dbutils.widgets.get("schema")
FQ = f"{CAT}.{SCH}"

import json, os, sys, time, datetime as dt
import pandas as pd
import numpy as np

nb_dir = os.path.dirname(dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get())
sys.path.insert(0, "/Workspace" + nb_dir)
CORE_SRC = open("/Workspace" + nb_dir + "/netopt_core.py").read()
import netopt_core as core

cells = spark.table(f"{FQ}.demand_cells").toPandas()
nodes = spark.table(f"{FQ}.nodes").toPandas()
lanes = spark.table(f"{FQ}.lanes").toPandas()
markets = spark.table(f"{FQ}.markets").toPandas()
for _df in (cells, nodes, lanes, markets):
    _df.attrs = {}  # Spark Connect attaches plan metrics; not parquet/JSON serializable
print(len(cells), "cells |", len(nodes), "nodes |", len(lanes), "lanes |", len(markets), "markets")

# COMMAND ----------

# MAGIC %md ## Demo storyline scenarios

# COMMAND ----------

RUN_TS = dt.datetime.utcnow()
results = {}

def run(sid, name, desc, params, group="Demo", sweep_id=None):
    r = core.solve_scenario(cells, nodes, lanes, markets, params)
    k = r["kpis"]
    print(f"{sid:22s} {k['status']:8s} {k['solve_seconds']:5.1f}s  cost/order ${k['cost_per_order']:.2f}  "
          f"2-day {k['two_day_pct']:.1%}  on-target {k['on_target_pct']:.1%}  SFS {k['sfs_share']:.1%}  "
          f"air {k['air_share']:.1%}  unmet {k['unmet_orders']:,.0f}")
    results[sid] = dict(r, meta=dict(scenario_id=sid, scenario_name=name, description=desc, scenario_group=group,
                                     sweep_id=sweep_id))
    return r

BASE = {"tier1_markets": 0, "tier2_target_days": 3}
DIFF = {"tier1_markets": 25, "tier1_target_days": 2, "tier2_target_days": 3}

run("S00_BASELINE", "Baseline · today's network",
    "Current 7-DC network + ship-from-store, one-size 3-day promise for every market.", BASE)
r1 = run("S01_DIFF_SERVICE", "Differentiated service · Top-25 on 2-day",
         "Top-25 metros by e-com demand promised 2-day delivery; all other markets 3-day.", DIFF)

# The "top market" for the SFS stress: among the 10 largest markets, the one shipping the most orders from stores
top10 = markets.sort_values("demand_rank").head(10).market_id
mr = r1["markets"].set_index("market_id").loc[top10]
STRESS_MKT = (mr.sfs_share * mr.served).idxmax()
STRESS_NAME = mr.loc[STRESS_MKT, "market_name"]
print("SFS stress market:", STRESS_MKT, STRESS_NAME, f"(SFS share {mr.loc[STRESS_MKT, 'sfs_share']:.0%})")

run("S02_STRESS_ECOM", "Stress · e-com demand +50%",
    "Differentiated service policy with e-commerce demand up 50% across all markets.", {**DIFF, "ecom_multiplier": 1.5})
run("S03_STRESS_SFS", f"Stress · SFS capacity −50% in {STRESS_NAME}",
    f"Differentiated service policy with ship-from-store capacity halved in {STRESS_NAME} (labor / backroom constraint).",
    {**DIFF, "sfs_market_caps": {STRESS_MKT: 0.5}})
STRESS_BOTH = {**DIFF, "ecom_multiplier": 1.5, "sfs_market_caps": {STRESS_MKT: 0.5}}
run("S04_STRESS_COMBINED", "Stress · e-com +50% and SFS constraint",
    f"Both stresses together: e-com +50% everywhere and SFS capacity halved in {STRESS_NAME}.", STRESS_BOTH)

# COMMAND ----------

# MAGIC %md ## Parallel sweeps on Spark (`applyInPandas`) — one HiGHS solve per task

# COMMAND ----------

sweeps = []
for e in (1.0, 1.5, 2.0, 3.0):
    for s in (0.5, 1.0, 1.5, 2.0):
        sweeps.append((f"SW_STRESS_E{e:g}_S{s:g}", f"Sweep · e-com {e:g}× · SFS cap {s:g}×",
                       "Differentiated service policy under a demand × SFS-capacity grid.", "SW_STRESS",
                       {**DIFF, "ecom_multiplier": e, "sfs_capacity_multiplier": s}))
for n in (0, 5, 10, 15, 25, 40, 60, 90, 120):
    sweeps.append((f"SW_FRONTIER_T{n:03d}", f"Frontier · {n} markets on 2-day",
                   "Cost-vs-speed frontier: top-N metros promised 2-day, the rest 3-day.", "SW_FRONTIER",
                   {"tier1_markets": n, "tier1_target_days": 2, "tier2_target_days": 3}))
cands = nodes[nodes.node_type == "CANDIDATE_FC"]
for c_ in cands.itertuples():
    sweeps.append((f"SW_FC_{c_.node_id}", f"FC option · + {c_.city}, {c_.state}",
                   "Stress case (e-com +50%, SFS constraint) with one candidate fulfillment center switched on.", "SW_FC",
                   {**STRESS_BOTH, "nodes_on": [c_.node_id]}))

# stage inputs for executors in the raw volume
stage = f"/Volumes/{CAT}/{SCH}/raw/solver_inputs"
os.makedirs(stage, exist_ok=True)
for nm, df in [("cells", cells), ("nodes", nodes), ("lanes", lanes), ("markets", markets)]:
    df.to_parquet(f"{stage}/{nm}.parquet", index=False)

def solve_group(pdf: pd.DataFrame) -> pd.DataFrame:
    import pandas as pd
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

sw = pd.DataFrame([{"scenario_id": s[0], "params_json": json.dumps(s[4])} for s in sweeps])
t0 = time.time()
try:
    res = (spark.createDataFrame(sw).repartition(len(sw), "scenario_id")
           .groupBy("scenario_id").applyInPandas(solve_group,
               "scenario_id string, kpis string, nodes string, markets string, flows string, params string")
           .toPandas())
    mode = "spark"
except Exception as ex:  # fall back to driver loop if executors can't reach the volume
    print("applyInPandas unavailable, solving on driver:", str(ex)[:300])
    res = solve_group(sw)
    mode = "driver"
print(f"{len(res)} sweep scenarios solved in {time.time()-t0:.0f}s ({mode})")

meta = {s[0]: s for s in sweeps}
for row in res.itertuples():
    s = meta[row.scenario_id]
    results[row.scenario_id] = {"kpis": json.loads(row.kpis), "params": json.loads(row.params),
                                "nodes": pd.read_json(row.nodes, orient="records"),
                                "markets": pd.read_json(row.markets, orient="records"),
                                "flows": pd.read_json(row.flows, orient="records"),
                                "meta": dict(scenario_id=s[0], scenario_name=s[1], description=s[2],
                                             scenario_group="Sweep", sweep_id=s[3])}

# COMMAND ----------

# MAGIC %md ## Network option: best candidate FC under the stress case → demo scenario S05

# COMMAND ----------

fc = sorted([k for k in results if k.startswith("SW_FC_")],
            key=lambda k: results[k]["kpis"]["objective"])
best = fc[0]
best_node = results[best]["params"]["nodes_on"][0]
best_city = cands.set_index("node_id").loc[best_node, "city"]
for k in fc:
    kk = results[k]["kpis"]
    print(f"{k:16s} cost/order ${kk['cost_per_order']:.2f}  2-day {kk['two_day_pct']:.1%}  unmet {kk['unmet_orders']:,.0f}")
run("S05_NETWORK_OPTION", f"Network option · stress + {best_city} FC",
    f"Combined stress case with a candidate fulfillment center in {best_city} switched on (best of 4 candidates evaluated).",
    {**STRESS_BOTH, "nodes_on": [best_node]})

# COMMAND ----------

# MAGIC %md ## Persist results to Delta

# COMMAND ----------

user = spark.sql("SELECT current_user()").first()[0]
order = ["S00_BASELINE", "S01_DIFF_SERVICE", "S02_STRESS_ECOM", "S03_STRESS_SFS", "S04_STRESS_COMBINED", "S05_NETWORK_OPTION"]
ids = order + [k for k in results if k not in order]

scen = pd.DataFrame([{**results[k]["meta"], "params_json": json.dumps(results[k]["params"]), "baseline_id": "S00_BASELINE",
                      "created_by": user, "created_at": RUN_TS, "status": "solved", "display_order": i}
                     for i, k in enumerate(ids)])
kpis = pd.DataFrame([{"scenario_id": k, **results[k]["kpis"]} for k in ids])

def stack(key):
    return pd.concat([results[k][key].assign(scenario_id=k) for k in ids if key in results[k]], ignore_index=True)

from pyspark.sql import functions as F

def save(pdf, name, comment):
    """Replace only this job's scenarios; planner runs (U_*) and planner sweeps (SWU_*) are left untouched."""
    tgt = f"{FQ}.{name}"
    if not spark.catalog.tableExists(tgt):
        spark.createDataFrame(pdf).write.saveAsTable(tgt)
    else:
        sdf = spark.createDataFrame(pdf)
        schema = spark.table(tgt).schema
        sdf = sdf.select(*[(sdf[f.name] if f.name in sdf.columns else F.lit(None)).cast(f.dataType).alias(f.name)
                           for f in schema])
        id_list = ",".join(f"'{i}'" for i in ids)
        spark.sql(f"DELETE FROM {tgt} WHERE scenario_id IN ({id_list})")
        sdf.write.mode("append").saveAsTable(tgt)
    spark.sql(f"COMMENT ON TABLE {tgt} IS '{comment}'")

save(scen, "scenarios", "Scenario registry: one row per scenario with its full parameter set (params_json). Reusable and auditable.")
save(kpis, "scenario_kpis", "Network KPIs per scenario: cost/order, 2-day %, on-target %, DC/SFS/air mix, utilization, unmet orders. Costs are per day unless annual.")
save(stack("nodes"), "scenario_node_results", "Per-node results per scenario: orders/day shipped, capacity, utilization, ship & pick cost.")
save(stack("markets"), "scenario_market_results", "Per-market results per scenario: demand, 2-day %, on-target %, cost/order, SFS and air share, service tier.")
save(stack("flows"), "scenario_flows", "Fulfillment flow by source (DC ground, DC 2-day air, ship-from-store, shortfall) x origin x destination tier.")
save(stack("lane_flows"), "scenario_lane_flows", "Node-to-market flows (orders/day) per demo scenario.")
save(stack("cells"), "scenario_cell_results", "H3 cell-level results per demo scenario: primary node, avg days, cost/order, on-target %.")
display(spark.sql(f"SELECT scenario_id, cost_per_order, two_day_pct, on_target_pct, sfs_share, air_share, unmet_orders FROM {FQ}.scenario_kpis"))
