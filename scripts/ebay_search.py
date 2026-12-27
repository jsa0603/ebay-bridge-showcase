#!/usr/bin/env python3
"""eBay Browse API search runner.

Reads EBAY_APP_ID and EBAY_CERT_ID from the environment, mints an
application (client-credentials) token, then runs every query in
config/queries.json against the Browse API item_summary/search endpoint.

Shipping: the Browse API only returns calculated shipping costs when the
buyer location is supplied, so every request carries the
X-EBAY-C-ENDUSERCTX header with contextualLocation set to the delivery
ZIP (env EBAY_POSTAL_CODE, supplied from a GitHub Actions secret; the
ZIP itself is never written to this repo). If EBAY_POSTAL_CODE is unset,
requests go out without the header and calculated shipping may be
unavailable. If a search
summary still has no shipping cost for an item, the item detail endpoint
is tried once for that item. Items whose shipping genuinely cannot be
determined are marked shipping="unknown" (never null) so curation can
flag them instead of treating them as free.

Per-query config (config/queries.json) supports, beyond the original
fields:
  - "queries": list of keyword variants; results are merged and deduped.
  - "aspect_filter": passed through as the Browse API aspect_filter
    parameter. If eBay rejects it (HTTP error), the search is retried
    without it and the fallback is noted in the output file.
  - "condition_grades": e.g. ["Excellent", "Very Good"]; post-filter on
    the condition text eBay returns. (Apparel's graded conditions are
    Excellent/Good/Fair; there is no apparel "Very Good" grade and the
    API conditions filter takes legacy IDs, so grade filtering on the
    returned text is the reliable route.)
  - "title_must_contain_any" / "exclude_title_terms": title post-filters.
  - "natural_terms" / "deprioritize_terms": ranking signals. Items
    naming a preferred term sort first; items naming a deprioritized
    term sort last and are flagged, not dropped, unless the term is
    also in "exclude_title_terms".
  - "size_terms": title hints that sort matches first.

Outputs (under results/):
  - search-<slug>.json   one file per query
  - search-index.json    summary: slug, query, fetched_at (UTC), count, error

Stdlib only. HTTP errors for an individual query are recorded in that
query's output file instead of crashing the whole run.
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
ITEM_URL = "https://api.ebay.com/buy/browse/v1/item"
APP_SCOPE = "https://api.ebay.com/oauth/api_scope"

# Delivery ZIP used as the basis for calculated shipping costs. Read
# from the EBAY_POSTAL_CODE environment variable (a GitHub Actions
# secret in the workflow); there is deliberately no default, so the ZIP
# never appears in this repo. Empty means: no enduserctx header.
DELIVERY_ZIP = os.environ.get("EBAY_POSTAL_CODE", "").strip()
DELIVERY_COUNTRY = "US"

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config" / "queries.json"
RESULTS_DIR = REPO_ROOT / "results"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def enduser_ctx():
    # Per eBay docs the header is: contextualLocation=country%3DUS%2Czip%3D<zip>
    # i.e. only the value is URL-encoded; the key and its '=' stay literal.
    # Returns None when no delivery ZIP is configured.
    if not DELIVERY_ZIP:
        return None
    value = f"country={DELIVERY_COUNTRY},zip={DELIVERY_ZIP}"
    return "contextualLocation=" + urllib.parse.quote(value, safe="")


def api_headers(token: str) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
        "Accept": "application/json",
    }
    ctx = enduser_ctx()
    if ctx is not None:
        headers["X-EBAY-C-ENDUSERCTX"] = ctx
    return headers


def get_app_token(app_id: str, cert_id: str) -> str:
    """Mint an application token via the client-credentials grant."""
    basic = base64.b64encode(f"{app_id}:{cert_id}".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": APP_SCOPE}
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload["access_token"]


def build_params(query: dict, q_text: str, use_aspect: bool = True) -> dict:
    params = {"q": q_text, "limit": str(query.get("limit", 50))}

    filters = []
    max_price = query.get("max_price_usd")
    if max_price is not None:
        filters.append(f"price:[..{max_price}]")
        filters.append("priceCurrency:USD")
    condition = (query.get("condition") or "").strip().lower()
    if condition:
        filters.append(f"conditions:{{{condition.upper()}}}")
    if query.get("best_offer_only"):
        filters.append("buyingOptions:{BEST_OFFER}")
    if filters:
        params["filter"] = ",".join(filters)

    category_ids = query.get("category_ids") or []
    if category_ids:
        params["category_ids"] = ",".join(str(c) for c in category_ids)

    if use_aspect and query.get("aspect_filter"):
        params["aspect_filter"] = query["aspect_filter"]

    return params


def run_search(token: str, query: dict, q_text: str, notes: list) -> list:
    """Run one keyword variant; returns raw item summaries.

    If an aspect_filter is configured and eBay rejects the request,
    retry once without it and record the fallback in notes.
    """
    url = SEARCH_URL + "?" + urllib.parse.urlencode(
        build_params(query, q_text, use_aspect=True)
    )
    req = urllib.request.Request(url, method="GET", headers=api_headers(token))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("itemSummaries") or []
    except urllib.error.HTTPError:
        if not query.get("aspect_filter"):
            raise
        notes.append(
            "aspect_filter rejected by eBay; retried without it "
            f"(aspect_filter={query['aspect_filter']!r})"
        )
        url = SEARCH_URL + "?" + urllib.parse.urlencode(
            build_params(query, q_text, use_aspect=False)
        )
        req = urllib.request.Request(url, method="GET", headers=api_headers(token))
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("itemSummaries") or []


def extract_shipping(item: dict):
    """Return (cost_value_str, currency, cost_type) from shippingOptions."""
    for opt in item.get("shippingOptions") or []:
        cost = opt.get("shippingCost") or {}
        if cost.get("value") is not None:
            return cost["value"], cost.get("currency"), opt.get("shippingCostType")
    return None, None, None


def fetch_item_shipping(token: str, item_id: str):
    """Fallback: ask the item detail endpoint for this item's shipping."""
    url = ITEM_URL + "/" + urllib.parse.quote(item_id, safe="")
    req = urllib.request.Request(url, method="GET", headers=api_headers(token))
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return extract_shipping(payload)


