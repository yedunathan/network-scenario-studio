"""Network scenario engine — fulfillment-flow LP solved with HiGHS.

Decision: how many orders/day each demand cell receives from each node (DC ground,
DC 2-day air, ship-from-store), subject to node capacity and SFS assortment limits.

    min  Σ x_a · (ship_a + pick_a + late_penalty · max(0, days_a − target_c))  +  Σ u_c · unmet_penalty
    s.t. Σ_a∈c x_a + u_c = demand_c                    (every cell's demand served or flagged unmet)
         Σ_a∈n x_a ≤ capacity_n                         (DC / FC / store ship capacity)
         Σ_a∈c, store x_a ≤ sfs_max_share · demand_c    (only part of the assortment is in-store)

Pure pandas/numpy + highspy so the same module runs in a Databricks job, a Spark
applyInPandas task, or the app backend. Swap the solve() call for gurobipy to run
the same model on Gurobi.
"""
from __future__ import annotations

import time
import numpy as np
import pandas as pd

DEFAULTS = {
    "tier1_markets": 0,          # top-N metros (by e-com demand) on the faster service tier
    "tier1_target_days": 2,
    "tier2_target_days": 3,
    "ecom_multiplier": 1.0,
    "market_multipliers": {},    # {market_id: multiplier} on top of ecom_multiplier
    "sfs_enabled": True,
    "sfs_capacity_multiplier": 1.0,
    "sfs_market_caps": {},       # {market_id: multiplier} e.g. SFS constraint in a top market
    "sfs_max_share": 0.60,       # share of a cell's orders whose full basket is available in-store
    "dc_capacity_multiplier": 1.0,
    "nodes_on": [],              # candidate FCs to switch on
    "nodes_off": [],             # DCs / FCs to switch off
    "air_enabled": True,
    "air_cost_multiplier": 1.0,
    "dc_pick_cost": 1.85,
    "store_pick_cost": 4.20,
    "late_penalty": 12.0,        # $ per order per day beyond the service target
    "solver": "auto",            # HiGHS algorithm: auto (simplex unstressed, ipm under stress) | simplex | ipm
    "max_dc_ground_arcs": 6,     # lane pruning: ground from the N nearest active DC/FCs per cell
    "max_dc_air_arcs": 3,        # 2-day air from the N nearest active DC/FCs, only where ground > 2 days
    "unmet_penalty": 40.0,       # $ per order with no capacity (backlog / 3PL overflow)
}

SOURCE_LABEL = {"DC_GROUND": "DC ground", "DC_AIR2": "DC 2-day air", "SFS": "Ship-from-store", "UNMET": "Capacity shortfall"}


def resolve_params(params: dict | None) -> dict:
    p = {**DEFAULTS, **(params or {})}
    for k in ("market_multipliers", "sfs_market_caps"):
        p[k] = dict(p.get(k) or {})
    for k in ("nodes_on", "nodes_off"):
        p[k] = list(p.get(k) or [])
    return p


