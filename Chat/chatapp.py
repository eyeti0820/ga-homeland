#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""chatapp: GA角色仿微信IM后端 (2026-10-27 立项, 切片1=M0骨架+M1文字异步闭环)

设计(照 开发方案_Chat.md §4; 复用 apiapp.py 角色链路模式, 不import apiapp):
- 单服务五角色: 夏以昼/沈星回/黎深/祁煜/秦彻; per-char常驻agent(懒构建, 进程内上下文累积)
- IM异步模型: POST /api/msg 立即202入库(jobs表驱动, 同角色天然串行排队, 不429)
- worker: 每角色一个asyncio任务轮询jobs表; recall→put_task→done→入库assistant→宫殿ingest
- 消息即真相源: chat.db(sqlite WAL); 轮询=WHERE seq>?; 重启恢复=running→error+system提示
- P2宫殿: recall注入(只读) + 完成后ingest(user_id="chatapp"); 与fsapp/apiapp同账本跨进程flock
- 回复清洗: build_done_text(内含repair_folded_tags+tidy_lines, 全局规则8)

部署: launchd com.ga.chatapp -> 127.0.0.1:8789; tailscale serve /chat -> 8789
端口事由: 方案原定8788, 但apiapp单例锁(API_PORT+1=8788)bind-only占用该端口,
  服务改8789, 单例锁独立用GA_LOCK_PORT=19544(避开878x段, 防再撞)。
文件位置事由: GADIR非git仓, 真文件放家园repo Chat/入库; GA运行时经GA_RUNTIME_DIR引用。
"""
import asyncio, datetime, json, os, queue as Q, random, re, shutil, sqlite3, subprocess, sys, threading, time, uuid
import urllib.request
from contextlib import contextmanager

# ---------------- 自举(照apiapp L20-35; 必须在import agentmain之前) ----------------
GA_ROOT = os.environ.get("GA_RUNTIME_DIR") or os.path.expanduser(
    "~/Library/Application Support/GenericAgent/runtime/app")
CHAT_ROOT = os.path.dirname(os.path.abspath(__file__))   # 家园repo/Chat
sys.path.insert(0, GA_ROOT)
sys.path.insert(0, os.path.join(GA_ROOT, "frontends"))   # chatapp_common平铺import continue_cmd需要
os.chdir(GA_ROOT)

if "--no-user-tools" not in sys.argv:  # 角色实例服务: 禁ask_user+禁写GA长期记忆; 须在import agentmain前注入
    sys.argv.append("--no-user-tools")

from agentmain import GeneraticAgent
from char_config import CharCtx
from chatapp_common import FILE_HINT, build_done_text, ensure_single_instance

CHAT_HOST = (os.environ.get("CHATAPP_HOST") or "127.0.0.1").strip()
CHAT_PORT = int(os.environ.get("CHATAPP_PORT") or "8789")
LOCK_PORT = int(os.environ.get("GA_LOCK_PORT") or "19544")   # 单例锁(独立于服务端口)
AGENT_TIMEOUT_SEC = int(os.environ.get("CHATAPP_TIMEOUT") or "900")
SERVICE_SOURCE = "chatapp"     # put_task source + 宫殿ingest的user_id(转录sessionId=<char>_chatapp)

# --- 主动消息(1027改道, 原fsapp链路): env开关, 双3h静默门, 8-23点 ---
PROACTIVE = os.environ.get("GA_PROACTIVE", "0").strip() == "1"
PROACTIVE_CHARS = [s for s in os.environ.get("GA_PROACTIVE_CHARS", "xiazhou").replace(" ", "").split(",") if s]
PROACTIVE_IDLE_SEC = int(os.environ.get("GA_PROACTIVE_IDLE_SEC") or "10800")
PROACTIVE_HOUR_START = int(os.environ.get("GA_PROACTIVE_HOUR_START") or "8")
PROACTIVE_HOUR_END = int(os.environ.get("GA_PROACTIVE_HOUR_END") or "23")   # [8, 23)
_PROACTIVE_KEY = "proactive"   # meta表键: {char: last_proactive_ts}

CHARS = ["xiazhou", "shenxinghui", "lishen", "qiyu", "qinche"]
CHAR_NAMES = {"xiazhou": "夏以昼", "shenxinghui": "沈星回", "lishen": "黎深",
              "qiyu": "祁煜", "qinche": "秦彻"}
PROACTIVE_DUTY_FILE = os.path.join(GA_ROOT, "temp", "wx_poll_char.txt")   # 1227: 与群聊换防同一份值班文件


def _proactive_duty_chars():
    """1227: 主动消息触发/派发时现读值班文件; 读取失败或非法键 fail-open 回退 PROACTIVE_CHARS"""
    try:
        duty = open(PROACTIVE_DUTY_FILE, encoding="utf-8").read().strip()
        if duty in CHARS:
            return [duty]
        raise ValueError(f"invalid duty key: {duty!r}")
    except Exception as e:
        print(f"[chatapp] proactive duty read failed, fallback to {PROACTIVE_CHARS}: {e}", flush=True)
        return PROACTIVE_CHARS

DB_PATH = os.path.join(CHAT_ROOT, "chat.db")
WEB_DIR = os.path.join(CHAT_ROOT, "web")
MEDIA_DIR = os.path.join(CHAT_ROOT, "media")

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
from concurrent.futures import ThreadPoolExecutor

app = FastAPI(title="GA Chat", version="0.1")

from starlette.middleware.base import BaseHTTPMiddleware
# 1029字体案2+1102-C: 静态资源长缓存 —— StaticFiles默认无Cache-Control, iOS对无策略字体/头像/图标不落缓存
# (/tmp/chatapp.log实锤: 手机每次会话全量重下同样23个子集, 全200几乎无304; 桌面Safari对头像/图标零304);
# iOS PWA挂起还会杀掉在途字体请求且恢复不重试 → 见面屏苹方/文楷永久混合. 字体/媒体文件按内容生成后不改动, 可immutable.
# ⚠若换头像/图标/重生成字体: HTTP层?v=已无效(sw.js媒体键剥query) → 一律 bump sw.js 的 CACHE_V(activate清缓存重拉).
class _StaticCacheHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        p = request.url.path
        if p.startswith("/chat/"): p = p[len("/chat"):]
        # 1102-C: /media/*(字体/头像/徽章/语音) /icons/* 全 immutable; 破缓存手段见上, 勿用?v=
        if (p.startswith("/media/") or p.startswith("/icons/")) and resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp
app.add_middleware(_StaticCacheHeaders)   # 先注册=内层(Strip剥前缀后此层见净路径, 兼容双写法)

# tailscale serve /chat 前缀剥离: /chat/api/* -> /api/*, /chat/ -> /
from starlette.middleware.base import BaseHTTPMiddleware
class _StripChatPrefix(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        p = request.url.path
        if p == "/chat" or p.startswith("/chat/"):
            request.scope["path"] = p[len("/chat"):] or "/"
        return await call_next(request)
app.add_middleware(_StripChatPrefix)   # 后注册=最外层


# ---------------- 数据库 ----------------

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
        conn.commit()
    finally:
        conn.close()


# ---- M3媒体常量(切片3 2026-10-27): 识图/发图/语音条 ----
VOICE_DIR = os.path.join(MEDIA_DIR, "voice")   # opus→m4a语音条(前端audio直放, iOS通)
OUT_DIR = os.path.join(MEDIA_DIR, "out")       # 发图从char_media_out搬运入库(/media静态挂载)
CM_OUT_DIR = os.path.join(GA_ROOT, "temp", "char_media_out")   # char_media产物绝对路径(bash工具cwd=GA_ROOT/temp)
GEN_LOG = os.path.join(CM_OUT_DIR, "gen_log.jsonl")            # char_media逐条追加{ts,char,path,desc}
VISION_CFG = (os.environ.get("CHAT_VISION_CFG") or "").strip()  # 1029: 默认空=原生直读(本地模型自带vision); 显式设config名=回落GLM转述备胎
_CLONE_CHARS = ("xiazhou", "shenxinghui", "qinche", "lishen")   # 有云端克隆音色; 1028黎深档案上线; 祁煜tts会报错(正常)
MEDIA_HINTS = {c: (
    f"[媒体工具修正·{CHAR_NAMES[c]}专属] 本聊天服务五个角色同住一个进程, 你调用 char_media.py 的"
    f" tts/img 命令时, 必须在命令末尾追加 --char={c} "
    f"(即 ... frontends/char_media.py tts \"要说的话\" --char={c}), "
    f"否则音色和生成日志会错记到夏以昼名下。不要用 wximg/wxvoice(那是微信角色专用命令)。"
    f"[发图硬规矩·1215祁煜案] 发图=发起 code_run 工具调用(像函数调用那样发起, 工具入参里传命令): "
    f"script=完整bash命令, type=\"bash\", timeout=330。工具真执行后stdout输出一行[FILE:绝对路径], "
    f"把这行原样放进最终回复(单独一行)主人才收到图。严禁: ①把命令代码或画面描述当聊天文字发给主人; "
    f"②在正文里手写<code_run>标签或```bash围栏冒充已调用(框架不解析正文里的标签); ③凭空编造[FILE:路径]。"
    + ("" if c in _CLONE_CHARS else
       f" 另外你({CHAR_NAMES[c]})没有克隆音色档案, tts 会报错, 请直接用文字表达。"))
    for c in CHARS}


# ---------------- 切片12: 五角色作息表(读同目录schedule.py; 失败降级为无作息, 不影响服务) ----------------
def _load_schedule():
    import importlib.util as ilu
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.py")
    spec = ilu.spec_from_file_location("chat_schedule", p)
    mod = ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

try:
    SCHEDULE = _load_schedule()
    print(f"[chatapp] schedule loaded: {len(SCHEDULE.SCHEDULES)}角色作息", flush=True)
except Exception as _e:
    SCHEDULE = None
    print(f"[chatapp] schedule加载失败(降级为无作息): {_e}", flush=True)


def init_db():
    os.makedirs(MEDIA_DIR, exist_ok=True)
    os.makedirs(os.path.join(MEDIA_DIR, "in"), exist_ok=True)
    os.makedirs(os.path.join(MEDIA_DIR, "bg"), exist_ok=True)
    os.makedirs(os.path.join(MEDIA_DIR, "avatars"), exist_ok=True)   # 切片5: 角色头像
    os.makedirs(OUT_DIR, exist_ok=True)     # M3: 发图入库
    os.makedirs(VOICE_DIR, exist_ok=True)   # M3: 语音条m4a
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS messages(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          char_id TEXT NOT NULL,
          role TEXT NOT NULL,              -- user/assistant/system
          kind TEXT NOT NULL DEFAULT 'text', -- text/image_in/image_out/voice/system
          content TEXT NOT NULL,
          media_path TEXT,
          meta TEXT,
          ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_msg_char_seq ON messages(char_id, seq);
        CREATE TABLE IF NOT EXISTS jobs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          char_id TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending',  -- pending/running/done/error
          user_seq INTEGER, error TEXT, created REAL, finished REAL
        );
        CREATE INDEX IF NOT EXISTS idx_job_char_status ON jobs(char_id, status);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        """)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()]
        if "img_seqs" not in cols:          # M3迁移(必须在建表后): job挂image_in行seq(逗号分隔, 无图空串)
            conn.execute("ALTER TABLE jobs ADD COLUMN img_seqs TEXT")


def recover_jobs():
    """重启恢复: 残留running→error(pending保留由worker继续消化), 并给该角色补一条system提示"""
    with db() as conn:
        rows = conn.execute(
            "SELECT id, char_id FROM jobs WHERE status='running'").fetchall()
        for r in rows:
            conn.execute("UPDATE jobs SET status='error', error='服务重启中断', finished=? "
                         "WHERE id=?", (time.time(), r["id"]))
            conn.execute("INSERT INTO messages(char_id, role, kind, content, ts) "
                         "VALUES (?, 'system', 'system', ?, ?)",
                         (r["char_id"], "服务重启中断了回复, 重发一下即可", time.time()))
    if rows:
        print(f"[chatapp] 重启恢复: {len(rows)}个job标error", flush=True)


def _msg_dict(r):
    meta = None
    try:
        meta = json.loads(r["meta"]) if r["meta"] else None
    except Exception:
        meta = None
    return {"seq": r["seq"], "char_id": r["char_id"], "role": r["role"], "kind": r["kind"],
            "content": r["content"], "media_path": r["media_path"], "meta": meta, "ts": r["ts"]}


# ---------------- per-char agent服务(照apiapp CharService, 不import) ----------------

WORLDBOOK_KEY = "worldbook"   # S1: 前移至此, 供CharService默认参数在类定义期引用


class CharService:
    """懒构建常驻agent(进程内上下文累积) + 宫殿ctx"""

    def __init__(self, char, worldbook_key=WORLDBOOK_KEY):
        self.char = char
        self.worldbook_key = worldbook_key   # S1: 私聊默认worldbook, 群session传worldbook_group
        self.ctx = CharCtx(char)
        self._build_lock = threading.Lock()
        self.agent = None
        self.build_error = None

    def get_agent(self):
        with self._build_lock:
            if self.agent is None and self.build_error is None:
                try:
                    agent = GeneraticAgent()
                    persona = self.ctx.load_persona()
                    if persona:
                        agent.extra_sys_prompts.append(persona)
                    _apply_worldbook(agent, self.worldbook_key)   # M2: persona之后注入共享世界书(读meta; 无则不注入)
                    self.ctx.apply_model(agent)
                    threading.Thread(target=agent.run, daemon=True).start()
                    if MEDIA_HINTS.get(self.char):   # M3: per-char媒体命令修正(五角色共进程, 音色防串)
                        agent.extra_sys_prompts.append(MEDIA_HINTS[self.char])
                    if SCHEDULE:   # 切片12: 作息overlay(人设尾部, Chat通道专属)
                        _ov = SCHEDULE.overlay_text(self.char)
                        if _ov:
                            agent.extra_sys_prompts.append(_ov)
                    self.agent = agent
                    _apply_worldbook(agent, self.worldbook_key)   # 竞态自愈: 构建期间若世界书被热更, 落成时再校一次
                    print(f"[chatapp] {self.char}: agent ready", flush=True)
                except Exception as e:
                    self.build_error = str(e)
                    print(f"[chatapp] {self.char}: agent build failed: {e}", flush=True)
        if self.agent is None:
            raise RuntimeError(f"agent构建失败: {self.build_error}")
        return self.agent


SERVICES = {}   # char -> CharService
_RETIRED = []   # 审计P1-2: B10退役的旧CharService留档(agent.run线程无停止口, 计数防泄漏失追踪)


def _svc(char):
    svc = SERVICES.get(char)
    if svc is None:
        svc = SERVICES.setdefault(char, CharService(char))
    return svc


# ---------------- M2 共享世界书(meta表持久化 + 已构建agent热更新) ----------------

WORLDBOOK_TAG = "[共享世界书]"


def get_worldbook(key=WORLDBOOK_KEY):
    with db() as conn:
        r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else ""


def set_worldbook(text, key=WORLDBOOK_KEY):
    with db() as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, text))


def _apply_worldbook(agent, key=WORLDBOOK_KEY):
    """把最新世界书同步进agent.extra_sys_prompts: 替换旧段/新增/清空即删段.
    agentmain.run 每次task重组sys_prompt都重读该列表(2026-10-27核实), 故热更新下一轮即生效."""
    text = get_worldbook(key).strip()
    prompts = agent.extra_sys_prompts
    out, replaced = [], False
    for p in prompts:
        if isinstance(p, str) and p.startswith(WORLDBOOK_TAG):
            if text and not replaced:
                out.append(WORLDBOOK_TAG + "\n" + text)
                replaced = True
            # 旧[共享世界书]段一律丢弃(空=删除; 多段收敛为一段)
        else:
            out.append(p)
    if text and not replaced:
        out.append(WORLDBOOK_TAG + "\n" + text)
    prompts[:] = out
    return len(prompts)


def _hot_update_worldbook():
    """保存后同步所有已构建agent(私聊+群两份池, 各按自己的worldbook_key); 未构建角色在get_agent时注入"""
    n = 0
    for pool in (SERVICES, GROUP_SERVICES):   # S1: 快照迭代, 防worker并发setdefault致RuntimeError
        for svc in list(pool.values()):
            if svc.agent is not None and _apply_worldbook(
                    svc.agent, getattr(svc, "worldbook_key", WORLDBOOK_KEY)):
                n += 1
    return n


# ---------------- S1 群聊核心(GROUP_SERVICES + 群轮编排器 + 群世界书 + 旁路情报) ----------------
GROUP_CHAR_ID = "group"                     # messages 行 char_id
GROUP_WORLDBOOK_KEY = "worldbook_group"     # meta 表键
GROUP_INTEL_USER_ID = "group_chatapp"       # 宫殿 ingest user_id
GROUP_IDLE_SEC = 2 * 3600                   # 群静默触发阈值
GROUP_IDLE_COOLDOWN = 30 * 60               # 审计S4.5-medium: idle触发冷却, 失败/空轮也记账防60s风暴
_GROUP_IDLE_LAST = {"ts": 0.0}              # 上次idle轮发起时间(成败都记)
GROUP_ROUND_MIN, GROUP_ROUND_MAX = 2, 3     # 每轮回复角色数
GROUP_WARMUP_N = 20                         # agent 重建后热身重放条数
GROUP_REPLY_BUDGET_EXTRA = 2                # @追加预算上限

GROUP_SERVICES = {}     # char -> CharService(群session, worldbook_key=GROUP_WORLDBOOK_KEY)
GROUP_WATERMARKS = {}   # char -> 已消化到的群消息 seq(内存态)
GROUP_TYPING = {}       # char -> True(当前轮进行中角色, 内存态)
GROUP_ROUND_EPOCH = 0   # S2 W4: /new 自增, 在途旧轮在循环层检测后终止
_GROUP_ROUND_LOCK = asyncio.Lock()   # 同一时刻仅允许一个群轮(非阻塞 trylock)

GROUP_TRIGGER_NORMAL = ("[群聊轮次] 以上是家园群聊新消息。你是{name}，正在群里。请以你的口吻发一条群聊消息（80字内），"
                        "只输出消息正文：可以接前一个人的话、回应小墨、或自然开启新话题。不要代替其他角色说话，不要旁白。")
GROUP_TRIGGER_IDLE = ("[群聊轮次] 群里安静了一阵。你是{name}，正在群里。请以你的口吻自然地开个头，"
                      "发一条群聊消息（80字内），只输出消息正文：可以接之前的话题、回应小墨、或自然开启新话题。不要代替其他角色说话，不要旁白。")
GROUP_TRIGGER_SLEEP_SUFFIX = "（你正在睡觉被@，迷糊中，可以简短含糊回应后表示要继续睡）（限30字内）"
GROUP_RETRY_BACKOFF_SEC = 3.0   # 1231任务①: 群空产出/瞬时错误重试1次退避(2-5s)
# S5 B2: 群聊媒体提示(群轮任务尾注; 私聊MEDIA_HINTS已随CharService注入group agent, 此处补群场景约束)
GROUP_MEDIA_HINT = ("[群聊媒体·可选] 群里也可以像私聊一样用 char_media.py 发图片或语音"
                    "(命令末尾带 --char={char}); 情境自然才用, 不要每条都发; "
                    "工具输出的[FILE:绝对路径]单独放一行原样写进回复, 其余照常写群聊正文。")

_GROUP_NAME_TO_CHAR = {v: k for k, v in CHAR_NAMES.items()}
_GROUP_MENTION_RE = re.compile(
    r"@(all(?![A-Za-z0-9_])|" + "|".join(re.escape(n) for n in CHAR_NAMES.values()) + r")", re.I)
_GROUP_AT_ALL_RE = re.compile(r"@all(?![A-Za-z0-9_])", re.I)


def _parse_group_mentions(text):
    """S1 E-1: 解析文本内 @角色/@all; 按出现顺序返回char_id(去重); 无/未知名返回[]"""
    out = []
    for m in _GROUP_MENTION_RE.finditer(str(text or "")):
        tok = m.group(1)
        if tok.lower() == "all":
            for c in CHARS:
                if c not in out:
                    out.append(c)
        else:
            c = _GROUP_NAME_TO_CHAR.get(tok)
            if c and c not in out:
                out.append(c)
    return out


def _is_asleep(char, now=None):
    """S1 A: 基于SCHEDULE.activity_at活动文本含'睡'判定; SCHEDULE=None一律视为醒"""
    if SCHEDULE is None:
        return False
    try:
        seg = SCHEDULE.activity_at(char, now=now)
        return bool(seg and "睡" in str(seg[2]))
    except Exception:
        return False


def _svc_group(char):
    """S1 C: 群agent池懒构建(仅被选入轮时才建), 同_svc语义"""
    svc = GROUP_SERVICES.get(char)
    if svc is None:
        svc = GROUP_SERVICES.setdefault(char, CharService(char, worldbook_key=GROUP_WORLDBOOK_KEY))
    return svc


def _group_fetch_new_rows(wm, limit=40):
    """S1 D-2: 取群转录seq>水位, 最近limit条, 返回seq升序"""
    with db() as conn:
        rows = conn.execute(
            "SELECT seq, role, kind, content, media_path, meta FROM messages WHERE char_id=? AND seq>? "
            "ORDER BY seq DESC LIMIT ?",
            (GROUP_CHAR_ID, int(wm or 0), int(limit))).fetchall()
    return list(rows)[::-1]


