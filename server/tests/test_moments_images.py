# -*- coding: utf-8 -*-
"""T1 朋友圈图片字段单测：tmp db + create_app(db_path=...)，不碰正式库/正式 assets。

覆盖：POST 带 images → GET 校验 images_json；DELETE → 对应图片文件被 unlink；
非法 images 校验拒绝。
"""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import config, db as dbm  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    web_root = tmp_path / "web"
    moments_dir = web_root / "assets" / "moments"
    moments_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "WEB_ROOT", web_root)

    db_path = tmp_path / "test.db"
    with TestClient(create_app(db_path=str(db_path))) as client:
        conn = dbm.connect(db_path)
        try:
            master_id = conn.execute(
                "INSERT INTO actors(name,type) VALUES (?,?)", ("小墨", "master")
            ).lastrowid
            char_id = conn.execute(
                "INSERT INTO actors(name,type) VALUES (?,?)", ("夏以昼", "character")
            ).lastrowid
            conn.commit()
        finally:
            conn.close()
        yield {
            "client": client,
            "db_path": db_path,
            "moments_dir": moments_dir,
            "master_id": master_id,
            "char_id": char_id,
        }


def test_post_with_images_get_and_delete_unlinks(env):
    img = env["moments_dir"] / "mnt_test.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nt1-test")
    rel = "assets/moments/mnt_test.png"

    r = env["client"].post("/api/posts", json={
        "actor_id": env["master_id"],
        "content": "[T1单测]带图朋友圈",
        "images": [rel],
        "gen_task_id": "t1_unit",
    })
    assert r.status_code == 201, r.text
    post = r.json()
    pid = post["id"]
    assert json.loads(post["images_json"]) == [rel]

    # GET 列表返回 images_json（SELECT p.*），原样透传
    g = env["client"].get("/api/posts?limit=1")
    assert g.status_code == 200, g.text
    got = g.json()["posts"][0]
    assert got["id"] == pid and json.loads(got["images_json"]) == [rel]

    assert img.exists()
    d = env["client"].delete(f"/api/posts/{pid}")
    assert d.status_code == 200, d.text
    assert not img.exists(), "DELETE 后图片文件应被 unlink"
    assert env["client"].get(f"/api/posts/{pid}").status_code == 404

    conn = dbm.connect(env["db_path"])
    try:
        n = conn.execute("SELECT COUNT(*) FROM posts WHERE id=?", (pid,)).fetchone()[0]
    finally:
        conn.close()
    assert n == 0


def test_delete_missing_image_file_ignored(env):
    rel = "assets/moments/mnt_missing.png"
    r = env["client"].post("/api/posts", json={
        "actor_id": env["master_id"], "content": "[T1单测]文件不存在",
        "images": [rel],
    })
    assert r.status_code == 201, r.text
    d = env["client"].delete(f"/api/posts/{r.json()['id']}")
    assert d.status_code == 200, d.text


def test_images_default_and_max_nine(env):
    r = env["client"].post("/api/posts", json={
        "actor_id": env["char_id"], "content": "[T1单测]无图圈"})
    assert r.status_code == 201 and json.loads(r.json()["images_json"]) == [], r.text

    imgs = [f"assets/moments/mnt_x_{i}.png" for i in range(1, 10)]
    r2 = env["client"].post("/api/posts", json={
        "actor_id": env["char_id"], "content": "[T1单测]九图圈", "images": imgs})
    assert r2.status_code == 201, r2.text
    assert json.loads(r2.json()["images_json"]) == imgs


@pytest.mark.parametrize("images", [
    ["assets/moments/x.png"] * 10,                 # 超过 9 张
    ["assets/moments/" + "a" * 110 + ".png"],      # 单条超过 120 字符
    ["assets/moments/../secret.png"],              # 含 ..
    ["/assets/moments/x.png"],                     # 以 / 开头
    ["assets/other/x.png"],                        # 非 assets/moments/ 前缀
])
def test_invalid_images_rejected(env, images):
    r = env["client"].post("/api/posts", json={
        "actor_id": env["master_id"],
        "content": "[T1单测]非法图片",
        "images": images,
    })
    assert r.status_code in (400, 422), r.text
    assert r.json().get("detail"), r.text


@pytest.mark.parametrize("bad", [
    "assets/moments/a%2eb.png",       # T5: URL 编码绕过
    "assets/moments/a\\b.png",        # T5: 反斜杠
])
def test_images_encoded_path_rejected(env, bad):
    r = env["client"].post("/api/posts", json={
        "actor_id": env["master_id"],
        "content": "[T5单测]编码/反斜杠路径",
        "images": [bad],
    })
    assert r.status_code == 422, r.text
    assert r.json().get("detail"), r.text
