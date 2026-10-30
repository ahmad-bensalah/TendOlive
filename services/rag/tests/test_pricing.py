"""OliveSoft pricing file: validation, save, the web app's routes, and the cloud price fetchers.

The fetchers run on recorded answers of the Azure Retail Prices API and the Cloud Billing Catalog API
(no network): they must pick the right rows and compute the bundled sizes the same way as the file.
"""
import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag import pricing

# The knowledge base as shipped (conftest points RAG_DATA_DIR at a private copy without the pricing folder)
SHIPPED = Path(__file__).resolve().parents[1].parent / "data" / "pricing" / "pricing.json"


@pytest.fixture
def shipped():
    return json.loads(SHIPPED.read_text(encoding="utf-8"))


@pytest.fixture
def tmp_file(tmp_path, monkeypatch, shipped):
    f = tmp_path / "pricing.json"
    f.write_text(json.dumps(shipped), encoding="utf-8")
    monkeypatch.setattr(pricing, "PRICING_FILE", f)
    return f


def test_shipped_file_is_valid(shipped):
    assert pricing.validate(shipped) == []


def test_validation_names_every_problem(shipped):
    p = copy.deepcopy(shipped)
    p["day_rates"]["pm"]["senior"] = 0
    p["staffing"]["qa"] = "expert"
    p["margin_percent"] = 15
    p["default_cloud"] = "aws"
    p["cloud"]["gcp"]["items"]["vm_small"]["price"] = "cheap"
    errors = pricing.validate(p)
    for needle in ("day_rates.pm.senior", "staffing.qa", "margin_percent", "default_cloud", "cloud.gcp.items.vm_small.price"):
        assert any(needle in e for e in errors), needle


def test_routes_read_save_and_refuse_invalid(tmp_file, shipped):
    app = FastAPI()
    app.include_router(pricing.router)
    client = TestClient(app)
    assert client.get("/api/pricing").json()["day_rates"] == shipped["day_rates"]
    changed = copy.deepcopy(shipped)
    changed["day_rates"]["backend"]["senior"] = 400
    changed["default_cloud"] = "gcp"
    saved = client.put("/api/pricing", json=changed)
    assert saved.status_code == 200
    on_disk = json.loads(tmp_file.read_text(encoding="utf-8"))
    assert on_disk["day_rates"]["backend"]["senior"] == 400 and on_disk["default_cloud"] == "gcp"
    changed["workdays_per_week"] = 9
    refused = client.put("/api/pricing", json=changed)
    assert refused.status_code == 422 and "workdays_per_week" in refused.json()["detail"]
    assert json.loads(tmp_file.read_text(encoding="utf-8"))["workdays_per_week"] == 5, "an invalid save changes nothing"


def _azure_row(product, sku, price, meter="", arm_sku="", primary=True, tier=0):
    return {"productName": product, "skuName": sku, "retailPrice": price, "meterName": meter, "armSkuName": arm_sku,
            "isPrimaryMeterRegion": primary, "tierMinimumUnits": tier}


AZURE = {
    "Standard_B2s": [_azure_row("Virtual Machines BS Series Windows", "B2s", 0.0486),
                     _azure_row("Virtual Machines BS Series", "B2s", 0.0415)],
    "Standard_D4s_v5": [_azure_row("Virtual Machines Dsv5 Series", "Standard_D4s_v5 Spot", 0.0364),
                        _azure_row("Virtual Machines Dsv5 Series", "Standard_D4s_v5", 0.1971)],
    "Standard_D8s_v5": [_azure_row("Virtual Machines Dsv5 Series", "Standard_D8s_v5 Low Priority", 0.0788),
                        _azure_row("Virtual Machines Dsv5 Series", "Standard_D8s_v5", 0.3942)],
    "PostgreSQL": [_azure_row("Azure Database for PostgreSQL Flexible Server General Purpose Ddsv5 Series Compute", "4 vCore", 0.3625),
                   _azure_row("Azure Database for PostgreSQL Flexible Server General Purpose Ddsv5 Series Compute", "vCore", 0.0906, primary=False)],
    "Storage": [_azure_row("Blob Storage", "Hot LRS", 0.0162, tier=51200), _azure_row("Blob Storage", "Hot LRS", 0.0169)],
}


