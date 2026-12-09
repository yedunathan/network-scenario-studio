# Network Scenario Studio

A supply-chain network scenario app on Databricks. It plans the e-commerce fulfillment flow (DC ground, 2-day air, ship-from-store) for a national retailer under different service policies and stress tests. A linear program solved with the open-source [HiGHS](https://highs.dev) solver picks the flows, and Spark runs the sensitivity sweeps in parallel.

All data is **synthetic**. The notebooks in `src/` generate it from scratch.

## What's inside

| Path | What it is |
|---|---|
| `src/01_build_network_data.py` | Builds the network and demand inputs as Delta tables: markets, DCs, stores and candidate FCs, H3 pixel demand (res 7) rolled up to solve cells (res 5/4), the parcel rate card, lanes and 2 years of daily e-com orders |
| `src/02_run_scenarios.py` | Solves the standard scenarios (baseline, differentiated 2-day service, e-com / ship-from-store / combined stress, new-FC option) plus sweeps, using Spark `applyInPandas` |
| `src/03_omnichannel_recovery.py` | Demo: recovers out-of-stock demand through an alternative store or ship-from-store |
| `src/04_run_sweep.py` | On-demand sensitivity sweep, launched from the app |
| `src/netopt_core.py` | Shared LP engine used by both the jobs and the app (`scripts/sync_core.sh` copies it into `app/`) |
| `app/` | FastAPI backend + vanilla JS front end (ECharts, Leaflet, h3-js): Network, Studio, Compare, Registry, Sensitivity and How it works pages, with an embedded Genie chat |
| `app/registry.py` | Scenario registry in Lakebase Postgres (scenarios, runs, audit trail, decisions) |
| `genie/build_space.py` | Builds the Genie space as code: tables, instructions, example SQL and benchmarks |
| `sql/genie_views.sql` | Views that Genie queries, including registry history synced from Lakebase |
| `ref/` | Reference inputs: US metros, states and state boundaries (GeoJSON) |
| `resources/` | Declarative Automation Bundle resources: the app, the weekly build job (paused by default) and the sweep job |

## Prerequisites

- A Databricks workspace with Unity Catalog, serverless compute, a SQL warehouse, Databricks Apps, Lakebase and Genie enabled
- A recent Databricks CLI authenticated to the workspace (`databricks auth login --profile <name>`)
- A Foundation Model serving endpoint for the AI scenario builder and readouts (`databricks-claude-sonnet-5-5` by default; change it in `resources/app.yml`)

## Setup

The defaults are catalog `main` and schema `netopt`. To use different names, change them in `databricks.yml`, `app/app.yaml`, `resources/app.yml`, `genie/build_space.py` and `sql/genie_views.sql`.

1. **Create the schema and volume, then upload the reference files**

   ```sh
   databricks schemas create netopt main
   databricks volumes create main netopt raw MANAGED
   databricks fs cp -r ref dbfs:/Volumes/main/netopt/raw/ref
   ```

2. **Create a Lakebase project** named `netopt`. Then put its endpoint host in `PGHOST` in `app/app.yaml`.

3. **Deploy the jobs and build the data.**

   ```sh
   databricks bundle deploy --var warehouse_id=<warehouse-id> --var genie_space_id=<any-placeholder>
   databricks bundle run netopt_end_to_end
   ```

4. **Create the Genie views and the Genie space**

   ```sh
   # run sql/genie_views.sql in the SQL editor (registry views need step 6; skip them on the first pass)
   WAREHOUSE_ID=<warehouse-id> DATABRICKS_CONFIG_PROFILE=<profile> python3 genie/build_space.py
   ```

   The script validates every example SQL, creates the space, prints its `space_id` and writes `app/genie_meta.json`.

5. **Deploy and start the app**

   ```sh
   sh scripts/sync_core.sh
   databricks bundle deploy --var warehouse_id=<warehouse-id> --var genie_space_id=<space-id>
   databricks bundle run network_scenario_studio
   ```

   Then give the app's service principal `USE CATALOG` on `main`, and `USE SCHEMA`, `SELECT`, `MODIFY` and `READ VOLUME` on `main.netopt`. On startup, the app creates its registry schema in Lakebase and registers the standard scenarios.

6. **Optional: let Genie see registry decisions.** Set up Lakehouse Sync from the Lakebase registry schema to `main.netopt_registry`, then run the registry views in `sql/genie_views.sql`.

## Notes

- The weekly build job's schedule is **paused** by default. Unpause it in `resources/job.yml` if you want a scheduled refresh.
- When DC capacity binds, the solver switches from simplex to interior point and prunes dominated lanes. Worst-case solve time is about 15–20 seconds.
- `h3_toparent` on a STRING cell id returns a STRING.
- Spark Connect `toPandas()` sets `df.attrs`. Clear it before writing Parquet.
