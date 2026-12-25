import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, request, send_file, session
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener
from waitress import serve

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env", interpolate=False)
register_heif_opener()
ROOT = (BASE / os.getenv("PHOTO_DIR", "photos")).resolve()
STATE = BASE / "state"
STATE.mkdir(exist_ok=True)
DB = STATE / "gallery.db"


@contextmanager
def db():
    c = sqlite3.connect(DB, timeout=15)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def source(p):
    p = p.lower()
    for k, v in [
        (".thumbnails/", "Миниатюры"),
        ("dcim/camera/", "Камера"),
        ("screenshot", "Скриншоты"),
        ("whatsapp", "WhatsApp"),
        ("telegram", "Telegram"),
        ("viber", "Viber"),
        ("android/data/", "Данные приложений"),
        ("pictures/", "Галерея"),
        ("download/", "Загрузки"),
    ]:
        if k in p:
            return v
    return "Прочее"


def rows():
    if not ROOT.is_dir():
        raise SystemExit("Set PHOTO_DIR to an existing photo directory")
    for file in ROOT.rglob("*"):
        if file.suffix.lower() not in {
            ".jpg",
            ".jpeg",
            ".png",
            ".heic",
            ".heif",
            ".avif",
            ".gif",
            ".webp",
            ".bmp",
            ".tif",
            ".tiff",
        }:
            continue
        if (
            not file.is_file()
            or file.is_symlink()
            or not file.resolve().is_relative_to(ROOT)
            or file.resolve().is_relative_to(STATE)
        ):
            continue
        n = p = file.relative_to(ROOT).as_posix()
        s = file.stat().st_size
        with file.open("rb") as stream:
            h = hashlib.file_digest(stream, "sha256").hexdigest()
        m = re.search(
            r"((?:19|20)\d\d)[-_]?(0[1-9]|1[012])[-_]?([012]\d|3[01])", n.split("/")[-1]
        )
        yield n, p, s, h, source(n), "-".join(m.groups()) if m else "", n.casefold()


def init():
    with db() as c:
        c.executescript("""pragma journal_mode=WAL;
  create table if not exists photos(id integer primary key,name text unique,path text,size integer,sha text,src text,day text,search text,trash integer default 0,reviewed integer default 0,dup integer default 0);
  create index if not exists digest on photos(sha);
  create index if not exists byday on photos(day,id);
  create table if not exists tags(photo integer,tag text,primary key(photo,tag));
  create index if not exists bytag on tags(tag,photo);
  create table if not exists suggestions(sha text,tag text,score real,primary key(sha,tag));
  """)
        c.execute("create table if not exists config(root text)")
        bound = c.execute("select root from config").fetchone()
        if bound and bound[0] != str(ROOT):
            raise ValueError("This index belongs to a different PHOTO_DIR")
        if not bound:
            c.execute("insert into config values(?)", (str(ROOT),))
        c.executemany(
            "insert or ignore into photos(name,path,size,sha,src,day,search) values(?,?,?,?,?,?,?)",
            rows(),
        )
        c.execute(
            "update photos set dup=1 where size>0 and sha in (select sha from photos group by sha having count(*)>1)"
        )
        print(c.execute("select count(*) from photos").fetchone()[0], flush=True)


def clean(v):
    if (
        not isinstance(v, str)
        or not 1 <= len(v.strip()) <= 60
        or v.strip().casefold() == "trash"
    ):
        raise ValueError("invalid tag")
    return v.strip().casefold()


def ingest(file):
    with db() as c, open(file, encoding="utf-8-sig") as f:
        for line in f:
            x = json.loads(line)
            if not c.execute(
                "select 1 from photos where sha=? and size>0", (x["sha256"],)
            ).fetchone():
                raise ValueError("unknown sha256")
            c.execute("delete from suggestions where sha=?", (x["sha256"],))
            for t, v in x["tags"].items():
                if type(v) not in (int, float) or not 0 <= v <= 1:
                    raise ValueError("score")
                c.execute(
                    "insert into suggestions values(?,?,?)", (x["sha256"], clean(t), v)
                )


app = Flask(__name__, static_folder=None)
app.secret_key = os.getenv("SESSION_SECRET", "")
app.config.update(MAX_CONTENT_LENGTH=32768, SESSION_COOKIE_SAMESITE="Strict")
key = os.getenv("GALLERY_KEY", "")
ip = os.getenv("GALLERY_IP", "127.0.0.1")
port = int(os.getenv("GALLERY_PORT", "8787"))


def check_config():
    if len(key) < 20 or len(app.secret_key) < 32 or key == app.secret_key:
        raise SystemExit("Set independent GALLERY_KEY and SESSION_SECRET in .env")
    if not ipaddress.IPv4Address(ip).is_private or ip == "0.0.0.0":
        raise SystemExit("Use loopback or a private LAN address")
    with db() as c:
        if c.execute("select root from config").fetchone()[0] != str(ROOT):
            raise SystemExit("Wrong PHOTO_DIR for this index")


@app.before_request
def guard():
    if request.host not in {f"{i}:{port}" for i in ("localhost", "127.0.0.1", ip)}:
        abort(403)
    addr = ipaddress.ip_address(request.remote_addr)
    if not addr.is_loopback and addr not in ipaddress.ip_network(
        ip + "/24", strict=False
    ):
        abort(403)
    if request.method == "POST" and (
        not request.is_json or request.headers.get("X-Gallery") != "1"
    ):
        abort(403)
    if request.path not in ("/", "/login") and not session.get("ok"):
        abort(401)