def _solve_lp(cost, n_cells, n_nodes, arc_cell, arc_node, arc_store, demand, cap, sfs_share, solver="ipm"):
    import highspy

    n_arcs = len(arc_cell)
    n_cols = n_arcs + n_cells
    # Column-wise sparse matrix: arc → [demand row, capacity row, (sfs row)]; unmet → [demand row]
    nnz_arc = 2 + arc_store.astype(np.int64)
    starts = np.zeros(n_cols + 1, dtype=np.int64)
    starts[1:n_arcs + 1] = np.cumsum(nnz_arc)
    starts[n_arcs + 1:] = starts[n_arcs] + np.arange(1, n_cells + 1)
    index = np.empty(starts[-1], dtype=np.int32)
    pos = starts[:n_arcs]
    index[pos] = arc_cell
    index[pos + 1] = n_cells + arc_node
    sp = pos[arc_store] + 2
    index[sp] = n_cells + n_nodes + arc_cell[arc_store]
    index[starts[n_arcs]:] = np.arange(n_cells)
    value = np.ones(starts[-1], dtype=np.float64)

    inf = highspy.kHighsInf
    lp = highspy.HighsLp()
    lp.num_col_ = n_cols
    lp.num_row_ = 2 * n_cells + n_nodes
    lp.col_cost_ = np.asarray(cost, dtype=np.float64)
    lp.col_lower_ = np.zeros(n_cols)
    lp.col_upper_ = np.full(n_cols, inf)
    lp.row_lower_ = np.concatenate([demand, np.full(n_nodes, -inf), np.full(n_cells, -inf)])
    lp.row_upper_ = np.concatenate([demand, cap, sfs_share * demand])
    lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
    lp.a_matrix_.num_col_ = n_cols
    lp.a_matrix_.num_row_ = lp.num_row_
    lp.a_matrix_.start_ = starts.astype(np.int32)
    lp.a_matrix_.index_ = index
    lp.a_matrix_.value_ = value

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("solver", solver)
    h.setOptionValue("threads", 0)
    h.passModel(lp)
    h.run()
    status = h.modelStatusToString(h.getModelStatus())
    x = np.asarray(h.getSolution().col_value)
    obj = h.getInfo().objective_function_value
    return x, status, obj


