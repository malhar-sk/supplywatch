"""Streamlit dashboard (Chapter 3.1.2 / 6.2).

Read-only: queries daily_snapshots and guest_demo_snapshots directly via a
synchronous connection (psycopg2, already a project dependency) so this
stays fully decoupled from the FastAPI app's async engine. It never writes
to the database, and never touches per-user auth (materials are a shared,
unauthenticated list in the existing schema — only alert subscriptions are
tied to an API key), which is why the same page can show the daily brief,
guest mode, and the portfolio view without needing a login this semester.

Portfolio View deliberately does NOT lead with a single blended average
score across materials — that number is close to meaningless when the
underlying materials are unrelated (a steel-price spike and a stable
plastics score would average into "moderate," hiding the real signal).
The average appears only as a thin reference line; the real content is
per-material lines, colored by risk band.
"""

from __future__ import annotations

import html
import io
import os
import sys
import textwrap
from datetime import date
from pathlib import Path

import altair as alt
import pandas as pd
import plotly.graph_objects as go
import psycopg2
import psycopg2.extras
import streamlit as st
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from snapshot.delta import compute_trend, latest_rule_version_only  # pure functions — no async engine involved

load_dotenv()

RISK_BANDS = {
    "low": {"color": "#34d399", "label": "Low"},
    "moderate": {"color": "#fbbf24", "label": "Moderate"},
    "elevated": {"color": "#f87171", "label": "Elevated"},
}
TREND_META = {
    "rising": {"arrow": "▲", "color": "#f87171"},
    "falling": {"arrow": "▼", "color": "#34d399"},
    "unchanged": {"arrow": "—", "color": "#8b96a5"},
}
PAGES = ["Daily Brief", "Guest Mode", "Portfolio View", "Risk Map"]

# Structural/UI colors only -- RISK_BANDS, TREND_META, and MATERIAL_COLORS
# above are semantic (risk severity / material identity) and deliberately
# stay the same across both themes, so "red means elevated" never changes
# meaning depending on which theme is active.
THEMES = {
    "dark": {
        "app_bg": "radial-gradient(circle at 20% 0%, #131a26 0%, #0b0e14 45%)",
        "sidebar_bg": "#0e1219",
        "sidebar_border": "#1f2733",
        "nav_text": "#9aa5b3",
        "nav_text_hover": "#eef1f6",
        "nav_hover_border": "#2a3543",
        "text_primary": "#eef1f6",
        "text_secondary": "#9aa5b3",
        "text_muted": "#6f7c8e",
        "text_faint": "#4d5866",
        "card_bg": "#12161f",
        "card_border": "#1f2733",
        "chip_bg": "rgba(255,255,255,0.06)",
        "tag_bg": "#1e2a3a",
        "tag_border": "#2f4258",
        "tag_text": "#cfe0f0",
        "card_shadow": "0 6px 18px rgba(0,0,0,0.25)",
        "chart_bg": "#12161f",
        "chart_grid": "#1f2733",
        "chart_axis": "#8b96a5",
        "chart_axis_title": "#9aa5b3",
        "chart_legend_label": "#9aa5b3",
        "chart_legend_title": "#dfe4eb",
        "chart_rule": "#3a4454",
        "chart_avg_line": "#8b96a5",
        "map_land": "#161b26",
        "map_ocean": "#0b0e14",
        "map_border": "#1f2733",
        "map_font": "#9aa5b3",
    },
    "light": {
        "app_bg": "radial-gradient(circle at 20% 0%, #f7f9fc 0%, #eef1f6 45%)",
        "sidebar_bg": "#ffffff",
        "sidebar_border": "#dde3ea",
        "nav_text": "#5b6575",
        "nav_text_hover": "#12161f",
        "nav_hover_border": "#c7cfdb",
        "text_primary": "#12161f",
        "text_secondary": "#4b5563",
        "text_muted": "#6b7280",
        "text_faint": "#9aa3b2",
        "card_bg": "#ffffff",
        "card_border": "#e2e7ee",
        "chip_bg": "rgba(0,0,0,0.045)",
        "tag_bg": "#e8f0fa",
        "tag_border": "#bcd3ea",
        "tag_text": "#1f3a56",
        "card_shadow": "0 4px 14px rgba(15,23,42,0.08)",
        "chart_bg": "#ffffff",
        "chart_grid": "#e7eaf0",
        "chart_axis": "#64748b",
        "chart_axis_title": "#475569",
        "chart_legend_label": "#475569",
        "chart_legend_title": "#1f2733",
        "chart_rule": "#c7cfdb",
        "chart_avg_line": "#8899ab",
        "map_land": "#e5e9f0",
        "map_ocean": "#f7f9fc",
        "map_border": "#c7cfdb",
        "map_font": "#475569",
    },
}