def fake_azure(url):
    for key, rows in AZURE.items():
        if key.replace("_", "") in url.replace("_", "") or (key == "Storage" and "Storage'" in url):
            return {"Items": rows}
    return {"Items": []}


def test_azure_prices_pick_linux_pay_as_you_go_rows():
    found = pricing.azure_prices(fake_azure)
    assert found == {"vm_small": 0.0415, "vm_medium": 0.1971, "vm_large": 0.3942,
                     "db_small": 0.1812, "db_medium": 0.3625, "storage_gb": 0.0169}


def _gcp_sku(description, price, unit="h", region="europe-west9", usage="OnDemand"):
    units, nanos = int(price), round((price - int(price)) * 1e9)
    return {"description": description, "serviceRegions": [region], "category": {"usageType": usage},
            "pricingInfo": [{"pricingExpression": {"usageUnit": unit, "tieredRates": [{"unitPrice": {"units": str(units), "nanos": nanos}}]}}]}


GCP = {
    "6F81-5844-456A": [
        _gcp_sku("E2 Instance Core running in Paris", 0.025), _gcp_sku("E2 Instance Ram running in Paris", 0.0035),
        _gcp_sku("N2 Instance Core running in Paris", 0.0378), _gcp_sku("N2 Instance Ram running in Paris", 0.0051),
        _gcp_sku("N2 Instance Core running in Paris", 0.01, usage="Preemptible"),
        _gcp_sku("N2 Instance Core running in Americas", 0.03, region="us-central1"),
    ],
    "9662-B51E-5089": [_gcp_sku("Cloud SQL for PostgreSQL: Zonal - vCPU in Paris", 0.048),
                       _gcp_sku("Cloud SQL for PostgreSQL: Zonal - RAM in Paris", 0.008)],
    "95FF-2EF5-5EA1": [_gcp_sku("Standard Storage Paris", 0.02, unit="GiBy.mo")],
}


def fake_gcp(url):
    assert "key=test-key" in url and "currencyCode=USD" in url
    return {"skus": next(rows for service, rows in GCP.items() if f"/services/{service}/" in url)}


def test_gcp_prices_bundle_cores_and_ram_of_paris_on_demand_skus():
    found = pricing.gcp_prices("test-key", fake_gcp)
    assert found["vm_small"] == round(2 * 0.025 + 8 * 0.0035, 4)
    assert found["vm_medium"] == round(4 * 0.0378 + 16 * 0.0051, 4)
    assert found["vm_large"] == round(8 * 0.0378 + 32 * 0.0051, 4)
    assert found["db_small"] == round(2 * 0.048 + 8 * 0.008, 4) == 0.16
    assert found["db_medium"] == 0.32
    assert found["storage_gb"] == 0.02


def test_refresh_updates_found_prices_and_keeps_the_others(shipped):
    p = copy.deepcopy(shipped)
    gcp_before = copy.deepcopy(p["cloud"]["gcp"])

    def azure_only(url):
        if "prices.azure.com" in url:
            return fake_azure(url)
        raise AssertionError("GCP must not be called without a key")

    report = pricing.refresh(p, "", azure_only)
    assert sorted(report["azure"]["updated"]) == sorted(pricing.CLOUD_ITEMS) and report["azure"]["error"] is None
    assert "GCP_BILLING_API_KEY" in report["gcp"]["error"]
    assert p["cloud"]["gcp"] == gcp_before, "no key: GCP prices unchanged"

    def down(url):
        raise OSError("network unreachable")

    p2 = copy.deepcopy(shipped)
    report = pricing.refresh(p2, "test-key", down)
    assert "network unreachable" in report["azure"]["error"] and p2["cloud"] == shipped["cloud"]
