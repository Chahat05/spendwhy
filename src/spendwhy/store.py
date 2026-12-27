"""Workspace + DuckDB: load a FOCUS file, keep tag overrides and the action log next to it.

Layout of a workspace (default ./.spendwhy, or $SPENDWHY_HOME):
  spendwhy.duckdb   focus_raw (the billing file as loaded), tag_overrides, actions, view `costs`
  receipts/         one JSON + Markdown receipt per applied or undone action
  tickets/          tickets written by approved `ticket` actions
  last_run.json     the queries behind the last `why` answer, so `spendwhy rerun q3` works
"""
from __future__ import annotations

import os
from importlib import resources
from pathlib import Path

import duckdb

SAMPLE_NAME = "focus_sample_10000.csv.gz"
SAMPLE_SOURCE = ("https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data "
                 "(FOCUS-1.0/focus_sample_10000.csv, CC BY 4.0)")

# FOCUS 1.0 columns spendwhy needs. Everything else in the file is kept in focus_raw.
REQUIRED = ["ChargePeriodStart", "EffectiveCost", "BilledCost", "ServiceCategory", "ServiceName",
            "SubAccountName", "SkuId", "ResourceId", "Tags", "ChargeCategory", "ProviderName", "RegionId",
            "ChargeDescription", "PricingQuantity", "PricingUnit"]

COSTS_VIEW = """
CREATE OR REPLACE VIEW costs AS
WITH ovr AS (
  SELECT resource_id, json_group_object(tag_key, tag_value) AS tags
  FROM tag_overrides GROUP BY resource_id
)
SELECT
  r.ChargePeriodStart                              AS charge_start,
  CAST(date_trunc('week', r.ChargePeriodStart) AS DATE) AS week,
  r.ProviderName                                   AS provider,
  r.ServiceCategory                                AS service_category,
  r.ServiceName                                    AS service,
  r.SubAccountName                                 AS sub_account,
  r.RegionId                                       AS region,
  r.SkuId                                          AS sku,
  r.ChargeDescription                              AS charge_description,
  TRY_CAST(r.PricingQuantity AS DOUBLE)            AS pricing_quantity,
  r.PricingUnit                                    AS pricing_unit,
  -- FOCUS allows exactly Usage, Purchase, Tax, Credit, Adjustment; some exports vary the case
  CASE lower(trim(r.ChargeCategory)) WHEN 'usage' THEN 'Usage' WHEN 'credit' THEN 'Credit'
       WHEN 'purchase' THEN 'Purchase' WHEN 'tax' THEN 'Tax' WHEN 'adjustment' THEN 'Adjustment'
       ELSE r.ChargeCategory END                   AS charge_category,
  {currency}                                       AS currency,
  r.ResourceId                                     AS resource_id,
  r.EffectiveCost                                  AS effective_cost,
  r.BilledCost                                     AS billed_cost,
  CASE WHEN o.tags IS NULL THEN r.Tags
       ELSE json_merge_patch(coalesce(r.Tags, '{}'), o.tags)::VARCHAR END AS tags
FROM focus_raw r
LEFT JOIN ovr o ON o.resource_id = r.ResourceId
"""


FOCUS_CHARGE_CATEGORIES = ("Usage", "Purchase", "Tax", "Credit", "Adjustment")
FOCUS_SERVICE_CATEGORIES = ("AI and Machine Learning", "Analytics", "Business Applications", "Compute", "Databases",
                            "Developer Tools", "Multicloud", "Identity", "Integration", "Internet of Things",
                            "Management and Governance", "Media", "Migration", "Mobile", "Networking", "Security",
                            "Storage", "Web", "Other")


def costs_view(cols: set[str]) -> str:
    """BillingCurrency is mandatory in FOCUS but optional here, so hand-made files still load."""
    cur = "nullif(trim(r.BillingCurrency), '')" if "BillingCurrency" in cols else "CAST(NULL AS VARCHAR)"
    return COSTS_VIEW.replace("{currency}", cur)


