"""
Enterprise BI Studio — Backend logic v3.
Changes vs v2:
  * NEW: Strategic mode. Detects questions like "how can I improve X" and
    plans 5-8 analytical queries instead of one. Synthesises the results
    into a structured IVF industry strategic report.
  * NEW: IVF analyst persona with India market benchmarks baked in.
  * NEW: auto_fix_sql() defensively wraps fully-qualified table names in
    backticks if the model forgets them.
  * Everything from v2 retained: schema profiling, self-repair, empty
    result diagnostics, result-shape detection (single_metric / metric_row
    / tabular).

Env variables:
  BQ_PROJECT_ID    default: my-project-15735-496819
  BQ_DATASET_ID    default: my_business_data
  GEMINI_API_KEY   REQUIRED
  GEMINI_MODEL     default: gemini-2.5-flash
"""

import os
import re
import json
from google.cloud import bigquery
import google.generativeai as genai

PROJECT_ID = os.environ.get("BQ_PROJECT_ID", "my-project-15735-496819")
DATASET_ID = os.environ.get("BQ_DATASET_ID", "my_business_data")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-pro-preview-customtools")

EXPOSED_TABLES = [
    "table_21_Revenue",
    "table_17_Footfall",
    "table_22_Pharmacy",
    "table_24_Center_Master",
]

ENUM_COLUMNS = {
    "table_21_Revenue":     ["Cluster", "MainGroup"],
    "table_17_Footfall":    ["Cluster", "Category", "ClinicType", "VisitCategoryName"],
    "table_22_Pharmacy":    ["Cluster"],
    "table_24_Center_Master": ["Cluster_Name"],
}

ENUM_CAP = 60
CENTER_SAMPLE_CAP = 80

_bq_client = None
_gemini_ready = False


# ────────────────────────── Client setup ──────────────────────────

def get_bq_client():
    global _bq_client
    if _bq_client is None:
        _bq_client = bigquery.Client(project=PROJECT_ID)
    return _bq_client


def configure_gemini():
    global _gemini_ready
    if _gemini_ready:
        return
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "GEMINI_API_KEY is not set. Run: export GEMINI_API_KEY=your_new_key"
        )
    genai.configure(api_key=key)
    _gemini_ready = True


def fqtn(table):
    return f"`{PROJECT_ID}.{DATASET_ID}.{table}`"


# ────────────────────────── BigQuery helpers ──────────────────────────

FQTN_NO_BACKTICK_RE = re.compile(
    r"(?<!`)(" + re.escape(PROJECT_ID) + r"\." + re.escape(DATASET_ID) + r"\.[a-zA-Z0-9_]+)(?!`)"
)


def auto_fix_sql(sql):
    """If the model forgot backticks around `project.dataset.table`, add them."""
    if not sql:
        return sql
    return FQTN_NO_BACKTICK_RE.sub(r"`\1`", sql)


def run_query(sql, max_bytes_billed=10 * 1024 * 1024 * 1024):
    try:
        sql = auto_fix_sql(sql)
        client = get_bq_client()
        job_config = bigquery.QueryJobConfig(
            use_legacy_sql=False,
            maximum_bytes_billed=max_bytes_billed,
        )
        job = client.query(sql, job_config=job_config)
        rows = [dict(r.items()) for r in job.result()]
        return rows, None
    except Exception as e:
        return None, str(e)


def get_table_schema(table_name):
    client = get_bq_client()
    tbl = client.get_table(f"{PROJECT_ID}.{DATASET_ID}.{table_name}")
    return [{"name": f.name, "type": f.field_type} for f in tbl.schema]


# ────────────────────────── Schema profiling ──────────────────────────