def solve_scenario(cells: pd.DataFrame, nodes: pd.DataFrame, lanes: pd.DataFrame, markets: pd.DataFrame,
                   params: dict | None = None) -> dict:
    """Return dict with kpis (dict) and DataFrames: nodes, markets, flows, lane_flows, cells."""
    t0 = time.time()
    p = resolve_params(params)

    # ---- demand & service targets -------------------------------------------------------
    c = cells[["cell_id", "market_id", "ecom_orders_day"]].copy()
    mult = c.market_id.map(p["market_multipliers"]).fillna(1.0).astype(float)
    c["demand"] = c.ecom_orders_day * float(p["ecom_multiplier"]) * mult
    mk = markets[["market_id", "market_name", "market_type", "metro_rank", "region"]].copy()
    rank = pd.to_numeric(mk.metro_rank, errors="coerce")
    mk["tier"] = np.where(rank <= int(p["tier1_markets"]), 1, 2)
    mk["target_days"] = np.where(mk.tier == 1, p["tier1_target_days"], p["tier2_target_days"])
    c = c.merge(mk[["market_id", "tier", "target_days"]], on="market_id", how="left")
    c["tier"] = c.tier.fillna(2).astype(int)
    c["target_days"] = c.target_days.fillna(p["tier2_target_days"]).astype(float)
    c = c[c.demand > 0].reset_index(drop=True)
    c["ci"] = np.arange(len(c))

    # ---- active nodes & capacity --------------------------------------------------------
    n = nodes[["node_id", "node_name", "node_type", "market_id", "region", "state", "ship_capacity_day", "sfs_enabled",
               "status"]].copy()
    is_store = n.node_type == "STORE"
    active = np.where(is_store, n.sfs_enabled.astype(bool) & bool(p["sfs_enabled"]),
                      ((n.status == "active") | n.node_id.isin(p["nodes_on"])) & ~n.node_id.isin(p["nodes_off"]))
    n["active"] = active
    cap = n.ship_capacity_day.astype(float).values.copy()
    cap = np.where(is_store, cap * float(p["sfs_capacity_multiplier"]), cap * float(p["dc_capacity_multiplier"]))
    mcap = n.market_id.map(p["sfs_market_caps"]).fillna(1.0).astype(float).values
    cap = np.where(is_store, cap * mcap, cap)
    n["capacity"] = np.where(active, cap, 0.0)
    na = n[n.active].reset_index(drop=True)
    na["ni"] = np.arange(len(na))

    # ---- arcs ---------------------------------------------------------------------------
    a = lanes[["cell_id", "node_id", "mode", "delivery_days", "ship_cost", "zone", "distance_mi"]].merge(
        c[["cell_id", "ci", "target_days"]], on="cell_id").merge(na[["node_id", "ni", "node_type"]], on="node_id")
    if not p["air_enabled"]:
        a = a[a["mode"] != "AIR2"]
    a["is_store"] = a.node_type == "STORE"
    # prune dominated DC lanes: far DCs (capacity spill kept via N nearest) and air where ground already ≤ 2 days
    dcm = ~a.is_store
    a["rk"] = a[dcm].groupby(["ci", "mode"]).distance_mi.rank(method="first")
    gd = a[dcm & (a["mode"] == "GROUND")].set_index(["ci", "node_id"]).delivery_days
    air_gd = pd.Series(list(zip(a.ci, a.node_id)), index=a.index).map(gd)
    keep = a.is_store | ((a["mode"] == "GROUND") & (a.rk <= int(p["max_dc_ground_arcs"]))) | \
        ((a["mode"] == "AIR2") & (a.rk <= int(p["max_dc_air_arcs"])) & (air_gd > 2))
    a = a[keep].reset_index(drop=True)
    a["ship"] = np.where(a["mode"] == "AIR2", a.ship_cost * float(p["air_cost_multiplier"]), a.ship_cost)
    a["pick"] = np.where(a.is_store, float(p["store_pick_cost"]), float(p["dc_pick_cost"]))
    a["days_late"] = np.maximum(0, a.delivery_days - a.target_days)
    a["source"] = np.where(a.is_store, "SFS", np.where(a["mode"] == "AIR2", "DC_AIR2", "DC_GROUND"))
    cost = (a.ship + a.pick + float(p["late_penalty"]) * a.days_late).values
    cost_all = np.concatenate([cost, np.full(len(c), float(p["unmet_penalty"]))])

    solver = p["solver"]
    if solver == "auto":  # simplex is fastest when capacity is slack; interior point when it binds
        tight = c.demand.sum() > 1.10 * na.capacity[na.node_type != "STORE"].sum()
        solver = "ipm" if tight else "simplex"
    x, status, obj = _solve_lp(cost_all, len(c), len(na), a.ci.values.astype(np.int32), a.ni.values.astype(np.int32),
                               a.is_store.values, c.demand.values, na.capacity.values,
                               np.full(len(c), float(p["sfs_max_share"])), solver)
    solve_s = time.time() - t0
    a["orders"] = x[:len(a)]
    c["unmet"] = x[len(a):]
    f = a[a.orders > 1e-6].copy()
    f["ship_total"] = f.orders * f.ship
    f["pick_total"] = f.orders * f.pick
    f["day_orders"] = f.orders * f.delivery_days
    f["two_day"] = np.where(f.delivery_days <= 2, f.orders, 0.0)
    f["on_target"] = np.where(f.delivery_days <= f.target_days, f.orders, 0.0)

    # ---- per-cell results ---------------------------------------------------------------
    g = f.groupby("ci")
    cr = pd.DataFrame({"served": g.orders.sum(), "ship": g.ship_total.sum(), "pick": g.pick_total.sum(),
                       "day_orders": g.day_orders.sum(), "two_day": g.two_day.sum(), "on_target": g.on_target.sum(),
                       "sfs": f[f.source == "SFS"].groupby("ci").orders.sum(),
                       "air": f[f.source == "DC_AIR2"].groupby("ci").orders.sum()}).reindex(c.ci).fillna(0.0)
    top = f.sort_values("orders", ascending=False).drop_duplicates("ci").set_index("ci")
    cells_out = c[["cell_id", "market_id", "tier", "target_days", "demand", "unmet"]].copy()
    cells_out["served"] = cr.served.values
    cells_out["primary_node_id"] = cells_out.index.map(top.node_id)
    cells_out["primary_source"] = cells_out.index.map(top.source)
    srv = cells_out.served.replace(0, np.nan)
    cells_out["avg_days"] = (cr.day_orders.values / srv).round(2)
    cells_out["cost_per_order"] = ((cr.ship.values + cr.pick.values) / srv).round(2)
    cells_out["two_day_pct"] = (cr.two_day.values / cells_out.demand).round(4)
    cells_out["on_target_pct"] = (cr.on_target.values / cells_out.demand).round(4)
    cells_out["sfs_share"] = (cr.sfs.values / srv).round(4)
    cells_out["air_share"] = (cr.air.values / srv).round(4)

    # 2-day reach (network capability, ignoring capacity): DC/FC ground only, and incl. ship-from-store
    reach = a[(a["mode"] == "GROUND") & ~a.is_store & (a.delivery_days <= 2)].ci.unique()
    reach_sfs = a[(a["mode"] == "GROUND") & (a.delivery_days <= 2)].ci.unique()
    cells_out["two_day_reach"] = np.isin(c.ci.values, reach)

    # ---- per-market ---------------------------------------------------------------------
    cm = cells_out.assign(ship=cr.ship.values, pick=cr.pick.values, day_orders=cr.day_orders.values,
                          two_day=cr.two_day.values, on_target=cr.on_target.values, sfs=cr.sfs.values, air=cr.air.values,
                          reach_d=np.where(cells_out.two_day_reach, cells_out.demand, 0.0))
    m = cm.groupby("market_id").agg(demand=("demand", "sum"), served=("served", "sum"), unmet=("unmet", "sum"),
                                    ship=("ship", "sum"), pick=("pick", "sum"), day_orders=("day_orders", "sum"),
                                    two_day=("two_day", "sum"), on_target=("on_target", "sum"), sfs=("sfs", "sum"),
                                    air=("air", "sum"), reach_d=("reach_d", "sum")).reset_index()
    m = m.merge(mk, on="market_id", how="left")
    ms = m.served.replace(0, np.nan)
    markets_out = pd.DataFrame({
        "market_id": m.market_id, "market_name": m.market_name, "market_type": m.market_type, "region": m.region,
        "tier": m.tier.fillna(2).astype(int), "target_days": m.target_days.fillna(p["tier2_target_days"]),
        "demand": m.demand.round(1), "served": m.served.round(1), "unmet": m.unmet.round(1),
        "ops_cost": (m.ship + m.pick).round(2), "cost_per_order": ((m.ship + m.pick) / ms).round(3),
        "avg_days": (m.day_orders / ms).round(3), "two_day_pct": (m.two_day / m.demand).round(4),
        "on_target_pct": (m.on_target / m.demand).round(4), "two_day_reach_pct": (m.reach_d / m.demand).round(4),
        "sfs_share": (m.sfs / ms).round(4), "air_share": (m.air / ms).round(4)})

    # ---- per-node -----------------------------------------------------------------------
    gn = f.groupby("node_id")
    nr = pd.DataFrame({"orders": gn.orders.sum(), "ship_cost": gn.ship_total.sum(), "pick_cost": gn.pick_total.sum(),
                       "two_day_orders": gn.two_day.sum(), "air_orders": f[f.source == "DC_AIR2"].groupby("node_id").orders.sum()})
    nodes_out = n[["node_id", "node_name", "node_type", "region", "state", "market_id", "active", "capacity"]].merge(
        nr, left_on="node_id", right_index=True, how="left").fillna({"orders": 0.0, "ship_cost": 0.0, "pick_cost": 0.0,
                                                                     "two_day_orders": 0.0, "air_orders": 0.0})
    nodes_out["utilization"] = np.where(nodes_out.capacity > 0, nodes_out.orders / nodes_out.capacity.replace(0, np.nan), np.nan)
    nodes_out["utilization"] = nodes_out.utilization.round(4)
    for k in ("orders", "ship_cost", "pick_cost", "two_day_orders", "air_orders", "capacity"):
        nodes_out[k] = nodes_out[k].astype(float).round(2)

    # ---- flows (Sankey) & node→market lanes ---------------------------------------------
    nname = n.set_index("node_id").node_name
    nreg = n.set_index("node_id").region
    f["origin"] = np.where(f.is_store, "Stores · " + f.node_id.map(nreg).fillna(""), f.node_id.map(nname))
    f["tier"] = f.ci.map(c.tier)
    flows = f.groupby(["source", "origin", "tier"]).orders.sum().reset_index()
    um = c.groupby("tier").unmet.sum().reset_index().assign(source="UNMET", origin="Capacity shortfall")
    flows = pd.concat([flows, um[um.unmet > 1e-6].rename(columns={"unmet": "orders"})], ignore_index=True)
    flows["source_label"] = flows.source.map(SOURCE_LABEL)
    flows["orders"] = flows.orders.round(1)

    f["market_id"] = f.ci.map(c.market_id)
    lane_flows = f.groupby(["node_id", "market_id", "source"]).agg(orders=("orders", "sum"),
                                                                     avg_days=("delivery_days", "mean")).reset_index()
    lane_flows["orders"] = lane_flows.orders.round(1)

    # ---- KPIs ---------------------------------------------------------------------------
    D = c.demand.sum()
    S = f.orders.sum()
    ship, pick = f.ship_total.sum(), f.pick_total.sum()
    t1 = c.tier == 1
    t1_two = f[f.tier == 1].two_day.sum()
    dcn = nodes_out[(nodes_out.node_type != "STORE") & nodes_out.active]
    stn = nodes_out[(nodes_out.node_type == "STORE") & nodes_out.active]
    kpis = {
        "status": status, "solver": solver, "solve_seconds": round(solve_s, 2), "objective": round(float(obj), 2),
        "n_cells": int(len(c)), "n_arcs": int(len(a)), "n_active_nodes": int(len(na)),
        "demand_orders": round(D, 1), "served_orders": round(S, 1), "unmet_orders": round(float(c.unmet.sum()), 1),
        "ship_cost": round(ship, 2), "pick_cost": round(pick, 2), "ops_cost_day": round(ship + pick, 2),
        "ops_cost_annual": round((ship + pick) * 365, 0), "cost_per_order": round((ship + pick) / S, 4) if S else None,
        "two_day_pct": round(f.two_day.sum() / D, 4), "on_target_pct": round(f.on_target.sum() / D, 4),
        "two_day_reach_pct": round(float(c.demand[np.isin(c.ci, reach)].sum() / D), 4),
        "two_day_reach_sfs_pct": round(float(c.demand[np.isin(c.ci, reach_sfs)].sum() / D), 4),
        "tier1_demand_share": round(float(c.demand[t1].sum() / D), 4),
        "tier1_two_day_pct": round(float(t1_two / c.demand[t1].sum()), 4) if t1.any() else None,
        "avg_days": round(f.day_orders.sum() / S, 3) if S else None,
        "dc_ground_share": round(f[f.source == "DC_GROUND"].orders.sum() / S, 4),
        "air_share": round(f[f.source == "DC_AIR2"].orders.sum() / S, 4),
        "sfs_share": round(f[f.source == "SFS"].orders.sum() / S, 4),
        "dc_utilization": round(dcn.orders.sum() / dcn.capacity.sum(), 4) if len(dcn) else None,
        "sfs_utilization": round(stn.orders.sum() / stn.capacity.sum(), 4) if len(stn) else None,
        "stores_shipping": int((stn.orders > 0.5).sum()),
        "nodes_at_capacity": int((nodes_out.utilization >= 0.98).sum()),
    }
    return {"kpis": kpis, "params": p, "nodes": nodes_out, "markets": markets_out, "flows": flows,
            "lane_flows": lane_flows, "cells": cells_out}