def normalize_item(item: dict, token: str) -> dict:
    price = item.get("price") or {}
    ship_value, ship_currency, ship_type = extract_shipping(item)
    if ship_value is None and item.get("itemId"):
        try:
            ship_value, ship_currency, ship_type = fetch_item_shipping(
                token, item["itemId"]
            )
        except Exception:
            ship_value, ship_currency, ship_type = None, None, None

    if ship_value is None:
        shipping = "unknown"
    else:
        shipping = ship_value

    price_plus_shipping = None
    if ship_value is not None and price.get("value") is not None:
        try:
            price_plus_shipping = round(
                float(price["value"]) + float(ship_value), 2
            )
        except (TypeError, ValueError):
            price_plus_shipping = None

    image = (item.get("image") or {}).get("imageUrl")
    return {
        "title": item.get("title"),
        "price": price.get("value"),
        "currency": price.get("currency"),
        "shipping": shipping,
        "shipping_cost": shipping,
        "shipping_currency": ship_currency,
        "shipping_type": ship_type,
        "price_plus_shipping": price_plus_shipping,
        "condition": item.get("condition"),
        "condition_id": item.get("conditionId"),
        "buying_options": item.get("buyingOptions") or [],
        "best_offer": "BEST_OFFER" in (item.get("buyingOptions") or []),
        "item_url": item.get("itemWebUrl"),
        "seller": (item.get("seller") or {}).get("username"),
        "image_url": image,
    }


