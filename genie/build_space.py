"""Network Scenario Studio — Genie agent as code.

    python3 genie/build_space.py            # validate every SQL, then create or update the space
    python3 genie/build_space.py --dry-run  # validate + write genie/space.json only
"""
import hashlib, json, os, subprocess, sys

PROFILE, WH = os.environ.get("DATABRICKS_CONFIG_PROFILE", "DEFAULT"), os.environ["WAREHOUSE_ID"]
TITLE = "Network Scenario Studio · Ask the network"
DESC = ("Answers questions about the retail network scenarios: service policies, stress tests, "
        "sensitivity sweeps, DC / ship-from-store / 2-day-air flows, node utilization, cost per order, the Lakebase "
        "scenario registry & decisions, e-com order history, and the out-of-stock recovery demo.")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "space_id.txt")
U, R = "main.netopt", "main.netopt_registry"


def hid(*parts):  # deterministic 32-hex ids → stable diffs between updates
    return hashlib.md5("|".join(parts).encode()).hexdigest()


def col(name, desc=None, syn=None, match=False, exclude=False):
    c = {"column_name": name}
    if desc: c["description"] = [desc]
    if syn: c["synonyms"] = syn
    if match: c["enable_format_assistance"] = True; c["enable_entity_matching"] = True
    if exclude: c["exclude"] = True
    return c


