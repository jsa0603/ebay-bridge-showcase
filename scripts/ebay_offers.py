#!/usr/bin/env python3
"""eBay buyer-side Best Offers reader.

Reads EBAY_APP_ID, EBAY_CERT_ID and EBAY_REFRESH_TOKEN from the environment.

If EBAY_REFRESH_TOKEN is not set, writes results/offers.json with a
"not_configured" status and exits 0 (search works without it; offers need
the one-time manual eBay consent step that produces a refresh token).

Otherwise: exchanges the refresh token for a user access token, then calls
the Trading API GetMyeBayBuying call (BestOffers list) with the user token
in the eBayAuthToken header, and writes the parsed offers to
results/offers.json.

NOTE: the Trading API GetMyeBayBuying endpoint choice for buyer-side
Best Offers was NOT verified against eBay's live docs during setup.
Treat the parsing below as a first draft to validate on the first real run.

Stdlib only.
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
TRADING_URL = "https://api.ebay.com/ws/api.dll"
USER_SCOPES = (
    "https://api.ebay.com/oauth/api_scope "
    "https://api.ebay.com/oauth/api_scope/buy.offer"
)

REPO_ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = REPO_ROOT / "results"
OFFERS_PATH = RESULTS_DIR / "offers.json"

NS = {"urn": "urn:ebay:apis:eBLBaseComponents"}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_offers(payload: dict) -> None:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    OFFERS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def exchange_refresh_token(app_id: str, cert_id: str, refresh_token: str) -> str:
    basic = base64.b64encode(f"{app_id}:{cert_id}".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": USER_SCOPES,
        }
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


def get_my_ebay_buying(user_token: str) -> str:
    """Call Trading API GetMyeBayBuying asking for the BestOffers list."""
    xml_body = """<?xml version="1.0" encoding="utf-8"?>
<GetMyeBayBuyingRequest xmlns="urn:ebay:apis:eBLBaseComponents">
  <RequesterCredentials>
    <eBayAuthToken>{token}</eBayAuthToken>
  </RequesterCredentials>
  <BestOffers>
    <Include>true</Include>
    <Pagination>
      <EntriesPerPage>100</EntriesPerPage>
      <PageNumber>1</PageNumber>
    </Pagination>
  </BestOffers>
  <DetailLevel>ReturnAll</DetailLevel>
</GetMyeBayBuyingRequest>""".format(token=user_token)
    req = urllib.request.Request(
        TRADING_URL,
        data=xml_body.encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "text/xml",
            "X-EBAY-API-CALL-NAME": "GetMyeBayBuying",
            "X-EBAY-API-SITEID": "0",
            "X-EBAY-API-COMPATIBILITY-LEVEL": "967",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def _text(elem, path):
    node = elem.find(path, NS)
    return node.text if node is not None else None


def parse_offers(xml_text: str) -> list:
    root = ET.fromstring(xml_text)
    offers = []
    for offer in root.findall(".//urn:BestOffer", NS):
        item = offer.find("urn:Item", NS)
        price_node = offer.find("urn:Price", NS)
        offers.append(
            {
                "item_id": _text(item, "urn:ItemID") if item is not None else None,
                "title": _text(item, "urn:Title") if item is not None else None,
                "status": _text(offer, "urn:Status"),
                "offered_price": price_node.text if price_node is not None else None,
                "currency": price_node.get("currencyID") if price_node is not None else None,
                "seller": _text(item, "urn:Seller/urn:UserID") if item is not None else None,
                "expiry": _text(offer, "urn:ExpirationTime"),
            }
        )
    return offers


def main() -> int:
    fetched_at = utc_now_iso()
    refresh_token = os.environ.get("EBAY_REFRESH_TOKEN", "").strip()
    if not refresh_token:
        write_offers(
            {
                "status": "not_configured",
                "reason": "EBAY_REFRESH_TOKEN not set",
                "fetched_at": fetched_at,
                "offers": [],
            }
        )
        print("EBAY_REFRESH_TOKEN not set; wrote not_configured offers.json")
        return 0

    app_id = os.environ.get("EBAY_APP_ID", "").strip()
    cert_id = os.environ.get("EBAY_CERT_ID", "").strip()
    if not app_id or not cert_id:
        write_offers(
            {
                "status": "error",
                "reason": "EBAY_APP_ID and EBAY_CERT_ID must be set",
                "fetched_at": fetched_at,
                "offers": [],
            }
        )
        return 1

    try:
        user_token = exchange_refresh_token(app_id, cert_id, refresh_token)
        xml_text = get_my_ebay_buying(user_token)
        offers = parse_offers(xml_text)
        write_offers(
            {"status": "ok", "fetched_at": fetched_at, "offers": offers}
        )
        print(f"Wrote {len(offers)} offers")
        return 0
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        write_offers(
            {
                "status": "error",
                "reason": f"HTTP {exc.code}: {detail}",
                "fetched_at": fetched_at,
                "offers": [],
            }
        )
        print(f"Offers fetch failed: HTTP {exc.code}", file=sys.stderr)
        return 1
    except Exception as exc:
        write_offers(
            {
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "fetched_at": fetched_at,
                "offers": [],
            }
        )
        print(f"Offers fetch failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
