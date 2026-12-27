#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dream_bridge.py — 家园动态 → DreamLanding 锁屏纸条桥（纯外部 POST 消费者，零 iOS 改动）。

每 30min 由 launchd (label=com.ga.dreambridge) 跑一次，主流程：
  1. 睡时门：当前时刻在 22:30-05:00 → 直接 exit 0（不发）
  2. 读值班文件 temp/wx_poll_char.txt → 当前角色键
  3. 选材（四源择一，优先级从高到低；各自“新”基准：24h 内且新于状态文件上次记录）
       a. chat.db 该角色最新 assistant 消息      → "<角色>: <摘要>"
       b. 该角色最新朋友圈（正文）                → "<角色>发了圈: <摘要>"
       c. 该角色朋友圈的最新新评论                → "<角色>的圈有新评论: <摘要>"
       d. 最新故事章节（任意角色，标题/首句）     → "<角色>的故事更新了: <摘要>"
     都没有 → exit 0（无料不发）
  4. 洗稿：清洗/截断成 15-45 字，去 "|"/换行；保持原文为主，轻度压缩不重写
  5. 防重门：ops/_dream_bridge_state.json 记上次 {hash, ts}
       - 内容 hash 相同 → 不发（打印“内容未变化,跳过”）
       - 距上次成功发送 < 2h → 不发
  6. POST /api/note（Bearer 读 DreamLanding server/config.json）；失败 → log 后 exit 1，
     单次不重试，内容不标记已发（等下一个周期再来）
  7. 成功 → 原子更新状态文件 + ops/dream_bridge.log 追加一行

用法（运行 python 同 server = /usr/bin/python3）：
    /usr/bin/python3 ops/dream_bridge.py --dry-run   # 只打印选材/成品/门禁，不 POST 不写状态
    /usr/bin/python3 ops/dream_bridge.py --force     # 跳过防重门（hash + 2h），仍守睡时门/24h 窗
    /usr/bin/python3 ops/dream_bridge.py             # 正常周期跑
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))          # 生产=ops/；staging 验收=staging/
ROOT = os.path.dirname(BASE)
STATE_FILE = os.path.join(BASE, "_dream_bridge_state.json")
LOG_FILE = os.path.join(BASE, "dream_bridge.log")

DREAM_CONFIG = "/Users/potato/土小豆/系统代码/DreamLanding/server/config.json"
DREAM_API = "http://127.0.0.1:8795"
HOME_API = "http://127.0.0.1:7842"
CHAT_DB = "/Users/potato/土小豆/系统代码/GA家园系统/Chat/chat.db"
GA_APP_ROOT = os.environ.get("GA_RUNTIME_DIR") or os.path.expanduser(
    "~/Library/Application Support/GenericAgent/runtime/app")
DUTY_FILE = os.path.join(GA_APP_ROOT, "temp", "wx_poll_char.txt")

CHAR_NAME = {
    "lishen": "黎深",
    "qiyu": "祁煜",
    "shenxinghui": "沈星回",
    "xiazhou": "夏以昼",
    "qinche": "秦彻",
}

NOTE_MIN = 15
NOTE_MAX = 45
FRESH_SECONDS = 24 * 3600
MIN_INTERVAL_SECONDS = 2 * 3600
SLEEP_START = datetime.time(22, 30)
SLEEP_END = datetime.time(5, 0)

# 泄漏清洗：绝对路径 / URL / 长 hex（token 形态）/ 系统内部词一律不进纸条
_LEAK_PATTERNS = [
    re.compile(r"https?://\S+", re.I),
    re.compile(r"(?:/(?:Users|home|tmp|var|private|etc|opt|usr|Library|Applications))[^\s，。；！？、：:;!?]*"),
    re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{24,}(?![0-9A-Fa-f])"),
]
_LEAK_WORDS = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:bearer|token|authorization|api[_-]?key|api|http|https|json|"
    r"launchctl|launchd|launchagent|plist|sqlite3?|chat\.db|dream_bridge|dreamlanding|"
    r"localhost|127\.0\.0\.1|_dsh_work|staging/|ops/|config\.json|state|summary|"
    r"endpoint|webhook)(?![A-Za-z0-9_])")