PCT = "Fraction 0-1; multiply by 100 for %."
TABLES = {
    f"{U}.v_scenario_summary": [
        col("scenario_name", "Human name of the scenario.", ["scenario"], match=True),
        col("scenario_group", "Demo = curated storyline scenarios S00-S05; User = planner runs from the studio app; Sweep = sensitivity-sweep grid points.", match=True),
        col("decision_status", "Workflow state from the Lakebase registry: draft, shortlisted, proposed (to leadership), approved, rejected.", ["status", "decision"], match=True),
        col("sweep_id", "Sweep the scenario belongs to: SW_FRONTIER (cost-vs-speed frontier), SW_STRESS (e-com x SFS capacity grid), SW_FC (candidate FC enumeration), SWU_* (planner-launched sweeps)."),
        col("tier1_markets", "Number of top metros (by e-com demand) on the fast promise.", ["markets on 2-day", "top N markets"]),
        col("ecom_multiplier", "E-com demand vs today's baseline (1.5 = +50%).", ["demand multiplier", "e-com growth"]),
        col("sfs_market_caps", "JSON map market_id -> multiplier on store ship capacity, e.g. {\"M008\":0.5} halves Miami SFS capacity."),
        col("cost_per_order", "Fulfillment cost (ship + pick & pack) per order served, USD.", ["CPO", "cost per order", "fulfillment cost per order"]),
        col("cost_per_demanded_order", "Cost per demanded order incl. $40 per shortfall order. Use when shortfall_orders > 0.", ["landed cost per order"]),
        col("ops_cost_annual", "Annual fulfillment cost (ship + pick & pack), USD.", ["annual cost", "yearly fulfillment cost", "total cost"]),
        col("two_day_pct", "Share of demanded orders delivered in <= 2 days. " + PCT, ["2-day coverage", "2-day %", "two-day delivery"]),
        col("on_target_pct", "Share of orders delivered within their market's promise. " + PCT, ["on promise", "service level"]),
        col("two_day_reach_pct", "Network capability: share of demand within 2-day ground reach of an active DC/FC. " + PCT, ["2-day reach"]),
        col("sfs_share", "Share of served orders shipped from stores. " + PCT, ["ship-from-store share", "SFS %"]),
        col("air_share", "Share of served orders shipped 2-day air from DCs. " + PCT, ["air share", "expedite share"]),
        col("dc_ground_share", "Share of served orders shipped DC ground. " + PCT),
        col("dc_utilization", "DC/FC capacity used across active DCs. " + PCT),
        col("sfs_utilization", "Store ship capacity used across SFS-enabled stores. " + PCT),
        col("shortfall_orders", "Orders/day with no capacity to serve them.", ["unmet demand", "capacity shortfall", "backlog"]),
        col("lp_variables", "Decision variables in the LP after lane pruning."),
    ],
    f"{U}.v_scenario_market_results": [
        col("scenario_name", match=True), col("market_name", "Metro market or 'Rest of <state>'.", ["market", "metro", "city"], match=True),
        col("region", "US census region.", match=True), col("market_type", match=True),
        col("service_tier", "1 = on the fast (tier-1) promise, 2 = everyone else."),
        col("promise_days", "Delivery promise in days for this market in this scenario."),
        col("cost_per_order", "Fulfillment cost per order served in this market, USD.", ["CPO"]),
        col("two_day_pct", PCT, ["2-day coverage"]), col("sfs_share", PCT, ["ship-from-store share"]), col("air_share", PCT),
        col("demand_orders", "E-com orders per day.", ["orders", "volume"]),
    ],
    f"{U}.v_scenario_node_results": [
        col("scenario_name", match=True), col("node_name", "DC, candidate FC or store name.", ["DC", "facility", "warehouse"], match=True),
        col("node_type", "DC, CANDIDATE_FC or STORE.", match=True), col("role", match=True),
        col("utilization", "orders_day / capacity_orders_day. " + PCT, ["capacity used"]),
        col("orders_day", "E-com orders shipped per day from this node.", ["volume", "throughput"]),
    ],
    f"{U}.scenario_flows": [
        col("source_label", "Fulfillment mode: DC ground, DC 2-day air, Ship-from-store, Capacity shortfall.", ["mode", "channel"], match=True),
        col("origin", "DC name or 'Stores · <region>'.", match=True), col("tier", "Destination service tier (1 fast promise, 2 others)."),
        col("orders", "Orders per day on this flow."), col("source", exclude=True),
    ],
    f"{U}.markets": [col("market_name", match=True), col("region", match=True), col("market_type", match=True),
                     col("demand_rank", "1 = largest e-com market."), col("ecom_orders_day", "Baseline e-com orders/day.")],
    f"{U}.nodes": [col("node_name", match=True), col("node_type", match=True), col("role", match=True), col("region", match=True),
                   col("ship_capacity_day", "E-com ship capacity, orders/day."), col("sfs_enabled", "Store can ship-from-store.")],
    f"{U}.ecom_orders_daily": [col("orders", "E-com orders that day."), col("revenue", "USD."), col("order_date")],
    f"{U}.rate_card": [col("zone", "Parcel zone 2-8 by distance."), col("ground_days"), col("air2_cost")],
    f"{U}.oos_recovery_events": [
        col("recommended_option", "Alt-store pickup, Ship-from-store, Ship-from-DC or Let go (uneconomic).", match=True),
        col("category", match=True), col("intent", "Walk-in, BOPIS, Local e-com.", match=True), col("region", match=True),
        col("revenue_at_risk", "Revenue of the out-of-stock request, USD."),
        col("expected_recovered_revenue", "Expected revenue recovered with the recommendation.", ["recovered revenue"]),
        col("asis_recovered_revenue", "Revenue recovered today (~15% ad-hoc save rate).", ["as-is", "today"]),
    ],
    f"{R}.scenario_registry_current": [col("decision_status", match=True), col("scenario_name", match=True),
                                       col("notes", "Planner notes / rationale."), col("params_json", exclude=True)],
    f"{R}.scenario_decision_log": [col("action", "created, solved, decision, edited, registered, sweep_launched.", match=True),
                                   col("actor", "User email or 'engine'/'job'."), col("decision_to", match=True),
                                   col("detail_json", exclude=True)],
}

SUMMARY = f"{U}.v_scenario_summary"
JOINS = [
    (SUMMARY, "v_scenario_summary", f"{U}.v_scenario_market_results", "v_scenario_market_results", "scenario_id", "scenario_id", "ONE_TO_MANY"),
    (SUMMARY, "v_scenario_summary", f"{U}.v_scenario_node_results", "v_scenario_node_results", "scenario_id", "scenario_id", "ONE_TO_MANY"),
    (SUMMARY, "v_scenario_summary", f"{U}.scenario_flows", "scenario_flows", "scenario_id", "scenario_id", "ONE_TO_MANY"),
    (SUMMARY, "v_scenario_summary", f"{R}.scenario_decision_log", "scenario_decision_log", "scenario_id", "scenario_id", "ONE_TO_MANY"),
    (f"{U}.markets", "markets", f"{U}.ecom_orders_daily", "ecom_orders_daily", "market_id", "market_id", "ONE_TO_MANY"),
    (f"{U}.markets", "markets", f"{U}.oos_recovery_events", "oos_recovery_events", "market_id", "market_id", "ONE_TO_MANY"),
    (f"{U}.nodes", "nodes", f"{U}.oos_recovery_events", "oos_recovery_events", "node_id", "store_id", "ONE_TO_MANY"),
]

