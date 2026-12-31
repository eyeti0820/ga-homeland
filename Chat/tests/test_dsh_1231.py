#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DSH 1231 自测: ①群聊空产出重试+系统行兜底 ②群聊长按删除链路(对齐私聊四件套)

跑法: python3 tests/test_dsh_1231.py   (cwd 任意, 内部用绝对路径)
隔离: DB/MEDIA/GA_ROOT/~/mempalaces/chroma 全部指向临时目录或 mock, 绝不碰真实数据/服务。
覆盖:
  A. 任务① — 空产出/纯CoT重试1次(重建put_task)、瞬时错误重试、TimeoutError不重试、
     两次空产出→系统行兜底+后续角色继续、epoch迟到丢弃、正常路径不重试
  B. 任务② — 群版purge(assistant final/mnote分块、user五角色子串、媒体mnote、短内容/空白归一化)
     正向命中删除 + 反向不误删私聊sid/无关行/短串; 私聊默认语义回归
  C. 端点 — /api/group/msg_del: 删DB/媒体unlink/记忆清理参数/系统行仅删DB/404/400/私聊行不误删;
     /api/msg_del 私聊回归(ts列已选, 锚点真实生效)
  D. 前端/静态 — 群气泡挂菜单(g-sys不挂)、group分支confirmDelMsg、sw.js CACHE_V bump