# ---------------- 基础工具 ----------------

def in_sleep_window(now=None):
    """22:30-05:00（跨午夜）内返回 True；05:00 起为白天。"""
    t = (now or datetime.datetime.now()).time()
    return t >= SLEEP_START or t < SLEEP_END


def http_json(method, url, data=None, headers=None, timeout=8):
    """标准库 HTTP JSON；返回 (status, obj)。失败抛异常，由调用方按源 fail-open。"""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, (json.loads(raw) if raw.strip() else None)


def parse_local_dt(value):
    """解析家园 API 的本地时间字符串（'YYYY-MM-DD HH:MM:SS' 等）；失败返回 None。"""
    s = str(value or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(s[:19], fmt)
        except ValueError:
            pass
    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        return None


def _fmt_age(seconds):
    if seconds is None:
        return "?"
    if seconds < 3600:
        return f"{seconds / 60:.1f}min"
    return f"{seconds / 3600:.1f}h"


def _ts_epoch(ts):
    try:
        v = float(ts or 0)
    except (TypeError, ValueError):
        return 0.0
    if v > 1e12:  # 兼容毫秒
        v /= 1000.0
    return v


def _dt_from_ts(ts):
    v = _ts_epoch(ts)
    if v <= 0:
        return None
    try:
        return datetime.datetime.fromtimestamp(v)
    except Exception:
        return None


# ---------------- 状态 / 日志 ----------------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[warn] 状态文件解析失败，按空状态处理(fail-open): {e}")
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, STATE_FILE)


def log_line(text):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {text}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        print(f"[warn] 写日志失败: {e}")


def state_ts_epoch(state):
    ts = state.get("ts")
    try:
        return float(ts)
    except (TypeError, ValueError):
        if isinstance(ts, str):
            dt = parse_local_dt(ts)
            if dt:
                return dt.timestamp()
        return 0.0


# ---------------- 值班 / 角色 ----------------

def read_duty_char():
    """读值班文件第一行；缺失/非法键返回 None（fail-open：本周期不发）。"""
    try:
        with open(DUTY_FILE, encoding="utf-8") as f:
            for line in f:
                v = line.strip()
                if v:
                    return v if v in CHAR_NAME else None
    except Exception:
        return None
    return None


def fetch_actor_id(name):
    """GET /api/actors（真实返回 [{id,name,type,...}]）→ 匹配角色显示名取 id。"""
    status, data = http_json("GET", f"{HOME_API}/api/actors")
    if isinstance(data, dict):
        items = data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    for a in items:
        if isinstance(a, dict) and a.get("name") == name and a.get("type") == "character":
            return int(a.get("id"))
    raise RuntimeError(f"/api/actors 未找到角色 {name}")


# ---------------- 洗稿 ----------------

def clean_text(s):
    """去换行/竖线/控制符/占位符/markdown/泄漏词，合并空白（保留原文为主）。"""
    t = str(s or "")
    t = t.replace("\u2005", " ").replace("\u3000", " ").replace("｜", " ").replace("|", " ")
    t = re.sub(r"[\u200b-\u200f\ufeff]", "", t)
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[(?:图片|语音|视频|表情|动画表情|文件|位置|链接)\]", " ", t)
    for pat in _LEAK_PATTERNS:
        t = pat.sub(" ", t)
    t = _LEAK_WORDS.sub(" ", t)
    t = re.sub(r"[#*`>=]+", " ", t)
    t = re.sub(r"\s+", " ", t)
    # 中文/全角标点之间的空白直接去掉，避免换行合并后出现多余空格
    t = re.sub(
        r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])",
        "", t)
    return t.strip(" \t\"'“”‘’「」『』")


