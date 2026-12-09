# Databricks notebook source
# MAGIC %md
# MAGIC # 01 · Build the retail network & demand baseline (synthetic)
# MAGIC
# MAGIC Replaces manual Excel loads into an optimizer. Produces every input the scenario engine needs, as governed Delta tables:
# MAGIC
# MAGIC | Table | Grain | What it is |
# MAGIC |---|---|---|
# MAGIC | `markets` | metro / rest-of-state | ~160 demand markets, ranked by e-com demand |
# MAGIC | `nodes` | DC / store / candidate FC | 7 DCs, ~1,450 stores (Ship-from-Store), 4 candidate fulfillment centers |
# MAGIC | `demand_pixels` | H3 res 7 (~5 km²) | "pixel-level" e-com demand (fine grain, kept for analysis) |
# MAGIC | `demand_cells` | H3 res 5 (~250 km²), res 4 in sparse areas | solve grain — pixels rolled up with native `h3_toparent` |
# MAGIC | `rate_card` | parcel zone | ground / 2-day air cost & transit days |
# MAGIC | `lanes` | cell × node × mode | every feasible fulfillment arc, pruned by service reach |
# MAGIC | `ecom_orders_daily` | market × day | 2 years of order history (seasonality, spring/fall sale events, holiday) |
# MAGIC
# MAGIC All locations, volumes and costs are **synthetic and illustrative**.

# COMMAND ----------

dbutils.widgets.text("catalog", "main")
dbutils.widgets.text("schema", "netopt")
dbutils.widgets.text("baseline_orders_per_day", "120000")
CAT, SCH = dbutils.widgets.get("catalog"), dbutils.widgets.get("schema")
BASE_ORDERS = float(dbutils.widgets.get("baseline_orders_per_day"))
FQ = f"{CAT}.{SCH}"
REF = f"/Volumes/{CAT}/{SCH}/raw/ref"
spark.sql(f"CREATE SCHEMA IF NOT EXISTS {FQ}")

import json, math
import numpy as np
import pandas as pd
from matplotlib.path import Path

rng = np.random.default_rng(20261117)

metros = pd.read_csv(f"{REF}/metros.csv")
states = pd.read_csv(f"{REF}/states.csv")
geo = json.load(open(f"{REF}/us_states.geojson"))
NAME_TO_ABBR = dict(zip(states.state_name, states.state))

CENSUS_REGION = {
    **{s: "Northeast" for s in "CT ME MA NH RI VT NJ NY PA".split()},
    **{s: "Midwest" for s in "IL IN MI OH WI IA KS MN MO NE ND SD".split()},
    **{s: "South" for s in "DE DC FL GA MD NC SC VA WV AL KY MS TN AR LA OK TX".split()},
    **{s: "West" for s in "AZ CO ID MT NV NM UT WY AK CA HI OR WA".split()},
}

# COMMAND ----------

# MAGIC %md ## Land mask — keep synthetic demand on US soil

# COMMAND ----------

STATE_PATHS = []  # (abbr, Path, bbox)
for f in geo["features"]:
    abbr = NAME_TO_ABBR.get(f["properties"]["name"])
    if abbr is None:
        continue
    for poly in f["geometry"]["coordinates"]:
        ring = np.array(poly[0])
        if len(ring) < 4:
            continue
        STATE_PATHS.append((abbr, Path(ring), (ring[:, 0].min(), ring[:, 0].max(), ring[:, 1].min(), ring[:, 1].max())))

def locate_state(lon, lat):
    out = np.full(len(lon), None, dtype=object)
    pts = np.column_stack([lon, lat])
    for abbr, path, (x0, x1, y0, y1) in STATE_PATHS:
        cand = np.where((out == None) & (lon >= x0) & (lon <= x1) & (lat >= y0) & (lat <= y1))[0]  # noqa: E711
        if len(cand):
            hit = path.contains_points(pts[cand])
            out[cand[hit]] = abbr
    return out

# COMMAND ----------

# MAGIC %md ## Synthetic population points → e-com propensity

# COMMAND ----------

