# Telemetry Advisor MCP Server (Python)

## Table of Contents

- [What It Does](#what-it-does)
- [Server Model](#server-model)
- [Core Tools](#core-tools)
- [Minimal Flow](#minimal-flow)
- [Required Inputs](#required-inputs)
- [Save Raw OTEL Data From Grafana Explore](#save-raw-otel-data-from-grafana-explore)
- [Output Files](#output-files)
- [Setup (Quick)](#setup-quick)
- [Example Prompts](#example-prompts)
- [Example Scenarios](#example-scenarios)
- [Scenario 1: Create Central Dashboard with Required Follow-Ups](#scenario-1-create-central-dashboard-with-required-follow-ups)

Lightweight MCP server for telemetry recommendations and Grafana/OpenSearch artifact generation.

## What It Does

- Parses observability requests.
- Scans repos for framework and instrumentation signals.
- Builds recommendations (metrics, alerts, traces, logs).
- Generates Grafana dashboard JSON and OpenSearch query skeletons.
- Adds default trace drilldown links on issue-oriented panels (for example latency/error/retry) so operators can jump to Explore trace search without extra prompt instructions.
- Saves output artifacts under `outputs/`.

## Server Model

Thin server, smart AI client.

- Server:
  - Returns deterministic facts and artifacts.
  - Does not push to Grafana or OpenSearch.
- AI client:
  - Interprets framework/runtime risk.
  - Synthesizes business-risk questions and category focus.
  - Decides follow-up questions and tool order.

## Core Tools

1. `get_system_prompt`
   - Must be called first each MCP session.
2. `parse_dashboard_request`
   - Extracts intent, service, environment, and missing inputs.
3. `prompt_for_missing_inputs`
   - Returns standardized follow-up questions.
4. `recommend_for_repo_custom`
   - Main fact source: repo scan + optional OTEL raw exports.
5. `recommend_metrics_and_alerts`
   - Baseline recommendations with optional OTEL enrichment.
6. `generate_grafana_dashboard`
   - Repo-first, question-first dashboard generation.
7. `build_opensearch_telemetry_query`
   - OpenSearch query skeleton for metrics/logs/traces.

## Minimal Flow

1. Call `get_system_prompt`.
2. Call `parse_dashboard_request`.
3. Resolve missing fields (`service_type`, `environment`, `repo_path`, `otel_raw_data_path` or `otel_raw_data_paths`).
4. Call `recommend_for_repo_custom`.
5. Call `generate_grafana_dashboard`.
6. Optionally call `build_opensearch_telemetry_query`.

## Required Inputs

- `environment` is required for recommendation/query/dashboard tools.
- `repo_path` is required for dashboard generation.
- `Raw OTel data`: provide metrics + traces + logs for the same service and time range.

Environment normalization:
- `frankfurt`/`fhpp` -> `fhpp`
- `london`/`lhpp` -> `lhpp`
- `uat`/`di`/`rd`/`qa`/`test` -> `test`
- `ct`/`pr`/`prod`/`production` -> `prod`

## Save Raw OTEL Data From Grafana Explore

Recommended coverage:
- Best: export all three signal types for the same service and time range: metrics, traces, and logs.
- Good: metrics + traces.
- Minimum: metrics only.

1. Open Grafana Explore and select one datasource (`astrolabe-opensearch-metrics-*`, `astrolabe-opensearch-traces-*`, or `astrolabe-opensearch-logs-*`).
2. Enter a Lucene query for your service, for example `serviceName: portal-ui`.
3. Set a useful time range (for example last 7 days).
4. Click `Run query`.
5. In the results area, click `Download`.
6. Save locally as JSON/JSONL.
7. Repeat for metrics, traces, and logs using the same service filter and time window.
8. Merge into one file or pass the most complete export as `otel_raw_data_path`, for example `C:\GitHub\demo\rawdata.json`.

![Save raw data screenshot](docs/images/rawdata.png)

## Output Files

- Dashboard UI model: `<service>-<environment>-dashboard-ui-<timestamp>.json`
- Dashboard API model: `<service>-<environment>-dashboard-api-<timestamp>.json`
- Repo summary: `<service>-<environment>-<repo>-repo-summary-<timestamp>.md`

Supported panel types for dynamic categories include `text`, `stat`, `timeseries`, `barchart`, `piechart`, `table`, `logs`, and experimental `nodegraph` for source-to-target dependency, trace flow, or message-flow views.

For trace-style node graphs, prefer grouping pairs like `serviceName,name` or `serviceName,span.attributes.peer.service` when those fields are present in telemetry.

## Setup Guide

1. Install Python and check version.
   - Run: `python --version`
2. Install Copilot CLI.
3. Open Command Prompt and start Copilot CLI.
   - Run: `copilot`
4. Add a new MCP server.
   - Run: `/mcp add telemetry-advisor`
   - Type: `stdio`
   - Start Command: `python -u c:/GitHub/astrolabe/telemetry-advisor-mcp/server.py`
   - Environment Variables: leave empty
   - Tools: leave empty
   - Defer Tools: `auto`
5. Press `Esc` to return to the Copilot prompt.
6. Confirm the MCP server is connected.
   - Run: `/mcp list`
7. Prepare your inputs.
   - Repository path to scan.
   - Available OTEL raw data paths (metrics, logs, traces). See `Save Raw OTEL Data From Grafana Explore`.
8. Enter your prompt in Copilot CLI to create a dashboard. See `Example Prompts` below.
9. Choose Yes when Copilot asks for file access or command permissions.
10. After Copilot runs `generate_grafana_dashboard`, open `telemetry-advisor-mcp/outputs`, copy the output JSON file, and import it into Grafana UI.
   - On the Dashboards, click New, choose Import, paste the output file in the box "Import via dashboard JSON model"

## Example Prompts

- create dashboard for frontend portal-ui for environment RD at repo C:\GitHub\demo\central with raw data from C:\GitHub\demo\traces.json and C:\GitHub\demo\metrics.json
- create a dashboard for helix-pez for environment RD using repo C:\GitHub\demo\helix-pez-iac and otel raw data C:\GitHub\demo\helix-traces.json and C:\GitHub\demo\helix-metrics.json
- create dashboard for view-exception-service for environment RD at repo C:\GitHub\demo\view-exception with raw data from C:\GitHub\demo\exception-logs.json
- create dashboard for view-exception-service for environment RD at repo C:\GitHub\demo\view-exception with raw data from C:\GitHub\demo\exception-logs.json, focusing on volumes and errors
- create dashboard for exceptions-prioritization for environment RD at repo C:\GitHub\demo\ms-exceptions_prioritization with raw data from C:\GitHub\demo\prioritization-logs.json

## Example Scenarios

### Scenario 1: Create Central Dashboard with Required Follow-Ups

1. User prompt: `create a dashboard for helix-pez in rd using repo C:\GitHub\demo\helix-pez-iac and otel raw data C:\GitHub\demo\helix-traces.json and C:\GitHub\demo\helix-metrics.json`
2. First tool call must be `get_system_prompt`.
3. Copilot parses intent (`parse_dashboard_request`) and confirms service, repo path, and OTEL raw data paths.
4. Copilot calls `recommend_for_repo_custom` with:
   - `repo_path`
   - `service_name`
   - `service_type`
   - `environment`
   - `otel_raw_data_paths`
5. Copilot calls `generate_grafana_dashboard` with finalized inputs.
6. Environment normalization is applied (`rd` -> `test`) before output rendering.
7. Result: repo summary and dashboard JSON artifacts are written to `outputs/`.

![Scenario 1 walkthrough screenshot](docs/images/prompt1.png)