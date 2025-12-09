import re
import json
import time
import logging
from typing import Dict, List
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter, Retry

# ============================
# CONFIG
# ============================
BASE_SITE = "https://theteahouse.dispensary.shop"

CATEGORIES = {
    "flower": "/med/flower/nb/27p",
    "pre-rolls": "/med/pre-rolls/nb/27p"
}

OUTPUT_FILENAMES = {
    "flower": "flower.json",
    "pre-rolls": "pre-rolls.json"
}

USER_AGENT = (
    "Mozilla/5.0 (compatible; TheTeaHouseScraper/1.0; +https://example.com/bot)"
)

REQUEST_TIMEOUT = 15
RATE_LIMIT_SLEEP = 0.25
MAX_PAGES_HTML = 50

# ============================
# LOGGING
# ============================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

# ============================
# SESSION WITH RETRIES
# ============================
session = requests.Session()
session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/html"
})

retries = Retry(
    total=5,
    backoff_factor=0.5,
    status_forcelist=(429, 500, 502, 503, 504)
)

adapter = HTTPAdapter(max_retries=retries)
session.mount("https://", adapter)
session.mount("http://", adapter)


# =====================================================================
# HTTP UTILS
# =====================================================================
def safe_get(url: str, method: str = "GET", **kwargs) -> requests.Response:
    """Safe wrapper for GET/POST with timeout."""
    try:
        if method == "GET":
            return session.get(url, timeout=REQUEST_TIMEOUT, **kwargs)
        return session.post(url, timeout=REQUEST_TIMEOUT, **kwargs)
    except requests.RequestException as e:
        logging.error("Request error for %s: %s", url, e)
        raise


# =====================================================================
# API DETECTION
# =====================================================================
def find_api_candidates_from_html(html: str) -> List[str]:
    """Extract potential API endpoints from HTML page source."""
    candidates = set()

    patterns = [
        r'"(\/api\/[^"]+)"',
        r'"(\/catalog\/[^"]+)"',
        r'"(\/products\/[^"]+)"',
        r"'(\/api\/[^']+)'",
        r"'(\/catalog\/[^']+)'",
        r"'(\/products\/[^']+)'",
    ]

    for pattern in patterns:
        for m in re.findall(pattern, html, flags=re.I):
            candidates.add(m)

    logging.info("Detected %d potential API endpoints", len(candidates))
    return list(candidates)


# =====================================================================
# API PAGINATION LOGIC
# =====================================================================
def try_api_pagination_get_json(
    endpoint: str,
    params: Dict = None,
    max_pages: int = 200
) -> List[Dict]:
    """Try to paginate API results using common page parameter names."""
    params = params or {}
    all_items = []

    page_keys = ["page", "pageNumber", "p"]
    result_keys = ["items", "products", "results", "data"]

    for key in page_keys:
        temp_items = []
        for page in range(1, max_pages + 1):
            local_params = params.copy()
            local_params[key] = page

            logging.debug("API try page=%s key=%s endpoint=%s",
                          page, key, endpoint)

            try:
                resp = safe_get(endpoint, params=local_params)
            except Exception:
                break

            if "json" not in resp.headers.get("Content-Type", ""):
                break

            try:
                data = resp.json()
            except Exception:
                break

            items = None
            if isinstance(data, list):
                items = data
            else:
                for rk in result_keys:
                    if rk in data and isinstance(data[rk], list):
                        items = data[rk]
                        break

            if not items:
                break

            temp_items.extend(items)
            time.sleep(RATE_LIMIT_SLEEP)

        if temp_items:
            logging.info(
                "API pagination SUCCESS using %s param → %d items",
                key, len(temp_items)
            )
            return temp_items

    return []