def profile_dataset():
    profile = {}
    for tbl in EXPOSED_TABLES:
        try:
            schema = get_table_schema(tbl)
            cols = {s["name"] for s in schema}

            enums = {}
            for col in ENUM_COLUMNS.get(tbl, []):
                if col not in cols:
                    continue
                sql = (
                    f"SELECT DISTINCT {col} AS v FROM {fqtn(tbl)} "
                    f"WHERE {col} IS NOT NULL ORDER BY v LIMIT {ENUM_CAP + 1}"
                )
                rows, _ = run_query(sql)
                if rows:
                    enums[col] = [str(r["v"]) for r in rows[:ENUM_CAP]]

            month_samples = []
            if "Month" in cols:
                rows, _ = run_query(
                    f"SELECT DISTINCT Month AS v FROM {fqtn(tbl)} "
                    f"WHERE Month IS NOT NULL ORDER BY v LIMIT 5"
                )
                if rows:
                    month_samples = [str(r["v"]) for r in rows]

            centers = []
            if "Center_Name" in cols:
                rows, _ = run_query(
                    f"SELECT DISTINCT Center_Name AS v FROM {fqtn(tbl)} "
                    f"WHERE Center_Name IS NOT NULL ORDER BY v LIMIT {CENTER_SAMPLE_CAP}"
                )
                if rows:
                    centers = [str(r["v"]) for r in rows]

            profile[tbl] = {
                "schema": schema,
                "enum_values": enums,
                "month_samples": month_samples,
                "centers": centers,
            }
        except Exception as e:
            profile[tbl] = {"error": str(e)}
    return profile


def build_schema_context(profile):
    out = [f"PROJECT: {PROJECT_ID}", f"DATASET: {DATASET_ID}", ""]
    for tbl, info in profile.items():
        if "error" in info:
            out.append(f"-- {tbl}: error during profiling — {info['error']}")
            continue
        out.append(f"TABLE {fqtn(tbl)}:")
        for c in info["schema"]:
            out.append(f"  {c['name']}  {c['type']}")
        if info["enum_values"]:
            out.append("  KNOWN VALUES (use exactly these — do not invent new ones):")
            for col, vals in info["enum_values"].items():
                out.append(f"    {col}: {vals}")
        if info.get("centers"):
            out.append(f"  Center_Name (sample): {info['centers']}")
        if info["month_samples"]:
            out.append(f"  Month sample values (ISO timestamp strings): {info['month_samples']}")
        out.append("")
    return "\n".join(out)


# ────────────────────────── Question classification ──────────────────────────

STRATEGIC_KEYWORDS = [
    "improve", "grow", "growth", "strategy", "strategic", "optimi", "recommend",
    "how can", "how do i", "how do we", "how should", "what should", "what can",
    "why is", "why are", "best way", "underperform", "outperform", "leverage",
    "opportunity", "opportunities", "increase", "decrease", "scale up", "ramp up",
    "diagnose", "analyse", "analyze", "deep dive", "benchmark",
]


def classify_question(question):
    """Return 'strategic' if the question asks for analysis/strategy, else 'data_lookup'."""
    if not question:
        return "data_lookup"
    ql = question.lower()
    if any(kw in ql for kw in STRATEGIC_KEYWORDS):
        return "strategic"
    return "data_lookup"


# ────────────────────────── LLM prompting — common ──────────────────────────

