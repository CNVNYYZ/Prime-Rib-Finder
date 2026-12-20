import re
import sqlite3
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import quote_plus
import requests
from bs4 import BeautifulSoup

KG_TO_LB = 2.20462262
G100_TO_LB = 0.220462262

EXCLUDE_KEYWORDS = [
    "chips", "kettle", "seasoning", "rub", "burger", "pie",
    "dog", "cat", "soup", "broth", "gravy", "sandwich", "deli", "sliced"
]


def normalize_to_per_lb(price: float, unit_text: str, item_name: str = "") -> Optional[float]:
    unit = (unit_text or "").lower().strip()
    name = (item_name or "").lower()

    if any(u in unit for u in ["/lb", "lb", "pound"]):
        return round(price, 2)
    if any(u in unit for u in ["/kg", "kg", "kilo"]):
        return round(price / KG_TO_LB, 2)
    if any(u in unit for u in ["/100g", "100g", "100 g"]):
        return round(price / G100_TO_LB, 2)

    kg_match = re.search(r"(\d+(?:\.\d+)?)\s*kg\b", name)
    if kg_match:
        lbs = float(kg_match.group(1)) * KG_TO_LB
        return round(price / lbs, 2) if lbs > 0 else None

    lb_match = re.search(r"(\d+(?:\.\d+)?)\s*lb\b", name)
    if lb_match:
        lbs = float(lb_match.group(1))
        return round(price / lbs, 2) if lbs > 0 else None

    if price > 22.0 and not unit:
        return round(price / KG_TO_LB, 2)

    return round(price, 2) if price > 0 else None


class DealDatabase:
    def __init__(self, db_path: str = "prime_rib_prices.db"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_tables()

    def _init_tables(self):
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    date_seen TEXT NOT NULL,
                    source TEXT NOT NULL,
                    store TEXT NOT NULL,
                    item_name TEXT NOT NULL,
                    raw_price REAL NOT NULL,
                    raw_unit TEXT,
                    price_per_lb REAL NOT NULL,
                    valid_to TEXT,
                    UNIQUE(date_seen, source, store, item_name, price_per_lb)
                )
            """)

    def log_and_evaluate(self, deal: Dict) -> Dict:
        today = datetime.now().strftime("%Y-%m-%d")
        ninety_days_ago = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")

        with self.conn:
            self.conn.execute("""
                INSERT OR IGNORE INTO price_history
                (date_seen, source, store, item_name, raw_price, raw_unit, price_per_lb, valid_to)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                today, deal["source"], deal["store"], deal["item"],
                deal["raw_price"], deal["raw_unit"], deal["price_per_lb"], deal.get("valid_to", "")
            ))

        cur = self.conn.cursor()
        cur.execute("SELECT MIN(price_per_lb), AVG(price_per_lb) FROM price_history WHERE date_seen >= ?", (ninety_days_ago,))
        min_90d, avg_90d = cur.fetchone()

        cur.execute("SELECT MIN(price_per_lb) FROM price_history")
        all_time_min = cur.fetchone()[0]

        ppl = deal["price_per_lb"]
        if all_time_min is not None and ppl <= all_time_min:
            badge = "🔥 ALL-TIME LOW"
        elif avg_90d is not None and ppl < (avg_90d * 0.85):
            badge = f"📉 GREAT DEAL (90d avg: ${avg_90d:.2f}/lb)"
        else:
            badge = f"Standard (90d low: ${min_90d:.2f}/lb)" if min_90d else "First Sighting"

        deal["badge"] = badge
        return deal


def is_valid_roast(name: str) -> bool:
    name_l = name.lower()
    if any(bad in name_l for bad in EXCLUDE_KEYWORDS):
        return False
    return any(good in name_l for good in ["rib", "roast", "standing", "ribeye"])


def fetch_flipp_flyers(postal_code: str, query: str = "prime rib roast") -> List[Dict]:
    clean_postal = postal_code.replace(" ", "").upper()
    url = "https://backflipp.wishabi.com/flipp/items/search"
    params = {
        "locale": "en-ca",
        "postal_code": clean_postal,
        "q": query
    }
    try:
        resp = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        resp.raise_for_status()
        items = resp.json().get("items", [])
    except Exception as exc:
        print(f"Flipp fetch warning ({query}): {exc}")
        return []

    results = []
    for item in items:
        name = item.get("name", "")
        raw_price = item.get("current_price")
        if raw_price is None or not is_valid_roast(name):
            continue

        unit = item.get("post_price_text", "")
        ppl = normalize_to_per_lb(float(raw_price), unit, name)

        flyer_id = item.get("flyer_id")
        item_id = item.get("id")
        direct_url = item.get("url") or item.get("deep_link")

        if direct_url:
            deal_url = direct_url
        elif flyer_id and item_id:
            deal_url = f"https://flipp.com/en-ca/flyer/{flyer_id}?postal_code={clean_postal}&item_id={item_id}"
        elif flyer_id:
            deal_url = f"https://flipp.com/en-ca/flyer/{flyer_id}?postal_code={clean_postal}"
        else:
            deal_url = f"https://flipp.com/en-ca/search?q={quote_plus(name)}&postal_code={clean_postal}"

        if ppl:
            results.append({
                "source": "Weekly Flyer",
                "store": item.get("merchant_name", "Unknown"),
                "item": name,
                "raw_price": float(raw_price),
                "raw_unit": unit,
                "price_per_lb": ppl,
                "valid_to": (item.get("valid_to") or "")[:10],
                "image": item.get("cutout_image_url", ""),
                "url": deal_url
            })
    return results


def fetch_butcher_and_wholesale_pages(urls: List[Dict[str, str]]) -> List[Dict]:
    results = []
    price_pattern = re.compile(r"\$(\d+(?:\.\d{2})?)\s*(?:/|per\s*)?(lb|kg|100g)", re.IGNORECASE)

    for site in urls:
        try:
            resp = requests.get(site["url"], headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            soup = BeautifulSoup(resp.text, "html.parser")
            for line in soup.get_text("\n").splitlines():
                if is_valid_roast(line):
                    match = price_pattern.search(line)
                    if match:
                        raw_price = float(match.group(1))
                        unit = f"/{match.group(2).lower()}"
                        ppl = normalize_to_per_lb(raw_price, unit, line)
                        if ppl:
                            results.append({
                                "source": "Butcher / Wholesale",
                                "store": site["name"],
                                "item": line.strip()[:80],
                                "raw_price": raw_price,
                                "raw_unit": unit,
                                "price_per_lb": ppl,
                                "valid_to": "Check site",
                                "image": "",
                                "url": site["url"]
                            })
        except requests.RequestException:
            continue
    return results


def get_prime_rib_deals(postal_code: str) -> List[Dict]:
    db = DealDatabase()
    all_deals = []
    all_deals.extend(fetch_flipp_flyers(postal_code, "prime rib roast"))
    all_deals.extend(fetch_flipp_flyers(postal_code, "rib roast"))

    custom_pages = [
        {"name": "Costco Business Centre", "url": "https://flyers.smartcanucks.ca/costco-canada"},
    ]
    all_deals.extend(fetch_butcher_and_wholesale_pages(custom_pages))

    seen = set()
    evaluated = []
    for deal in all_deals:
        key = (deal["store"], deal["item"], deal["price_per_lb"])
        if key not in seen:
            seen.add(key)
            evaluated.append(db.log_and_evaluate(deal))

    evaluated.sort(key=lambda x: x["price_per_lb"])
    return evaluated
