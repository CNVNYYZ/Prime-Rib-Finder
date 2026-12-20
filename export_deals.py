import json
import os
from datetime import datetime, timezone
from pathlib import Path
import requests
from prime_rib_tracker import DealDatabase, get_prime_rib_deals


def main():
    postal_code = os.getenv("POSTAL_CODE", "M2N 5S2")
    target_price = float(os.getenv("TARGET_PRICE", "10.99"))
    topic = os.getenv("NTFY_TOPIC", "").strip()

    deals = get_prime_rib_deals(postal_code)
    db = DealDatabase("prime_rib_prices.db")

    cur = db.conn.cursor()
    cur.execute(
        """
        SELECT date_seen, MIN(price_per_lb) AS min_ppl, ROUND(AVG(price_per_lb), 2) AS avg_ppl
        FROM price_history
        GROUP BY date_seen
        ORDER BY date_seen ASC
        """
    )
    history = [
        {"date": r[0], "min_per_lb": r[1], "avg_per_lb": r[2]}
        for r in cur.fetchall()
    ]

    out_path = Path("docs/deals.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "postal_code": postal_code,
        "target_price": target_price,
        "deals": deals,
        "history": history,
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    hits = [d for d in deals if d["price_per_lb"] <= target_price]
    if hits and topic:
        lines = [f"${d['price_per_lb']:.2f}/lb at {d['store']} ({d['item']})" for d in hits[:10]]
        requests.post(
            f"https://ntfy.sh/{topic}",
            data="\n".join(lines).encode("utf-8"),
            headers={"Title": "Prime Rib Alert", "Priority": "high"},
            timeout=10,
        )


if __name__ == "__main__":
    main()
