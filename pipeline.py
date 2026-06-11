"""
ClearPath ER Analytics — Data Pipeline
Reads ER Wait Time Dataset.csv → trains ML models → writes er_wait_times.db
Tables: er_visits, predictions, pipeline_log
"""

import os
import time
import sqlite3
import warnings
import numpy as np
import pandas as pd
from datetime import datetime
from sklearn.ensemble import RandomForestRegressor
from sklearn.preprocessing import LabelEncoder
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_absolute_error, mean_squared_error

warnings.filterwarnings("ignore")

# ── Paths ─────────────────────────────────────────────────────────────────────
BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
CSV_PATH  = os.path.join(BASE_DIR, "ER Wait Time Dataset.csv")
DB_PATH   = os.path.join(BASE_DIR, "er_wait_times.db")

# ── Column rename map: CSV → snake_case ───────────────────────────────────────
RENAME = {
    "Visit ID":                         "visit_id",
    "Patient ID":                       "patient_id",
    "Hospital ID":                      "hospital_id",
    "Hospital Name":                    "hospital_name",
    "Region":                           "region",
    "Visit Date":                       "visit_date",
    "Day of Week":                      "day_of_week",
    "Season":                           "season",
    "Time of Day":                      "time_of_day",
    "Urgency Level":                    "urgency_level",
    "Nurse-to-Patient Ratio":           "nurse_to_patient_ratio",
    "Specialist Availability":          "specialist_availability",
    "Facility Size (Beds)":             "facility_size_beds",
    "Time to Registration (min)":       "time_to_registration",
    "Time to Triage (min)":             "time_to_triage",
    "Time to Medical Professional (min)": "time_to_medical_professional",
    "Total Wait Time (min)":            "total_wait_time",
    "Patient Outcome":                  "patient_outcome",
    "Patient Satisfaction":             "patient_satisfaction",
}

# ── Risk flag assignment ───────────────────────────────────────────────────────
def assign_risk_flag(urgency: str, pred_wait: float) -> str:
    if urgency == "Critical" or pred_wait > 90:
        return "CRITICAL"
    elif urgency == "High" or pred_wait > 60:
        return "HIGH"
    elif urgency == "Low" and pred_wait < 35:
        return "LOW"
    else:
        return "NORMAL"

# ── DDL ───────────────────────────────────────────────────────────────────────
DDL_ER_VISITS = """
CREATE TABLE IF NOT EXISTS er_visits (
    visit_id                     TEXT PRIMARY KEY,
    patient_id                   TEXT,
    hospital_id                  TEXT,
    hospital_name                TEXT,
    region                       TEXT,
    visit_date                   TEXT,
    day_of_week                  TEXT,
    season                       TEXT,
    time_of_day                  TEXT,
    urgency_level                TEXT,
    nurse_to_patient_ratio       REAL,
    specialist_availability      INTEGER,
    facility_size_beds           INTEGER,
    time_to_registration         REAL,
    time_to_triage               REAL,
    time_to_medical_professional REAL,
    total_wait_time              REAL,
    patient_outcome              TEXT,
    patient_satisfaction         INTEGER
)
"""

DDL_PREDICTIONS = """
CREATE TABLE IF NOT EXISTS predictions (
    visit_id               TEXT PRIMARY KEY,
    predicted_wait_min     REAL,
    predicted_bed_time_min REAL,
    urgency_level          TEXT,
    risk_flag              TEXT
)
"""

DDL_PIPELINE_LOG = """
CREATE TABLE IF NOT EXISTS pipeline_log (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp        DATETIME,
    rows_ingested    INTEGER,
    rows_processed   INTEGER,
    rows_predicted   INTEGER,
    model_mae        REAL,
    model_rmse       REAL,
    run_duration_sec REAL,
    status           TEXT
)
"""

