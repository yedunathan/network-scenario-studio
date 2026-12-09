# Databricks notebook source
# MAGIC %md
# MAGIC # 03 · Demo scenario — Omnichannel out-of-stock recovery
# MAGIC
# MAGIC **Demo scenario, not a production model.** Illustrates an omnichannel idea: when an item is out of stock at
# MAGIC the guest's store, pick the best alternative so the sale isn't lost:
# MAGIC
# MAGIC | Option | How it's sourced | Promise |
# MAGIC |---|---|---|
# MAGIC | Alt-store pickup | nearest store with stock ≤ 12 mi | same / next day |
# MAGIC | Ship-from-store | SFS-enabled store with stock ≤ 150 mi | 2 days |
# MAGIC | Ship-from-DC | nearest DC, ground | 1–5 days by zone |
# MAGIC
# MAGIC Each event gets the option with the highest **expected recovered margin** = acceptance × margin − fulfillment cost,
# MAGIC versus today's ~15% ad-hoc associate save rate. Uses the same `nodes` and `rate_card` as the network scenarios.

# COMMAND ----------

dbutils.widgets.text("catalog", "main")
dbutils.widgets.text("schema", "netopt")
CAT, SCH = dbutils.widgets.get("catalog"), dbutils.widgets.get("schema")
FQ = f"{CAT}.{SCH}"

import numpy as np
import pandas as pd

rng = np.random.default_rng(7)
nodes = spark.table(f"{FQ}.nodes").toPandas()
rc = spark.table(f"{FQ}.rate_card").toPandas().sort_values("zone")
stores = nodes[nodes.node_type == "STORE"].reset_index(drop=True)
dcs = nodes[nodes.node_type == "DC"].reset_index(drop=True)

