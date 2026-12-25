"""Run a local vision model on a bounded batch. No automatic edits."""

import argparse
import base64
import hashlib
import http.client
import io
import json
import os

from PIL import Image, ImageOps

import gallery as g

PURPOSE = {"личное", "работа", "смешанное", "уточнить"}
ALLOWED = PURPOSE | {
    "семья",
    "дети",
    "портрет",
    "поездка",
    "прогулка",
    "пляж",
    "природа",
    "цветы",
    "еда",
    "интерьер",
    "мероприятие",
    "товар",
    "косметика",
    "документ",
    "чек",
    "переписка",
    "объявление",
    "афиша",
    "перевод",
    "иллюстрация",
    "размыто",
    "пересмотреть",
}


def validate(raw):
    data = json.loads(raw)
    if (
        type(data) is not dict
        or set(data) != {"tags"}
        or type(data["tags"]) is not dict
    ):
        raise ValueError("Expected tags")
    tags = data["tags"]
    if len(tags) > 6 or set(tags) - ALLOWED or len(PURPOSE.intersection(tags)) != 1:
        raise ValueError("Invalid taxonomy")
    if any(type(s) not in (int, float) or not 0 <= s <= 1 for s in tags.values()):
        raise ValueError("Invalid score")
    return tags


def predict(file, expected):
    model = os.environ.get("MODEL_ID")
    if not model:
        raise ValueError("Set MODEL_ID")
    with file.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != expected:
            raise ValueError("File changed")
        src.seek(0)
        with Image.open(src) as im:
            im.draft("RGB", (1024, 1024))
            im.thumbnail((1024, 1024))
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            rgb.info.clear()
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=88)
    uri = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    prompt = (g.BASE / "PROMPT.md").read_text(encoding="utf-8-sig")
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 350,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Предложи теги для этого кадра."},
                    {"type": "image_url", "image_url": {"url": uri}},
                ],
            },
        ],
    }
    headers = {"Content-Type": "application/json"}
    if token := os.getenv("MODEL_API_KEY"):
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection(
        "127.0.0.1", int(os.getenv("MODEL_PORT", "1234")), timeout=180
    )
    try:
        conn.request("POST", "/v1/chat/completions", json.dumps(body), headers)
        r = conn.getresponse()
        if r.status != 200:
            raise RuntimeError(f"Local model HTTP {r.status}")
        return validate(json.loads(r.read(1048576))["choices"][0]["message"]["content"])
    finally:
        conn.close()


def run(limit):
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be 1..1000")
    with g.db() as c:
        if c.execute("select root from config").fetchone()[0] != str(g.ROOT):
            raise ValueError("Wrong PHOTO_DIR")
        rows = c.execute(
            """select sha,min(path) as path from photos where size>0 and trash=0 and reviewed=0
   and src not in ('Миниатюры','Данные приложений')
   and not exists(select 1 from suggestions where suggestions.sha=photos.sha)
   group by sha order by random() limit ?""",
            (limit,),
        ).fetchall()
    if not rows:
        print("No pending photos")
        return
    dest = g.STATE / "predictions.jsonl"
    with dest.open("x", encoding="utf8") as out:
        for i, r in enumerate(rows, 1):
            path = (g.ROOT / r["path"]).resolve()
            if not path.is_relative_to(g.ROOT):
                raise ValueError("Outside archive")
            tags = predict(path, r["sha"])
            print(
                json.dumps({"sha256": r["sha"], "tags": tags}, ensure_ascii=False),
                file=out,
                flush=True,
            )
            print(f"{i}/{len(rows)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=1)
    run(parser.parse_args().limit)