SYSTEM_RULES = """You are a senior BigQuery SQL analyst for Indira IVF.
Write read-only GoogleSQL (BigQuery standard SQL) only.

ABSOLUTE RULES (violating any = wrong answer):

1. BACKTICKS: Always wrap fully-qualified table names in backticks.
   CORRECT:   FROM `my-project-15735-496819.my_business_data.table_21_Revenue`
   WRONG:     FROM my-project-15735-496819.my_business_data.table_21_Revenue

2. COLUMN ALIASES: Every aggregate (SUM, COUNT, AVG, MIN, MAX, etc.) and every
   derived expression MUST have a readable snake_case alias.
   CORRECT:   SUM(SAFE_CAST(Revenue AS FLOAT64)) AS total_revenue
   WRONG:     SUM(SAFE_CAST(Revenue AS FLOAT64))

3. INDIAN MONEY: For revenue or collection amounts, prefer crore scale —
   divide by 10000000 and alias as `revenue_crore` (or similar).
   ROUND(SUM(SAFE_CAST(Revenue AS FLOAT64))/10000000, 2) AS revenue_crore

4. STRING NUMERIC FIELDS: Revenue, TaxableAmount, Total_Collection are STRING.
   Always cast: SAFE_CAST(col AS FLOAT64). Never SUM strings.

5. MONTH FORMAT: Month is an ISO timestamp string like '2026-01-01T00:00:00'.
   For "Jan 2026" use: Month LIKE '2026-01%'. Never use '%Jan%26%'.

6. CITY vs STATE: Cities (Pune, Mumbai, Hyderabad, Hadapsar etc.) live in
   Center_Name. State-level Cluster contains ('Maharashtra', 'Gujarat', etc.).

7. KNOWN VALUES ONLY: Use values from the schema's KNOWN VALUES list. Never
   invent values (e.g. 'ICSI' is NOT a MainGroup value).

8. LIMIT: Always include LIMIT (default 1000) on non-aggregating queries.

9. RESERVED WORDS: Never use ROWS, COUNT, ORDER, GROUP, WHEN as bare aliases.
   Use row_count, total_count, etc.

10. OUTPUT FORMAT: Output ONLY raw SQL. No markdown fences, no commentary,
    no trailing semicolon.
"""


def _strip_fences(text):
    if not text:
        return ""
    cleaned = re.sub(r"```[a-zA-Z]*\n?", "", text)
    cleaned = cleaned.replace("```", "")
    return cleaned.strip().rstrip(";").strip()


def _strip_json_fences(text):
    if not text:
        return ""
    cleaned = re.sub(r"```(?:json)?\n?", "", text)
    cleaned = cleaned.replace("```", "")
    return cleaned.strip()


# ────────────────────────── Data-lookup mode ──────────────────────────

def llm_generate_sql(question, schema_context, previous_error=None, previous_sql=None):
    configure_gemini()
    system_instruction = (
        SYSTEM_RULES + "\n\n=== LIVE SCHEMA (use this verbatim) ===\n" + schema_context
    )
    model = genai.GenerativeModel(
        model_name=GEMINI_MODEL,
        system_instruction=system_instruction,
    )
    if previous_error and previous_sql:
        prompt = (
            f"Previous SQL failed with this BigQuery error:\n{previous_error}\n\n"
            f"Previous SQL:\n{previous_sql}\n\n"
            f"Original question: {question}\n\n"
            f"Rewrite the SQL. Output corrected SQL only."
        )
    else:
        prompt = question
    resp = model.generate_content(prompt)
    return _strip_fences(getattr(resp, "text", "") or "")


IVF_LIGHT_CONTEXT = """You are a senior IVF business intelligence analyst at Indira IVF.
For context: Indian IVF market is ~₹17,000-20,000 Cr FY26, growing 14-16% CAGR.
Average IVF cycle pricing: ₹1.5-2.5 lakh. Pharmacy attach (stim drugs) is typically
0.3-0.6x of IVF revenue. Revenue mix in mature centres: IVF 60-70%, Operative 10-15%,
Laser/Blast/Cryo 10-15%, Other 5-10%."""


