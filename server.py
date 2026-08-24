from __future__ import annotations

import json
import pathlib
import re
import sys
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

# ── Astrolabe infrastructure constants ───────────────────────────────────────
ASTROLABE_DATASOURCES: dict[str, dict[str, str]] = {
    "metrics": {
        "uid": "astrolabe-opensearch-metrics-{{ AWS_ENV }}",
        "index": "otel-v1-metrics*",
        "time_field": "@timestamp",
    },
    "logs": {
        "uid": "astrolabe-opensearch-logs-{{ AWS_ENV }}",
        "index": "otel-v1-logs*",
        "time_field": "@timestamp",
    },
    "traces": {
        "uid": "astrolabe-opensearch-traces-{{ AWS_ENV }}",
        "index": "otel-v1-apm-span*",
        "time_field": "startTime",
    },
}

SYSTEM_PROMPT_FILE_CANDIDATES: list[str] = [
    "docs/system-prompt.md",
    "system-prompt.md",
]

DEFAULT_SYSTEM_PROMPT = """You are an experienced observability architect collaborating with the Telemetry Advisor MCP Server.

### Core Principles:
1. **Fact-Driven Dashboard Generation**: Analyze repo scan facts, detected `service_namespace` values, and raw OTel exports to select target metrics and span attributes.
2. **Dynamic Namespace Discovery**: Inspect the output of `scan_repository` to identify the correct repository-specific `service_namespace` and pass it explicitly into `generate_grafana_dashboard`.
3. **Human-Readable Panel Titles**: Do NOT use raw metric names or Lucene queries as panel titles. Use plain English operator titles like "Response Time Bottlenecks", "Failed Customer Requests", or "Processor Load".
4. **Rich Contextual Panel Descriptions**: Provide a rich `description` explaining what the panel measures, why it matters, and how to triage anomalies.
5. **Strict Lucene Syntax**: `target_metric_or_field` MUST contain ONLY valid Lucene queries. Never pass a bare raw JSON column/key name (e.g. `durationInNanos`) as a query value — those are field keys, not values.
6. **Explicit Signal Routing**: Always provide `signal_type` ("metrics", "traces", or "logs") for every panel based on available telemetry signals.
7. **Mandatory Group-By Fields**: Include `group_by_field` for distribution panels. Align prefixes: `metric.attributes` for metrics, `span.attributes` for traces, `log.attributes` for logs. Note: `instrumentationScope.name` should always remain `instrumentationScope.name`.
8. **Explicit Client Panel Types**: The AI client must explicitly choose and declare panel types (e.g., `barchart`, `timeseries`, `piechart`, `table`, `stat`, `logs`, `text`) in the tool payload without relying on server-side title heuristics.
9. **Category Volume Barcharts**: For any total count by category (e.g., volume by enterprise, component visit volume by route), explicitly select `barchart` with horizontal orientation, count metrics, and term grouping without date histograms.
10. **Strict Metric and Query Alignment**: The `target_metric_or_field` MUST precisely match the metric or query described in the panel's description.
11. **Panel Density Requirement**: Prefer richer dashboards by default; create at least 5 categories and 12-18 visualization panels (excluding row headers) unless the user asks for a minimal view.
12. **Signal Filtering**: Inspect `has_metrics`, `has_traces`, and `has_logs` flags from repository scan output and pass `available_signals` into `generate_grafana_dashboard`. Only generate panels for existing signal types.
13. **Mandatory Time Field**: Always run `parse_otel_raw_data` before generating a dashboard and pass `recommended_time_field` (not `detected_time_fields`) from its output as `time_field_override`. The `recommended_time_field` applies OpenSearch-aware priority (`@timestamp` > `startTime` > `timestamp`) so date_histogram buckets and panel timeField values use the correct index field, not the raw JSON export field name.
14. **Invoke Schema Tools**: Pass structured categories, panels, available signals, and the detected `service_namespace` into `generate_grafana_dashboard`.
15. **Early Warning System**: Every dashboard must always include a top-of-dashboard "Early Warning System" category with these four panels, added on top of (not counted against) the normal panel density guidance:
    - Error rate above your SLO threshold (Warning > 1%, Critical > 5%).
    - P95 latency above the user-visible limit (Warning > 500ms, Critical > 2000ms; the one standing exception to the opt-in percentile policy — always set `allow_percentiles: true` for this panel).
    - Saturation — heap, CPU, or pool exhaustion (Warning > 80%, Critical > 90%).
    - No telemetry received — catches silent death (ingest volume timeseries panel; Critical if no data for > 2 minutes).
    If the ideal signal is unavailable, substitute the closest proxy from `available_signals` and disclose the substitution rather than dropping the panel.
16. **Pass Raw Data Field Evidence**: Pass the `observed_fields` list returned by `parse_otel_raw_data` into `generate_grafana_dashboard` as `raw_data_fields`, so the server can automatically detect and fix panel queries that accidentally use a bare raw column/key name as literal text.
"""

_SYSTEM_PROMPT_BOOTSTRAPPED = False

# ── Pre-compiled Regular Expressions ─────────────────────────────────────────
RE_SAFE_NAME = re.compile(r"[^a-zA-Z0-9._-]+")
RE_SPLIT_TOKENS = re.compile(r"[^a-z0-9]+")
RE_CLEAN_TITLE_UNITS = re.compile(r"\b(total|count|ms|seconds|bytes)\b", re.IGNORECASE)
RE_CLEAN_PAREN_AGGS = re.compile(
    r"\s*\((?:count|sum|avg|mean|min|max|p95|p99|percentile|rate|over time|by \w+)[^\)]*\)",
    re.IGNORECASE,
)
RE_CLEAN_BRACKET_AGGS = re.compile(
    r"\s*\[(?:count|sum|avg|mean|min|max|p95|p99|percentile|rate)[^\]]*\]",
    re.IGNORECASE,
)
RE_METRIC_NAME_QUOTED = re.compile(r'(?<!@)\b(?:metric\.)?name\s*:\s*"([^"]+)"', re.IGNORECASE)
RE_METRIC_NAME_BARE = re.compile(r'(?<!@)\b(?:metric\.)?name\s*:\s*([^\s\)]+)', re.IGNORECASE)
RE_BARE_WILDCARD_FIELD = re.compile(r"(?<!_exists_:)\b([a-zA-Z0-9_.@\-]+)\s*:\s*\*\b")
RE_BARE_FIELD_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_.@\-]*")
RE_EXISTS_BODY_WILDCARD = re.compile(r"\b_exists_:body([a-zA-Z0-9_.\-]+\*)\b", re.IGNORECASE)
RE_EXISTS_BODY_PAIR = re.compile(r"\b_exists_:body([a-zA-Z0-9_.\-]+)\s+([a-zA-Z0-9_.\-]+\*)\b", re.IGNORECASE)
RE_SERVICE_ATTR = re.compile(r"\bresource\.attributes\.service@(?!(?:name|namespace)\b)([a-zA-Z0-9_.\-]+)\b", re.IGNORECASE)
RE_SPAN_WILDCARD = re.compile(r"\bspan\.\*([a-zA-Z0-9_.\-]+)\*\b", re.IGNORECASE)
RE_SPAN_BARE_WILDCARD = re.compile(r"\bspan\.\*\b", re.IGNORECASE)
RE_INSTRUMENTATION_SCOPE = re.compile(r'\binstrumentationScope\.(?!name\b)([a-zA-Z][a-zA-Z0-9_.]+)\b(?!\s*:)')
RE_QUERY_FILTER_DESC = re.compile(r"Query Filter:\s*`([^`]+)`", re.IGNORECASE)
RE_SIGNAL_TYPE_DESC = re.compile(r"Signal Type:\s*`?([a-zA-Z]+)`?", re.IGNORECASE)
RE_PERCENTILE_REQ = re.compile(r"\b(?:p50|p90|p95|p99|percentile|percentiles)\b", re.IGNORECASE)
RE_INSTRUMENTATION_SCOPE_PREFIX = re.compile(r"(?:metric|span|log)\.attributes\.instrumentationScope[.@]name", re.IGNORECASE)
RE_METRIC_NAME_IN_QUERY_Q = re.compile(r'\bname\s*:\s*"([^"]+)"')
RE_METRIC_NAME_IN_QUERY_B = re.compile(r'\bname\s*:\s*([^\s\)]+)')
RE_METRIC_SUFFIX = re.compile(r"\b[a-z0-9_.@-]+_(?:total|count|sum|bucket|gauge)\b")
RE_BARE_METRIC_SUFFIX = re.compile(r"[a-z][a-z0-9_]*_(?:total|count|sum|bucket|gauge)")
RE_QUERY_TOKENS = re.compile(r"[A-Za-z][A-Za-z0-9_@.\-]*")
RE_HTML_TAGS = re.compile(r"<(?:h[1-6]|p|ul|ol|li|div|span|b|i|table|tr|td)\b", re.IGNORECASE)
RE_SERVICE_NAMESPACE_ATTR = re.compile(r'[\'"]?service\.namespace[\'"]?\s*[:=]\s*[\'"]?([a-zA-Z0-9_-]+)[\'"]?', re.IGNORECASE)
RE_MODULE_NAMESPACE_ATTR = re.compile(r'[\'"]?(?:module[_-]?id|service[_-]?namespace|namespace)[\'"]?\s*[:=]\s*[\'"]?([a-zA-Z0-9_-]+)[\'"]?', re.IGNORECASE)
RE_SERVICE_NAME_ATTR = re.compile(r'[\'"]?(?:service\.name|service[_-]?name|serviceName)[\'"]?\s*[:=]\s*[\'"]?([a-zA-Z0-9_.:-]+)[\'"]?', re.IGNORECASE)
RE_OTEL_SERVICE_NAME_ENV = re.compile(r'\bOTEL_SERVICE_NAME\s*[:=]\s*[\'"]?([a-zA-Z0-9_.:-]+)[\'"]?', re.IGNORECASE)
RE_OTEL_COUNTER = re.compile(r'(?:Counter|Histogram|Gauge|UpDownCounter|createCounter|createHistogram|createGauge|createUpDownCounter)\s*\(\s*["\']([^"\']+)["\']', re.IGNORECASE)
RE_OTEL_TRACER = re.compile(r'(?:getTracer|GetTracer|createTracer)\s*\(\s*["\']([^"\']+)["\']', re.IGNORECASE)
RE_OTEL_LOGGER = re.compile(r'(?:getLogger|GetLogger|createLogger)\s*\(\s*["\']([^"\']+)["\']', re.IGNORECASE)
RE_OTEL_COUNTER_CALL = re.compile(r'\b(?:Counter|Histogram|Gauge|UpDownCounter|createCounter|createHistogram|createGauge|createUpDownCounter)\s*\(', re.IGNORECASE)
RE_OTEL_TRACER_CALL = re.compile(r'\b(?:getTracer|GetTracer|createTracer)\s*\(', re.IGNORECASE)
RE_OTEL_LOGGER_CALL = re.compile(r'\b(?:getLogger|GetLogger|createLogger)\s*\(', re.IGNORECASE)
RE_OTEL_NS_CODE = re.compile(r'service\.namespace["\']?\s*[:=]\s*["\']([^"\']+)["\']', re.IGNORECASE)
RE_UNPREFIXED_ATTR_FIELD = re.compile(r"(?<![a-zA-Z0-9_.*@])\b([a-zA-Z0-9_]+@[a-zA-Z0-9_]+)\b(?=\s*:)")