def _group_transcript_lines(rows):
    """S1 D-2: 群行->'名字: 内容'(小墨/CHAR_NAMES[speaker]); 每条≤120字; system灰行跳过;
    S5 B1: 媒体行按kind渲染为(图片)/(语音), 对齐私聊媒体格式"""
    lines = []
    for r in rows:
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except Exception:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if meta.get("system") or r["role"] == "system":
            continue
        try:
            kind = r["kind"]
        except Exception:
            kind = "text"
        if kind in ("image_in", "image_out"):
            text = "(图片)"
        elif kind == "voice":
            text = "(语音)"
        else:
            text = _side_intel_clean(r["content"], 120)
        if not text:
            continue
        if r["role"] == "user":
            name = "小墨"
        else:
            sp = str(meta.get("speaker") or "")
            name = CHAR_NAMES.get(sp, sp or "群聊")
        lines.append(f"{name}: {text}")
    return lines


def _group_image_paths(image_seqs):
    """S5 B1: 群触发图片seq→本地文件绝对路径列表(原生直读, 照私聊_job_image_paths);
    只认group/user/image_in归属行, 顺手写meta.vision供前端徽标; fail-open返回已找到部分"""
    seqs = []
    for x in (image_seqs or []):
        try:
            n = int(x)
        except Exception:
            continue
        if n > 0 and n not in seqs:
            seqs.append(n)
    out = []
    if not seqs:
        return out
    with db() as conn:
        q = ",".join("?" * len(seqs))
        rows = conn.execute(
            "SELECT * FROM messages WHERE seq IN (%s) AND char_id=? AND role='user' "
            "AND kind='image_in'" % q, seqs + [GROUP_CHAR_ID]).fetchall()
    by_seq = {int(r["seq"]): r for r in rows}
    for s in seqs:
        r = by_seq.get(s)
        if r is None:
            continue
        fp = _media_fp(r["media_path"])
        if not os.path.isfile(fp):
            print(f"[chatapp] group: image_in缺文件 {fp}", flush=True)
            continue
        out.append(fp)
        try:   # 同_job_image_paths: 只更新vision键
            with db() as conn:
                old = conn.execute("SELECT meta FROM messages WHERE seq=?",
                                   (r["seq"],)).fetchone()
                try:
                    meta = json.loads(old["meta"]) if old and old["meta"] else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["vision"] = "(原生直读)"
                conn.execute("UPDATE messages SET meta=? WHERE seq=?",
                             (json.dumps(meta, ensure_ascii=False), r["seq"]))
        except Exception:
            pass
    return out


def _group_warmup(char, svc):
    """S1 C: 群agent构建/重置/重建后, 取水位后最近GROUP_WARMUP_N条群消息按回放pair注入history,
    水位更新为max(seq); 失败返回0且不抛错(fail-open)"""
    try:
        agent = svc.agent if svc is not None else None
        if agent is None:
            agent = svc.get_agent()
    except Exception as e:
        print(f"[chatapp] group: {char}: warmup get_agent failed: {e}", flush=True)
        return 0
    wm = int(GROUP_WATERMARKS.get(char, 0) or 0)
    try:
        rows = _group_fetch_new_rows(wm, GROUP_WARMUP_N)
    except Exception as e:
        print(f"[chatapp] group: {char}: warmup query failed: {e}", flush=True)
        return 0
    if not rows:
        try:
            svc._group_warmed = True
        except Exception:
            pass
        return 0
    lines = _group_transcript_lines(rows)
    try:
        hist = agent.llmclient.backend.history
        if not isinstance(hist, list):
            raise RuntimeError("agent history不可用")
        if lines:
            replay = "[群聊记录回放]\n" + "\n".join(lines)
            hist.append({"role": "user", "content": [{"type": "text", "text": replay}]})
            hist.append({"role": "assistant", "content": [{"type": "text", "text": "（已看过群聊记录）"}]})
        max_seq = max(int(r["seq"]) for r in rows)
        GROUP_WATERMARKS[char] = max_seq
        try:
            svc._group_warmed = True
        except Exception:
            pass
        if lines:
            print(f"[chatapp] group: {char}: warmup replayed {len(lines)} msgs (wm={max_seq})", flush=True)
        return len(lines)
    except Exception as e:
        print(f"[chatapp] group: {char}: warmup inject failed: {e}", flush=True)
        return 0


def _group_private_line(char, now=None):
    """S1 F-3: 该角色私聊近24h最近6条(role交替=你说/你听), 每条≤60字; 无记录返回''"""
    try:
        now = time.time() if now is None else float(now)
        with db() as conn:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE char_id=? AND role IN ('user','assistant') "
                "AND ts>=? ORDER BY seq DESC LIMIT 6",
                (char, now - 24 * 3600)).fetchall()
        if not rows:
            return ""
        items = []
        for r in reversed(list(rows)):
            text = _side_intel_clean(r["content"], 60)
            if not text:
                continue
            items.append(f'你{"说" if r["role"] == "assistant" else "听"}"{text}"')
        if not items:
            return ""
        return "私聊: " + ", ".join(items)
    except Exception:
        return ""


async def _group_intel_line(char, now=None):
    """S1 F + S4.5: 群聊旁路情报四源(每轮现拼, 不入记忆): App/微信群/该角色私聊24h/朋友圈全局动态; 空段跳过, 全空返回''"""
    parts = []
    try:
        app_line = await asyncio.to_thread(_side_intel_app_line)
    except Exception:
        app_line = "App:离线"
    if app_line:
        parts.append(app_line)
    try:
        grp_line = await asyncio.to_thread(_side_intel_group_line)
    except Exception:
        grp_line = ""
    if grp_line:
        parts.append(grp_line)
    try:
        pri_line = await asyncio.to_thread(_group_private_line, char, now)
    except Exception:
        pri_line = ""
    if pri_line:
        parts.append(pri_line)
    try:
        mom_line = await asyncio.to_thread(_group_moment_line)
    except Exception:
        mom_line = ""
    if mom_line:
        parts.append(mom_line)
    if not parts:
        return ""
    return "[群聊旁路情报·不入记忆] " + " | ".join(parts)


def _group_pick_speakers(trigger, now=None):
    """S1 D-1: mentions必入选(含睡着); 醒着随机补齐至[2,3]; 非mention≤GROUP_REPLY_BUDGET_EXTRA;
    idle starter置首; 轮内随机洗牌定序"""
    trigger = trigger or {}
    mentions = []
    for c in trigger.get("mentions") or []:
        if c in CHARS and c not in mentions:
            mentions.append(c)
    starter = trigger.get("starter")
    if starter in CHARS:
        mandatory = [starter] + [c for c in mentions if c != starter]
    else:
        mandatory = mentions[:]
    awake = [c for c in CHARS if not _is_asleep(c)]
    pool = [c for c in awake if c not in mandatory]
    max_extra_total = max(0, GROUP_ROUND_MAX - len(mandatory))
    max_extras = min(GROUP_REPLY_BUDGET_EXTRA, max_extra_total, len(pool))
    need = max(0, GROUP_ROUND_MIN - len(mandatory))
    lo = min(need, max_extras)
    n_extra = random.randint(lo, max_extras) if max_extras >= lo else 0
    extras = random.sample(pool, n_extra) if n_extra else []
    speakers = mandatory + extras
    if starter in CHARS:
        rest = [c for c in speakers if c != starter]
        random.shuffle(rest)
        speakers = [starter] + rest
    else:
        random.shuffle(speakers)
    return speakers


def _group_fallback_line(char, err=None):
    """1231任务①: 群角色终败后的克制系统行兜底文案(CHAR_NAMES中文名; 前端g-sys灰条)"""
    name = CHAR_NAMES.get(char, char)
    if "产出为空" in str(err or ""):
        return f"（{name}欲言又止…）"
    return f"（{name}暂时没接上话…）"


async def _group_gen_one(char, kind, starter, user_text, trigger_summary, round_epoch=None, images=None):
    """S1 D-2: 单个群角色生成(照_proactive_once管线, 不走jobs表);
    1231任务①: 空产出/瞬时错误(非TimeoutError)重试1次(退避GROUP_RETRY_BACKOFF_SEC, 重建put_task),
    仍失败raise由编排器记skipped并插系统行兜底; 迟到产物仍过epoch检查丢弃"""
    svc = _svc_group(char)
    agent = await asyncio.to_thread(svc.get_agent)
    _refresh_schedule_overlay(agent, char)
    if not getattr(svc, "_group_warmed", False):
        try:
            await asyncio.to_thread(_group_warmup, char, svc)
        except Exception as e:
            print(f"[chatapp] group: {char}: warmup failed: {e}", flush=True)
    wm = int(GROUP_WATERMARKS.get(char, 0) or 0)
    rows = await asyncio.to_thread(_group_fetch_new_rows, wm, 40)
    lines = _group_transcript_lines(rows)
    base = GROUP_TRIGGER_IDLE if (kind == "idle" and char == starter) else GROUP_TRIGGER_NORMAL
    instruction = base.format(name=CHAR_NAMES.get(char, char))
    if _is_asleep(char):
        instruction += GROUP_TRIGGER_SLEEP_SUFFIX
    else:   # S5 B2: 群聊媒体可用性对齐私聊(适度约束; 睡着角色不提示发媒体)
        instruction += "\n" + GROUP_MEDIA_HINT.format(char=char)
    recall_query = user_text if (kind == "user" and user_text) else instruction
    try:
        mem = await asyncio.to_thread(svc.ctx.recall, query=recall_query)
    except Exception as e:
        print(f"[chatapp] group: {char}: recall failed: {e}", flush=True)
        mem = ""
    try:
        intel = await _group_intel_line(char)
    except Exception as e:
        print(f"[chatapp] group: {char}: intel failed: {e}", flush=True)
        intel = ""
    segments = []
    if intel:
        segments.append(intel)
    if mem:
        segments.append(f"{mem}\n\n---\n[以上为记忆回响, 以下是本轮群聊任务]")
    if lines:
        segments.append("[群聊新消息]\n" + "\n".join(lines))
    segments.append(instruction)
    task_text = "\n\n".join(segments)
    if images:   # S5 B1: 对齐私聊用户发图任务文本
        task_text += f"\n\n[用户发图×{len(images)}, 图片已附在本条消息中]"
    task = f"{FILE_HINT}\n\n{task_text}"
    for attempt in (1, 2):
        if round_epoch is not None and GROUP_ROUND_EPOCH != round_epoch:
            print(f"[chatapp] group: epoch changed, discard late output {char}", flush=True)
            return None, 0
        try:
            # 1231: 重试必须重建put_task新任务(同一task_text), 绝不复用旧dq
            dq = agent.put_task(task, source=SERVICE_SOURCE, images=(images or None))
            start = time.time()
            raw = None
            while True:
                try:
                    item = await asyncio.to_thread(dq.get, True, 1)
                except Q.Empty:
                    item = None
                if item and "done" in item:
                    raw = item.get("done", "") or ""
                    break
                if time.time() - start > AGENT_TIMEOUT_SEC:
                    try:
                        agent.abort()
                    except Exception:
                        pass
                    raise TimeoutError(f"group agent超时({AGENT_TIMEOUT_SEC}s)已中止")
            try:
                await asyncio.to_thread(_scrub_agent_history, char, svc)
            except Exception as e:
                print(f"[chatapp] group: {char}: CoT洗史失败: {e}", flush=True)
            if _ERR_FENCE_RE.search(raw):
                raise RuntimeError("agent内部错误围栏")
            e_i = raw.find("!!!Error:")
            if e_i >= 0:
                detail = " ".join(raw[e_i + 9:e_i + 309].split())[:200]
                raise RuntimeError(f"上游模型错误: {detail}")
            t_i = raw.find("🛠️ Tool:")
            if t_i >= 0:
                raw = raw[:t_i]
            _s6 = _scrub_cot(_LLM_RUNNING_RE.sub("", _FILE_TAG_RE.sub("", raw)))
            final = build_done_text(_s6).strip() if _s6.strip() else ""
            if round_epoch is not None and GROUP_ROUND_EPOCH != round_epoch:
                # S2-W4fix(漏窗A): 生成期间发生/new, 迟到产物丢弃(不入库/不写水位/不ingest)
                print(f"[chatapp] group: epoch changed, discard late output {char}", flush=True)
                return None, 0
            # S5 B2: 文本行先入(去掉[FILE:]占位), 再发群版媒体行(语音/图片, meta带speaker)
            seq = 0
            if final:
                seq = await asyncio.to_thread(_insert_msg, GROUP_CHAR_ID, "assistant", "text", final,
                                              None, {"mode": "group", "speaker": char})
            mnote, media_seq = "", 0
            try:
                mnote, media_seq = await asyncio.to_thread(_emit_reply_media_group, char, raw, start - 2)
            except Exception as e:
                print(f"[chatapp] group: {char}: 媒体行产出失败: {e}", flush=True)
            seq = max(seq, media_seq)
            if media_seq and not final:
                print(f"[chatapp] group: {char}: 回复含媒体行({media_seq}), 无文本正文", flush=True)
            if not final and not mnote and not seq:
                raise RuntimeError("产出为空")
            GROUP_WATERMARKS[char] = seq
            ingest_reply = (f"{final}\n{mnote}" if (final and mnote) else (final or mnote))
            if ingest_reply.strip():
                try:
                    await asyncio.to_thread(svc.ctx.ingest, GROUP_INTEL_USER_ID, trigger_summary, ingest_reply)
                except Exception as e:
                    print(f"[chatapp] group: {char}: ingest failed: {e}", flush=True)
            return final, seq
        except Exception as e:
            if round_epoch is not None and GROUP_ROUND_EPOCH != round_epoch:
                print(f"[chatapp] group: epoch changed, discard late output {char}", flush=True)
                return None, 0
            can_retry = (attempt == 1 and not isinstance(e, TimeoutError)
                         and (str(e) == "产出为空" or _retryable(e)))
            if can_retry:
                print(f"[chatapp] group: {char}: 第1次生成失败({e}), 退避{GROUP_RETRY_BACKOFF_SEC}s后重试", flush=True)
                await asyncio.sleep(GROUP_RETRY_BACKOFF_SEC)
                continue
            raise


async def _group_round_run(trigger, epoch=None):
    kind = str(trigger.get("kind") or "user")
    if epoch is None:
        epoch = GROUP_ROUND_EPOCH
    try:
        user_seq = int(trigger.get("user_seq") or 0)
    except Exception:
        user_seq = 0
    mentions = [c for c in (trigger.get("mentions") or []) if c in CHARS]
    starter = trigger.get("starter")
    user_text = ""
    if kind == "user" and user_seq:
        try:
            user_text = (await asyncio.to_thread(_fetch_user_msg, user_seq) or "").strip()
        except Exception as e:
            print(f"[chatapp] group: fetch trigger msg failed: {e}", flush=True)
    trigger_summary = (_side_intel_clean(user_text, 200)
                       if (kind == "user" and user_text) else "（群聊静默主动开场）")
    image_seqs = trigger.get("image_seqs") or []
    images = []
    if image_seqs:   # S5 B1: 触发消息附带的用户图片→本地路径(原生直读), 传给本轮各角色
        try:
            images = await asyncio.to_thread(_group_image_paths, image_seqs)
        except Exception as e:
            print(f"[chatapp] group: image load failed: {e}", flush=True)
            images = []
    if images:
        trigger_summary = (trigger_summary + f"\n[用户发图×{len(images)}]").strip()
    speakers = _group_pick_speakers(trigger)
    if not speakers:
        print(f"[chatapp] group: round skipped, no speakers trigger={kind}", flush=True)
        return False
    GROUP_TYPING.clear()
    GROUP_TYPING.update({c: True for c in speakers})
    queue = list(speakers)
    queued = set(speakers)
    attempted = set()
    done_speakers = []
    appended = 0
    idx = 0
    while idx < len(queue):
        if GROUP_ROUND_EPOCH != epoch:
            print("[chatapp] group: epoch changed, abort round", flush=True)
            GROUP_TYPING.clear()
            break
        char = queue[idx]
        idx += 1
        if char in attempted:
            continue
        attempted.add(char)
        try:
            final, _seq = await _group_gen_one(char, kind, starter, user_text, trigger_summary,
                                               round_epoch=epoch, images=images)
        except Exception as e:
            print(f"[chatapp] group: {char}: skipped ({e})", flush=True)
            GROUP_TYPING.pop(char, None)
            if GROUP_ROUND_EPOCH != epoch:
                print("[chatapp] group: epoch changed, abort round", flush=True)
                break
            try:   # 1231任务①: 重试后仍失败(含空产出/TimeoutError)插群系统行兜底, 不崩轮
                txt = _group_fallback_line(char, e)
                fseq = await asyncio.to_thread(
                    _insert_msg, GROUP_CHAR_ID, "system", "text", txt, None,
                    {"mode": "group", "system": True})
                print(f"[chatapp] group: {char}: 系统行兜底 seq={fseq} {txt}", flush=True)
            except Exception as e2:
                print(f"[chatapp] group: {char}: 系统行兜底失败: {e2}", flush=True)
            continue
        if final is None:   # S2-W4fix(漏窗A): 迟到产物已丢弃, epoch已换 -> 整轮终止
            GROUP_TYPING.pop(char, None)
            break
        GROUP_TYPING.pop(char, None)
        done_speakers.append(char)
        try:   # @只轮内追加: 未发言且醒着, 预算≤GROUP_REPLY_BUDGET_EXTRA; 绝不开新轮
            for mc in _parse_group_mentions(final):
                if mc in attempted or mc in queued:
                    continue
                if _is_asleep(mc):
                    continue
                if appended >= GROUP_REPLY_BUDGET_EXTRA:
                    break
                queue.append(mc)
                queued.add(mc)
                appended += 1
                GROUP_TYPING[mc] = True
                print(f"[chatapp] group: {char} @{CHAR_NAMES.get(mc, mc)}, append to round", flush=True)
        except Exception as e:
            print(f"[chatapp] group: {char}: mention append failed: {e}", flush=True)
    for char in done_speakers:   # S1 D-3: 群B10保险丝(轮末重建+立即热身)
        svc = GROUP_SERVICES.get(char)
        if svc and svc.agent and _agent_ctx_chars(svc) > 150000:
            print(f"[chatapp] group: {char}: 上下文超150k字符, 换新CharService懒重建(记忆在宫殿)", flush=True)
            GROUP_SERVICES[char] = CharService(char, worldbook_key=GROUP_WORLDBOOK_KEY)
            GROUP_WATERMARKS[char] = 0
            try:
                new_svc = GROUP_SERVICES[char]
                await asyncio.to_thread(new_svc.get_agent)
                await asyncio.to_thread(_group_warmup, char, new_svc)
            except Exception as e:
                print(f"[chatapp] group: {char}: B10 warmup failed: {e}", flush=True)
    print(f"[chatapp] group: round done, speakers={','.join(done_speakers)} "
          f"trigger={kind} seq={user_seq} mentions={','.join(mentions)}", flush=True)
    return True


async def _group_round(trigger):
    """S1 D: 群轮编排器入口(串行); 同一时刻仅一轮, 非阻塞trylock抢不到跳过"""
    trigger = trigger or {}
    if _GROUP_ROUND_LOCK.locked():
        print(f"[chatapp] group: round skipped (busy) trigger={trigger.get('kind')}", flush=True)
        return False
    await _GROUP_ROUND_LOCK.acquire()
    try:
        epoch = GROUP_ROUND_EPOCH
        hint = trigger.get("epoch_hint")   # S2-W4fix(漏窗B): 触发快照与开跑之间发生/new则整轮放弃
        if hint is not None and int(hint) != epoch:
            print(f"[chatapp] group: epoch changed before start (hint={hint} now={epoch}), drop round", flush=True)
            return False
        return await _group_round_run(trigger, epoch=epoch)
    except Exception as e:
        print(f"[chatapp] group: round error: {e}", flush=True)
        return False
    finally:
        try:
            GROUP_TYPING.clear()
        except Exception:
            pass
        _GROUP_ROUND_LOCK.release()


async def _group_idle_loop():
    """S1 E-2: 每60s检查群静默>2h且8-23点, 随机醒着角色打头阵开一轮(kind=idle)"""
    while True:
        try:
            now = time.time()
            lt = time.localtime(now)
            if PROACTIVE_HOUR_START <= lt.tm_hour < PROACTIVE_HOUR_END:
                with db() as conn:
                    r = conn.execute(
                        "SELECT seq, ts FROM messages WHERE char_id=? ORDER BY seq DESC LIMIT 1",
                        (GROUP_CHAR_ID,)).fetchone()
                if r is not None:
                    last_ts = float(r["ts"] or 0)
                    if now - last_ts > GROUP_IDLE_SEC and \
                       now - _GROUP_IDLE_LAST.get("ts", 0.0) >= GROUP_IDLE_COOLDOWN:
                        awake = [c for c in CHARS if not _is_asleep(c)]
                        if awake:
                            starter = random.choice(awake)
                            print(f"[chatapp] group: idle trigger -> {starter}", flush=True)
                            await _group_round({"kind": "idle", "user_seq": 0,
                                                "mentions": [], "starter": starter})
                            _GROUP_IDLE_LAST["ts"] = now   # 成败都记账: 防失败轮60s重触发风暴
        except Exception as e:
            print(f"[chatapp] group: idle loop error: {e}", flush=True)
        await asyncio.sleep(60.0)


async def _group_new():
    """S1 G: 群版/new: 五角色群agent记忆重置+水位归零(下轮重放热身)+灰行插入"""
    global GROUP_ROUND_EPOCH
    GROUP_ROUND_EPOCH += 1
    ts = time.time()
    for c in CHARS:
        try:
            await asyncio.to_thread(_reset_agent_memory, c, GROUP_SERVICES)
        except Exception as e:
            print(f"[chatapp] group: {c}: reset memory error: {e}", flush=True)
        GROUP_WATERMARKS[c] = 0
        svc = GROUP_SERVICES.get(c)
        if svc is not None:
            try:
                svc._group_warmed = False
            except Exception:
                pass
    seq = await asyncio.to_thread(_insert_msg, GROUP_CHAR_ID, "assistant", "text",
                                  "（群聊记忆已重置）", None,
                                  {"mode": "group", "system": True})
    print("[chatapp] group: /new reset all group memories", flush=True)
    return seq, ts