def wash_note(prefix, body):
    """把 前缀+正文 洗成 15-45 字纸条；返回 (note, reason)，不合格时 note=None。"""
    b = clean_text(body).strip(" ，,、；;：:")
    if not b:
        return None, "正文清洗后为空"
    budget = NOTE_MAX - len(prefix)
    if budget <= 0:
        return None, "前缀超长"
    if len(b) > budget:
        cut = b[:budget]
        last_end = max(cut.rfind(p) for p in "。！？!?")
        if last_end >= max(8, budget // 2):
            cut = cut[:last_end + 1]
        else:
            cut = cut[:budget - 1].rstrip(" ，,、；;：:") + "…"
        b = cut
    note = prefix + b
    note = note.replace("|", "").replace("｜", "")
    note = re.sub(r"[\r\n]+", " ", note).strip()
    if "|" in note:
        note = note.replace("|", "")
    if len(note) < NOTE_MIN:
        return None, f"成品过短({len(note)}字<{NOTE_MIN})"
    if len(note) > NOTE_MAX:
        note = note[:NOTE_MAX - 1] + "…"
    return note, ""


def first_sentence(text, limit=80):
    t = clean_text(text)
    if not t:
        return ""
    m = re.search(r"[^。！？!?]*[。！？!?]", t)
    if m and m.group(0).strip():
        return m.group(0).strip()
    return t[:limit]


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------- 四源抓取 ----------------

def open_chat_db_ro(path):
    """任务书要求只读连接 mode=ro；受限沙箱/无 -shm 写权限打不开时，
    复制 db(+wal/shm) 到临时目录再只读打开（fail-open，不改生产库）。
    返回 (conn, tmpdir_or_None, warn_or_None)。"""
    first_err = None
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
        # sqlite3.connect 是惰性的，必须触发一次真实打开（WAL 库此时会尝试建/读 -shm）
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn, None, None
    except sqlite3.Error as e:
        first_err = e
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="dream_bridge_")
        for suffix in ("", "-wal", "-shm"):
            src = path + suffix
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(tmpdir, "chat.db" + suffix))
        # 临时副本可写（只动副本）：普通连接可正常建/读 WAL sidecar，再用 query_only 锁只读
        conn = sqlite3.connect(os.path.join(tmpdir, "chat.db"), timeout=3)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return conn, tmpdir, f"mode=ro 打开失败({first_err})，已复制到临时目录只读读取"
    except Exception as e:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        raise RuntimeError(f"chat.db mode=ro 失败({first_err})，复制回退也失败: {e}")


def fetch_chat(duty, name, now):
    """源 a：chat.db 该角色最新一条可用 assistant 文本消息。"""
    out = {
        "key": "chat", "label": "a/chat", "prefix": f"{name}: ",
        "cand": None, "marker": None, "reason": "", "warn": "",
        "detail": "",
    }
    try:
        conn, tmpdir, warn = open_chat_db_ro(CHAT_DB)
    except Exception as e:
        out["reason"] = f"chat.db 打开失败: {e}"
        return out
    if warn:
        out["warn"] = warn
    rows = []
    err = None
    try:
        rows = conn.execute(
            "SELECT role, kind, ts, content FROM messages "
            "WHERE char_id=? AND role='assistant' ORDER BY ts DESC LIMIT 20",
            (duty,)).fetchall()
    except Exception as e:
        err = e
    finally:
        try:
            conn.close()
        except Exception:
            pass
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if err is not None:
        out["reason"] = f"chat.db 查询失败: {err}"
        return out
    if not rows:
        out["reason"] = "chat.db 无该角色 assistant 消息"
        return out

    # marker = 该角色最新一条 assistant 消息（不论是否可用），用于“新于上次记录”比较
    latest_dt = _dt_from_ts(rows[0][2])
    out["marker"] = {"char": duty, "ts": _ts_epoch(rows[0][2])}
    min_body = NOTE_MIN - len(out["prefix"])
    skip_reasons = []
    for role, kind, ts, content in rows:
        dt = _dt_from_ts(ts)
        if dt is None:
            continue
        age = (now - dt).total_seconds()
        if age > FRESH_SECONDS:
            if not skip_reasons:
                skip_reasons.append("最新 assistant 消息超过24h")
            continue
        if age < -300:
            skip_reasons.append("消息时间在未来(忽略)")
            continue
        cleaned = clean_text(content)
        if len(cleaned) < min_body:
            skip_reasons.append(f"内容过短({len(cleaned)}字)")
            continue
        out["cand"] = {"body": cleaned, "dt": dt, "age": age, "id": None}
        out["detail"] = (
            f"最新assistant ts={dt:%Y-%m-%d %H:%M:%S}(age={_fmt_age(age)}) "
            f"raw=\"{cleaned[:40]}\"")
        out["reason"] = ""
        return out
    out["reason"] = skip_reasons[0] if skip_reasons else "chat.db 无24h内可用文本消息"
    if latest_dt is not None:
        out["detail"] = f"最新assistant ts={latest_dt:%Y-%m-%d %H:%M:%S}"
    return out