# =====================================================================
# NORMALIZATION
# =====================================================================
def normalize_api_item_to_required(item: Dict, category: str) -> Dict:
    """Normalize API product object to required JSON schema."""

    def money(v):
        if isinstance(v, (int, float)):
            return f"${v:.2f}"
        return str(v)

    # Product Name
    name = (
        item.get("name")
        or item.get("title")
        or item.get("product_name")
        or ""
    )

    # Brand
    brand = ""
    if isinstance(item.get("brand"), dict):
        brand = item["brand"].get("name", "")
    elif item.get("brand"):
        brand = item["brand"]

    # Options
    price_map = {}
    discount_map = {}
    qty_map = {}
    total_qty = 0

    options = item.get("options") or item.get("variants") or []

    for opt in options:
        label = (
            opt.get("size")
            or opt.get("label")
            or opt.get("name")
            or "default"
        )

        price = opt.get("price") or opt.get("retail_price")
        sale = opt.get("sale_price") or opt.get("discount_price")
        qty = int(opt.get("quantity", 0) or 0)

        if price:
            price_map[label] = money(price)
        if sale and sale != price:
            discount_map[label] = money(sale)

        qty_map[label] = qty
        total_qty += qty

    # THC
    thc = (
        item.get("thc")
        or item.get("THC")
        or item.get("potency", {}).get("thc")
        or ""
    )

    if isinstance(thc, (float, int)):
        thc = f"{thc}%"
    elif isinstance(thc, str) and thc and not thc.endswith("%"):
        try:
            float(thc)
            thc = f"{thc}%"
        except:
            pass

    return {
        "Product name": name,
        "Category": category,
        "Brand": brand,
        "Price": price_map,
        "Discount Price": discount_map,
        "THC": thc,
        "Quantity Available": total_qty,
        "Quantity Per Option": qty_map
    }


# =====================================================================
# ENHANCED HTML FALLBACK PARSER
# =====================================================================
def parse_product_card(card, category: str) -> Dict:
    """Extract detailed product info from a single product card."""
    
    # Get all text from the card
    full_text = card.get_text(" ", strip=True)
    
    # Extract product name (usually in a heading or prominent text)
    product_name = ""
    
    # Try common selectors for product name
    name_selectors = [
        ".product-name",
        ".product-title",
        "h3",
        "h4",
        "[class*='name']",
        "[class*='title']"
    ]
    
    for selector in name_selectors:
        name_elem = card.select_one(selector)
        if name_elem:
            product_name = name_elem.get_text(strip=True)
            break
    
    # If no selector worked, try to extract from beginning of text
    if not product_name:
        # Split by common delimiters and take first meaningful part
        parts = re.split(r'\s+(?:THC|CBD|Price|\$)', full_text, maxsplit=1)
        if parts:
            product_name = parts[0].strip()
    
    # Extract brand (often at end of product name or separate element)
    brand = ""
    brand_elem = card.select_one(".brand, [class*='brand']")
    if brand_elem:
        brand = brand_elem.get_text(strip=True)
    elif " - " in product_name:
        # Brand often appears after dash
        parts = product_name.rsplit(" - ", 1)
        if len(parts) == 2:
            product_name = parts[0].strip()
            brand = parts[1].strip()
    
    # Extract THC percentage
    thc = ""
    thc_match = re.search(r'THC[:\s]*(\d+\.?\d*)\s*%', full_text, re.I)
    if thc_match:
        thc = f"{thc_match.group(1)}%"
    
    # Extract prices and sizes
    price_map = {}
    discount_map = {}
    qty_map = {}
    
    # Look for price elements
    price_elems = card.select(".price, [class*='price']")
    
    if price_elems:
        for price_elem in price_elems:
            price_text = price_elem.get_text(strip=True)
            
            # Extract price value
            price_match = re.search(r'\$(\d+\.?\d*)', price_text)
            if price_match:
                price_val = f"${price_match.group(1)}"
                
                # Try to find associated size/variant
                size = "default"
                
                # Look for size in nearby elements or text
                size_match = re.search(r'(\d+g|\d+oz|1g|3\.5g|7g|14g|28g)', 
                                      price_elem.get_text() or "", re.I)
                if size_match:
                    size = size_match.group(1)
                
                # Check if it's a discount price
                if "sale" in price_elem.get("class", []) or "discount" in price_text.lower():
                    discount_map[size] = price_val
                else:
                    price_map[size] = price_val
    else:
        # Fallback: extract all prices from text
        prices = re.findall(r'\$(\d+\.?\d*)', full_text)
        if prices:
            price_map["default"] = f"${prices[0]}"
            if len(prices) > 1:
                discount_map["default"] = f"${prices[1]}"
    
    # Extract quantity
    total_qty = 0
    qty_match = re.search(r'(?:qty|quantity|stock)[:\s]*(\d+)', full_text, re.I)
    if qty_match:
        total_qty = int(qty_match.group(1))
        for size in price_map.keys():
            qty_map[size] = total_qty
    else:
        # Default to 0 for all sizes
        for size in price_map.keys():
            qty_map[size] = 0
    
    # If no size info found, use default
    if not qty_map:
        qty_map["default"] = total_qty
    
    return {
        "Product name": product_name,
        "Category": category,
        "Brand": brand,
        "Price": price_map,
        "Discount Price": discount_map,
        "THC": thc,
        "Quantity Available": total_qty,
        "Quantity Per Option": qty_map
    }