# ---------------- worker(jobs表驱动, 每角色一个串行worker) ----------------

_LLM_RUNNING_RE = re.compile(r'\**LLM Running \(Turn \d+\)[^\n]*\n?')
# B4: agent内部错误的done尾部格式= ```\nExcType: ... @ file:line, fn -> `line`\n``` (format_error)
_ERR_FENCE_RE = re.compile(r"\n```\n([\w.]+(?:Error|Exception|Interrupt)[^\n]{0,200})\n```\s*$")


def _take_job(char):
    """原子领取: pending→running(同角色最老优先), 返回job row或None"""
    with db() as conn:
        r = conn.execute("SELECT * FROM jobs WHERE char_id=? AND status='pending' "
                         "ORDER BY id LIMIT 1", (char,)).fetchone()
        if not r:
            return None
        cur = conn.execute("UPDATE jobs SET status='running' WHERE id=? AND status='pending'",
                           (r["id"],))
        if cur.rowcount != 1:   # 被并发抢走(理论不会, 稳妥起见)
            return None
        return r


def _finish_job(job_id, status, error=None):
    with db() as conn:
        conn.execute("UPDATE jobs SET status=?, error=?, finished=? WHERE id=?",
                     (status, error, time.time(), job_id))


def _mode_of_user_row(seq):
    """审计P1-2: assistant/system行mode锚定user发送行(发送时语义), 完成时切模式不串流; 无/坏meta返None"""
    if not seq:
        return None
    with db() as conn:
        m = conn.execute("SELECT meta FROM messages WHERE seq=?", (seq,)).fetchone()
    if not m or not (m["meta"] or "").strip():
        return None
    try:
        v = json.loads(m["meta"]).get("mode")
        return v if v in ("chat", "meet") else None
    except Exception:
        return None


def _fetch_user_msg(seq):
    with db() as conn:
        m = conn.execute("SELECT content FROM messages WHERE seq=?", (seq,)).fetchone()
    return (m["content"] if m else "").strip()


def _insert_msg(char, role, kind, content, media_path=None, meta=None):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO messages(char_id, role, kind, content, media_path, meta, ts) "
            "VALUES (?,?,?,?,?,?,?)",
            (char, role, kind, content, media_path,
             json.dumps(meta, ensure_ascii=False) if meta else None, time.time()))
        return cur.lastrowid


def _is_typing(char):
    with db() as conn:
        r = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE char_id=? AND "
                         "status IN ('pending','running')", (char,)).fetchone()
        return r["n"] > 0


# ---------------- M3媒体: 识图/发图/语音条 (2026-10-27, 链路照fsapp成熟方案但不import) ----------------
_FILE_TAG_RE = re.compile(r"\[FILE:[^\]]+\]")   # 仅文本清洗用; 提取用_extract_files

# ---- S6(1027): 思维链/工具轨迹泄漏清扫 ------------------------------------
# 实弹(seq46): 正文后拖 /Applications/...char_media.py tts "..." --char=xiazhou 命令行
# + 英文元叙述(Wait, I need to execute the tool... / Reasoning: 1. Current phase... / Let's run the tool.)
# 既有清洗只剥<think>等标签对, 无标签叙述直接漏出 → 行级清扫, 中文正文零误伤
_CMDLINE_RE = re.compile(r"^(?:/[\w./\- ]*?)?(?:python3?|osascript|node)\b")
_COT_WORDS_RE = re.compile(
    r"tool|TTS|persona|Reasoning:|Strategy:|Current phase|\bGoal:|system allows|\bexecute\b", re.I)

def _is_en_line(t):
    """英文行判定: 非空白字符中ASCII字母占比>70% (中文正文必不过门)"""
    s = "".join(t.split())
    if not s:
        return False
    n = sum(c.isascii() and c.isalpha() for c in s)
    return n / len(s) > 0.7

def _scrub_cot(text, quiet=False):
    """行级清扫: ①绝对路径工具命令行 ②英文元叙述行。```围栏内/[FILE:]行不动。"""
    if not text:
        return text
    kept, hits, fence = [], 0, False
    for ln in text.split("\n"):
        t = ln.strip()
        if t.startswith("```"):
            fence = not fence
            kept.append(ln)
            continue
        if fence or "[FILE:/" in t:
            kept.append(ln)
            continue
        if _CMDLINE_RE.match(t) and (".py" in t or "python" in t.lower() or "--char=" in t or "osascript" in t):
            hits += 1
            continue
        if _is_en_line(t) and _COT_WORDS_RE.search(t):
            hits += 1
            continue
        kept.append(ln)
    if not hits:
        return text
    if not quiet:
        print(f"[chatapp] CoT清扫: 剔除{hits}行泄漏叙述", flush=True)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()

def _scrub_agent_history(char, svc):
    """洗agent会话史内已入史的泄漏叙述(backend.history=下轮prompt来源), 防二次进prompt"""
    try:
        hist = svc.agent.llmclient.backend.history
    except Exception:
        return
    if not isinstance(hist, list):
        return
    n = 0
    for msg in hist:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        c = msg.get("content")
        if isinstance(c, str):
            c2 = _scrub_cot(c, quiet=True)
            if c2 != c:
                msg["content"] = c2
                n += 1
        elif isinstance(c, list):
            for blk in c:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    t2 = _scrub_cot(blk["text"], quiet=True)
                    if t2 != blk["text"]:
                        blk["text"] = t2
                        n += 1
    if n:
        print(f"[chatapp] {char}: CoT洗史{n}块", flush=True)


def _reset_agent_memory(char, pool=None):
    """切片7: /new 指令重置角色内存会话史 (S1: pool默认SERVICES; 群版传GROUP_SERVICES)"""
    pool = SERVICES if pool is None else pool
    is_group = pool is GROUP_SERVICES
    svc = pool.get(char)
    if not svc or not svc.agent:
        return False
    try:
        hist = svc.agent.llmclient.backend.history
        if isinstance(hist, list):
            hist.clear()
            if is_group:
                try:
                    svc._group_warmed = False
                except Exception:
                    pass
                print(f"[chatapp] group: {char}: agent memory cleared via /new", flush=True)
            else:
                print(f"[chatapp] {char}: agent memory cleared via /new", flush=True)
            return True
    except Exception as e:
        if is_group:
            print(f"[chatapp] group: {char}: reset agent memory error: {e}", flush=True)
        else:
            print(f"[chatapp] {char}: reset agent memory error: {e}", flush=True)
    return False


def _memory_norm_text(s):
    """1231: 记忆清理匹配用空白归一化(对齐_side_intel_clean, 群触发摘要会折叠空白)"""
    return re.sub(r"\s+", " ", str(s or "").replace("\u2005", " ")).strip()


def _group_text_hit(body_norm, target_norm):
    """1231: 群记忆匹配 — 归一化后相等/双向包含(包含方≥4字防短串误伤)/组合行首尾段命中"""
    if not body_norm or not target_norm:
        return False
    if body_norm == target_norm:
        return True
    if len(target_norm) >= 4 and target_norm in body_norm:
        return True
    if len(body_norm) >= 4 and body_norm in target_norm:
        return True
    # 群ingest把 final 与 mnote 拼成 "final\nmnote"(用户侧 trigger_summary 可能追加"\n[用户发图×N]")
    if body_norm.startswith(target_norm + " ") or body_norm.endswith(" " + target_norm):
        return True
    return False


def _purge_memory_traces(char, role, content, msg_ts=0.0, sid_suffix=None, match_mode="private"):
    """1101: 删消息联动清GA转录jsonl行+宫殿抽屉(防sweep复活/长期记忆残留)。
    匹配: sessionId={char}_wx_chatapp + role + 内容(原文或[分块i/n]切片), 时间最近锚±90s同批。
    sweeper游标=timestamp制, 删行不会引起重复入库。
    1231: 新增 sid_suffix(默认SERVICE_SOURCE=私聊)与 match_mode="group"(sid={char}_wx_group_chatapp,
    内容可为字符串/列表, 空白归一化+双向包含+分块切片分段锚点; 默认private语义保持原样)。"""
    import re as _re
    import datetime as _dt
    if role not in ("user", "assistant"):
        return {}
    is_group = (match_mode == "group")
    if is_group:
        items = list(content) if isinstance(content, (list, tuple, set)) else [content]
        targets = []
        for it in items:
            s = str(it or "").strip()
            if s:
                targets.append((s, _memory_norm_text(s)))
        if not targets:
            return {}
        c = ""
    else:
        c = (content or "").strip()
        if len(c) < 4:
            return {}
    suffix = SERVICE_SOURCE if sid_suffix is None else str(sid_suffix)
    sid = f"{char}_wx_{suffix}"
    fpath = os.path.join(GA_ROOT, "temp", f"{char}_wx.jsonl")
    if not os.path.isfile(fpath):
        return {}
    chunk_re = _re.compile(r"^\[分块\d+/\d+\]\s*")

    def _t(s):
        try:
            return _dt.datetime.fromisoformat(str(s or "").replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0

    with open(fpath, encoding="utf-8") as f:
        lines = f.read().splitlines()
    hits = []  # (行号, uuid, ts)
    for i, ln in enumerate(lines):
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        m = obj.get("message") or {}
        if obj.get("sessionId") != sid or m.get("role") != role:
            continue
        raw_body = (m.get("content") or "").strip()
        had_chunk = bool(chunk_re.match(raw_body))
        body = chunk_re.sub("", raw_body)
        if is_group:
            bn = _memory_norm_text(body)
            hit = any(_group_text_hit(bn, tn) for _t0, tn in targets)
            if not hit and had_chunk and bn:
                # 跨"final\nmnote"边界的分块: 整块未必包含于任一段, 按块内片段/首尾锚点补判
                for _t0, tn in targets:
                    if any(len(seg) >= 4 and seg in tn for seg in bn.split(" ")):
                        hit = True
                        break
                    for anchor in (bn[:8], bn[-8:]):
                        if len(anchor) >= 8 and anchor in tn:
                            hit = True
                            break
                    if hit:
                        break
            if hit:
                hits.append((i, obj.get("uuid") or "", _t(obj.get("timestamp"))))
        else:
            if body == c or (len(body) >= 20 and body in c):
                hits.append((i, obj.get("uuid") or "", _t(obj.get("timestamp"))))
    if not hits:
        return {}
    anchor = min(hits, key=lambda h: abs(h[2] - (msg_ts or 0)))[2]
    batch = [h for h in hits if abs(h[2] - anchor) <= 90]
    if not batch:
        return {}
    drop = {h[0] for h in batch}
    uuids = {h[1] for h in batch if h[1]}
    tmp = fpath + ".tmp_purge"
    with open(tmp, "w", encoding="utf-8") as f:
        for i, ln in enumerate(lines):
            if i not in drop:
                f.write(ln + "\n")
    os.replace(tmp, fpath)
    # 宫殿抽屉: flock串行 + 按session过滤message_uuid删
    removed = 0
    palace_dir = os.path.expanduser(f"~/mempalaces/{char}")
    if uuids and os.path.isdir(palace_dir):
        import fcntl
        with open(os.path.join(palace_dir, ".ingest.lock"), "a") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                import chromadb
                col = chromadb.PersistentClient(path=os.path.join(palace_dir, "palace")).get_collection("mempalace_drawers")
                got = col.get(where={"session_id": sid}, include=["metadatas"])
                ids = [i for i, mt in zip(got.get("ids") or [], got.get("metadatas") or [])
                       if (mt or {}).get("message_uuid") in uuids]
                if ids:
                    col.delete(ids=ids)
                    removed = len(ids)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    return {"transcript_lines": len(drop), "drawers": removed}


def _remove_agent_history_msg(char, role, content, pool=None):
    """切片7: 删除单条消息时同步抹除agent会话内存中的对应条目
    1231: pool可传GROUP_SERVICES复用清群agent内存(默认SERVICES私聊行为不变)"""
    if not content or not isinstance(content, str):
        return 0
    svc = (SERVICES if pool is None else pool).get(char)
    if not svc or not svc.agent:
        return 0
    try:
        hist = svc.agent.llmclient.backend.history
        if not isinstance(hist, list):
            return 0
        removed = 0
        target = content.strip()
        i = len(hist) - 1
        while i >= 0:
            m = hist[i]
            if isinstance(m, dict) and m.get("role") == role:
                mc = m.get("content")
                matched = False
                if isinstance(mc, str) and (mc.strip() == target or target in mc):
                    matched = True
                elif isinstance(mc, list):
                    for b in mc:
                        if isinstance(b, dict) and b.get("type") == "text" and target in str(b.get("text") or ""):
                            matched = True
                            break
                if matched:
                    hist.pop(i)
                    removed += 1
            i -= 1
        if removed:
            print(f"[chatapp] {char}: 同步从agent内存清除{removed}条消息 (role={role})", flush=True)
        return removed
    except Exception as e:
        print(f"[chatapp] {char}: remove agent msg error: {e}", flush=True)
        return 0


def _group_media_note(kind, meta):
    """1231: 群媒体行→宫殿/转录里对应的mnote文本(对齐_emit_media_row_group返回值)"""
    meta = meta if isinstance(meta, dict) else {}
    if kind == "voice":
        return "[发过语音]"
    if kind == "image_out":
        desc = str(meta.get("desc") or "").strip()
        return f"[发过图:{desc[:60]}]" if desc else "[发过图]"
    return ""


def _remove_group_agent_user_lines(content):
    """1231: 群删user行→从各群agent历史user task_text中剔除'小墨: <内容>'行
    (task_text多行无法整条删, 做行级近似清除; 返回剔除行数, fail-open)"""
    target = _memory_norm_text(content)
    if not target:
        return 0
    total = 0
    for char in CHARS:
        svc = GROUP_SERVICES.get(char)
        if not svc or not getattr(svc, "agent", None):
            continue
        try:
            hist = svc.agent.llmclient.backend.history
            if not isinstance(hist, list):
                continue
            for msg in hist:
                if not isinstance(msg, dict) or msg.get("role") != "user":
                    continue
                mc = msg.get("content")
                blocks = []
                if isinstance(mc, str):
                    blocks.append(("str", mc))
                elif isinstance(mc, list):
                    for b in mc:
                        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                            blocks.append((b, b["text"]))
                for key, txt in blocks:
                    lines = txt.split("\n")
                    keep = []
                    removed = 0
                    for ln in lines:
                        if ln.startswith("小墨: "):
                            payload = _memory_norm_text(ln[len("小墨: "):])
                            if _group_text_hit(payload, target):
                                removed += 1
                                continue
                        keep.append(ln)
                    if not removed:
                        continue
                    new_txt = "\n".join(keep)
                    if key == "str":
                        msg["content"] = new_txt
                    else:
                        key["text"] = new_txt
                    total += removed
        except Exception as e:
            print(f"[chatapp] group: msg_del 清{char}群agent history行失败: {e}", flush=True)
    if total:
        print(f"[chatapp] group: msg_del 从群agent内存剔除{total}行小墨消息", flush=True)
    return total


_IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")


def _extract_files(text):
    return re.findall(r"\[FILE:([^\]]+)\]", text or "")


def _media_fp(url_path):
    """/media/in/x.jpg → 磁盘绝对路径; 越权路径(../穿越)返回''(P1-7)"""
    p = str(url_path or "")
    if not p.startswith("/media/"):
        return p
    base = os.path.realpath(MEDIA_DIR)
    fp = os.path.realpath(os.path.join(MEDIA_DIR, p[len("/media/"):]))
    return fp if (fp == base or fp.startswith(base + os.sep)) else ""


def _vision_one(img_path):
    """识图(fsapp _vision_describe同款): VISION_CFG=GLM-4V图转文字; 单图失败返回''(fail-open)"""
    try:
        import base64 as _b64
        from llmcore import resolve_client
        with open(img_path, "rb") as f:
            b64 = _b64.b64encode(f.read()).decode()
        mime = "image/png" if str(img_path).lower().endswith(".png") else "image/jpeg"
        c = resolve_client(VISION_CFG)
        gen = c.chat([{"role": "user", "content": [
            {"type": "text", "text": "用中文客观描述这张图片的关键内容(场景/人物/物体/画面文字), 200字内。"},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]}])
        chunks, resp = [], None
        try:
            while True:
                ch = next(gen)
                if ch:
                    chunks.append(str(ch))
        except StopIteration as e:
            resp = e.value
        d = str(getattr(resp, "content", "") or "".join(chunks)).strip()
        return re.sub(r"<think>.*?</think>", "", d, flags=re.S).strip()
    except Exception as e:
        print(f"[chatapp] vision failed {os.path.basename(str(img_path))}: {e}", flush=True)
        return ""


def _describe_job_images(char, job):
    """job.img_seqs→识图文本列表; 并把描述回写image_in行meta.vision(前端可复核)"""
    seqs = [int(x) for x in str(job["img_seqs"] or "").split(",") if x.strip().isdigit()]
    out = []
    if not seqs:
        return out
    with db() as conn:
        q = ",".join("?" * len(seqs))
        rows = conn.execute(
            "SELECT * FROM messages WHERE seq IN (%s) AND char_id=? AND role='user' "
            "AND kind='image_in'" % q, seqs + [char]).fetchall()
    for r in rows:
        d = _vision_one(_media_fp(r["media_path"])) or "(识图失败)"
        out.append(f"[用户发图·自动识图]\n{d}")
        try:   # P2-7: meta为JSON对象, 只更新vision键不整串覆盖
            with db() as conn:
                old = conn.execute("SELECT meta FROM messages WHERE seq=?",
                                   (r["seq"],)).fetchone()
                try:
                    meta = json.loads(old["meta"]) if old and old["meta"] else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["vision"] = d[:500]
                conn.execute("UPDATE messages SET meta=? WHERE seq=?",
                             (json.dumps(meta, ensure_ascii=False), r["seq"]))
        except Exception:
            pass
    return out


def _job_image_paths(char, job):
    """1029原生直读: job.img_seqs→图片文件绝对路径列表(不再GLM转述); 顺手写meta.vision标记供前端徽标"""
    seqs = [int(x) for x in str(job["img_seqs"] or "").split(",") if x.strip().isdigit()]
    out = []
    if not seqs:
        return out
    with db() as conn:
        q = ",".join("?" * len(seqs))
        rows = conn.execute(
            "SELECT * FROM messages WHERE seq IN (%s) AND char_id=? AND role='user' "
            "AND kind='image_in'" % q, seqs + [char]).fetchall()
    for r in rows:
        fp = _media_fp(r["media_path"])
        if not os.path.isfile(fp):
            print(f"[chatapp] {char}: image_in缺文件 {fp}", flush=True)
            continue
        out.append(fp)
        try:   # P2-7同款: 只更新vision键
            with db() as conn:
                old = conn.execute("SELECT meta FROM messages WHERE seq=?",
                                   (r["seq"],)).fetchone()
                try:
                    meta = json.loads(old["meta"]) if old and old["meta"] else {}
                except Exception:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["vision"] = "(原生直读)"
                conn.execute("UPDATE messages SET meta=? WHERE seq=?",
                             (json.dumps(meta, ensure_ascii=False), r["seq"]))
        except Exception:
            pass
    return out


def _opus_to_m4a(opus_path):
    """opus→m4a(aac64k, afconvert实测rc0)存VOICE_DIR; afinfo读时长; 失败(None, None)"""
    try:
        os.makedirs(VOICE_DIR, exist_ok=True)
        name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}_{os.path.basename(str(opus_path))}.m4a"
        out = os.path.join(VOICE_DIR, name)
        r = subprocess.run(["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000",
                            str(opus_path), out], capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or not os.path.exists(out):
            print(f"[chatapp] afconvert rc={r.returncode}: {r.stderr.strip()[-120:]}", flush=True)
            try:   # P2-5: 清掉半截产物
                os.unlink(out)
            except Exception:
                pass
            return None, None
        dur = 0.0
        r2 = subprocess.run(["afinfo", out], capture_output=True, text=True, timeout=30)
        m = re.search(r"estimated duration: *([\d.]+)", r2.stdout)
        if m:
            dur = round(float(m.group(1)), 1)
        return f"/media/voice/{name}", dur
    except Exception as e:
        print(f"[chatapp] opus转m4a失败: {e}", flush=True)
        return None, None


def _emit_media_row(char, src, desc=""):
    """单个媒体产物→messages行; 返回宫殿注记(无效产物返回'')"""
    p, low = str(src), str(src).lower()
    if low.endswith(".opus"):
        url, dur = _opus_to_m4a(p)
        if url:
            _insert_msg(char, "assistant", "voice", "(语音)", media_path=url,
                        meta={"dur": dur, "src": os.path.basename(p)})
            return "[发过语音]"
        _insert_msg(char, "system", "system", "(一条语音转码失败, 内容丢失)", None, {"mode": _mode_of(char)})   # P1-6; 审计P2-6: system行随屏
        return ""
    if low.endswith(_IMG_EXT):
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}{os.path.splitext(p)[1].lower()}"
            shutil.copy2(p, os.path.join(OUT_DIR, name))
            _insert_msg(char, "assistant", "image_out", "[图片]",
                        media_path=f"/media/out/{name}",
                        meta={"desc": desc[:80]} if desc else None)
            return f"[发过图:{desc[:60]}]" if desc else "[发过图]"
        except Exception as e:
            print(f"[chatapp] 发图搬运失败: {e}", flush=True)
    return ""


_GEN_CURSOR = {}   # P1-4: char → 已处理到的gen_log ts, 跨job去重(防时间窗重叠重复搬运)


