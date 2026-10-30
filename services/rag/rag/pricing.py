"""OliveSoft pricing file (knowledge-base/pricing/pricing.json): read, validate, save, refresh cloud prices.

The proposal studio's budget agent prices the deck from this file (day rates by role and seniority,
cloud and LLM list prices). The web app's Pricing page edits it through the routes below.

Refresh fetches public list prices, never a guess:
- Azure: the Retail Prices API (prices.azure.com, no key), France Central, pay-as-you-go, Linux.
- Google Cloud: the Cloud Billing Catalog API, Paris (europe-west9); needs GCP_BILLING_API_KEY
  (an API key with the Cloud Billing API enabled, free). Without it the GCP prices are left as they are.
A price that cannot be found keeps its current value and is reported.
"""
import json
import os
import re
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException

from . import config

PRICING_FILE = Path(os.getenv("RAG_PRICING_FILE", config.DATA_DIR / "pricing" / "pricing.json"))
ROLES = ["backend", "frontend", "devops", "pm", "designer", "qa"]
SENIORITIES = ["junior", "mid", "senior"]
CLOUD_ITEMS = ["vm_small", "vm_medium", "vm_large", "db_small", "db_medium", "storage_gb"]

router = APIRouter()


def load() -> dict:
    return json.loads(PRICING_FILE.read_text(encoding="utf-8"))


def _number(v, minimum=0.0):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= minimum


def validate(p: dict) -> list:
    """Every problem of the file, as readable lines (empty list: valid)."""
    errors = []
    if not isinstance(p, dict):
        return ["The pricing must be a JSON object"]
    rates = p.get("day_rates") or {}
    for role in ROLES:
        for s in SENIORITIES:
            if not _number((rates.get(role) or {}).get(s), 1):
                errors.append(f"day_rates.{role}.{s}: a day rate above 0 is required")
    for role, s in (p.get("staffing") or {}).items():
        if role not in ROLES or s not in SENIORITIES:
            errors.append(f"staffing.{role}: must be one of {', '.join(SENIORITIES)}")
    for k in ("support_percent_of_build", "contingency_percent", "margin_percent"):
        if not (_number(p.get(k)) and p[k] <= 1):
            errors.append(f"{k}: a fraction between 0 and 1 (0.15 = 15 %)")
    if not (isinstance(p.get("workdays_per_week"), int) and 1 <= p["workdays_per_week"] <= 7):
        errors.append("workdays_per_week: a whole number from 1 to 7")
    if not _number((p.get("usd_per_eur") or {}).get("value"), 0.01):
        errors.append("usd_per_eur.value: the USD for 1 EUR rate is required")
    cloud = p.get("cloud") or {}
    if p.get("default_cloud") not in cloud:
        errors.append(f"default_cloud: must be one of {', '.join(cloud) or 'the cloud providers'}")
    for name, c in cloud.items():
        if c.get("currency") not in ("EUR", "USD"):
            errors.append(f"cloud.{name}.currency: EUR or USD")
        for item, it in (c.get("items") or {}).items():
            if item not in CLOUD_ITEMS:
                errors.append(f"cloud.{name}.items.{item}: unknown item")
            elif not _number(it.get("price")):
                errors.append(f"cloud.{name}.items.{item}.price: a price >= 0 is required")
    for m, it in ((p.get("llm") or {}).get("models") or {}).items():
        if not (_number(it.get("input_per_1m")) and _number(it.get("output_per_1m"))):
            errors.append(f"llm.models.{m}: input_per_1m and output_per_1m are required")
    return errors


def save(p: dict) -> dict:
    errors = validate(p)
    if errors:
        raise ValueError("; ".join(errors))
    p["last_updated"] = date.today().isoformat()
    tmp = PRICING_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(PRICING_FILE)
    return p


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


# ---- Azure Retail Prices API

AZURE_URL = "https://prices.azure.com/api/retail/prices"
AZURE_REGION = "francecentral"
AZURE_VMS = {"vm_small": "Standard_B2s", "vm_medium": "Standard_D4s_v5", "vm_large": "Standard_D8s_v5"}
AZURE_DB_VCORES = {"db_small": 2, "db_medium": 4}


def _azure(flt: str, fetch) -> list:
    rows, url = [], AZURE_URL + "?" + urllib.parse.urlencode({"currencyCode": "EUR", "$filter": flt})
    while url and len(rows) < 500:
        page = fetch(url)
        rows += page.get("Items", [])
        url = page.get("NextPageLink")
    return rows


def azure_prices(fetch=_get_json) -> dict:
    """{item: EUR price} for the Azure items; items not found are absent."""
    base = f"armRegionName eq '{AZURE_REGION}' and priceType eq 'Consumption'"
    out = {}
    for item, sku in AZURE_VMS.items():
        rows = [r for r in _azure(f"serviceName eq 'Virtual Machines' and {base} and armSkuName eq '{sku}'", fetch)
                if "Windows" not in r["productName"] and not re.search(r"Spot|Low Priority", r["skuName"])]
        if rows:
            out[item] = rows[0]["retailPrice"]
    # PostgreSQL Flexible Server, General Purpose Ddsv5: one row per size ("4 vCore"); the price per vCore is the same
    per_vcore = []
    for r in _azure(f"serviceName eq 'Azure Database for PostgreSQL' and {base} and "
                    "contains(productName,'Flexible Server General Purpose Ddsv5 Series Compute')", fetch):
        m = re.fullmatch(r"(\d+) vCore", r["skuName"])
        if m and r.get("isPrimaryMeterRegion", True):
            per_vcore.append(r["retailPrice"] / int(m.group(1)))
    if per_vcore:
        v = min(per_vcore)
        for item, n in AZURE_DB_VCORES.items():
            out[item] = round(v * n, 4)
    blob = [r for r in _azure(f"serviceName eq 'Storage' and {base} and skuName eq 'Hot LRS' "
                              "and meterName eq 'Hot LRS Data Stored'", fetch)
            if r.get("productName") == "Blob Storage" and r.get("tierMinimumUnits", 0) == 0]
    if blob:
        out["storage_gb"] = blob[0]["retailPrice"]
    return out