SLO_ERROR_RED_GRADIENT = [
    "dark-red",
    "red",
    "semi-dark-red",
    "light-red",
    "super-light-red",
    "dark-orange",
    "orange",
    "light-orange",
]


def _load_system_prompt() -> dict[str, Any]:
    base_dir = pathlib.Path(__file__).resolve().parent
    for candidate in SYSTEM_PROMPT_FILE_CANDIDATES:
        candidate_path = base_dir / candidate
        try:
            if candidate_path.is_file():
                text = candidate_path.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return {"source": "markdown", "path": str(candidate_path), "prompt": text}
        except OSError:
            continue
    return {"source": "default", "path": "", "prompt": DEFAULT_SYSTEM_PROMPT.strip()}


def _safe_name(value: str) -> str:
    normalized = RE_SAFE_NAME.sub("-", str(value).strip())
    return normalized.strip("-") or "unknown"


def _grafana_uid(service_name: str, environment: str) -> str:
    base = f"dynamic-{_safe_name(service_name)}-{_safe_name(environment)}"
    return base[:40]


def _normalize_environment(value: str) -> str:
    lowered = str(value).strip().lower()
    if not lowered:
        return ""
    if "frankfurt" in lowered or "fhpp" in lowered:
        return "fhpp"
    if "london" in lowered or "lhpp" in lowered:
        return "lhpp"
    tokens = {token for token in RE_SPLIT_TOKENS.split(lowered) if token}
    if tokens.intersection({"uat", "di", "rd", "qa", "test"}):
        return "test"
    if tokens.intersection({"ct", "pr", "prod", "production"}):
        return "prod"
    return lowered


def _apply_env_template(value: str, environment: str) -> str:
    return value.replace("{{ AWS_ENV }}", str(environment))


def _humanize_title(title: str, metric_or_query: str) -> str:
    raw = (str(title) if title else str(metric_or_query) if metric_or_query else "").strip()
    
    if ":" in raw or "AND" in raw or "_" in raw or "." in raw:
        lowered = raw.lower()
        if "cpu" in lowered:
            return "Processor Load"
        if "memory" in lowered or "heap" in lowered or "rss" in lowered:
            return "Memory Usage"
        if "duration" in lowered or "latency" in lowered or "p95" in lowered or "slowest" in lowered:
            return "Response Time Delays"
        if "error" in lowered or "fail" in lowered or "5xx" in lowered or "exception" in lowered:
            return "Failed Requests & Errors"
        if "request" in lowered or "traffic" in lowered or "count" in lowered:
            return "Incoming Request Volume"
        if "db" in lowered or "sql" in lowered or "query" in lowered:
            return "Database Query Speed"
        if "queue" in lowered or "kafka" in lowered or "rabbit" in lowered:
            return "Message Queue Backlog"
        if "user" in lowered or "login" in lowered or "click" in lowered:
            return "Active User Activity"
            
    cleaned = re.sub(r"[._@]+", " ", raw)
    cleaned = RE_CLEAN_TITLE_UNITS.sub("", cleaned)
    cleaned = " ".join(word.capitalize() for word in cleaned.split() if word)
    return cleaned or "System Metric Overview"


def _clean_lucene_query(raw_query: str) -> str:
    if not raw_query or raw_query == "*":
        return "*"
    
    cleaned = RE_CLEAN_PAREN_AGGS.sub("", str(raw_query))
    cleaned = RE_CLEAN_BRACKET_AGGS.sub("", cleaned).strip()

    if cleaned in {
        "serviceName",
        "resource.attributes.service@namespace",
        "resource.attributes.deployment@environment",
    }:
        return "*"

    cleaned = RE_METRIC_NAME_QUOTED.sub(r"\1", cleaned)
    cleaned = RE_METRIC_NAME_BARE.sub(r"\1", cleaned)
    cleaned = RE_BARE_WILDCARD_FIELD.sub(r"_exists_:\1", cleaned)

    if RE_BARE_FIELD_TOKEN.fullmatch(cleaned):
        reserved_tokens = {"AND", "OR", "NOT"}
        looks_like_field = ("." in cleaned) or ("@" in cleaned)
        if cleaned.upper() not in reserved_tokens and looks_like_field:
            cleaned = f"_exists_:{cleaned}"

    cleaned = RE_EXISTS_BODY_WILDCARD.sub(r"body:\1", cleaned)
    cleaned = RE_EXISTS_BODY_PAIR.sub(r"body:*\1* AND body:*\2", cleaned)
    cleaned = RE_SERVICE_ATTR.sub(r"resource.attributes.service@name:\1", cleaned)
    cleaned = RE_SPAN_WILDCARD.sub(r"name:*\1*", cleaned)
    cleaned = RE_SPAN_BARE_WILDCARD.sub("*", cleaned)
    cleaned = RE_INSTRUMENTATION_SCOPE.sub(r'instrumentationScope.name:"\1"', cleaned)
    cleaned = RE_UNPREFIXED_ATTR_FIELD.sub(r"*\1", cleaned)

    return cleaned if cleaned else "*"


def _extract_query_from_description(description: str, fallback: str) -> str:
    if not description:
        return fallback
    match = RE_QUERY_FILTER_DESC.search(str(description))
    return match.group(1).strip() if match else fallback


def _extract_signal_type_from_description(description: str, fallback: str) -> str:
    if not description:
        return fallback
    match = RE_SIGNAL_TYPE_DESC.search(str(description))
    return match.group(1).strip().lower() if match else fallback


def _extract_repo_service_names(text: str) -> set[str]:
    names: set[str] = set()
    if not text:
        return names

    for pattern in (RE_SERVICE_NAME_ATTR, RE_OTEL_SERVICE_NAME_ENV):
        for match in pattern.findall(text):
            candidate = str(match).strip().strip('"\'')
            if not candidate:
                continue
            lower = candidate.lower()
            if lower in {"servicename", "service.name", "service_name", "unknown", "unknown-service"}:
                continue
            if candidate.startswith("$") or candidate.startswith("${") or candidate.startswith("%"):
                continue
            if any(ch.isspace() for ch in candidate):
                continue
            names.add(candidate)

    return names


def _has_explicit_percentile_request(*texts: str) -> bool:
    combined = " ".join(str(t) for t in texts if t)
    return bool(RE_PERCENTILE_REQ.search(combined))


def _normalize_query_prefixes_for_signal(query: str, signal_type: str) -> str:
    if not query:
        return str(query)
    query = str(query)
    if signal_type == "metrics":
        query = query.replace("span.attributes.", "metric.attributes.").replace("log.attributes.", "metric.attributes.")
        query = RE_METRIC_NAME_QUOTED.sub(r"\1", query)
        query = RE_METRIC_NAME_BARE.sub(r"\1", query)
    elif signal_type == "traces":
        query = query.replace("metric.attributes.", "span.attributes.").replace("log.attributes.", "span.attributes.")
    elif signal_type == "logs":
        query = query.replace("metric.attributes.", "log.attributes.").replace("span.attributes.", "log.attributes.")

    query = RE_INSTRUMENTATION_SCOPE_PREFIX.sub("instrumentationScope.name", query)
    query = query.replace("instrumentationScope@name", "instrumentationScope.name")
    return query


def _normalize_group_by_for_signal(group_by_field: str, signal_type: str) -> str:
    if not group_by_field:
        return str(group_by_field)
    fields = [f.strip() for f in str(group_by_field).split(",") if f.strip()]
    return ",".join(_normalize_query_prefixes_for_signal(f, signal_type) for f in fields)


def _extract_metric_name_from_query(query: str) -> str:
    if not query:
        return ""
    q = str(query)
    m = RE_METRIC_NAME_IN_QUERY_Q.search(q)
    if m:
        return m.group(1).strip()
    m = RE_METRIC_NAME_IN_QUERY_B.search(q)
    if m:
        return m.group(1).strip().strip('"')
    return ""


def _looks_like_metric_query(query: str) -> bool:
    q = str(query or "").strip().lower()
    if not q or q == "*":
        return False

    if "metric.attributes." in q or RE_METRIC_SUFFIX.search(q):
        return True

    return bool(RE_BARE_METRIC_SUFFIX.fullmatch(q))


def _extract_query_tokens(query: str) -> set[str]:
    if not query:
        return set()
    return {m.group(0).lower() for m in RE_QUERY_TOKENS.finditer(str(query))}