@app.after_request
def headers(r):
    r.headers["Cache-Control"] = "private, no-store"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    )
    return r


@app.get("/")
def home():
    return send_file(BASE / "index.html")


@app.post("/login")
def login():
    if not key or not secrets.compare_digest(
        str(request.json.get("key", "")).encode(), key.encode()
    ):
        abort(401)
    session["ok"] = True
    return {"ok": True}


@app.get("/info")
def info():
    with db() as c:
        return {
            "sources": dict(
                c.execute(
                    "select src,count(*) from photos where trash=0 group by src order by 2 desc"
                )
            ),
            "tags": dict(
                c.execute(
                    "select tag,count(*) from tags join photos on id=photo where trash=0 group by tag order by 2 desc"
                )
            ),
            "trash": c.execute("select count(*) from photos where trash=1").fetchone()[
                0
            ],
        }


@app.get("/list")
def listing():
    a = request.args
    mode = a.get("mode", "")
    where = ["trash=?"]
    args = [int(mode == "trash")]
    if mode == "main":
        where += ["src not in ('Миниатюры','Данные приложений') and size>0"]
    if mode == "dups":
        where += ["dup=1"]
    if mode == "todo":
        where += ["reviewed=0"]
    if mode == "ai":
        where += [
            "exists(select 1 from suggestions s where s.sha=photos.sha) and reviewed=0"
        ]
    if a.get("src"):
        where += ["src=?"]
        args += [a["src"]]
    for t in a.getlist("tag")[:12]:
        where += ["id in (select photo from tags where tag=?)"]
        args += [t]
    for w in a.get("q", "").casefold().split()[:6]:
        where += [
            "(instr(search,?) or instr(day,?) or id in(select photo from tags where instr(tag,?)))"
        ]
        args += [w] * 3
    cond = " and ".join(where)
    order = (
        "sha,id"
        if mode == "dups"
        else {
            "old": "day,id",
            "name": "name",
            "size": "size desc,id",
            "new": "day desc,id desc",
        }.get(a.get("sort"), "day desc,id desc")
    )
    with db() as c:
        total = c.execute("select count(*) from photos where " + cond, args).fetchone()[
            0
        ]
        page = max(0, min(int(a.get("page", 0)), max(0, (total - 1) // 48)))
        data = []
        for r in c.execute(
            "select id,name,size,src,day,trash,reviewed,dup,sha from photos where "
            + cond
            + " order by "
            + order
            + " limit 48 offset ?",
            args + [page * 48],
        ):
            d = dict(r)
            d["tags"] = [
                x[0]
                for x in c.execute(
                    "select tag from tags where photo=? order by tag", (r["id"],)
                )
            ]
            d["ai"] = dict(
                c.execute(
                    "select tag,score from suggestions where sha=? order by score desc",
                    (r["sha"],),
                )
            )
            data.append(d)
        return {"items": data, "total": total, "page": page}


@app.post("/edit")
def edit():
    x = request.json
    ids = x.get("ids", [])
    if not 1 <= len(ids) <= 48 or not all(type(i) == int for i in ids):
        abort(400)
    op = x.get("op")
    with db() as c:
        c.execute("begin immediate")
        if op in ("add", "remove"):
            try:
                t = clean(x.get("tag"))
            except ValueError:
                abort(400)
            for i in ids:
                if not c.execute("select 1 from photos where id=?", (i,)).fetchone():
                    abort(400)
                c.execute(
                    "insert or ignore into tags values(?,?)"
                    if op == "add"
                    else "delete from tags where photo=? and tag=?",
                    (i, t),
                )
        elif op in ("trash", "reviewed") and type(x.get("value")) == bool:
            c.executemany(
                "update photos set " + op + "=? where id=?",
                [(x["value"], i) for i in ids],
            )
        else:
            abort(400)
    return {"ok": True}


locks = [threading.Lock() for _ in range(32)]
slots = threading.Semaphore(3)


@app.get("/image/<int:i>/<int:w>")
def image(i, w):
    if w not in (420, 1800):
        abort(404)
    with db() as c:
        r = c.execute("select path,sha,size from photos where id=?", (i,)).fetchone()
    if not r or not r["size"]:
        abort(404)
    path = ROOT / r["path"]
    if not path.resolve().is_relative_to((ROOT).resolve()):
        abort(403)
    cache = STATE / "thumbs" / r["sha"][:2] / (r["sha"] + f"-{w}.jpg")
    with locks[i % 32]:
        if not cache.exists():
            with slots:
                try:
                    with Image.open(path) as im:
                        if im.width * im.height > 90000000:
                            abort(413)
                        im.draft("RGB", (w, w))
                        im.thumbnail((w, w))
                        img = ImageOps.exif_transpose(im).convert("RGB")
                        cache.parent.mkdir(parents=True, exist_ok=True)
                        tmp = cache.with_suffix("." + secrets.token_hex(6))
                        img.save(tmp, "JPEG", quality=86)
                        tmp.replace(cache)
                except (OSError, ValueError, Image.DecompressionBombError):
                    abort(422)
    return send_file(cache, mimetype="image/jpeg")


if __name__ == "__main__":
    if "init" in sys.argv:
        init()
    elif "import" in sys.argv:
        ingest(sys.argv[2])
    else:
        if not DB.exists():
            init()
        check_config()
        serve(
            app,
            listen=" ".join(f"{a}:{port}" for a in {"127.0.0.1", ip}),
            threads=8,
            max_request_body_size=32768,
        )