# ---- Google Cloud Billing Catalog API

GCP_URL = "https://cloudbilling.googleapis.com/v1/services/{service}/skus"
GCP_REGION = "europe-west9"
GCP_SERVICES = {"compute": "6F81-5844-456A", "sql": "9662-B51E-5089", "storage": "95FF-2EF5-5EA1"}
# item -> (vCPU, GiB RAM) and the SKU families that price them
GCP_VMS = {"vm_small": ("E2", 2, 8), "vm_medium": ("N2", 4, 16), "vm_large": ("N2", 8, 32)}
GCP_DBS = {"db_small": (2, 8), "db_medium": (4, 16)}


def _unit_price(sku: dict) -> float:
    rates = sku["pricingInfo"][0]["pricingExpression"]["tieredRates"]
    p = rates[-1]["unitPrice"]
    return int(p.get("units") or 0) + p.get("nanos", 0) / 1e9


def _gcp_skus(service: str, key: str, fetch) -> list:
    skus, token = [], ""
    while True:
        q = {"key": key, "currencyCode": "USD", "pageSize": 5000}
        if token:
            q["pageToken"] = token
        page = fetch(GCP_URL.format(service=service) + "?" + urllib.parse.urlencode(q))
        skus += [s for s in page.get("skus", []) if GCP_REGION in (s.get("serviceRegions") or [])
                 and (s.get("category") or {}).get("usageType") == "OnDemand"]
        token = page.get("nextPageToken")
        if not token:
            return skus


def _find(skus: list, pattern: str):
    for s in skus:
        if re.search(pattern, s.get("description", ""), re.I):
            return _unit_price(s)
    return None


def gcp_prices(key: str, fetch=_get_json) -> dict:
    """{item: USD price} for the Google Cloud items; items not found are absent."""
    out = {}
    compute = _gcp_skus(GCP_SERVICES["compute"], key, fetch)
    for item, (family, cpu, ram) in GCP_VMS.items():
        core = _find(compute, rf"^{family} Instance Core running in Paris")
        mem = _find(compute, rf"^{family} Instance Ram running in Paris")
        if core is not None and mem is not None:
            out[item] = round(cpu * core + ram * mem, 4)
    sql = _gcp_skus(GCP_SERVICES["sql"], key, fetch)
    core = _find(sql, r"Cloud SQL for PostgreSQL: Zonal - vCPU in Paris")
    mem = _find(sql, r"Cloud SQL for PostgreSQL: Zonal - RAM in Paris")
    if core is not None and mem is not None:
        for item, (cpu, ram) in GCP_DBS.items():
            out[item] = round(cpu * core + ram * mem, 4)
    storage = _find(_gcp_skus(GCP_SERVICES["storage"], key, fetch), r"^Standard Storage Paris")
    if storage is not None:
        out["storage_gb"] = storage
    return out


def refresh(p: dict, gcp_key: str = "", fetch=_get_json) -> dict:
    """Updates the cloud prices of `p` in place; returns {provider: {updated, missing, error}}."""
    report = {}
    today = date.today().isoformat()
    sources = {"azure": (lambda: azure_prices(fetch)), "gcp": (lambda: gcp_prices(gcp_key, fetch) if gcp_key else None)}
    for name, get in sources.items():
        c = (p.get("cloud") or {}).get(name)
        if not c:
            continue
        try:
            found = get()
        except Exception as e:  # network or API error: the current prices stay
            report[name] = {"updated": [], "missing": list(c.get("items", {})), "error": str(e)[:200]}
            continue
        if found is None:
            report[name] = {"updated": [], "missing": list(c.get("items", {})), "error": "GCP_BILLING_API_KEY is not set"}
            continue
        updated = [k for k in c.get("items", {}) if k in found]
        for k in updated:
            c["items"][k]["price"] = found[k]
        if updated:
            c["date"] = today
            c["source"] = ("Azure Retail Prices API (prices.azure.com), pay-as-you-go, Linux" if name == "azure"
                           else "Cloud Billing Catalog API, on-demand, Linux")
        report[name] = {"updated": updated, "missing": [k for k in c.get("items", {}) if k not in found], "error": None}
    return report


# ---- routes (the web app's Pricing page)

@router.get("/api/pricing")
def get_pricing():
    try:
        return load()
    except FileNotFoundError:
        raise HTTPException(404, f"No pricing file at {PRICING_FILE}")


@router.put("/api/pricing")
def put_pricing(payload: dict):
    try:
        return save(payload)
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/api/pricing/refresh")
def refresh_pricing():
    p = load()
    report = refresh(p, os.getenv("GCP_BILLING_API_KEY", ""))
    save(p)
    return {"pricing": p, "report": report}
