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
RELEASE_TAG = os.environ.get("RELEASE_TAG", "catalog-images")
RELEASE_TAG_PREFIX = os.environ.get("RELEASE_TAG_PREFIX", RELEASE_TAG)
MAX_ASSETS_PER_RELEASE = int(os.environ.get("MAX_ASSETS_PER_RELEASE", "950"))
MAX_RELEASE_BUCKETS = int(os.environ.get("MAX_RELEASE_BUCKETS", "50"))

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


def _gh_headers(token: str, content_type: str | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _candidate_release_tags() -> list[str]:
    tags = [RELEASE_TAG_PREFIX]
    for i in range(2, MAX_RELEASE_BUCKETS + 1):
        tags.append(f"{RELEASE_TAG_PREFIX}-{i}")
    return tags


def _get_or_create_release(headers: dict, repo: str, tag: str) -> dict:
    rel_url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
    r = requests.get(rel_url, headers=headers, timeout=20)
    if r.status_code == 404:
        r = requests.post(
            f"https://api.github.com/repos/{repo}/releases",
            headers=headers,
            json={
                "tag_name": tag,
                "name": f"Catalog Product Images ({tag})",
                "draft": False,
                "prerelease": False,
            },
            timeout=20,
        )
    r.raise_for_status()
    return r.json()


def _list_release_assets(headers: dict, repo: str, release_id: int) -> list[dict]:
    assets = []
    page = 1
    while True:
        assets_url = (
            f"https://api.github.com/repos/{repo}/releases/{release_id}/assets"
            f"?per_page=100&page={page}"
        )
        r = requests.get(assets_url, headers=headers, timeout=20)
        if r.status_code != 200:
            break
        batch = r.json()
        if not batch:
            break
        assets.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return assets


def _delete_asset(headers: dict, repo: str, asset_id: int) -> None:
    del_url = f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}"
    d = requests.delete(del_url, headers=headers, timeout=20)
    if d.status_code in (200, 204):
        time.sleep(1.0)


def _select_release_for_upload(
    headers: dict,
    repo: str,
    filename: str,
    release_cache: dict,
) -> tuple[dict, dict | None]:
    """
    Returns (release_data, existing_asset_or_None).
    1. If `filename` already exists in any bucket, return that bucket + asset so we replace in place.
    2. Otherwise, pick the first bucket under MAX_ASSETS_PER_RELEASE (creating it if needed).
    """
    first_open_release = None

    for tag in _candidate_release_tags():
        if tag not in release_cache:
            rel = _get_or_create_release(headers, repo, tag)
            assets = _list_release_assets(headers, repo, rel["id"])
            release_cache[tag] = {
                "release": rel,
                "assets": {a["name"]: a for a in assets if a.get("name")},
            }

        entry = release_cache[tag]
        if filename in entry["assets"]:
            return entry["release"], entry["assets"][filename]

        if first_open_release is None and len(entry["assets"]) < MAX_ASSETS_PER_RELEASE:
            first_open_release = entry["release"]
            return first_open_release, None

    raise RuntimeError(
        f"All release buckets up to {RELEASE_TAG_PREFIX}-{MAX_RELEASE_BUCKETS} "
        f"reached {MAX_ASSETS_PER_RELEASE} assets."
    )


def upload_to_github_release(
    local_path: str, filename: str, release_cache: dict | None = None
) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return local_path

    if release_cache is None:
        release_cache = {}

    headers = _gh_headers(token)
    release_data, existing_asset = _select_release_for_upload(
        headers, repo, filename, release_cache
    )
    tag = release_data["tag_name"]
    release_id = release_data["id"]

    if existing_asset and existing_asset.get("id"):
        _delete_asset(headers, repo, existing_asset["id"])
        release_cache.get(tag, {}).get("assets", {}).pop(filename, None)

    upload_base = release_data["upload_url"].split("{")[0]
    with open(local_path, "rb") as f:
        payload = f.read()

    up = requests.post(
        f"{upload_base}?name={filename}",
        headers=_gh_headers(token, "image/jpeg"),
        data=payload,
        timeout=30,
    )
    if up.status_code == 422:
        time.sleep(2.0)
        # Re-check in case another asset was created or a bucket hit the cap concurrently.
        release_cache.pop(tag, None)
        release_data, existing_asset = _select_release_for_upload(
            headers, repo, filename, release_cache
        )
        tag = release_data["tag_name"]
        release_id = release_data["id"]
        if existing_asset and existing_asset.get("id"):
            _delete_asset(headers, repo, existing_asset["id"])
            release_cache.get(tag, {}).get("assets", {}).pop(filename, None)
        upload_base = release_data["upload_url"].split("{")[0]
        up = requests.post(
            f"{upload_base}?name={filename}",
            headers=_gh_headers(token, "image/jpeg"),
            data=payload,
            timeout=30,
        )

    if not up.ok:
        raise RuntimeError(
            f"GitHub release upload failed ({up.status_code}) for {filename} "
            f"on {tag}: {up.text[:400]}"
        )

    uploaded_asset = up.json()
    if tag in release_cache:
        release_cache[tag]["assets"][filename] = uploaded_asset
    return uploaded_asset["browser_download_url"]


def process_batch():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    session = new_session()
    release_cache = {}

    by_category = {}
    candidate_docs = list(
        db.collection("products").where("image_status", "==", "pending").stream()
    )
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

            image_url = upload_to_github_release(local_path, filename, release_cache)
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
