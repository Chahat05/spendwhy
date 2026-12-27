import csv
import json

import pytest

from spendwhy import store

COLS = ["ChargePeriodStart", "ChargePeriodEnd", "EffectiveCost", "BilledCost", "ServiceCategory", "ServiceName",
        "SubAccountName", "SkuId", "ResourceId", "Tags", "ChargeCategory", "ProviderName", "RegionId",
        "ChargeDescription", "PricingQuantity", "PricingUnit"]


def row(day, cost, sku="SKU-A", res="arn:aws:ec2:us-east-1:1:instance/i-a", acct="acct-1", tags=None,
        cat="Usage", qty=None, svc="Amazon Elastic Compute Cloud", scat="Compute", desc=None, eff=None):
    return {"ChargePeriodStart": f"{day} 00:00:00", "ChargePeriodEnd": f"{day} 01:00:00",
            "EffectiveCost": cost if eff is None else eff, "BilledCost": cost, "ServiceCategory": scat,
            "ServiceName": svc, "SubAccountName": acct, "SkuId": sku, "ResourceId": res if cat == "Usage" else "NULL",
            "Tags": json.dumps(tags) if tags else "NULL", "ChargeCategory": cat, "ProviderName": "AWS",
            "RegionId": "us-east-1", "ChargeDescription": desc or f"{sku} hour",
            "PricingQuantity": qty if qty is not None else ("NULL" if cat != "Usage" else 1), "PricingUnit": "Hours"}


def synthetic_rows():
    """Known answer. Week A = 2024-09-16 (Mon) .. 22, week B = 2024-09-23 .. 29, then 1 partial day.

    Compute, week A: SKU-A 10 h @ $2 = 20, SKU-B 5 h @ $1 = 5, SKU-OLD 3 h @ $1 = 3, credit -4 on SKU-A.
    Compute, week B: SKU-A 25 h @ $2 = 50 (volume +30), SKU-B 5 h @ $1.20 = 6 (rate +1),
                     SKU-NEW 2 h @ $4 = 8 (new +8), no SKU-OLD (stopped -3), no credit (credit +4).
    Net A = 24, net B = 64, change = +40 = usage +36 + credit +4.
    Storage rows exist and must be ignored.
    """
    app = {"application": "checkout", "business_unit": "payments"}
    R = []
    for i in range(10):
        R.append(row("2024-09-17", 2.0, "SKU-A", res=f"arn:aws:ec2:us-east-1:1:instance/i-a{i}", tags=app, qty=1))
    for i in range(5):
        R.append(row("2024-09-18", 1.0, "SKU-B", res=f"arn:aws:ec2:us-east-1:1:instance/i-b{i}", acct="acct-2",
                     tags={"application": "search", "business_unit": "core"}, qty=1))
    for i in range(3):
        R.append(row("2024-09-19", 1.0, "SKU-OLD", res=f"arn:aws:ec2:us-east-1:1:instance/i-o{i}", acct="acct-2",
                     tags={"application": "search", "business_unit": "core"}, qty=1))
    R.append(row("2024-09-20", -4.0, "SKU-A", cat="Credit"))
    for i in range(25):
        # 4 of these lines are untagged in an account where everything else is 'checkout' -> majority fix
        t = None if i < 4 else app
        R.append(row("2024-09-24", 2.0, "SKU-A", res=f"arn:aws:ec2:us-east-1:1:instance/i-a{i}", tags=t, qty=1))
    for i in range(5):
        # spelled 'env'/'App' on one line -> alias fix
        t = {"App": "search", "business_unit": "core"} if i == 0 else {"application": "search", "business_unit": "core"}
        R.append(row("2024-09-25", 1.2, "SKU-B", res=f"arn:aws:ec2:us-east-1:1:instance/i-b{i}", acct="acct-2", tags=t, qty=1))
    for i in range(2):
        R.append(row("2024-09-26", 4.0, "SKU-NEW", res=f"arn:aws:ec2:us-east-1:1:instance/i-n{i}", acct="acct-3",
                     tags={"application": "ml", "business_unit": "ai"}, qty=1))
    R.append(row("2024-09-16", 0.0, "SKU-S3", scat="Storage", svc="Amazon S3", tags=app))  # file starts Monday
    R.append(row("2024-09-25", 100.0, "SKU-S3", scat="Storage", svc="Amazon S3", tags=app))
    R.append(row("2024-09-30", 9.0, "SKU-A", tags=app, qty=1))  # partial week
    return R


def write_csv(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


@pytest.fixture
def synth_home(tmp_path):
    p = write_csv(tmp_path / "focus.csv", synthetic_rows())
    h = store.home(tmp_path / "ws")
    store.load(h, p)
    return h


@pytest.fixture(scope="session")
def sample_home(tmp_path_factory):
    h = store.home(tmp_path_factory.mktemp("sample") / "ws")
    store.load(h)
    return h