def fetch_moments(actor_id, name, now):
    """源 b（最新朋友圈正文）与源 c（该角色朋友圈最新评论）。
    真实 API：GET /api/posts?actor_id=<id>&limit=100 →
      {"count","has_more","posts":[{"id","actor_id","content","created_at",
        "author_name","comments":[{"id","post_id","actor_id","content",
        "parent_id","created_at","author_name"}],...}]}"""
    moment = {
        "key": "moment", "label": "b/moment", "prefix": f"{name}发了圈: ",
        "cand": None, "marker": None, "reason": "", "warn": "", "detail": "",
    }
    comment = {
        "key": "comment", "label": "c/comment", "prefix": f"{name}的圈有新评论: ",
        "cand": None, "marker": None, "reason": "", "warn": "", "detail": "",
    }
    try:
        status, data = http_json(
            "GET", f"{HOME_API}/api/posts?actor_id={actor_id}&limit=100")
    except Exception as e:
        msg = f"/api/posts 拉取失败: {e}"
        moment["reason"] = comment["reason"] = msg
        return moment, comment
    posts = data.get("posts") if isinstance(data, dict) else None
    if not isinstance(posts, list):
        msg = "/api/posts 返回结构异常(缺 posts)"
        moment["reason"] = comment["reason"] = msg
        return moment, comment
    posts = sorted(posts, key=lambda p: int(p.get("id") or 0), reverse=True)
    if not posts:
        msg = "该角色暂无朋友圈"
        moment["reason"] = comment["reason"] = msg
        return moment, comment

    # ---- b: 最新朋友圈正文 ----
    p0 = posts[0]
    pid0 = int(p0.get("id") or 0)
    created0 = str(p0.get("created_at") or "")
    dt0 = parse_local_dt(created0)
    moment["marker"] = {"actor_id": actor_id, "post_id": pid0, "created_at": created0}
    if dt0 is None:
        moment["reason"] = f"最新朋友圈 created_at 无法解析({created0!r})"
    else:
        age0 = (now - dt0).total_seconds()
        raw0 = p0.get("content") or ""
        cleaned0 = clean_text(raw0)
        moment["detail"] = (
            f"post_id={pid0} created_at={created0}(age={_fmt_age(age0)}) "
            f"raw=\"{cleaned0[:40]}\"")
        if age0 > FRESH_SECONDS:
            moment["reason"] = "最新朋友圈超过24h"
        elif age0 < -300:
            moment["reason"] = "最新朋友圈时间在未来(忽略)"
        elif len(cleaned0) < NOTE_MIN - len(moment["prefix"]):
            moment["reason"] = f"朋友圈正文过短({len(cleaned0)}字)"
        else:
            moment["cand"] = {"body": cleaned0, "dt": dt0, "age": age0, "id": pid0}

    # ---- c: 该角色朋友圈的最新评论（有人评了他/他回了）----
    all_comments = []
    for p in posts:
        for c in (p.get("comments") or []):
            if isinstance(c, dict):
                all_comments.append((c, p))
    if not all_comments:
        comment["reason"] = "该角色朋友圈暂无评论"
        return moment, comment
    c0, p_of_c = max(
        all_comments,
        key=lambda cp: (str(cp[0].get("created_at") or ""), int(cp[0].get("id") or 0)))
    cid0 = int(c0.get("id") or 0)
    cpost = int(p_of_c.get("id") or 0)
    ccreated = str(c0.get("created_at") or "")
    cdt = parse_local_dt(ccreated)
    top_count = len(p0.get("comments") or [])
    comment["marker"] = {
        "actor_id": actor_id,
        "post_id": cpost,
        "comment_id": cid0,
        "count": len(p_of_c.get("comments") or []),
        "top_post_id": pid0,
        "top_post_count": top_count,
        "created_at": ccreated,
    }
    if cdt is None:
        comment["reason"] = f"最新评论 created_at 无法解析({ccreated!r})"
        return moment, comment
    cage = (now - cdt).total_seconds()
    crawled = clean_text(c0.get("content") or "")
    comment["detail"] = (
        f"post_id={cpost} comment_id={cid0} created_at={ccreated}(age={_fmt_age(cage)}) "
        f"top_post_count={top_count} raw=\"{crawled[:40]}\"")
    if cage > FRESH_SECONDS:
        comment["reason"] = "最新评论超过24h"
    elif cage < -300:
        comment["reason"] = "最新评论时间在未来(忽略)"
    elif len(crawled) < NOTE_MIN - len(comment["prefix"]):
        comment["reason"] = f"评论过短({len(crawled)}字)"
    else:
        comment["cand"] = {"body": crawled, "dt": cdt, "age": cage, "id": cid0}
    return moment, comment


