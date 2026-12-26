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