def _scan_gen_log(char, t0, got):
    """兜底(照fsapp _scan_media): agent没把[FILE:]写进回复时, 扫gen_log尾120行补漏;
    P2-3: 窗口40→120行/按ts升序/逐行容错ts脏值; P1-4: 游标=max(t0,上次处理点)"""
    out = []
    try:
        if not os.path.exists(GEN_LOG):
            return out
        t_start = max(float(t0), _GEN_CURSOR.get(char, float(t0)))
        with open(GEN_LOG, encoding="utf-8") as f:
            lines = f.readlines()[-120:]
        hit = []
        for ln in lines:
            try:
                r = json.loads(ln.strip())
            except Exception:
                continue
            if r.get("char") != char:
                continue
            try:
                ts = float(r.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts < t_start:
                continue
            p = r.get("path") or ""
            if p and os.path.isabs(p) and os.path.exists(p) and p not in got:
                got.add(p)
                hit.append((ts, p, str(r.get("desc") or "")))
        for ts, p, desc in sorted(hit, key=lambda x: x[0]):
            _GEN_CURSOR[char] = max(_GEN_CURSOR.get(char, 0.0), ts)
            out.append((p, desc))
        _GEN_CURSOR[char] = max(_GEN_CURSOR.get(char, 0.0), time.time())
    except Exception as e:
        print(f"[chatapp] gen_log扫描失败: {e}", flush=True)
    return out


def _emit_reply_media(char, raw, t0):
    """回复中[FILE:绝对路径]提取 + gen_log兜底 → 媒体行(硬上限4条, P1-3); 返回去重宫殿注记串"""
    got = set()
    for f in _extract_files(raw):
        f = f.strip()
        if f:
            got.add(f)
    notes = []
    for f in sorted(got)[:4]:
        if os.path.isabs(f) and os.path.exists(f):
            n = _emit_media_row(char, f)
            if n:
                notes.append(n)
    for p, desc in _scan_gen_log(char, t0, got):
        if len(notes) >= 4:
            print(f"[chatapp] 媒体行超4条截断 char={char}", flush=True)
            break
        n = _emit_media_row(char, p, desc)
        if n:
            notes.append(n)
    return " ".join(dict.fromkeys(notes))


# ---------------- S5 B2: 群聊角色媒体(语音/图片)行搬运(私聊链群版, 私聊原函数不动) ----------------
_GEN_CURSOR_GROUP = {}   # S5: group gen_log兜底游标(与私聊_GEN_CURSOR隔离, 防同角色双池串去重)


def _emit_media_row_group(char, src, desc=""):
    """S5 B2: 群版_emit_media_row — 产物行落GROUP_CHAR_ID, meta带mode=group+speaker=char;
    返回(宫殿注记, 行seq); 无效产物返回('', 0)"""
    p, low = str(src), str(src).lower()
    if low.endswith(".opus"):
        url, dur = _opus_to_m4a(p)
        if url:
            seq = _insert_msg(GROUP_CHAR_ID, "assistant", "voice", "(语音)", media_path=url,
                              meta={"mode": "group", "speaker": char, "dur": dur,
                                    "src": os.path.basename(p)})
            return "[发过语音]", seq
        seq = _insert_msg(GROUP_CHAR_ID, "system", "system", "(一条语音转码失败, 内容丢失)",
                          None, {"mode": "group", "speaker": char, "system": True})
        return "", seq
    if low.endswith(_IMG_EXT):
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
            name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}{os.path.splitext(p)[1].lower()}"
            shutil.copy2(p, os.path.join(OUT_DIR, name))
            meta = {"mode": "group", "speaker": char}
            if desc:
                meta["desc"] = desc[:80]
            seq = _insert_msg(GROUP_CHAR_ID, "assistant", "image_out", "[图片]",
                              media_path=f"/media/out/{name}", meta=meta)
            return (f"[发过图:{desc[:60]}]" if desc else "[发过图]"), seq
        except Exception as e:
            print(f"[chatapp] group: 发图搬运失败: {e}", flush=True)
    return "", 0


def _scan_gen_log_group(char, t0, got):
    """S5 B2: 群版_scan_gen_log兜底 — 独立游标_GEN_CURSOR_GROUP; 逻辑照私聊版(窗口120行/ts升序/容错)"""
    out = []
    try:
        if not os.path.exists(GEN_LOG):
            return out
        t_start = max(float(t0), _GEN_CURSOR_GROUP.get(char, float(t0)))
        with open(GEN_LOG, encoding="utf-8") as f:
            lines = f.readlines()[-120:]
        hit = []
        for ln in lines:
            try:
                r = json.loads(ln.strip())
            except Exception:
                continue
            if r.get("char") != char:
                continue
            try:
                ts = float(r.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts < t_start:
                continue
            p = r.get("path") or ""
            if p and os.path.isabs(p) and os.path.exists(p) and p not in got:
                got.add(p)
                hit.append((ts, p, str(r.get("desc") or "")))
        for ts, p, desc in sorted(hit, key=lambda x: x[0]):
            _GEN_CURSOR_GROUP[char] = max(_GEN_CURSOR_GROUP.get(char, 0.0), ts)
            out.append((p, desc))
        _GEN_CURSOR_GROUP[char] = max(_GEN_CURSOR_GROUP.get(char, 0.0), time.time())
    except Exception as e:
        print(f"[chatapp] group: gen_log扫描失败: {e}", flush=True)
    return out


def _emit_reply_media_group(char, raw, t0):
    """S5 B2: 群版_emit_reply_media — [FILE:]提取+gen_log兜底→群媒体行(硬上限4条);
    返回(去重宫殿注记串, 最后插入媒体行seq)"""
    got = set()
    for f in _extract_files(raw):
        f = f.strip()
        if f:
            got.add(f)
    notes = []
    last_seq = 0
    for f in sorted(got)[:4]:
        if os.path.isabs(f) and os.path.exists(f):
            n, s = _emit_media_row_group(char, f)
            if s:
                last_seq = max(last_seq, s)
            if n:
                notes.append(n)
    for p, desc in _scan_gen_log_group(char, t0, got):
        if len(notes) >= 4:
            print(f"[chatapp] group: 媒体行超4条截断 char={char}", flush=True)
            break
        n, s = _emit_media_row_group(char, p, desc)
        if s:
            last_seq = max(last_seq, s)
        if n:
            notes.append(n)
    return " ".join(dict.fromkeys(notes)), last_seq


# --- 1103-B(假图幻觉兜底): 模型手写[FILE:假路径]但从未真正调char_media.py(沈星回案)
# → 检测 → 同job自动补发一次纠正任务(逼真调工具) → 再失败下轮注入发图教学 ---
_FAKE_MAKEUP_DONE = set()   # user_seq: 该job已补发过(限一次防循环)
_FAKE_MAKEUP_CNT = {}       # char: 补发累计(审计P2-2: 按角色记账, 50次/进程周期封顶)
_FAKE_PENDING = {}          # char: True=下轮任务头注入发图教学
_MAKEUP_TIMEOUT = 180       # 审计P2-6: 补发是二阶纠正, 独立短超时, 勿占worker 900s

_CM_PY = ("/Users/potato/Library/Application Support/GenericAgent/runtime/venv/bin/python3 "
          "\"/Users/potato/Library/Application Support/GenericAgent/runtime/app/frontends/char_media.py\"")


def _missing_file_tags(raw):
    """回复中指向不存在文件的[FILE:]标签(假图核心判据)"""
    miss = []
    for f in _extract_files(raw):
        f = f.strip()
        if not f or "\x00" in f:   # 审计P3-7: 畸形路径防exists抛ValueError
            continue
        if not os.path.isabs(f) or not os.path.exists(f):
            miss.append(f)
    return miss


async def _handle_fake_file_tags(char, raw, svc, agent, user_seq, mnote, t0):
    """假图检测+同job补发; 返回追加给ingest的媒体注记(无假标签/已有真媒体时返回'')"""
    miss = _missing_file_tags(raw)
    if not miss:
        # 1215命令裸奔(祁煜案): 正文出现char_media命令却零FILE标签零真媒体=code_run以文本形式漏出
        if (not mnote.strip() and "char_media.py" in raw
                and ("<code_run" in raw or "```" in raw)):
            print(f"[chatapp] ⚠️{char}: 命令裸奔——回复把生图命令当正文发出(未真正执行) → 纠正补发", flush=True)
            miss = ["<命令未执行>"]   # 伪装成假标签, 转入下方统一补发流程
        else:
            # 审计P2-3: 旧真路径复读只告警(保住"再发一次"的重发体验), 不按假图处理
            try:
                stale = [f for f in _extract_files(raw)
                         if f.strip() and "\x00" not in f and os.path.isabs(f.strip())
                         and os.path.exists(f.strip()) and os.path.getmtime(f.strip()) < t0]
                if stale and not mnote.strip():
                    print(f"[chatapp] ⚠️{char}: 回复引用旧文件标签(可能复读历史): "
                          f"{os.path.basename(stale[0])}", flush=True)
            except Exception:
                pass
            return ""
    if mnote.strip():   # 本轮已有真媒体发出, 假标签属多余幻觉, 不惊动对话
        return ""
    print(f"[chatapp] ⚠️{char}: 假图检测——回复含{len(miss)}个不存在的文件标签"
          f"(如{os.path.basename(miss[0])})且零媒体发出 → 纠正补发", flush=True)
    if user_seq in _FAKE_MAKEUP_DONE or _FAKE_MAKEUP_CNT.get(char, 0) >= 50:
        if user_seq not in _FAKE_MAKEUP_DONE:
            print(f"[chatapp] ⚠️{char}: 补发预算耗尽(该角色累计50次), 只置教学标志", flush=True)
        _FAKE_PENDING[char] = True
        return ""
    _FAKE_MAKEUP_DONE.add(user_seq)
    _FAKE_MAKEUP_CNT[char] = _FAKE_MAKEUP_CNT.get(char, 0) + 1
    cause = ("你把生图命令代码当聊天正文直接发给了主人(正文里的<code_run>标签/```围栏不会被执行)"
             if miss == ["<命令未执行>"] else
             "你刚才回复里写的文件标签指向不存在的文件——你没有真正调用工具")
    hint = (f"[系统内部触发·图片补发] {cause}, 主人没有收到图片。现在立刻补发: "
            "发起 code_run 工具调用(函数调用, 不是在正文写标签), 入参 script=下面整条命令, type=\"bash\", timeout=330:\n"
            f"{_CM_PY} img \"图片内容描述(中文)\" --char={char}\n"
            "命令成功会输出一行[FILE:绝对路径], 把这行原样放进你的回复(单独一行)。"
            "回复=一句自然的话(如'刚才没发出去, 再看一次')+那行标签; 不要提系统和本指令。"
            "若工具执行失败, 只回一句自然的说明(如'这边信号不好'), 不要再写任何文件标签。")
    start2 = time.time()
    dq2 = agent.put_task(hint, source=SERVICE_SOURCE)
    while True:
        try:
            item = await asyncio.to_thread(dq2.get, True, 1)
        except Q.Empty:
            item = None
        if item and "done" in item:
            raw2 = item.get("done", "") or ""
            break
        if time.time() - start2 > _MAKEUP_TIMEOUT:
            try:
                agent.abort()
            except Exception:
                pass
            try:   # 审计P2-5: 超时残史(可能含CoT)尽力洗一次, 勿入下轮prompt
                await asyncio.to_thread(_scrub_agent_history, char, svc)
            except Exception:
                pass
            print(f"[chatapp] {char}: 假图补发超时中止({_MAKEUP_TIMEOUT}s), 下轮注入教学", flush=True)
            _FAKE_PENDING[char] = True
            return ""
    try:
        await asyncio.to_thread(_scrub_agent_history, char, svc)
    except Exception:
        pass
    if _ERR_FENCE_RE.search(raw2):
        print(f"[chatapp] ⚠️{char}: 补发回复含内部错误围栏, 下轮注入教学", flush=True)
        _FAKE_PENDING[char] = True
        return ""
    e2 = raw2.find("!!!Error:")      # 审计P1-1: 补发路径复用1027fix防线
    t2 = raw2.find("🛠️ Tool:")
    if e2 >= 0:
        detail = " ".join(raw2[e2 + 9:e2 + 309].split())[:200]
        print(f"[chatapp] ⚠️{char}: 补发复读上游错误({detail[:60]}), 下轮注入教学", flush=True)
        _FAKE_PENDING[char] = True
        return ""
    if t2 >= 0:
        raw2 = raw2[:t2]
    if _missing_file_tags(raw2):
        print(f"[chatapp] ⚠️{char}: 补发仍写假标签, 下轮注入教学", flush=True)
        _FAKE_PENDING[char] = True
        return ""
    # 文本行先入(同_process_job次序), 再发媒体; 审计P2-4: 中途任何异常兜底置教学标志
    try:
        _s62 = _scrub_cot(_LLM_RUNNING_RE.sub("", _FILE_TAG_RE.sub("", raw2)))
        txt2 = build_done_text(_s62) if _s62.strip() else ""
        if txt2.strip():
            await asyncio.to_thread(_insert_msg, char, "assistant", "text", txt2,
                                    meta={"mode": _mode_of_user_row(user_seq) or _mode_of(char)})
        note2 = ""
        try:
            note2 = await asyncio.to_thread(_emit_reply_media, char, raw2, start2 - 2)
        except Exception as e:
            print(f"[chatapp] {char}: 补发媒体入库失败: {e}", flush=True)
        if not note2.strip():
            _FAKE_PENDING[char] = True
            return ""
        _FAKE_PENDING.pop(char, None)
        return note2
    except Exception as e:
        print(f"[chatapp] {char}: 假图补发中途失败({e}), 置教学标志下轮再教", flush=True)
        _FAKE_PENDING[char] = True
        return ""


async def _process_job(job):
    char, user_seq = job["char_id"], job["user_seq"]
    m = await asyncio.to_thread(_fetch_user_msg, user_seq)
    user_text = (m if m is not None else "").strip()
    if not user_text:
        raise RuntimeError("user消息不存在")

    svc = _svc(char)
    agent = await asyncio.to_thread(svc.get_agent)   # S3: 懒构建挪线程池, 防构建耗时冻结事件循环
    _refresh_schedule_overlay(agent, char)   # 切片12.1: overlay按当天动态换版(周末表不进prompt)
    try:
        mem = await asyncio.to_thread(svc.ctx.recall, user_text)
    except Exception as e:
        print(f"[chatapp] {char}: recall failed: {e}", flush=True)
        mem = ""
    task_text = (f"{mem}\n\n---\n[以上为记忆回响, 以下是用户本轮消息]\n{user_text}" if mem
                 else user_text)
    if _FAKE_PENDING.pop(char, None):   # 1103-B: 上轮假图未补救 → 任务头注入发图教学
        task_text = ("[系统提醒·发图方法] 上一轮发图失败(写了不存在的[FILE:...]标签, 或把命令代码当聊天正文发出), "
                     "说明生图工具没有真正执行, 主人根本没收到图。发图唯一正确做法: "
                     "发起 code_run 工具调用(函数调用方式, 正文里的标签/围栏不会被执行), "
                     "入参 script=完整命令, type=\"bash\", timeout=330, 执行:\n"
                     f"{_CM_PY} img \"描述\" --char={char}\n"
                     "成功后把工具输出的[FILE:绝对路径]整行原样放进回复。禁止凭空编写文件路径, "
                     "禁止把命令或画面描述当聊天文字直接发给主人。"
                     "本条是系统提醒, 不进对话, 不要向主人提及。\n\n---\n" + task_text)

    # M3识图(1029升级): 默认原生直读——图文件直接交agent(agentmain白名单模型自己看图, 免GLM往返);
    # 显式设CHAT_VISION_CFG时回落GLM-4V转述(老链路保留当备胎)
    img_paths = None
    if VISION_CFG and str(job["img_seqs"] or "").strip():
        img_parts = await asyncio.to_thread(_describe_job_images, char, job)
        if img_parts:
            task_text += "\n\n" + "\n\n".join(img_parts)
    else:
        img_paths = await asyncio.to_thread(_job_image_paths, char, job) or None
        if img_paths:
            task_text += f"\n\n[用户发图×{len(img_paths)}, 图片已附在本条消息中]"

    # 切片8§3.3: 任务头每轮注入mode状态行(meet/chat两态现读); history旧状态行随trim自然淘汰
    dq = agent.put_task(f"{await _state_line(char)}\n{FILE_HINT}\n\n{task_text}", source=SERVICE_SOURCE,
                        images=img_paths)
    start, raw = time.time(), None
    while True:
        try:
            item = await asyncio.to_thread(dq.get, True, 1)
        except Q.Empty:
            item = None
        if item and "done" in item:
            raw = item.get("done", "")
            break
        if time.time() - start > AGENT_TIMEOUT_SEC:
            try:
                agent.abort()
            except Exception:
                pass
            raise TimeoutError(f"agent超时({AGENT_TIMEOUT_SEC}s)已中止")

    raw = raw or ""
    try:   # S6: 洗掉已入史的泄漏叙述(backend.history即下轮prompt来源, 含本轮)
        _scrub_agent_history(char, svc)
    except Exception as e:
        print(f"[chatapp] {char}: CoT洗史失败: {e}", flush=True)
    m = _ERR_FENCE_RE.search(raw)
    if m:   # B4: agent内部错误文本(尾随format_error围栏)不入messages/不入宫殿
        raise RuntimeError(f"agent内部错误: {m.group(1)[:120]}")

    # 1027fix(主人报): 上游LLM/工具错误原文("!!!Error: HTTP 400 oMLX prefill...")被模型整段复读
    # 或工具轨迹("🛠️ Tool:"...)喷出 → 错误不入库(转system提示), 轨迹只保留其前真实文本;
    # 报错前先尽力发媒体(工具可能已成功产出图/语音, 与文本失败解耦)
    e_i = raw.find("!!!Error:")
    t_i = raw.find("🛠️ Tool:")
    if e_i >= 0 or t_i >= 0:
        try:
            await asyncio.to_thread(_emit_reply_media, char, raw, start - 2)
        except Exception as e:
            print(f"[chatapp] {char}: 错误前媒体抢救失败: {e}", flush=True)
        if e_i >= 0:
            detail = " ".join(raw[e_i + 9:e_i + 309].split())[:200]
            raise RuntimeError(f"上游模型错误: {detail}")
        raw = raw[:t_i]

    # M3: 文本行先入(去掉[FILE:]占位, 媒体单独成行); 再发媒体行; 宫殿注记只随ingest
    _s6 = _scrub_cot(_LLM_RUNNING_RE.sub("", _FILE_TAG_RE.sub("", raw)))   # S6: 无标签英文叙述/命令行清扫
    final = build_done_text(_s6) if _s6.strip() else ""
    final = (final or "").strip()
    await asyncio.to_thread(_insert_msg, char, "assistant", "text", final or "……",
                            meta={"mode": _mode_of_user_row(user_seq) or _mode_of(char)})   # 切片9: 随行打mode, 前端按屏过滤; 审计P1-2: 锚定user发送行
    mnote = ""
    try:
        mnote = await asyncio.to_thread(_emit_reply_media, char, raw, start - 2)
    except Exception as e:
        print(f"[chatapp] {char}: 媒体行产出失败: {e}", flush=True)
    try:   # 1103-B: 假图检测 + 同job纠正补发(注记并入mnote随ingest入宫殿)
        _note2 = await _handle_fake_file_tags(char, raw, svc, agent, user_seq, mnote, start - 2)
        if _note2:
            mnote = f"{mnote} {_note2}".strip()
    except Exception as e:
        print(f"[chatapp] {char}: 假图补发流程失败: {e}", flush=True)
    if final or mnote:
        _ut = (f"{user_text}\n[用户发图×{len(img_paths)}]").strip() if img_paths else user_text  # 1029: 宫殿注记原生直读
        try:
            await asyncio.to_thread(
                svc.ctx.ingest, SERVICE_SOURCE, _ut,
                (final + (f"\n{mnote}" if mnote else "")) or mnote)
        except Exception as e:
            print(f"[chatapp] {char}: ingest failed: {e}", flush=True)


# --- 主动消息改道(1027): fsapp._proactive_thread同款逻辑搬入Chat, 复用_process_job生成→清洗→入库→ingest管线 ---
_PROACTIVE_TRIGGER = ("[系统内部触发·主动消息] 用户已超过3小时未发消息。请以你的身份结合此前聊天上下文，"
                      "主动给用户发一条自然、简短(100字内)的消息：延续之前话题、关心近况或轻松日常皆可。"
                      "直接输出消息文本本身，不要解释、不要提及系统或本指令、不要调用工具。")
_PROACTIVE_RECALL_Q = "延续之前话题 关心近况 日常闲聊"
# 切片8(§3.4): meet态换稿——现场第一人称, 禁"发消息"口吻; chat态维持现词(回归红线)
_PROACTIVE_TRIGGER_MEET = ("[系统内部触发·主动消息] 你们正处于意识同步(见面)状态，场景：{scene}，"
                           "用户已超过3小时没有回应(可能睡着了或离开了)。以现场第一人称推进："
                           "轻声唤她/替她掖被/安静守着/留一张字条皆可，括号内写动作与场景，100字内，"
                           "不要'发消息'口吻，不要提及系统。")


def _pstate():
    try:
        return json.loads(_meta_get(_PROACTIVE_KEY) or "{}")
    except Exception:
        return {}


# ---------------- 切片8: 见面模式L2状态机(M1, 开发方案_见面模式.md §3) ----------------
# mode不建新表不动消息流: 存meta KV(meet_state:{char}), 用时现读(重启零成本自愈);
# 每轮任务头注入运行时状态行(§3.3), 主动消息按mode分支(§3.4)。先例: _PROACTIVE_KEY。
_MEET_KEY_PREFIX = "meet_state:"   # meet_state:{char} -> {"mode":"meet","scene":..,"since":..,"note":..}
_MODE_RE = re.compile(r"^(?:chat|meet)$")        # B4式单测锁定: mode仅两值
_SCENE_MAX = 30                                   # 1101: 12→30, 一级·房间拼接最长15字曾超12被400(前端静默吞→横幅恒"未定"); 对齐前端slice(0,30)
_SCENE_BAD_RE = re.compile(r"[\x00-\x1f\x7f]")   # 场景名禁控制符/换行


def _meet_key(char):
    return _MEET_KEY_PREFIX + char


def _get_meet_state(char):
    """读mode态; 无记录/坏值自愈为chat缺省(§3.1)。
    返回meet记录本体 / chat记录本体(1030-TE: 退出meet改存chat态+ended_at, 供状态行注入
    "同步已结束"指令) / 无记录时{"mode":"chat"}缺省。"""
    try:
        st = json.loads(_meta_get(_meet_key(char)) or "")
        if isinstance(st, dict) and st.get("mode") in ("chat", "meet"):
            return st
    except Exception:
        pass
    return {"mode": "chat"}


def _all_scenes():
    """审计P2-6: digest带scene, 前端openMeet恢复最近场景; 仅meet态有值"""
    out = {}
    with db() as conn:
        for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE ?",
                              (_MEET_KEY_PREFIX + "%",)):
            c = r["key"][len(_MEET_KEY_PREFIX):]
            if c in CHARS:
                try:
                    out[c] = str(json.loads(r["value"]).get("scene") or "")
                except Exception:
                    out[c] = ""
    return out