def focus_checks(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Plain conformance checks against the FOCUS 1.x allowed values that the answer depends on.
    They never change the data; they say what spendwhy did about each finding."""
    notes = []
    cc = ", ".join(f"'{c}'" for c in FOCUS_CHARGE_CATEGORIES)
    for v, n in con.execute(f"SELECT ChargeCategory, count(*) FROM focus_raw WHERE ChargeCategory NOT IN ({cc}) "
                            "GROUP BY 1 ORDER BY 2 DESC").fetchall():
        fixed = v is not None and v.strip().lower() in {c.lower() for c in FOCUS_CHARGE_CATEGORIES}
        notes.append(f"ChargeCategory '{v}' on {n:,} rows is not a FOCUS value; "
                     + ("read as " + next(c for c in FOCUS_CHARGE_CATEGORIES if c.lower() == v.strip().lower())
                        if fixed else "kept as is, so it counts as other charges"))
    sc = ", ".join("'" + c.replace("'", "''") + "'" for c in FOCUS_SERVICE_CATEGORIES)
    bad = con.execute(f"SELECT coalesce(nullif(ServiceCategory, ''), '(empty)'), count(*) FROM focus_raw "
                      f"WHERE ServiceCategory IS NULL OR ServiceCategory NOT IN ({sc}) GROUP BY 1 ORDER BY 2 DESC").fetchall()
    if bad:
        notes.append("ServiceCategory not in the FOCUS list on " + f"{sum(n for _, n in bad):,} rows ("
                     + ", ".join(f"'{v}' {n:,}" for v, n in bad[:4]) + "); kept as written")
    cur = con.execute("SELECT currency, count(*) FROM costs GROUP BY 1 ORDER BY 2 DESC").fetchall()
    named = [c for c, _ in cur if c is not None]
    blank = sum(n for c, n in cur if c is None)
    if len(named) > 1:
        notes.append(f"{len(named)} billing currencies ({', '.join(named)}); `why` asks for --currency rather than "
                     "adding them together")
    if blank and named:
        notes.append(f"BillingCurrency is empty on {blank:,} rows; they stay in, untouched")
    return notes


def home(path: str | os.PathLike | None = None) -> Path:
    p = Path(path or os.environ.get("SPENDWHY_HOME") or ".spendwhy")
    p.mkdir(parents=True, exist_ok=True)
    (p / "receipts").mkdir(exist_ok=True)
    (p / "tickets").mkdir(exist_ok=True)
    return p


def db_path(h: Path) -> Path:
    return h / "spendwhy.duckdb"


def sample_path() -> Path:
    return Path(str(resources.files("spendwhy") / "data" / SAMPLE_NAME))


def connect(h: Path, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    if not db_path(h).exists():
        raise FileNotFoundError(f"No data loaded in {h}. Run `spendwhy load --sample` or `spendwhy load FILE.csv`.")
    return duckdb.connect(str(db_path(h)), read_only=read_only)


def load(h: Path, csv_path: str | os.PathLike | None = None) -> dict:
    """(Re)load a FOCUS CSV/CSV.GZ/Parquet file. Keeps nothing from a previous load."""
    src = Path(csv_path) if csv_path else sample_path()
    if not src.exists():
        raise FileNotFoundError(src)
    p = db_path(h)
    if p.exists():
        p.unlink()
    con = duckdb.connect(str(p))
    try:
        if src.suffix == ".parquet":
            con.execute("CREATE TABLE focus_raw AS SELECT * FROM read_parquet(?)", [str(src)])
        else:
            # The FOCUS sample writes missing values as the literal string NULL.
            con.execute("CREATE TABLE focus_raw AS SELECT * FROM read_csv(?, header=true, nullstr='NULL', "
                        "sample_size=-1)", [str(src)])
        cols = {r[0] for r in con.execute("DESCRIBE focus_raw").fetchall()}
        missing = [c for c in REQUIRED if c not in cols]
        if missing:
            raise ValueError(f"Not a FOCUS 1.x file, missing columns: {', '.join(missing)}")
        con.execute("UPDATE focus_raw SET Tags = NULL WHERE Tags IS NOT NULL AND trim(Tags) IN ('', '{}')")
        con.execute("CREATE TABLE tag_overrides (resource_id VARCHAR, tag_key VARCHAR, tag_value VARCHAR, "
                    "action_id VARCHAR, PRIMARY KEY (resource_id, tag_key))")
        con.execute("CREATE TABLE actions (id VARCHAR PRIMARY KEY, kind VARCHAR, title VARCHAR, payload JSON, "
                    "payload_sha256 VARCHAR, status VARCHAR, proposed_at TIMESTAMP, approved_by VARCHAR, "
                    "approved_at TIMESTAMP, approved_sha256 VARCHAR, applied_at TIMESTAMP, receipt_id VARCHAR, "
                    "undone_at TIMESTAMP)")
        con.execute(costs_view(cols))
        checks = focus_checks(con)
        n, lo, hi = con.execute("SELECT count(*), min(charge_start), max(charge_start) FROM costs").fetchone()
    finally:
        con.close()
    return {"rows": n, "from": str(lo), "to": str(hi), "source": str(src) if csv_path else SAMPLE_SOURCE,
            "db": str(p), "focus_checks": checks}


# The 100k-row FOCUS 1.0 sample (real, anonymized billing from AWS, Azure, GCP, OCI), pinned by hash.
SAMPLE_100K_URL = ("https://raw.githubusercontent.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data/"
                   "main/FOCUS-1.0/focus_sample_100000.csv.gz")
SAMPLE_100K_SHA256 = "76e9158659d40cdef0fecfe6fbc8b874a438ef9fb440205b9190ed1600bf6f8a"


def fetch_sample_100k(cache: str | os.PathLike | None = None) -> Path:
    """Download the 100k-row sample once into ~/.cache/spendwhy and check its sha256."""
    import hashlib
    import urllib.request

    d = Path(cache or os.environ.get("SPENDWHY_CACHE") or Path.home() / ".cache" / "spendwhy")
    d.mkdir(parents=True, exist_ok=True)
    out = d / "focus_sample_100000.csv.gz"
    if not out.exists():
        tmp = out.with_suffix(".part")
        with urllib.request.urlopen(SAMPLE_100K_URL, timeout=60) as r, open(tmp, "wb") as f:
            f.write(r.read())
        tmp.replace(out)
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    if digest != SAMPLE_100K_SHA256:
        out.unlink()
        raise ValueError(f"sha256 mismatch for the 100k sample ({digest}); the upstream file changed.")
    return out