PTS_PER_K = 3  # one point ≈ 333 residents
metros = metros.reset_index(drop=True)
metros["market_id"] = [f"M{i+1:03d}" for i in range(len(metros))]
metros["ecom_index"] = np.clip(rng.normal(1.0, 0.12, len(metros)) + 0.04 * np.log(metros.pop_k / 1000), 0.7, 1.4)

chunks = []
for m in metros.itertuples():
    n = int(m.pop_k * PTS_PER_K)
    pop_m = m.pop_k / 1000
    s_core = 0.05 + 0.035 * math.sqrt(pop_m)
    n_core = int(n * 0.55)
    parts = []
    for k, sg, urb in ((n_core, s_core, 1.12), (n - n_core, s_core * 2.6, 1.0)):
        got, need = [], k
        while need > 0:  # resample anything that lands in water (lakes, ocean) so metros keep their mass
            lat = m.lat + rng.normal(0, 1, need * 2) * sg
            lon = m.lon + rng.normal(0, 1, need * 2) * sg / math.cos(math.radians(m.lat))
            ok = locate_state(lon, lat) != None  # noqa: E711
            got.append(np.column_stack([lat[ok], lon[ok]])[:need]); need -= len(got[-1])
        ll = np.vstack(got)
        parts.append(pd.DataFrame({"lat": ll[:, 0], "lon": ll[:, 1], "src_market": m.market_id, "urban": urb, "eidx": m.ecom_index}))
    chunks.extend(parts)

metro_pop = metros.groupby("state").pop_k.sum()
SPILLOVER_FLOOR = {"NJ": 0.22, "CT": 0.35, "MD": 0.35, "VA": 0.45, "DE": 0.3, "NH": 0.4, "RI": 0.2}
for s in states.itertuples():
    floor = SPILLOVER_FLOOR.get(s.state, 0.15)  # states mostly inside a neighbour's metro (NJ→NYC/Philly, ...)
    resid = max(s.pop_k - metro_pop.get(s.state, 0), floor * s.pop_k) if s.state not in SPILLOVER_FLOOR else floor * s.pop_k
    n = int(resid * PTS_PER_K)
    paths = [(p, b) for a, p, b in STATE_PATHS if a == s.state]
    x0 = min(b[0] for _, b in paths); x1 = max(b[1] for _, b in paths)
    y0 = min(b[2] for _, b in paths); y1 = max(b[3] for _, b in paths)
    got = []
    while sum(len(g) for g in got) < n:
        lon = rng.uniform(x0, x1, n * 2); lat = rng.uniform(y0, y1, n * 2)
        inside = np.zeros(len(lon), bool)
        for p, _ in paths:
            inside |= p.contains_points(np.column_stack([lon, lat]))
        got.append(np.column_stack([lat[inside], lon[inside]]))
    ll = np.vstack(got)[:n]
    chunks.append(pd.DataFrame({"lat": ll[:, 0], "lon": ll[:, 1], "src_market": f"R-{s.state}", "urban": 0.82, "eidx": 0.92}))

pts = pd.concat(chunks, ignore_index=True)
pts["state"] = locate_state(pts.lon.values, pts.lat.values)
pts = pts[pts.state.notna()].reset_index(drop=True)
pts["people"] = 1000.0 / PTS_PER_K
pts["ecom_w"] = pts.people * pts.urban * pts.eidx * rng.lognormal(0, 0.25, len(pts))
print(f"{len(pts):,} population points, {pts.people.sum()/1e6:.1f}M people")

# COMMAND ----------

# MAGIC %md ## Roll up to H3 pixels (res 7) and solve cells (res 5) with native Databricks H3 functions

# COMMAND ----------

spark.createDataFrame(pts[["lat", "lon", "state", "src_market", "people", "ecom_w"]]).createOrReplaceTempView("pts")
scale = BASE_ORDERS / pts.ecom_w.sum()