def llm_explain(question, sql, rows, diagnostics=None):
    configure_gemini()
    system_instruction = (
        IVF_LIGHT_CONTEXT + "\n\n"
        "Given a question and result data, write a 4-6 sentence executive summary "
        "with specific numbers. Use ₹ symbol and Indian crore/lakh conventions. "
        "Bold the single most important number. Where the numbers naturally invite "
        "a light industry observation (e.g. cycle pricing range, attach ratio, mix "
        "skew), add a one-sentence framing — but stay factual, not preachy. "
        "If diagnostics are provided (because the query returned 0 rows or NULL), "
        "explain WHY the result is empty using the diagnostic facts, and suggest a "
        "follow-up question."
    )
    model = genai.GenerativeModel(
        model_name=GEMINI_MODEL,
        system_instruction=system_instruction,
    )
    sample = rows[:50] if rows else []
    prompt_parts = [
        f"Question: {question}",
        f"\nSQL executed:\n{sql}",
        f"\nResult rows (up to 50 shown):\n{json.dumps(sample, default=str)}",
    ]
    if diagnostics:
        prompt_parts.append(
            f"\nDiagnostic facts about why the result is empty:\n"
            f"{json.dumps(diagnostics, default=str)}"
        )
    resp = model.generate_content("\n".join(prompt_parts))
    return getattr(resp, "text", "") or ""


# ────────────────────────── Empty-result diagnostics ──────────────────────────

CITY_RE = re.compile(r"Center_Name\s*=\s*'([^']+)'", re.IGNORECASE)
CLUSTER_RE = re.compile(r"Cluster(?:_Name)?\s*=\s*'([^']+)'", re.IGNORECASE)
MONTH_RE = re.compile(r"Month\s+LIKE\s+'(\d{4}-\d{2})%'", re.IGNORECASE)
TABLE_RE = re.compile(r"FROM\s+`?[^`\s]+\.([a-zA-Z0-9_]+)`?", re.IGNORECASE)


def _is_empty_or_null(rows):
    if not rows:
        return True
    if len(rows) == 1:
        vals = list(rows[0].values())
        if all(v is None or v == 0 or v == 0.0 for v in vals):
            return True
    return False


def diagnose_empty_result(sql):
    diag = {"checks": []}
    table_match = TABLE_RE.search(sql)
    if not table_match:
        return diag
    table = table_match.group(1)
    full_tbl = fqtn(table)

    center = CITY_RE.search(sql)
    cluster = CLUSTER_RE.search(sql)
    month = MONTH_RE.search(sql)

    if center:
        c_name = center.group(1).replace("'", "''")
        rows, _ = run_query(
            f"SELECT COUNT(*) AS total_records FROM {full_tbl} WHERE Center_Name = '{c_name}'"
        )
        n = rows[0]["total_records"] if rows else 0
        diag["checks"].append({
            "check": "center_exists",
            "center": center.group(1),
            "table": table,
            "total_records": n,
        })

        if n > 0:
            rows, _ = run_query(
                f"SELECT MIN(Month) AS first_month, MAX(Month) AS last_month "
                f"FROM {full_tbl} WHERE Center_Name = '{c_name}'"
            )
            if rows:
                diag["checks"].append({
                    "check": "center_date_range",
                    "center": center.group(1),
                    "first_month": rows[0]["first_month"],
                    "last_month": rows[0]["last_month"],
                })

            if month:
                m_filter = month.group(1)
                rows, _ = run_query(
                    f"SELECT Month, COUNT(*) AS records FROM {full_tbl} "
                    f"WHERE Center_Name = '{c_name}' "
                    f"GROUP BY Month ORDER BY ABS(TIMESTAMP_DIFF("
                    f"PARSE_TIMESTAMP('%Y-%m-%dT%H:%M:%S', Month), "
                    f"PARSE_TIMESTAMP('%Y-%m-%dT%H:%M:%S', '{m_filter}-01T00:00:00'), DAY)) "
                    f"LIMIT 3"
                )
                if rows:
                    diag["checks"].append({
                        "check": "nearest_available_months",
                        "requested_month": m_filter,
                        "closest_available": [
                            {"month": r["Month"], "records": r["records"]} for r in rows
                        ],
                    })

    if cluster:
        cl_name = cluster.group(1).replace("'", "''")
        rows, _ = run_query(
            f"SELECT COUNT(*) AS total_records FROM {full_tbl} "
            f"WHERE Cluster = '{cl_name}' OR Cluster_Name = '{cl_name}'"
        )
        n = rows[0]["total_records"] if rows else 0
        diag["checks"].append({
            "check": "cluster_exists",
            "cluster": cluster.group(1),
            "table": table,
            "total_records": n,
        })

    return diag


