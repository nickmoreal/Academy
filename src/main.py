import asyncio
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from apify import Actor
from curl_cffi import requests

DEFAULT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def format_price(value: Any) -> str:
    """Format numeric price to $XX.XX string."""
    if value is None or value == "":
        return "$0.00"
    try:
        return f"${float(value):.2f}"
    except (ValueError, TypeError):
        return "$0.00"


def parse_variant_attributes(combo_str: str, attr_groups: List[str]) -> Dict[str, str]:
    """Parse Academy's productAttrCombinationGroups string into Size and Color."""
    if not combo_str:
        return {"Size": "One Size", "Color": "Standard"}

    sorted_groups = sorted(attr_groups or [], key=len, reverse=True)
    parsed: Dict[str, str] = {}

    for part in combo_str.split("_"):
        matched = False
        for grp in sorted_groups:
            if part.startswith(grp):
                parsed[grp] = part[len(grp) :].strip()
                matched = True
                break
        if not matched and ":" in part:
            k, v = part.split(":", 1)
            parsed[k.strip()] = v.strip()

    color = parsed.get("Color") or parsed.get("Color/Pattern") or "Standard"
    size_val = (
        parsed.get("Shoe Size")
        or parsed.get("Size")
        or parsed.get("Waist")
        or parsed.get("Apparel Size")
        or ""
    )
    width_val = parsed.get("Shoe Width") or parsed.get("Width") or ""

    if size_val and width_val:
        size = f"{size_val} {width_val}"
    elif size_val:
        size = size_val
    elif width_val:
        size = width_val
    else:
        other_vals = [v for k, v in parsed.items() if k.lower() != "color" and v]
        size = " ".join(other_vals) if other_vals else "One Size"

    return {"Size": size, "Color": color}


def extract_pdp_api_data(html: str) -> Optional[Dict[str, Any]]:
    """Extract the PDP component's 'api' JSON payload from window.ASOData."""
    pattern = re.compile(
        r"window\.ASOData\['[^']+'\]\s*=\s*(\{.*?\});?\s*(?=</script>|window\.ASOData)",
        re.S,
    )
    for match in pattern.finditer(html):
        raw_json = match.group(1)
        if '"rcn":"pdp"' in raw_json or '"rcn": "pdp"' in raw_json:
            try:
                return json.loads(raw_json).get("api", {})
            except json.JSONDecodeError:
                continue
    return None


