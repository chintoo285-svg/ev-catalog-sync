import io
import json
import os
import time
from datetime import datetime, timezone

import firebase_admin
import requests
from firebase_admin import credentials, firestore
from PIL import Image
from rembg import new_session, remove

BATCH_LIMIT = int(os.environ.get("IMAGE_BATCH_LIMIT", "50"))
MAX_RETRIES = int(os.environ.get("IMAGE_MAX_RETRIES", "3"))
OUTPUT_DIR = "cleaned_images"
RELEASE_TAG = "catalog-images"
FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}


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


def _is_out_of_stock(data: dict) -> bool:
    if data.get("out_of_stock") is True or data.get("in_stock") is False:
        return True
    status = str(data.get("stock_status") or data.get("availability") or "").strip().lower()
    if status in {"out_of_stock", "out of stock", "sold_out"}:
        return True
    qty_raw = data.get("stock_qty")
    if isinstance(qty_raw, (int, float)) and qty_raw <= 0:
        return True
    return False


def make_white_product_image(raw_bytes: bytes, session) -> bytes:
    cutout_bytes = remove(raw_bytes, session=session)
    fg = Image.open(io.BytesIO(cutout_bytes)).convert("RGBA")

    canvas_size = 800
    white_bg = Image.new("RGBA", (canvas_size, canvas_size), (255, 255, 255, 255))
    fg.thumbnail(
        (int(canvas_size * 0.85), int(canvas_size * 0.85)),
        Image.Resampling.LANCZOS,
    )

    offset_x = (canvas_size - fg.width) // 2
    offset_y = (canvas_size - fg.height) // 2
    white_bg.paste(fg, (offset_x, offset_y), fg)

    out_buf = io.BytesIO()
    white_bg.convert("RGB").save(out_buf, format="JPEG", quality=82, optimize=True)
    return out_buf.getvalue()


def _get_or_create_release(headers: dict, repo: str) -> dict:
    rel_url = f"https://api.github.com/repos/{repo}/releases/tags/{RELEASE_TAG}"
    r = requests.get(rel_url, headers=headers, timeout=20)
    if r.status_code == 404:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/releases",
            headers=headers,
            json={
                "tag_name": RELEASE_TAG,
                "name": "Catalog Product Images",
            },
            timeout=20,
        )
    r.raise_for_status()
    return r.json()


def _delete_existing_asset_if_present(
    headers: dict, repo: str, release_id: int, filename: str
) -> None:
    page = 1
    deleted_any = False
    while True:
        assets_url = (
            f"https://api.github.com/repos/{repo}/releases/{release_id}/assets"
            f"?per_page=100&page={page}"
        )
        r = requests.get(assets_url, headers=headers, timeout=20)
        if r.status_code != 200:
            break
        assets = r.json()
        if not assets:
            break
        for asset in assets:
            if asset.get("name") == filename and asset.get("id"):
                del_url = (
                    f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}"
                )
                d = requests.delete(del_url, headers=headers, timeout=20)
                if d.status_code in (200, 204):
                    deleted_any = True
        if len(assets) < 100:
            break
        page += 1
    if deleted_any:
        time.sleep(1.0)


def upload_to_github_release(local_path: str, filename: str) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return local_path

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    release_data = _get_or_create_release(headers, repo)
    release_id = release_data["id"]
    _delete_existing_asset_if_present(headers, repo, release_id, filename)

    upload_base = release_data["upload_url"].split("{")[0]
    with open(local_path, "rb") as f:
        payload = f.read()

    up = requests.post(
        f"{upload_base}?name={filename}",
        headers={**headers, "Content-Type": "image/jpeg"},
        data=payload,
        timeout=30,
    )
    if up.status_code == 422:
        # Retry once after a short delay in case GitHub was still finishing asset deletion.
        time.sleep(2.0)
        _delete_existing_asset_if_present(headers, repo, release_id, filename)
        up = requests.post(
            f"{upload_base}?name={filename}",
            headers={**headers, "Content-Type": "image/jpeg"},
            data=payload,
            timeout=30,
        )
    if not up.ok:
        raise RuntimeError(
            f"GitHub release upload failed ({up.status_code}) for {filename}: {up.text[:400]}"
        )
    return up.json()["browser_download_url"]


def process_batch():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    session = new_session()

    by_category = {}
    # Query only documents that have image_status == "pending" to avoid scanning the full catalog.
    candidate_docs = list(
        db.collection("products").where("image_status", "==", "pending").stream()
    )
    # Fallback: include docs missing image_status if they have source_image_url and no image_url.
    if not candidate_docs:
        candidate_docs = list(db.collection("products").stream())

    for doc in candidate_docs:
        data = doc.to_dict() or {}
        src_url = str(data.get("source_image_url") or "").strip()
        if not src_url:
            continue
        if data.get("image_status") == "ready" and data.get("image_url"):
            continue
        if _is_out_of_stock(data):
            continue
        retries = int(data.get("image_retry_count") or 0)
        if retries >= MAX_RETRIES:
            continue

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

    print(
        f"Found {len(pending_docs)} pending in-stock products across categories "
        f"(max {BATCH_LIMIT})."
    )

    processed = 0
    for doc_id, data in pending_docs:
        src_url = str(data.get("source_image_url") or "").strip()
        cat_label = (data.get("category") or "Uncategorized").strip() or "Uncategorized"
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            resp = requests.get(src_url, headers=FETCH_HEADERS, timeout=20)
            resp.raise_for_status()
            clean_jpg = make_white_product_image(resp.content, session)

            filename = f"{doc_id}.jpg"
            local_path = os.path.join(OUTPUT_DIR, filename)
            with open(local_path, "wb") as f:
                f.write(clean_jpg)

            image_url = upload_to_github_release(local_path, filename)
            db.collection("products").document(doc_id).set(
                {
                    "image_url": image_url,
                    "image_status": "ready",
                    "image_updated_at": now_iso,
                    "image_error": "",
                },
                merge=True,
            )
            processed += 1
            print(f"[{processed}/{len(pending_docs)}] [{cat_label}] Cleaned & updated {doc_id}")
        except Exception as exc:
            retries = int(data.get("image_retry_count") or 0) + 1
            db.collection("products").document(doc_id).set(
                {
                    "image_retry_count": retries,
                    "image_error": str(exc)[:300],
                    "image_last_attempt_at": now_iso,
                },
                merge=True,
            )
            print(f"Skipped {doc_id} ({cat_label}) [retry {retries}/{MAX_RETRIES}]: {exc}")

    print(f"Batch complete. Total images processed in this run: {processed}")


if __name__ == "__main__":
    process_batch()