def fetch_story(now):
    """源 d：/api/stories 最新一条（id DESC）的最新角色章节，取标题/首句。
    真实 API：
      GET /api/stories → {"count","stories":[{"id","title","last_chapter_at",
            "bible_updated_at","chapter_count",...}]}
      GET /api/stories/{sid} → {..., "chapters":[{"id","idx","kind",
            "author_slug","title","summary","created_at",...}]}
      GET /api/stories/{sid}/chapters/{cid} → {..., "content": "..."}"""
    out = {
        "key": "story", "label": "d/story", "prefix": "",
        "cand": None, "marker": None, "reason": "", "warn": "", "detail": "",
    }
    try:
        status, data = http_json("GET", f"{HOME_API}/api/stories")
    except Exception as e:
        out["reason"] = f"/api/stories 拉取失败: {e}"
        return out
    stories = data.get("stories") if isinstance(data, dict) else None
    if not isinstance(stories, list) or not stories:
        out["reason"] = "无故事"
        return out
    story = stories[0]  # /api/stories 按 id DESC
    sid = int(story.get("id") or 0)
    updated_at = str(
        story.get("last_chapter_at") or story.get("bible_updated_at")
        or story.get("updated_at") or story.get("created_at") or "")
    marker = {"story_id": sid, "updated_at": updated_at, "chapter_id": 0}
    out["marker"] = marker
    dt = parse_local_dt(updated_at)
    if dt is None:
        out["reason"] = f"故事 updated_at 无法解析({updated_at!r})"
        return out
    age = (now - dt).total_seconds()

    try:
        status, detail = http_json("GET", f"{HOME_API}/api/stories/{sid}")
        chapters = detail.get("chapters") if isinstance(detail, dict) else None
    except Exception as e:
        out["reason"] = f"/api/stories/{sid} 拉取失败: {e}"
        return out
    if not isinstance(chapters, list) or not chapters:
        out["reason"] = f"故事 {sid} 暂无章节"
        return out
    chapter = None
    for c in reversed(chapters):
        if isinstance(c, dict) and c.get("kind") == "chapter" and c.get("author_slug") in CHAR_NAME:
            chapter = c
            break
    if chapter is None:
        out["reason"] = f"故事 {sid} 暂无角色章节"
        return out
    cid = int(chapter.get("id") or 0)
    marker["chapter_id"] = cid
    slug = chapter.get("author_slug")
    name = CHAR_NAME[slug]
    title = clean_text(chapter.get("title") or "")
    summary = clean_text(chapter.get("summary") or "")
    content = ""
    try:
        status, chd = http_json("GET", f"{HOME_API}/api/stories/{sid}/chapters/{cid}")
        if isinstance(chd, dict):
            content = clean_text(chd.get("content") or "")
    except Exception:
        content = ""
    first = first_sentence(content) or first_sentence(summary)
    prefix = f"{name}的故事更新了: "
    body = title
    if len(prefix) + len(body) < NOTE_MIN:
        extra = first or summary
        if extra:
            body = (title + "，" + extra) if title else extra
    if not body:
        body = first or summary
    out["prefix"] = prefix
    out["detail"] = (
        f"story_id={sid} title=\"{clean_text(story.get('title') or '')}\" "
        f"updated_at={updated_at}(age={_fmt_age(age)}) "
        f"chapter_id={cid} author={slug}({name}) "
        f"chapter_title=\"{title}\" first=\"{first[:40]}\"")
    if not body:
        out["reason"] = "章节无标题/正文"
        return out
    if age > FRESH_SECONDS:
        out["reason"] = "最新故事章节超过24h"
        return out
    if age < -300:
        out["reason"] = "最新故事章节时间在未来(忽略)"
        return out
    out["cand"] = {"body": body, "dt": dt, "age": age, "id": cid}
    return out