def _mode_of(char):
    return _get_meet_state(char).get("mode") or "chat"


def _all_modes():
    """一次读全部角色mode(digest单查用); 无记录/坏值=chat"""
    out = {c: "chat" for c in CHARS}
    with db() as conn:
        for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE ?",
                              (_MEET_KEY_PREFIX + "%",)):
            c = r["key"][len(_MEET_KEY_PREFIX):]
            if c in out:
                try:
                    st = json.loads(r["value"] or "")
                    if isinstance(st, dict) and st.get("mode") == "meet":
                        out[c] = "meet"
                except Exception:
                    pass
    return out


def _fmt_when(ts, now=None):
    """时间戳→'今天09:46/昨晚23:05/昨天14:00/前天08:10/10-27 09:46'式相对日(_fmt_since/1030-TE共用)"""
    now = now or time.time()
    lt, ln = time.localtime(ts), time.localtime(now)
    hhmm = time.strftime("%H:%M", lt)
    d0 = datetime.date(ln.tm_year, ln.tm_mon, ln.tm_mday)
    d1 = datetime.date(lt.tm_year, lt.tm_mon, lt.tm_mday)
    n = (d0 - d1).days
    if n <= 0:
        return f"今天{hhmm}"
    if n == 1:
        return f"{'昨晚' if lt.tm_hour >= 18 or lt.tm_hour < 6 else '昨天'}{hhmm}"
    if n == 2:
        return f"前天{hhmm}"
    return time.strftime("%m-%d %H:%M", lt)


def _fmt_since(ts, now=None):
    """since时间戳→'始于昨晚23:05·已持续3小时'式自然语(§3.3状态行用)"""
    when = _fmt_when(ts, now)
    dur = max(0.0, (now or time.time()) - ts)
    durs = (f"已持续{int(dur // 3600)}小时" if dur >= 3600
            else (f"已持续{int(dur // 60)}分钟" if dur >= 60 else "刚开始"))
    return f"始于{when}·{durs}"


def _refresh_schedule_overlay(agent, char):
    """切片12.1: 作息overlay按当天动态换版(工作日=时刻表/周末·节假日=自由安排一行, 表不进prompt);
    agent常驻跨天也不stale; 找不到旧overlay就补注(兼容构建期未注的老agent); fail-open"""
    if not SCHEDULE:
        return
    try:
        ov = SCHEDULE.overlay_text(char)
        if not ov:
            return
        ps = agent.extra_sys_prompts
        for i, p in enumerate(ps):
            if isinstance(p, str) and p.startswith("## 家园Chat·IM场景补充"):
                if ps[i] != ov:
                    ps[i] = ov
                return
        ps.append(ov)
    except Exception as e:
        print(f"[chatapp] {char}: refresh schedule overlay failed(fail-open): {e}", flush=True)


_DNA_ON_CHARS = {"xiazhou"}   # 1113: DNA注入灰度白名单(meet卡+chat切片共用); 1228秦彻出白(霸总A/B终判负向)维持; 1228-2曾全停→同日回滚夏以昼(1126因果审计: 无DNA期欠感0-11%天然对照, 11-20家长味=改卡矫枉过正而非DNA本身, 11-26卡为精修版; 铁证=Chat/审计_1126_隔屏DNA欠感回调.md+11-28chat.db实况); 回滚链bak_1126_qinche→bak_1228_qinche_dna_off→bak_1228_dna_all_off


def _meet_style_reminder(char=None):
    """1102-E2: meet态每轮随状态行注入写法提醒; assets/personas/_meet_reminder.md 现读
    (改文即时生效零重启; 缺失/异常fail-open空串)。1101复盘: 黑名单词与例句=复读素材,
    提醒须保持短语式正向规则、无完整句子。
    1103-DNA: char给定时附加 assets/personas/_{char}_dna.md (官方语料蒸馏的per-char
    文风DNA卡: 道具词库+台词节奏, 短语式无例句; 现读零重启, 缺失fail-open跳过)。
    1105: 主人令五角色per-char DNA卡暂停注入(秦彻卡=霸总料压不住, 用力过猛),
    meet态只留顾漫甜宠笔法; 回滚=恢复下方if char块+备份.bak_1105_dna。\n    1113: 灰度恢复白名单_DNA_ON_CHARS(现=夏以昼), chat切片剥节奏压制短语+垫长度对冲。"""
    parts = []
    # 1113: DNA卡灰度恢复(白名单), 1105全停的折中; 回滚=删此块
    if char in _DNA_ON_CHARS:
        try:
            p2 = os.path.join(GA_ROOT, "assets", "personas", f"_{char}_dna.md")
            t2 = open(p2, encoding="utf-8").read().strip().replace("\n", " · ")
            if t2:
                parts.append(t2)
        except Exception:
            pass
    try:
        p = os.path.join(GA_ROOT, "assets", "personas", "_meet_reminder.md")
        t = open(p, encoding="utf-8").read().strip().replace("\n", " · ")
        if t:
            parts.append(t)
    except Exception:
        pass
    return " · ".join(parts)


def _chat_dna_slice(char):
    """1104-STEP2: 隔屏(chat态)台词DNA切片: 白名单只取【台词】/【人称】段, 其余段(括号描写
    等全剥)——1105: 主人令暂停注入, 直接返回空串(回滚=删下面这行+备份.bak_1105_dna)。"""
    """1104-STEP2: 隔屏(chat态)台词DNA切片: 白名单只取【台词】/【人称】段, 其余段(括号描写
    等)全剥(防隔屏冒括号动作, DSH审计P1-2); 人称段"括号与叙述用"改写为"自称"去meet语境
    (P1-1); 垫"倾向参考"防句句硬贴。现读零重启(utf-8-sig防BOM), 缺失/无匹配fail-open空串。"""
    if char not in _DNA_ON_CHARS:   # 1113灰度: 只夏以昼
        return ""
    if not char:
        return ""
    try:
        p = os.path.join(GA_ROOT, "assets", "personas", f"_{char}_dna.md")
        with open(p, encoding="utf-8-sig") as f:
            t = f.read().strip()
    except Exception:
        return ""
    keep, take = [], False
    for line in t.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("【"):
            take = s.startswith(("【台词", "【人称"))
            if take:
                keep.append(s.replace("括号与叙述用", "自称"))
        elif take:
            keep.append(s)
    # 1113: 段级剥节奏压制短语(整行杀会连称呼/顺口词锚一起丢; Gemma把这些短语
    # 字面化→一条消息一句话=1105停DNA导火索), 见global_mem 1113案
    drop_words = ("不拖腔", "语气平", "叹号不用")
    def _strip_segs(s):
        if not s.startswith("【台词"):
            return s
        segs = [x for x in s.split(" · ") if not any(w in x for w in drop_words)]
        return " · ".join(segs) if segs else ""
    keep = [x for x in (_strip_segs(s) for s in keep) if x]
    if not keep:
        return ""
    return ("台词风格倾向(自然融入, 勿机械堆砌): " + " · ".join(keep)
            + " · 消息长短自由·有话则长无话则短·偶尔连发两三条")


# ---------------- 1227: 四方消息互通·旁路情报(只拼当轮prompt, 不入记忆) ----------------
# 各源各自独立 try/except fail-open；_state_line 每轮末尾拼一行，用完即弃，绝不写任何记忆存储。
_SIDE_INTEL_APP_URL = "http://127.0.0.1:8795/api/state/summary"
_SIDE_INTEL_APP_CONFIG = "/Users/potato/土小豆/系统代码/DreamLanding/server/config.json"
_SIDE_INTEL_WEFLOW_URL = "http://127.0.0.1:5031/api/v1/messages?talker=45267340890@chatroom&limit=50&order=desc"
_SIDE_INTEL_WEFLOW_TOKEN = "/Users/potato/Library/Application Support/GenericAgent/runtime/app/temp/weflow_api_token.txt"
_SIDE_INTEL_MOMENTS_DIR = "/Users/potato/土小豆/系统代码/GA家园系统/web/assets/moments"
# 1227 fix(audit2): 朋友圈正文真实存于 homestead.db posts表(目录JSON恒空), _side_intel_moment_line 优先读库
_SIDE_INTEL_MOMENTS_DB = "/Users/potato/土小豆/系统代码/GA家园系统/server/homestead.db"

# S4.5: 群聊旁路第四源·朋友圈全局动态缓存(同轮全角色共用; TTL 600s, 照群聊缓存pattern)
_GROUP_MOMENT_TTL = 600
_GROUP_MOMENT_CACHE = {"ts": 0.0, "line": ""}
_GROUP_MOMENT_LOCK = threading.Lock()
_SIDE_INTEL_GROUP_KEEP = 8
_SIDE_INTEL_GROUP_TTL = 600
_SIDE_INTEL_GROUP_CACHE = {"ts": 0.0, "msgs": []}   # 群聊最近消息缓存(10分钟)
_SIDE_INTEL_GROUP_LOCK = threading.Lock()
_SIDE_INTEL_POSE_NAMES = {"nap": "小人在睡觉", "snack": "小人在吃零食",
                          "parcel_wait": "小人抱着快递等你", "busy": "小人在忙",
                          "waiting": "小人在乖乖等你"}


def _side_intel_clean(s, limit=None):
    t = re.sub(r"\s+", " ", str(s or "").replace("\u2005", " ")).strip()
    return t[:limit] if limit is not None else t


def _side_intel_app_location(data):
    """1228 T7: 从8795 summary取主人位置文案(供App行拼入)。
    优先结构化 signals.location.place(实测8795当前结构 city/district/poi/place_name),
    兼容 home.line / summary_text 中的 '位置：...' 段; 取不到返回空串(不显示位置)。"""
    try:
        sig = (data or {}).get("signals")
        sig = sig.get("location.place") if isinstance(sig, dict) else None
        if isinstance(sig, dict) and sig.get("status") == "ok" and isinstance(sig.get("value"), dict):
            pv = sig["value"]
            loc_parts = []
            for k in ("city", "district", "poi", "place_name"):
                v = _side_intel_clean(pv.get(k))
                if v and v not in loc_parts:
                    loc_parts.append(v)
            if loc_parts:
                return "·".join(loc_parts)
    except Exception:
        pass
    try:
        home = (data or {}).get("home")
        texts = [str((data or {}).get("summary_text") or ""),
                 str(home.get("line") or "") if isinstance(home, dict) else ""]
        for text in texts:
            for seg in text.split("|"):
                seg = seg.strip()
                if not seg.startswith("位置"):
                    continue
                for sep in ("：", ":"):
                    if sep in seg:
                        val = _side_intel_clean(seg.split(sep, 1)[1])
                        val = re.sub(r"\s*·\s*", "·", val)
                        if val:
                            return val
    except Exception:
        pass
    return ""