# ── Main pipeline ─────────────────────────────────────────────────────────────
def run():
    t0 = time.time()
    print(f"\n{'='*60}")
    print(f"  ClearPath ER Pipeline  —  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"{'='*60}")

    # ── 1. Ingest CSV ──────────────────────────────────────────────────────────
    print("\n[1/5] Reading CSV ...")
    if not os.path.exists(CSV_PATH):
        raise FileNotFoundError(f"CSV not found: {CSV_PATH}")

    raw = pd.read_csv(CSV_PATH)
    print(f"      {len(raw):,} rows loaded, {raw.shape[1]} columns")

    raw.rename(columns=RENAME, inplace=True)

    # Drop rows with no visit_id or no target
    raw.dropna(subset=["visit_id", "total_wait_time"], inplace=True)
    raw.drop_duplicates(subset="visit_id", inplace=True)

    rows_ingested = len(raw)
    print(f"      {rows_ingested:,} rows after dedup / null-drop")

    # ── 2. Feature engineering ─────────────────────────────────────────────────
    print("\n[2/5] Feature engineering ...")

    CAT_COLS = ["urgency_level", "time_of_day", "day_of_week",
                "season", "region", "patient_outcome"]

    encoders = {}
    df = raw.copy()

    for col in CAT_COLS:
        le = LabelEncoder()
        df[f"{col}_enc"] = le.fit_transform(df[col].astype(str))
        encoders[col] = le

    FEATURES = [
        "urgency_level_enc",
        "nurse_to_patient_ratio",
        "specialist_availability",
        "facility_size_beds",
        "time_of_day_enc",
        "day_of_week_enc",
        "season_enc",
        "region_enc",
        "time_to_registration",
        "time_to_triage",
    ]

    X = df[FEATURES].fillna(0)
    y_wait = df["total_wait_time"].fillna(df["total_wait_time"].median())
    y_bed  = df["time_to_medical_professional"].fillna(
                 df["time_to_medical_professional"].median())

    rows_processed = len(X)
    print(f"      {rows_processed:,} rows ready for training")

    # ── 3. Train models ────────────────────────────────────────────────────────
    print("\n[3/5] Training ML models ...")

    X_train, X_test, yw_train, yw_test, yb_train, yb_test = train_test_split(
        X, y_wait, y_bed, test_size=0.2, random_state=42
    )

    # Model 1 — predict total_wait_time → predicted_wait_min
    rf_wait = RandomForestRegressor(
        n_estimators=150, max_depth=12,
        min_samples_leaf=3, random_state=42, n_jobs=-1
    )
    rf_wait.fit(X_train, yw_train)
    preds_test = rf_wait.predict(X_test)

    mae  = mean_absolute_error(yw_test, preds_test)
    rmse = mean_squared_error(yw_test, preds_test) ** 0.5
    print(f"      Wait-time model  →  MAE: {mae:.2f} min  |  RMSE: {rmse:.2f} min")

    # Model 2 — predict time_to_medical_professional → predicted_bed_time_min
    rf_bed = RandomForestRegressor(
        n_estimators=100, max_depth=10,
        min_samples_leaf=3, random_state=7, n_jobs=-1
    )
    rf_bed.fit(X_train, yb_train)
    print(f"      Bed-time model   →  trained on {len(X_train):,} samples")

    # ── 4. Generate predictions for ALL rows ───────────────────────────────────
    print("\n[4/5] Generating predictions ...")

    pred_wait_all = rf_wait.predict(X).clip(min=0)
    pred_bed_all  = rf_bed.predict(X).clip(min=0)

    predictions_df = pd.DataFrame({
        "visit_id":               df["visit_id"].values,
        "predicted_wait_min":     np.round(pred_wait_all, 1),
        "predicted_bed_time_min": np.round(pred_bed_all,  1),
        "urgency_level":          df["urgency_level"].values,
    })
    predictions_df["risk_flag"] = predictions_df.apply(
        lambda r: assign_risk_flag(r["urgency_level"], r["predicted_wait_min"]),
        axis=1,
    )

    rows_predicted = len(predictions_df)
    flag_counts = predictions_df["risk_flag"].value_counts().to_dict()
    print(f"      {rows_predicted:,} predictions generated")
    print(f"      Risk flags: {flag_counts}")

    # ── 5. Write to SQLite ────────────────────────────────────────────────────
    print("\n[5/5] Writing database ...")

    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print(f"      Removed old DB")

    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()

    cur.execute(DDL_ER_VISITS)
    cur.execute(DDL_PREDICTIONS)
    cur.execute(DDL_PIPELINE_LOG)
    conn.commit()

    # er_visits
    er_cols = [
        "visit_id", "patient_id", "hospital_id", "hospital_name", "region",
        "visit_date", "day_of_week", "season", "time_of_day", "urgency_level",
        "nurse_to_patient_ratio", "specialist_availability", "facility_size_beds",
        "time_to_registration", "time_to_triage", "time_to_medical_professional",
        "total_wait_time", "patient_outcome", "patient_satisfaction",
    ]
    raw[er_cols].to_sql("er_visits", conn, if_exists="replace",
                        index=False, chunksize=500)
    print(f"      er_visits      → {rows_ingested:,} rows")

    # predictions
    predictions_df.to_sql("predictions", conn, if_exists="replace",
                          index=False, chunksize=500)
    print(f"      predictions    → {rows_predicted:,} rows")

    # pipeline_log
    elapsed = round(time.time() - t0, 2)
    cur.execute(
        """INSERT INTO pipeline_log
           (timestamp, rows_ingested, rows_processed, rows_predicted,
            model_mae, model_rmse, run_duration_sec, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         rows_ingested, rows_processed, rows_predicted,
         round(mae, 4), round(rmse, 4), elapsed, "SUCCESS"),
    )
    conn.commit()
    conn.close()
    print(f"      pipeline_log   → 1 entry written")

    print(f"\n{'='*60}")
    print(f"  DONE  ·  {elapsed}s  ·  DB: {DB_PATH}")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    run()