# Fixed, neutral per-material palette for the Portfolio View trend chart --
# deliberately NOT the RISK_BANDS colors (green/amber/red already mean
# "risk severity" elsewhere in this app; reusing them for material identity
# would make two unrelated encodings look like one). Fixed per material
# (not derived from whatever's currently filtered) so a given material is
# always the same color regardless of which materials are selected.
MATERIAL_COLORS = {
    "Gallium": "#60a5fa",
    "Germanium": "#a78bfa",
    "Cobalt": "#f472b6",
    "Lithium": "#2dd4bf",
    "Yttrium": "#818cf8",
    "Dysprosium": "#e879f9",
    "Indium": "#38bdf8",
    "Graphite": "#94a3b8",
}


def _risk_band(score: int) -> dict:
    if score >= 70:
        return RISK_BANDS["elevated"]
    if score >= 40:
        return RISK_BANDS["moderate"]
    return RISK_BANDS["low"]


def _sync_dsn() -> str:
    url = os.environ["DATABASE_URL"]
    return url.replace("postgresql+asyncpg://", "postgresql://")


@st.cache_resource
def _connection_holder() -> dict:
    """One shared connection per dashboard process, kept in a mutable holder
    so it can be replaced when the server drops it."""
    return {"conn": None}


def _connection():
    """The shared connection, reconnecting if Railway closed it (restart,
    idle timeout) or a failed query left it unusable."""
    holder = _connection_holder()
    conn = holder["conn"]
    if conn is not None and not conn.closed:
        try:
            with conn.cursor() as cur:
                cur.execute("select 1")
            return conn
        except psycopg2.Error:
            try:
                conn.close()
            except psycopg2.Error:
                pass
    holder["conn"] = psycopg2.connect(_sync_dsn())
    return holder["conn"]


def _clean(html: str) -> str:
    """Collapse a multi-line HTML fragment to one line.

    st.markdown(..., unsafe_allow_html=True) still runs the string through
    a CommonMark parser first. A blank line or 4+ space indent — both of
    which triple-quoted f-strings produce naturally — makes CommonMark drop
    out of "raw HTML block" mode and render the next fragment as an
    indented code block (escaped literal text) instead of HTML. Joining
    everything onto one line with no leading whitespace sidesteps that
    entirely.
    """
    return " ".join(textwrap.dedent(html).split())


def _fetch_daily_briefs():
    conn = _connection()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            select m.name, m.symbol, ds.score, ds.summary, ds.snapshot_date,
                   ds.factors, ds.sources, ds.evidence, ds.rule_version
            from materials m
            join daily_snapshots ds on ds.material_id = m.id
            where ds.snapshot_date = (
                select max(snapshot_date) from daily_snapshots where material_id = m.id
            )
            order by m.name
            """
        )
        latest = cur.fetchall()

        cur.execute(
            "select material_id, snapshot_date, score, rule_version from daily_snapshots order by material_id, snapshot_date"
        )
        history_rows = cur.fetchall()

        cur.execute("select id, name from materials")
        id_to_name = {row["id"]: row["name"] for row in cur.fetchall()}

    rows_by_material: dict[str, list[dict]] = {}
    for row in history_rows:
        name = id_to_name.get(row["material_id"])
        rows_by_material.setdefault(name, []).append(row)

    # Trend and sparkline compare only rows scored under the latest rule
    # version, so a scoring-rule change does not show as a jump in risk.
    history_by_material: dict[str, list[int]] = {
        name: [r["score"] for r in latest_rule_version_only(rows, lambda r: r["rule_version"])]
        for name, rows in rows_by_material.items()
    }

    return latest, history_by_material


def _fetch_guest_briefs():
    conn = _connection()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            select material_name, score, trend, summary, snapshot_date
            from guest_demo_snapshots
            where snapshot_date = (
                select max(snapshot_date) from guest_demo_snapshots g2
                where g2.material_name = guest_demo_snapshots.material_name
            )
            order by material_name
            """
        )
        latest = cur.fetchall()

        cur.execute(
            "select material_name, snapshot_date, score from guest_demo_snapshots order by material_name, snapshot_date"
        )
        history_rows = cur.fetchall()

    history_by_material: dict[str, list[int]] = {}
    for row in history_rows:
        history_by_material.setdefault(row["material_name"], []).append(row["score"])

    return latest, history_by_material