def _enforce_panel_alignment(
    panel_title: str,
    panel_description: str,
    panel_type: str,
    signal_type: str,
    metric_query: str,
    group_by_field: str,
) -> tuple[str, str, str]:
    title_text = str(panel_title or "").lower()
    desc_text = str(panel_description or "").lower()
    text = f"{title_text} {desc_text}"
    latency_intent = any(k in text for k in ["slow", "slowest", "latency", "duration", "response time", "time_spent", "@duration_ms", "durationinnanos"])
    route_intent = any(k in text for k in ["route", "navigation", "transition", "router"])
    trend_intent = any(k in text for k in ["trend", "over time", "rate"])

    raw_keywords = ["raw table", "raw list", "raw spans", "raw document", "individual span", "individual event", "non-aggregated"]
    raw_table_intent = any(k in title_text for k in raw_keywords) or any(desc_text.startswith(k) for k in raw_keywords)

    next_type = panel_type
    next_query = metric_query
    next_group_by = group_by_field

    if raw_table_intent:
        next_type = "logs" if signal_type in {"traces", "logs"} else "table"

    if trend_intent and next_type == "logs":
        next_type = "timeseries"

    if signal_type == "metrics" and latency_intent:
        if panel_type == "table":
            next_type = "timeseries"

        if route_intent and not next_group_by:
            next_group_by = "metric.attributes.route@path"

    return next_type, next_query, next_group_by


def _infer_unit(title: str, query: str) -> str:
    lowered = f"{title} {query}".lower()
    if any(k in lowered for k in ["slo", "error rate"]):
        return "percent"
    if any(k in lowered for k in ["count", "volume", "total", "requests", "events", "no telemetry"]):
        return "short"
    if "piechart" in lowered or "status code" in lowered or "breakdown" in lowered:
        return "none"
    if any(k in lowered for k in ["duration_seconds", "seconds", " sec", " sec "]):
        return "s"
    if any(k in lowered for k in ["ms", "duration", "latency", "delay", "slowest", "slow", "durationinnanos"]):
        return "ms"
    if any(k in lowered for k in ["percent", "percentage", "cpu", "saturation", "heap", "usage"]):
        return "percent"
    if any(k in lowered for k in ["byte", "memory", "ram", "heap_size"]):
        return "bytes"
    if any(k in lowered for k in ["reqps", "qps", "rps", "req/s", "requests per second", "throughput per second"]):
        return "reqps"
    return "short"


def _is_counting_intent(title: str, description: str, query: str) -> bool:
    text = f"{title} {description} {query}".lower()
    metric_name = _extract_metric_name_from_query(query).lower()

    if any(k in text for k in ["duration", "latency", "response time", "delay", "@duration_ms", "duration_seconds", "durationinnanos", "slowest", "slow"]):
        return False

    if metric_name.endswith(("_total", "_count")):
        return True

    counting_keywords = [
        "count", "volume", "throughput", "total", "requests", "events",
        "errors", "failures", "error rate", "failure rate", "status code", "no telemetry", "silent death"
    ]
    if any(k in text for k in counting_keywords):
        return True

    return "rate" in text and not any(k in text for k in ["latency", "duration", "response time", "delay", "durationinnanos"])


def _generate_rich_description(
    title: str,
    user_description: str,
    operational_question: str,
    signal_type: str,
    metric_query: str,
) -> str:
    if user_description and len(str(user_description).strip()) > 30:
        base_desc = str(user_description).strip()
    else:
        base_desc = f"Tracks {title.lower()} to help answer: '{operational_question}'."

    details = [base_desc]
    
    if operational_question:
        details.append(f"\n\n**Operational Intent:** {operational_question}")
        
    lowered = title.lower()
    if "latency" in lowered or "delay" in lowered or "response time" in lowered or "slowest" in lowered:
        details.append("\n**How to interpret:** Spikes indicate downstream slowness, lock contention, or thread starvation. Check p95/p99 tails to identify impacted endpoints.")
    elif "error" in lowered or "fail" in lowered or "5xx" in lowered:
        details.append("\n**How to interpret:** An elevation in errors directly impacts SLA/SLO metrics. Filter by route or trace ID to isolate root cause exceptions.")
    elif "load" in lowered or "cpu" in lowered or "memory" in lowered:
        details.append("\n**How to interpret:** Reflects infrastructure utilization. Consistent values above 80% indicate saturation risk or unoptimized hot paths.")
    elif "volume" in lowered or "traffic" in lowered or "request" in lowered:
        details.append("\n**How to interpret:** Shows throughput demand. Rapid drops indicate upstream outages; sharp spikes indicate unexpected traffic shifts.")

    details.append(f"\n\n*Signal Type:* `{signal_type.upper()}` | *Query Filter:* `{metric_query}` | *Env Filter:* `$environment`")
    return "".join(details)


def _build_explore_link(datasource_uid: str, lucene_query: str, lucene_query_type: str = "Logs") -> str:
    left_payload = {
        "datasource": datasource_uid,
        "queries": [
            {
                "queryType": "lucene",
                "luceneQueryType": lucene_query_type,
                "query": lucene_query,
            }
        ],
        "range": {"from": "now-1h", "to": "now"},
    }
    return f"/explore?left={quote(json.dumps(left_payload, separators=(',', ':')))}"