SNIPPETS = {
    "filters": [
        ("Demo storyline scenarios", "v_scenario_summary.scenario_group = 'Demo'", ["demo scenarios", "storyline"]),
        ("Fast-promise (tier-1) markets", "v_scenario_market_results.service_tier = 1", ["tier 1", "top markets"]),
        ("DCs and FCs only", "v_scenario_node_results.node_type <> 'STORE'", ["distribution centers", "DCs"]),
        ("Nodes at capacity", "v_scenario_node_results.utilization >= 0.98", ["maxed out", "bottlenecks"]),
        ("Open decisions", "v_scenario_summary.decision_status IN ('shortlisted', 'proposed')", ["pending decisions"]),
    ],
    "measures": [
        ("total_recovered_revenue", "Recovered revenue (recommended)", "SUM(oos_recovery_events.expected_recovered_revenue)", ["recovered"]),
        ("recovery_uplift", "Recovery uplift vs today", "SUM(oos_recovery_events.expected_recovered_revenue) - SUM(oos_recovery_events.asis_recovered_revenue)", ["uplift", "incremental recovery"]),
    ],
}

TEXT = """## PURPOSE
- Answer questions about the Network Scenario Studio: network scenarios solved with HiGHS, their KPIs, market and node results, flows, sweeps, the Lakebase scenario registry and decisions, and e-com order history.

## DISAMBIGUATION
- "baseline" or "today" = scenario_id S00_BASELINE; "differentiated service" or "top-25 on 2-day" = S01_DIFF_SERVICE; "e-com stress" = S02_STRESS_ECOM; "Miami SFS stress" = S03_STRESS_SFS; "combined stress" = S04_STRESS_COMBINED; "network option" or "new FC" = S05_NETWORK_OPTION.
- "SFS" means ship-from-store. "2-day coverage" means two_day_pct (delivered); "2-day reach" means two_day_reach_pct (capability).
- "cost" defaults to cost_per_order plus ops_cost_annual. Comparisons are against S00_BASELINE unless the user names another scenario.
- "What does <policy or scenario> cost" means its incremental cost vs S00_BASELINE: report the change in cost_per_order and ops_cost_annual, plus the absolute values.
- "frontier" = sweep_id SW_FRONTIER; "stress grid" = SW_STRESS; "candidate FCs" = SW_FC; planner sweeps start with SWU_.
- "decisions", "approved", "proposed to leadership" come from decision_status in v_scenario_summary or scenario_registry_current, and history from scenario_decision_log.

## DATA QUALITY NOTES
- Columns ending in _pct, _share, _utilization are fractions 0-1.
- cost_per_order excludes shortfall orders; when shortfall_orders > 0 also report cost_per_demanded_order.
- Candidate FC savings are variable cost only, before site fixed and opening costs.

## CONSTRAINTS
- Never sum KPIs across scenarios; each scenario is a separate what-if of the same network.
- Treat Sweep scenarios as analysis points, not decisions.

## Instructions you must follow when providing summaries
- Show cost per order in dollars with 2 decimals, annual cost in $M with 1 decimal, percentages with 1 decimal.
- Always name the scenarios compared.
- Never mention any retailer or brand name. Refer to stores by city and store number (node_id), e.g. "Miami store S0123"."""