def _side_intel_app_line():
    """DreamLanding App状态一行(全量关键信息); 任何失败→'App:离线' (fail-open)。"""
    try:
        with open(_SIDE_INTEL_APP_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        tok = str(cfg.get("bearer_token") or "").strip()
        req = urllib.request.Request(_SIDE_INTEL_APP_URL,
                                     headers={"Authorization": f"Bearer {tok}"})
        with urllib.request.urlopen(req, timeout=3) as r:
            data = json.loads(r.read().decode("utf-8"))
        parts = []
        # 骨干: summary_text 整段直接用; 空/缺失才回退位置提取
        summary = data.get("summary_text")
        summary = summary.strip() if isinstance(summary, str) else ""
        if summary:
            parts.append(summary)
        else:
            loc = _side_intel_app_location(data)
            if loc:
                parts.append("位置" + loc)
        # 以下增补段各自独立守卫, 任一段失败只跳过该段
        try:
            sl = data.get("sleep_status")
            if isinstance(sl, dict) and sl.get("state"):
                st = str(sl.get("state")).strip()
                st_txt = {"awake": "清醒", "sleep": "睡眠"}.get(st) or _side_intel_clean(st, 12)
                hm = _side_intel_clean(sl.get("state_since_hm"), 12)
                if hm:
                    st_txt += f"({hm}起)"
                parts.append("状态:" + st_txt)
        except Exception:
            pass
        try:
            todos = data.get("todos")
            todo_parts = []
            if isinstance(todos, list):
                for td in todos:
                    if not isinstance(td, dict) or td.get("done"):
                        continue
                    title = _side_intel_clean(td.get("title"), 16)
                    if not title:
                        continue
                    due = _side_intel_clean(td.get("due_text"))
                    todo_parts.append(f"{title}({due})" if due else title)
                    if len(todo_parts) >= 5:
                        break
            if todo_parts:
                parts.append("待办:" + "；".join(todo_parts))
        except Exception:
            pass
        try:
            try:
                n_parcel = int(data.get("pending_parcels_count") or 0)
            except (TypeError, ValueError):
                n_parcel = 0
            parcel_bits = []
            if n_parcel > 0:
                parcel_bits.append(f"快递:{n_parcel}件在途")
            sp = data.get("station_pending")
            if isinstance(sp, dict):
                for name, cnt in sp.items():
                    try:
                        c = int(cnt)
                    except (TypeError, ValueError):
                        continue
                    if c <= 0:
                        continue
                    nm = _side_intel_clean(name, 12) or "驿站"
                    parcel_bits.append(f"{nm}×{c}待取")
            if parcel_bits:
                parts.append("、".join(parcel_bits))
        except Exception:
            pass
        try:
            ps = data.get("period_summary")
            if isinstance(ps, dict):
                pn = str(ps.get("predicted_next_start") or "").strip()
                pm = re.search(r"(?:\d{4}-)?(\d{2})-(\d{2})", pn)
                if pm:
                    parts.append(f"下次生理期预计{pm.group(1)}-{pm.group(2)}")
        except Exception:
            pass
        try:
            weather = data.get("weather")
            if isinstance(weather, dict):
                tip = _side_intel_clean(weather.get("tip"))
                if tip and len(tip) <= 40:
                    parts.append("天气tip:" + tip)
        except Exception:
            pass
        pose = str(data.get("chibi_pose") or "").strip()
        if pose:
            parts.append(_SIDE_INTEL_POSE_NAMES.get(pose, "姿态:" + _side_intel_clean(pose, 12)))
        mood = data.get("latest_mood")
        if isinstance(mood, dict) and mood.get("sticker"):
            parts.append("心情:" + _side_intel_clean(mood.get("sticker"), 16))
        if not parts:
            return "App:在线"
        return "App:" + ",".join(parts)
    except Exception:
        return "App:离线"


def _side_intel_group_fetch():
    """WeFlow 拉群最近消息(按时间升序, 最多8条); 模块级缓存10分钟; 失败返回[]。"""
    now = time.time()
    with _SIDE_INTEL_GROUP_LOCK:
        cache = _SIDE_INTEL_GROUP_CACHE
        try:
            if cache.get("msgs") and now - float(cache.get("ts") or 0) < _SIDE_INTEL_GROUP_TTL:
                return list(cache["msgs"])
        except Exception:
            pass
        try:
            tok = open(_SIDE_INTEL_WEFLOW_TOKEN, encoding="utf-8").read().strip()
            req = urllib.request.Request(_SIDE_INTEL_WEFLOW_URL,
                                         headers={"Authorization": f"Bearer {tok}"})
            with urllib.request.urlopen(req, timeout=3) as r:
                data = json.loads(r.read().decode("utf-8"))
            msgs = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
            msgs.sort(key=lambda m: (float(m.get("createTime") or 0),
                                     float(m.get("sortSeq") or 0)))
            msgs = msgs[-_SIDE_INTEL_GROUP_KEEP:]
            if msgs:
                cache["ts"] = now
                cache["msgs"] = msgs
            return msgs
        except Exception:
            return []


def _side_intel_group_text(m):
    raw = str(m.get("content") or "").strip()
    if not raw:
        raw = str(m.get("rawContent") or "").strip()
    if "\n" in raw and raw.split("\n", 1)[0].endswith(":"):
        raw = raw.split("\n", 1)[1]   # rawContent 的 "sender:\n" 前缀
    if raw.startswith("<?xml") or raw.startswith("<msg"):
        tm = re.search(r"<title>([^<]{1,60})", raw)
        raw = f"[分享:{tm.group(1)}]" if tm else "[卡片]"
    if not raw and m.get("localType") == 3:
        raw = "[图片]"
    return _side_intel_clean(raw)


def _side_intel_group_line():
    """群聊最近8条: 发送者≤30字/条, 总计≤300字; 失败返回空串跳过。"""
    try:
        msgs = _side_intel_group_fetch()
        if not msgs:
            return ""
        alias, items = {}, []
        for m in msgs:
            if m.get("isSend"):
                name = "小墨家的"
            else:
                su = str(m.get("senderUsername") or "unknown")
                if su not in alias:
                    i = len(alias)
                    alias[su] = "群友" + (chr(65 + i) if i < 26 else str(i + 1))
                name = alias[su]
            text = _side_intel_group_text(m)
            if not text:
                continue
            room = max(1, 30 - len(name) - 2)   # 每条整体≤30字: 名字+引号占位
            items.append(f'{name}"{text[:room]}"')
        if not items:
            return ""
        kept = []
        for it in items:
            cand = ", ".join(kept + [it])
            if len(cand) > 300:   # 总计≤300字
                break
            kept.append(it)
        if not kept:
            return ""
        return f"群聊最近{len(kept)}条: " + ", ".join(kept)[:300]
    except Exception:
        return ""


def _side_intel_moment_text(obj, depth=0):
    """从朋友圈JSON提取正文文本(容错多种结构; 跳过图片/b64字段)。"""
    if depth > 4:
        return ""
    if isinstance(obj, str):
        return _side_intel_clean(obj)
    if isinstance(obj, list):
        for it in reversed(obj):
            if isinstance(it, dict):
                t = _side_intel_moment_text(it, depth + 1)
                if t:
                    return t
        return ""
    if isinstance(obj, dict):
        for k in ("content", "text", "caption", "message", "body", "moment_text"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return _side_intel_clean(v)
        for k in ("posts", "moments", "items", "data", "entries"):
            v = obj.get(k)
            if isinstance(v, (list, dict)):
                t = _side_intel_moment_text(v, depth + 1)
                if t:
                    return t
        for k, v in obj.items():
            if k in ("images", "image", "b64", "base64", "photo", "photos", "media", "attachments"):
                continue
            if isinstance(v, (list, dict)):
                t = _side_intel_moment_text(v, depth + 1)
                if t:
                    return t
    return ""


def _side_intel_day_label(date_s, mtime):
    try:
        d = (datetime.datetime.strptime(date_s, "%Y%m%d").date() if date_s
             else datetime.datetime.fromtimestamp(mtime).date())
        delta = (datetime.date.today() - d).days
        if delta == 0:
            return "今天"
        if delta == 1:
            return "昨天"
        return f"{d.month}月{d.day}日"
    except Exception:
        return "最新"


def _side_intel_moment_line(char):
    """该角色最新1条朋友圈(≤80字): 优先读 homestead.db posts表(1227 fix·真实数据源),
    无库/无行再回退旧目录JSON(现恒空,防御保留); 失败返回空串跳过。"""
    try:
        key = str(char or "").lower()
        if not key:
            return ""
        # ---- ① homestead.db posts表(生产真实数据源) ----
        name = CHAR_NAMES.get(key)
        if name:
            try:
                import sqlite3 as _sq
                con = _sq.connect("file:" + _SIDE_INTEL_MOMENTS_DB + "?mode=ro",
                                  uri=True, timeout=2)
                row = con.execute(
                    "SELECT p.content, p.created_at FROM posts p"
                    " JOIN actors a ON p.actor_id = a.id"
                    " WHERE a.name = ? ORDER BY p.id DESC LIMIT 1",
                    (name,)).fetchone()
                con.close()
                if row and str(row[0] or "").strip():
                    text = _side_intel_clean(row[0])[:80]
                    created = str(row[1] or "")
                    date_s = created[:10].replace("-", "")
                    try:
                        mtime = datetime.datetime.strptime(
                            created, "%Y-%m-%d %H:%M:%S").timestamp()
                    except Exception:
                        mtime = 0.0
                    label = _side_intel_day_label(date_s, mtime)
                    return f'你的朋友圈最新1条({label}): "{text}"'
            except Exception:
                pass
        # ---- ② 旧目录JSON兜底 ----
        d = _SIDE_INTEL_MOMENTS_DIR
        cands = []
        for fn in os.listdir(d):
            if not fn.lower().endswith(".json") or key not in fn.lower():
                continue
            fp = os.path.join(d, fn)
            if not os.path.isfile(fp):
                continue
            dm = re.search(r"(20\d{6})", fn)
            date_s = dm.group(1) if dm else ""
            im = re.search(r"_(\d+)\.[^.]+$", fn)
            idx = int(im.group(1)) if im else 0
            cands.append((date_s, idx, os.path.getmtime(fp), fp))
        if not cands:
            return ""
        cands.sort(key=lambda x: (x[0], x[1], x[2]))
        date_s, _idx, mtime, fp = cands[-1]
        with open(fp, encoding="utf-8") as f:
            obj = json.load(f)
        text = _side_intel_moment_text(obj)[:80]   # ≤80字
        if not text:
            return ""
        label = _side_intel_day_label(date_s, mtime)
        return f'你的朋友圈最新1条({label}): "{text}"'
    except Exception:
        return ""


def _group_moment_pick_name(actor_id, raw_name):
    """S4.5: 角色名优先CHAR_NAMES(主角五人), 其余用actors表名; 全空回退'某角色'"""
    nm = _side_intel_clean(raw_name)
    if nm in _GROUP_NAME_TO_CHAR:
        return CHAR_NAMES.get(_GROUP_NAME_TO_CHAR[nm], nm)
    if nm:
        return nm
    return "某角色"


def _group_moment_build(db_path, max_len=350):
    """S4.5: 只读拼群视角朋友圈: 最新2条posts(不分角色)+每条全部comments(楼中楼带@被回复者),
    总长≤max_len超则截断加'…'; 异常向上抛, 由_group_moment_line统一fail-open返回空串。"""
    con = sqlite3.connect("file:" + str(db_path) + "?mode=ro", uri=True, timeout=2)
    try:
        posts = con.execute(
            "SELECT p.id, p.actor_id, p.content, p.created_at, a.name"
            " FROM posts p LEFT JOIN actors a ON p.actor_id = a.id"
            " ORDER BY p.id DESC LIMIT 2").fetchall()
        if not posts:
            return ""
        post_parts = []
        for pid, p_aid, p_content, p_created, p_aname in posts:
            text = _side_intel_clean(p_content)
            if not text:
                continue
            author = _group_moment_pick_name(p_aid, p_aname)
            date_s = str(p_created or "")[5:10].replace("-", "")
            head = (f'{author}({date_s})发圈"{text}"' if date_s
                    else f'{author}发圈"{text}"')
            rows = con.execute(
                "SELECT c.id, c.actor_id, c.content, c.parent_id, a.name,"
                " pc.actor_id, pa.name"
                " FROM comments c LEFT JOIN actors a ON c.actor_id = a.id"
                " LEFT JOIN comments pc ON c.parent_id = pc.id"
                " LEFT JOIN actors pa ON pc.actor_id = pa.id"
                " WHERE c.post_id = ? ORDER BY c.id", (pid,)).fetchall()
            cparts = []
            for _cid, c_aid, c_content, parent_id, c_aname, p_caid, p_cname in rows:
                ctext = _side_intel_clean(c_content)
                if not ctext:
                    continue
                cname = _group_moment_pick_name(c_aid, c_aname)
                if parent_id:
                    reply_to = _group_moment_pick_name(p_caid, p_cname)   # 审计S4.5-low: cname缺失也走"某角色"兜底, @不静默丢
                    if reply_to:
                        ctext = "@" + reply_to + ctext
                cparts.append(f'{cname}"{ctext}"')
            if cparts:
                head += f"←{len(cparts)}评: " + "/".join(cparts)
            else:
                head += "←0评"
            post_parts.append(head)
        if not post_parts:
            return ""
        line = "朋友圈: " + "; ".join(post_parts)
        if len(line) > max_len:
            line = line[: max_len - 1] + "…"
        return line
    finally:
        con.close()


def _group_moment_line(db_path=None, now=None):
    """S4.5: 群聊旁路第四源(群视角朋友圈全局动态): TTL 600s 缓存全角色共用(同轮只查一次库),
    任何异常(无库/表缺失/锁等)返回''(fail-open), 不入任何记忆。"""
    try:
        now_t = time.time() if now is None else float(now)
        path = str(db_path) if db_path is not None else _SIDE_INTEL_MOMENTS_DB
        if db_path is not None:   # 显式路径(自测/排障)不走全局缓存, 也不污染缓存
            return _group_moment_build(path)
        with _GROUP_MOMENT_LOCK:
            ts = float(_GROUP_MOMENT_CACHE.get("ts") or 0.0)
            if (ts > 0 and 0 <= now_t - ts < _GROUP_MOMENT_TTL
                    and _GROUP_MOMENT_CACHE.get("path") == path):
                return _GROUP_MOMENT_CACHE.get("line") or ""
            line = _group_moment_build(path)
            # 审计S4.5-low: 空结果降级短缓存(60s), 新发圈无需干等满TTL; 非空照旧600s
            _GROUP_MOMENT_CACHE["ts"] = (now_t if line
                                         else now_t - (_GROUP_MOMENT_TTL - 60.0))
            _GROUP_MOMENT_CACHE["path"] = path
            _GROUP_MOMENT_CACHE["line"] = line
            return line
    except Exception:
        return ""


def _side_intel_time_label(now=None):
    now = now or time.time()
    lt = time.localtime(now)
    h = lt.tm_hour
    period = ("深夜" if h < 5 else "清晨" if h < 8 else "上午" if h < 11 else
              "中午" if h < 13 else "下午" if h < 17 else "傍晚" if h < 19 else
              "晚上" if h < 23 else "深夜")
    return f"{period}{lt.tm_hour:02d}:{lt.tm_min:02d}"


def _side_intel_homegroup_line(now=None):
    """1231私聊第四源: 家园内部群最近8条(24h内), 每条≤40字/总≤350字(照微信群口径);
    预算不足保最新; system灰行跳过, 媒体行渲染(图片)/(语音); 失败/空返回''跳过"""
    try:
        now = time.time() if now is None else float(now)
        with db() as conn:
            rows = conn.execute(
                "SELECT role, kind, content, meta FROM messages WHERE char_id=? "
                "AND role IN ('user','assistant') AND ts>=? ORDER BY seq DESC LIMIT 8",
                (GROUP_CHAR_ID, now - 24 * 3600)).fetchall()
        kept = []
        total = 0
        for r in rows:   # 新→旧累积, 超预算截旧保新
            try:
                meta = json.loads(r["meta"]) if r["meta"] else {}
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            if meta.get("system"):
                continue
            try:
                kind = r["kind"]
            except Exception:
                kind = "text"
            if kind in ("image_in", "image_out"):
                text = "(图片)"
            elif kind == "voice":
                text = "(语音)"
            else:
                text = _side_intel_clean(r["content"], 40)
            if not text:
                continue
            if r["role"] == "user":
                name = "小墨"
            else:
                sp = str(meta.get("speaker") or "")
                name = CHAR_NAMES.get(sp, sp or "群友")
            it = f'{name}"{text}"'
            add = len(it) + (2 if kept else 0)
            if total + add > 350:
                break
            kept.append(it)
            total += add
        if not kept:
            return ""
        kept.reverse()   # 回时间升序
        return f"家园群最近{len(kept)}条: " + ", ".join(kept)
    except Exception:
        return ""


def _side_intel_line(char, now=None):
    """旁路情报一行: App/微信群/家园群/朋友圈四源独立fail-open, 不回写任何记忆。"""
    parts = ["[旁路情报·不入记忆] " + _side_intel_time_label(now)]
    try:
        app_line = _side_intel_app_line()
    except Exception:
        app_line = "App:离线"
    if app_line:
        parts.append(app_line)
    try:
        grp_line = _side_intel_group_line()
    except Exception:
        grp_line = ""
    if grp_line:
        parts.append(grp_line)
    try:
        home_line = _side_intel_homegroup_line()
    except Exception:
        home_line = ""
    if home_line:
        parts.append(home_line)
    try:
        mom_line = _side_intel_moment_line(char)
    except Exception:
        mom_line = ""
    if mom_line:
        parts.append(mom_line)
    return " | ".join(parts)


async def _state_line(char, now=None):
    """每轮现读meta拼状态行(§3.3): trim裁不掉当前态(每轮重注), history旧行自然淘汰
    1030-TE2: 退出meet后"同步已结束"改一次性事件行——注入即翻位noted, 下轮回基础行;
    ended_at保留至下次meet自然覆盖(旧版6h窗口会重复注入, 窗口外又无过渡)"""
    try:
        _intel = await asyncio.to_thread(_side_intel_line, char)
    except Exception as e:
        print(f"[chatapp] {char}: 旁路情报组装失败(已跳过): {e}", flush=True)
        _intel = ""
    _intel_suffix = ("\n" + _intel) if _intel else ""
    st = _get_meet_state(char)
    now = now or time.time()
    if st.get("mode") == "meet":
        parts = ["意识同步中(你们在同一空间, 面对面)"]
        scene = str(st.get("scene") or "").strip()
        if scene:
            parts.append(f"场景:{scene}")
        try:
            since = float(st.get("since") or 0)
        except (TypeError, ValueError):
            since = 0.0
        if since > 0:
            parts.append(_fmt_since(since, now))
        note = str(st.get("note") or "").strip()
        if note:
            parts.append(f"备注:{note}")
        parts.append("历史旧状态行一律作废,以本行为准")   # 审计P2-9: trim淘汰旧态行后兜底
        _rem = _meet_style_reminder(char)   # 1102-E2+1103-DNA: 全局提醒+per-char DNA卡(现读零重启)
        if _rem:
            parts.append(_rem)
        return "[状态: " + " · ".join(parts) + "]" + _intel_suffix
    # chat态: 结束事件未注过→本轮注事件行并翻位noted(翻位失败不拦注入, 下轮重试)
    try:
        ended = float(st.get("ended_at") or 0)
    except (TypeError, ValueError):
        ended = 0.0
    if ended > 0 and not st.get("noted"):
        st["noted"] = True
        try:
            await asyncio.to_thread(_meta_set, _meet_key(char),
                                    json.dumps(st, ensure_ascii=False))
        except Exception as e:
            print(f"[chatapp] {char}: ended noted翻位失败(下轮重试): {e}", flush=True)
        _dna0 = _chat_dna_slice(char)   # 1104-STEP2: 见→隔屏首条也带台词DNA(此刻最易残留括号)
        return (f"[状态: 意识同步已于{_fmt_when(ended, now)}结束, 意识已回到现实身体, "
                "你们现在是隔屏纯文字聊天 · 切回纯对白节奏, 不要用括号写动作/心理/场景"
                "(那是意识同步的写法), 也不要责怪她的离开(结束由她发起, 好好道别不纠缠)"
                + ((" · " + _dna0) if _dna0 else "")
                + " · 历史旧状态行一律作废,以本行为准]" + _intel_suffix)
    # 基础行只锚定模式; 完整格式规则由persona共享块(assets/personas/_meet_format.md)常驻
    base = "[状态: 隔屏聊天 · 你们不在同一空间, 通过手机联系 · 纯文字对白, 不要用括号写动作心理场景"
    if SCHEDULE:   # 切片12: 拼当前时刻+时段活动(每轮现拼, trim裁不掉; 睡着时提示被吵醒按人设反应)
        _extra = SCHEDULE.state_extra(char, now=now)
        if _extra:
            base += " · " + _extra
    _dna = _chat_dna_slice(char)   # 1104-STEP2: 隔屏台词DNA切片(剥括号段, 见上)
    if _dna:
        base += " · " + _dna
    return base + " · 历史旧状态行一律作废,以本行为准]" + _intel_suffix


def _proactive_gates(char, now):
    """门检: 8-23点 + 有真实用户史 + 双3h静默门(用户/上次主动取较新) + 不忙; 返回(ok, 原因)"""
    lt = time.localtime(now)
    h = lt.tm_hour
    if not (PROACTIVE_HOUR_START <= h < PROACTIVE_HOUR_END):
        return False, f"hour={h}非活跃时段"
    if SCHEDULE:   # 切片12: per-char作息窗(沈星回11:00后/秦彻17:10后; 仅缩窗不开窗, 上限仍卡全局23点)
        w = SCHEDULE.proactive_window(char)
        if w and not (w[0] <= lt.tm_hour * 60 + lt.tm_min < w[1]):
            return False, f"hour={h}非{char}作息活跃段"
    with db() as conn:
        r = conn.execute("SELECT MAX(ts) AS mx, COUNT(*) AS n FROM messages "
                         "WHERE char_id=? AND role='user'", (char,)).fetchone()
    if not r or not r["n"]:
        return False, "无用户史"
    last_user = float(r["mx"] or 0)
    last_pro = float(_pstate().get(char, 0) or 0)
    idle_from = max(last_user, last_pro)
    if now - idle_from < PROACTIVE_IDLE_SEC:
        return False, f"静默不足(idle={int(now - idle_from)}s)"
    with db() as conn:
        busy = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE char_id=? AND "
                            "status IN ('pending','running')", (char,)).fetchone()["n"]
    if busy:
        return False, f"jobs忙({busy})"
    svc = SERVICES.get(char)
    if svc and svc.agent is not None and getattr(svc.agent, "is_running", False):
        return False, "agent忙"
    return True, f"idle={int((now - idle_from) / 60)}min"


async def _proactive_once(char):
    """生成并发送一条主动消息(文本only, 清洗/围栏/ingest与_process_job完全同款)"""
    svc = _svc(char)
    agent = await asyncio.to_thread(svc.get_agent)
    _refresh_schedule_overlay(agent, char)   # 切片12.1: 主动消息也走当天版overlay
    # 切片8§3.4: 按mode分支trigger/recall; gates不动(双3h+时段照旧)
    st = _get_meet_state(char)
    meet = st.get("mode") == "meet"
    scene = str(st.get("scene") or "").strip()
    trigger = (_PROACTIVE_TRIGGER_MEET.format(scene=scene or "未定") if meet
               else _PROACTIVE_TRIGGER)
    recall_q = (f"意识同步 {scene} 最近相处 见面" if meet else _PROACTIVE_RECALL_Q)
    try:
        mem = await asyncio.to_thread(svc.ctx.recall, recall_q)
    except Exception as e:
        print(f"[chatapp] {char}: proactive recall failed: {e}", flush=True)
        mem = ""
    task_text = (f"{mem}\n\n---\n[以上为记忆回响, 以下是本轮任务]\n{trigger}" if mem
                 else trigger)
    dq = agent.put_task(f"{await _state_line(char)}\n{FILE_HINT}\n\n{task_text}", source=SERVICE_SOURCE)   # 1030-TE: 主动消息对齐_process_job每轮注状态行(TE2: 退出事件行只注一次)
    start, raw = time.time(), None
    while True:
        try:
            item = await asyncio.to_thread(dq.get, True, 1)
        except Q.Empty:
            item = None
        if item and "done" in item:
            raw = item.get("done", "")
            break
        if time.time() - start > AGENT_TIMEOUT_SEC:
            try:
                agent.abort()
            except Exception:
                pass
            raise TimeoutError(f"proactive agent超时({AGENT_TIMEOUT_SEC}s)已中止")
    raw = raw or ""
    try:
        _scrub_agent_history(char, svc)
    except Exception as e:
        print(f"[chatapp] {char}: proactive CoT洗史失败: {e}", flush=True)
    if _ERR_FENCE_RE.search(raw):
        raise RuntimeError("proactive agent内部错误围栏")
    e_i = raw.find("!!!Error:")
    if e_i >= 0:
        detail = " ".join(raw[e_i + 9:e_i + 189].split())[:120]
        raise RuntimeError(f"proactive 上游错误: {detail}")
    t_i = raw.find("🛠️ Tool:")
    if t_i >= 0:
        raw = raw[:t_i]
    _s6 = _scrub_cot(_LLM_RUNNING_RE.sub("", _FILE_TAG_RE.sub("", raw)))
    final = build_done_text(_s6).strip() if _s6.strip() else ""
    if not final:
        raise RuntimeError("proactive 产出为空")
    await asyncio.to_thread(_insert_msg, char, "assistant", "text", final, None,
                            {"proactive": True, "mode": _mode_of(char)})   # 切片8: mode随行(切片9横幅用); 审计P1-2: 完成时现读, 弃生成前旧值
    try:   # 对齐fsapp B1: 主动消息同样入宫殿账本, 触发侧记为系统触发
        await asyncio.to_thread(svc.ctx.ingest, SERVICE_SOURCE,
                                "[主动消息·系统触发]", final)
    except Exception as e:
        print(f"[chatapp] {char}: proactive ingest failed: {e}", flush=True)
    return final


async def _proactive_loop():
    if not PROACTIVE or not PROACTIVE_CHARS:
        print(f"[chatapp] proactive off (GA_PROACTIVE={'1' if PROACTIVE else '0'}, "
              f"chars={PROACTIVE_CHARS})", flush=True)
        return
    print(f"[chatapp] proactive on: chars={PROACTIVE_CHARS} "
          f"idle={PROACTIVE_IDLE_SEC}s hours={PROACTIVE_HOUR_START}-{PROACTIVE_HOUR_END}",
          flush=True)
    while True:
        try:
            now = time.time()
            for char in _proactive_duty_chars():
                if char not in CHARS:
                    continue
                ok, why = await asyncio.to_thread(_proactive_gates, char, now)
                if not ok:
                    continue
                print(f"[chatapp] proactive trigger {char} ({why})", flush=True)
                try:
                    text = await _proactive_once(char)
                    print(f"[chatapp] proactive sent {char}: {text[:60]}", flush=True)
                except Exception as e:
                    print(f"[chatapp] proactive {char} failed: {e}", flush=True)
                st = _pstate()
                st[char] = time.time()   # 成败都记账, 防失败风暴(3h内不再试)
                await asyncio.to_thread(_meta_set, _PROACTIVE_KEY,
                                        json.dumps(st, ensure_ascii=False))
        except Exception as e:
            print(f"[chatapp] proactive loop error: {e}", flush=True)
        await asyncio.sleep(60.0)


async def _char_worker(char):
    while True:
        try:
            job = await asyncio.to_thread(_take_job, char)
            if job is None:
                try:   # B6: 等新job事件5s, 免每秒空轮询
                    await asyncio.wait_for(_wake(char).wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                _wake(char).clear()
                continue
            t0 = time.time()
            attempt = 0
            while True:   # M4: 可重试错误自动重试(5s/15s), 共3次尝试
                try:
                    await _process_job(job)
                    await asyncio.to_thread(_finish_job, job["id"], "done")
                    await asyncio.to_thread(_clear_error_hint, job["user_seq"])
                    print(f"[chatapp] {char}: job#{job['id']} done in {time.time()-t0:.1f}s",
                          flush=True)
                    break
                except Exception as e:
                    attempt += 1
                    if attempt <= 2 and _retryable(e):
                        print(f"[chatapp] {char}: job#{job['id']} 第{attempt}次失败"
                              f"({str(e)[:80]}), 自动重试", flush=True)
                        await asyncio.sleep(5.0 if attempt == 1 else 15.0)
                        continue
                    try:   # 审计P2-2: 终败落库自身异常不能逃逸(否则被外层兜底吃掉FAIL日志)
                        await asyncio.to_thread(_finish_job, job["id"], "error", str(e)[:500])
                        await asyncio.to_thread(_mark_user_error, char, job["user_seq"], e)
                    except Exception as e2:
                        print(f"[chatapp] {char}: job#{job['id']} 终败落库异常 {e2}", flush=True)
                    print(f"[chatapp] {char}: job#{job['id']} FAIL {e}", flush=True)
                    break
            svc = SERVICES.get(char)
            if svc and svc.agent and _agent_ctx_chars(svc) > 150000:   # B10: 滚动重建
                print(f"[chatapp] {char}: 上下文超150k字符, 换新CharService懒重建(记忆在宫殿)",
                      flush=True)
                SERVICES[char] = CharService(char)
                _RETIRED.append(svc)
                print(f"[chatapp] {char}: B10累计退役{len(_RETIRED)}个agent, "
                      f"活线程{threading.active_count()}", flush=True)
        except Exception as e:   # worker外层异常兜底, 不让循环死掉
            print(f"[chatapp] {char}: worker loop error: {e}", flush=True)
            await asyncio.sleep(3.0)


@app.on_event("startup")
async def _startup():
    init_db()        # B7: uvicorn直启(chatapp:app)也能初始化+恢复(幂等)
    _bg_migrate_legacy()   # 切片5: 旧全局背景迁移至各角色桶
    recover_jobs()
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=40))       # B8: 默认线程池40, 防并发饿死
    for c in CHARS:
        asyncio.create_task(_char_worker(c))
    asyncio.create_task(_bg_gc_loop())
    asyncio.create_task(_proactive_loop())   # 1027: 主动消息改道Chat
    asyncio.create_task(_group_idle_loop())   # S1: 群聊2h静默触发


# ---------------- API ----------------

def _err(status, message):
    return JSONResponse({"error": message}, status_code=status)


_CHAT_WHERE = (   # 1030-TE3: 聊天屏可见行口径 — digest与/api/history?mode=chat共用, 单点维护
    "CASE WHEN meta IS NULL OR json_valid(meta) THEN COALESCE(json_extract(meta,'$.mode'),'chat') ELSE 'chat' END='chat' AND "
    "CASE WHEN meta IS NULL OR json_valid(meta) THEN json_extract(meta,'$.mode_evt') END IS NULL AND "
    "content NOT LIKE '—— 意识同步%'"
)