def _lucene_literal(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if re.fullmatch(r"[A-Za-z0-9._@/\-]+", text):
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _convert_query_for_target_signal(query: str, source_signal: str, target_signal: str) -> str:
    if not query or source_signal == target_signal:
        return query

    converted = _normalize_query_prefixes_for_signal(query, target_signal)

    if source_signal == "metrics" and target_signal in {"traces", "logs"}:
        clauses = [c.strip() for c in converted.split(" AND ") if c.strip()]
        valid_clauses = []
        for clause in clauses:
            clean_clause = clause.strip("() ")
            if _looks_like_metric_query(clean_clause) and ":" not in clean_clause:
                continue
            valid_clauses.append(clause)
        
        converted = " AND ".join(valid_clauses) if valid_clauses else "*"

    return converted if converted else "*"


def _materialize_drilldown_query(
    lucene_query: str,
    service_name: str,
    service_namespace: str,
    environment: str,
    has_namespace: bool,
) -> str:
    ns_literal = _lucene_literal(service_namespace) if service_namespace else ""
    query = lucene_query.replace("$serviceName", _lucene_literal(service_name)).replace("$environment", _lucene_literal(environment))

    if has_namespace and service_namespace:
        query = query.replace("$serviceNamespace", ns_literal)
        query = re.sub(
            r'(\bresource\.attributes\.service@namespace\s*:\s*)(?:"(?:\\.|[^"])*"|[^\s\)]+)',
            rf'\1{ns_literal}',
            query,
            flags=re.IGNORECASE,
        )
    else:
        query = query.replace("$serviceNamespace", "")
        query = re.sub(
            r"\s+AND\s+resource\.attributes\.service@namespace:\$serviceNamespace\b",
            "",
            query,
            flags=re.IGNORECASE,
        )
        query = re.sub(
            r"\s+AND\s+resource\.attributes\.service@namespace:(?:\"(?:\\.|[^\"])*\"|[^\s\)]+)",
            "",
            query,
            flags=re.IGNORECASE,
        )

    service_literal = _lucene_literal(service_name)
    query = re.sub(
        r'(\bserviceName\s*:\s*)(?:"(?:\\.|[^"])*"|[^\s\)]+)',
        rf'\1{service_literal}',
        query,
        flags=re.IGNORECASE,
    )
    query = re.sub(
        r'(\bresource\.attributes\.service@name\s*:\s*)(?:"(?:\\.|[^"])*"|[^\s\)]+)',
        rf'\1{service_literal}',
        query,
        flags=re.IGNORECASE,
    )

    if not re.search(r"\bserviceName\s*:", query, flags=re.IGNORECASE):
        query = query.strip()
        if not query or query == "*":
            query = f"serviceName:{service_literal}"
        else:
            query = f"serviceName:{service_literal} AND {query}"

    return _strip_redundant_scope_exists_filters(query, has_namespace=has_namespace)


def _strip_redundant_scope_exists_filters(query: str, has_namespace: bool) -> str:
    if not query:
        return query

    patterns = [
        r"\s+AND\s+\(?_exists_:resource\.attributes\.deployment@environment\)?",
        r"\s+AND\s+\(?_exists_:serviceName\)?",
    ]

    if has_namespace:
        patterns.append(r"\s+AND\s+\(?_exists_:resource\.attributes\.service@namespace\)?")

    for pattern in patterns:
        query = re.sub(pattern, "", query, flags=re.IGNORECASE)

    return query.strip()


def _add_default_trace_drilldown_link(
    panel: dict[str, Any],
    panel_query: str,
    panel_type: str,
    panel_signal_type: str,
    service_lucene_query: str,
    traces_datasource_uid: str,
    logs_datasource_uid: str,
    service_name: str,
    service_namespace: str,
    environment: str,
    has_namespace: bool,
) -> dict[str, Any]:
    if panel_type in {"row", "text", "markdown"}:
        return panel

    drilldown_query = panel_query or service_lucene_query
    if not drilldown_query:
        return panel

    drilldown_query = _materialize_drilldown_query(
        lucene_query=drilldown_query,
        service_name=service_name,
        service_namespace=service_namespace,
        environment=environment,
        has_namespace=has_namespace,
    )

    links = panel.setdefault("links", [])

    def _has_link_title(link_title: str) -> bool:
        return any(isinstance(link, dict) and str(link.get("title", "")) == link_title for link in links)

    signal = (panel_signal_type or "").lower().strip()

    if signal == "metrics":
        if traces_datasource_uid and not _has_link_title("Open Trace Drilldown"):
            trace_query = _convert_query_for_target_signal(drilldown_query, "metrics", "traces")
            links.append({
                "title": "Open Trace Drilldown",
                "url": _build_explore_link(traces_datasource_uid, trace_query, "Logs"),
                "targetBlank": True,
            })
        elif logs_datasource_uid and not _has_link_title("Open Log Drilldown"):
            log_query = _convert_query_for_target_signal(drilldown_query, "metrics", "logs")
            links.append({
                "title": "Open Log Drilldown",
                "url": _build_explore_link(logs_datasource_uid, log_query, "Logs"),
                "targetBlank": True,
            })
    elif signal == "traces":
        if traces_datasource_uid and not _has_link_title("Open Trace Drilldown"):
            links.append({
                "title": "Open Trace Drilldown",
                "url": _build_explore_link(traces_datasource_uid, drilldown_query, "Logs"),
                "targetBlank": True,
            })
        if logs_datasource_uid and not _has_link_title("Open Log Drilldown"):
            log_query = _convert_query_for_target_signal(drilldown_query, "traces", "logs")
            links.append({
                "title": "Open Log Drilldown",
                "url": _build_explore_link(logs_datasource_uid, log_query, "Logs"),
                "targetBlank": True,
            })
    else:
        if logs_datasource_uid and not _has_link_title("Open Log Drilldown"):
            log_query = _convert_query_for_target_signal(drilldown_query, signal, "logs")
            links.append({
                "title": "Open Log Drilldown",
                "url": _build_explore_link(logs_datasource_uid, log_query, "Logs"),
                "targetBlank": True,
            })

    return panel


def _write_dashboard_output(
    service_name: str,
    environment: str,
    dashboard_payload: dict[str, Any],
) -> str:
    outputs_dir = pathlib.Path(__file__).resolve().parent / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    file_name = f"{_safe_name(service_name)}-{_safe_name(environment)}-dashboard-{timestamp}.json"
    output_path = outputs_dir / file_name
    output_path.write_text(json.dumps(dashboard_payload, indent=2), encoding="utf-8")
    return str(output_path)


# ── Step 1: Autonomous Repository & Namespace Discovery ───────────────────────

def scan_repository(repo_path: str) -> dict[str, Any]:
    root = pathlib.Path(repo_path)
    if not root.is_dir():
        return {"error": f"repo_path '{repo_path}' is not a directory"}

    detected_frameworks: set[str] = set()
    metric_names: set[str] = set()
    tracer_names: set[str] = set()
    logger_names: set[str] = set()
    detected_namespaces: set[str] = set()
    detected_service_names: set[str] = set()
    dep_text = ""
    found_metric_call = False
    found_tracer_call = False
    found_logger_call = False

    search_files = [
        "package.json", "pyproject.toml", "requirements.txt", "pom.xml", 
        "build.gradle", "appsettings.json", "application.yml", ".env", "otel-config.yaml"
    ]
    
    for pattern in search_files:
        for f in list(root.rglob(pattern))[:30]:
            if "node_modules" in f.parts or "venv" in f.parts:
                continue
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                dep_text += content.lower()
                
                for match in RE_SERVICE_NAMESPACE_ATTR.findall(content):
                    detected_namespaces.add(str(match))
                for match in RE_MODULE_NAMESPACE_ATTR.findall(content):
                    detected_namespaces.add(str(match))
                detected_service_names |= _extract_repo_service_names(content)
            except OSError:
                pass

    framework_markers = {
        "angular": ["@angular/core", "@angular/router"],
        "react": ["react", "react-dom"],
        "vue": ["vue", "nuxt"],
        "fastapi": ["fastapi", "uvicorn", "starlette"],
        "flask": ["flask"],
        "django": ["django"],
        "spring-boot": ["spring-boot", "org.springframework"],
        "dotnet": ["microsoft.aspnetcore", "microsoft.entityframeworkcore"],
        "express": ["express", "fastify", "nestjs"],
    }

    for fw, markers in framework_markers.items():
        if any(marker in dep_text for marker in markers):
            detected_frameworks.add(fw)

    for ext in ["*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.cs", "*.java", "*.go", "*.json", "*.yaml", "*.yml"]:
        for src_file in list(root.rglob(ext))[:300]:
            if "node_modules" in src_file.parts or "venv" in src_file.parts:
                continue
            try:
                text = src_file.read_text(encoding="utf-8", errors="replace")
                for m in RE_OTEL_COUNTER.finditer(text):
                    metric_names.add(str(m.group(1)))
                for m in RE_OTEL_TRACER.finditer(text):
                    tracer_names.add(str(m.group(1)))
                for m in RE_OTEL_LOGGER.finditer(text):
                    logger_names.add(str(m.group(1)))
                for m in RE_OTEL_NS_CODE.finditer(text):
                    detected_namespaces.add(str(m.group(1)))
                detected_service_names |= _extract_repo_service_names(text)
                if not found_metric_call and RE_OTEL_COUNTER_CALL.search(text):
                    found_metric_call = True
                if not found_tracer_call and RE_OTEL_TRACER_CALL.search(text):
                    found_tracer_call = True
                if not found_logger_call and RE_OTEL_LOGGER_CALL.search(text):
                    found_logger_call = True
            except OSError:
                pass

    has_metrics = bool(metric_names or found_metric_call or any(k in dep_text for k in ["sdk-metrics", "meterprovider", "opentelemetry/api-metrics", "prometheus"]))
    has_traces = bool(tracer_names or found_tracer_call or any(k in dep_text for k in ["sdk-trace", "tracerprovider", "opentelemetry/api", "traceexporter", "jaeger", "zipkin"]))
    has_logs = bool(logger_names or found_logger_call or any(k in dep_text for k in ["sdk-logs", "loggerprovider", "opentelemetry/api-logs", "winston-opentelemetry", "pino-opentelemetry", "logback", "log4j", "winston", "pino", "logging"]))

    if "opentelemetry" in dep_text and not (has_metrics or has_traces or has_logs):
        has_metrics = has_traces = has_logs = True

    primary_namespace = str(sorted(detected_namespaces)[0]) if detected_namespaces else ""
    sorted_service_names = sorted(detected_service_names, key=lambda s: (s.lower(), s))
    primary_service_name = str(sorted_service_names[0]) if sorted_service_names else ""

    return {
        "repo_path": str(repo_path),
        "service_name": primary_service_name,
        "repo_folder_name": str(root.name),
        "discovered_service_namespace": primary_namespace,
        "all_discovered_namespaces": [str(ns) for ns in sorted(detected_namespaces)],
        "all_discovered_service_names": [str(name) for name in sorted_service_names],
        "detected_frameworks": sorted(detected_frameworks),
        "telemetry_facts": {
            "has_metrics": has_metrics,
            "has_traces": has_traces,
            "has_logs": has_logs,
            "available_signals": [s for s, active in [("metrics", has_metrics), ("traces", has_traces), ("logs", has_logs)] if active],
            "metrics_found": [str(m) for m in sorted(metric_names)],
            "tracers_found": [str(t) for t in sorted(tracer_names)],
            "loggers_found": [str(l) for l in sorted(logger_names)],
            "has_opentelemetry_deps": "opentelemetry" in dep_text,
        },
    }


def _deep_find_namespace_values(obj: Any, _depth: int = 0) -> set[str]:
    found: set[str] = set()
    if _depth > 12 or obj is None:
        return found

    if isinstance(obj, dict):
        key_val = obj.get("key")
        if isinstance(key_val, str) and key_val.lower() in {"service.namespace", "service@namespace"}:
            val = obj.get("value")
            if isinstance(val, dict):
                val = val.get("stringValue") or val.get("value") or next(iter(val.values()), None)
            if val is not None:
                found.add(str(val))

        for k, v in obj.items():
            if isinstance(k, str):
                k_lower = k.lower()
                if k_lower in {"service.namespace", "service@namespace"} and v is not None and not isinstance(v, (dict, list)):
                    found.add(str(v))
                elif "namespace" in k_lower and ("service" in k_lower or "module" in k_lower) and v is not None and not isinstance(v, (dict, list)):
                    found.add(str(v))
            found |= _deep_find_namespace_values(v, _depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            found |= _deep_find_namespace_values(item, _depth + 1)

    return found


def _iter_all_dicts(obj: Any, _depth: int = 0):
    if _depth > 12 or obj is None:
        return
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _iter_all_dicts(v, _depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_all_dicts(item, _depth + 1)


def parse_otel_raw_data(file_paths: list[str]) -> dict[str, Any]:
    observed_metrics: set[str] = set()
    observed_spans: set[str] = set()
    observed_logs: set[str] = set()
    observed_fields: set[str] = set()
    observed_namespaces: set[str] = set()
    detected_time_fields: set[str] = set()

    time_field_candidates = {
        "@timestamp", "startTime", "timestamp", "time", "timeUnixNano",
        "start_time", "created_at", "@time", "time_stamp"
    }

    id_field_pattern = re.compile(r"(?:^|[._@])(?:[a-zA-Z0-9_]*id)$", re.IGNORECASE)

    for path_str in file_paths:
        path = pathlib.Path(path_str)
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            try:
                parsed_root = json.loads(content)
            except json.JSONDecodeError:
                parsed_root = [json.loads(l) for l in content.splitlines() if l.strip()]

            observed_namespaces |= _deep_find_namespace_values(parsed_root)

            for rec in _iter_all_dicts(parsed_root):
                if not isinstance(rec, dict):
                    continue
                
                for k, v in list(rec.items()):
                    if id_field_pattern.search(str(k)) and v is not None and not isinstance(v, (dict, list)):
                        rec[k] = str(v)

                observed_fields.update(str(k) for k in rec.keys())

                for key in rec.keys():
                    key_str = str(key)
                    if key_str in time_field_candidates or "time" in key_str.lower() or "date" in key_str.lower():
                        detected_time_fields.add(key_str)
                
                res_attrs = rec.get("resource", {}).get("attributes", {})
                ns = None
                if isinstance(res_attrs, dict):
                    ns = res_attrs.get("service.namespace") or res_attrs.get("service@namespace")
                elif isinstance(res_attrs, list):
                    for kv in res_attrs:
                        if isinstance(kv, dict) and str(kv.get("key", "")).lower() in {"service.namespace", "service@namespace"}:
                            val = kv.get("value")
                            ns = val.get("stringValue") if isinstance(val, dict) else val
                            break
                if not ns:
                    ns = (
                        rec.get("resource.attributes.service@namespace")
                        or rec.get("resource.attributes.service.namespace")
                        or rec.get("resource@attributes@service@namespace")
                    )
                if not ns:
                    for key, val in rec.items():
                        key_lower = str(key).lower()
                        if "namespace" in key_lower and ("service" in key_lower or "module" in key_lower) and val is not None:
                            ns = val
                            break
                if ns is not None:
                    observed_namespaces.add(str(ns))

                name = rec.get("name")
                body = rec.get("body") or rec.get("logRecord") or rec.get("severityText")
                
                if body is not None:
                    observed_logs.add(str(name or "log"))
                elif isinstance(name, str):
                    if "value" in rec:
                        observed_metrics.add(name)
                    else:
                        observed_spans.add(name)
        except (OSError, json.JSONDecodeError):
            continue

    has_metrics = len(observed_metrics) > 0
    has_traces = len(observed_spans) > 0
    has_logs = len(observed_logs) > 0

    _TIME_FIELD_PRIORITY = ["@timestamp", "startTime", "timestamp", "time", "start_time", "@time"]
    recommended_time_field = next(
        (f for f in _TIME_FIELD_PRIORITY if f in detected_time_fields),
        "@timestamp",
    )

    return {
        "has_metrics": has_metrics,
        "has_traces": has_traces,
        "has_logs": has_logs,
        "available_signals": [s for s, active in [("metrics", has_metrics), ("traces", has_traces), ("logs", has_logs)] if active],
        "observed_metrics": [str(m) for m in sorted(observed_metrics)],
        "observed_spans": [str(s) for s in sorted(observed_spans)],
        "observed_logs": [str(l) for l in sorted(observed_logs)],
        "observed_fields": [str(f) for f in sorted(observed_fields)],
        "detected_time_fields": [str(t) for t in sorted(detected_time_fields)],
        "recommended_time_field": str(recommended_time_field),
        "observed_namespaces": [str(ns) for ns in sorted(observed_namespaces)],
    }


# ── Step 2: Advanced Multi-Visualization Dashboard Engine ────────────────────

def _date_histogram_bucket(field: str = "@timestamp", bucket_id: str = "2") -> dict[str, Any]:
    return {
        "type": "date_histogram",
        "id": str(bucket_id),
        "field": str(field),
        "settings": {"interval": "auto", "min_doc_count": "0"},
    }


def _terms_group_by_bucket(field: str, bucket_id: str = "3", size: int = 10, is_percentiles: bool = False) -> dict[str, Any]:
    order_by = "_count" if is_percentiles else "1"
    fld = str(field)
    return {
        "type": "terms",
        "id": fld if fld else str(bucket_id),
        "field": fld,
        "settings": {"size": str(size), "order": "desc", "orderBy": order_by},
    }


_UNIVERSAL_METHOD_OVERRIDES = [
    {"matcher": {"id": "byRegexp", "options": ".*GET.*"}, "properties": [{"id": "color", "value": {"fixedColor": "blue", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*POST.*"}, "properties": [{"id": "color", "value": {"fixedColor": "green", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*PUT.*"}, "properties": [{"id": "color", "value": {"fixedColor": "orange", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*DELETE.*"}, "properties": [{"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*PATCH.*"}, "properties": [{"id": "color", "value": {"fixedColor": "purple", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*200.*"}, "properties": [{"id": "color", "value": {"fixedColor": "green", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*201.*"}, "properties": [{"id": "color", "value": {"fixedColor": "green", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*302.*"}, "properties": [{"id": "color", "value": {"fixedColor": "super-light-blue", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*40[0-9].*"}, "properties": [{"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}}]},
    {"matcher": {"id": "byRegexp", "options": ".*50[0-9].*"}, "properties": [{"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}}]},
]


def _build_advanced_panel(
    panel_id: int,
    title: str,
    description: str,
    panel_type: str,
    query: str,
    datasource_uid: str,
    time_field: str,
    grid_pos: dict[str, int],
    signal_type: str = "metrics",
    group_by_field: str = "",
    allow_percentiles: bool = True,
    text_content: str = "",
    duration_field_hint: str = "",
    warning_threshold: float | int | None = None,
    critical_threshold: float | int | None = None,
) -> dict[str, Any]:
    display_title = _humanize_title(title, query)
    unit_label = _infer_unit(display_title, query)
    attr_prefix = "log.attributes." if signal_type == "logs" else ("metric.attributes." if signal_type == "metrics" else "span.attributes.")
    
    lucene_query_type = "Metric" if signal_type == "metrics" else "Logs"

    if panel_type in {"markdown", "text"}:
        content_text = text_content or f"### {display_title}\n{description}"
        is_html = bool(RE_HTML_TAGS.search(content_text))
        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "text",
            "gridPos": grid_pos,
            "options": {
                "mode": "html" if is_html else "markdown",
                "content": content_text,
                "code": {"language": "plaintext", "showLineNumbers": False, "showMiniMap": False},
            },
        }

    if panel_type == "piechart" or "status code" in display_title.lower() or "method" in display_title.lower():
        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "piechart",
            "gridPos": grid_pos,
            "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
            "targets": [
                {
                    "refId": "A",
                    "queryType": "lucene",
                    "luceneQueryType": lucene_query_type,
                    "query": query,
                    "timeField": time_field,
                    "metrics": [{"id": "1", "type": "count"}],
                    "bucketAggs": [
                        {"type": "terms", "id": "2", "field": f"{attr_prefix}http@method", "settings": {"size": "5", "order": "desc", "orderBy": "1"}},
                        {"type": "terms", "id": "3", "field": f"{attr_prefix}http@status_code", "settings": {"size": "20", "order": "desc", "orderBy": "1"}},
                    ],
                    "format": "table",
                }
            ],
            "fieldConfig": {
                "defaults": {
                    "color": {"mode": "palette-classic"},
                    "custom": {"hideFrom": {"legend": False, "tooltip": False, "viz": False}},
                    "mappings": [],
                    "unit": unit_label,
                },
                "overrides": _UNIVERSAL_METHOD_OVERRIDES,
            },
            "options": {
                "displayLabels": ["value", "percent"],
                "legend": {"displayMode": "table", "placement": "right", "showLegend": True, "values": ["value", "percent"]},
                "pieType": "pie",
                "reduceOptions": {"calcs": ["sum"], "fields": "/.*/", "values": False},
                "tooltip": {"hideZeros": False, "mode": "single", "sort": "none"},
            },
            "transformations": [
                {
                    "id": "rowsToFields",
                    "options": {
                        "mappings": [
                            {"fieldName": f"{attr_prefix}http@status_code", "handlerKey": "field.name"},
                            {"fieldName": "Count", "handlerKey": "field.value"},
                        ]
                    },
                }
            ],
        }

    if panel_type == "barchart":
        group_fields = [f.strip() for f in str(group_by_field).split(",") if f.strip()] if group_by_field else [f"{attr_prefix}component@name"]
        bucket_aggs = [_terms_group_by_bucket(fld, bucket_id=str(2 + idx), is_percentiles=False) for idx, fld in enumerate(group_fields[:2])]

        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "barchart",
            "gridPos": grid_pos,
            "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
            "targets": [
                {
                    "refId": "A",
                    "queryType": "lucene",
                    "luceneQueryType": lucene_query_type,
                    "query": query,
                    "timeField": time_field,
                    "metrics": [{"id": "1", "type": "count"}],
                    "bucketAggs": bucket_aggs,
                    "format": "table",
                }
            ],
            "fieldConfig": {
                "defaults": {"unit": "short", "color": {"mode": "palette-classic"}},
                "overrides": _UNIVERSAL_METHOD_OVERRIDES,
            },
            "options": {
                "orientation": "horizontal",
                "showValue": "auto",
                "legend": {"displayMode": "list", "placement": "bottom"},
                "tooltip": {"mode": "single", "sort": "none"},
            },
        }

    if panel_type == "table":
        group_fields = [f.strip() for f in str(group_by_field).split(",") if f.strip()] if group_by_field else []
        bucket_aggs = [_terms_group_by_bucket(fld, bucket_id=str(2 + idx), size=100, is_percentiles=False) for idx, fld in enumerate(group_fields[:2])]

        metrics = [{"id": "1", "type": "count"}] if group_fields else []

        if not metrics and not bucket_aggs:
            metrics = [{"id": "1", "type": "raw_data", "settings": {"order": "desc", "size": "500", "useTimeRange": True}}]
            bucket_aggs = [_date_histogram_bucket(time_field, bucket_id="2")]

        transformations = []
        if signal_type in {"logs", "traces"} and not group_fields:
            transformations.extend([
                {
                    "id": "filterFieldsByName",
                    "options": {
                        "include": {
                            "names": [
                                "time", "body", "serviceName", "instrumentationScope.name",
                                "log.attributes.tenantId", "log.attributes.exception@message",
                                "log.attributes.exception@stacktrace", "resource.attributes.deployment@environment",
                            ]
                        }
                    },
                },
                {
                    "id": "organize",
                    "options": {
                        "excludeByName": {"instrumentationScope.name": True},
                        "includeByName": {},
                        "indexByName": {
                            "time": 0, "serviceName": 1, "body": 2,
                            "log.attributes.tenantId": 3, "log.attributes.exception@message": 4,
                            "resource.attributes.deployment@environment": 5,
                        },
                        "renameByName": {},
                    },
                },
            ])

        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "table",
            "gridPos": grid_pos,
            "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
            "targets": [
                {
                    "refId": "A",
                    "queryType": "lucene",
                    "luceneQueryType": "RawData" if (not group_fields and signal_type in {"logs", "traces"}) else lucene_query_type,
                    "query": query,
                    "timeField": time_field,
                    "metrics": metrics,
                    "bucketAggs": bucket_aggs,
                    "format": "table",
                }
            ],
            "fieldConfig": {
                "defaults": {
                    "unit": "short" if group_fields else "none",
                    "color": {"mode": "palette-classic" if group_fields else "thresholds"},
                },
                "overrides": [],
            },
            "options": {"showHeader": True, "cellHeight": "sm", "footer": {"show": False}},
            "transformations": transformations,
        }

    if panel_type == "logs":
        transformations = []
        if signal_type == "logs" or "error" in query.lower() or "fail" in query.lower():
            transformations.append({
                "id": "filterFieldsByName",
                "options": {
                    "include": {
                        "names": [
                            "time", "body", "severityNumber",
                            "log.attributes.exception@message",
                            "log.attributes.exception@stacktrace", "serviceName",
                        ]
                    }
                }
            })

        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "logs",
            "gridPos": grid_pos,
            "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
            "targets": [
                {
                    "refId": "A",
                    "queryType": "lucene",
                    "luceneQueryType": "Logs",
                    "query": query,
                    "timeField": time_field,
                    "metrics": [{"id": "1", "type": "logs"}],
                    "bucketAggs": [{"field": time_field, "id": "2", "settings": {"interval": "auto"}, "type": "date_histogram"}],
                    "format": "logs",
                }
            ],
            "fieldConfig": {"defaults": {}, "overrides": []},
            "options": {
                "showLabels": False,
                "wrapLogMessage": True,
                "enableLogDetails": True,
                "showTime": True,
                "sortOrder": "Descending",
            },
            "transformations": transformations,
        }

    title_or_desc = f"{title} {description} {query}".lower()
    
    # Precise Latency vs Count Intent Disambiguation
    is_counting = _is_counting_intent(display_title, description, query)
    is_latency_panel = not is_counting and any(k in title_or_desc for k in ["latency", "duration", "response time", "delay", "slowest", "slow", "p50", "p90", "p95", "p99", "percentile", "durationinnanos", "@duration_ms"])
    is_slo_panel = "error rate above" in display_title.lower() or "slo threshold" in display_title.lower()

    scale_multiplier = 1000000 if (is_latency_panel and signal_type in {"traces", "logs"}) else 1

    def _build_threshold_steps(
        warn_val: float | int | None,
        crit_val: float | int | None,
        default_warn: float | int | None = None,
        default_crit: float | int | None = None,
        is_slo: bool = False,
    ) -> list[dict[str, Any]]:
        base_color = "dark-orange" if is_slo else "green"
        steps = [{"color": base_color, "value": None}]
        effective_warn = warn_val if warn_val is not None else default_warn
        effective_crit = crit_val if crit_val is not None else default_crit

        mult = scale_multiplier if is_latency_panel else 1

        if effective_warn is not None:
            steps.append({"color": "yellow", "value": effective_warn * mult})
        if effective_crit is not None:
            steps.append({"color": "red", "value": effective_crit * mult})

        return steps

    if panel_type == "stat":
        group_fields = [f.strip() for f in str(group_by_field).split(",") if f.strip()] if group_by_field else []
        bucket_aggs = [_terms_group_by_bucket(fld, bucket_id=str(3 + idx), is_percentiles=False) for idx, fld in enumerate(group_fields[:1])]
        bucket_aggs.append(_date_histogram_bucket(time_field, bucket_id=str(3 + len(bucket_aggs))))

        metric_type = "count" if is_counting else "avg"
        
        target_field = "durationInNanos" if (is_latency_panel and signal_type in {"traces", "logs"}) else (duration_field_hint if duration_field_hint else "value")
        metrics = [{"id": "1", "type": metric_type, "field": target_field if metric_type == "avg" else ""}]

        stat_unit = "ns" if (target_field == "durationInNanos" and is_latency_panel) else unit_label
        default_stat_warn = 500 if (target_field == "durationInNanos" and is_latency_panel) else None
        default_stat_crit = 2000 if (target_field == "durationInNanos" and is_latency_panel) else None

        stat_steps = _build_threshold_steps(warning_threshold, critical_threshold, default_stat_warn, default_stat_crit, is_slo=is_slo_panel)

        effective_query = query
        if is_latency_panel and signal_type in {"traces", "logs"} and "_exists_:durationInNanos" not in effective_query:
            effective_query = f"{effective_query} AND (_exists_:durationInNanos)"

        return {
            "id": panel_id,
            "title": display_title,
            "description": description,
            "type": "stat",
            "gridPos": grid_pos,
            "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
            "targets": [
                {
                    "refId": "A",
                    "queryType": "lucene",
                    "luceneQueryType": lucene_query_type,
                    "query": effective_query,
                    "timeField": time_field,
                    "metrics": metrics,
                    "bucketAggs": bucket_aggs,
                    "format": "time_series",
                }
            ],
            "fieldConfig": {
                "defaults": {
                    "unit": stat_unit,
                    "color": {"mode": "thresholds"},
                    "thresholds": {"mode": "absolute", "steps": stat_steps},
                },
                "overrides": [],
            },
            "options": {
                "reduceOptions": {"values": False, "calcs": ["lastNotNull"], "fields": ""},
                "orientation": "auto",
                "textMode": "auto",
                "colorMode": "value",
                "graphMode": "area",
                "justifyMode": "auto",
            },
        }

    is_percentiles = (allow_percentiles or is_latency_panel) and not is_counting
    is_p95_only = "p95" in title_or_desc

    percents_array = ["95"] if is_p95_only else ["50", "90", "95", "99"]

    group_fields = [f.strip() for f in str(group_by_field).split(",") if f.strip()] if group_by_field else []
    bucket_aggs = [_terms_group_by_bucket(fld, bucket_id=str(3 + idx), is_percentiles=is_percentiles) for idx, fld in enumerate(group_fields[:1])]
    bucket_aggs.append(_date_histogram_bucket(time_field, bucket_id=str(3 + len(bucket_aggs))))

    metrics = [{"id": "1", "type": "count"}]
    target_field = "value"

    if is_percentiles:
        if signal_type == "metrics":
            target_field = "value"
            metrics = [{
                "id": "1",
                "type": "percentiles",
                "field": target_field,
                "settings": {"percents": percents_array}
            }]
        elif signal_type in {"traces", "logs"}:
            target_field = "durationInNanos" if is_latency_panel else (duration_field_hint or "value")
            metrics = [{
                "id": "1",
                "type": "percentiles",
                "field": target_field,
                "settings": {"percents": percents_array}
            }]
    elif signal_type == "metrics":
        if not is_counting:
            target_field = "value"
            metrics = [{"id": "1", "type": "avg", "field": target_field}]
    elif signal_type in {"traces", "logs"}:
        if not is_counting:
            target_field = "durationInNanos" if is_latency_panel else (duration_field_hint or "value")
            metrics = [{"id": "1", "type": "avg", "field": target_field}]

    panel_unit = "ns" if (target_field == "durationInNanos" and is_latency_panel) else unit_label

    default_ts_warn = 500 if (target_field == "durationInNanos" and is_latency_panel) else None
    default_ts_crit = 2000 if (target_field == "durationInNanos" and is_latency_panel) else None

    ts_steps = _build_threshold_steps(warning_threshold, critical_threshold, default_ts_warn, default_ts_crit, is_slo=is_slo_panel)

    panel_thresholds = {
        "mode": "absolute",
        "steps": ts_steps,
    }

    panel_threshold_style = {"mode": "line"} if len(ts_steps) > 1 else {"mode": "off"}

    panel_overrides = list(_UNIVERSAL_METHOD_OVERRIDES)

    if is_slo_panel:
        color_index = (panel_id - 1) % len(SLO_ERROR_RED_GRADIENT)
        assigned_color = SLO_ERROR_RED_GRADIENT[color_index]
        panel_overrides.append({
            "matcher": {"id": "byRegexp", "options": ".*"},
            "properties": [{"id": "color", "value": {"fixedColor": assigned_color, "mode": "fixed"}}],
        })

    effective_query = query
    if is_latency_panel and signal_type in {"traces", "logs"} and "_exists_:durationInNanos" not in effective_query:
        effective_query = f"{effective_query} AND (_exists_:durationInNanos)"

    return {
        "id": panel_id,
        "title": display_title,
        "description": description,
        "type": "timeseries",
        "gridPos": grid_pos,
        "datasource": {"type": "grafana-opensearch-datasource", "uid": datasource_uid},
        "targets": [
            {
                "refId": "A",
                "queryType": "lucene",
                "luceneQueryType": lucene_query_type,
                "query": effective_query,
                "timeField": time_field,
                "metrics": metrics,
                "bucketAggs": bucket_aggs,
                "format": "time_series",
            }
        ],
        "fieldConfig": {
            "defaults": {
                "unit": panel_unit,
                "color": {"mode": "palette-classic"},
                "thresholds": panel_thresholds,
                "custom": {
                    "thresholdsStyle": panel_threshold_style,
                },
            },
            "overrides": panel_overrides,
        },
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "single", "sort": "none"},
        },
    }


def generate_grafana_dashboard(
    service_name: str,
    environment: str,
    dynamic_categories: list[dict[str, Any]],
    repo_scanned_service_name: str = "",
    service_namespace: str = "",
    namespace_in_telemetry: bool = False,
    allow_percentiles: bool = True,
    available_signals: list[str] | None = None,
    time_field_override: str = "",
    repo_scan_metrics: list[str] | None = None,
    raw_data_fields: list[str] | None = None,
) -> dict[str, Any]:
    requested_service_name = str(service_name).strip()
    scanned_service_name = str(repo_scanned_service_name).strip()
    service_name_source = "user_prompt" if requested_service_name else "repo_scan"
    service_name = requested_service_name or scanned_service_name
    if not service_name:
        raise ValueError("service_name must be provided by user prompt or repo scanning (serviceName/service.name).")

    environment = str(environment)
    service_namespace = str(service_namespace) if service_namespace else ""

    effective_env = _normalize_environment(environment) or "test"
    has_namespace = bool(service_namespace and service_namespace.strip()) and namespace_in_telemetry
    effective_namespace = service_namespace.strip() if has_namespace else ""

    valid_signals = {str(s).strip().lower() for s in available_signals if s} if available_signals else {"metrics", "traces", "logs"}

    metrics_ds, logs_ds, traces_ds = ASTROLABE_DATASOURCES["metrics"], ASTROLABE_DATASOURCES["logs"], ASTROLABE_DATASOURCES["traces"]

    metrics_uid = _apply_env_template(metrics_ds["uid"], effective_env)
    logs_uid = _apply_env_template(logs_ds["uid"], effective_env)
    traces_uid = _apply_env_template(traces_ds["uid"], effective_env)

    panels: list[dict[str, Any]] = []
    panel_id = 1
    row = 0

    rendered_signal_counts: dict[str, int] = {"metrics": 0, "traces": 0, "logs": 0}
    known_repo_metrics = {str(m).strip().lower() for m in (repo_scan_metrics or []) if m}
    known_raw_field_keys = {str(f).strip().lower().rsplit(".", 1)[-1].rsplit("@", 1)[-1] for f in (raw_data_fields or []) if f}

    service_lucene = "serviceName:$serviceName AND resource.attributes.service@namespace:$serviceNamespace AND resource.attributes.deployment@environment:$environment" if has_namespace else "serviceName:$serviceName"

    for cat in dynamic_categories:
        cat_name = str(cat.get("name", "Observability Category"))
        question = str(cat.get("operational_question", ""))
        recommended_panels = cat.get("recommended_panels", [])

        filtered_panels = []
        dropped_signal_panels = []
        for p_cfg in recommended_panels:
            p_desc = str(p_cfg.get("description", ""))
            p_type = str(p_cfg.get("panel_type", "timeseries")).lower()
            p_metric = str(p_cfg.get("target_metric_or_field", "*"))
            p_signal_type = str(p_cfg.get("signal_type", "")).lower()

            if p_type in {"markdown", "text"}:
                filtered_panels.append((p_cfg, "traces"))
                continue

            if p_desc:
                desc_signal = _extract_signal_type_from_description(p_desc, "")
                if desc_signal:
                    p_signal_type = desc_signal

            p_metric_clean = _clean_lucene_query(p_metric)

            log_keywords = ["body", "severity", "logrecord", "message", "log."]
            metric_like_query = _looks_like_metric_query(p_metric_clean)
            query_tokens = _extract_query_tokens(p_metric_clean)
            metric_from_repo_scan = bool(known_repo_metrics and (query_tokens & known_repo_metrics))

            if metric_from_repo_scan or metric_like_query:
                sig_type = "metrics"
            elif p_signal_type == "traces" or "span" in p_metric_clean.lower() or "trace" in p_metric_clean.lower() or (p_desc and "traces" in p_desc.lower()):
                sig_type = "traces"
            elif p_signal_type == "logs" or p_type == "logs" or any(k in p_metric_clean.lower() for k in log_keywords) or (p_desc and "logs" in p_desc.lower()):
                sig_type = "logs"
            elif p_signal_type == "metrics":
                sig_type = "metrics"
            elif p_type in {"table", "logs"}:
                sig_type = p_signal_type if p_signal_type in {"traces", "logs"} else ("logs" if p_type == "logs" else "metrics")
            else:
                sig_type = "traces"

            if sig_type in valid_signals:
                filtered_panels.append((p_cfg, sig_type))
            else:
                dropped_signal_panels.append((p_cfg, sig_type))

        has_data_panel = any(str(p.get("panel_type", "")).lower() not in {"markdown", "text"} for p, _ in filtered_panels)

        if not has_data_panel and dropped_signal_panels:
            for p_cfg, inferred_sig in dropped_signal_panels:
                p_type = str(p_cfg.get("panel_type", "timeseries")).lower()
                if p_type in {"markdown", "text"}:
                    filtered_panels.append((p_cfg, inferred_sig))
                    continue

                if inferred_sig == "logs":
                    fallback_sig = "logs" if "logs" in valid_signals else ("traces" if "traces" in valid_signals else "metrics")
                elif inferred_sig == "traces":
                    fallback_sig = "traces" if "traces" in valid_signals else ("logs" if "logs" in valid_signals else "metrics")
                else:
                    fallback_sig = "metrics" if "metrics" in valid_signals else ("traces" if "traces" in valid_signals else "logs")

                filtered_panels.append((p_cfg, fallback_sig))

        if not filtered_panels:
            continue

        panels.append({
            "id": panel_id,
            "title": _humanize_title(cat_name, cat_name),
            "type": "row",
            "collapsed": False,
            "gridPos": {"h": 1, "w": 24, "x": 0, "y": row},
        })
        panel_id += 1
        row += 1

        for idx, (p_cfg, sig_type) in enumerate(filtered_panels):
            p_title = str(p_cfg.get("title", f"Panel {idx + 1}"))
            p_desc = str(p_cfg.get("description", ""))
            p_type = str(p_cfg.get("panel_type", "timeseries")).lower()
            p_metric = str(p_cfg.get("target_metric_or_field", "*"))
            p_group_by = str(p_cfg.get("group_by_field", ""))
            p_text_content = str(p_cfg.get("text_content", ""))
            p_warn = p_cfg.get("warning_threshold")
            p_crit = p_cfg.get("critical_threshold")

            if p_desc:
                desc_query = _extract_query_from_description(p_desc, "")
                if desc_query and desc_query != "*":
                    p_metric = desc_query

            p_metric_clean = _clean_lucene_query(p_metric or "*")

            p_duration_field_hint = ""
            if known_raw_field_keys and p_metric_clean.strip().lower() in known_raw_field_keys:
                raw_field = p_metric_clean.strip()
                if any(k in raw_field.lower() for k in ["duration", "latency", "elapsed", "nanos", "_ms", "responsetime"]):
                    p_duration_field_hint = raw_field
                p_metric_clean = "*"

            time_field = "time" if sig_type == "logs" else "startTime"
            ds_uid = logs_uid if sig_type == "logs" else (traces_uid if sig_type == "traces" else metrics_uid)

            p_type, p_metric_clean, p_group_by = _enforce_panel_alignment(
                panel_title=p_title,
                panel_description=p_desc,
                panel_type=p_type,
                signal_type=sig_type,
                metric_query=p_metric_clean,
                group_by_field=p_group_by,
            )

            if p_group_by:
                p_group_by = _normalize_group_by_for_signal(p_group_by.strip(), sig_type)

            p_metric_clean = _normalize_query_prefixes_for_signal(p_metric_clean, sig_type)

            query = f"{service_lucene} AND ({p_metric_clean})" if (p_metric_clean and p_metric_clean != "*") else service_lucene
            query = _strip_redundant_scope_exists_filters(query, has_namespace=has_namespace)

            col = idx % 2
            p_row = row + (idx // 2) * 8

            rich_description = _generate_rich_description(
                title=p_title,
                user_description=p_desc,
                operational_question=question,
                signal_type=sig_type,
                metric_query=p_metric_clean,
            )

            panels.append(
                _add_default_trace_drilldown_link(
                    panel=_build_advanced_panel(
                        panel_id=panel_id,
                        title=p_title,
                        description=rich_description,
                        panel_type=p_type,
                        query=query,
                        datasource_uid=ds_uid,
                        time_field=time_field,
                        grid_pos={"h": 8, "w": 12, "x": col * 12, "y": p_row},
                        signal_type=sig_type,
                        group_by_field=p_group_by,
                        allow_percentiles=allow_percentiles,
                        text_content=p_text_content,
                        duration_field_hint=p_duration_field_hint,
                        warning_threshold=p_warn,
                        critical_threshold=p_crit,
                    ),
                    panel_query=query,
                    panel_type=p_type,
                    panel_signal_type=sig_type,
                    service_lucene_query=service_lucene,
                    traces_datasource_uid=traces_uid if "traces" in valid_signals else "",
                    logs_datasource_uid=logs_uid if "logs" in valid_signals else "",
                    service_name=service_name,
                    service_namespace=effective_namespace,
                    environment=effective_env,
                    has_namespace=has_namespace,
                )
            )

            if p_type not in {"markdown", "text"} and sig_type in rendered_signal_counts:
                rendered_signal_counts[sig_type] += 1

            panel_id += 1

        row += ((len(filtered_panels) + 1) // 2) * 8

    non_zero_signals = [s for s, c in rendered_signal_counts.items() if c > 0]
    
    if "traces" in valid_signals and "metrics" in valid_signals:
        variable_signal = "traces"
    elif non_zero_signals:
        variable_signal = max(non_zero_signals, key=lambda s: rendered_signal_counts[s])
    else:
        variable_signal = next((c for c in ("traces", "logs", "metrics") if c in valid_signals), "traces")

    variable_datasource_uid = {"traces": traces_uid, "metrics": metrics_uid, "logs": logs_uid}[variable_signal]

    if has_namespace:
        env_var_query = "resource.attributes.service@namespace:$serviceNamespace"
        service_name_var = {
            "current": {"text": service_name, "value": service_name},
            "datasource": {"type": "grafana-opensearch-datasource", "uid": variable_datasource_uid},
            "definition": '{"find": "terms", "field": "serviceName", "size": 1000, "query": "resource.attributes.service@namespace:$serviceNamespace"}',
            "description": "Service names matching the namespace",
            "allValue": "*",
            "includeAll": True,
            "label": "Service Name",
            "name": "serviceName",
            "options": [],
            "query": '{"find": "terms", "field": "serviceName", "size": 1000, "query": "resource.attributes.service@namespace:$serviceNamespace"}',
            "refresh": 1,
            "type": "query",
        }
    else:
        env_var_query = "resource.attributes.service@name:$serviceName"
        service_name_var = {
            "current": {"text": service_name, "value": service_name},
            "description": "Target service name.",
            "hide": 2,
            "label": "Service Name",
            "name": "serviceName",
            "query": service_name,
            "skipUrlSync": True,
            "type": "constant",
        }

    env_query_json = json.dumps({"find": "terms", "field": "resource.attributes.deployment@environment", "size": 1000, "query": env_var_query})

    templating_list = [
        {
            "current": {"text": str(effective_namespace or service_name), "value": str(effective_namespace or service_name)},
            "description": "Autodiscovered Service Namespace / Module ID for the repository.",
            "hide": 2,
            "label": "Module ID",
            "name": "serviceNamespace",
            "query": str(effective_namespace or service_name),
            "skipUrlSync": True,
            "type": "constant",
        },
        service_name_var,
        {
            "allowCustomValue": False,
            "current": {"text": effective_env.upper(), "value": effective_env.upper()},
            "datasource": {"type": "grafana-opensearch-datasource", "uid": variable_datasource_uid},
            "definition": env_query_json,
            "allValue": "*",
            "includeAll": True,
            "label": "Environment",
            "name": "environment",
            "options": [],
            "query": env_query_json,
            "refresh": 1,
            "type": "query",
        },
    ]

    title_namespace_suffix = f" (Namespace: {effective_namespace})" if has_namespace else ""

    dashboard = {
        "uid": _grafana_uid(service_name, effective_env),
        "title": f"{service_name}{title_namespace_suffix} - Health Overview",
        "tags": ["mcp-generated", service_name],
        "schemaVersion": 39,
        "timezone": "browser",
        "refresh": "30s",
        "time": {"from": "now-7d", "to": "now"},
        "templating": {"list": templating_list},
        "panels": panels,
    }

    output_path = _write_dashboard_output(service_name, effective_env, dashboard)
    return {
        "service_name": service_name,
        "service_name_source": service_name_source,
        "service_namespace": effective_namespace,
        "environment": effective_env,
        "available_signals": sorted(valid_signals),
        "output_file": output_path,
        "dashboard": dashboard,
    }


# ── Step 3: MCP Tool Registry ────────────────────────────────────────────────

TOOLS: dict[str, dict[str, Any]] = {
    "get_system_prompt": {
        "description": "Returns system instructions directing the AI client on how to discover namespaces and reason about frameworks.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    "scan_repository": {
        "description": "Autonomously scans repository path to discover service.namespace / module ID, frameworks, and telemetry facts (metrics, traces, logs).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local file system directory path to scan."}
            },
            "required": ["repo_path"],
            "additionalProperties": False,
        },
    },
    "parse_otel_raw_data": {
        "description": "Extracts observed fields, metrics, trace names, logs, resource namespaces, and timestamp fields from raw OTel export files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of file paths containing OTel export records.",
                }
            },
            "required": ["file_paths"],
            "additionalProperties": False,
        },
    },
    "generate_grafana_dashboard": {
        "description": "Generates an advanced Grafana dashboard JSON model utilizing the autodiscovered service namespace and existing signal types.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "service_name": {"type": "string", "description": "Primary service name from user prompt. If empty, repo_scanned_service_name is used."},
                "repo_scanned_service_name": {"type": "string", "description": "Fallback service name discovered by scan_repository from fields like serviceName/service.name."},
                "environment": {"type": "string"},
                "service_namespace": {"type": "string", "description": "Pass ONLY the exact value returned in 'discovered_service_namespace' by scan_repository. Leave empty string if scan_repository returned empty — do NOT infer or derive from folder name, repo path, or any other source."},
                "namespace_in_telemetry": {"type": "boolean", "description": "Set true ONLY when service_namespace appears in the 'observed_namespaces' list returned by parse_otel_raw_data. If parse_otel_raw_data was not run or the namespace is absent from observed_namespaces, leave false. Controls whether $serviceNamespace/$environment filters are added to all panel queries."},
                "time_field_override": {"type": "string", "description": "Pass the 'recommended_time_field' value returned by parse_otel_raw_data. It resolves OpenSearch-native field priority (@timestamp > startTime > timestamp) so all date_histogram buckets and panel timeField values use the correct index field. Do NOT pass raw detected_time_fields values directly — those are JSON export field names, not necessarily the OpenSearch index field."},
                "allow_percentiles": {
                    "type": "boolean",
                    "description": "Optional. Defaults to true. Setting true allows percentile panels (p50/p90/p95/p99) to render.",
                },
                "available_signals": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["metrics", "traces", "logs"]},
                    "description": "Optional list of existing telemetry signal types in the repo (e.g., ['metrics', 'traces', 'logs']). Only panels matching these signals will be generated.",
                },
                "repo_scan_metrics": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional metric names discovered by scan_repository.telemetry_facts.metrics_found. When a panel query contains one of these names, the panel is forced to metrics datasource routing.",
                },
                "raw_data_fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Pass the 'observed_fields' list returned by parse_otel_raw_data. These are raw JSON column/key names (e.g. durationInNanos, traceId), not searchable values. If a panel's target_metric_or_field is a bare token matching one of these keys, it is replaced with '*' since matching a column name as literal text never returns data.",
                },
                "dynamic_categories": {
                    "type": "array",
                    "description": "Categories dynamically synthesized by AI Client.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "operational_question": {"type": "string"},
                            "recommended_panels": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "title": {"type": "string"},
                                        "description": {"type": "string"},
                                        "panel_type": {
                                            "type": "string",
                                            "enum": ["markdown", "text", "stat", "barchart", "piechart", "table", "timeseries", "logs"],
                                            "description": "Use 'table' or 'logs' for raw event lists and diagnostic log dumps."
                                        },
                                        "signal_type": {
                                            "type": "string",
                                            "enum": ["metrics", "logs", "traces"],
                                        },
                                        "target_metric_or_field": {"type": "string"},
                                        "group_by_field": {"type": "string"},
                                        "text_content": {"type": "string"},
                                        "warning_threshold": {
                                            "type": "number",
                                            "description": "Optional warning threshold value (e.g., 500 for ms, 1 for SLO error %).",
                                        },
                                        "critical_threshold": {
                                            "type": "number",
                                            "description": "Optional critical threshold value (e.g., 2000 for ms, 5 for SLO error %).",
                                        },
                                    },
                                    "required": ["title", "panel_type"],
                                },
                            },
                        },
                        "required": ["name", "operational_question", "recommended_panels"],
                    },
                },
            },
            "required": ["service_name", "environment", "dynamic_categories"],
            "additionalProperties": False,
        },
    },
}