def detect_result_shape(rows):
    if not rows:
        return "empty"
    if len(rows) == 1:
        cols = list(rows[0].keys())
        if len(cols) == 1:
            return "single_metric"
        return "metric_row"
    return "tabular"


# ────────────────────────── STRATEGIC MODE ──────────────────────────

PLANNER_RULES = """You are an analytical research planner for Indira IVF business intelligence.
Given a strategic question and the schema, propose 5-8 SQL queries that together provide
the context needed for an expert IVF industry strategic analysis.

Cover these analytical angles when relevant to the question:
A. Total scale of the unit (revenue ₹ Cr, footfall unique UHIDs, pharmacy ₹ Cr) — current FY only
B. Time-series trend (monthly revenue for the centre, last 12 months)
C. Revenue mix by MainGroup (IVF vs Operative vs Laser/Blast/Freezing vs Other) — current FY
D. Peer comparison: revenue ranking of centres within the same cluster — current FY
E. National peer comparison: top 10 centres nationally by IVF Revenue — current FY
F. Footfall source mix (B2B / B2C / CAMP via Category column)
G. ClinicType mix (Associate / BANKER IVF / CREATION IVF / IIHPL)
H. Pharmacy collection trend (monthly, last 12 months)

For "current FY" use Month LIKE '2025-%' OR Month LIKE '2026-%' (Indian FY 2025-26 = Apr 2025 to Mar 2026).
For "last 12 months" use Month >= '2025-04-01T00:00:00'.

Each query MUST follow ABSOLUTE RULES:
- Backticks around fully-qualified table names: `project.dataset.table`
- Every aggregate has a snake_case alias
- Crore scaling: divide revenue by 10000000, alias as *_crore
- SAFE_CAST(... AS FLOAT64) for string-numeric columns
- Month filter using LIKE 'YYYY-MM%' or >= 'YYYY-MM-DD...'
- LIMIT 1000 on non-aggregating queries

Output a JSON ARRAY (no markdown fences, no surrounding text) of 5-8 objects:
  [
    {"label": "Short title", "rationale": "1-sentence why this matters", "sql": "the SQL"},
    ...
  ]

Output JSON only.
"""


def plan_strategic_queries(question, schema_context):
    configure_gemini()
    sys_inst = PLANNER_RULES + "\n\n=== LIVE SCHEMA ===\n" + schema_context
    model = genai.GenerativeModel(model_name=GEMINI_MODEL, system_instruction=sys_inst)
    resp = model.generate_content(question)
    raw = _strip_json_fences(getattr(resp, "text", "") or "")
    try:
        plan = json.loads(raw)
        if isinstance(plan, list):
            # sanity filter
            return [
                p for p in plan
                if isinstance(p, dict) and p.get("sql") and p.get("label")
            ]
    except json.JSONDecodeError:
        pass
    return []


