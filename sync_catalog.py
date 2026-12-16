import hashlib
import json
import os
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


def init_firestore():
    if firebase_admin._apps:
        return firestore.client()
    secret_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if secret_json:
        cred = credentials.Certificate(json.loads(secret_json))
    else:
        cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred)
    return firestore.client()


db = init_firestore()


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
    existing_docs = {}
    for doc in db.collection("products").stream():
        existing_docs[doc.id] = doc.to_dict() or {}
    print("Existing Firestore products:", len(existing_docs))

    soup_home = BeautifulSoup(
        requests.get(BASE_URL, headers=HEADERS, timeout=20).text, "html.parser"
    )
    categories = {}
    for a in soup_home.find_all("a", href=True):
        if "/category/" in a["href"]:
            u = urljoin(BASE_URL, a["href"]).split("?")[0]
            categories[u] = a.get_text(" ", strip=True) or "General"

    print("Categories found:", len(categories))

    now_iso = datetime.now(timezone.utc).isoformat()
    seen, synced, changed, price_drops, bcount, batch = set(), 0, 0, 0, 0, db.batch()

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
                old = existing_docs.get(doc_id)

                payload = {
                    "name": name,
                    "category": cat_name,
                    "base_price": price,
                    "source_image_url": img_src,
                    "last_checked_at": now_iso,
                }

                if old is None:
                    payload["updated_at"] = now_iso
                    payload["image_status"] = "pending"
                    changed += 1
                else:
                    old_price = float(old.get("base_price") or 0)
                    old_img = old.get("source_image_url") or ""
                    if old_price != price or old_img != img_src:
                        payload["updated_at"] = now_iso
                        changed += 1
                    if old_price > 0 and price < old_price:
                        payload["previous_price"] = old_price
                        payload["price_dropped_at"] = now_iso
                        price_drops += 1
                    if old_img != img_src and img_src:
                        payload["image_status"] = "pending"

                batch.set(
                    db.collection("products").document(doc_id),
                    payload,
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
    print(
        f"Sync complete. Scanned: {synced}, New/Updated: {changed}, Price drops: {price_drops}"
    )


if __name__ == "__main__":
    run_sync()