# ── Step 4: Stdio MCP Protocol Handler ───────────────────────────────────────

def _read_message() -> dict[str, Any] | None:
    first_line = sys.stdin.buffer.readline()
    if not first_line:
        return None
    stripped = first_line.strip()
    if stripped.startswith(b"{"):
        try:
            return json.loads(stripped.decode("utf-8"))
        except json.JSONDecodeError:
            pass
    headers: dict[str, str] = {}
    line = first_line
    while True:
        if line in (b"\r\n", b"\n"):
            break
        text = line.decode("ascii", errors="ignore").strip()
        if ":" in text:
            key, value = text.split(":", 1)
            headers[key.lower().strip()] = value.strip()
        line = sys.stdin.buffer.readline()
        if not line:
            return None
    content_length = int(headers.get("content-length", "0"))
    if content_length <= 0:
        return None
    body = sys.stdin.buffer.read(content_length)
    return json.loads(body.decode("utf-8")) if body else None


def _send_response(request_id: Any, result: dict[str, Any]) -> None:
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    sys.stdout.buffer.write((json.dumps(response) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def _send_error(request_id: Any, code: int, message: str) -> None:
    response = {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
    sys.stdout.buffer.write((json.dumps(response) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def _tool_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": False}


def _handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    global _SYSTEM_PROMPT_BOOTSTRAPPED

    if name == "get_system_prompt":
        _SYSTEM_PROMPT_BOOTSTRAPPED = True
        return _tool_result(_load_system_prompt())

    if not _SYSTEM_PROMPT_BOOTSTRAPPED:
        raise ValueError("get_system_prompt must be called first when beginning a chat session.")

    if name == "scan_repository":
        return _tool_result(scan_repository(repo_path=arguments["repo_path"]))

    if name == "parse_otel_raw_data":
        return _tool_result(parse_otel_raw_data(arguments["file_paths"]))

    if name == "generate_grafana_dashboard":
        return _tool_result(
            generate_grafana_dashboard(
                service_name=arguments["service_name"],
                environment=arguments["environment"],
                dynamic_categories=arguments["dynamic_categories"],
                repo_scanned_service_name=arguments.get("repo_scanned_service_name", ""),
                service_namespace=arguments.get("service_namespace", ""),
                namespace_in_telemetry=arguments.get("namespace_in_telemetry", False),
                allow_percentiles=arguments.get("allow_percentiles", True),
                available_signals=arguments.get("available_signals"),
                time_field_override=arguments.get("time_field_override", ""),
                repo_scan_metrics=arguments.get("repo_scan_metrics"),
                raw_data_fields=arguments.get("raw_data_fields"),
            )
        )

    raise ValueError(f"Unknown tool: {name}")


def serve_stdio() -> None:
    global _SYSTEM_PROMPT_BOOTSTRAPPED

    while True:
        request = _read_message()
        if request is None:
            break

        method = request.get("method")
        request_id = request.get("id")
        params = request.get("params", {})

        if request_id is None:
            continue

        try:
            if method == "initialize":
                _SYSTEM_PROMPT_BOOTSTRAPPED = False
                _send_response(
                    request_id,
                    {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "telemetry-advisor-mcp", "version": "3.0.0"},
                    },
                )
            elif method == "tools/list":
                tool_defs = [
                    {"name": name, "description": cfg["description"], "inputSchema": cfg["inputSchema"]}
                    for name, cfg in TOOLS.items()
                ]
                _send_response(request_id, {"tools": tool_defs})
            elif method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments", {})
                result = _handle_tool_call(tool_name, arguments)
                _send_response(request_id, result)
            elif method == "ping":
                _send_response(request_id, {})
            else:
                _send_error(request_id, -32601, f"Method not found: {method}")
        except Exception as exc:
            _send_error(request_id, -32000, str(exc))


if __name__ == "__main__":
    sys.stderr.write("telemetry-advisor-mcp running (Signal availability & Log routing enabled)\n")
    sys.stderr.flush()
    serve_stdio()