def parse_pdp_api(url: str, api: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parse PDP API JSON into 12-column variation dicts."""
    pi = api.get("product-info", {}).get("productinfo", {})
    if not pi:
        return []

    title = pi.get("name") or "Academy Product"
    default_brand = pi.get("manufacturer") or "N/A"
    parent_part_number = str(pi.get("partNumber") or "")

    parsed_url = urlparse(url)
    base_url = f"{parsed_url.scheme or 'https'}://{parsed_url.netloc or 'www.academy.com'}{parsed_url.path}"

    online_inv = api.get("fallbackInventory", {}).get("online", []) or []
    inv_by_sku: Dict[str, str] = {}
    for inv in online_inv:
        sid = str(inv.get("skuId") or "")
        if not sid:
            continue
        status_raw = str(inv.get("inventoryStatus") or "").upper()
        if status_raw == "IN_STOCK":
            inv_by_sku[sid] = "In Stock"
        elif status_raw == "OUT_OF_STOCK":
            inv_by_sku[sid] = "Out of Stock"
        else:
            inv_by_sku[sid] = status_raw.replace("_", " ").title() or "Out of Stock"

    sku_identifiers: Dict[str, str] = pi.get("skuIdentifiers", {}) or {}
    combo_groups: Dict[str, str] = pi.get("productAttrCombinationGroups", {}) or {}
    attr_groups: List[str] = pi.get("productAttributeGroups", []) or []
    skus: List[Dict[str, Any]] = pi.get("sKUs", []) or []

    rows: List[Dict[str, Any]] = []
    for sku in skus:
        sku_id = str(sku.get("skuId") or "")
        item_id = str(sku.get("itemId") or sku_id)
        brand = str(sku.get("facet_Brands") or default_brand)
        mpn = str(sku.get("mfItemId") or parent_part_number or "N/A")
        upc = str(sku.get("upc") or "N/A").strip()

        sku_slug = sku_identifiers.get(sku_id)
        variant_url = f"{base_url}?sku={sku_slug}" if sku_slug else url

        attrs = parse_variant_attributes(combo_groups.get(sku_id, ""), attr_groups)

        pricing = sku.get("pricing") or {}
        price_obj = sku.get("price") or {}
        sale_price = (
            pricing.get("displayPrice")
            if pricing.get("displayPrice") is not None
            else price_obj.get("salePrice")
        )
        reg_price = (
            pricing.get("compareAtPrice")
            or price_obj.get("listPrice")
            or (pricing.get("msrp") or {}).get("value")
            or sale_price
        )

        rows.append(
            {
                "Product URL": variant_url,
                "Product Title": title,
                "Brand": brand,
                "Style / MPN": mpn,
                "Variant SKU": item_id,
                "UPC / GTIN": upc,
                "Size": attrs["Size"],
                "Color": attrs["Color"],
                "Price": format_price(sale_price),
                "Regular Price": format_price(reg_price),
                "Currency": "USD",
                "Stock Status": inv_by_sku.get(sku_id, "Out of Stock"),
            }
        )

    return rows


def fetch_html_once(url: str, proxy_url: Optional[str]) -> tuple[Optional[str], str]:
    """Perform one HTTP fetch of Academy.com product HTML using curl_cffi."""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    with requests.Session(impersonate="chrome124") as session:
        resp = session.get(url, headers=DEFAULT_HEADERS, proxies=proxies, timeout=30)
        if resp.status_code == 200 and len(resp.text) > 10000:
            return resp.text, "ok"
        if "Access to this page has been denied" in resp.text:
            return None, "bot_gate"
        return None, f"http_{resp.status_code}_len_{len(resp.text)}"


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        start_urls_raw = actor_input.get("startUrls") or []
        urls: List[str] = []
        for entry in start_urls_raw:
            if isinstance(entry, dict) and entry.get("url"):
                urls.append(entry["url"].strip())
            elif isinstance(entry, str) and entry.strip():
                urls.append(entry.strip())

        if not urls:
            from pathlib import Path
            urls_file = Path(__file__).resolve().parent.parent / "urls.txt"
            if urls_file.exists():
                urls = [
                    line.strip()
                    for line in urls_file.read_text(encoding="utf-8").splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ]

        if not urls:
            Actor.log.error("No URLs provided in startUrls or urls.txt.")
            return

        proxy_input = actor_input.get("proxyConfiguration")
        proxy_config = None
        if proxy_input:
            proxy_config = await Actor.create_proxy_configuration(actor_proxy_input=proxy_input)

        delay_seconds = float(actor_input.get("delaySeconds", 0.5))
        Actor.log.info(f"Starting Academy.com scrape for {len(urls)} URL(s)...")

        total_rows = 0
        for idx, url in enumerate(urls, 1):
            Actor.log.info(f"[{idx}/{len(urls)}] Fetching: {url}")

            html: Optional[str] = None
            for attempt in range(1, 4):
                proxy_url = await proxy_config.new_url() if proxy_config else None
                try:
                    html, status = await asyncio.to_thread(fetch_html_once, url, proxy_url)
                    if html:
                        break
                    if status == "bot_gate":
                        Actor.log.warning(
                            f"Attempt {attempt}/3: Bot gate hit for {url}. Rotating proxy IP..."
                        )
                    else:
                        Actor.log.warning(f"Attempt {attempt}/3: {status} for {url}")
                except Exception as exc:
                    Actor.log.warning(f"Attempt {attempt}/3 error for {url}: {exc}")
                await asyncio.sleep(1.0)

            if not html:
                Actor.log.error(
                    f"Failed to fetch product HTML for: {url} (Ensure Apify Residential US proxy is selected)"
                )
                continue

            api = extract_pdp_api_data(html)
            if not api:
                Actor.log.error(f"Could not find PDP ASOData JSON in: {url}")
                continue

            rows = parse_pdp_api(url, api)
            if rows:
                await Actor.push_data(rows)
                total_rows += len(rows)
                in_stock = sum(1 for r in rows if r["Stock Status"] == "In Stock")
                Actor.log.info(f"Pushed {len(rows)} variations ({in_stock} In Stock) for {url}")
            else:
                Actor.log.warning(f"No variations extracted for: {url}")

            if idx < len(urls) and delay_seconds > 0:
                await asyncio.sleep(delay_seconds)

        Actor.log.info(f"Scrape complete. Total variations pushed to dataset: {total_rows}")
