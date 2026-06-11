import streamlit as st
import pandas as pd
import plotly.graph_objects as go
import sqlite3, os, random, json
from datetime import datetime
from streamlit_autorefresh import st_autorefresh

# ── Constants ────────────────────────────────────────────────────────────────
REFRESH           = 60
PATIENTS_PER_TICK = 5
TOTAL_PATIENTS    = 5000
REROUTE_THRESHOLD = 85
MONITOR_THRESHOLD = 70
WAIT_REROUTE      = 90
DB_PATH      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "er_wait_times.db")
HANDOFF_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "handoff_snapshot.json")

# ── Page config ──────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="ClearPath ER Analytics",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Auto-refresh ─────────────────────────────────────────────────────────────
tick = st_autorefresh(interval=60000, limit=None, key="er_refresh")

# ── Streaming cursor ──────────────────────────────────────────────────────────
current_patients = min((tick + 1) * PATIENTS_PER_TICK, TOTAL_PATIENTS)

# ── Session state ─────────────────────────────────────────────────────────────
if "reroute_log" not in st.session_state:
    st.session_state.reroute_log = []

# ── Database guard ────────────────────────────────────────────────────────────
if not os.path.exists(DB_PATH):
    st.error(f"Database not found: {DB_PATH}")
    st.info("Run pipeline.py first.")
    st.stop()

# ── Design tokens ─────────────────────────────────────────────────────────────
URGENCY_COLOR = {
    "Critical": "#ef4444", "High": "#f97316",
    "Medium":   "#eab308", "Low":  "#22c55e",
}
URGENCY_BG = {
    "Critical": "rgba(239,68,68,0.10)",   "High":   "rgba(249,115,22,0.08)",
    "Medium":   "rgba(234,179,8,0.07)",   "Low":    "rgba(34,197,94,0.06)",
}
RISK_COLOR  = {
    "CRITICAL": "#ef4444", "HIGH": "#f97316",
    "NORMAL":   "#3b82f6", "LOW":  "#22c55e",
}
ESI_LABEL   = {"Critical": "T1", "High": "T2", "Medium": "T3", "Low": "T4"}
REGION_COLOR = {"Urban": "#3b82f6", "Rural": "#22c55e"}

DARK = dict(
    plot_bgcolor  = "#111827",
    paper_bgcolor = "#111827",
    font          = dict(color="white", size=11),
    xaxis         = dict(gridcolor="#1e293b", zerolinecolor="#1e293b",
                         tickfont=dict(color="#94a3b8", size=10)),
    yaxis         = dict(gridcolor="#1e293b", zerolinecolor="#1e293b",
                         tickfont=dict(color="#94a3b8", size=10)),
    margin        = dict(l=10, r=10, t=40, b=40),
    showlegend    = False,
)

# ── Simulation data ───────────────────────────────────────────────────────────
FIRST_NAMES = [
    "James","Maria","Robert","Linda","David","Sofia",
    "Carlos","Elena","Michael","Patricia","Ahmed","Barbara",
    "William","Fatima","John","Ana","Kevin","Sandra",
]
LAST_INITIALS = ["M.","S.","K.","G.","D.","R.","A.","B.","T.","C.","L.","P."]
COMPLAINTS = {
    "Critical": ["Severe trauma","Cardiac arrest","Respiratory failure","Stroke","Anaphylaxis"],
    "High":     ["Active bleeding","Chest pain","Head trauma","Sepsis","Severe SOB"],
    "Medium":   ["Abdominal pain","Vomiting blood","High fever","Fracture","Severe headache"],
    "Low":      ["Back pain","UTI symptoms","Sprained ankle","Minor laceration","Nausea"],
}
STATUS_BY_URGENCY = {
    "Critical": ["In Room","In Room","In Triage"],
    "High":     ["In Triage","In Room","Waiting"],
    "Medium":   ["In Triage","Waiting","Waiting"],
    "Low":      ["Waiting","Waiting","Waiting"],
}

def sim_name(row_idx, t):
    random.seed(row_idx * 997 + t * 31)
    return f"{random.choice(FIRST_NAMES)} {random.choice(LAST_INITIALS)}"

def sim_complaint(urgency, row_idx, t):
    random.seed(row_idx * 1009 + t * 37)
    return random.choice(COMPLAINTS.get(urgency, ["General symptoms"]))

def sim_status(urgency, row_idx):
    random.seed(row_idx * 1013)
    return random.choice(STATUS_BY_URGENCY.get(urgency, ["Waiting"]))

# ── Bed matrix ────────────────────────────────────────────────────────────────
def generate_zone(zone_id, n_beds, base_occ, t):
    beds = []
    for i in range(n_beds):
        random.seed(hash(f"{zone_id}_{i}") % 99991)
        base = "occupied" if random.random() < base_occ else "empty"
        random.seed(hash(f"{zone_id}_{i}_{t}") % 99991)
        r = random.random()
        if   base == "occupied" and r < 0.08: state = "cleaning"
        elif base == "cleaning" and r < 0.50: state = "empty"
        elif base == "empty"    and r < 0.18: state = "occupied"
        elif r < 0.04:                         state = "boarding"
        else:                                  state = base
        beds.append(state)
    return beds