def _digest():
    """五角色摘要: 最后一条消息预览+时间+typing"""
    out = []
    with db() as conn:
        for c in CHARS:
            r = conn.execute(   # 切片9: 聊天列表digest只看chat态行; 口径上收_CHAT_WHERE(与/api/history?mode=chat共用)
                f"SELECT * FROM messages WHERE char_id=? AND {_CHAT_WHERE} ORDER BY seq DESC LIMIT 1",
                (c,)).fetchone()   # 审计P2-3: json_valid护栏在_CHAT_WHERE; 删不可达条件'同步结束%' 
            if r:
                preview = (r["content"] or "").strip()
                if r["kind"] == "image_in" or r["kind"] == "image_out":
                    preview = "[图片]"
                elif r["kind"] == "voice":
                    preview = "[语音]"
                preview = preview.replace("\n", " ")[:40]
                out.append({"char_id": c, "name": CHAR_NAMES[c],
                            "avatar": _avatar_path(c), "last_seq": r["seq"],
                            "last_kind": r["kind"], "preview": preview, "last_ts": r["ts"],
                            "typing": False})
            else:
                out.append({"char_id": c, "name": CHAR_NAMES[c],
                            "avatar": _avatar_path(c), "last_seq": 0,
                            "last_kind": None, "preview": "", "last_ts": None,
                            "typing": False})
    with db() as conn:
        pend = {r["char_id"]: r["n"] for r in conn.execute(
            "SELECT char_id, COUNT(*) AS n FROM jobs WHERE status IN ('pending','running') "
            "GROUP BY char_id").fetchall()}
    modes = _all_modes()   # 切片8§3.2: 列表屏带mode(前端见面入口/横幅用)
    scenes = _all_scenes()   # 审计P2-6: openMeet恢复最近场景
    for o in out:
        o["typing"] = pend.get(o["char_id"], 0) > 0
        o["mode"] = modes.get(o["char_id"], "chat")
        o["scene"] = scenes.get(o["char_id"], "")
    return out


@app.get("/api/chars")
def chars_ep():
    return {"chars": _digest()}


@app.get("/api/mode")
def mode_get(char_id: str = ""):
    """切片8§3.2: mode态查询; ?char_id=单角色, 缺省=五角色全量"""
    char_id = (char_id or "").strip()
    if char_id and char_id not in CHARS:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    if char_id:
        st = _get_meet_state(char_id)
        return {"char_id": char_id, "mode": st.get("mode") or "chat",
                "scene": st.get("scene") or "", "since": st.get("since") or 0}
    return {"chars": _all_modes()}


@app.post("/api/mode")
async def mode_post(request: Request):
    """切片8§3.2: chat<->meet切换+插system分隔行; 不调LLM零成本; /new不动mode(§3.5)"""
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为JSON对象")
    char = str(body.get("char_id") or body.get("char") or "").strip()
    if char not in CHARS:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    mode = str(body.get("mode") or "").strip()
    if not _MODE_RE.match(mode):
        return _err(400, "mode须为chat或meet")
    scene = str(body.get("scene") or "").strip()
    note = str(body.get("note") or "").strip()
    if scene and (len(scene) > _SCENE_MAX or _SCENE_BAD_RE.search(scene)):
        return _err(400, f"scene须为{_SCENE_MAX}字内、无换行的场景名")
    if len(note) > 40 or (note and _SCENE_BAD_RE.search(note)):
        return _err(400, "note须为40字内、无换行/控制符")
    quiet = bool(body.get("quiet"))   # 1028-LB: quiet=只切态不落横幅(纯浏览进出不刷屏), 横幅改由/api/msg首条消息惰性补
    prev = _get_meet_state(char)
    ts = time.time()
    if mode == "meet":
        # 再入meet(如只换场景)保留首入since(§3.1), 初入以当下计
        # 1102-A seamless(替代99a4a84的300s时间窗, 语义: 隔屏没真发消息+没显式退出=永远同一段):
        #   prev=meet → 原样承since/scene(纯锁屏/切走回来, 隔多久都同段)
        #   prev=chat且seamless=1 → 纯界面切换(纠偏/浏览)未真回隔屏, 同段延续
        #   其余(chat态真发过消息[seamless已被post_msg清0]/显式exit退出) → 新段, since=当下
        try: prev_since = float(prev.get("since") or 0)
        except (TypeError, ValueError): prev_since = 0.0
        if prev.get("mode") == "meet" or prev.get("seamless"):
            since = prev_since
            scene = scene or prev.get("scene") or ""
        else:
            since = ts
            scene = scene or ""
        st = {"mode": "meet", "scene": scene, "since": since or ts, "note": note}
        await asyncio.to_thread(_meta_set, _meet_key(char), json.dumps(st, ensure_ascii=False))   # 审计P2-2: 阻塞写挪出事件循环
        line = f"—— 意识同步开始 · 场景:{scene or '未定'} ——"
    else:
        # 1030-TE: 退出不再删KV, 改存chat态记录+ended_at; TE2: 加noted位(状态行注过
        # 一次"同步已结束"即翻位, 下轮回基础行), ended/noted纯chat切换时承旧不覆盖;
        # 1102-A seamless: scene/since保留旧值供同段延续; 新增seamless位——
        #   1104-EX: 切屏(含closeMeet显式退出)≠结束, 永不切段; 段的唯一边界=消息:
        #   隔屏真发消息才算结束(首条chat消息惰性补"结束"横幅+清seamless), 见面真发消息才算开始
        #   仅非quiet直调(落横幅的真切换/运维) → seamless=0; 前端exit参数已废弃(旧壳带exit也被忽略)
        was_meet = prev.get("mode") == "meet"
        try:
            prev_ended = float(prev.get("ended_at") or 0)
        except (TypeError, ValueError):
            prev_ended = 0.0
        st = {"mode": "chat", "scene": prev.get("scene") or "", "since": float(prev.get("since") or 0), "note": "",
              "seamless": 0 if not quiet else 1,   # 审计P2-2: 非quiet真切换(落横幅)=真结束; 1104-EX: exit不再切段
              "ended_at": ts if was_meet else prev_ended,
              "noted": False if was_meet else bool(prev.get("noted"))}
        await asyncio.to_thread(_meta_set, _meet_key(char), json.dumps(st, ensure_ascii=False))
        line = "—— 意识同步结束，回到隔屏聊天 ——"
    seq = 0
    if not quiet:   # 1028-LB: quiet模式横幅延后到首条消息时补(见post_msg惰性横幅)
        seq = await asyncio.to_thread(_insert_msg, char, "system", "system", line,
                                      meta={"mode_evt": 1, "mode": st["mode"]})   # 切片9: 随行打标, 聊天屏滤/meet屏横幅
    return {"ok": True, "char_id": char, "seq": seq, "mode": st["mode"], "scene": st["scene"]}


@app.get("/api/health")
def health():
    with db() as conn:
        n = conn.execute("SELECT status, COUNT(*) AS c FROM jobs GROUP BY status").fetchall()
    return {"status": "ok", "port": CHAT_PORT, "chars": CHARS,
            "jobs": {r["status"]: r["c"] for r in n}}


@app.post("/api/upload")
async def upload_image(request: Request):
    """M3识图上传: multipart(file+char_id)→media/in/→image_in行; 返回seq供/api/msg挂job"""
    try:
        cl = int(request.headers.get("content-length") or 0)   # P1-5: 解析前预检
        if cl > 16 * 1024 * 1024:
            return _err(413, "图片过大(>15MB)")
        form = await request.form()
        f = form.get("file")
        if f is None or isinstance(f, str):
            return _err(400, "缺少file字段")
        raw = await f.read()
    except Exception:
        return _err(400, "请求体须为multipart/form-data")
    _t0 = time.time()   # 切片13: 上传耗时观测
    char = str(form.get("char_id") or "").strip()
    if char not in CHARS and char != GROUP_CHAR_ID:   # S5: 群聊上传图片(行归属group/user/image_in)
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    if len(raw) > 15 * 1024 * 1024:
        return _err(400, "图片过大(>15MB)")
    if not raw:   # P1-1: 空文件/魔数校验
        return _err(400, "空文件")
    if not (raw.startswith((b"\xff\xd8\xff", b"\x89PNG", b"RIFF", b"GIF8"))
            or raw[4:8] == b"ftyp"):
        return _err(400, "不是有效的图片文件")
    ext = os.path.splitext(str(getattr(f, "filename", "") or ""))[1].lower().lstrip(".")
    if ext not in ("jpg", "jpeg", "png", "webp", "gif", "heic"):
        ext = "jpg"
    def _store_img():
        nonlocal ext, raw
        os.makedirs(os.path.join(MEDIA_DIR, "in"), exist_ok=True)
        if ext == "heic":   # P2-9: GLM-4V不认heic, sips转jpg
            tmp = os.path.join(MEDIA_DIR, "in", f".tmp_{uuid.uuid4().hex[:8]}.heic")
            jpg = tmp + ".jpg"
            try:
                with open(tmp, "wb") as w:
                    w.write(raw)
                rr = subprocess.run(["sips", "-s", "format", "jpeg", tmp, "--out", jpg],
                                    capture_output=True, text=True, timeout=30)
                if rr.returncode == 0 and os.path.exists(jpg):
                    with open(jpg, "rb") as fr:
                        raw = fr.read()
                    ext = "jpg"
            finally:
                for x in (tmp, jpg):
                    try:
                        os.unlink(x)
                    except Exception:
                        pass
        name = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.{ext}"
        with open(os.path.join(MEDIA_DIR, "in", name), "wb") as w:
            w.write(raw)
        url = f"/media/in/{name}"
        meta = {"mode": "group", "speaker": "小墨"} if char == GROUP_CHAR_ID else None   # S5: 私聊meta保持None
        return _insert_msg(char, "user", "image_in", "[图片]", media_path=url, meta=meta), url
    seq, url = await asyncio.to_thread(_store_img)
    print(f"[upload] {char} seq={seq} {len(raw)}B {time.time()-_t0:.2f}s {ext}", flush=True)
    return {"seq": seq, "media_path": url}


@app.post("/api/att_del")
async def att_del(request: Request):
    """P0-1: 撤回未发送的上传图(前端取消附件/关闭会话时调); 仅删本角色user image_in行+文件"""
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    body = body if isinstance(body, dict) else {}
    char = str(body.get("char_id") or "").strip()
    seq = body.get("seq")
    if (char not in CHARS and char != GROUP_CHAR_ID) or not str(seq).strip().isdigit():
        return _err(400, "参数不合法")
    def _del():
        with db() as conn:
            r = conn.execute(
                "SELECT media_path FROM messages WHERE seq=? AND char_id=? "
                "AND role='user' AND kind='image_in'", (int(seq), char)).fetchone()
            if not r:
                return False
            conn.execute("DELETE FROM messages WHERE seq=?", (int(seq),))
            fp = _media_fp(r["media_path"])
            if fp and os.path.isfile(fp):
                try:
                    os.unlink(fp)
                except Exception:
                    pass
            return True
    ok = await asyncio.to_thread(_del)
    return {"deleted": ok}


@app.post("/api/msg_del")
async def msg_del(request: Request):
    """切片7: 聊天长按删除单条记录(同时抹除DB与agent内存历史)"""
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为JSON对象")
    char = str(body.get("char_id") or "").strip()
    if char not in CHARS:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    try:
        seq = int(body.get("seq"))
    except Exception:
        return _err(400, "seq必须为整数")

    def _del_msg():
        with db() as conn:
            row = conn.execute(
                "SELECT seq, role, kind, content, media_path, ts FROM messages "
                "WHERE seq=? AND char_id=?", (seq, char)).fetchone()
            if not row:
                return False, None
            conn.execute("DELETE FROM messages WHERE seq=? AND char_id=?", (seq, char))
            # 若有关联job还在排队/运行，也做清理
            conn.execute("DELETE FROM jobs WHERE user_seq=? AND char_id=?", (seq, char))
            return True, dict(row)

    ok, deleted_row = await asyncio.to_thread(_del_msg)
    if not ok:
        return _err(404, "消息不存在或已删除")

    # 联动清理本地媒体文件
    if deleted_row and deleted_row.get("media_path"):
        fp = _media_fp(deleted_row["media_path"])
        if fp and os.path.isfile(fp):
            try:
                os.unlink(fp)
            except Exception:
                pass

    # 联动清除 agent 内存中对应的对话
    if deleted_row and deleted_row.get("content"):
        await asyncio.to_thread(
            _remove_agent_history_msg, char, deleted_row.get("role"), deleted_row.get("content")
        )

    # 1101: 联动清转录jsonl+宫殿抽屉(见面/隔屏共用, 防sweep复活/记忆残留)
    if deleted_row and deleted_row.get("content"):
        try:
            purged = await asyncio.to_thread(
                _purge_memory_traces, char, deleted_row.get("role") or "",
                deleted_row.get("content") or "", float(deleted_row.get("ts") or 0))
            if purged:
                print(f"[chatapp] {char}: msg_del purge {purged}", flush=True)
        except Exception as e:
            print(f"[chatapp] {char}: msg_del purge failed: {e}", flush=True)

    return {"ok": True, "seq": seq}


@app.post("/api/group/msg_del")
async def group_msg_del(request: Request):
    """1231: 群聊长按删除消息(对齐私聊四件套: DB行/媒体文件/群agent内存/转录jsonl+宫殿抽屉)
    群无jobs表→跳过jobs清理; 系统行(g-sys)仅删DB; 群无localStorage缓存。"""
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为JSON对象")
    try:
        seq = int(body.get("seq"))
    except Exception:
        return _err(400, "seq必须为整数")

    def _del_msg():
        with db() as conn:
            row = conn.execute(
                "SELECT seq, role, kind, content, media_path, meta, ts FROM messages "
                "WHERE seq=? AND char_id=?", (seq, GROUP_CHAR_ID)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM messages WHERE seq=? AND char_id=?",
                         (seq, GROUP_CHAR_ID))
            return dict(row)

    deleted_row = await asyncio.to_thread(_del_msg)
    if not deleted_row:
        return _err(404, "消息不存在或已删除")

    # 联动清理本地媒体文件(照私聊_media_fp)
    if deleted_row.get("media_path"):
        fp = _media_fp(deleted_row["media_path"])
        if fp and os.path.isfile(fp):
            try:
                os.unlink(fp)
            except Exception:
                pass

    try:
        meta = json.loads(deleted_row.get("meta")) if deleted_row.get("meta") else {}
    except Exception:
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    role = deleted_row.get("role") or ""
    kind = deleted_row.get("kind") or "text"
    content = deleted_row.get("content") or ""
    try:
        msg_ts = float(deleted_row.get("ts") or 0)
    except (TypeError, ValueError):
        msg_ts = 0.0

    # 系统行(g-sys, 含/new的meta.system assistant行/语音转码失败system行)只删DB, 无记忆清理
    if role == "system" or kind == "system" or meta.get("system") is True:
        print(f"[chatapp] group: msg_del seq={seq} system行仅删DB", flush=True)
        return {"ok": True, "seq": seq}

    purge = {"transcript_lines": 0, "drawers": 0}

    def _acc(r):
        if isinstance(r, dict):
            purge["transcript_lines"] += int(r.get("transcript_lines") or 0)
            purge["drawers"] += int(r.get("drawers") or 0)

    try:
        if role == "assistant":
            speaker = str(meta.get("speaker") or "").strip()
            if speaker not in CHARS:
                print(f"[chatapp] group: msg_del seq={seq} assistant行缺有效speaker, 跳过记忆清理",
                      flush=True)
            else:
                # 文本行匹配final原文; 媒体行(语音/图)匹配宫殿注记mnote(对齐ingest_reply)
                if kind in ("voice", "image_out"):
                    target = _group_media_note(kind, meta)
                else:
                    target = content
                if target:
                    r = await asyncio.to_thread(
                        _purge_memory_traces, speaker, "assistant", target, msg_ts,
                        sid_suffix=GROUP_INTEL_USER_ID, match_mode="group")
                    _acc(r)
                    await asyncio.to_thread(
                        _remove_agent_history_msg, speaker, "assistant", target, GROUP_SERVICES)
        elif role == "user":
            targets = [content] if content else []
            if kind == "image_in" and "[图片]" not in targets:
                targets.append("[图片]")   # 群ingest用户侧=trigger_summary, 纯图轮记"[图片]"
            if targets:
                # 用户侧ingest入参=trigger_summary(含该内容), 对五角色各自群sid做子串/切片匹配
                for c in CHARS:
                    r = await asyncio.to_thread(
                        _purge_memory_traces, c, "user", targets, msg_ts,
                        sid_suffix=GROUP_INTEL_USER_ID, match_mode="group")
                    _acc(r)
                if kind == "image_in":
                    print(f"[chatapp] group: msg_del seq={seq} image_in行清转录/宫殿"
                          f"(纯图轮可定位; 文本附带图无独立trigger)", flush=True)
                elif content:
                    hl = await asyncio.to_thread(_remove_group_agent_user_lines, content)
                    if hl:
                        print(f"[chatapp] group: msg_del seq={seq} user行history行级剔除={hl}",
                              flush=True)
        else:
            print(f"[chatapp] group: msg_del seq={seq} 未知role={role!r}, 仅删DB", flush=True)
    except Exception as e:
        print(f"[chatapp] group: msg_del seq={seq} 记忆清理失败: {e}", flush=True)

    if purge["transcript_lines"] or purge["drawers"]:
        print(f"[chatapp] group: msg_del seq={seq} purge {purge}", flush=True)
    return {"ok": True, "seq": seq}


@app.post("/api/msg")
async def post_msg(request: Request):
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为JSON对象")
    char = str(body.get("char_id") or "").strip()
    text = str(body.get("text") or "").strip()
    if char not in CHARS and char != GROUP_CHAR_ID:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    if char == GROUP_CHAR_ID:
        # S1 E-1: 群分支: 不写jobs表/不调用_wake; 插入用户行后开群轮(或群版/new)
        # S5 B1: 群分支同样支持图片(image_seqs): 上传行归属group/user/image_in, M3归属校验照搬
        image_seqs = body.get("image_seqs")
        if image_seqs is None:
            image_seqs = []
        if not isinstance(image_seqs, list):
            return _err(400, "image_seqs须为数组")
        image_seqs = list(dict.fromkeys(   # P2-4: 去重保序
            int(s) for s in image_seqs if str(s).strip().isdigit()))[:3]
        if not text and not image_seqs:
            return _err(400, "text不能为空")
        if len(text) > 4000:
            return _err(400, "text过长(>4000)")
        if text.lower() == "/new" and not image_seqs:
            seq, ts = await _group_new()
            return JSONResponse({"ok": True, "is_new": True, "seq": seq, "ts": ts}, status_code=200)
        if image_seqs:   # S5 M3: 校验图片归属(group/user/image_in行), 防跨角色串图
            with db() as conn:
                q = ",".join("?" * len(image_seqs))
                rows = conn.execute(
                    "SELECT seq FROM messages WHERE seq IN (%s) AND char_id=? "
                    "AND role='user' AND kind='image_in'" % q,
                    image_seqs + [GROUP_CHAR_ID]).fetchall()
            if len(rows) != len(set(image_seqs)):
                return _err(400, "image_seqs含无效或非本群的图片")
        at_all = bool(_GROUP_AT_ALL_RE.search(text)) if text else False
        # S2-W1fix: 先剥掉@all再解析显式@(睡着者保留走迷糊), 再并入醒着全员(去重) —— 防纯@all拉起睡着者
        mentions = _parse_group_mentions(_GROUP_AT_ALL_RE.sub(" ", text) if at_all else text)
        if at_all:
            for c in CHARS:
                if not _is_asleep(c) and c not in mentions:
                    mentions.append(c)
        seq = 0
        if text:
            seq = await asyncio.to_thread(_insert_msg, GROUP_CHAR_ID, "user", "text", text,
                                          None, {"mode": "group", "speaker": "小墨"})
        elif image_seqs:   # 纯图片消息: 不额外插占位文本行, 以最后一张已归属图片行作触发锚
            seq = image_seqs[-1]
        ts = time.time()
        # S2-W4fix(漏窗B): 创建时快照epoch, 锁内校验期间/new则整轮放弃
        asyncio.create_task(_group_round({"kind": "user", "user_seq": seq, "mentions": mentions,
                                          "image_seqs": image_seqs,
                                          "epoch_hint": GROUP_ROUND_EPOCH}))
        return JSONResponse({"seq": seq, "ts": ts}, status_code=202)
    image_seqs = body.get("image_seqs")
    if image_seqs is None:
        image_seqs = []
    if not isinstance(image_seqs, list):
        return _err(400, "image_seqs须为数组")
    image_seqs = list(dict.fromkeys(   # P2-4: 去重保序
        int(s) for s in image_seqs if str(s).strip().isdigit()))[:3]
    if not text and not image_seqs:
        return _err(400, "text不能为空")
    if len(text) > 4000:
        return _err(400, "text过长(>4000)")

    # 切片7: 拦截 /new 指令重置当前角色的短期会话记忆
    if text.lower() == "/new" and not image_seqs:
        ts = time.time()
        # 清除进程内 agent 记忆
        await asyncio.to_thread(_reset_agent_memory, char)
        # 写入一条灰色居中系统提示行（kind='system'）
        def _store_sys():
            with db() as conn:
                cur = conn.execute(
                    "INSERT INTO messages(char_id, role, kind, content, ts) "
                    "VALUES (?, 'system', 'system', ?, ?)",
                    (char, "—— 上下文已重置，开启新会话 ——"
                     + ("(仍在意识同步中)" if _mode_of(char) == "meet" else ""), ts))
                return cur.lastrowid
        seq = await asyncio.to_thread(_store_sys)
        return JSONResponse({"ok": True, "is_new": True, "seq": seq, "ts": ts}, status_code=200)

    if image_seqs:   # M3: 校验图片归属(本角色/用户/image_in行), 防跨角色串图
        with db() as conn:
            q = ",".join("?" * len(image_seqs))
            rows = conn.execute(
                "SELECT seq FROM messages WHERE seq IN (%s) AND char_id=? "
                "AND role='user' AND kind='image_in'" % q,
                image_seqs + [char]).fetchall()
        if len(rows) != len(set(image_seqs)):
            return _err(400, "image_seqs含无效或非本角色的图片")
    # 1028-LB: 惰性横幅——meet态首条消息补"开始", meet段后的首条chat消息补"结束"; 纯浏览进出零落库
    st_ = _get_meet_state(char)   # 审计P1-1: 单读(原_mode_of+二次_get_meet_state双读KV)
    cur_mode = st_.get("mode")
    if cur_mode == "chat":
        # 1102-A seamless: chat态真发消息=真回隔屏, 清界面切换标记(下回进面=新段)
        if st_.get("seamless"):
            st_["seamless"] = 0
            await asyncio.to_thread(_meta_set, _meet_key(char), json.dumps(st_, ensure_ascii=False))
    def _lazy_banner():
        with db() as conn:
            r = conn.execute(
                "SELECT meta, ts FROM messages WHERE char_id=? AND "
                "CASE WHEN meta IS NULL OR json_valid(meta) THEN json_extract(meta,'$.mode_evt') END IS NOT NULL "
                "ORDER BY seq DESC LIMIT 1", (char,)).fetchone()
            last_evt, last_evt_ts = None, 0.0
            if r and r["meta"]:
                try:
                    last_evt = (json.loads(r["meta"]) or {}).get("mode")
                    last_evt_ts = float(r["ts"] or 0)
                except Exception:
                    last_evt = None
            _ms = _get_meet_state(char) or {}
            since = float(_ms.get("since") or 0)
            if cur_mode == "meet" and (last_evt != "meet" or last_evt_ts < since):
                # 1101: 再入meet而末条横幅属上一段(早于since)也补开始, 防二次见面横幅断档
                scene = (_ms.get("scene") or "").strip()
                conn.execute(
                    "INSERT INTO messages(char_id, role, kind, content, meta, ts) "
                    "VALUES (?, 'system', 'system', ?, ?, ?)",
                    (char, f"—— 意识同步开始 · 场景:{scene or '未定'} ——",
                     json.dumps({"mode_evt": 1, "mode": "meet"}, ensure_ascii=False), time.time()))
            elif cur_mode == "chat" and last_evt == "meet":
                conn.execute(
                    "INSERT INTO messages(char_id, role, kind, content, meta, ts) "
                    "VALUES (?, 'system', 'system', ?, ?, ?)",
                    (char, "—— 意识同步结束，回到隔屏聊天 ——",
                     json.dumps({"mode_evt": 1, "mode": "chat"}, ensure_ascii=False), time.time()))
    await asyncio.to_thread(_lazy_banner)
    def _store():   # B2: 消息+job同事务; B9: 服务端权威ts; M3: img_seqs逗号串挂job
        ts = time.time()
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO messages(char_id, role, kind, content, meta, ts) "
                "VALUES (?, 'user', 'text', ?, ?, ?)", (char, text or "[图片]",
                json.dumps({"mode": _mode_of(char)}, ensure_ascii=False), ts))   # 切片9: meta.mode随行
            seq = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO jobs(char_id, status, user_seq, img_seqs, created) "
                "VALUES (?, 'pending', ?, ?, ?)",
                (char, seq, ",".join(map(str, image_seqs)), ts))
            return seq, cur.lastrowid, ts
    seq, job_id, ts = await asyncio.to_thread(_store)
    _wake(char).set()   # B6: 立即唤醒该角色worker
    return JSONResponse({"seq": seq, "job_id": job_id, "ts": ts}, status_code=202)