Q = lambda s: s.strip()
EXAMPLES = [
    ("How do the demo scenarios compare on cost and 2-day service?",
     Q(f"""SELECT scenario_id, scenario_name, ROUND(cost_per_order, 2) AS cost_per_order, ROUND(ops_cost_annual / 1e6, 1) AS annual_cost_musd,
       ROUND(two_day_pct * 100, 1) AS two_day_pct, ROUND(sfs_share * 100, 1) AS sfs_pct, ROUND(air_share * 100, 1) AS air_pct,
       ROUND(dc_utilization * 100, 1) AS dc_util_pct, ROUND(shortfall_orders) AS shortfall_orders, decision_status
FROM {SUMMARY} WHERE scenario_group = 'Demo' ORDER BY scenario_id""")),
    ("What does the differentiated service policy cost versus the baseline?",
     Q(f"""WITH b AS (SELECT * FROM {SUMMARY} WHERE scenario_id = 'S00_BASELINE'),
     s AS (SELECT * FROM {SUMMARY} WHERE scenario_id = 'S01_DIFF_SERVICE')
SELECT s.scenario_name, ROUND(s.cost_per_order - b.cost_per_order, 2) AS delta_cost_per_order,
       ROUND((s.ops_cost_annual - b.ops_cost_annual) / 1e6, 1) AS delta_annual_cost_musd,
       ROUND((s.two_day_pct - b.two_day_pct) * 100, 1) AS delta_two_day_pts
FROM s CROSS JOIN b""")),
    ("What does a 2-day promise for the top 25 markets cost per year?",
     Q(f"""WITH b AS (SELECT * FROM {SUMMARY} WHERE scenario_id = 'S00_BASELINE'),
     s AS (SELECT * FROM {SUMMARY} WHERE scenario_group = 'Demo' AND tier1_markets = 25 AND ecom_multiplier = 1
           AND sfs_market_caps = '{{}}' AND tier1_promise_days = 2)
SELECT s.scenario_name, ROUND((s.ops_cost_annual - b.ops_cost_annual) / 1e6, 1) AS incremental_annual_cost_musd,
       ROUND(s.cost_per_order - b.cost_per_order, 2) AS incremental_cost_per_order,
       ROUND(b.ops_cost_annual / 1e6, 1) AS baseline_annual_cost_musd, ROUND(s.ops_cost_annual / 1e6, 1) AS policy_annual_cost_musd,
       ROUND(b.two_day_pct * 100, 1) AS baseline_two_day_pct, ROUND(s.two_day_pct * 100, 1) AS policy_two_day_pct
FROM s CROSS JOIN b""")),
    ("Which markets got more expensive under the Miami SFS stress compared with the differentiated service scenario?",
     Q(f"""SELECT a.market_name, ROUND(r.cost_per_order, 2) AS cost_before, ROUND(a.cost_per_order, 2) AS cost_after,
       ROUND(a.cost_per_order - r.cost_per_order, 2) AS delta_cost_per_order, ROUND(r.sfs_share * 100, 1) AS sfs_pct_before,
       ROUND(a.sfs_share * 100, 1) AS sfs_pct_after, ROUND(a.air_share * 100, 1) AS air_pct_after
FROM {U}.v_scenario_market_results a JOIN {U}.v_scenario_market_results r
  ON a.market_id = r.market_id AND r.scenario_id = 'S01_DIFF_SERVICE'
WHERE a.scenario_id = 'S03_STRESS_SFS' AND ABS(a.cost_per_order - r.cost_per_order) > 0.01
ORDER BY delta_cost_per_order DESC LIMIT 10""")),
    ("Which DCs are at capacity under the e-com +50% stress?",
     Q(f"""SELECT node_name, role, ROUND(orders_day) AS orders_day, ROUND(capacity_orders_day) AS capacity, ROUND(utilization * 100, 1) AS utilization_pct
FROM {U}.v_scenario_node_results WHERE scenario_id = 'S02_STRESS_ECOM' AND node_type <> 'STORE' AND active
ORDER BY utilization DESC""")),
    ("Show the cost versus speed frontier",
     Q(f"""SELECT tier1_markets, ROUND(two_day_pct * 100, 1) AS two_day_pct, ROUND(cost_per_order, 2) AS cost_per_order,
       ROUND(ops_cost_annual / 1e6, 1) AS annual_cost_musd, ROUND(sfs_share * 100, 1) AS sfs_pct, ROUND(air_share * 100, 1) AS air_pct
FROM {SUMMARY} WHERE sweep_id = 'SW_FRONTIER' ORDER BY tier1_markets""")),
    ("At what e-com growth does the network start running out of capacity?",
     Q(f"""SELECT ecom_multiplier, sfs_capacity_multiplier, ROUND(cost_per_demanded_order, 2) AS cost_per_demanded_order,
       ROUND(on_target_pct * 100, 1) AS on_promise_pct, ROUND(shortfall_orders) AS shortfall_orders, ROUND(sfs_utilization * 100, 1) AS sfs_util_pct
FROM {SUMMARY} WHERE sweep_id = 'SW_STRESS' ORDER BY ecom_multiplier, sfs_capacity_multiplier""")),
    ("How is the network fulfilled in the combined stress scenario?",
     Q(f"""SELECT source_label, CASE WHEN tier = 1 THEN 'Tier 1 (fast promise)' ELSE 'Tier 2' END AS destination_tier,
       ROUND(SUM(orders)) AS orders_day
FROM {U}.scenario_flows WHERE scenario_id = 'S04_STRESS_COMBINED' GROUP BY 1, 2 ORDER BY orders_day DESC""")),
    ("Which scenarios are proposed to leadership and who moved them?",
     Q(f"""SELECT r.scenario_id, r.scenario_name, r.decision_status, r.notes, l.actor AS decided_by, l.event_at AS decided_at
FROM {R}.scenario_registry_current r
LEFT JOIN {R}.scenario_decision_log l ON l.scenario_id = r.scenario_id AND l.action = 'decision' AND l.decision_to = r.decision_status
WHERE r.decision_status IN ('proposed', 'approved') ORDER BY l.event_at DESC""")),
    ("How much revenue does the never-lose-the-demand recommendation recover by category?",
     Q(f"""SELECT category, COUNT(*) AS events, ROUND(SUM(revenue_at_risk)) AS revenue_at_risk,
       ROUND(SUM(expected_recovered_revenue)) AS recovered_recommended, ROUND(SUM(asis_recovered_revenue)) AS recovered_today
FROM {U}.oos_recovery_events GROUP BY category ORDER BY recovered_recommended DESC""")),
    ("What were monthly e-com orders over the last 12 months?",
     Q(f"""SELECT DATE_TRUNC('MONTH', order_date) AS month, SUM(orders) AS orders, ROUND(SUM(revenue) / 1e6, 2) AS revenue_musd
FROM {U}.ecom_orders_daily WHERE order_date >= ADD_MONTHS((SELECT MAX(order_date) FROM {U}.ecom_orders_daily), -12)
GROUP BY 1 ORDER BY 1""")),
]