def parse_category_page_html(url: str, category: str) -> List[Dict]:
    """Fallback HTML scraper if API is unavailable."""
    logging.info("Using HTML fallback → %s", url)

    products = []
    visited = set()

    for page in range(1, MAX_PAGES_HTML + 1):
        page_url = f"{url}?page={page}"
        if page_url in visited:
            break
        visited.add(page_url)

        try:
            resp = safe_get(page_url)
        except:
            break

        if resp.status_code != 200:
            break

        soup = BeautifulSoup(resp.text, "html.parser")

        # Try multiple possible selectors for product cards
        card_selectors = [
            ".product-card",
            ".product-item",
            "[class*='product']",
            ".item",
            "[data-product]"
        ]
        
        cards = []
        for selector in card_selectors:
            cards = soup.select(selector)
            if cards:
                logging.info(f"Found {len(cards)} products using selector: {selector}")
                break
        
        if not cards:
            logging.warning(f"No product cards found on page {page}")
            break
        
        for card in cards:
            try:
                product = parse_product_card(card, category)
                if product["Product name"]:  # Only add if we got a product name
                    products.append(product)
            except Exception as e:
                logging.debug(f"Error parsing product card: {e}")
                continue

        # Check if there are more pages
        next_button = soup.select_one(".next, .pagination-next, [rel='next']")
        if not next_button:
            logging.info("No more pages detected")
            break
            
        time.sleep(RATE_LIMIT_SLEEP)

    return products


# =====================================================================
# MAIN SCRAPE ORCHESTRATOR
# =====================================================================
def scrape_category(category_key: str, category_path: str) -> List[Dict]:
    url = urljoin(BASE_SITE, category_path)
    logging.info("Scraping category: %s (%s)", category_key, url)

    try:
        resp = safe_get(url)
    except:
        logging.error("Failed to load category page")
        return []

    html = resp.text

    # 1. Detect API endpoints
    candidates = find_api_candidates_from_html(html)

    if not candidates:
        candidates = [
            "/api/catalog/browse",
            "/api/products",
            "/catalog/browse"
        ]

    abs_candidates = [
        urljoin(BASE_SITE, c) for c in candidates
    ]

    # 2. Try API
    for endpoint in abs_candidates:
        logging.info("Trying API endpoint: %s", endpoint)
        try:
            items = try_api_pagination_get_json(endpoint, params={}, max_pages=200)
            if items:
                logging.info("API success → %d items", len(items))
                return [
                    normalize_api_item_to_required(i, category_key)
                    for i in items
                ]
        except Exception as e:
            logging.debug("API failed: %s", e)
        time.sleep(RATE_LIMIT_SLEEP)

    # 3. Fallback HTML parsing
    logging.info("No API worked → using HTML fallback.")
    products = parse_category_page_html(url, category_key)
    logging.info("HTML fallback extracted %d items", len(products))
    return products


# =====================================================================
# SAVE OUTPUT
# =====================================================================
def save_json_file(filename: str, data: List[Dict]):
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    logging.info("Saved %s (%d items)", filename, len(data))


# =====================================================================
# ENTRYPOINT
# =====================================================================
def main():
    logging.info("=== TheTeaHouse Scraper Started ===")

    success = True

    for cat, path in CATEGORIES.items():
        try:
            products = scrape_category(cat, path)
            save_json_file(OUTPUT_FILENAMES[cat], products)
        except Exception as exc:
            logging.exception("Error scraping %s: %s", cat, exc)
            success = False

    if success:
        logging.info("All categories scraped successfully.")
    else:
        logging.warning("Scraper finished with some errors.")


if __name__ == "__main__":
    main()