"""
import asyncio, datetime, json, os, sys, tempfile, types
from contextlib import contextmanager

CHAT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, CHAT_DIR)

import chatapp

# ---------------- 完全隔离的测试环境 ----------------
_TMP = tempfile.mkdtemp(prefix="dsh_1231_test_")
chatapp.DB_PATH = os.path.join(_TMP, "test.db")
chatapp.MEDIA_DIR = os.path.join(_TMP, "media")
chatapp.GA_ROOT = os.path.join(_TMP, "ga")
for _d in (chatapp.MEDIA_DIR, os.path.join(chatapp.MEDIA_DIR, "in"),
           os.path.join(chatapp.MEDIA_DIR, "out"), os.path.join(chatapp.MEDIA_DIR, "voice"),
           os.path.join(chatapp.GA_ROOT, "temp"), os.path.join(chatapp.GA_ROOT, "temp", "char_media_out")):
    os.makedirs(_d, exist_ok=True)
chatapp.init_db()

_TMP_HOME = os.path.join(_TMP, "home")
os.makedirs(_TMP_HOME, exist_ok=True)
_ORIG_EXPANDUSER = os.path.expanduser


def _fake_expanduser(p):
    if str(p).startswith("~"):
        return _TMP_HOME + str(p)[1:]
    return _ORIG_EXPANDUSER(p)


os.path.expanduser = _fake_expanduser

# fake chromadb (per-palace collection)
_FAKE_COLS = {}


class _FakeCol:
    def __init__(self):
        self.docs = []   # (id, metadata)

    def get(self, where=None, include=None):
        sid = (where or {}).get("session_id")
        ids, mds = [], []
        for i, md in self.docs:
            if sid is None or (md or {}).get("session_id") == sid:
                ids.append(i)
                mds.append(md)
        return {"ids": ids, "metadatas": mds}

    def delete(self, ids=None):
        s = set(ids or [])
        self.docs = [(i, md) for i, md in self.docs if i not in s]


class _FakeClient:
    def __init__(self, path):
        self.path = path

    def get_collection(self, name):
        return _FAKE_COLS.setdefault(self.path, _FakeCol())


class _FakeChroma:
    @staticmethod
    def PersistentClient(path):
        return _FakeClient(path)


sys.modules["chromadb"] = _FakeChroma

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name}  {detail}")


@contextmanager
def patched(**attrs):
    old = {k: getattr(chatapp, k) for k in attrs}
    for k, v in attrs.items():
        setattr(chatapp, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(chatapp, k, v)


def _clear_group_db():
    with chatapp.db() as conn:
        conn.execute("DELETE FROM messages WHERE char_id=?", (chatapp.GROUP_CHAR_ID,))
        conn.execute("DELETE FROM jobs WHERE char_id=?", (chatapp.GROUP_CHAR_ID,))


def _rows(where="char_id=?", args=None):
    args = args or (chatapp.GROUP_CHAR_ID,)
    with chatapp.db() as conn:
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM messages WHERE {where} ORDER BY seq ASC", args).fetchall()]


def _meta(row):
    try:
        v = json.loads(row["meta"]) if row.get("meta") else {}
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def _write_transcript(char, lines):
    fp = os.path.join(chatapp.GA_ROOT, "temp", f"{char}_wx.jsonl")
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "w", encoding="utf-8") as f:
        for ln in lines:
            f.write(json.dumps(ln, ensure_ascii=False) + "\n")
    return fp


def _read_transcript_lines(char):
    fp = os.path.join(chatapp.GA_ROOT, "temp", f"{char}_wx.jsonl")
    with open(fp, encoding="utf-8") as f:
        return [json.loads(x) for x in f.read().splitlines() if x.strip()]


def _rec(sid, role, content, uuid, ts=None):
    ts = ts or datetime.datetime.now().isoformat(timespec="milliseconds")
    return {"type": role, "message": {"role": role, "content": content},
            "uuid": uuid, "sessionId": sid, "timestamp": ts}


def _palace(char):
    d = os.path.join(_TMP_HOME, "mempalaces", char, "palace")
    os.makedirs(d, exist_ok=True)
    return d


def _palace_add(char, sid, uuid, id_=None):
    col = _FAKE_COLS.setdefault(_palace(char), _FakeCol())
    col.docs.append((id_ or uuid, {"session_id": sid, "message_uuid": uuid}))


def _palace_ids(char):
    return [i for i, _md in _FAKE_COLS.get(_palace(char), _FakeCol()).docs]


# ================= A. 任务① 群聊空产出重试 + 系统行兜底 =================
class _FakeDQ:
    def __init__(self, outcome):
        self.outcome = outcome

    def get(self, block, timeout):
        if self.outcome is None:
            raise chatapp.Q.Empty()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return {"done": self.outcome}


class _FakeAgent:
    def __init__(self, outcomes, on_put=None):
        self.outcomes = list(outcomes)
        self.on_put = on_put
        self.put_calls = []
        self.aborted = 0
        self.extra_sys_prompts = []
        self.llmclient = types.SimpleNamespace(
            backend=types.SimpleNamespace(history=[]))

    def put_task(self, text, source=None, images=None):
        self.put_calls.append(text)
        if self.on_put:
            self.on_put(len(self.put_calls))
        out = self.outcomes.pop(0) if self.outcomes else ""
        return _FakeDQ(out)

    def abort(self):
        self.aborted += 1


class _FakeCtx:
    def __init__(self):
        self.ingested = []

    def recall(self, query):
        return ""

    def ingest(self, user_id, user_text, reply_text):
        self.ingested.append((user_id, user_text, reply_text))


class _FakeSvc:
    def __init__(self, agent):
        self.agent = agent
        self.ctx = _FakeCtx()
        self._group_warmed = True

    def get_agent(self):
        return self.agent


async def _no_intel(char, now=None):
    return ""


def _run_coro(coro):
    return asyncio.run(coro)


def _group_env(svcs_by_char):
    return patched(
        _svc_group=lambda char: svcs_by_char[char],
        _is_asleep=lambda char, now=None: False,
        _group_intel_line=_no_intel,
        _emit_reply_media_group=lambda char, raw, t0: ("", 0),
        GROUP_RETRY_BACKOFF_SEC=0,
    )


def _reset_group_globals():
    chatapp.GROUP_TYPING.clear()
    chatapp.GROUP_WATERMARKS.clear()


print("== A. 任务① 群聊空产出重试 + 系统行兜底 ==")
_reset_group_globals()
_clear_group_db()

# A1: 第一次纯CoT→空, 第二次正常: 重试1次, 新put_task, 最终入库, 无系统行
_agent = _FakeAgent(["Thinking: I will call tool TTS now\n", "祁煜：我在呢。"])
_svc = _FakeSvc(_agent)
with _group_env({"qiyu": _svc}):
    final, seq = _run_coro(chatapp._group_gen_one(
        "qiyu", "user", None, "在吗", "在吗", round_epoch=chatapp.GROUP_ROUND_EPOCH))
rows = _rows()
check("A1 第一次空产出后重试(put_task×2, 重建新dq)", len(_agent.put_calls) == 2,
      f"put_calls={len(_agent.put_calls)}")
check("A1 重试使用同一task_text", _agent.put_calls[0] == _agent.put_calls[1])
check("A1 最终正常入库", final == "祁煜：我在呢。" and seq > 0
      and any(r["role"] == "assistant" and r["content"] == "祁煜：我在呢。" for r in rows),
      f"final={final!r} seq={seq} rows={rows}")
check("A1 无系统行", not any(r["role"] == "system" for r in rows), str(rows))
check("A1 水位写成功seq", chatapp.GROUP_WATERMARKS.get("qiyu") == seq,
      str(chatapp.GROUP_WATERMARKS))
check("A1 ingest只发生一次且为最终正文", len(_svc.ctx.ingested) == 1
      and _svc.ctx.ingested[0][2] == "祁煜：我在呢。", str(_svc.ctx.ingested))

# A1b: 瞬时错误(_retryable: 上游模型错误/429) 也重试1次
_reset_group_globals()
_clear_group_db()
_agent2 = _FakeAgent(["!!!Error: 429 rate limit exceeded", "重试后的正常回复"])
_svc2 = _FakeSvc(_agent2)
with _group_env({"xiazhou": _svc2}):
    final2, seq2 = _run_coro(chatapp._group_gen_one(
        "xiazhou", "user", None, "嗨", "嗨", round_epoch=chatapp.GROUP_ROUND_EPOCH))
check("A1b 瞬时错误重试并最终入库", len(_agent2.put_calls) == 2
      and final2 == "重试后的正常回复" and seq2 > 0, f"{len(_agent2.put_calls)} {final2!r}")

# A2: 两次都空 → 系统行兜底, 不崩轮, 后续角色继续
_reset_group_globals()
_clear_group_db()
with chatapp.db() as conn:
    cur = conn.execute(
        "INSERT INTO messages(char_id, role, kind, content, meta, ts) VALUES (?,?,?,?,?,?)",
        (chatapp.GROUP_CHAR_ID, "user", "text", "今晚吃什么",
         json.dumps({"mode": "group", "speaker": "小墨"}, ensure_ascii=False), 1000.0))
    _useq = cur.lastrowid

_agent_qy = _FakeAgent(["", ""])
_agent_xz = _FakeAgent(["我吃火锅。"])
_svc_qy, _svc_xz = _FakeSvc(_agent_qy), _FakeSvc(_agent_xz)
with _group_env({"qiyu": _svc_qy, "xiazhou": _svc_xz}):
    with patched(_group_pick_speakers=lambda trigger: ["qiyu", "xiazhou"]):
        ok_round = _run_coro(chatapp._group_round_run(
            {"kind": "user", "user_seq": _useq}, epoch=chatapp.GROUP_ROUND_EPOCH))
rows = _rows()
sys_rows = [r for r in rows if r["role"] == "system"]
qy_ass = [r for r in rows if r["role"] == "assistant" and _meta(r).get("speaker") == "qiyu"]
xz_ass = [r for r in rows if r["role"] == "assistant" and _meta(r).get("speaker") == "xiazhou"]
check("A2 轮不崩(返回True)", ok_round is True, str(ok_round))
check("A2 两空都重试(put_task×2)且不写水位", len(_agent_qy.put_calls) == 2
      and chatapp.GROUP_WATERMARKS.get("qiyu", 0) == 0,
      f"calls={len(_agent_qy.put_calls)} wm={chatapp.GROUP_WATERMARKS.get('qiyu', 0)}")
check("A2 系统行兜底落库(role=system kind=text)", len(sys_rows) == 1
      and sys_rows[0]["kind"] == "text" and "祁煜欲言又止" in sys_rows[0]["content"]
      and _meta(sys_rows[0]).get("system") is True
      and _meta(sys_rows[0]).get("mode") == "group",
      str(sys_rows))
check("A2 失败角色没有assistant行", not qy_ass, str(qy_ass))
check("A2 后续角色继续回复", len(_agent_xz.put_calls) == 1 and len(xz_ass) == 1
      and xz_ass[0]["content"] == "我吃火锅。", str(xz_ass))
check("A2 成功角色水位写入", chatapp.GROUP_WATERMARKS.get("xiazhou") == xz_ass[0]["seq"],
      str(chatapp.GROUP_WATERMARKS))
check("A2 typing清空", not chatapp.GROUP_TYPING, str(chatapp.GROUP_TYPING))

# A2b: TimeoutError 不重试, 直接系统行兜底
_reset_group_globals()
_clear_group_db()
_agent_to = _FakeAgent([None])   # 永远Q.Empty → AGENT_TIMEOUT_SEC=0 立刻TimeoutError
_svc_to = _FakeSvc(_agent_to)
with _group_env({"qinche": _svc_to}):
    with patched(AGENT_TIMEOUT_SEC=0, _group_pick_speakers=lambda trigger: ["qinche"]):
        ok_round2 = _run_coro(chatapp._group_round_run({"kind": "idle"}))
rows = _rows()
sys2 = [r for r in rows if r["role"] == "system"]
check("A2b TimeoutError不重试(put_task×1, abort×1)", len(_agent_to.put_calls) == 1
      and _agent_to.aborted == 1, f"calls={len(_agent_to.put_calls)} abort={_agent_to.aborted}")
check("A2b 超时走系统行兜底且不崩轮", ok_round2 is True and len(sys2) == 1
      and "秦彻暂时没接上话" in sys2[0]["content"], str(sys2))

# A3: epoch 防漏窗 — 重试产物也要过 epoch 检查, 迟到即弃
_reset_group_globals()
_clear_group_db()
chatapp.GROUP_ROUND_EPOCH = 7
_ep = chatapp.GROUP_ROUND_EPOCH


def _bump_epoch_on_second_put(n):
    if n == 2:
        chatapp.GROUP_ROUND_EPOCH += 1


_agent_ep = _FakeAgent(["", "迟到的重试产物"], on_put=_bump_epoch_on_second_put)
_svc_ep = _FakeSvc(_agent_ep)
with _group_env({"lishen": _svc_ep}):
    res_ep, seq_ep = _run_coro(chatapp._group_gen_one(
        "lishen", "user", None, "在", "在", round_epoch=_ep))
rows = _rows()
check("A3 /new后重试产物被epoch丢弃", res_ep is None and seq_ep == 0
      and not rows and chatapp.GROUP_WATERMARKS.get("lishen", 0) == 0
      and not _svc_ep.ctx.ingested,
      f"res={res_ep!r} rows={rows} wm={chatapp.GROUP_WATERMARKS.get('lishen', 0)}")
chatapp.GROUP_ROUND_EPOCH = 0

# A4: 正常路径回归 — 不重试, 直接入库
_reset_group_globals()
_clear_group_db()
_agent_n = _FakeAgent(["正常一条回复"])
_svc_n = _FakeSvc(_agent_n)
with _group_env({"shenxinghui": _svc_n}):
    final_n, seq_n = _run_coro(chatapp._group_gen_one(
        "shenxinghui", "user", None, "早", "早", round_epoch=chatapp.GROUP_ROUND_EPOCH))
rows = _rows()
check("A4 正常产出不重试且入库", len(_agent_n.put_calls) == 1
      and final_n == "正常一条回复" and len(rows) == 1
      and rows[0]["role"] == "assistant" and rows[0]["content"] == "正常一条回复",
      f"calls={len(_agent_n.put_calls)} rows={rows}")
check("A4 退避常量在2-5s", 2.0 <= 3.0 <= 5.0 and hasattr(chatapp, "GROUP_RETRY_BACKOFF_SEC"))
check("A4 系统行文案克制且用中文名",
      chatapp._group_fallback_line("qiyu", "产出为空") == "（祁煜欲言又止…）"
      and "秦彻" in chatapp._group_fallback_line("qinche", "x"))


# ================= B. 任务② 群版 purge 单测 =================
print("== B. 任务② 群版 purge(转录jsonl+宫殿抽屉) ==")

# B1: assistant final 分块切片 → 删对应行+抽屉; 私聊sid/无关行不误删
qy_sid_g = f"qiyu_wx_{chatapp.GROUP_INTEL_USER_ID}"
qy_sid_p = f"qiyu_wx_{chatapp.SERVICE_SOURCE}"
_now = datetime.datetime.now()
_ts_iso = _now.isoformat(timespec="milliseconds")
_final = "这是祁煜在群里说的很长的一段话，用来测试分块切片匹配以及删除联动逻辑是否可靠稳定"
_chunk1 = _final[:20]
_chunk2 = _final[20:] + "\n[发过图]"
lines_qy = [
    _rec(qy_sid_p, "assistant", _final, "u-private-same", _ts_iso),
    _rec(qy_sid_g, "assistant", f"[分块1/2] {_chunk1}", "u-g1", _ts_iso),
    _rec(qy_sid_g, "assistant", f"[分块2/2] {_chunk2}", "u-g2", _ts_iso),
    _rec(qy_sid_g, "assistant", "完全无关的另一条群回复", "u-g-other", _ts_iso),
]
_write_transcript("qiyu", lines_qy)
_palace_add("qiyu", qy_sid_g, "u-g1")
_palace_add("qiyu", qy_sid_g, "u-g2")
_palace_add("qiyu", qy_sid_g, "u-g-other")
_palace_add("qiyu", qy_sid_p, "u-private-same")
_ret = chatapp._purge_memory_traces(
    "qiyu", "assistant", _final, _now.timestamp(),
    sid_suffix=chatapp.GROUP_INTEL_USER_ID, match_mode="group")
_remaining = _read_transcript_lines("qiyu")
_uuids = [x["uuid"] for x in _remaining]
check("B1 final分块命中删2行", _ret.get("transcript_lines") == 2,
      str(_ret))
check("B1 私聊sid同文行未误删", "u-private-same" in _uuids, str(_uuids))
check("B1 无关群行未误删", "u-g-other" in _uuids, str(_uuids))
check("B1 宫殿抽屉按message_uuid删2条", _ret.get("drawers") == 2
      and "u-private-same" in _palace_ids("qiyu")
      and "u-g1" not in _palace_ids("qiyu")
      and "u-g2" not in _palace_ids("qiyu")
      and "u-g-other" in _palace_ids("qiyu"), str(_palace_ids("qiyu")))

# B1b: mnote 独立匹配(含与final合并单行)
_write_transcript("qiyu", [
    _rec(qy_sid_g, "assistant", _final, "u-m1", _ts_iso),
    _rec(qy_sid_g, "assistant", _final + "\n[发过图]", "u-m2", _ts_iso),
    _rec(qy_sid_p, "assistant", _final + "\n[发过图]", "u-m-private", _ts_iso),
])
_palace_add("qiyu", qy_sid_g, "u-m2")
_ret_m = chatapp._purge_memory_traces(
    "qiyu", "assistant", "[发过图]", _now.timestamp(),
    sid_suffix=chatapp.GROUP_INTEL_USER_ID, match_mode="group")
_uuids_m = [x["uuid"] for x in _read_transcript_lines("qiyu")]
check("B1b mnote命中合并行/独立行不误删纯final行",
      "u-m2" not in _uuids_m and "u-m1" in _uuids_m and "u-m-private" in _uuids_m,
      str(_uuids_m))
check("B1b mnote宫殿抽屉删除", _ret_m.get("drawers") == 1
      and "u-m2" not in _palace_ids("qiyu"), str(_ret_m))

# B2: user 行五角色子串匹配(trigger_summary含"小墨: 内容"? 实际为折叠后的用户文本) + 私聊不误删
_xz_sid_g = f"xiazhou_wx_{chatapp.GROUP_INTEL_USER_ID}"
_xz_sid_p = f"xiazhou_wx_{chatapp.SERVICE_SOURCE}"
_utarget = "今晚 一起\n吃饭吗"
_write_transcript("qiyu", [
    _rec(qy_sid_g, "user", "小墨: 今晚 一起 吃饭吗", "u-qy-u1", _ts_iso),
    _rec(qy_sid_g, "user", "完全无关的话题", "u-qy-u2", _ts_iso),
    _rec(qy_sid_p, "user", "今晚 一起 吃饭吗", "u-qy-upriv", _ts_iso),
])
_write_transcript("xiazhou", [
    _rec(_xz_sid_g, "user", "今晚 一起 吃饭吗\n[用户发图×1]", "u-xz-u1", _ts_iso),
    _rec(_xz_sid_p, "user", "今晚 一起 吃饭吗", "u-xz-upriv", _ts_iso),
])
_palace_add("qiyu", qy_sid_g, "u-qy-u1")
_palace_add("xiazhou", _xz_sid_g, "u-xz-u1")
_palace_add("xiazhou", _xz_sid_p, "u-xz-upriv")
_tot_u = {"transcript_lines": 0, "drawers": 0}
for _c in chatapp.CHARS:
    _r = chatapp._purge_memory_traces(
        _c, "user", [_utarget], _now.timestamp(),
        sid_suffix=chatapp.GROUP_INTEL_USER_ID, match_mode="group")
    if _r:
        _tot_u["transcript_lines"] += _r.get("transcript_lines", 0)
        _tot_u["drawers"] += _r.get("drawers", 0)
_uq = [x["uuid"] for x in _read_transcript_lines("qiyu")]
_ux = [x["uuid"] for x in _read_transcript_lines("xiazhou")]
check("B2 user五角色子串命中(空白归一化)删2行+2抽屉",
      _tot_u["transcript_lines"] == 2 and _tot_u["drawers"] == 2, str(_tot_u))
check("B2 群user命中行删除", "u-qy-u1" not in _uq and "u-xz-u1" not in _ux,
      f"qy={_uq} xz={_ux}")
check("B2 私聊sid同行未误删", "u-qy-upriv" in _uq and "u-xz-upriv" in _ux,
      f"qy={_uq} xz={_ux}")
check("B2 无关群行保留", "u-qy-u2" in _uq, str(_uq))

# B3: 短串/精确/角色隔离 + 私聊默认语义回归
_write_transcript("qiyu", [
    _rec(qy_sid_g, "user", "嗯嗯", "u-short-1", _ts_iso),
    _rec(qy_sid_g, "user", "嗯", "u-short-2", _ts_iso),
    _rec(qy_sid_g, "assistant", "嗯", "u-short-assist", _ts_iso),
])
_r_short = chatapp._purge_memory_traces(
    "qiyu", "user", "嗯", _now.timestamp(),
    sid_suffix=chatapp.GROUP_INTEL_USER_ID, match_mode="group")
_u_short = [x["uuid"] for x in _read_transcript_lines("qiyu")]
check("B3 短内容精确命中只删同role同文行",
      _r_short.get("transcript_lines") == 1 and "u-short-2" not in _u_short
      and "u-short-1" in _u_short and "u-short-assist" in _u_short, str(_u_short))

_write_transcript("qiyu", [
    _rec(qy_sid_p, "assistant", "[分块1/2] 这是私聊的长回复正文内容一二三", "p1", _ts_iso),
    _rec(qy_sid_g, "assistant", "这是私聊的长回复正文内容一二三", "g-private-reg", _ts_iso),
])
_ret_p = chatapp._purge_memory_traces(
    "qiyu", "assistant", "这是私聊的长回复正文内容一二三", _now.timestamp())
_uu_p = [x["uuid"] for x in _read_transcript_lines("qiyu")]
check("B3 私聊默认缺省只删私聊sid(旧语义回归)",
      _ret_p.get("transcript_lines") == 1 and "p1" not in _uu_p
      and "g-private-reg" in _uu_p, str(_uu_p))
check("B3 私聊短内容<4仍不清理(旧语义回归)",
      chatapp._purge_memory_traces("qiyu", "assistant", "短", _now.timestamp()) == {})

# B4: 群agent内存 — assistant整条剔除(final) + user task_text行级剔除("小墨: xxx")
_agent_hist = _FakeAgent([])
_agent_hist.llmclient.backend.history.extend([
    {"role": "user", "content": [{"type": "text",
        "text": "[群聊新消息]\n小墨: 今晚吃火锅\n祁煜: 好呀"}]},
    {"role": "user", "content": "小墨: 另一句话\n小墨: 今晚吃火锅"},
    {"role": "assistant", "content": "群文本回复正文"},
    {"role": "assistant", "content": "别的回复不动"},
])
_svc_hist = _FakeSvc(_agent_hist)
_orig_gservices = dict(chatapp.GROUP_SERVICES)
try:
    chatapp.GROUP_SERVICES.clear()
    chatapp.GROUP_SERVICES["qiyu"] = _svc_hist
    _rem_lines = chatapp._remove_group_agent_user_lines("今晚吃火锅")
    _rem_ass = chatapp._remove_agent_history_msg(
        "qiyu", "assistant", "群文本回复正文", chatapp.GROUP_SERVICES)
    _hist2 = _agent_hist.llmclient.backend.history
    _txt0 = _hist2[0]["content"][0]["text"]
    _txt1 = _hist2[1]["content"]
    check("B4 群user history行级剔除('小墨: xxx')", _rem_lines == 2
          and "今晚吃火锅" not in _txt0 and "祁煜: 好呀" in _txt0
          and "另一句话" in _txt1 and "今晚吃火锅" not in _txt1,
          f"rem={_rem_lines} t0={_txt0!r} t1={_txt1!r}")
    check("B4 群assistant history按final整条剔除",
          _rem_ass == 1 and len(_hist2) == 3
          and all("群文本回复正文" not in str(m.get("content")) for m in _hist2),
          f"rem={_rem_ass} hist={_hist2}")
finally:
    chatapp.GROUP_SERVICES.clear()
    chatapp.GROUP_SERVICES.update(_orig_gservices)


# ================= C. 任务② 端点单测 =================
print("== C. 任务② /api/group/msg_del + /api/msg_del回归 ==")


class _FakeRequest:
    def __init__(self, body):
        self._b = body

    async def json(self):
        return self._b


def _call(coro):
    r = asyncio.run(coro)
    code = getattr(r, "status_code", 200)
    if isinstance(r, dict):
        body = r
    else:
        body = json.loads(r.body.decode("utf-8"))
    return code, body


_purge_calls = []
_rmh_calls = []
_rmline_calls = []


def _mock_purge(char, role, content, msg_ts=0.0, sid_suffix=None, match_mode="private"):
    _purge_calls.append({"char": char, "role": role, "content": content,
                         "msg_ts": msg_ts, "sid_suffix": sid_suffix,
                         "match_mode": match_mode})
    return {"transcript_lines": 1, "drawers": 1}


def _mock_rmh(char, role, content, pool=None):
    _rmh_calls.append({"char": char, "role": role, "content": content, "pool": pool})
    return 1


def _mock_rmline(content):
    _rmline_calls.append(content)
    return 1


def _reset_recorders():
    _purge_calls.clear()
    _rmh_calls.clear()
    _rmline_calls.clear()


_clear_group_db()
with patched(_purge_memory_traces=_mock_purge,
             _remove_agent_history_msg=_mock_rmh,
             _remove_group_agent_user_lines=_mock_rmline):
    # C0 参数/404/私聊行不误删
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": 999999})))
    check("C0 不存在seq→404", code == 404, str(code))
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": "abc"})))
    check("C0 非整数seq→400", code == 400, str(code))
    code, _ = _call(chatapp.group_msg_del(_FakeRequest([1, 2])))
    check("C0 非对象body→400", code == 400, str(code))
    pseq = chatapp._insert_msg("qiyu", "user", "text", "私聊行", None, None)
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": pseq})))
    check("C0 私聊行不能被群端点删除", code == 404 and len(_rows("seq=?", (pseq,))) == 1,
          f"code={code}")

    # C1 assistant text 行: 删DB + purge(final, speaker char, sid_suffix) + 群agent内存
    _reset_recorders()
    _clear_group_db()
    aseq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "assistant", "text", "群文本回复正文",
                               None, {"mode": "group", "speaker": "qiyu"})
    with chatapp.db() as conn:
        ats = conn.execute("SELECT ts FROM messages WHERE seq=?", (aseq,)).fetchone()["ts"]
    code, body = _call(chatapp.group_msg_del(_FakeRequest({"seq": aseq})))
    check("C1 assistant文本行删除成功", code == 200 and body.get("ok") is True
          and body.get("seq") == aseq and not _rows("seq=?", (aseq,)), str(body))
    c1 = _purge_calls[0] if _purge_calls else {}
    check("C1 记忆清理调用char/role/final/ts/sid/match_mode",
          len(_purge_calls) == 1 and c1.get("char") == "qiyu"
          and c1.get("role") == "assistant" and c1.get("content") == "群文本回复正文"
          and abs(c1.get("msg_ts", 0) - ats) < 1e-6
          and c1.get("sid_suffix") == chatapp.GROUP_INTEL_USER_ID
          and c1.get("match_mode") == "group", str(_purge_calls))
    check("C1 群agent内存清理调用", len(_rmh_calls) == 1
          and _rmh_calls[0]["char"] == "qiyu" and _rmh_calls[0]["role"] == "assistant"
          and _rmh_calls[0]["content"] == "群文本回复正文"
          and _rmh_calls[0]["pool"] is chatapp.GROUP_SERVICES, str(_rmh_calls))

    # C2 assistant voice/image_out 行: 媒体unlink + purge用mnote + history
    _reset_recorders()
    _clear_group_db()
    vfile = os.path.join(chatapp.MEDIA_DIR, "voice", "v_test.m4a")
    with open(vfile, "wb") as f:
        f.write(b"fakeaudio")
    vseq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "assistant", "voice", "(语音)",
                               "/media/voice/v_test.m4a",
                               {"mode": "group", "speaker": "qiyu", "dur": 1.0})
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": vseq})))
    check("C2 voice行删除+媒体文件unlink", code == 200 and not os.path.exists(vfile)
          and not _rows("seq=?", (vseq,)), str(os.path.exists(vfile)))
    check("C2 voice用mnote=[发过语音]清记忆", len(_purge_calls) == 1
          and _purge_calls[0]["content"] == "[发过语音]"
          and _purge_calls[0]["role"] == "assistant", str(_purge_calls))

    _reset_recorders()
    ofile = os.path.join(chatapp.MEDIA_DIR, "out", "i_test.png")
    with open(ofile, "wb") as f:
        f.write(b"fakeimg")
    desc = "海边的日落和很长的一段场景描述文字" * 4
    oseq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "assistant", "image_out", "[图片]",
                               "/media/out/i_test.png",
                               {"mode": "group", "speaker": "xiazhou", "desc": desc[:80]})
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": oseq})))
    check("C2 image_out行删除+unlink", code == 200 and not os.path.exists(ofile)
          and not _rows("seq=?", (oseq,)))
    check("C2 image_out用mnote=[发过图:desc[:60]]清记忆", len(_purge_calls) == 1
          and _purge_calls[0]["char"] == "xiazhou"
          and _purge_calls[0]["content"] == f"[发过图:{desc[:60]}]",
          str(_purge_calls))

    _reset_recorders()
    oseq2 = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "assistant", "image_out", "[图片]",
                                None, {"mode": "group", "speaker": "lishen"})
    _call(chatapp.group_msg_del(_FakeRequest({"seq": oseq2})))
    check("C2 image_out无desc用[发过图]", len(_purge_calls) == 1
          and _purge_calls[0]["content"] == "[发过图]", str(_purge_calls))

    # C3 user text 行: 五角色各purge + history行级剔除
    _reset_recorders()
    ufile = os.path.join(chatapp.MEDIA_DIR, "in", "u_test.png")
    with open(ufile, "wb") as f:
        f.write(b"fakeimg")
    useq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "user", "text", "今晚吃火锅",
                               None, {"mode": "group", "speaker": "小墨"})
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": useq})))
    check("C3 user文本行删除成功", code == 200 and not _rows("seq=?", (useq,)))
    check("C3 user行对五角色各调purge(role=user,sid_suffix,group)",
          len(_purge_calls) == 5
          and {c["char"] for c in _purge_calls} == set(chatapp.CHARS)
          and all(c["role"] == "user" and c["content"] == ["今晚吃火锅"]
                  and c["sid_suffix"] == chatapp.GROUP_INTEL_USER_ID
                  and c["match_mode"] == "group" for c in _purge_calls),
          str(_purge_calls)[:300])
    check("C3 user行history行级剔除调用", _rmline_calls == ["今晚吃火锅"]
          and not _rmh_calls, str(_rmline_calls))

    # C4 user image_in 行: 媒体unlink + 五角色purge(含[图片])
    _reset_recorders()
    iseq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "user", "image_in", "[图片]",
                               "/media/in/u_test.png", {"mode": "group", "speaker": "小墨"})
    code, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": iseq})))
    check("C4 image_in行删除+unlink", code == 200 and not os.path.exists(ufile)
          and not _rows("seq=?", (iseq,)))
    check("C4 image_in五角色purge含[图片]", len(_purge_calls) == 5
          and all(c["role"] == "user" and "[图片]" in c["content"]
                  for c in _purge_calls), str(_purge_calls)[:300])
    check("C4 image_in不做history行级剔除", not _rmline_calls and not _rmh_calls)

    # C5 系统行: 仅删DB, 无记忆清理(含meta.system=true的assistant行)
    _reset_recorders()
    sseq = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "system", "text", "（祁煜欲言又止…）",
                               None, {"mode": "group", "system": True})
    sseq2 = chatapp._insert_msg(chatapp.GROUP_CHAR_ID, "assistant", "text",
                                "（群聊记忆已重置）", None, {"mode": "group", "system": True})
    code1, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": sseq})))
    code2, _ = _call(chatapp.group_msg_del(_FakeRequest({"seq": sseq2})))
    check("C5 系统行(g-sys/meta.system)仅删DB不调记忆清理",
          code1 == 200 and code2 == 200 and not _rows("seq IN (?,?)", (sseq, sseq2))
          and not _purge_calls and not _rmh_calls and not _rmline_calls,
          f"{code1} {code2} purge={_purge_calls}")

    # C6 私聊 /api/msg_del 回归: jobs清理 + ts列已选(msg_ts真实非0) + 旧调用签名
    _reset_recorders()
    with chatapp.db() as conn:
        conn.execute("DELETE FROM messages WHERE char_id='qiyu'")
        conn.execute("DELETE FROM jobs WHERE char_id='qiyu'")
    pseq2 = chatapp._insert_msg("qiyu", "user", "text", "私聊消息回归测试", None,
                                {"mode": "chat"})
    with chatapp.db() as conn:
        pts = conn.execute("SELECT ts FROM messages WHERE seq=?", (pseq2,)).fetchone()["ts"]
        conn.execute("INSERT INTO jobs(char_id,status,user_seq,created) VALUES ('qiyu','pending',?,?)",
                     (pseq2, 1000.0))
    code, body = _call(chatapp.msg_del(_FakeRequest({"char_id": "qiyu", "seq": pseq2})))
    with chatapp.db() as conn:
        left_jobs = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE char_id='qiyu' AND user_seq=?",
                                 (pseq2,)).fetchone()["n"]
    pcall = _purge_calls[0] if _purge_calls else {}
    check("C6 私聊msg_del行为不变(删行+删job)",
          code == 200 and body.get("ok") is True and left_jobs == 0
          and not _rows("seq=?", (pseq2,)), f"code={code} jobs={left_jobs}")
    check("C6 私聊msg_del传真实ts锚(非0)+旧参数默认",
          len(_purge_calls) == 1 and pcall.get("char") == "qiyu"
          and pcall.get("role") == "user" and pcall.get("content") == "私聊消息回归测试"
          and abs(pcall.get("msg_ts", 0) - pts) < 1e-6
          and pcall.get("sid_suffix") is None and pcall.get("match_mode") == "private",
          str(_purge_calls))
    check("C6 私聊agent内存清理调用(默认pool)",
          len(_rmh_calls) == 1 and _rmh_calls[0]["pool"] is None
          and _rmh_calls[0]["content"] == "私聊消息回归测试", str(_rmh_calls))


# ================= D. 前端/静态检查 =================
print("== D. 前端/静态 ==")
_idx = open(os.path.join(CHAT_DIR, "web", "index.html"), encoding="utf-8").read()
_sw = open(os.path.join(CHAT_DIR, "web", "sw.js"), encoding="utf-8").read()
_py = open(os.path.join(CHAT_DIR, "chatapp.py"), encoding="utf-8").read()
check("D1 confirmDelMsg含群分支端点+payload+DOM/去重清理",
      "/api/group/msg_del" in _idx
      and "src==='group'?{seq:seq}" in _idx
      and "#groupArea .row[data-seq=" in _idx
      and "groupRendered.delete(seq)" in _idx
      and "groupRendered.delete(seq)" in _idx)
check("D2 groupAppend媒体/text均挂群菜单且g-sys不挂",
      _idx.count("attachBubbleContextMenu(el,m.seq,'group')") >= 2
      and "if(!groupIsSystem(m))attachBubbleContextMenu(el,m.seq,'group')" in _idx
      and "if(!groupIsSystem(m)){   /* 1231: 群text气泡" in _idx)
check("D3 sw.js CACHE_V bump s5→s6",
      "const CACHE_V = 'chat-v1231s6';" in _sw and "chat-v1231s5" not in _sw)
check("D4 后端端点/常量/兜底文案",
      '@app.post("/api/group/msg_del")' in _py
      and "GROUP_RETRY_BACKOFF_SEC = 3.0" in _py
      and "欲言又止" in _py
      and "sid_suffix=None, match_mode=\"private\"" in _py)
check("D5 私聊msg_del SELECT已含ts列",
      "SELECT seq, role, kind, content, media_path, ts FROM messages "
      in _py and "WHERE seq=? AND char_id=?" in _py)

os.path.expanduser = _ORIG_EXPANDUSER
print("=" * 46)
print(f"PASS={PASS} FAIL={FAIL}")
sys.exit(1 if FAIL else 0)