SAMPLES = [
    "Compare the demo scenarios on cost per order and 2-day coverage",
    "What does a 2-day promise for the top 25 markets cost per year?",
    "Which markets carry the cost of the 2-day promise?",
    "Which DCs hit capacity when e-com grows 50%?",
    "Which candidate fulfillment center saves the most under the combined stress?",
    "What scenarios are proposed to leadership?",
    "How much revenue does never-lose-the-demand recover?",
]

BENCH = [
    ("What is the cost per order in the baseline?", f"SELECT ROUND(cost_per_order, 2) FROM {SUMMARY} WHERE scenario_id = 'S00_BASELINE'"),
    ("What share of orders is delivered in 2 days or less with the top 25 markets on a 2-day promise?", f"SELECT ROUND(two_day_pct * 100, 1) FROM {SUMMARY} WHERE scenario_id = 'S01_DIFF_SERVICE'"),
    ("What is Miami's cost per order in each demo scenario?", f"SELECT scenario_id, ROUND(cost_per_order, 2) FROM {U}.v_scenario_market_results WHERE market_name = 'Miami' AND scenario_id LIKE 'S0%' ORDER BY scenario_id"),
    ("Which candidate FC has the lowest annual cost under the combined stress?", f"SELECT scenario_name, ROUND(ops_cost_annual / 1e6, 1) FROM {SUMMARY} WHERE sweep_id = 'SW_FC' ORDER BY ops_cost_annual LIMIT 1"),
    ("How many stores ship orders in the e-com +50% stress scenario?", f"SELECT stores_shipping FROM {SUMMARY} WHERE scenario_id = 'S02_STRESS_ECOM'"),
    ("What is the ship-from-store share in the combined stress?", f"SELECT ROUND(sfs_share * 100, 1) FROM {SUMMARY} WHERE scenario_id = 'S04_STRESS_COMBINED'"),
    ("How many out-of-stock events are recommended for alt-store pickup?", f"SELECT COUNT(*) FROM {U}.oos_recovery_events WHERE recommended_option = 'Alt-store pickup'"),
    ("Which DC has the highest utilization in the baseline?", f"SELECT node_name, ROUND(utilization * 100, 1) FROM {U}.v_scenario_node_results WHERE scenario_id = 'S00_BASELINE' AND node_type = 'DC' ORDER BY utilization DESC LIMIT 1"),
    ("How many scenarios are in the registry by decision status?", f"SELECT decision_status, COUNT(*) FROM {R}.scenario_registry_current GROUP BY decision_status ORDER BY 2 DESC"),
    ("What is the annual cost of putting 60 markets on a 2-day promise?", f"SELECT ROUND(ops_cost_annual / 1e6, 1) FROM {SUMMARY} WHERE sweep_id = 'SW_FRONTIER' AND tier1_markets = 60"),
]


