# -*- coding: utf-8 -*-
"""T6 朋友圈日轮值门禁 (--roster) 单测。

- roster_holder 纯函数确定性映射
- 非轮值者 --free --roster：打印 [roster] 并 exit 0，且在 setup_ga/HTTP 之前拦截
- --force 穿透门禁；轮值者照常放行；--roster 单独用于 --interact/--cross/裸跑不影响
不触碰正式库、不调用真实 LLM/HTTP。
"""
import datetime
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OPS_DIR = ROOT / "ops"
if str(OPS_DIR) not in sys.path:
    sys.path.insert(0, str(OPS_DIR))

import gen_moment  # noqa: E402


class _FakeDate(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 12, 26)  # day 360 -> xiazhou


class _FakeDatetime:
    date = _FakeDate


@pytest.fixture
def fake_today_20261226(monkeypatch):
    monkeypatch.setattr(gen_moment, "datetime", _FakeDatetime)


def _forbid_http(*_args, **_kwargs):
    raise AssertionError("roster 拦截路径不应触发 setup_ga / HTTP 请求")


@pytest.mark.parametrize("day,expected", [
    (0, "xiazhou"),
    (1, "shenxinghui"),
    (4, "qinche"),
    (5, "xiazhou"),
    (361, "shenxinghui"),
])
def test_roster_holder(day, expected):
    assert gen_moment.roster_holder(day) == expected


def test_roster_skip_free_no_http(monkeypatch, capsys, fake_today_20261226):
    monkeypatch.setattr(gen_moment, "setup_ga", _forbid_http)
    monkeypatch.setattr(gen_moment, "actor_id_of", _forbid_http)
    monkeypatch.setattr(gen_moment, "api", _forbid_http)
    monkeypatch.setattr(sys, "argv",
                        ["gen_moment.py", "--actor", "qinche", "--free", "--roster"])
    with pytest.raises(SystemExit) as ei:
        gen_moment.main()
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "[roster] 2026-12-26 轮值=xiazhou, 非qinche, 跳过free" in out


def test_roster_skip_npc_comment(monkeypatch, capsys, fake_today_20261226):
    monkeypatch.setattr(gen_moment, "setup_ga", _forbid_http)
    monkeypatch.setattr(gen_moment, "actor_id_of", _forbid_http)
    monkeypatch.setattr(sys, "argv",
                        ["gen_moment.py", "--actor", "qinche", "--npc-comment", "--roster"])
    with pytest.raises(SystemExit) as ei:
        gen_moment.main()
    assert ei.value.code == 0
    assert "[roster] 2026-12-26 轮值=xiazhou, 非qinche, 跳过npc-comment" in capsys.readouterr().out


def test_roster_force_bypasses_gate(monkeypatch, capsys, fake_today_20261226):
    monkeypatch.setattr(gen_moment, "setup_ga", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(gen_moment, "actor_id_of", lambda api, actor: 1)
    called = {}

    def fake_run_post(args, llmcore, char_config, persona):
        called["actor"] = args.actor
        return 0

    monkeypatch.setattr(gen_moment, "run_post", fake_run_post)
    monkeypatch.setattr(sys, "argv",
                        ["gen_moment.py", "--actor", "qinche", "--free", "--roster", "--force"])
    assert gen_moment.main() == 0
    assert "[roster]" not in capsys.readouterr().out
    assert called == {"actor": "qinche"}


def test_roster_allows_holder(monkeypatch, capsys, fake_today_20261226):
    monkeypatch.setattr(gen_moment, "setup_ga", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(gen_moment, "actor_id_of", lambda api, actor: 1)
    called = {}

    def fake_run_post(args, llmcore, char_config, persona):
        called["actor"] = args.actor
        return 0

    monkeypatch.setattr(gen_moment, "run_post", fake_run_post)
    monkeypatch.setattr(sys, "argv",
                        ["gen_moment.py", "--actor", "xiazhou", "--free", "--roster"])
    assert gen_moment.main() == 0
    assert "[roster]" not in capsys.readouterr().out
    assert called == {"actor": "xiazhou"}


@pytest.mark.parametrize("extra", [
    ["--interact"],
    ["--cross"],
    [],
])
def test_roster_ignores_non_free_modes(monkeypatch, capsys, fake_today_20261226, extra):
    monkeypatch.setattr(gen_moment, "setup_ga", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(gen_moment, "actor_id_of", lambda api, actor: 1)
    called = {}

    def fake_runner(name):
        def _run(*a, **k):
            called["mode"] = name
            return 0
        return _run

    monkeypatch.setattr(gen_moment, "run_interact", fake_runner("interact"))
    monkeypatch.setattr(gen_moment, "run_cross", fake_runner("cross"))
    monkeypatch.setattr(gen_moment, "run_post", fake_runner("post"))
    monkeypatch.setattr(sys, "argv",
                        ["gen_moment.py", "--actor", "qinche", "--roster"] + extra)
    assert gen_moment.main() == 0
    assert "[roster]" not in capsys.readouterr().out
    expected = "interact" if "--interact" in extra else ("cross" if "--cross" in extra else "post")
    assert called == {"mode": expected}


# ── 1226补丁: pick_cross_target 互评候选"优先未评过" ──

def _p(pid, actor, commenters):
    return {"id": pid, "actor_id": actor, "content": f"c{pid}",
            "comments": [{"actor_id": c} for c in commenters]}


def test_pick_prefers_fresh_in_top5():
    # top5里只有帖1未被秦彻(5)评过 → 必选帖1(旧行为可能抽中已评的2-5然后空手跳过)
    posts = [_p(1, 1, [6]), _p(2, 1, [5]), _p(3, 1, [5]), _p(4, 1, [5]), _p(5, 1, [5])]
    t, why = gen_moment.pick_cross_target(posts, 5)
    assert t is not None and t["id"] == 1, f"got {t} {why}"


def test_pick_falls_back_beyond_top5():
    # 前5条全评过 → 扩大到第6条未评的
    posts = [_p(i, 1, [5]) for i in range(1, 6)] + [_p(6, 2, [])]
    t, _ = gen_moment.pick_cross_target(posts, 5)
    assert t is not None and t["id"] == 6


def test_pick_all_commented_skips():
    posts = [_p(i, 1, [5]) for i in range(1, 11)]
    t, why = gen_moment.pick_cross_target(posts, 5)
    assert t is None and "已评" in why


def test_pick_excludes_self_and_npc():
    # 自己(5)和NPC(6)的圈不进候选
    posts = [_p(1, 5, []), _p(2, 6, []), _p(3, 1, [])]
    t, _ = gen_moment.pick_cross_target(posts, 5)
    assert t is not None and t["id"] == 3


def test_pick_no_candidates():
    posts = [_p(1, 5, []), _p(2, 6, [])]
    t, why = gen_moment.pick_cross_target(posts, 5)
    assert t is None and "没有别人的圈" in why


def test_pick_comments_none_robust():
    # comments字段为None不炸
    posts = [{"id": 1, "actor_id": 1, "content": "x", "comments": None}]
    t, _ = gen_moment.pick_cross_target(posts, 5)
    assert t is not None and t["id"] == 1