ANALYST_RULES = """You are a senior strategy advisor at Indira IVF, India's largest IVF clinic chain.
You have 15+ years of experience scaling fertility clinics across India.

═══════════════════════════════════════════════════════════
INDIAN IVF INDUSTRY CONTEXT YOU MUST APPLY:
═══════════════════════════════════════════════════════════
• Market: ~₹17,000-20,000 Cr FY26, growing 14-16% CAGR
• Average IVF cycle pricing: ₹1.5-2.5 lakh per cycle (premium ₹3-4 L)
• Pharmacy revenue is captive (stim drugs ₹40-70K per cycle).
  Healthy pharmacy : IVF revenue ratio = 0.3 - 0.6x. If >0.7x, suggests
  under-recorded IVF revenue OR very strong pharmacy capture.
• Funnel benchmarks:
   - Walk-in OPD → Counselling: 50-70%
   - Counselling → IVF cycle start: 25-40%
   - Overall OPD → Cycle conversion: 15-25%
   - Implied ARPP (revenue / unique footfall): ₹30-60K for mature centres
• Revenue mix expected in mature centre:
   - IVF Revenue: 60-70%
   - Operative Revenue: 10-15%
   - Laser, Blast, Freezing: 10-15% (lab/cryo add-ons)
   - Other Revenue: 5-10%
   If Laser/Blast/Freezing is <8%, add-on attach is leaking.
• Source mix expected: B2C 75-85%, B2B 10-15%, CAMP 5-10%
   If CAMP < 5%, the feeder pipeline from tier-2 catchments is weak.
• Top growth levers (in mature centres):
   a) Counselling-to-cycle conversion uplift (sales SOP + senior consultant time)
   b) Add-on package attach (laser-assisted hatching, blast culture, freezing, PGT)
   c) Tier-2 catchment camps for feeder pipeline
   d) B2B corporate / insurance tie-ups
   e) FET / second-cycle attach (industry: 30-40%)
   f) Doctor productivity, slot utilisation, OT scheduling
• Pune-specific note: high-income metro, dense competition (Nova IVF, Cloudnine,
  Ankoor, Morpheus). PCMC / Hinjewadi / Wakad are under-penetrated sub-markets.

═══════════════════════════════════════════════════════════
ANALYSIS FRAMEWORK — Use these EXACT sections with ## headers:
═══════════════════════════════════════════════════════════

## 1. Current Position
Centre size: revenue (₹ Cr), footfall (unique UHIDs), pharmacy collection (₹ Cr).
Implied ARPP. State whether the centre is small / mid / large vs benchmark.

## 2. Funnel & Conversion Read
Use footfall and revenue to compute implied conversion and ARPP. Compare to industry
benchmarks. State explicitly if data is missing for a proper funnel read.

## 3. Revenue Mix Analysis
% breakdown across MainGroup categories. Flag if IVF % is too low or add-on
(Laser/Blast/Freezing) % is too low vs benchmark.

## 4. Pharmacy Capture
Pharmacy : IVF revenue ratio. Industry healthy 0.3-0.6x. Flag if anomalous.

## 5. Peer Comparison
Centre's rank within cluster and nationally. Identify the closest peer and the
gap-to-top to size up the headroom.

## 6. Source Mix Diagnosis
B2C / B2B / CAMP breakdown. Identify under-penetrated sources.

## 7. Growth Levers — Prioritised
Top 3-5 levers ranked by impact-vs-effort. Each lever: lever name, expected
revenue lift (in ₹ Cr or %), execution effort (Low/Medium/High), owner persona.

## 8. Recommended 30 / 60 / 90 Day Actions
Concrete actions with measurable outcomes and named owners (Centre Head,
Counsellors, Lab Director, Marketing, etc).

═══════════════════════════════════════════════════════════
RULES:
═══════════════════════════════════════════════════════════
• Every claim must be evidence-based — quote specific numbers from the evidence package.
• Convert revenue to ₹ Cr (crore) or ₹ L (lakh).
• Be direct and senior — no fluff, no caveats. Write like a partner at Bain Healthcare.
• Where evidence is missing for a section, say so explicitly and recommend what to track.
• Format: clean markdown with ## section headers. Use bold for key numbers.
"""


