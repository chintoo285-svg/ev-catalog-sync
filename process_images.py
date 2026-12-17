import io
import json
import os
from datetime import datetime, timezone

import firebase_admin
import requests
from firebase_admin import credentials, firestore
from PIL import Image
from rembg import new_session, remove

BATCH_LIMIT = 200
OUTPUT_DIR = "cleaned_images"
RELEASE_TAG = "catalog-images"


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


def make_white_product_image(raw_bytes: bytes, session) -> bytes:
    cutout_bytes = remove(raw_bytes, session=session)
    fg = Image.open(io.BytesIO(cutout_bytes)).convert("RGBA")

    canvas_size = 800
    white_bg = Image.new("RGBA", (canvas_size, canvas_size), (255, 255, 255, 255))
    fg.thumbnail((int(canvas_size * 0.85), int(canvas_size * 0.85)), Image.Resampling.LANCZOS)

    offset_x = (canvas_size - fg.width) // 2
    offset_y = (canvas_size - fg.height) // 2
    white_bg.paste(fg, (offset_x, offset_y), fg)

    out_buf = io.BytesIO()
    white_bg.convert("RGB").save(out_buf, format="JPEG", quality=90)
    return out_buf.getvalue()


def upload_to_github_release(local_path: str, filename: str) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return local_path

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    rel_url = f"https://api.github.com/repos/{repo}/releases/tags/{RELEASE_TAG}"
    r = requests.get(rel_url, headers=headers, timeout=20)
    if r.status_code == 404:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/releases",
            headers=headers,
            json={"tag_name": RELEASE_TAG, "name": "Catalog Product Images"},
            timeout=20,
        )
    r.raise_for_status()
    release_data = r.json()
    upload_base = release_data["upload_url"].split("{")[0]

    with open(local_path, "rb") as f:
        up = requests.post(
            f"{upload_base}?name={filename}",
            headers={**headers, "Content-Type": "image/jpeg"},
            data=f.read(),
            timeout=30,
        )
    up.raise_for_status()
    return up.json()["browser_download_url"]


def process_batch():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    session = new_session()

    by_category = {}
    for doc in db.collection("products").stream():
        data = doc.to_dict() or {}
        if data.get("image_status") != "ready" and data.get("source_image_url"):
            cat = (data.get("category") or "Uncategorized").strip() or "Uncategorized"
            by_category.setdefault(cat, []).append((doc.id, data))

    pending_docs = []
    for cat in sorted(by_category.keys()):
        for item in by_category[cat]:
            pending_docs.append(item)
            if len(pending_docs) >= BATCH_LIMIT:
                break
        if len(pending_docs) >= BATCH_LIMIT:
            break

    print(f"Found {len(pending_docs)} pending products across categories (max {BATCH_LIMIT}).")

    processed = 0
    for doc_id, data in pending_docs:
        src_url = data.get("source_image_url", "")
        cat_label = (data.get("category") or "Uncategorized").strip() or "Uncategorized"
        try:
            resp = requests.get(src_url, timeout=20)
            resp.raise_for_status()
            clean_jpg = make_white_product_image(resp.content, session)

            filename = f"{doc_id}.jpg"
            local_path = os.path.join(OUTPUT_DIR, filename)
            with open(local_path, "wb") as f:
                f.write(clean_jpg)

            image_url = upload_to_github_release(local_path, filename)
            db.collection("products").document(doc_id).update(
                {
                    "image_url": image_url,
                    "image_status": "ready",
                    "image_updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            processed += 1
            print(f"[{processed}/{len(pending_docs)}] [{cat_label}] Cleaned & updated {doc_id}")
        except Exception as exc:
            print(f"Skipped {doc_id} ({cat_label}) due to error: {exc}")

    print(f"Batch complete. Total images processed in this run: {processed}")


if __name__ == "__main__":
    process_batch()
