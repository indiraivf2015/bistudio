"""
Enterprise BI Studio — Streamlit UI v3.
Run with:
    streamlit run ui.py

Strategic-mode questions render as a structured IVF industry report with
expandable underlying-data panels. Data-lookup questions still render
single-metric tiles or charts as before.
"""
import streamlit as st
# ────────────────────────── Password Security Gate ──────────────────────────
def check_password():
    """Returns True if the user has entered the correct password."""
    if "password_correct" not in st.session_state:
        st.session_state.password_correct = False

    # If password is already verified, bypass login screen
    if st.session_state.password_correct:
        return True

    # Show login form layout
    st.markdown("## 🔐 Enterprise Analytics Secure Login")
    user_password = st.text_input("Enter Access Password", type="password")
    
    if st.button("Authenticate"):
        # Set your desired system password here
        if user_password == "IndiraBI2026!": 
            st.session_state.password_correct = True
            st.rerun()
        else:
            st.error("❌ Invalid Access Token. Please contact your administrator.")
            
    return False

# Stop execution if password check fails
if not check_password():
    st.stop()
# ────────────────────────────────────────────────────────────────────────────

import os
import pandas as pd
import streamlit as st

from app import (
    PROJECT_ID,
    DATASET_ID,
    GEMINI_MODEL,
    profile_dataset,
    build_schema_context,
    answer_question,
)

st.set_page_config(page_title="Indira BI Studio", page_icon="📊", layout="wide")
st.title("📊 Indira IVF — Enterprise BI Studio")
st.caption(
    f"Project: `{PROJECT_ID}` · Dataset: `{DATASET_ID}` · Model: `{GEMINI_MODEL}`"
)

if not os.environ.get("GEMINI_API_KEY", "").strip():
    st.error(
        "⚠️ GEMINI_API_KEY is not set. Run "
        "`export GEMINI_API_KEY=your_new_key` (or set it in `.env`) and restart Streamlit."
    )
    st.stop()


@st.cache_resource(ttl=3600, show_spinner="Profiling BigQuery dataset (one-time per hour)…")
def cached_profile():
    return profile_dataset()


profile = cached_profile()
schema_ctx = build_schema_context(profile)


# ────────────────── Sidebar: live schema ──────────────────
with st.sidebar:
    st.header("🔍 Live Schema")
    st.caption("Built from real BigQuery introspection on startup.")
    for tbl, info in profile.items():
        if "error" in info:
            st.error(f"**{tbl}**: {info['error']}")
            continue
        with st.expander(f"📁 {tbl}"):
            st.markdown("**Columns**")
            st.code("\n".join(c["name"] + "  " + c["type"] for c in info["schema"]))
            if info.get("enum_values"):
                st.markdown("**Known values**")
                for col, vals in info["enum_values"].items():
                    st.markdown(f"`{col}` — {len(vals)} value(s)")
                    preview = ", ".join(vals[:15])
                    if len(vals) > 15:
                        preview += f", … (+{len(vals) - 15} more)"
                    st.caption(preview)
            if info.get("centers"):
                st.markdown(f"**Center_Name sample** ({len(info['centers'])} shown)")
                st.caption(", ".join(info["centers"][:20]) + " …")
            if info.get("month_samples"):
                st.markdown("**Month format examples**")
                st.code("\n".join(info["month_samples"]))


# ────────────────── Helpers ──────────────────

def _format_value(v):
    if v is None:
        return "—"
    if isinstance(v, (int, float)):
        if abs(v) >= 1:
            return f"{v:,.2f}" if isinstance(v, float) else f"{v:,}"
        return f"{v:.4f}"
    return str(v)


def _label_hint(col_name):
    n = col_name.lower()
    if "crore" in n:
        return "₹ Cr"
    if "lakh" in n:
        return "₹ L"
    if "revenue" in n or "amount" in n or "collection" in n:
        return "₹"
    if "count" in n or "visits" in n or "rows" in n or "n_" in n:
        return "count"
    return ""


# ────────────────── Main: query interface ──────────────────
st.markdown("### Ask your data anything")
st.caption(
    "**Data lookups** — Total revenue for Ahmedabad in April 2025 · "
    "**Strategic analysis** — How can I improve my business in Pune"
)
question = st.text_input(
    "Question:",
    placeholder="e.g. How can I improve my business in Pune",
    label_visibility="collapsed",
)