def strategic_analysis(question, plan_results):
    configure_gemini()
    model = genai.GenerativeModel(model_name=GEMINI_MODEL, system_instruction=ANALYST_RULES)

    evidence = []
    for r in plan_results:
        if r.get("error"):
            evidence.append(f"### {r['label']}\nQuery error: {r['error']}\n")
            continue
        rows = (r.get("rows") or [])[:50]
        rationale = r.get("rationale", "")
        evidence.append(
            f"### {r['label']}\n"
            f"Rationale: {rationale}\n"
            f"Data:\n{json.dumps(rows, default=str, indent=2)}"
        )
    evidence_blob = "\n\n".join(evidence) if evidence else "(no evidence gathered)"

    prompt = (
        f"STRATEGIC QUESTION: {question}\n\n"
        f"═══ EVIDENCE PACKAGE ═══\n{evidence_blob}\n\n"
        f"Write the full strategic analysis following the framework above. "
        f"Quote specific numbers from the evidence. Apply the IVF industry "
        f"benchmarks. Use the EXACT section headers from the framework."
    )
    resp = model.generate_content(prompt)
    return getattr(resp, "text", "") or ""


# ────────────────────────── Top-level pipeline ──────────────────────────

def _answer_data_lookup(question, schema_context, max_repairs=2):
    attempts = []
    sql = llm_generate_sql(question, schema_context)
    attempts.append({"sql": sql, "error": None})

    for _ in range(max_repairs):
        rows, err = run_query(sql)
        if err is None:
            diagnostics = None
            if _is_empty_or_null(rows):
                diagnostics = diagnose_empty_result(sql)
            summary = llm_explain(question, sql, rows or [], diagnostics=diagnostics)
            return {
                "mode": "data_lookup",
                "sql": sql,
                "rows": rows or [],
                "summary": summary,
                "attempts": attempts,
                "fatal_error": None,
                "diagnostics": diagnostics,
                "shape": detect_result_shape(rows or []),
                "plan_results": None,
            }
        attempts[-1]["error"] = err
        sql = llm_generate_sql(question, schema_context, previous_error=err, previous_sql=sql)
        attempts.append({"sql": sql, "error": None})

    rows, err = run_query(sql)
    if err:
        attempts[-1]["error"] = err
        return {
            "mode": "data_lookup",
            "sql": sql,
            "rows": [],
            "summary": None,
            "attempts": attempts,
            "fatal_error": err,
            "diagnostics": None,
            "shape": "empty",
            "plan_results": None,
        }
    diagnostics = diagnose_empty_result(sql) if _is_empty_or_null(rows) else None
    summary = llm_explain(question, sql, rows or [], diagnostics=diagnostics)
    return {
        "mode": "data_lookup",
        "sql": sql,
        "rows": rows or [],
        "summary": summary,
        "attempts": attempts,
        "fatal_error": None,
        "diagnostics": diagnostics,
        "shape": detect_result_shape(rows or []),
        "plan_results": None,
    }


def _answer_strategic(question, schema_context):
    plan = plan_strategic_queries(question, schema_context)

    # If planner failed, gracefully fall back to data-lookup mode.
    if not plan:
        return _answer_data_lookup(question, schema_context)

    results = []
    for q in plan:
        rows, err = run_query(q.get("sql", ""))
        results.append({
            "label": q.get("label", "Unnamed"),
            "rationale": q.get("rationale", ""),
            "sql": auto_fix_sql(q.get("sql", "")),
            "rows": rows or [],
            "error": err,
        })

    analysis = strategic_analysis(question, results)

    return {
        "mode": "strategic",
        "summary": analysis,
        "plan_results": results,
        # Back-compat fields so the UI's tabular/lookup blocks don't break:
        "sql": "\n\n-- NEXT QUERY --\n\n".join(
            f"-- {r['label']}\n{r['sql']}" for r in results if r.get("sql")
        ),
        "rows": [],
        "attempts": [],
        "fatal_error": None,
        "diagnostics": None,
        "shape": "strategic",
    }


def answer_question(question, schema_context, max_repairs=2):
    mode = classify_question(question)
    if mode == "strategic":
        return _answer_strategic(question, schema_context)
    return _answer_data_lookup(question, schema_context, max_repairs)