pixels = spark.sql(f"""
  WITH p AS (SELECT *, h3_longlatash3(lon, lat, 7) AS h7 FROM pts),
  m AS (  -- dominant market per pixel
    SELECT h7, src_market, state, SUM(ecom_w) w,
           ROW_NUMBER() OVER (PARTITION BY h7 ORDER BY SUM(ecom_w) DESC) rn
    FROM p GROUP BY h7, src_market, state)
  SELECT h3_h3tostring(p.h7) AS pixel_id,
         h3_h3tostring(h3_toparent(p.h7, 5)) AS cell_id,
         FIRST(m.src_market) AS market_id, FIRST(m.state) AS state,
         ROUND(AVG(p.lat), 5) AS lat, ROUND(AVG(p.lon), 5) AS lon,
         ROUND(SUM(p.people)) AS population,
         SUM(p.ecom_w) * {scale} AS ecom_orders_day
  FROM p JOIN m ON p.h7 = m.h7 AND m.rn = 1
  GROUP BY p.h7
""")
pixels.write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(f"{FQ}.demand_pixels")

MIN_CELL_ORDERS = 1.0  # res-5 cells below this roll up to their res-4 parent (sparse rural areas)
spark.sql(f"""
  CREATE OR REPLACE TEMP VIEW px_solve AS
  WITH r5 AS (SELECT cell_id, SUM(ecom_orders_day) d FROM {FQ}.demand_pixels GROUP BY cell_id)
  SELECT p.* EXCEPT (cell_id),
         CASE WHEN r5.d < {MIN_CELL_ORDERS} THEN h3_toparent(p.cell_id, 4) ELSE p.cell_id END AS cell_id
  FROM {FQ}.demand_pixels p JOIN r5 USING (cell_id)""")
cells_sdf = spark.sql(f"""
  WITH px AS (SELECT * FROM px_solve),
  dom AS (SELECT cell_id, market_id, state,
                 ROW_NUMBER() OVER (PARTITION BY cell_id ORDER BY SUM(ecom_orders_day) DESC) rn
          FROM px GROUP BY cell_id, market_id, state)
  SELECT px.cell_id, d.market_id, d.state,
         SUM(px.lat * px.ecom_orders_day) / SUM(px.ecom_orders_day) AS lat,
         SUM(px.lon * px.ecom_orders_day) / SUM(px.ecom_orders_day) AS lon,
         SUM(px.population) AS population,
         SUM(px.ecom_orders_day) AS ecom_orders_day,
         COUNT(*) AS n_pixels,
         h3_boundaryasgeojson(px.cell_id) AS boundary_geojson
  FROM px JOIN dom d ON px.cell_id = d.cell_id AND d.rn = 1
  GROUP BY px.cell_id, d.market_id, d.state
""")
cells = cells_sdf.toPandas()
print(f"{spark.table(f'{FQ}.demand_pixels').count():,} pixels → {len(cells):,} solve cells; {cells.ecom_orders_day.sum():,.0f} orders/day")

# COMMAND ----------

# MAGIC %md ## Markets (ranked by e-com demand → service tiers)

# COMMAND ----------

mk = cells.groupby("market_id").agg(ecom_orders_day=("ecom_orders_day", "sum"), population=("population", "sum"),
                                     n_cells=("cell_id", "count")).reset_index()
meta = pd.concat([
    metros.assign(market_type="Metro", market_name=metros.metro)[["market_id", "market_name", "state", "lat", "lon", "market_type"]],
    states.assign(market_id="R-" + states.state, market_name="Rest of " + states.state_name, market_type="Rest of state",
                  lat=np.nan, lon=np.nan)[["market_id", "market_name", "state", "lat", "lon", "market_type"]],
])
markets = mk.merge(meta, on="market_id", how="left")
w = cells.assign(wl=cells.lat * cells.ecom_orders_day, wn=cells.lon * cells.ecom_orders_day).groupby("market_id")[["wl", "wn", "ecom_orders_day"]].sum()
markets["lat"] = markets.lat.fillna(markets.market_id.map(w.wl / w.ecom_orders_day))
markets["lon"] = markets.lon.fillna(markets.market_id.map(w.wn / w.ecom_orders_day))
markets["region"] = markets.state.map(CENSUS_REGION)
markets = markets.sort_values("ecom_orders_day", ascending=False).reset_index(drop=True)
markets["demand_rank"] = np.arange(1, len(markets) + 1)
metro_rank = markets[markets.market_type == "Metro"].ecom_orders_day.rank(ascending=False, method="first")
markets["metro_rank"] = metro_rank.astype("Int64")

# COMMAND ----------

# MAGIC %md ## Nodes: 7 DCs, ~1,450 stores (SFS), 4 candidate fulfillment centers