BED_COLOR = {
    "occupied": "rgba(239,68,68,0.20)",
    "empty":    "rgba(34,197,94,0.15)",
    "cleaning": "rgba(234,179,8,0.18)",
    "boarding": "rgba(168,85,247,0.18)",
}

# ── Simulated occupancy (Bug 1 fix) ──────────────────────────────────────────
HOSPITAL_BEDS = {
    "HOSP-1": 124,
    "HOSP-2": 124,
    "HOSP-3": 31,
    "HOSP-4": 30,
    "HOSP-5": 126,
}

def get_simulated_occupancy(hospital_id: str, t: int) -> float:
    """Realistic per-tick occupancy 0–100%. Rural fills faster than Urban."""
    base_rates = {
        "HOSP-1": 0.62,
        "HOSP-2": 0.68,
        "HOSP-3": 0.74,
        "HOSP-4": 0.71,
        "HOSP-5": 0.58,
    }
    base = base_rates.get(hospital_id, 0.65)
    random.seed(hash(f"{hospital_id}_{t}") % 99991)
    variation = random.uniform(-0.08, 0.12)
    occ = min(max(base + variation, 0.10), 0.98)
    return round(occ * 100, 1)

# ── Rerouting ─────────────────────────────────────────────────────────────────
def get_reroute_destination(from_id, from_region, hdf):
    candidates = hdf[hdf["hospital_id"] != from_id].copy()
    if from_region == "Rural":
        pool = candidates[candidates["region"] == "Urban"]
    else:
        pool = candidates[candidates["region"] == "Urban"]
    if pool.empty:
        return None
    best = pool.loc[pool["occupancy_pct"].idxmin()]
    return best["hospital_name"], best["hospital_id"], best["occupancy_pct"], best["avg_wait"]

# ── Surge level ───────────────────────────────────────────────────────────────
def compute_surge_level(summary_df, hdf):
    max_occ = hdf["occupancy_pct"].max()
    crit_row = summary_df[summary_df["urgency_level"] == "Critical"]["avg_pred_wait"]
    crit_wait = float(crit_row.values[0]) if len(crit_row) > 0 else 0.0
    if max_occ > REROUTE_THRESHOLD or crit_wait > 30:
        return "RED",    "#ef4444", "Surge — diversion risk"
    elif max_occ > MONITOR_THRESHOLD or crit_wait > 20:
        return "YELLOW", "#eab308", "Monitor — evening peak"
    else:
        return "GREEN",  "#22c55e", "Normal operations"

# ── DB helpers ────────────────────────────────────────────────────────────────
def _conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)

@st.cache_data(ttl=REFRESH)
def load_kpi_summary():
    sql = """
    SELECT p.urgency_level, COUNT(*) AS n,
        ROUND(AVG(p.predicted_wait_min),1)          AS avg_pred_wait,
        ROUND(AVG(p.predicted_bed_time_min),1)       AS avg_bed_time,
        ROUND(AVG(v.total_wait_time),1)              AS avg_actual,
        ROUND(AVG(ABS(p.predicted_wait_min - v.total_wait_time)),1) AS mae,
        SUM(CASE WHEN p.risk_flag='CRITICAL' THEN 1 ELSE 0 END)                        AS critical_alerts,
        SUM(CASE WHEN v.patient_outcome='Left Without Being Seen' THEN 1 ELSE 0 END)    AS lwbs_count
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY p.urgency_level
    ORDER BY CASE p.urgency_level
        WHEN 'Critical' THEN 1 WHEN 'High' THEN 2
        WHEN 'Medium'   THEN 3 WHEN 'Low'  THEN 4 END
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_hospital_network():
    sql = """
    SELECT v.hospital_id, v.hospital_name, v.region,
        COUNT(*)                                                                        AS patient_count,
        ROUND(AVG(v.total_wait_time),1)                                                AS avg_wait,
        ROUND(AVG(v.facility_size_beds),0)                                             AS avg_beds,
        SUM(CASE WHEN v.urgency_level='Critical' THEN 1 ELSE 0 END)                   AS critical_count,
        SUM(CASE WHEN v.patient_outcome='Left Without Being Seen' THEN 1 ELSE 0 END)  AS lwbs_count,
        ROUND(AVG(v.nurse_to_patient_ratio),1)                                         AS avg_nurse_ratio
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY v.hospital_id, v.hospital_name, v.region
    ORDER BY v.region DESC, v.hospital_id
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_queue(n, urgency_tuple, risk_tuple):
    sql = f"""
    SELECT p.visit_id, p.urgency_level,
        ROUND(p.predicted_wait_min,1)      AS pred_wait,
        ROUND(p.predicted_bed_time_min,1)  AS bed_time,
        p.risk_flag, v.time_of_day, v.region,
        v.hospital_id, v.hospital_name,
        ROUND(v.nurse_to_patient_ratio,1)  AS nurse_ratio,
        ROUND(v.total_wait_time,1)         AS actual_wait,
        v.patient_outcome
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    ORDER BY
        CASE p.urgency_level
            WHEN 'Critical' THEN 1 WHEN 'High' THEN 2
            WHEN 'Medium'   THEN 3 WHEN 'Low'  THEN 4 ELSE 5
        END ASC,
        p.predicted_wait_min ASC
    LIMIT {n}
    """
    with _conn() as c:
        df = pd.read_sql(sql, c)
    if urgency_tuple:
        df = df[df["urgency_level"].isin(urgency_tuple)]
    if risk_tuple:
        df = df[df["risk_flag"].isin(risk_tuple)]
    return df