def hav(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * np.arcsin(np.sqrt(a))

def zone_of(mi):
    return np.searchsorted(rc.max_miles.values, mi) + 2

# COMMAND ----------

# MAGIC %md ## Synthetic out-of-stock events (last 90 days)

# COMMAND ----------

CATS = pd.DataFrame({
    "category": ["Makeup", "Skincare", "Haircare", "Fragrance", "Bath & Body", "Tools & Brushes"],
    "share": [0.34, 0.26, 0.16, 0.10, 0.08, 0.06],
    "price": [24.0, 38.0, 26.0, 72.0, 16.0, 30.0],
    "instock_rate": [0.78, 0.82, 0.86, 0.74, 0.88, 0.84],
})
N = 40000
end = pd.Timestamp("2026-11-15")
w = stores.volume_class.map({"A": 3.0, "B": 2.0, "C": 1.2}).values
ev = pd.DataFrame({
    "event_date": (end - pd.to_timedelta(rng.integers(0, 90, N), unit="D")).date,
    "store_id": stores.node_id.values[rng.choice(len(stores), N, p=w / w.sum())],
    "category": rng.choice(CATS.category, N, p=CATS.share),
    "intent": rng.choice(["Walk-in", "BOPIS", "Local e-com"], N, p=[0.62, 0.24, 0.14]),
    "units": rng.choice([1, 1, 1, 2, 2, 3], N),
})
cat = CATS.set_index("category")
ev["sku_id"] = ev.category.str[:3].str.upper() + "-" + rng.integers(10000, 99999, N).astype(str)
ev["unit_price"] = (ev.category.map(cat.price) * rng.lognormal(0, 0.3, N)).round(2)
ev["revenue_at_risk"] = (ev.unit_price * ev.units).round(2)
ev.insert(0, "event_id", [f"OOS{i:06d}" for i in range(N)])

# COMMAND ----------

# MAGIC %md ## Evaluate recovery options per event

# COMMAND ----------

S = hav(stores.lat.values[:, None], stores.lon.values[:, None], stores.lat.values[None, :], stores.lon.values[None, :])
np.fill_diagonal(S, np.inf)
sidx = pd.Series(np.arange(len(stores)), index=stores.node_id)
Ddc = hav(stores.lat.values[:, None], stores.lon.values[:, None], dcs.lat.values[None, :], dcs.lon.values[None, :])
near_dc = Ddc.argmin(1)
order = np.argsort(S, axis=1)[:, :25]                       # 25 nearest stores per store
sfs_ok = stores.sfs_enabled.values
GM = 0.39

rows = []
ii = sidx.loc[ev.store_id].values
p_in = ev.category.map(cat.instock_rate).values
for k, (i, pin) in enumerate(zip(ii, p_in)):
    nb = order[i]
    has = rng.uniform(0, 1, len(nb)) < pin                  # stock check across neighbours
    d = S[i, nb]
    alt = np.where(has & (d <= 12))[0]
    sfs = np.where(has & sfs_ok[nb] & (d <= 150))[0]
    zdc = int(zone_of(Ddc[i, near_dc[i]]))
    rows.append((stores.node_id.values[nb[alt[0]]] if len(alt) else None, float(d[alt[0]]) if len(alt) else None,
                 stores.node_id.values[nb[sfs[0]]] if len(sfs) else None, float(d[sfs[0]]) if len(sfs) else None,
                 dcs.node_id.values[near_dc[i]], zdc))
opt = pd.DataFrame(rows, columns=["alt_store_id", "alt_store_mi", "sfs_store_id", "sfs_store_mi", "dc_id", "dc_zone"])
ev = pd.concat([ev, opt], axis=1)

rcz = rc.set_index("zone")
margin = ev.revenue_at_risk * GM
acc_alt = np.where(ev.intent == "BOPIS", 0.70, np.where(ev.intent == "Walk-in", 0.55, 0.45))
acc_sfs = np.where(ev.intent == "Local e-com", 0.80, 0.60)
dc_days = ev.dc_zone.map(rcz.ground_days)
acc_dc = np.select([dc_days <= 2, dc_days == 3], [0.68, 0.50], 0.35) * np.where(ev.intent == "Walk-in", 0.85, 1.0)
cost_alt = np.full(len(ev), 1.10)                           # transfer hold / associate time
cost_sfs = rcz.loc[2, "ground_cost"] + 4.20
cost_dc = ev.dc_zone.map(rcz.ground_cost) + 1.85

val = pd.DataFrame({
    "Alt-store pickup": np.where(ev.alt_store_id.notna(), acc_alt * margin - cost_alt * acc_alt, -np.inf),
    "Ship-from-store": np.where(ev.sfs_store_id.notna(), acc_sfs * margin - cost_sfs * acc_sfs, -np.inf),
    "Ship-from-DC": acc_dc * margin - cost_dc * acc_dc,
})
best = val.idxmax(axis=1)
best_val = val.max(axis=1)
best = best.where(best_val > 0, "Let go (uneconomic)")
acc = pd.DataFrame({"Alt-store pickup": acc_alt, "Ship-from-store": acc_sfs, "Ship-from-DC": acc_dc})
ev["recommended_option"] = best
ev["promise_days"] = np.select([best == "Alt-store pickup", best == "Ship-from-store", best == "Ship-from-DC"],
                               [0.5, 2.0, dc_days.astype(float)], np.nan)
ev["acceptance_prob"] = [acc.at[i, b] if b in acc.columns else 0.0 for i, b in zip(ev.index, best)]
ev["fulfillment_cost"] = np.select([best == "Alt-store pickup", best == "Ship-from-store", best == "Ship-from-DC"],
                                   [cost_alt, np.full(len(ev), cost_sfs), cost_dc], 0.0).round(2)
ev["expected_recovered_revenue"] = (ev.revenue_at_risk * ev.acceptance_prob).round(2)
ev["expected_recovered_margin"] = best_val.clip(lower=0).round(2)
ev["asis_recovered_revenue"] = (ev.revenue_at_risk * 0.15).round(2)
ev["alt_store_mi"] = ev.alt_store_mi.round(1)
ev["sfs_store_mi"] = ev.sfs_store_mi.round(1)

st = stores.set_index("node_id")
ev["market_id"] = ev.store_id.map(st.market_id)
ev["region"] = ev.store_id.map(st.region)

# COMMAND ----------

spark.createDataFrame(ev).write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(f"{FQ}.oos_recovery_events")
spark.sql(f"COMMENT ON TABLE {FQ}.oos_recovery_events IS 'DEMO SCENARIO: synthetic store out-of-stock events (90 days) with evaluated recovery options (alt-store pickup, ship-from-store, ship-from-DC) and the recommended option by expected recovered margin vs a 15% as-is save rate.'")
display(spark.sql(f"""
  SELECT recommended_option, COUNT(*) events, ROUND(SUM(revenue_at_risk)) revenue_at_risk,
         ROUND(SUM(expected_recovered_revenue)) recovered, ROUND(SUM(asis_recovered_revenue)) asis_recovered
  FROM {FQ}.oos_recovery_events GROUP BY 1 ORDER BY 2 DESC"""))