# COMMAND ----------

DCS = [  # illustrative — 7 DCs in major US metros
    ("DC-ROM", "Romeoville DC", "Romeoville", "IL", 41.6475, -88.0895, "Regional DC", 10000, 2008),
    ("DC-PHX", "Phoenix DC", "Phoenix", "AZ", 33.4255, -112.1500, "Regional DC", 12000, 2009),
    ("DC-CHB", "Chambersburg DC", "Chambersburg", "PA", 39.9376, -77.6611, "Regional DC", 18000, 2012),
    ("DC-GWD", "Greenwood FC", "Greenwood", "IN", 39.6137, -86.1067, "E-commerce FC", 45000, 2015),
    ("DC-FRS", "Fresno DC", "Fresno", "CA", 36.7378, -119.7871, "Regional DC", 22000, 2016),
    ("DC-DFW", "Dallas DC", "Dallas-Fort Worth", "TX", 32.8998, -97.0403, "Regional DC", 22000, 2017),
    ("DC-JAX", "Jacksonville DC", "Jacksonville", "FL", 30.3322, -81.6557, "Regional DC", 22000, 2018),
]
CANDIDATES = [
    ("FC-LKL", "Lakeland FC (candidate)", "Lakeland", "FL", 28.0395, -81.9498, "Candidate FC", 15000, None),
    ("FC-KNT", "Kent FC (candidate)", "Kent", "WA", 47.3809, -122.2348, "Candidate FC", 15000, None),
    ("FC-AUR", "Aurora FC (candidate)", "Aurora", "CO", 39.7294, -104.8319, "Candidate FC", 15000, None),
    ("FC-WOR", "Worcester FC (candidate)", "Worcester", "MA", 42.2626, -71.8023, "Candidate FC", 15000, None),
]
cols = ["node_id", "node_name", "city", "state", "lat", "lon", "role", "ship_capacity_day", "opened_year"]
dcs = pd.DataFrame(DCS + CANDIDATES, columns=cols)
dcs["node_type"] = np.where(dcs.role == "Candidate FC", "CANDIDATE_FC", "DC")
dcs["status"] = np.where(dcs.node_type == "DC", "active", "candidate")
dcs["sfs_enabled"] = False
dcs["volume_class"] = None
dcs["market_id"] = None

N_STORES = 1450
share = markets.set_index("market_id").population ** 0.97
alloc = np.floor(share / share.sum() * N_STORES).astype(int)
alloc[alloc.index.str.startswith("M")] = alloc[alloc.index.str.startswith("M")].clip(lower=1)
rem = N_STORES - alloc.sum()
alloc[(share / share.sum() * N_STORES - alloc).sort_values(ascending=False).index[:max(rem, 0)]] += 1

store_rows, sid = [], 1
mk_name = markets.set_index("market_id").market_name.to_dict()
for mid, k in alloc.items():
    if k <= 0:
        continue
    pool = pts[pts.src_market == mid]
    pick = pool.sample(n=k, weights=pool.ecom_w, random_state=int(rng.integers(10**9)), replace=len(pool) < k)
    for p in pick.itertuples():
        store_rows.append((f"S{sid:04d}", f"Store {mk_name[mid].replace('Rest of ', '')} #{sid:04d}",
                           mk_name[mid], p.state, round(p.lat, 5), round(p.lon, 5), mid))
        sid += 1
stores = pd.DataFrame(store_rows, columns=["node_id", "node_name", "city", "state", "lat", "lon", "market_id"])
vol = rng.uniform(0, 1, len(stores))
stores["volume_class"] = np.select([vol > 0.75, vol > 0.35], ["A", "B"], "C")
stores["ship_capacity_day"] = stores.volume_class.map({"A": 55, "B": 40, "C": 28})
p_sfs = stores.volume_class.map({"A": 0.92, "B": 0.72, "C": 0.5})
stores["sfs_enabled"] = rng.uniform(0, 1, len(stores)) < p_sfs
stores["role"] = "Store (SFS)"
stores["node_type"] = "STORE"
stores["status"] = "active"
stores["opened_year"] = rng.integers(1999, 2026, len(stores))
nodes = pd.concat([dcs, stores], ignore_index=True)
nodes["region"] = nodes.state.map(CENSUS_REGION)
nodes["pick_pack_cost"] = np.where(nodes.node_type == "STORE", 4.20, 1.85)
nodes["handling_days"] = np.where(nodes.node_type == "STORE", 1, 0)
print(nodes.groupby("node_type").agg(n=("node_id", "count"), cap=("ship_capacity_day", "sum")))
print("SFS-enabled stores:", int(stores.sfs_enabled.sum()))

