import hashlib
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import firebase_admin
import requests
from bs4 import BeautifulSoup
from firebase_admin import credentials, firestore

BASE_URL = "https://store.elyfevspare.com/"
HEADERS = {"User-Agent": "Mozilla/5.0"}

if not firebase_admin._apps:
    cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred)
db = firestore.client()


def clean_name(text):
    text = re.sub(r"\s*\([0-9a-fA-F]{3,6}\)\s*$", "", text)
    text = re.sub(r"\bELYF\s*EVSPARE\b|\bELYF\b", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def parse_price(text):
    m = re.search(r"₹\s*([\d,]+(?:\.\d+)?)", text)
    return float(m.group(1).replace(",", "")) if m else 0.0


def extract_cards(soup):
    items = []
    for pnode in soup.find_all(string=re.compile(r"₹\s*[\d,]+")):
        cur, card = pnode.parent, None
        for _ in range(5):
            if not cur:
                break
            txt = cur.get_text(" | ", strip=True)
            if txt.count("₹") == 1 and len(txt) > 15:
                card = cur
            elif txt.count("₹") > 1:
                break
            cur = cur.parent
        if not card:
            continue
        price = parse_price(card.get_text(" ", strip=True))
        if price <= 0:
            continue
        raw_title = ""
        for tag in card.find_all(["h1", "h2", "h3", "h4", "a", "p", "span", "div"]):
            t = tag.get_text(" ", strip=True)
            low = t.lower()
            if (
                t
                and "₹" not in t
                and "add to quote" not in low
                and not low.startswith("minimum quantity")
                and len(t) >= 4
            ):
                raw_title = t
                break
        name = clean_name(raw_title)
        if not name:
            continue
        img = card.find("img")
        raw_src = (img.get("src") or img.get("data-src") or "") if img else ""
        img_src = (
            ""
            if (not raw_src or raw_src.startswith("data:"))
            else urljoin(BASE_URL, raw_src)
        )
        items.append((name, price, img_src))
    return items


def run_sync():
    soup_home = BeautifulSoup(
        requests.get(BASE_URL, headers=HEADERS, timeout=20).text, "html.parser"
    )
    categories = {}
    for a in soup_home.find_all("a", href=True):
        if "/category/" in a["href"]:
            u = urljoin(BASE_URL, a["href"]).split("?")[0]
            categories[u] = a.get_text(" ", strip=True) or "General"

    print("Categories found:", len(categories))

    seen, synced, bcount, batch = set(), 0, 0, db.batch()
    for cat_url, cat_name in categories.items():
        for page in range(1, 15):
            url = f"{cat_url}?page={page}" if page > 1 else cat_url
            r = requests.get(url, headers=HEADERS, timeout=20)
            if r.status_code != 200:
                break
            added = 0
            for name, price, img_src in extract_cards(
                BeautifulSoup(r.text, "html.parser")
            ):
                key = f"{cat_name}::{name}".lower()
                if key in seen:
                    continue
                seen.add(key)
                added += 1
                doc_id = "prod_" + hashlib.md5(key.encode()).hexdigest()[:10]
                batch.set(
                    db.collection("products").document(doc_id),
                    {
                        "name": name,
                        "category": cat_name,
                        "base_price": price,
                        "source_image_url": img_src,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    merge=True,
                )
                bcount += 1
                synced += 1
                if bcount == 400:
                    batch.commit()
                    batch, bcount = db.batch(), 0
                    print("Committed:", synced)
            if added == 0 and page > 1:
                break
            time.sleep(0.3)

    if bcount > 0:
        batch.commit()
    print("Total products synced:", synced)


if __name__ == "__main__":
    run_sync()