if st.button("Run Deep Analytics ✨", type="primary") and question:
    with st.spinner("🚀 Classifying → planning → querying → synthesising…"):
        result = answer_question(question, schema_ctx)

    # ─── Fatal error path ───
    if result.get("fatal_error"):
        st.error(f"Could not produce a working query after {len(result['attempts'])} attempts.")
        st.markdown(f"**Last error:** `{result['fatal_error']}`")
        with st.expander("🛠️ All attempts"):
            for i, a in enumerate(result["attempts"], 1):
                st.markdown(f"**Attempt {i}**")
                st.code(a["sql"], language="sql")
                if a.get("error"):
                    st.error(a["error"])
        st.stop()

    mode = result.get("mode", "data_lookup")
    summary = result.get("summary") or ""

    # ════════════════════════════════════════════════════════════
    # STRATEGIC MODE — render the full IVF industry report
    # ════════════════════════════════════════════════════════════
    if mode == "strategic":
        st.success("🧭 Strategic analysis mode activated — multi-query IVF industry report below.")
        st.markdown(summary)

        plan_results = result.get("plan_results") or []
        if plan_results:
            st.markdown("---")
            st.markdown("### 📊 Underlying Data (queries the analysis was built from)")
            for i, pr in enumerate(plan_results, 1):
                title = f"{i}. {pr.get('label', 'Untitled')}"
                with st.expander(title):
                    if pr.get("rationale"):
                        st.caption(f"_Why this matters:_ {pr['rationale']}")
                    if pr.get("error"):
                        st.error(f"Query error: {pr['error']}")
                    else:
                        rows = pr.get("rows") or []
                        if rows:
                            st.dataframe(pd.DataFrame(rows), use_container_width=True)
                        else:
                            st.info("Query returned no rows.")
                    with st.expander("SQL", expanded=False):
                        st.code(pr.get("sql", ""), language="sql")
        st.stop()

    # ════════════════════════════════════════════════════════════
    # DATA-LOOKUP MODE — existing single-metric / metric_row / tabular flow
    # ════════════════════════════════════════════════════════════
    rows = result["rows"]
    sql = result["sql"]
    shape = result["shape"]
    diagnostics = result.get("diagnostics")

    if shape == "single_metric":
        col1, col2 = st.columns([1, 2])
        col_name = list(rows[0].keys())[0]
        value = rows[0][col_name]
        with col1:
            st.markdown("### 📈 Result")
            st.metric(
                label=col_name.replace("_", " ").title(),
                value=_format_value(value),
                help=_label_hint(col_name),
            )
        with col2:
            st.markdown("### 📋 Executive Summary")
            st.markdown(summary)

    elif shape == "metric_row":
        st.markdown("### 📈 Key Metrics")
        cols = list(rows[0].keys())
        metric_cols = st.columns(min(len(cols), 4))
        for i, c in enumerate(cols):
            with metric_cols[i % len(metric_cols)]:
                st.metric(
                    label=c.replace("_", " ").title(),
                    value=_format_value(rows[0][c]),
                    help=_label_hint(c),
                )
        st.markdown("### 📋 Executive Summary")
        st.markdown(summary)

    elif shape == "tabular":
        col1, col2 = st.columns([1, 1])
        df = pd.DataFrame(rows)
        with col1:
            st.markdown("### 📈 Chart")
            numeric_cols = df.select_dtypes(include="number").columns.tolist()
            for c in df.columns:
                if c not in numeric_cols:
                    coerced = pd.to_numeric(df[c], errors="coerce")
                    if coerced.notna().sum() >= max(1, len(df) // 2):
                        df[c] = coerced
                        numeric_cols.append(c)
            if len(df.columns) >= 2 and numeric_cols:
                x_col = next((c for c in df.columns if c not in numeric_cols), df.columns[0])
                y_col = numeric_cols[0]
                try:
                    st.bar_chart(df.set_index(x_col)[y_col])
                except Exception:
                    st.info("Result shape doesn't fit a bar chart — see table below.")
            else:
                st.info("No numeric columns to chart.")
        with col2:
            st.markdown("### 📋 Executive Summary")
            st.markdown(summary)

    else:  # empty
        st.warning("Query ran but returned 0 rows.")
        st.markdown("### 📋 Executive Summary")
        st.markdown(summary)

    # ─── Diagnostic panel for empty / zero results ───
    if diagnostics and diagnostics.get("checks"):
        with st.expander("🔬 Why is the result empty / zero?", expanded=True):
            for c in diagnostics["checks"]:
                if c["check"] == "center_exists":
                    if c["total_records"] == 0:
                        st.error(
                            f"Center **{c['center']}** has zero records in `{c['table']}`. "
                            f"Check spelling against the sidebar Center_Name list."
                        )
                    else:
                        st.info(
                            f"Center **{c['center']}** exists in `{c['table']}` "
                            f"with **{c['total_records']:,}** total records."
                        )
                elif c["check"] == "center_date_range":
                    st.info(
                        f"Available date range for **{c['center']}**: "
                        f"**{c['first_month']} → {c['last_month']}**"
                    )
                elif c["check"] == "nearest_available_months":
                    st.markdown(
                        f"Requested month **{c['requested_month']}** has no data. "
                        f"Nearest available months:"
                    )
                    st.dataframe(pd.DataFrame(c["closest_available"]))
                elif c["check"] == "cluster_exists":
                    if c["total_records"] == 0:
                        st.error(
                            f"Cluster **{c['cluster']}** has zero records in `{c['table']}`."
                        )
                    else:
                        st.info(
                            f"Cluster **{c['cluster']}** has **{c['total_records']:,}** "
                            f"total records in `{c['table']}`."
                        )

    # ─── Always show data sheet & SQL ───
    st.markdown("### 🔢 Detailed Data")
    if rows:
        st.dataframe(pd.DataFrame(rows), use_container_width=True)
    else:
        st.caption("No rows to display.")

    with st.expander("🛠️ Executed SQL"):
        st.code(sql, language="sql")

    if len(result.get("attempts") or []) > 1:
        with st.expander(f"🔄 Self-repair history ({len(result['attempts'])} attempts)"):
            for i, a in enumerate(result["attempts"][:-1], 1):
                st.markdown(f"**Attempt {i} failed:**")
                st.code(a["sql"], language="sql")
                st.error(a["error"])
            st.success(f"Attempt {len(result['attempts'])} succeeded ↓")
            st.code(sql, language="sql")