@st.cache_data(ttl=60)
def _fetch_portfolio_history() -> pd.DataFrame:
    """Full daily_snapshots history for every material, as a long dataframe.

    Backs Portfolio View only — Daily Brief / Guest Mode keep their own
    narrower queries above unchanged.
    """
    conn = _connection()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(
            """
            select m.name as material, ds.snapshot_date as date, ds.score as score
            from daily_snapshots ds
            join materials m on m.id = ds.material_id
            order by ds.snapshot_date, m.name
            """
        )
        rows = cur.fetchall()
    return pd.DataFrame(rows, columns=["material", "date", "score"])


def _sparkline_svg(scores: list[int], color: str, width: int = 236, height: int = 56) -> str:
    if len(scores) < 2:
        return ""
    lo, hi = min(scores), max(scores)
    span = max(hi - lo, 1)
    pad = 6
    step = (width - 2 * pad) / (len(scores) - 1)

    def y_of(v: int) -> float:
        return height - pad - ((v - lo) / span) * (height - 2 * pad)

    points = [(pad + i * step, y_of(v)) for i, v in enumerate(scores)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    area = f"{pad:.1f},{height - pad:.1f} " + line + f" {points[-1][0]:.1f},{height - pad:.1f}"
    gid = f"grad{abs(hash((tuple(scores), color))) % 100000}"

    return _clean(f"""
    <svg width="100%" height="{height}" viewBox="0 0 {width} {height}" preserveAspectRatio="none">
      <defs>
        <linearGradient id="{gid}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="{color}" stop-opacity="0.35"/>
          <stop offset="100%" stop-color="{color}" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <polygon points="{area}" fill="url(#{gid})" />
      <polyline points="{line}" fill="none" stroke="{color}" stroke-width="2.2"
                stroke-linejoin="round" stroke-linecap="round"/>
    </svg>
    """)


def _safe_link(url: str) -> str | None:
    """Only plain https links from stored evidence are rendered."""
    return url if isinstance(url, str) and url.startswith("https://") else None


def _render_provenance(as_of, latest_date, factors: dict | None, sources: dict | None,
                       evidence: list | None, rule_version: str | None) -> str:
    """The "as of when, from which sources, under which rules, and what
    evidence" block under a card. Every stored value is HTML-escaped: news
    titles and publishers come from outside feeds."""
    e = html.escape
    parts = []
    if as_of is not None:
        if latest_date is not None and as_of < latest_date:
            parts.append(f'<div class="sw-incomplete">Incomplete today. Last good reading: {e(str(as_of))}</div>')
        parts.append(f'<div class="sw-prov">As of {e(str(as_of))} (UTC)</div>')
    if factors:
        f = " · ".join(f"{e(label)} {e(str(factors.get(key, '–')))}"
                       for key, label in (("price", "Price"), ("export", "Export"), ("trade", "Trade")))
        parts.append(f'<div class="sw-prov">Factors: {f}</div>')
    if sources:
        s = ", ".join(
            f"{e(src)} {'ok' if (info or {}).get('status') == 'ok' else 'missing'}"
            for src, info in sources.items()
        )
        parts.append(f'<div class="sw-prov">Sources: {s}</div>')
    elif as_of is not None:
        parts.append('<div class="sw-prov">Sources: not recorded for this reading</div>')
    if evidence:
        items = []
        for story in evidence[:3]:
            title = e(str(story.get("title", "")))
            link = _safe_link(story.get("link", ""))
            date_txt = e(str(story.get("published", ""))[:10])
            items.append(
                f'<li><a href="{e(link)}" target="_blank" rel="noopener noreferrer">{title}</a> {date_txt}</li>'
                if link else f"<li>{title} {date_txt}</li>"
            )
        parts.append(f'<ul class="sw-evidence">{"".join(items)}</ul>')
    if rule_version or as_of is not None:
        parts.append(f'<div class="sw-prov sw-rule">Rules: {e(rule_version or "not recorded")}</div>')
    return "".join(parts)


def _render_card(name: str, symbol: str | None, score: int, summary: str, history: list[int],
                 provenance: str = "") -> str:
    band = _risk_band(score)
    trend = compute_trend(history) if history else "unchanged"
    tmeta = TREND_META[trend]
    symbol_chip = f'<span class="sw-symbol">{symbol}</span>' if symbol else ""
    spark = _sparkline_svg(history, band["color"]) if len(history) >= 2 else (
        '<div class="sw-nohistory">Not enough history yet</div>'
    )
    return _clean(f"""
    <div class="sw-card" style="--band: {band['color']}">
      <div class="sw-card-head">
        <div class="sw-card-title">{name} {symbol_chip}</div>
        <div class="sw-risk-pill" style="color:{band['color']}; border-color:{band['color']}55; background:{band['color']}1a;">
          {band['label']}
        </div>
      </div>
      <div class="sw-score-row">
        <span class="sw-score" style="color:{band['color']}">{score}</span>
        <span class="sw-score-max">/100</span>
        <span class="sw-trend" style="color:{tmeta['color']}">{tmeta['arrow']} {trend}</span>
      </div>
      <div class="sw-summary">{summary}</div>
      <div class="sw-sparkline">{spark}</div>
      {provenance}
    </div>
    """)


def _render_grid(cards_html: list[str]) -> None:
    st.markdown(f'<div class="sw-grid">{"".join(cards_html)}</div>', unsafe_allow_html=True)


def _render_stats(scores: list[int], label: str) -> None:
    if not scores:
        return
    avg = round(sum(scores) / len(scores))
    elevated = sum(1 for s in scores if s >= 70)
    moderate = sum(1 for s in scores if 40 <= s < 70)
    low = len(scores) - elevated - moderate
    tiles = [
        (str(len(scores)), f"{label} tracked"),
        (str(avg), "Avg. risk score"),
        (str(elevated), "Elevated"),
        (str(moderate), "Moderate"),
        (str(low), "Low"),
    ]
    cols = st.columns(len(tiles))
    for col, (value, caption) in zip(cols, tiles):
        col.markdown(
            f'<div class="sw-stat"><div class="sw-stat-value">{value}</div>'
            f'<div class="sw-stat-label">{caption}</div></div>',
            unsafe_allow_html=True,
        )


def _build_portfolio_chart(filtered: pd.DataFrame, theme: dict) -> alt.LayerChart:
    plot_df = filtered.copy()
    color_scale = alt.Scale(domain=list(MATERIAL_COLORS.keys()), range=list(MATERIAL_COLORS.values()))

    line = (
        alt.Chart(plot_df)
        .mark_line(strokeWidth=2.2)
        .encode(
            x=alt.X("date:T", title=None),
            y=alt.Y("score:Q", title="Risk score", scale=alt.Scale(domain=[0, 100])),
            color=alt.Color("material:N", scale=color_scale, title="Material"),
        )
    )

    # Nearest-date hover, not nearest-point: two materials can land on the
    # exact same score on the same day, which makes a single overlapping
    # pixel an impossible hover target. Selecting the whole date column
    # instead means every material at that date becomes its own larger,
    # separately-hoverable point rather than one ambiguous overlap.
    nearest = alt.selection_point(nearest=True, on="mouseover", fields=["date"], empty=False)

    selectors = (
        alt.Chart(plot_df)
        .mark_point()
        .encode(x="date:T", opacity=alt.value(0))
        .add_params(nearest)
    )

    points = line.mark_point(size=90, filled=True).encode(
        opacity=alt.condition(nearest, alt.value(1), alt.value(0)),
        tooltip=[
            alt.Tooltip("material:N", title="Material"),
            alt.Tooltip("date:T", title="Date"),
            alt.Tooltip("score:Q", title="Score"),
        ],
    )

    rule = alt.Chart(plot_df).mark_rule(color=theme["chart_rule"]).encode(x="date:T").transform_filter(nearest)

    daily_avg = filtered.groupby("date", as_index=False)["score"].mean()
    avg_line = (
        alt.Chart(daily_avg)
        .mark_line(strokeDash=[5, 4], color=theme["chart_avg_line"], strokeWidth=1.6)
        .encode(x="date:T", y="score:Q", tooltip=[alt.Tooltip("score:Q", title="Avg", format=".1f")])
    )

    chart = (line + selectors + rule + points + avg_line).properties(height=380).interactive()
    return (
        chart.configure(background=theme["chart_bg"])
        .configure_view(strokeWidth=0)
        .configure_axis(
            labelColor=theme["chart_axis"], titleColor=theme["chart_axis_title"], gridColor=theme["chart_grid"],
            domainColor=theme["chart_grid"], tickColor=theme["chart_grid"], labelFont="Inter", titleFont="Space Grotesk",
        )
        .configure_legend(
            labelColor=theme["chart_legend_label"], titleColor=theme["chart_legend_title"],
            labelFont="Inter", titleFont="Space Grotesk",
        )
    )


def _build_export_xlsx(filtered: pd.DataFrame) -> bytes:
    daily = filtered.sort_values(["date", "material"])[["date", "material", "score"]]
    summary = (
        filtered.groupby("material")["score"]
        .agg(min="min", max="max", avg="mean", latest="last")
        .reset_index()
        .round(1)
        .sort_values("material")
    )
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        daily.to_excel(writer, sheet_name="Daily Scores", index=False)
        summary.to_excel(writer, sheet_name="Summary", index=False)
    return buf.getvalue()


@st.cache_data(ttl=3600)
def _fetch_material_countries() -> dict[str, list[str]]:
    """Producer countries per material -- reference data, not a daily
    signal, so a longer TTL than the score queries above."""
    conn = _connection()
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("select name, primary_producers from materials")
        rows = cur.fetchall()
    return {row["name"]: (row["primary_producers"] or []) for row in rows}


def _build_country_risk(history: pd.DataFrame, countries_by_material: dict[str, list[str]]) -> pd.DataFrame:
    """One row per producer country, scored by the HIGHEST latest risk among
    the materials it supplies -- not an average, so a country supplying one
    elevated-risk material isn't diluted by its calmer materials."""
    latest = history.sort_values("date").groupby("material").tail(1)
    rows = [
        {"country": country, "material": r["material"], "score": r["score"]}
        for _, r in latest.iterrows()
        for country in countries_by_material.get(r["material"], [])
    ]
    if not rows:
        return pd.DataFrame(columns=["country", "score", "top_material", "materials"])
    df = pd.DataFrame(rows)
    grouped = df.loc[df.groupby("country")["score"].idxmax()].rename(columns={"material": "top_material"})
    grouped = grouped.set_index("country")
    grouped["materials"] = df.groupby("country")["material"].apply(lambda s: ", ".join(sorted(set(s))))
    return grouped.reset_index()[["country", "score", "top_material", "materials"]]


def _build_country_map(country_df: pd.DataFrame, theme: dict) -> go.Figure:
    """Static choropleth (no lat/lon needed -- plotly resolves country
    names) shaded by risk band. dragmode/scrollZoom are disabled at call
    site so this stays a fixed view, not a pannable map, for a predictable
    live demo."""
    band_colorscale = [
        [0.0, RISK_BANDS["low"]["color"]], [0.4, RISK_BANDS["low"]["color"]],
        [0.4, RISK_BANDS["moderate"]["color"]], [0.7, RISK_BANDS["moderate"]["color"]],
        [0.7, RISK_BANDS["elevated"]["color"]], [1.0, RISK_BANDS["elevated"]["color"]],
    ]
    fig = go.Figure(data=go.Choropleth(
        locations=country_df["country"],
        locationmode="country names",
        z=country_df["score"],
        zmin=0, zmax=100,
        colorscale=band_colorscale,
        marker_line_color=theme["map_border"],
        marker_line_width=0.6,
        showscale=False,
        customdata=country_df[["top_material", "materials"]],
        hovertemplate="<b>%{location}</b><br>Highest-risk material: %{customdata[0]} (%{z})"
                      "<br>Tracked materials here: %{customdata[1]}<extra></extra>",
    ))
    fig.update_geos(
        showframe=False, showcoastlines=False, bgcolor="rgba(0,0,0,0)",
        projection_type="natural earth", landcolor=theme["map_land"], showocean=True, oceancolor=theme["map_ocean"],
    )
    fig.update_layout(
        margin=dict(l=0, r=0, t=0, b=0), paper_bgcolor="rgba(0,0,0,0)",
        height=420, font=dict(color=theme["map_font"], family="Inter"),
    )
    return fig


st.set_page_config(page_title="SupplyWatch Daily Brief", page_icon="\U0001F4CA", layout="wide")

if "page" not in st.session_state:
    st.session_state.page = "Daily Brief"
if "theme" not in st.session_state:
    st.session_state.theme = "dark"

T = THEMES[st.session_state.theme]

st.markdown(
    f"""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@500;700&display=swap');

    html, body, [class*="css"] {{ font-family: 'Inter', sans-serif; }}
    .stApp {{ background: {T['app_bg']}; }}
    .block-container {{ padding-top: 2.2rem; max-width: 1180px; }}
    section[data-testid="stSidebar"] {{ background: {T['sidebar_bg']}; border-right: 1px solid {T['sidebar_border']}; }}
    section[data-testid="stSidebar"] .stButton button {{
        width: 100%; text-align: left; font-family: 'Space Grotesk', sans-serif; font-weight: 600;
        background: transparent; border: 1px solid transparent; color: {T['nav_text']};
    }}
    section[data-testid="stSidebar"] .stButton button:hover {{ border-color: {T['nav_hover_border']}; color: {T['nav_text_hover']}; }}

    .sw-hero-title {{
        font-family: 'Space Grotesk', sans-serif; font-weight: 700;
        font-size: 2.1rem; color: {T['text_primary']}; letter-spacing: -0.02em; margin-bottom: 0.1rem;
    }}
    .sw-hero-sub {{
        font-family: 'JetBrains Mono', monospace; font-size: 0.82rem;
        color: {T['text_muted']}; letter-spacing: 0.02em;
    }}

    .sw-stat {{
        background: {T['card_bg']}; border: 1px solid {T['card_border']}; border-radius: 10px;
        padding: 14px 6px; text-align: center; margin-bottom: 6px;
    }}
    .sw-stat-value {{
        font-family: 'Space Grotesk', sans-serif; font-size: 1.6rem; font-weight: 700; color: {T['text_primary']};
    }}
    .sw-stat-label {{
        font-family: 'Inter', sans-serif; font-size: 0.72rem; color: {T['chart_axis']};
        text-transform: uppercase; letter-spacing: 0.04em; margin-top: 2px;
    }}

    .sw-section-label {{
        font-family: 'Space Grotesk', sans-serif; font-weight: 600; font-size: 1.05rem;
        color: {T['chart_legend_title']}; margin: 1.6rem 0 0.2rem 0;
    }}
    .sw-section-caption {{ font-family: 'Inter'; font-size: 0.85rem; color: {T['text_muted']}; margin-bottom: 1rem; }}

    .sw-grid {{
        display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
        gap: 18px; margin-top: 0.6rem;
    }}
    .sw-card {{
        background: {T['card_bg']}; border: 1px solid {T['card_border']}; border-left: 4px solid var(--band);
        border-radius: 14px; padding: 18px 20px 14px 20px;
        box-shadow: {T['card_shadow']};
    }}
    .sw-card-head {{ display: flex; justify-content: space-between; align-items: center; }}
    .sw-card-title {{
        font-family: 'Space Grotesk', sans-serif; font-weight: 600; font-size: 1rem; color: {T['text_primary']};
    }}
    .sw-symbol {{
        font-family: 'JetBrains Mono', monospace; font-size: 0.68rem; color: {T['chart_axis']};
        background: {T['chip_bg']}; padding: 1px 6px; border-radius: 5px; margin-left: 4px;
    }}
    .sw-risk-pill {{
        font-family: 'Inter'; font-size: 0.68rem; font-weight: 600; padding: 3px 9px;
        border-radius: 999px; border: 1px solid; text-transform: uppercase; letter-spacing: 0.03em;
    }}
    .sw-score-row {{ display: flex; align-items: baseline; gap: 6px; margin-top: 10px; }}
    .sw-score {{ font-family: 'JetBrains Mono', monospace; font-size: 2.4rem; font-weight: 700; line-height: 1; }}
    .sw-score-max {{ font-family: 'JetBrains Mono', monospace; font-size: 0.95rem; color: {T['text_muted']}; }}
    .sw-trend {{
        font-family: 'Inter'; font-size: 0.75rem; font-weight: 600; margin-left: auto;
        text-transform: capitalize;
    }}
    .sw-summary {{ font-family: 'Inter'; font-size: 0.8rem; color: {T['text_secondary']}; line-height: 1.5; margin-top: 10px; min-height: 2.6em; }}
    .sw-sparkline {{ margin-top: 12px; line-height: 0; }}
    .sw-nohistory {{ font-family: 'Inter'; font-size: 0.72rem; color: {T['text_faint']}; padding: 14px 0; }}
    .sw-prov {{ font-family: 'Inter'; font-size: 0.72rem; color: {T['text_muted']}; line-height: 1.5; margin-top: 4px; }}
    .sw-rule {{ font-family: 'JetBrains Mono', monospace; color: {T['text_faint']}; }}
    .sw-incomplete {{ font-family: 'Inter'; font-size: 0.75rem; font-weight: 600; color: #fbbf24; margin-top: 10px; }}
    .sw-evidence {{ font-family: 'Inter'; font-size: 0.72rem; color: {T['text_secondary']}; margin: 6px 0 0 0; padding-left: 16px; }}
    .sw-evidence a {{ color: {T['text_secondary']}; }}

    [data-baseweb="tag"] {{ background-color: {T['tag_bg']} !important; border: 1px solid {T['tag_border']} !important; }}
    [data-baseweb="tag"] span, [data-baseweb="tag"] * {{ color: {T['tag_text']} !important; fill: {T['tag_text']} !important; font-family: 'Inter'; }}
    div[data-testid="stDateInput"] input, div[data-baseweb="select"] {{ font-family: 'Inter'; }}
    </style>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.markdown('<div class="sw-hero-sub" style="margin-bottom:1rem;">SUPPLYWATCH</div>', unsafe_allow_html=True)
    for page_name in PAGES:
        is_active = st.session_state.page == page_name
        if st.button(("● " if is_active else "  ") + page_name, key=f"nav_{page_name}", use_container_width=True):
            st.session_state.page = page_name

    st.write("")
    theme_label = "☀️ Light mode" if st.session_state.theme == "dark" else "🌙 Dark mode"
    if st.button(theme_label, key="toggle_theme", use_container_width=True):
        st.session_state.theme = "light" if st.session_state.theme == "dark" else "dark"
        st.rerun()

st.markdown('<div class="sw-hero-title">SupplyWatch — Daily Signal Dashboard</div>', unsafe_allow_html=True)
st.markdown(
    '<div class="sw-hero-sub">INGESTION → SCORING → DAILY SNAPSHOT → DELTA/HISTORY → DELIVERY</div>',
    unsafe_allow_html=True,
)
st.write("")

page = st.session_state.page

if page == "Daily Brief":
    try:
        latest, history = _fetch_daily_briefs()
    except Exception as exc:  # pragma: no cover - dashboard display path only
        st.error(f"Could not load daily snapshots: {exc}")
        latest, history = [], {}

    if not latest:
        st.info("No daily snapshots yet. Run the daily snapshot job (or scripts/backfill_snapshots.py) first.")
    else:
        _render_stats([row["score"] for row in latest], "materials")
        st.markdown('<div class="sw-section-label">Tracked materials</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="sw-section-caption">Authenticated view — one card per material, 7-day trend from the delta/history module.</div>',
            unsafe_allow_html=True,
        )
        # A material whose newest row is older than the newest row of any
        # material was skipped on the latest run (a source failed).
        latest_date = max(row["snapshot_date"] for row in latest)
        cards = [
            _render_card(
                row["name"], row["symbol"], row["score"], row["summary"], history.get(row["name"], []),
                _render_provenance(row["snapshot_date"], latest_date, row["factors"], row["sources"],
                                   row["evidence"], row["rule_version"]),
            )
            for row in latest
        ]
        _render_grid(cards)

elif page == "Guest Mode":
    try:
        g_latest, g_history = _fetch_guest_briefs()
    except Exception as exc:  # pragma: no cover
        st.error(f"Could not load guest snapshots: {exc}")
        g_latest, g_history = [], {}

    if not g_latest:
        st.info("No guest snapshots yet. Run scripts/backfill_snapshots.py first.")
    else:
        _render_stats([row["score"] for row in g_latest], "demo materials")
        st.markdown('<div class="sw-section-label">Free, no signup</div>', unsafe_allow_html=True)
        st.markdown(
            '<div class="sw-section-caption">Served entirely from guest_demo_snapshots — isolated from the authenticated pipeline above.</div>',
            unsafe_allow_html=True,
        )
        cards = [
            _render_card(row["material_name"], None, row["score"], row["summary"], g_history.get(row["material_name"], []))
            for row in g_latest
        ]
        _render_grid(cards)

elif page == "Portfolio View":
    st.markdown('<div class="sw-section-label">Portfolio view</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="sw-section-caption">Per-material risk over time (colored by each material\'s latest risk band), '
        'with the cross-material average shown only as a thin reference line — a blended average across unrelated '
        'materials is not a number worth leading with.</div>',
        unsafe_allow_html=True,
    )

    try:
        full_history = _fetch_portfolio_history()
    except Exception as exc:  # pragma: no cover
        st.error(f"Could not load portfolio history: {exc}")
        full_history = pd.DataFrame(columns=["material", "date", "score"])

    if full_history.empty:
        st.info("No snapshot history yet. Run scripts/backfill_snapshots.py first.")
    else:
        full_history["date"] = pd.to_datetime(full_history["date"]).dt.date
        min_date, max_date = full_history["date"].min(), full_history["date"].max()
        all_materials = sorted(full_history["material"].unique())

        col_range, col_materials = st.columns([1, 2])
        with col_range:
            date_range = st.date_input(
                "Date range", value=(min_date, max_date), min_value=min_date, max_value=max_date
            )
        with col_materials:
            selected_materials = st.multiselect("Materials", options=all_materials, default=all_materials)

        if not isinstance(date_range, tuple) or len(date_range) != 2:
            st.warning("Pick a start and end date to see the graph.")
        elif not selected_materials:
            st.warning("Select at least one material to see the graph.")
        else:
            start_date, end_date = date_range
            filtered = full_history[
                (full_history["date"] >= start_date)
                & (full_history["date"] <= end_date)
                & (full_history["material"].isin(selected_materials))
            ]
            if filtered.empty:
                st.warning("No snapshot data in that date range for the selected materials.")
            else:
                st.altair_chart(_build_portfolio_chart(filtered, T), use_container_width=True)

                xlsx_bytes = _build_export_xlsx(filtered)
                st.download_button(
                    "Export .xlsx (daily scores + summary)",
                    data=xlsx_bytes,
                    file_name=f"supplywatch_portfolio_{start_date}_{end_date}.xlsx",
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )

else:  # Risk Map
    st.markdown('<div class="sw-section-label">Risk map</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="sw-section-caption">Countries shaded by the highest current risk score among the '
        'materials they supply — not an average, so one elevated material is never diluted by a calmer one. '
        'Static view (no pan/zoom), built from the same daily snapshots as Portfolio View.</div>',
        unsafe_allow_html=True,
    )

    try:
        full_history = _fetch_portfolio_history()
        countries_by_material = _fetch_material_countries()
    except Exception as exc:  # pragma: no cover - dashboard display path only
        st.error(f"Could not load risk map data: {exc}")
        full_history = pd.DataFrame(columns=["material", "date", "score"])
        countries_by_material = {}

    if full_history.empty:
        st.info("No snapshot history yet. Run scripts/backfill_snapshots.py first.")
    else:
        full_history["date"] = pd.to_datetime(full_history["date"]).dt.date
        all_materials = sorted(full_history["material"].unique())
        last_synced = full_history["date"].max()

        st.markdown(
            f'<div class="sw-hero-sub" style="margin-bottom:0.8rem;">'
            f'LAST SYNCED · {last_synced} · {len(all_materials)} MATERIALS MONITORED</div>',
            unsafe_allow_html=True,
        )

        selected_materials = st.multiselect(
            "Materials", options=all_materials, default=all_materials, key="riskmap_materials"
        )

        if not selected_materials:
            st.warning("Select at least one material to see the map and chart.")
        else:
            filtered = full_history[full_history["material"].isin(selected_materials)]
            country_df = _build_country_risk(filtered, countries_by_material)

            col_map, col_chart = st.columns([6, 5])
            with col_map:
                if country_df.empty:
                    st.info("No producer-country data for the selected materials.")
                else:
                    st.plotly_chart(
                        _build_country_map(country_df, T),
                        use_container_width=True,
                        config={"displayModeBar": False, "scrollZoom": False, "doubleClick": False},
                    )
                    legend = " &nbsp;&nbsp; ".join(
                        f'<span style="color:{v["color"]}">●</span> {v["label"]}' for v in RISK_BANDS.values()
                    )
                    st.markdown(f'<div class="sw-section-caption">{legend}</div>', unsafe_allow_html=True)
            with col_chart:
                st.altair_chart(_build_portfolio_chart(filtered, T), use_container_width=True)