# COMMAND ----------

# MAGIC %md ## Rate card & lanes (cell × node × mode), pruned by service reach

# COMMAND ----------

rate_card = pd.DataFrame({
    "zone": [2, 3, 4, 5, 6, 7, 8],
    "min_miles": [0, 151, 301, 601, 1001, 1401, 1801],
    "max_miles": [150, 300, 600, 1000, 1400, 1800, 9999],
    "ground_cost": [6.40, 6.90, 7.50, 8.30, 9.00, 9.60, 10.40],
    "ground_days": [1, 2, 3, 3, 4, 4, 5],
    "air2_cost": [10.40, 11.90, 14.00, 16.30, 18.50, 20.60, 23.40],
    "air2_days": [2, 2, 2, 2, 2, 2, 2],
})

def haversine_mi(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * np.arcsin(np.sqrt(a))

def zone_of(mi):
    return np.searchsorted(rate_card.max_miles.values, mi) + 2

rc = rate_card.set_index("zone")
clat, clon = cells.lat.values, cells.lon.values
lane_parts = []

fc = nodes[nodes.node_type != "STORE"].reset_index(drop=True)
D = haversine_mi(clat[:, None], clon[:, None], fc.lat.values[None, :], fc.lon.values[None, :])
ci, ni = np.meshgrid(np.arange(len(cells)), np.arange(len(fc)), indexing="ij")
base = pd.DataFrame({"cell_id": cells.cell_id.values[ci.ravel()], "node_id": fc.node_id.values[ni.ravel()],
                     "distance_mi": D.ravel()})
base["zone"] = zone_of(base.distance_mi.values)
lane_parts.append(base.assign(mode="GROUND", transit_days=base.zone.map(rc.ground_days), ship_cost=base.zone.map(rc.ground_cost)))
lane_parts.append(base.assign(mode="AIR2", transit_days=base.zone.map(rc.air2_days), ship_cost=base.zone.map(rc.air2_cost)))

K, MAX_SFS_MI = 10, 300
st = nodes[nodes.node_type == "STORE"].reset_index(drop=True)
for s in range(0, len(cells), 2000):
    Ds = haversine_mi(clat[s:s+2000, None], clon[s:s+2000, None], st.lat.values[None, :], st.lon.values[None, :])
    idx = np.argsort(Ds, axis=1)[:, :K]
    dk = np.take_along_axis(Ds, idx, axis=1)
    keep = dk <= MAX_SFS_MI
    rows = np.repeat(np.arange(s, s + len(Ds)), K)[keep.ravel()]
    part = pd.DataFrame({"cell_id": cells.cell_id.values[rows], "node_id": st.node_id.values[idx.ravel()[keep.ravel()]],
                         "distance_mi": dk.ravel()[keep.ravel()]})
    part["zone"] = zone_of(part.distance_mi.values)
    lane_parts.append(part.assign(mode="GROUND", transit_days=part.zone.map(rc.ground_days), ship_cost=part.zone.map(rc.ground_cost)))

lanes = pd.concat(lane_parts, ignore_index=True)
hd = nodes.set_index("node_id").handling_days
lanes["delivery_days"] = lanes.transit_days + lanes.node_id.map(hd)
lanes["distance_mi"] = lanes.distance_mi.round(1)
print(f"{len(lanes):,} lanes ({len(cells):,} cells × {len(fc)} DC/FC × 2 modes + ≤{K} nearest stores ≤{MAX_SFS_MI} mi)")

# COMMAND ----------

# MAGIC %md ## Two years of e-com order history by market

# COMMAND ----------

end = pd.Timestamp("2026-11-15")
days = pd.date_range(end - pd.Timedelta(days=729), end, freq="D")
t = np.arange(len(days)) / 365.0
dow = np.array([1.08, 1.02, 0.98, 0.96, 0.95, 0.94, 1.07])[days.dayofweek]  # Mon..Sun
doy = days.dayofyear.values
season = 1 + 0.10 * np.cos(2 * np.pi * (doy - 350) / 365)
event = np.ones(len(days))
for y in (2025, 2026):
    for a, b, lift in [(f"{y}-03-08", f"{y}-03-28", 1.45), (f"{y}-09-06", f"{y}-09-26", 1.30),   # spring/fall sale events
                       (f"{y}-11-15", f"{y}-12-20", 1.35), (f"{y}-01-02", f"{y}-01-25", 0.88)]:
        event[(days >= a) & (days <= b)] *= lift
    nov1 = pd.Timestamp(f"{y}-11-01")
    bf = nov1 + pd.Timedelta(days=(3 - nov1.weekday()) % 7 + 22)  # day after 4th Thursday
    event[(days >= bf) & (days <= bf + pd.Timedelta(days=3))] *= 2.1
shape = (1.09 ** t) * dow * season * event
shape = shape / shape[-365:].mean()

hist = []
for m in markets.itertuples():
    noise = rng.lognormal(0, 0.06, len(days))
    orders = m.ecom_orders_day * shape * noise
    aov = 58.0 * rng.uniform(0.92, 1.08)
    hist.append(pd.DataFrame({"order_date": days.date, "market_id": m.market_id, "orders": np.round(orders).astype(int),
                              "units": np.round(orders * 2.6).astype(int), "revenue": np.round(orders * aov, 2)}))
hist = pd.concat(hist, ignore_index=True)

# COMMAND ----------

# MAGIC %md ## Write governed Delta tables

# COMMAND ----------

def save(pdf, name, comment):
    spark.createDataFrame(pdf).write.mode("overwrite").option("overwriteSchema", "true").saveAsTable(f"{FQ}.{name}")
    spark.sql(f"COMMENT ON TABLE {FQ}.{name} IS '{comment}'")

save(markets[["market_id", "market_name", "market_type", "state", "region", "lat", "lon", "population", "ecom_orders_day",
              "n_cells", "demand_rank", "metro_rank"]], "markets",
     "Demand markets (metros + rest-of-state). demand_rank orders markets by baseline e-com orders/day; service tiers use metro_rank. Synthetic.")
save(nodes[["node_id", "node_name", "node_type", "role", "status", "city", "state", "region", "market_id", "lat", "lon",
            "ship_capacity_day", "pick_pack_cost", "handling_days", "sfs_enabled", "volume_class", "opened_year"]], "nodes",
     "Fulfillment nodes: DC (distribution centers), STORE (ship-from-store capable stores), CANDIDATE_FC (what-if sites). Capacity = e-com orders/day. Synthetic.")
save(cells.drop(columns=["boundary_geojson"]), "demand_cells",
     "Baseline e-com demand at H3 resolution 5 (res 4 where sparse; solve grain), rolled up from demand_pixels. ecom_orders_day = average daily orders, trailing 52 weeks. Synthetic.")
save(cells[["cell_id", "boundary_geojson"]], "cell_boundaries", "H3 res-5 cell polygons (GeoJSON) for mapping.")
save(rate_card, "rate_card", "Parcel rate card by zone: ground and 2-day air cost per order and transit days. Illustrative.")
save(lanes[["cell_id", "node_id", "mode", "distance_mi", "zone", "transit_days", "delivery_days", "ship_cost"]], "lanes",
     "Feasible fulfillment arcs: demand cell x node x mode with delivery days (handling + transit) and ship cost per order.")
save(hist, "ecom_orders_daily", "Daily e-com orders, units, revenue by market for 2 years (seasonality, spring/fall sale events, holiday). Synthetic.")
spark.sql(f"COMMENT ON TABLE {FQ}.demand_pixels IS 'Pixel-level e-com demand at H3 resolution 7 (~5 km2). Synthetic.'")

for tname in ["markets", "nodes", "demand_pixels", "demand_cells", "rate_card", "lanes", "ecom_orders_daily"]:
    print(f"{tname:20s} {spark.table(f'{FQ}.{tname}').count():>12,}")
