import json
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import classify
import gallery as g


class TestGallery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        settings = patch.multiple(
            g,
            ROOT=root / "photos",
            STATE=root / "state",
            DB=root / "state" / "gallery.db",
            key=secrets.token_urlsafe(24),
            port=8787,
            ip="127.0.0.1",
        )
        settings.start()
        self.addCleanup(settings.stop)
        g.STATE.mkdir()
        g.ROOT.mkdir()
        for i in range(2):
            Image.new("RGB", (32, 32), "green").save(g.ROOT / f"{i}.jpg")
        g.app.secret_key = secrets.token_bytes(32)
        g.init()
        g.check_config()
        self.client = g.app.test_client()
        self.url = "http://127.0.0.1:8787"

    def post(self, path, **data):
        return self.client.post(
            path, base_url=self.url, json=data, headers={"X-Gallery": "1"}
        )

    def get(self, path):
        return self.client.get(path, base_url=self.url)

    def test_edit(self):
        self.assertEqual(self.get("/list").status_code, 401)
        self.assertEqual(self.post("/login", key=g.key).status_code, 200)
        self.assertEqual(self.get("/list?mode=dups").json["total"], 2)
        with self.get("/image/1/420") as preview:
            self.assertEqual(preview.status_code, 200)
        self.post("/edit", ids=[1], op="add", tag="семья")
        self.post("/edit", ids=[1], op="trash", value=True)
        self.assertEqual(self.get("/list?tag=семья").json["total"], 0)
        self.assertEqual(self.get("/list?mode=trash").json["total"], 1)
        self.post("/edit", ids=[1], op="trash", value=False)
        self.assertEqual(self.get("/list?tag=семья").json["total"], 1)
        self.assertEqual(len(list(g.ROOT.glob("*.jpg"))), 2)

    def test_local_model(self):
        with (
            patch.dict("os.environ", {"MODEL_ID": "test"}),
            patch("classify.http.client.HTTPConnection") as http,
        ):
            response = http.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(
                {"choices": [{"message": {"content": '{"tags":{"уточнить":0.92}}'}}]}
            ).encode()
            classify.run(2)
            http.assert_called_once()
            self.assertEqual(http.call_args.args[0], "127.0.0.1")
        g.ingest(g.STATE / "predictions.jsonl")
        with g.db() as c:
            self.assertEqual(
                c.execute("select count(*) from suggestions").fetchone()[0], 1
            )
            self.assertEqual(c.execute("select count(*) from tags").fetchone()[0], 0)

    def test_reject(self):
        for bad in [
            {"trash": 1},
            {"работа": True},
            {"личное": 2},
            {"работа": 0.8, "личное": 0.5},
            {"личное": 0.8, "unknown": 1},
        ]:
            with self.assertRaises(ValueError):
                classify.validate(json.dumps({"tags": bad}))
