import io
import os
from datetime import datetime, timezone

import firebase_admin
import requests
from firebase_admin import credentials, firestore
from PIL import Image
from rembg import new_session, remove

BATCH_LIMIT = 20
OUTPUT_DIR = "cleaned_images"

if not firebase_admin._apps:
    cred = credentials.Certificate("serviceAccountKey.json")
    firebase_admin.initialize_app(cred)

db = firestore.client()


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


def process_batch():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    session = new_session()

    docs = db.collection("products").stream()
    pending_docs = []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("image_status") != "ready" and data.get("source_image_url"):
            pending_docs.append((doc.id, data))
        if len(pending_docs) >= BATCH_LIMIT:
            break

    print(f"Found {len(pending_docs)} pending products for this batch (max {BATCH_LIMIT}).")

    processed = 0
    for doc_id, data in pending_docs:
        src_url = data.get("source_image_url", "")
        try:
            resp = requests.get(src_url, timeout=20)
            resp.raise_for_status()
            clean_jpg = make_white_product_image(resp.content, session)

            local_path = os.path.join(OUTPUT_DIR, f"{doc_id}.jpg")
            with open(local_path, "wb") as f:
                f.write(clean_jpg)

            db.collection("products").document(doc_id).update(
                {
                    "image_url": local_path,
                    "image_status": "ready",
                    "image_updated_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            processed += 1
            print(f"[{processed}/{len(pending_docs)}] Cleaned & updated {doc_id}")
        except Exception as exc:
            print(f"Skipped {doc_id} due to error: {exc}")

    print(f"Batch complete. Total images processed in this run: {processed}")


if __name__ == "__main__":
    process_batch()