def run_sql(sql):
    r = subprocess.run(["databricks", "experimental", "aitools", "tools", "query", "--warehouse", WH, "-o", "json", sql,
                        "--profile", PROFILE], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout)[-600:])
    return json.loads(r.stdout or "[]")


def build():
    tables = [{"identifier": t, "column_configs": sorted(cc, key=lambda c: c["column_name"])} for t, cc in sorted(TABLES.items())]
    joins = [{"id": hid("join", a, b, lc, rc), "left": {"identifier": a, "alias": al}, "right": {"identifier": b, "alias": bl},
              "sql": [f"`{al}`.`{lc}` = `{bl}`.`{rc}`", f"--rt=FROM_RELATIONSHIP_TYPE_{rt}--"]} for a, al, b, bl, lc, rc, rt in JOINS]
    snippets = {
        "filters": [{"id": hid("f", n), "display_name": n, "sql": [s], "synonyms": syn} for n, s, syn in SNIPPETS["filters"]],
        "measures": [{"id": hid("m", a), "alias": a, "display_name": n, "sql": [s], "synonyms": syn} for a, n, s, syn in SNIPPETS["measures"]],
    }
    return {
        "version": 2,
        "config": {"sample_questions": sorted([{"id": hid("sq", q), "question": [q]} for q in SAMPLES], key=lambda x: x["id"])},
        "data_sources": {"tables": tables},
        "instructions": {
            "text_instructions": [{"id": hid("text"), "content": [TEXT]}],
            "example_question_sqls": sorted([{"id": hid("ex", q), "question": [q], "sql": [s]} for q, s in EXAMPLES], key=lambda x: x["id"]),
            "join_specs": sorted(joins, key=lambda x: x["id"]),
            "sql_snippets": {k: sorted(v, key=lambda x: x["id"]) for k, v in snippets.items()},
        },
        "benchmarks": {"questions": sorted([{"id": hid("bm", q), "question": [q], "answer": [{"format": "SQL", "content": [s]}]}
                                            for q, s in BENCH], key=lambda x: x["id"])},
    }


def main():
    bad = 0
    for q, s in EXAMPLES + BENCH:
        try:
            rows = run_sql(s)
            print(f"  ok  {len(rows):>3} rows · {q[:80]}")
            if not rows:
                bad += 1; print("      ^ zero rows")
        except Exception as ex:
            bad += 1; print(f"  ERR {q[:80]}\n      {ex}")
    if bad:
        sys.exit(f"{bad} SQL checks failed")
    space = build()
    json.dump(space, open(os.path.join(HERE, "space.json"), "w"), indent=1)
    # the app's SP only has CAN_RUN (can't read serialized_space) → ship the UI metadata with the app
    json.dump({"title": TITLE, "description": DESC, "sample_questions": SAMPLES, "tables": sorted(TABLES)},
              open(os.path.join(HERE, "..", "app", "genie_meta.json"), "w"), indent=1)
    if "--dry-run" in sys.argv:
        return
    body = {"serialized_space": json.dumps(space), "title": TITLE, "description": DESC, "warehouse_id": WH}
    if os.path.exists(STATE):
        sid = open(STATE).read().strip()
        out = subprocess.run(["databricks", "genie", "update-space", sid, "--json", json.dumps(body), "--profile", PROFILE, "-o", "json"],
                             capture_output=True, text=True)
    else:
        me = json.loads(subprocess.check_output(["databricks", "current-user", "me", "--profile", PROFILE, "-o", "json"]))["userName"]
        parent = f"/Workspace/Users/{me}/genie_spaces"
        subprocess.run(["databricks", "workspace", "mkdirs", parent, "--profile", PROFILE], check=True)
        out = subprocess.run(["databricks", "genie", "create-space", "--json", json.dumps({**body, "parent_path": parent}),
                              "--profile", PROFILE, "-o", "json"], capture_output=True, text=True)
    if out.returncode:
        sys.exit(out.stderr or out.stdout)
    sid = json.loads(out.stdout)["space_id"]
    open(STATE, "w").write(sid)
    print("space_id", sid)


if __name__ == "__main__":
    main()