# ---------------- “新于状态文件上次记录”判定 ----------------

def is_new_marker(seen, key, marker):
    if not marker:
        return False
    prev = (seen or {}).get(key)
    if not isinstance(prev, dict) or not prev:
        return True
    if key == "chat":
        if prev.get("char") != marker.get("char"):
            return True
        return float(marker.get("ts") or 0) > float(prev.get("ts") or 0) + 1e-6
    if key == "moment":
        if prev.get("actor_id") is not None and prev.get("actor_id") != marker.get("actor_id"):
            return True
        if int(marker.get("post_id") or 0) > int(prev.get("post_id") or 0):
            return True
        if (marker.get("post_id") == prev.get("post_id")
                and str(marker.get("created_at") or "") != str(prev.get("created_at") or "")):
            return True
        return False
    if key == "comment":
        if prev.get("actor_id") is not None and prev.get("actor_id") != marker.get("actor_id"):
            return True
        if int(marker.get("comment_id") or 0) > int(prev.get("comment_id") or 0):
            return True
        if int(marker.get("top_post_count") or 0) > int(prev.get("top_post_count") or 0):
            return True
        if (marker.get("post_id") == prev.get("post_id")
                and int(marker.get("count") or 0) > int(prev.get("count") or 0)):
            return True
        return False
    if key == "story":
        if prev.get("story_id") != marker.get("story_id"):
            return True
        if str(marker.get("updated_at") or "") > str(prev.get("updated_at") or ""):
            return True
        if int(marker.get("chapter_id") or 0) > int(prev.get("chapter_id") or 0):
            return True
        return False
    return False


# ---------------- 下发 ----------------