@st.cache_data(ttl=REFRESH)
def load_wait_by_time_of_day():
    sql = """
    SELECT v.time_of_day,
        ROUND(AVG(v.total_wait_time),1) AS avg_wait,
        COUNT(*) AS n
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY v.time_of_day
    ORDER BY avg_wait DESC
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_wait_by_day():
    sql = """
    SELECT v.day_of_week,
        ROUND(AVG(v.total_wait_time),1) AS avg_wait
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY v.day_of_week
    ORDER BY CASE v.day_of_week
        WHEN 'Monday'    THEN 1 WHEN 'Tuesday'  THEN 2
        WHEN 'Wednesday' THEN 3 WHEN 'Thursday' THEN 4
        WHEN 'Friday'    THEN 5 WHEN 'Saturday' THEN 6
        WHEN 'Sunday'    THEN 7 END
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_nurse_ratio():
    sql = """
    SELECT ROUND(v.nurse_to_patient_ratio) AS ratio,
        ROUND(AVG(v.total_wait_time),1) AS avg_wait,
        COUNT(*) AS n
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY ROUND(v.nurse_to_patient_ratio)
    ORDER BY ratio
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_patient_outcomes():
    sql = """
    SELECT v.patient_outcome, p.urgency_level, COUNT(*) AS n
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY v.patient_outcome, p.urgency_level
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_wait_by_urgency():
    sql = """
    SELECT p.urgency_level,
        ROUND(AVG(v.total_wait_time),1) AS avg_wait
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY p.urgency_level
    ORDER BY avg_wait DESC
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_seasonal():
    sql = """
    SELECT v.season,
        ROUND(AVG(v.total_wait_time),1) AS avg_wait
    FROM predictions p JOIN er_visits v ON v.visit_id = p.visit_id
    GROUP BY v.season
    ORDER BY avg_wait DESC
    """
    with _conn() as c:
        return pd.read_sql(sql, c)

@st.cache_data(ttl=REFRESH)
def load_pipeline_log():
    try:
        sql = "SELECT * FROM pipeline_log ORDER BY id DESC LIMIT 5"
        with _conn() as c:
            return pd.read_sql(sql, c)
    except Exception:
        return pd.DataFrame()

# ── Global CSS ────────────────────────────────────────────────────────────────
st.markdown("""
<style>
  .stApp, .main, section.main > div { background-color: #0a0e1a !important; }
  .block-container { padding-top: 1rem !important; background-color: #0a0e1a !important; }
  div[data-testid="metric-container"] {
      background: #1e293b; border-radius: 8px;
      padding: 12px 16px; border: 1px solid #334155;
  }
  .live-badge {
      display: inline-block; background: #ef4444; color: white;
      font-size: 10px; font-weight: 700; padding: 2px 8px;
      border-radius: 12px; margin-left: 8px;
      animation: blink 1.5s ease-in-out infinite;
  }
  @keyframes blink { 0%,100%{opacity:1} 50%{opacity:.4} }
  .hosp-card {
      background: #1e293b; border-radius: 8px;
      padding: 12px 10px; margin-bottom: 4px;
  }
  .occ-track {
      background: #334155; border-radius: 4px;
      height: 8px; width: 100%; overflow: hidden; margin: 5px 0;
  }
  .occ-fill { height: 8px; border-radius: 4px; }
  .section-label {
      color: #64748b; font-size: 11px; margin-top: 2px; margin-bottom: 12px;
  }
</style>
""", unsafe_allow_html=True)

# ── Load core data ────────────────────────────────────────────────────────────
summary_df = load_kpi_summary()
hosp_df    = load_hospital_network()

if summary_df.empty:
    st.warning("No KPI data found — check predictions + er_visits tables.")
    st.stop()
if hosp_df.empty:
    st.warning("No hospital data found.")
    st.stop()

# Derived occupancy + status  (Bug 1 fix: use simulated occupancy, not historical ratio)
hosp_df = hosp_df.copy()
hosp_df["avg_wait"] = pd.to_numeric(hosp_df["avg_wait"], errors="coerce").fillna(0)
hosp_df["occupancy_pct"] = hosp_df["hospital_id"].apply(
    lambda hid: get_simulated_occupancy(hid, tick)
)
hosp_df["beds"] = hosp_df["hospital_id"].map(HOSPITAL_BEDS).fillna(50).astype(int)

def _hosp_status(row):
    if row["occupancy_pct"] > REROUTE_THRESHOLD or row["avg_wait"] > WAIT_REROUTE:
        return "REROUTE"
    if row["occupancy_pct"] > MONITOR_THRESHOLD:
        return "MONITOR"
    return "AVAILABLE"

hosp_df["status"] = hosp_df.apply(_hosp_status, axis=1)
surge_level, surge_color, surge_text = compute_surge_level(summary_df, hosp_df)

# ══════════════════════════════════════════════════════════════════════════════
# SIDEBAR
# ══════════════════════════════════════════════════════════════════════════════
with st.sidebar:
    st.markdown("## 🏥 ClearPath ER")
    st.divider()

    urgency_filter = st.multiselect(
        "Urgency Level",
        options=["Critical", "High", "Medium", "Low"],
        default=["Critical", "High", "Medium", "Low"],
    )
    risk_filter = st.multiselect(
        "Risk Flag",
        options=["CRITICAL", "HIGH", "NORMAL", "LOW"],
        default=["CRITICAL", "HIGH", "NORMAL", "LOW"],
    )
    queue_rows = st.slider("Queue rows", 5, 30, 15)

    st.divider()
    if st.button("🔄 Force refresh"):
        st.cache_data.clear()

    st.divider()
    st.markdown("**📋 Shift Handoff**")

    if st.button("💾 Save Handoff Snapshot"):
        crit_r = summary_df[summary_df["urgency_level"] == "Critical"]
        hosp_status_list = []
        for _, hr in hosp_df.iterrows():
            hosp_status_list.append({
                "hospital_id":   hr["hospital_id"],
                "hospital_name": hr["hospital_name"],
                "region":        hr["region"],
                "occupancy_pct": round(float(hr["occupancy_pct"]), 1),
                "avg_wait":      float(hr["avg_wait"]),
                "status":        hr["status"],
            })
        snapshot = {
            "saved_at":        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "tick":            tick,
            "current_patients": current_patients,
            "surge_level":     surge_level,
            "kpis": {
                "critical_count": int(summary_df[summary_df["urgency_level"] == "Critical"]["n"].sum()),
                "high_count":     int(summary_df[summary_df["urgency_level"] == "High"]["n"].sum()),
                "medium_count":   int(summary_df[summary_df["urgency_level"] == "Medium"]["n"].sum()),
                "low_count":      int(summary_df[summary_df["urgency_level"] == "Low"]["n"].sum()),
                "total_lwbs":     int(summary_df["lwbs_count"].sum()),
                "avg_wait_critical": float(crit_r["avg_actual"].values[0]) if not crit_r.empty else 0.0,
            },
            "hospital_status": hosp_status_list,
            "reroute_log":     st.session_state.reroute_log,
        }
        with open(HANDOFF_FILE, "w") as fh:
            json.dump(snapshot, fh, indent=2)
        st.success(f"Handoff snapshot saved at {datetime.now().strftime('%H:%M')}")

    if os.path.exists(HANDOFF_FILE):
        if st.button("📂 Load Last Handoff"):
            with open(HANDOFF_FILE) as fh:
                snap = json.load(fh)
            with st.expander(
                f"Handoff from previous shift — saved at {snap.get('saved_at', '?')}",
                expanded=True,
            ):
                st.markdown(
                    f"**Surge:** {snap.get('surge_level')} &nbsp;|&nbsp; "
                    f"**Tick:** {snap.get('tick')} &nbsp;|&nbsp; "
                    f"**Patients:** {snap.get('current_patients')}"
                )
                st.markdown("**KPIs:**")
                st.json(snap.get("kpis", {}))
                st.markdown("**Hospital Status:**")
                st.dataframe(
                    pd.DataFrame(snap.get("hospital_status", [])),
                    use_container_width=True, hide_index=True,
                )
                rlog = snap.get("reroute_log", [])
                if rlog:
                    st.markdown("**Rerouting Log:**")
                    for entry in rlog:
                        st.markdown(f"- {entry}")

    st.divider()
    with st.expander("🚨 Rerouting Log"):
        recent = st.session_state.reroute_log[-5:]
        if recent:
            for entry in reversed(recent):
                st.markdown(f"- {entry}")
        else:
            st.caption("No rerouting decisions logged yet.")

    st.divider()
    with st.expander("🔭 Planned Features"):
        st.markdown(
            "**UC-03:** Director's Shift Review — time-slider to replay historical windows "
            "and PDF export. Requires snapshot history table (not yet in pipeline).\n\n"
            "**UC-04:** Predictive Staffing — 2-hour arrival volume forecast with "
            "confidence band. Requires time-series forecasting model (future work).\n\n"
            "**UC-06:** Quality Audit Replay — replay high-LWBS shifts. Requires "
            "per-tick snapshot storage (future pipeline enhancement)."
        )

    st.divider()
    st.caption(f"DB: {DB_PATH}")
    st.caption(f"Updated: {datetime.now().strftime('%H:%M:%S')}")

# ══════════════════════════════════════════════════════════════════════════════
# HEADER
# ══════════════════════════════════════════════════════════════════════════════
hc1, hc2, hc3 = st.columns([2, 3, 2])
with hc1:
    st.markdown(
        '<h2 style="color:white;margin:0;padding:0">'
        'ClearPath ER Analytics'
        '<span class="live-badge">LIVE</span>'
        '</h2>',
        unsafe_allow_html=True,
    )
with hc2:
    st.markdown(
        f'<p style="text-align:center;color:#94a3b8;margin-top:14px;font-size:14px">'
        f'Streaming: <b style="color:white">{current_patients}</b> of {TOTAL_PATIENTS}'
        f' &nbsp;·&nbsp; Tick <b style="color:white">#{tick}</b></p>',
        unsafe_allow_html=True,
    )
with hc3:
    st.markdown(
        f'<div style="text-align:right;margin-top:10px">'
        f'<span style="background:{surge_color};color:white;padding:5px 16px;'
        f'border-radius:20px;font-weight:700;font-size:13px">'
        f'{surge_level} — {surge_text}</span>'
        f'<span style="color:#64748b;font-size:12px;margin-left:10px">'
        f'{datetime.now().strftime("%H:%M:%S")}</span></div>',
        unsafe_allow_html=True,
    )

st.markdown("<hr style='border-color:#1e293b;margin:10px 0'>", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# BAND 1 — KPI STRIP
# ══════════════════════════════════════════════════════════════════════════════
def _kpi_n(urgency):
    r = summary_df[summary_df["urgency_level"] == urgency]
    return int(r["n"].values[0]) if not r.empty else 0

def _kpi_wait(urgency):
    r = summary_df[summary_df["urgency_level"] == urgency]
    return float(r["avg_actual"].values[0]) if not r.empty else 0.0

avg_occ = sum(
    get_simulated_occupancy(hid, tick)
    for hid in ["HOSP-1", "HOSP-2", "HOSP-3", "HOSP-4", "HOSP-5"]
) / 5
occ_delta = "⚠ Over threshold" if avg_occ > REROUTE_THRESHOLD else ("Monitor" if avg_occ > MONITOR_THRESHOLD else "Normal")

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("🔴 Critical",           _kpi_n("Critical"))
k2.metric("🟠 High",               _kpi_n("High"))
k3.metric("🟡 Medium",             _kpi_n("Medium"))
k4.metric("🟢 Low",                _kpi_n("Low"))
k5.metric("🏥 Bed Occupancy",      f"{avg_occ:.1f}%", delta=occ_delta, delta_color="off")
k6.metric("⏱ Avg Wait (Critical)", f"{_kpi_wait('Critical'):.1f} min")

st.markdown("<hr style='border-color:#1e293b;margin:10px 0'>", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# BAND 2 — HOSPITAL NETWORK STATUS + REROUTING
# ══════════════════════════════════════════════════════════════════════════════
st.markdown(
    '<h3 style="color:white;margin-bottom:2px">'
    '🏥 Hospital Network — Real-Time Load &amp; Rerouting</h3>'
    '<p class="section-label">Real-Time Capacity — Analysis Point 1</p>',
    unsafe_allow_html=True,
)

hosp_cols = st.columns(5)
for idx, (_, hr) in enumerate(hosp_df.iterrows()):
    occ    = float(hr["occupancy_pct"])
    status = hr["status"]
    border = "#ef4444" if status == "REROUTE" else ("#eab308" if status == "MONITOR" else "#22c55e")
    pill   = {"REROUTE": ("#ef4444", "REROUTE →"), "MONITOR": ("#eab308", "MONITOR"), "AVAILABLE": ("#22c55e", "AVAILABLE")}[status]
    bar_c  = "#ef4444" if occ > REROUTE_THRESHOLD else ("#eab308" if occ > MONITOR_THRESHOLD else "#22c55e")
    wait_c = "#ef4444" if hr["avg_wait"] > WAIT_REROUTE else ("#eab308" if hr["avg_wait"] > 60 else "#22c55e")
    reg_c  = REGION_COLOR.get(hr["region"], "#94a3b8")
    short  = (hr["hospital_name"][:21] + "…") if len(hr["hospital_name"]) > 22 else hr["hospital_name"]

    with hosp_cols[idx]:
        st.markdown(
            f'<div class="hosp-card" style="border-left:3px solid {border}">'
            f'  <div style="font-size:12px;font-weight:700;color:white;line-height:1.3;margin-bottom:5px">{short}</div>'
            f'  <span style="background:{reg_c}22;color:{reg_c};font-size:10px;'
            f'        padding:2px 8px;border-radius:10px;font-weight:600">{hr["region"]}</span>'
            f'  <div style="margin-top:8px;font-size:12px;color:#94a3b8">'
            f'    Patients: <b style="color:white">{hr["patient_count"]}</b></div>'
            f'  <div style="font-size:12px;color:#94a3b8">'
            f'    Avg wait: <b style="color:{wait_c}">{hr["avg_wait"]} min</b></div>'
            f'  <div class="occ-track">'
            f'    <div class="occ-fill" style="width:{min(occ,100):.0f}%;background:{bar_c}"></div></div>'
            f'  <div style="font-size:11px;color:#94a3b8">'
            f'    Occupancy: <b style="color:white">{occ:.0f}%</b></div>'
            f'  <div style="margin-top:8px">'
            f'    <span style="background:{pill[0]};color:white;font-size:10px;'
            f'          font-weight:700;padding:3px 10px;border-radius:10px">{pill[1]}</span>'
            f'  </div>'
            f'</div>',
            unsafe_allow_html=True,
        )

# Rerouting alerts — only for RED hospitals (Bug 3 fix)
reroute_hospitals = hosp_df[hosp_df["status"] == "REROUTE"]
if len(reroute_hospitals) > 0:
    for _, hr in reroute_hospitals.iterrows():
        dest = get_reroute_destination(hr["hospital_id"], hr["region"], hosp_df)
        if dest is None:
            continue
        dest_name, dest_id, dest_occ, dest_wait = dest
        dest_region = hosp_df.loc[hosp_df["hospital_id"] == dest_id, "region"].values
        dest_region = dest_region[0] if len(dest_region) > 0 else "Unknown"

        st.warning(
            f"⚠ **{hr['hospital_name']}** at capacity "
            f"({hr['occupancy_pct']:.0f}%) — redirect ambulances to **{dest_name}**"
        )
        with st.expander(
            f"Rerouting details: {hr['hospital_name']} → {dest_name}",
            expanded=False,
        ):
            st.write(
                f"**From:** {hr['hospital_name']} ({hr['region']}) — "
                f"{hr['occupancy_pct']:.0f}% occupancy, {hr['avg_wait']} min avg wait"
            )
            st.write(
                f"**To:** {dest_name} — "
                f"{dest_occ:.0f}% occupancy, {dest_wait} min avg wait"
            )
            reason = (
                "Rural hospital → routing to Urban (4× more capacity)"
                if hr["region"] == "Rural"
                else "Urban at capacity → routing to lowest-load Urban hospital"
            )
            st.write(f"**Reason:** {reason}")
            if st.button(
                f"📋 Log decision: {hr['hospital_name']} → {dest_name}",
                key=f"log_{hr['hospital_id']}",
            ):
                entry = (
                    f"{datetime.now().strftime('%H:%M')} — "
                    f"{hr['hospital_name']} → {dest_name}"
                )
                st.session_state.reroute_log.append(entry)
                st.success("Decision logged.")
else:
    st.success("✅ All hospitals operating within normal capacity. No rerouting needed.")

st.markdown("<hr style='border-color:#1e293b;margin:10px 0'>", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# BAND 3 — PATIENT QUEUE + BED MATRIX
# ══════════════════════════════════════════════════════════════════════════════
st.markdown(
    '<p class="section-label">Wait Time Pressure — Analysis Point 2</p>',
    unsafe_allow_html=True,
)

queue_df = load_queue(current_patients, tuple(urgency_filter), tuple(risk_filter))

qcol, bcol = st.columns([6, 4])

# ── Queue ─────────────────────────────────────────────────────────────────────
with qcol:
    st.markdown(
        f'<div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">'
        f'  <span style="color:white;font-size:15px;font-weight:700">Patient Priority Queue</span>'
        f'  <span style="background:#1e293b;color:#94a3b8;font-size:11px;'
        f'        padding:3px 12px;border-radius:10px;border:1px solid #334155">'
        f'    {current_patients} patients · Tick #{tick}</span>'
        f'</div>',
        unsafe_allow_html=True,
    )

    if queue_df.empty:
        st.warning("No queue data for selected filters.")
    else:
        rows_html = []
        for i, (ri, row) in enumerate(queue_df.head(queue_rows).iterrows()):
            urg      = row["urgency_level"]
            uc       = URGENCY_COLOR.get(urg, "#94a3b8")
            ubg      = URGENCY_BG.get(urg, "rgba(148,163,184,0.06)")
            rc       = RISK_COLOR.get(row["risk_flag"], "#94a3b8")
            esi      = ESI_LABEL.get(urg, "??")
            name     = sim_name(i, tick)
            complaint = sim_complaint(urg, i, tick)
            status   = sim_status(urg, i)
            pred_wait_val = row["pred_wait"] if pd.notna(row["pred_wait"]) else 0
            bar_w    = min(int(pred_wait_val / 120 * 100), 100)

            rows_html.append(
                f'<div style="border-left:3px solid {uc};background:{ubg};'
                f'border-radius:6px;padding:7px 10px;margin-bottom:4px;'
                f'display:flex;align-items:center;gap:8px">'

                f'<span style="background:{uc};color:white;font-size:11px;font-weight:700;'
                f'padding:2px 7px;border-radius:6px;min-width:26px;text-align:center">{esi}</span>'

                f'<div style="flex:2;min-width:0">'
                f'  <div style="color:white;font-size:12px;font-weight:600;'
                f'       white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{name}</div>'
                f'  <div style="color:#94a3b8;font-size:10px">{complaint}</div>'
                f'</div>'

                f'<div style="flex:2">'
                f'  <div style="background:#1e293b;border-radius:4px;height:6px;overflow:hidden">'
                f'    <div style="height:6px;border-radius:4px;width:{bar_w}%;background:{uc}"></div></div>'
                f'  <div style="color:#94a3b8;font-size:10px;margin-top:2px">{pred_wait_val} min pred</div>'
                f'</div>'

                f'<div style="flex:1;text-align:right">'
                f'  <span style="background:{rc}22;color:{rc};font-size:10px;font-weight:600;'
                f'  padding:2px 8px;border-radius:8px">{row["risk_flag"]}</span>'
                f'</div>'

                f'<div style="flex:1;text-align:right">'
                f'  <div style="color:#94a3b8;font-size:10px">{status}</div>'
                f'  <div style="color:#64748b;font-size:10px">{row["region"]}</div>'
                f'</div>'

                f'</div>'
            )
        st.markdown("".join(rows_html), unsafe_allow_html=True)

# ── Bed matrix ────────────────────────────────────────────────────────────────
with bcol:
    st.markdown(
        '<div style="color:white;font-size:15px;font-weight:700;margin-bottom:10px">'
        'Bed Matrix</div>',
        unsafe_allow_html=True,
    )

    beds_A = generate_zone("A", 12, 0.78, tick)
    beds_B = generate_zone("B", 20, 0.65, tick)
    beds_C = generate_zone("C", 16, 0.42, tick)

    def _render_zone(label, beds):
        squares = "".join(
            f'<div style="width:22px;height:22px;border-radius:4px;'
            f'background:{BED_COLOR[s]};border:1px solid #334155;'
            f'display:inline-block;margin:2px" title="{s}"></div>'
            for s in beds
        )
        return (
            f'<div style="margin-bottom:12px">'
            f'  <div style="color:#94a3b8;font-size:11px;margin-bottom:4px">Zone {label}</div>'
            f'  <div style="display:flex;flex-wrap:wrap;gap:0">{squares}</div>'
            f'</div>'
        )

    legend_items = [
        ("rgba(34,197,94,0.15)",  "Available"),
        ("rgba(239,68,68,0.20)",  "Occupied"),
        ("rgba(234,179,8,0.18)",  "Cleaning"),
        ("rgba(168,85,247,0.18)", "Boarding"),
    ]
    legend_html = '<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:8px">' + "".join(
        f'<span style="font-size:10px;color:#94a3b8">'
        f'<span style="display:inline-block;width:12px;height:12px;'
        f'background:{c};border:1px solid #334155;border-radius:2px;'
        f'vertical-align:middle;margin-right:4px"></span>{lbl}</span>'
        for c, lbl in legend_items
    ) + '</div>'

    st.markdown(
        _render_zone("A — Trauma (12)", beds_A) +
        _render_zone("B — Acute (20)", beds_B) +
        _render_zone("C — Fast Track (16)", beds_C) +
        legend_html,
        unsafe_allow_html=True,
    )

st.markdown("<hr style='border-color:#1e293b;margin:10px 0'>", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# BAND 4 — FOUR CHARTS
# ══════════════════════════════════════════════════════════════════════════════
wait_urg_df  = load_wait_by_urgency()
time_day_df  = load_wait_by_time_of_day()
outcomes_df  = load_patient_outcomes()

if wait_urg_df.empty:
    st.warning("No wait-by-urgency data.")
    st.stop()
if time_day_df.empty:
    st.warning("No time-of-day data.")
    st.stop()
if outcomes_df.empty:
    st.warning("No outcomes data.")
    st.stop()

urg_order = ["Critical", "High", "Medium", "Low"]

# Row 1
r1c1, r1c2 = st.columns(2)

with r1c1:
    wu = (
        wait_urg_df.set_index("urgency_level")
        .reindex(urg_order).reset_index()
        .dropna(subset=["avg_wait"])
    )
    fig1 = go.Figure(go.Bar(
        x=wu["urgency_level"],
        y=wu["avg_wait"],
        marker_color=[URGENCY_COLOR.get(u, "#94a3b8") for u in wu["urgency_level"]],
        text=wu["avg_wait"], textposition="outside",
        textfont=dict(color="white", size=10),
    ))
    fig1.update_layout(
        **DARK,
        title=dict(text="Avg Wait by Urgency Level", font=dict(color="white", size=13)),
    )
    fig1.update_yaxes(title_text="Avg Wait (min)", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig1, use_container_width=True)
    st.markdown('<p class="section-label">Wait Time Pressure — Analysis Point 2</p>', unsafe_allow_html=True)

with r1c2:
    tod_order = ["Early Morning", "Late Morning", "Afternoon", "Evening", "Night"]
    tod = time_day_df.copy()
    tod["_s"] = tod["time_of_day"].apply(lambda x: tod_order.index(x) if x in tod_order else 99)
    tod = tod.sort_values("_s")
    fig2 = go.Figure(go.Bar(
        x=tod["time_of_day"],
        y=tod["avg_wait"],
        marker_color=["#ef4444" if t == "Evening" else "#3b82f6" for t in tod["time_of_day"]],
        text=tod["avg_wait"], textposition="outside",
        textfont=dict(color="white", size=10),
    ))
    fig2.update_layout(
        **DARK,
        title=dict(text="Avg Wait by Time of Day", font=dict(color="white", size=13)),
    )
    fig2.update_yaxes(title_text="Avg Wait (min)", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig2, use_container_width=True)
    st.markdown('<p class="section-label">Historical Pattern Context — Analysis Point 3</p>', unsafe_allow_html=True)

# Row 2
r2c1, r2c2 = st.columns(2)

with r2c1:
    fig3 = go.Figure()
    for region in ["Urban", "Rural"]:
        sub = hosp_df[hosp_df["region"] == region]
        fig3.add_trace(go.Bar(
            x=sub["hospital_name"].str[:18],
            y=sub["avg_wait"],
            name=region,
            marker_color=REGION_COLOR.get(region, "#94a3b8"),
            text=sub["avg_wait"], textposition="outside",
            textfont=dict(color="white", size=10),
        ))
    fig3.update_layout(
        **{**DARK,
           "showlegend": True,
           "legend": dict(font=dict(color="white"), bgcolor="#111827", bordercolor="#334155"),
           "barmode": "group",
           "title": dict(text="Hospital & Regional Comparison", font=dict(color="white", size=13)),
        },
    )
    fig3.update_yaxes(title_text="Avg Wait (min)", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig3, use_container_width=True)
    st.markdown('<p class="section-label">Historical Pattern Context — Analysis Point 3</p>', unsafe_allow_html=True)

with r2c2:
    pivot = (
        outcomes_df
        .pivot_table(index="urgency_level", columns="patient_outcome", values="n", fill_value=0)
        .reset_index()
    )
    pivot["_s"] = pivot["urgency_level"].apply(lambda x: urg_order.index(x) if x in urg_order else 99)
    pivot = pivot.sort_values("_s")

    fig4 = go.Figure()
    outcome_cfg = [
        ("Admitted",               "#3b82f6", "Admitted"),
        ("Discharged",             "#22c55e", "Discharged"),
        ("Left Without Being Seen","#ef4444", "LWBS"),
    ]
    for col_name, color, label in outcome_cfg:
        if col_name in pivot.columns:
            fig4.add_trace(go.Bar(
                x=pivot["urgency_level"],
                y=pivot[col_name],
                name=label,
                marker_color=color,
            ))
    fig4.update_layout(
        **{**DARK,
           "showlegend": True,
           "legend": dict(font=dict(color="white"), bgcolor="#111827", bordercolor="#334155"),
           "barmode": "stack",
           "title": dict(text="Patient Outcomes by Urgency", font=dict(color="white", size=13)),
        },
    )
    fig4.update_yaxes(title_text="Patient Count", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig4, use_container_width=True)
    st.markdown('<p class="section-label">Throughput and Leakage — Analysis Point 4</p>', unsafe_allow_html=True)

st.markdown("<hr style='border-color:#1e293b;margin:10px 0'>", unsafe_allow_html=True)

# ══════════════════════════════════════════════════════════════════════════════
# BAND 5 — STAFFING + SEASONAL + EXPANDER
# ══════════════════════════════════════════════════════════════════════════════
nurse_df    = load_nurse_ratio()
seasonal_df = load_seasonal()

if nurse_df.empty:
    st.warning("No nurse ratio data.")
    st.stop()
if seasonal_df.empty:
    st.warning("No seasonal data.")
    st.stop()

s1, s2 = st.columns(2)

with s1:
    ratios = nurse_df["ratio"].tolist()
    waits  = nurse_df["avg_wait"].tolist()
    n      = len(ratios)

    def _grad(i, total):
        t = i / max(total - 1, 1)
        r = int(34  + (239 - 34)  * t)
        g = int(197 + (68  - 197) * t)
        b = int(94  + (68  - 94)  * t)
        return f"rgb({r},{g},{b})"

    fig5 = go.Figure(go.Scatter(
        x=ratios, y=waits,
        mode="lines+markers",
        line=dict(color="#3b82f6", width=2),
        marker=dict(
            color=[_grad(i, n) for i in range(n)],
            size=10,
            line=dict(color="#1e293b", width=1),
        ),
        hovertemplate="Ratio %{x}: %{y} min<extra></extra>",
    ))
    fig5.update_layout(
        **DARK,
        title=dict(text="Nurse Ratio Impact on Wait Time", font=dict(color="white", size=13)),
    )
    fig5.update_xaxes(
        title_text="Nurse-to-Patient Ratio",
        title_font=dict(color="#94a3b8", size=11),
        tickvals=list(range(1, 6)),
    )
    fig5.update_yaxes(title_text="Avg Wait (min)", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig5, use_container_width=True)
    st.markdown('<p class="section-label">Staffing Adequacy — Analysis Point 5</p>', unsafe_allow_html=True)

with s2:
    season_order  = ["Winter", "Spring", "Summer", "Fall"]
    season_colors = {"Winter": "#3b82f6", "Spring": "#22c55e", "Summer": "#f97316", "Fall": "#eab308"}
    seas = seasonal_df.copy()
    seas["_s"] = seas["season"].apply(lambda x: season_order.index(x) if x in season_order else 99)
    seas = seas.sort_values("_s")

    fig6 = go.Figure(go.Bar(
        x=seas["season"],
        y=seas["avg_wait"],
        marker_color=[season_colors.get(s, "#94a3b8") for s in seas["season"]],
        text=seas["avg_wait"], textposition="outside",
        textfont=dict(color="white", size=10),
    ))
    fig6.update_layout(
        **DARK,
        title=dict(text="Seasonal Wait Time Pattern", font=dict(color="white", size=13)),
    )
    fig6.update_yaxes(title_text="Avg Wait (min)", title_font=dict(color="#94a3b8", size=11))
    st.plotly_chart(fig6, use_container_width=True)
    st.markdown('<p class="section-label">Historical Pattern Context — Analysis Point 3</p>', unsafe_allow_html=True)

# ── Model accuracy + pipeline log ─────────────────────────────────────────────
with st.expander("Model Accuracy + Pipeline Log", expanded=False):
    st.markdown("**Model Accuracy by Urgency Level**")
    acc = summary_df[["urgency_level", "n", "avg_pred_wait", "avg_actual", "mae", "avg_bed_time"]].copy()
    acc.columns = ["Urgency", "Patients", "Pred Wait (min)", "Actual Wait (min)", "MAE", "Bed Time (min)"]
    st.dataframe(acc, use_container_width=True, hide_index=True)

    st.markdown("**Pipeline Log — last 5 runs**")
    pipe_df = load_pipeline_log()
    if pipe_df.empty:
        st.warning("No pipeline log entries found.")
    else:
        st.dataframe(pipe_df, use_container_width=True, hide_index=True)
