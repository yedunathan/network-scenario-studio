-- Current state of the Lakebase scenario registry (Lakehouse Sync SCD2 history → latest row per scenario_id)
CREATE OR REPLACE VIEW main.netopt_registry.scenario_registry_current
COMMENT 'Current state of the Lakebase scenario registry (Postgres scenario_studio.scenario_registry, streamed by Lakehouse Sync). One row per scenario_id with decision_status, notes, solve status and headline KPIs.'
AS SELECT scenario_id, scenario_name, description, scenario_group, sweep_id, params AS params_json, solve_status, decision_status, notes,
          CAST(cost_per_order AS DOUBLE) cost_per_order, CAST(ops_cost_annual AS DOUBLE) ops_cost_annual,
          CAST(two_day_pct AS DOUBLE) two_day_pct, CAST(on_target_pct AS DOUBLE) on_target_pct, CAST(sfs_share AS DOUBLE) sfs_share,
          CAST(air_share AS DOUBLE) air_share, CAST(dc_utilization AS DOUBLE) dc_utilization, CAST(unmet_orders AS DOUBLE) unmet_orders,
          solver, CAST(solve_seconds AS DOUBLE) solve_seconds, delta_results, created_by, created_at, updated_by, updated_at,
          _timestamp AS synced_at
   FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY scenario_id ORDER BY _sort_by DESC) rn
         FROM main.netopt_registry.lb_scenario_registry_history
         WHERE _pg_change_type IN ('insert', 'update_postimage', 'delete'))
   WHERE rn = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW main.netopt_registry.scenario_decision_log
COMMENT 'Audit trail from the Lakebase registry (scenario_studio.scenario_audit): who created, solved, re-decided or archived each scenario and when. action in (created, solved, decision, edited, registered, sweep_launched).'
AS SELECT CAST(event_id AS BIGINT) event_id, scenario_id, at AS event_at, actor, action, detail AS detail_json,
          get_json_object(detail, '$.decision_status.from') AS decision_from,
          get_json_object(detail, '$.decision_status.to') AS decision_to
   FROM main.netopt_registry.lb_scenario_audit_history WHERE _pg_change_type = 'insert';

-- Curated scenario summary: definition (levers) + KPIs + registry decision
CREATE OR REPLACE VIEW main.netopt.v_scenario_summary
COMMENT 'One row per solved network scenario: the levers that define it, network KPIs from the HiGHS solve, and its decision status from the Lakebase registry. Fractions (…_pct, …_share, …_utilization) are 0-1. Costs are USD; ops_cost_day per day, ops_cost_annual per year.'
AS SELECT s.scenario_id, s.scenario_name, s.description, s.scenario_group, s.sweep_id, s.created_by, s.created_at,
          COALESCE(r.decision_status, 'draft') AS decision_status, r.notes AS decision_notes, r.updated_by AS decision_by, r.updated_at AS decision_at,
          CAST(get_json_object(s.params_json, '$.tier1_markets') AS INT) AS tier1_markets,
          CAST(get_json_object(s.params_json, '$.tier1_target_days') AS INT) AS tier1_promise_days,
          CAST(get_json_object(s.params_json, '$.tier2_target_days') AS INT) AS tier2_promise_days,
          CAST(get_json_object(s.params_json, '$.ecom_multiplier') AS DOUBLE) AS ecom_multiplier,
          CAST(get_json_object(s.params_json, '$.sfs_capacity_multiplier') AS DOUBLE) AS sfs_capacity_multiplier,
          get_json_object(s.params_json, '$.sfs_market_caps') AS sfs_market_caps,
          CAST(get_json_object(s.params_json, '$.dc_capacity_multiplier') AS DOUBLE) AS dc_capacity_multiplier,
          CAST(get_json_object(s.params_json, '$.sfs_enabled') AS BOOLEAN) AS sfs_enabled,
          get_json_object(s.params_json, '$.nodes_on') AS candidate_fcs_opened,
          get_json_object(s.params_json, '$.nodes_off') AS dcs_closed,
          CAST(get_json_object(s.params_json, '$.late_penalty') AS DOUBLE) AS late_penalty_per_order_day,
          k.demand_orders, k.served_orders, k.unmet_orders AS shortfall_orders,
          k.cost_per_order, k.ops_cost_day, k.ops_cost_annual, k.ship_cost AS ship_cost_day, k.pick_cost AS pick_cost_day,
          (k.ops_cost_day + k.unmet_orders * 40) / k.demand_orders AS cost_per_demanded_order,
          k.two_day_pct, k.on_target_pct, k.tier1_two_day_pct, k.two_day_reach_pct, k.avg_days,
          k.dc_ground_share, k.air_share, k.sfs_share, k.dc_utilization, k.sfs_utilization,
          k.stores_shipping, k.nodes_at_capacity, k.solver, k.solve_seconds, k.n_arcs AS lp_variables
   FROM main.netopt.scenarios s
   JOIN main.netopt.scenario_kpis k USING (scenario_id)
   LEFT JOIN main.netopt_registry.scenario_registry_current r USING (scenario_id)
   WHERE COALESCE(r.decision_status, 'draft') <> 'archived';

CREATE OR REPLACE VIEW main.netopt.v_scenario_market_results
COMMENT 'Per-market results for each scenario: demand, delivery promise tier, 2-day %, cost per order, and how orders are fulfilled (DC ground / 2-day air / ship-from-store share). Join to v_scenario_summary on scenario_id.'
AS SELECT r.scenario_id, s.scenario_name, r.market_id, r.market_name, r.market_type, m.state, r.region, m.demand_rank, m.metro_rank,
          r.tier AS service_tier, r.target_days AS promise_days, r.demand AS demand_orders, r.served AS served_orders, r.unmet AS shortfall_orders,
          r.ops_cost AS ops_cost_day, r.cost_per_order, r.avg_days, r.two_day_pct, r.on_target_pct, r.two_day_reach_pct,
          r.sfs_share, r.air_share, GREATEST(0, 1 - COALESCE(r.sfs_share, 0) - COALESCE(r.air_share, 0)) AS dc_ground_share
   FROM main.netopt.scenario_market_results r
   JOIN main.netopt.scenarios s USING (scenario_id)
   LEFT JOIN main.netopt.markets m USING (market_id);

CREATE OR REPLACE VIEW main.netopt.v_scenario_node_results
COMMENT 'Per-node results for each scenario: orders shipped per day, capacity, utilization and cost for every DC, candidate FC and ship-from-store store. node_type in (DC, CANDIDATE_FC, STORE).'
AS SELECT r.scenario_id, s.scenario_name, r.node_id, r.node_name, r.node_type, n.role, n.city, r.state, r.region, r.market_id,
          r.active, r.capacity AS capacity_orders_day, r.orders AS orders_day, r.utilization,
          r.ship_cost AS ship_cost_day, r.pick_cost AS pick_cost_day, r.two_day_orders, r.air_orders, n.volume_class
   FROM main.netopt.scenario_node_results r
   JOIN main.netopt.scenarios s USING (scenario_id)
   LEFT JOIN main.netopt.nodes n USING (node_id);