def post_note(note):
    """POST /api/note（单次，绝不重试轰炸）；Bearer 从 server/config.json 读，绝不打印。"""
    with open(DREAM_CONFIG, encoding="utf-8") as f:
        cfg = json.load(f)
    token = str(cfg.get("bearer_token") or "").strip()
    if not token:
        raise RuntimeError("config.json 缺少 bearer_token")
    try:
        status, data = http_json(
            "POST", f"{DREAM_API}/api/note", data={"message": note},
            headers={"Authorization": f"Bearer {token}"}, timeout=10)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {detail or e.reason}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"URLError: {e.reason}")
    if status not in (200, 201):
        raise RuntimeError(f"HTTP {status}")
    note_obj = data.get("note") if isinstance(data, dict) else None
    return {
        "ok": bool(isinstance(data, dict) and data.get("ok")),
        "note_id": (note_obj or {}).get("id") if isinstance(note_obj, dict) else None,
        "created_at": (note_obj or {}).get("created_at") if isinstance(note_obj, dict) else None,
    }


# ---------------- 主流程 ----------------

def main():
    ap = argparse.ArgumentParser(description="家园动态 → DreamLanding 锁屏纸条桥")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印四源选材/纸条成品/门禁结果，不 POST 不写状态")
    ap.add_argument("--force", action="store_true",
                    help="跳过防重门（内容hash与2h间隔）；仍遵守睡时门与24h窗口")
    args = ap.parse_args()

    now = datetime.datetime.now()
    now_epoch = time.time()
    mode = "dry-run" if args.dry_run else ("force" if args.force else "normal")
    print(f"== dream_bridge {now:%Y-%m-%d %H:%M:%S} mode={mode}")

    # 1) 睡时门
    if in_sleep_window(now):
        print("[sleep] 当前时间在 22:30-05:00 睡时窗内 → exit 0（不发）")
        return 0
    print("[sleep] 当前时间不在 22:30-05:00 睡时窗内 → 继续")

    # 2) 值班角色
    duty = read_duty_char()
    if not duty:
        print(f"[skip] 值班文件缺失/非法（{DUTY_FILE}）→ 无料，exit 0")
        return 0
    name = CHAR_NAME[duty]
    print(f"[duty] 值班角色={duty}({name}) file={DUTY_FILE}")

    state = load_state()
    seen = state.get("seen") if isinstance(state.get("seen"), dict) else {}
    print(f"[state] hash={state.get('hash') or '(none)'} ts={state.get('ts') or 0} "
          f"seen_keys={sorted(seen.keys())}")

    # 角色 id（源 b/c 需要；失败 fail-open，只影响朋友圈/评论两源）
    actor_id = None
    actors_err = ""
    try:
        actor_id = fetch_actor_id(name)
    except Exception as e:
        actors_err = str(e)

    # 3) 四源抓取
    chat = fetch_chat(duty, name, now)
    if actor_id is None:
        moment = {"key": "moment", "label": "b/moment", "prefix": f"{name}发了圈: ",
                  "cand": None, "marker": None, "reason": actors_err or "无actor_id",
                  "warn": "", "detail": ""}
        comment = {"key": "comment", "label": "c/comment", "prefix": f"{name}的圈有新评论: ",
                   "cand": None, "marker": None, "reason": actors_err or "无actor_id",
                   "warn": "", "detail": ""}
    else:
        moment, comment = fetch_moments(actor_id, name, now)
    story = fetch_story(now)

    sources = [chat, moment, comment, story]
    prepared = []
    for src in sources:
        key = src["key"]
        marker = src.get("marker")
        new = is_new_marker(seen, key, marker) if marker else False
        note, wash_reason = (None, "")
        if src.get("cand"):
            note, wash_reason = wash_note(src["prefix"], src["cand"]["body"])
        if src.get("cand") and note:
            status_txt = "候选"
            reason = ""
        elif src.get("cand") and not note:
            status_txt = "跳过"
            reason = f"洗稿不合格: {wash_reason}"
        else:
            status_txt = "跳过"
            reason = src.get("reason") or "无素材"
        note_hash = _sha256(note) if note else ""
        item = {
            "key": key, "label": src["label"], "prefix": src["prefix"],
            "marker": marker, "new": new, "note": note, "hash": note_hash,
            "reason": reason, "status": status_txt,
        }
        prepared.append(item)
        extra = src.get("detail") or ""
        if reason:
            extra = f"{extra} 原因={reason}" if extra else f"原因={reason}"
        print(f"[src:{item['label']}] {status_txt} new={new} {extra}".rstrip())
        if src.get("warn"):
            print(f"[warn] {src['label']}: {src['warn']}")
        if note:
            print(f"[src:{item['label']}] 纸条候选=\"{note}\" (len={len(note)})")

    usable = [p for p in prepared if p.get("note")]
    if not usable:
        print("[skip] 无料（四源均无24h内可用素材）→ exit 0")
        return 0

    chosen = None
    if args.force:
        chosen = usable[0]
        print(f"[choose] force 模式：跳过防重门，选优先级最高可用源 {chosen['label']}")
    else:
        new_usable = [p for p in usable if p["new"]]
        if new_usable:
            chosen = new_usable[0]
            print(f"[choose] 选优先级最高新料源 {chosen['label']}")
        else:
            same = [p for p in usable if p["hash"] == state.get("hash")]
            if same:
                print(f"[dedup] 内容未变化,跳过（source={same[0]['label']} "
                      f"hash={same[0]['hash'][:12]}...）")
                print(f"[note] {same[0]['note']} (len={len(same[0]['note'])})")
                return 0
            print("[skip] 无料（四源无新于状态文件上次记录的素材）→ exit 0")
            return 0

    note = chosen["note"]
    note_hash = chosen["hash"]
    print(f"[note] source={chosen['label']} len={len(note)} note=\"{note}\"")
    if not (NOTE_MIN <= len(note) <= NOTE_MAX) or "|" in note:
        print(f"[skip] 纸条契约自检失败(len={len(note)} 含竖线={'|' in note}) → exit 1")
        return 1

    # 5) 防重门
    if not args.force:
        if state.get("hash") and note_hash == state.get("hash"):
            print("[dedup] 内容未变化,跳过")
            return 0
        last_ts = state_ts_epoch(state)
        if last_ts and (now_epoch - last_ts) < MIN_INTERVAL_SECONDS:
            remain = int(MIN_INTERVAL_SECONDS - (now_epoch - last_ts))
            print(f"[dedup] 距上次成功发送不足2h（剩余约{remain}s）,跳过")
            return 0
        if last_ts and (now_epoch - last_ts) < 0:
            print("[warn] 状态文件 ts 在未来，按已过2h处理(fail-open)")
    else:
        print("[dedup] force: 跳过内容hash与2h防重门")

    if args.dry_run:
        print("[dry-run] 已选定纸条，不 POST、不写状态/日志")
        return 0

    # 6) POST /api/note（失败一次退出，不重试）
    try:
        resp = post_note(note)
    except Exception as e:
        msg = f"POST /api/note 失败: {e}"
        print(f"[fail] {msg}")
        log_line(f"[fail] source={chosen['label']} {msg}")
        return 1
    print(f"[ok] POST /api/note 成功: ok={resp.get('ok')} note_id={resp.get('note_id')} "
          f"created_at={resp.get('created_at')}")

    # 7) 成功 → 更新状态文件 + log 一行
    merged_seen = dict(seen)
    for p in prepared:
        if p.get("marker"):
            merged_seen[p["key"]] = p["marker"]
    new_state = {
        "hash": note_hash,
        "ts": now_epoch,
        "sent_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": chosen["key"],
        "note": note,
        "seen": merged_seen,
    }
    try:
        save_state(new_state)
    except Exception as e:
        print(f"[fail] 状态文件写入失败: {e}")
        log_line(f"[fail] 状态文件写入失败: {e}")
        return 1
    log_line(f"[ok] source={chosen['key']} hash={note_hash[:12]} len={len(note)} note={note}")
    print(f"[ok] 状态已更新: {STATE_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