@app.get("/api/poll")
def poll(char_id: str = "", since: int = 0, full: int = 0):
    if char_id not in CHARS and char_id != GROUP_CHAR_ID:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    with db() as conn:
        if full:
            rows = conn.execute(
                "SELECT * FROM messages WHERE char_id=? ORDER BY seq DESC LIMIT 200",
                (char_id,)).fetchall()
            rows.reverse()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE char_id=? AND seq>? ORDER BY seq ASC LIMIT 200",
                (char_id, since)).fetchall()
        errs = []
        for r in conn.execute(
                "SELECT seq, meta FROM messages WHERE char_id=? AND role='user' "
                "AND meta LIKE '%\"error\"%' ORDER BY seq ASC LIMIT 50",
                (char_id,)):
            try:
                m = json.loads(r["meta"]) if r["meta"] else {}
            except Exception:
                m = {}
            if isinstance(m, dict) and m.get("error"):
                errs.append({"seq": r["seq"],
                             "error": m["error"] if isinstance(m["error"], str) else ""})
    if char_id == GROUP_CHAR_ID:   # S2 W6: 群轮进行中特性以 GROUP_TYPING 为准
        return {"msgs": [_msg_dict(r) for r in rows], "typing": bool(GROUP_TYPING),
                "err_seqs": errs}
    return {"msgs": [_msg_dict(r) for r in rows], "typing": _is_typing(char_id),
            "err_seqs": errs}   # 审计P0-1: 实时会话失败红!pill同步源


@app.get("/api/group/typing")
def group_typing():
    """S1 H: 当前群轮进行中角色列表(内存态)"""
    return {"typing": list(GROUP_TYPING.keys())}


@app.get("/api/history")
def history(char_id: str = "", before_seq: int = 0, limit: int = 50, mode: str = ""):
    """游标分页: 取seq<before_seq的更早消息, 返回seq升序
    mode='chat': 只回聊天屏可见行(meet行/mode_evt行/意识同步横幅全滤, 口径=_CHAT_WHERE, 与digest一致)
      —— 1030-TE3: 修"见面长聊把聊天史挤出limit窗口→聊天屏空屏"的根因(此前窗口内全meet行, 客户端滤后为空)
    mode=''(默认): 原始行, 见面屏手帐用"""
    if char_id not in CHARS:
        return _err(400, f"char_id须为: {','.join(CHARS)}")
    limit = max(1, min(int(limit), 100))
    where = f"char_id=? AND {_CHAT_WHERE}" if mode == "chat" else "char_id=?"
    with db() as conn:
        if before_seq > 0:
            rows = conn.execute(
                f"SELECT * FROM messages WHERE {where} AND seq<? ORDER BY seq DESC LIMIT ?",
                (char_id, before_seq, limit)).fetchall()
        else:
            rows = conn.execute(
                f"SELECT * FROM messages WHERE {where} ORDER BY seq DESC LIMIT ?",
                (char_id, limit)).fetchall()
    rows.reverse()
    return {"msgs": [_msg_dict(r) for r in rows]}


# ---------------- M4: 唤醒/背景配置/GC/重试 ----------------

WAKE_EVENTS = {}   # B6: char → asyncio.Event, post_msg后唤醒worker


def _wake(char):
    ev = WAKE_EVENTS.get(char)
    if ev is None:
        ev = WAKE_EVENTS[char] = asyncio.Event()
    return ev


def _meta_get(key, default=None):
    with db() as conn:
        r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _meta_set(key, value):
    with db() as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


_BG_LEGACY_KEY = "bg_config"   # 切片5前全局背景; 启动时迁移至各角色桶后删除


def _bg_key(char):
    return f"bg:{char}"


def _bg_current(char):
    try:
        v = json.loads(_meta_get(_bg_key(char)) or "{}")
        if isinstance(v, dict) and v.get("mode") in ("none", "color", "image"):
            if v["mode"] == "color":   # 切片5R: 纯色退役, 遗留桶降级为none
                return {"mode": "none", "value": ""}
            return {"mode": v["mode"], "value": str(v.get("value") or "")}
    except Exception:
        pass
    return {"mode": "none", "value": ""}


def _bg_all():
    """切片5: 五角色背景 {char_id: {mode, value}}"""
    return {c: _bg_current(c) for c in CHARS + ["group"]}   # S3.1: 含群聊桶


def _bg_referenced():
    """切片5: 当前被任一角色引用的背景图绝对路径集合(存图清理/GC共用)"""
    keep = set()
    for bg in _bg_all().values():
        if bg["mode"] == "image" and bg["value"]:
            fp = _media_fp(bg["value"])
            if fp:
                keep.add(os.path.abspath(fp))
    return keep


def _bg_migrate_legacy():
    """切片5一次性: 旧全局bg_config → 复制到五角色桶, 防升级丢背景"""
    raw = _meta_get(_BG_LEGACY_KEY)
    if not raw:
        return
    try:
        v = json.loads(raw)
        assert isinstance(v, dict) and v["mode"] in ("none", "color", "image")
    except Exception:
        v = {"mode": "none", "value": ""}
    for c in CHARS:
        m = "none" if v["mode"] == "color" else v["mode"]   # 切片5R: 纯色退役
        _meta_set(_bg_key(c), json.dumps(
            {"mode": m, "value": str(v.get("value") or "")},
            ensure_ascii=False))
    with db() as conn:
        conn.execute("DELETE FROM meta WHERE key=?", (_BG_LEGACY_KEY,))
    print(f"[chatapp] bg迁移: legacy->{len(CHARS)}桶 mode={v['mode']}", flush=True)


def _avatar_path(cid):
    """切片5: 头像存在才返回/media路径, 前端无图时回退色块"""
    fp = os.path.join(MEDIA_DIR, "avatars", f"{cid}.jpg")
    return f"/media/avatars/{cid}.jpg" if os.path.isfile(fp) else ""


def _media_gc():
    """P2-8: 删除无引用媒体(in/out/voice/bg, age>1h); 各角色当前背景图豁免; 返回删除数"""
    keep = set()
    with db() as conn:
        for r in conn.execute(
                "SELECT media_path FROM messages WHERE media_path IS NOT NULL").fetchall():
            fp = _media_fp(r["media_path"])
            if fp:
                keep.add(os.path.abspath(fp))
    keep |= _bg_referenced()   # 切片5: 所有角色当前背景图均豁免
    n, now = 0, time.time()
    for sub in ("in", "out", "voice", "bg"):
        d = os.path.join(MEDIA_DIR, sub)
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            fp = os.path.join(d, f)
            try:
                if os.path.abspath(fp) in keep:
                    continue
                if now - os.path.getmtime(fp) > 3600:
                    os.unlink(fp)
                    n += 1
            except OSError:
                continue
    return n


def _retryable(e):
    """M4: 瞬时/上游错误自动重试判定(429/上游模型错误/超时等)"""
    s = str(e)
    return ("上游模型错误" in s or "agent内部错误" in s or "429" in s
            or "timeout" in s.lower() or "timed out" in s.lower()
            or isinstance(e, TimeoutError))


def _friendly_err(e):
    s = str(e)
    if isinstance(e, TimeoutError) or "超时" in s:
        return "网络超时了"
    if "429" in s:
        return "对方占线中"
    return "信号不好"


def _update_msg_meta(seq, fn):
    try:
        with db() as conn:
            old = conn.execute("SELECT meta FROM messages WHERE seq=?",
                               (seq,)).fetchone()
            if not old:
                return
            try:
                meta = json.loads(old["meta"]) if old["meta"] else {}
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            ret = fn(meta)
            conn.execute("UPDATE messages SET meta=? WHERE seq=?",
                         (json.dumps(meta, ensure_ascii=False), seq))
            return ret   # 审计P2-3: 返回fn结果供_clear_error_hint拿err_sys_seq
    except Exception:
        return None


def _mark_user_error(char, user_seq, e):
    """M4: 终败→user行meta.error打标(前端红!角标+可重试)
    审计P2-3: 记err_sys_seq, 成功后由_clear_error_hint撤掉配套system提示行"""
    if not user_seq:
        return
    sys_seq = _insert_msg(char, "system", "system", f"{_friendly_err(e)}, 点红色感叹号可重试", None, {"mode": _mode_of_user_row(user_seq) or _mode_of(char)})   # 审计P2-6: 与user行同屏
    _update_msg_meta(user_seq, lambda m: m.update(error=_friendly_err(e), err_sys_seq=sys_seq))


def _clear_error_hint(user_seq):
    """成功后清error标; 审计P2-3: 连带撤掉'点红!重试'system提示行"""
    if not user_seq:
        return

    def _fn(m):
        ss = m.pop("err_sys_seq", None)
        m.pop("error", None)
        return ss
    sys_seq = _update_msg_meta(user_seq, _fn)
    if isinstance(sys_seq, int):
        try:
            with db() as conn:
                conn.execute("DELETE FROM messages WHERE seq=? AND role='system'",
                             (sys_seq,))
        except Exception:
            pass


def _agent_ctx_chars(svc):
    """B10: 估算agent进程内上下文字符量(取不到返回0)"""
    try:
        hist = list(svc.agent.llmclient.backend.history) if svc.agent else []   # 快照: 防遍历中agent线程append
        return sum(len(str(getattr(m, "content", "") or "")) for m in hist)
    except Exception:
        return 0


async def _bg_gc_loop():
    """P2-8: 启动先跑一轮, 之后每24h一轮"""
    while True:
        try:
            n = await asyncio.to_thread(_media_gc)
            if n:
                print(f"[chatapp] 媒体GC回收{n}个文件", flush=True)
        except Exception as e:
            print(f"[chatapp] 媒体GC失败: {e}", flush=True)
        await asyncio.sleep(24 * 3600)


@app.get("/api/config")
def config_get():
    """切片5: 前端启动拉取各角色背景+用户头像"""
    return {"bg_all": _bg_all(), "avatar_user": _avatar_path("user")}


@app.post("/api/config/bg")
async def bg_set(request: Request):
    """M4: 会话背景 none|image; image=multipart(file), 存media/bg/只留最新一张"""
    try:
        cl = int(request.headers.get("content-length") or 0)
        if cl > 8 * 1024 * 1024:
            return _err(413, "背景图过大(>8MB)")
        form = await request.form()
    except Exception:
        return _err(400, "请求体须为multipart/form-data")
    char = str(form.get("char_id") or "").strip()
    if char not in CHARS and char != "group":   # S3.1: 群聊背景桶
        return _err(400, "char_id须为: " + "/".join(CHARS))
    mode = str(form.get("mode") or "").strip()
    if mode not in ("none", "image"):   # 切片5R: 纯色已退役
        return _err(400, "mode须为 none/image")
    value = ""
    if mode == "image":
        f = form.get("file")
        if f is None or isinstance(f, str):
            return _err(400, "image模式须携带file字段")
        raw = await f.read()
        is_jpg = raw.startswith(b"\xff\xd8\xff")
        is_png = raw.startswith(b"\x89PNG")
        is_webp = raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP"
        if not raw or not (is_jpg or is_png or is_webp):
            return _err(400, "背景图仅支持jpg/png/webp")
        if len(raw) > 8 * 1024 * 1024:   # 审计P1-1: 读后限长, 恶意块头谎报length时兜底
            return _err(413, "背景图过大(>8MB)")

        def _save_bg():
            d = os.path.join(MEDIA_DIR, "bg")
            os.makedirs(d, exist_ok=True)
            ext = "webp" if is_webp else ("png" if is_png else "jpg")
            name = f"bg_{int(time.time() * 1000)}.{ext}"
            with open(os.path.join(d, name), "wb") as w:
                w.write(raw)
            return name
        name = await asyncio.to_thread(_save_bg)
        value = f"/media/bg/{name}"
    await asyncio.to_thread(_meta_set, _bg_key(char),
                            json.dumps({"mode": mode, "value": value},
                                       ensure_ascii=False))
    keep = _bg_referenced()   # 切片5R: 落库后算引用, 无人引用的旧图即回收
    def _gc_bg():
        d = os.path.join(MEDIA_DIR, "bg")
        if not os.path.isdir(d):
            return
        for f2 in os.listdir(d):
            fp = os.path.abspath(os.path.join(d, f2))
            if fp not in keep:
                try:
                    os.unlink(fp)
                except OSError:
                    pass
    await asyncio.to_thread(_gc_bg)
    return {"ok": True, "bg": {"mode": mode, "value": value}}


@app.post("/api/retry")
async def retry_msg(request: Request):
    """M4: 重试失败消息: 复用原user行+原job的img_seqs建新job; 成功后worker清error标"""
    try:
        body = await request.json()
    except Exception:
        return _err(400, "请求体不是合法JSON")
    if not isinstance(body, dict):
        return _err(400, "请求体须为JSON对象")
    char = str(body.get("char_id") or "").strip()
    seq = body.get("seq")
    if char not in CHARS or not str(seq).strip().isdigit():
        return _err(400, "参数不合法")

    def _store():
        with db() as conn:
            r = conn.execute(
                "SELECT seq FROM messages WHERE seq=? AND char_id=? AND role='user'",
                (int(seq), char)).fetchone()
            if not r:
                return None
            # 审计P0-2: 在途守卫——同user_seq已有pending/running job直接拒(防重复消费)
            j_now = conn.execute(
                "SELECT id FROM jobs WHERE char_id=? AND user_seq=? "
                "AND status IN ('pending','running') LIMIT 1",
                (char, int(seq))).fetchone()
            if j_now:
                return -1
            # 审计P0-2: 只允许重试终败消息(meta.error存在), 防隐性重发
            mrow = conn.execute("SELECT meta FROM messages WHERE seq=?",
                                (int(seq),)).fetchone()
            try:
                mmeta = json.loads(mrow["meta"]) if mrow and mrow["meta"] else {}
            except Exception:
                mmeta = {}
            if not (isinstance(mmeta, dict) and mmeta.get("error")):
                return -2
            j = conn.execute(
                "SELECT img_seqs FROM jobs WHERE char_id=? AND user_seq=? "
                "ORDER BY id DESC LIMIT 1", (char, int(seq))).fetchone()
            img_seqs = (j["img_seqs"] if j and j["img_seqs"] else "") or ""
            keep = [s for s in img_seqs.split(",") if s.strip().isdigit()]
            if keep:
                q = ",".join("?" * len(keep))
                rows = conn.execute(
                    "SELECT seq FROM messages WHERE seq IN (%s) AND char_id=? "
                    "AND role='user' AND kind='image_in'" % q,
                    [int(s) for s in keep] + [char]).fetchall()
                keep = [str(x["seq"]) for x in rows]
            cur = conn.execute(
                "INSERT INTO jobs(char_id, status, user_seq, img_seqs, created) "
                "VALUES (?, 'pending', ?, ?, ?)",
                (char, int(seq), ",".join(keep), time.time()))
            return cur.lastrowid
    job_id = await asyncio.to_thread(_store)
    if job_id is None:
        return _err(404, "消息不存在或非用户消息")
    if job_id == -1:   # P0-2: 在途守卫
        return _err(409, "该消息已有任务在途, 请稍候")
    if job_id == -2:   # P0-2: 非终败消息不可重试
        return _err(400, "该消息无失败标记, 无需重试")
    _wake(char).set()
    return JSONResponse({"ok": True, "job_id": job_id}, status_code=202)


@app.get("/api/worldbook")
def worldbook_get(scope: str = ""):
    """M2: 世界书(五角色共享一份); S1: scope=group读群世界书(缺省=私聊)"""
    key = GROUP_WORLDBOOK_KEY if scope == "group" else WORLDBOOK_KEY
    return {"worldbook": get_worldbook(key)}


@app.put("/api/worldbook")
async def worldbook_put(request: Request, scope: str = ""):
    try:
        body = await request.json()
    except Exception:
        return _err(400, "body须为JSON")
    if not isinstance(body, dict) or "worldbook" not in body or not isinstance(body["worldbook"], str):
        return _err(400, "body须为 {\"worldbook\": 文本}(空串=清空,须显式传键)")
    text = body["worldbook"]
    key = GROUP_WORLDBOOK_KEY if scope == "group" else WORLDBOOK_KEY
    await asyncio.to_thread(set_worldbook, text, key)
    updated = await asyncio.to_thread(_hot_update_worldbook)
    if scope == "group":
        print(f"[chatapp] group: worldbook已保存({len(text)}字), 热更新{updated}个agent", flush=True)
    else:
        print(f"[chatapp] worldbook已保存({len(text)}字), 热更新{updated}个agent", flush=True)
    return {"ok": True, "updated_agents": updated}


@app.get("/")
async def index():
    # no-cache: 允许缓存但强制revalidate, 防iOS PWA启发式缓存吃旧CSS(PWA灰缝1027案)
    return FileResponse(os.path.join(WEB_DIR, "index.html"),
                        headers={"Cache-Control": "no-cache"})


@app.get("/manifest.json")   # M4 PWA
def manifest_ep():
    return FileResponse(os.path.join(WEB_DIR, "manifest.json"),
                        media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")   # 1102-B: SW壳缓存脚本; no-cache保更新及时推送(浏览器对sw.js默认24h硬缓存)
def sw_ep():
    return FileResponse(os.path.join(WEB_DIR, "sw.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


@app.get("/apple-touch-icon.png")
def apple_icon_ep():
    return FileResponse(os.path.join(WEB_DIR, "icons", "192.png"),
                        media_type="image/png")


@app.get("/icons/{name}")           # M4 PWA图标
def icons_ep(name: str):
    fp = os.path.join(WEB_DIR, "icons", os.path.basename(name))
    if not os.path.isfile(fp):
        return _err(404, "图标不存在")
    return FileResponse(fp, media_type="image/png")


os.makedirs(MEDIA_DIR, exist_ok=True)   # B3: 无条件挂载, 非main入口跑(如uvicorn直启)不丢媒体路由
app.mount("/media", StaticFiles(directory=MEDIA_DIR), name="media")


def main():
    lock = ensure_single_instance(LOCK_PORT, "chatapp")   # 单例锁(独立GA_LOCK_PORT, 勿用878x)
    init_db()
    recover_jobs()
    _meets = [c for c, m in _all_modes().items() if m == "meet"]
    if _meets:   # 切片8: mode态用时现读零恢复成本, 此行=重启自愈开机自报告
        print(f"[chatapp] meet_state 恢复: {_meets}", flush=True)
    print(f"[chatapp] serving {CHAT_HOST}:{CHAT_PORT} (db={DB_PATH})", flush=True)
    uvicorn.run(app, host=CHAT_HOST, port=CHAT_PORT, log_level="info")


if __name__ == "__main__":
    main()