def apply_post_filters(items: list, query: dict):
    """Apply config-driven title/condition filters and material sorting.

    Returns (kept_items, stats_dict). Filtering is deliberately visible:
    stats record how many items each stage removed.
    """
    stats = {"raw": len(items)}

    grades = [g.lower() for g in query.get("condition_grades") or []]
    if grades:
        kept = []
        for it in items:
            cond = (it.get("condition") or "").lower()
            if any(g in cond for g in grades):
                kept.append(it)
        stats["after_condition_grades"] = len(kept)
        items = kept

    must_any = [t.lower() for t in query.get("title_must_contain_any") or []]
    if must_any:
        items = [
            it
            for it in items
            if any(t in (it.get("title") or "").lower() for t in must_any)
        ]
        stats["after_title_must_contain"] = len(items)

    excludes = [t.lower() for t in query.get("exclude_title_terms") or []]
    if excludes:
        items = [
            it
            for it in items
            if not any(t in (it.get("title") or "").lower() for t in excludes)
        ]
        stats["after_exclude_terms"] = len(items)

    natural = [t.lower() for t in query.get("natural_terms") or []]
    deprioritize = [t.lower() for t in query.get("deprioritize_terms") or []]
    size_terms = [t.lower() for t in query.get("size_terms") or []]

    def sort_key(it):
        title = (it.get("title") or "").lower()
        has_natural = any(t in title for t in natural) if natural else False
        has_depri = any(t in title for t in deprioritize) if deprioritize else False
        has_size = any(t in title for t in size_terms) if size_terms else False
        it["material_flag"] = (
            "deprioritized:" + ",".join(
                t for t in deprioritize if t in title
            )
            if has_depri
            else ("natural" if has_natural else None)
        )
        it["size_hint"] = bool(has_size)
        # natural first, then neutral, deprioritized last; size hints first
        return (0 if has_size else 1, 2 if has_depri else (0 if has_natural else 1))

    if natural or deprioritize or size_terms:
        items = sorted(items, key=sort_key)
    stats["kept"] = len(items)
    return items, stats


def main() -> int:
    app_id = os.environ.get("EBAY_APP_ID", "").strip()
    cert_id = os.environ.get("EBAY_CERT_ID", "").strip()
    if not app_id or not cert_id:
        print("EBAY_APP_ID and EBAY_CERT_ID must be set in the environment.", file=sys.stderr)
        return 1

    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        queries = json.load(fh)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    fetched_at = utc_now_iso()

    try:
        token = get_app_token(app_id, cert_id)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        index = {
            "fetched_at": fetched_at,
            "error": f"Token request failed: HTTP {exc.code}: {detail}",
            "queries": [],
        }
        (RESULTS_DIR / "search-index.json").write_text(
            json.dumps(index, indent=2), encoding="utf-8"
        )
        print(index["error"], file=sys.stderr)
        return 1

    index_entries = []
    for query in queries:
        slug = query["slug"]
        entry = {
            "slug": slug,
            "query": query["q"],
            "fetched_at": fetched_at,
            "count": 0,
            "error": None,
        }
        out = {
            "slug": slug,
            "query": query,
            "fetched_at": fetched_at,
            "items": [],
            "error": None,
            "notes": [],
            "filter_stats": None,
        }
        try:
            variants = query.get("queries") or [query["q"]]
            seen = set()
            raw_items = []
            for q_text in variants:
                for it in run_search(token, query, q_text, out["notes"]):
                    key = it.get("itemId") or it.get("itemWebUrl")
                    if key and key in seen:
                        continue
                    if key:
                        seen.add(key)
                    raw_items.append(it)
            items = [normalize_item(it, token) for it in raw_items]
            items, stats = apply_post_filters(items, query)
            out["items"] = items
            out["filter_stats"] = stats
            entry["count"] = len(items)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            out["error"] = f"HTTP {exc.code}: {detail}"
            entry["error"] = out["error"]
        except Exception as exc:  # keep the run going for other queries
            out["error"] = f"{type(exc).__name__}: {exc}"
            entry["error"] = out["error"]

        (RESULTS_DIR / f"search-{slug}.json").write_text(
            json.dumps(out, indent=2), encoding="utf-8"
        )
        index_entries.append(entry)
        print(f"{slug}: {entry['count']} items, error={entry['error']}")

    index = {"fetched_at": fetched_at, "queries": index_entries}
    (RESULTS_DIR / "search-index.json").write_text(
        json.dumps(index, indent=2), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
