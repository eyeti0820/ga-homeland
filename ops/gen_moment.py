#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 朋友圈生成器（发圈 + 回评主人 + 角色互评）。

用法（GA 系统 python3，非 server venv）：
    python3 ops/gen_moment.py --actor xiazhou                 # 发圈（默认）
    python3 ops/gen_moment.py --actor qiyu --dry-run          # 只打印 prompt，不调模型不写库
    python3 ops/gen_moment.py --actor xiazhou --force         # 当日已发也强制再发
    python3 ops/gen_moment.py --actor lishen --interact       # 处理待回评（master_comment/master_reply）
    python3 ops/gen_moment.py --actor qiyu --cross            # 看别人的圈，决定是否互评

防重复三件套：
    1) 每日门：当日该角色已有 post → 跳过（--force 覆盖）
    2) 种子随机：seeds/moments_seeds.json 随机 event/mood/scene
    3) 相似度门：生成结果与本角色近期 post 相似度 > 0.7 → 重试一次，仍超 → 放弃
"""
import argparse
import base64
import datetime
import difflib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, BASE)
from gen_note_reply import setup_ga, resolve_char_session, resolve_session_duty, api, CHAR_NAME, ask_llm, tidy_lines  # noqa: E402

DEFAULT_GA_ROOT = "/Users/potato/Library/Application Support/GenericAgent/runtime/app"

# 日轮值表(1226主人定): 按上号班时段排序, day%5 取当日轮值者; 改顺序只动这一行
MOMENT_ROSTER = ["xiazhou", "shenxinghui", "lishen", "qiyu", "qinche"]


def roster_holder(day: int) -> str:
    return MOMENT_ROSTER[day % len(MOMENT_ROSTER)]


SEEDS = json.load(open(os.path.join(ROOT, "seeds", "moments_seeds.json"), encoding="utf-8"))
SEEDS_USED_PATH = os.path.join(ROOT, "seeds", "moments_seeds_used.json")
SEED_REUSE_WINDOW = 10  # 最近用过的N个事件种子不再抽（防同一事件反复发圈）

# 本地生图 API（Mac Studio 自建，Tailscale 域名；详见 task spec_common）
IMAGE_API_URL = "https://potatomac-studio.tailbcb960.ts.net/img/v1/images/generations"
IMAGE_API_KEY = "ga-local"
IMAGE_MODEL = "qwen-image-2.1"
IMAGE_SIZE = "1024x1024"
IMAGE_TIMEOUT = 300
IMAGE_RETRIES = 1
MOMENTS_DIR = os.path.join(ROOT, "web", "assets", "moments")
MAX_IMAGE_PROMPTS = 3
IMAGE_PROMPT_MAX = 120  # 契约 ≤60 字，代码硬兜底 120
IMAGE_TOTAL_BUDGET = 480  # 生图总时长预算（秒）


def _image_prompt(prompt):
    """补齐画面无文字/水印约束。"""
    p = (prompt or "").strip()
    if "不出现文字" not in p or "水印" not in p:
        p = p.rstrip("，。；; ") + ("，" if p else "") + "画面中不出现文字、水印"
    return p


def gen_image(prompt, out_path, timeout=IMAGE_TIMEOUT, retries=IMAGE_RETRIES):
    """调用本地生图 API 生成一张图写入 out_path（二进制）；失败重试 retries 次，最终失败抛异常。
    T2 可直接 import 复用。只用 stdlib urllib.request。"""
    payload = {"model": IMAGE_MODEL, "prompt": _image_prompt(prompt), "size": IMAGE_SIZE}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                IMAGE_API_URL, data=data, method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {IMAGE_API_KEY}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            obj = json.loads(raw)
            data_list = obj.get("data") or []
            b64 = (data_list[0] or {}).get("b64_json") if data_list else None
            if not b64:
                raise RuntimeError(f"响应缺少 data[0].b64_json: {raw[:120]}")
            png = base64.b64decode(b64)
            if not png:
                raise RuntimeError("b64_json 解码为空")
            with open(out_path, "wb") as f:
                f.write(png)
            return out_path
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {e.code}: {detail or e.reason}")
        except Exception as e:
            last_err = e
        if attempt < retries:
            print(f"[warn] 生图失败，重试({attempt + 1}/{retries}): {last_err}")
            time.sleep(1)
    raise RuntimeError(str(last_err) or last_err.__class__.__name__)


def _next_image_name(actor, k, now=None, rerun=False):
    """同日同角色重跑防覆盖：基础名已存在（或本次为同日重跑）则追加 _HHMM；仍冲突则 _HHMMSS / 序号。"""
    now = now or datetime.datetime.now()
    date_s, hm, hms = now.strftime("%Y%m%d"), now.strftime("%H%M"), now.strftime("%H%M%S")
    base = f"mnt_{date_s}_{actor}_{k}.png"
    if not rerun and not os.path.exists(os.path.join(MOMENTS_DIR, base)):
        return base
    candidates = [
        f"mnt_{date_s}_{actor}_{k}_{hm}.png",
        f"mnt_{date_s}_{actor}_{k}_{hms}.png",
    ]
    for name in candidates:
        if not os.path.exists(os.path.join(MOMENTS_DIR, name)):
            return name
    n = 2
    while True:
        name = f"mnt_{date_s}_{actor}_{k}_{hms}_{n}.png"
        if not os.path.exists(os.path.join(MOMENTS_DIR, name)):
            return name
        n += 1


def generate_moment_images(prompts, actor):
    """逐条生图（单张失败重试1次并跳过）；返回相对 web 根的路径列表；全失败返回 []。"""
    if not prompts:
        return []
    os.makedirs(MOMENTS_DIR, exist_ok=True)
    today_prefix = f"mnt_{datetime.datetime.now().strftime('%Y%m%d')}_{actor}_"
    rerun = any(f.startswith(today_prefix) and f.endswith(".png")
                for f in os.listdir(MOMENTS_DIR))
    images, errors = [], []
    started = time.time()
    for k, prompt in enumerate(prompts, 1):
        if time.time() - started > IMAGE_TOTAL_BUDGET:
            print("[skip] image budget exceeded")
            break
        fname = _next_image_name(actor, k, rerun=rerun)
        out_path = os.path.join(MOMENTS_DIR, fname)
        print(f"[info] 正在生成配图 {k}/{len(prompts)}：{prompt[:50]}")
        try:
            gen_image(prompt, out_path)
            images.append(f"assets/moments/{fname}")
            print(f"[ok] 配图{k}已保存：assets/moments/{fname}")
        except Exception as e:
            if os.path.exists(out_path):
                try:
                    os.remove(out_path)
                except OSError:
                    pass
            errors.append(str(e))
            print(f"[warn] 配图{k}生成失败: {e}")
    if not images and errors:
        print(f"[warn] 图片生成失败: {'; '.join(errors)[:300]}")
    return images


def extract_image_prompts(out):
    """从模型输出提取配图提示词：逐条 tidy_lines+strip、过滤空串、最多 3 条。"""
    raw = out.get("image_prompts") if isinstance(out, dict) else None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    prompts = []
    for item in raw:
        if not isinstance(item, str):
            continue
        p = tidy_lines(item).strip()
        if not p:
            continue
        if len(p) > IMAGE_PROMPT_MAX:
            p = p[:IMAGE_PROMPT_MAX]
            print("[warn] image prompt truncated")
        prompts.append(p)
        if len(prompts) >= MAX_IMAGE_PROMPTS:
            break
    return prompts

# 角色关系提示（互评用，简化版；后续可挪进 seeds）
# 1012: value 尾部追加互称指引(互评B药方)——模型曾把对主人的爱称扣到圈主头上(小猫/宝宝/小墨), 明确给ta"对这个人怎么叫"的出口
RELATION = {
    ("xiazhou", "shenxinghui"): "多年搭档，默契但话少，互相信任；你叫他「沈星回」",
    ("shenxinghui", "xiazhou"): "多年搭档，默契但话少，互相信任；你叫他「夏以昼」，熟稔时可叫「搭档」",
    ("xiazhou", "qiyu"): "熟人，互相看不顺眼又总一起吃饭；你叫他「祁煜」",
    ("qiyu", "xiazhou"): "熟人，互相看不顺眼又总一起吃饭；你叫他「夏教官」（带点不服气）",
    ("lishen", "xiazhou"): "旧识，彼此尊重，说话直接；你叫他「夏以昼」",
    ("xiazhou", "lishen"): "旧识，彼此尊重，说话直接；你叫他「黎深」或「黎医生」",
    ("qinche", "xiazhou"): "道上打过照面，互相警惕又有点欣赏；你叫他「夏以昼」",
    ("xiazhou", "qinche"): "道上打过照面，互相警惕又有点欣赏；你叫他「秦彻」",
    ("lishen", "shenxinghui"): "点头之交，客气但有距离；你叫他「沈星回」",
    ("shenxinghui", "lishen"): "点头之交，客气但有距离；你叫他「黎医生」",
    ("qiyu", "lishen"): "认识，一个感性一个理性，偶尔互相调侃；你叫他「黎医生」",
    ("lishen", "qiyu"): "认识，一个感性一个理性，偶尔互相调侃；你叫他「祁煜」",
    ("qiyu", "shenxinghui"): "不熟，只在共同朋友场合见过；你叫他「沈星回」",
    ("shenxinghui", "qiyu"): "不熟，只在共同朋友场合见过；你叫他「祁煜」",
    ("qinche", "lishen"): "地下诊所打过交道，互欠过人情；你叫他「黎医生」",
    ("lishen", "qinche"): "地下诊所打过交道，互欠过人情；你叫他「秦彻」",
    ("qiyu", "qinche"): "委托关系认识，互相觉得对方有意思；你叫他「秦彻」或「秦老板」",
    ("qinche", "qiyu"): "委托关系认识，互相觉得对方有意思；你叫他「艺术家」（他是画画的）",
    ("shenxinghui", "qinche"): "几乎不认识，只在情报里见过名字；你叫他「秦彻」（保持警惕）",
    ("qinche", "shenxinghui"): "几乎不认识，只在情报里见过名字；你叫他「沈星回」（保持警惕）",
}


def load_tpl(name):
    """从 prompts/*.md 抽第一个 ``` 代码块作为模板。"""
    txt = open(os.path.join(ROOT, "prompts", name), encoding="utf-8").read()
    m = re.search(r"```\n(.*?)\n```", txt, re.S)
    if not m:
        raise SystemExit(f"[gen_moment] 模板缺失：prompts/{name}")
    return m.group(1)


def parse_json_loose(raw):
    """宽松解析模型输出：先 json.loads，再 strict=False 重试（坑19: 字符串值内裸换行），再正则兜底，最后整行当 content。"""
    t = raw.strip()
    t = re.sub(r"^```(json)?|```$", "", t, flags=re.M).strip()
    try:
        return json.loads(t)
    except Exception:
        try:
            return json.loads(t, strict=False)
        except Exception:
            pass
        m = re.search(r'\{[^{}]*"content"[^{}]*\}', t, re.S)
        if m:
            try:
                return json.loads(m.group(0), strict=False)
            except Exception:
                c = re.search(r'"content"\s*:\s*"([^"]+)"', m.group(0))
                if c:
                    return {"content": c.group(1)}
        line1 = t.splitlines()[0].strip() if t.strip() else ""
        if line1.startswith('{"') or '"content"' in line1:
            return {"content": ""}  # 坑19变体: 折行/截断的JSON壳行禁当正文(踩坑:10-10 qiyu post9059壳入正文)
        return {"content": line1}


def today_str():
    import datetime
    return datetime.date.today().isoformat()


def actor_id_of(base, actor):
    r = api(base, "GET", "/api/actors")
    actors = r["items"] if isinstance(r, dict) and "items" in r else r
    for a in actors:
        if a["name"] == CHAR_NAME[actor]:
            return a["id"]
    raise SystemExit(f"[gen_moment] 找不到角色 {actor}")


def my_recent_posts(base, aid, limit=8):
    r = api(base, "GET", f"/api/posts?actor_id={aid}&limit={limit}")
    for k in ("posts", "items"):
        if isinstance(r, dict) and k in r:
            return r[k]
    return r


def similar(a, b):
    return difflib.SequenceMatcher(None, a, b).ratio()


def load_seed_used():
    try:
        return json.load(open(SEEDS_USED_PATH, encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seed_used(state):
    json.dump(state, open(SEEDS_USED_PATH, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def home_context(base):
    """最近 5 条动态摘要（喂 prompt 的家园上下文）。"""
    r = api(base, "GET", "/api/posts?limit=5")
    posts = r.get("posts") if isinstance(r, dict) else r
    lines = [f"- {p.get('author_name', '?')}：{p['content'][:40]}" for p in posts]
    return "\n".join(lines) if lines else "（家园最近很安静）"



def lore_block(path):
    """--lore-file 世界知识注入：文件存在则读入（供模板 {{lore}} 替换，位于 persona 之后）；未传/不存在返回空串，行为与原来完全一致。"""
    if not path:
        return ""
    try:
        t = open(path, encoding="utf-8").read().strip()
    except FileNotFoundError:
        print(f"[warn] --lore-file 不存在，忽略：{path}")
        return ""
    return f"\n【补充设定（世界知识参考）】\n{t}\n" if t else ""

def build_post_prompt(persona, recall_mem, few_shot, seed, ctx, lore=""):
    tpl = load_tpl("moment_post.md")
    return (tpl.replace("{{persona_self}}", persona[:3000])
            .replace("{{lore}}", lore)
            .replace("{{recall_mem}}", recall_mem or "（无相关记忆）")
            .replace("{{few_shot_posts}}", few_shot or "你还没发过圈，这是第一条")
            .replace("{{seed_event}}", seed["event"])
            .replace("{{seed_mood}}", seed["mood"])
            .replace("{{seed_scene}}", seed["scene"])
            .replace("{{home_context}}", ctx))


def run_post(args, llmcore, char_config, persona):
    base, aid = args.api, args.actor_id
    recent = my_recent_posts(base, aid)
    today = today_str()
    if not args.force and any(str(p.get("created_at", "")).startswith(today) for p in recent):
        print(f"[skip] {CHAR_NAME[args.actor]} 今天已发过圈（--force 可覆盖）")
        return 0
    if getattr(args, "free", False):
        # 1020 周轮值自由发圈: 记忆驱动, 不限于种子命题与近期聊天; 种子池仅作回落
        ctx = home_context(base)
        seed = {"event": "（自由命题：从你的记忆、近期心事或生活琐事里挑一件今天真正想说的，不限任何预设命题，也不限于近期聊天）",
                "mood": "（由你此刻的心情自然决定）",
                "scene": "（由你想说的事自然带出）"}
        mem = char_config.recall(ctx[:60] + " 日常心事") or char_config.recall("日常生活 心情")
    else:
        used_ev = load_seed_used().get(args.actor, [])
        pool = [e for e in SEEDS[args.actor]["events"] if e not in used_ev] or SEEDS[args.actor]["events"]
        seed = {"event": random.choice(pool),
                "mood": random.choice(SEEDS[args.actor]["moods"]),
                "scene": random.choice(SEEDS[args.actor]["scenes"])}
        mem = char_config.recall(seed["event"])
    few_shot = "\n".join(f"- {p['content'][:50]}" for p in recent[:8]) or None
    prompt = build_post_prompt(persona, mem, few_shot, seed, home_context(base), lore_block(args.lore_file))

    print(f"== 发圈任务：{CHAR_NAME[args.actor]} | 种子: {seed['event']} / {seed['mood']} / {seed['scene']}")
    if args.dry_run:
        print(prompt)
        print("将生成的配图提示词: [...]")
        print("== dry-run 结束，未调模型未写库")
        return 0

    sess, _ = resolve_session_duty(llmcore, args.ga_root, args.actor)  # 1012: duty门禁选模型
    body, ok = "", False
    for attempt in (1, 2):
        body = ask_llm(llmcore, args.ga_root, args.actor, prompt, sess=sess)
        if body is None:
            print("[fail] 模型双渠道失败，本条朋友圈不发")
            return 1
        out = parse_json_loose(body)
        content = tidy_lines((out.get("content") or "").strip())
        if not content:
            print(f"[retry{attempt}] 输出解析为空，原始：{body[:120]}")
            continue
        worst = max((similar(content, p["content"]) for p in recent), default=0.0)
        if worst > 0.7:
            print(f"[retry{attempt}] 相似度 {worst:.2f} > 0.70，重试")
            continue
        # 内容过门 → 入库前生图（全失败也照发纯文字圈，绝不因生图丢圈）
        image_prompts = extract_image_prompts(out)
        images = []
        if os.environ.get("GA_MOMENTS_NO_IMAGE") == "1":
            print("[info] GA_MOMENTS_NO_IMAGE=1，跳过配图生成")
        else:
            print(f"将生成的配图提示词: {image_prompts}")
            if image_prompts:
                try:
                    images = generate_moment_images(image_prompts, args.actor)
                except Exception as e:
                    print(f"[warn] 图片生成失败: {e}")
                    images = []
        payload = {"actor_id": aid, "content": content,
                   "gen_task_id": f"gen_moment:{today}:{args.actor}"}
        if images:
            payload["images"] = images
        r = api(base, "POST", "/api/posts", payload)
        print(f"[ok] 已发圈 post_id={r['id']}：{content}")
        if images:
            print(f"[ok] 配图：{', '.join(images)}")
        from homeland_ingest import homeland_ingest
        homeland_ingest(char_config, "moment", "朋友圈", "发了新朋友圈动态", content)
        st = load_seed_used()
        if seed["event"] in SEEDS[args.actor]["events"]:
            st.setdefault(args.actor, []).append(seed["event"])
            st[args.actor] = st[args.actor][-SEED_REUSE_WINDOW:]
            save_seed_used(st)
        ok = True
        break
    if not ok:
        if getattr(args, "free", False) and not getattr(args, "_fell_back", False):
            print("[fallback] 自由模式未过门，回落种子池命题模式重试一次")
            args._fell_back = True
            return run_post(args, llmcore, char_config, persona)
        print("[giveup] 两次尝试未过相似度/解析门，放弃本次（不写库）")
    return 0


def run_interact(args, llmcore, char_config, persona):
    """处理 kind=master_comment / master_reply 的 pending unread。"""
    base, aid = args.api, args.actor_id
    unread = api(base, "GET", f"/api/unread?actor_id={aid}&status=pending")["items"]
    tasks = [u for u in unread if u["kind"] in ("master_comment", "master_reply")]
    if not tasks:
        print(f"[skip] {CHAR_NAME[args.actor]} 无待回评")
        return 0
    tpl = load_tpl("moment_interact.md")
    sess = None
    for t in tasks:
        # unread 条目自带 ref：{post_id, actor_id, parent_id, content}（服务端已拼好）
        ref = t.get("ref") or {}
        posts = api(base, "GET", "/api/posts?limit=50")
        posts = posts.get("posts") if isinstance(posts, dict) else posts
        target = next((p for p in posts if p["id"] == ref.get("post_id")), None)
        if not target:
            print(f"[warn] unread {t['id']} 找不到对应帖子，标 done 跳过")
            api(base, "POST", f"/api/unread/{t['id']}/done")
            continue
        master_c = {"id": t["ref_id"], "content": ref.get("content", ""),
                    "author_name": "主人", "parent_id": ref.get("parent_id")}
        thread = "\n".join(
            f"{'  ' if c.get('parent_id') else ''}{c.get('author_name', '?')}：{c['content']}"
            for c in target["comments"])
        _on = target.get("author_name") or "对方"
        own_post = target.get("author_name") == CHAR_NAME.get(args.actor)
        if own_post:
            own_label = "【你发的朋友圈】"
        else:
            own_label = f"【{_on} 发的圈】（注意：这是{_on}的圈，不是你的；主人这条评论默认是对{_on}说的）"
        if sess is None:
            sess, _ = resolve_session_duty(llmcore, args.ga_root, args.actor)  # 1012: duty门禁选模型
        mem = char_config.recall(master_c["content"])
        prompt = (tpl.replace("{{persona_self}}", persona[:3000])
                  .replace("{{lore}}", lore_block(args.lore_file))
                  .replace("{{recall_mem}}", mem or "（无相关记忆）")
                  .replace("{{post_ownership}}", own_label)
                  .replace("{{post_content}}", target["content"])
                  .replace("{{comments_thread}}", thread)
                  .replace("{{master_comment}}", f"{master_c.get('author_name', '主人')}：{master_c['content']}")
                  .replace("{{home_context}}", home_context(base)))
        print(f"== 回评任务：{CHAR_NAME[args.actor]} ← {master_c['content'][:30]}")
        if args.dry_run:
            print(prompt); continue
        body = ask_llm(llmcore, args.ga_root, args.actor, prompt, sess=sess)
        if body is None:
            continue  # 双渠道失败, 任务留待下轮
        content = tidy_lines((parse_json_loose(body).get("content") or "").strip())
        if not content:
            print(f"[fail] 解析为空：{body[:120]}"); continue
        api(base, "POST", f"/api/posts/{target['id']}/comments", {
            "actor_id": aid, "content": content,
            "parent_id": master_c["id"], "gen_task_id": f"reply:{t['id']}"})
        api(base, "POST", f"/api/unread/{t['id']}/done")
        print(f"[ok] 已回评：{content}")
        from homeland_ingest import homeland_ingest
        homeland_ingest(char_config, "moment_reply", "朋友圈回评",
                        f"主人评论{'我' if own_post else _on}的动态「{target['content'][:40]}」说：{master_c['content'][:60]}，我回复", content)
    return 0


def pick_cross_target(posts, aid):
    """挑互评目标(1226补丁): 滤掉自己的圈和NPC(6)的圈后, 优先"未评过"的;
    前5条全评过时扩大到全部候选; 全部评过返回(None, 原因)。
    旧行为是 random.choice(cands[:5]) 抽中已评圈就空手跳过, 导致新圈常等不到互评。"""
    cands = [p for p in posts if p.get("actor_id") != aid and p.get("actor_id") != 6]
    if not cands:
        return None, "没有别人的圈可看"
    is_fresh = lambda p: not any(c.get("actor_id") == aid for c in (p.get("comments") or []))
    fresh = [p for p in cands[:5] if is_fresh(p)] or [p for p in cands if is_fresh(p)]
    if not fresh:
        return None, f"最近{len(cands)}条别人的圈都已评过"
    return random.choice(fresh), None


def run_cross(args, llmcore, char_config, persona):
    """看别人的最新圈，决定是否互评。"""
    base, aid = args.api, args.actor_id
    posts = api(base, "GET", "/api/posts?limit=10")
    posts = posts.get("posts") if isinstance(posts, dict) else posts
    target, why = pick_cross_target(posts, aid)
    if target is None:
        print(f"[skip] {why}"); return 0
    other = next((k for k, v in CHAR_NAME.items() if v == target.get("author_name")), None)
    if other is None:
        print("[skip] 对方不在五角色名单"); return 0
    already = any(c.get("actor_id") == aid for c in target.get("comments", []))
    if already:  # 保险(pick_cross_target已滤, 防comments结构异常)
        print(f"[skip] 已评过 {target['id']}"); return 0
    full = open(os.path.join(ROOT, "prompts", "moment_interact.md"), encoding="utf-8").read()
    cross = full[full.find("## 角色互评"):] if "## 角色互评" in full else full
    m = re.search(r"```\n(.*?)\n```", cross, re.S)
    if not m:
        raise SystemExit("[gen_moment] cross 模板缺失（## 角色互评 节）")
    cross_tpl = m.group(1)
    # 注：勿用 load_tpl——它只抽文件第一个代码块（interact节），cross节会被静默丢弃导致互评误用主人评论模板(1012排查实锤)
    sess = None
    mem = char_config.recall(target["content"][:60])
    thread = "\n".join(f"{'  ' if c.get('parent_id') else ''}{c.get('author_name','?')}：{c['content']}"
                       for c in target.get("comments", []))
    prompt = (cross_tpl.replace("{{persona_self}}", persona[:3000])
              .replace("{{lore}}", lore_block(args.lore_file))
              .replace("{{recall_mem}}", mem or "（无相关记忆）")
              .replace("{{other_name}}", CHAR_NAME[other])
              .replace("{{post_content}}", target["content"])
              .replace("{{comments_thread}}", thread or "（还没有人评论）")
              .replace("{{relation_hint}}", RELATION.get((args.actor, other), "认识，但不算熟"))
              .replace("{{home_context}}", home_context(base)))
    print(f"== 互评任务：{CHAR_NAME[args.actor]} → {CHAR_NAME[other]} 的圈：{target['content'][:30]}")
    if args.dry_run:
        print(prompt); return 0
    sess, _ = resolve_session_duty(llmcore, args.ga_root, args.actor)  # 1012: duty门禁选模型
    body = ask_llm(llmcore, args.ga_root, args.actor, prompt, sess=sess)
    if body is None:
        return 0
    out = parse_json_loose(body)
    action, content = (out.get("action") or "comment"), tidy_lines((out.get("content") or "").strip())
    if action == "skip" or not content:
        print(f"[skip] 模型选择不评论（{body[:80]}）"); return 0
    api(base, "POST", f"/api/posts/{target['id']}/comments", {
        "actor_id": aid, "content": content, "parent_id": None,
        "gen_task_id": f"cross:{target['id']}"})
    print(f"[ok] 已互评：{content}")
    from homeland_ingest import homeland_ingest
    homeland_ingest(char_config, "moment_cross", "朋友圈互评",
                    f"给{CHAR_NAME[other]}的动态「{target['content'][:40]}」留言", content)
    return 0


def run_npc_comment(args, llmcore, char_config):
    """剧情NPC（seeds/story_npcs.json）评论关联角色的朋友圈。"""
    base, aid = args.api, args.actor_id
    story = json.load(open(os.path.join(ROOT, "seeds", "story_npcs.json"), encoding="utf-8"))
    pool = [n for n in story["npcs"] if n.get("tie") == args.actor]
    if not pool:
        print(f"[skip] 没有关联 {CHAR_NAME[args.actor]} 的剧情NPC"); return 0
    posts = api(base, "GET", "/api/posts?limit=15")
    posts = posts.get("posts") if isinstance(posts, dict) else posts
    mine = [p for p in posts if p["actor_id"] == aid]
    if not mine:
        print(f"[skip] {CHAR_NAME[args.actor]} 还没有朋友圈"); return 0
    target = random.choice(mine[:3])
    cands = [n for n in pool if not any(
        c.get("actor_id") == n["actor_id"] for c in target.get("comments", []))]
    if not cands:
        print(f"[skip] {CHAR_NAME[args.actor]} 的圈 {target['id']} 已被全部关联NPC评过"); return 0
    npc = random.choice(cands)
    if not args.force and random.random() > 0.75:
        print(f"[skip] {npc['name']} 本次掷骰未出勤（--force 可强制）"); return 0
    tpl = load_tpl("moment_npc_comment.md")
    thread = "\n".join(f"{'  ' if c.get('parent_id') else ''}{c.get('author_name','?')}：{c['content']}"
                       for c in target.get("comments", []))
    display = npc.get("display_name") or npc["name"]
    prompt = (tpl.replace("{{npc_name}}", display)
              .replace("{{npc_persona}}", npc["persona"])
              .replace("{{npc_style}}", npc.get("style", ""))
              .replace("{{host_name}}", CHAR_NAME[args.actor])
              .replace("{{post_content}}", target["content"])
              .replace("{{comments_thread}}", thread or "（还没有人评论）")
              .replace("{{home_context}}", home_context(base)))
    print(f"== NPC评论任务：{display} → {CHAR_NAME[args.actor]} 的圈：{target['content'][:30]}")
    if args.dry_run:
        print(prompt); return 0
    sess, _ = resolve_char_session(llmcore, args.ga_root, "npc_comment")  # 1012: NPC评论改走char_models.json的npc_comment键(Gemini, 主人定: 求活泼)
    body = ask_llm(llmcore, args.ga_root, "npc_comment", prompt, sess=sess)
    if body is None:
        print("[fail] 模型双渠道失败，NPC 评论不发")
        return 0
    content = tidy_lines((parse_json_loose(body).get("content") or "").strip())
    if not content:
        print(f"[fail] 解析为空：{body[:120]}"); return 0
    api(base, "POST", f"/api/posts/{target['id']}/comments", {
        "actor_id": npc["actor_id"], "content": content, "parent_id": None,
        "gen_task_id": f"npc:{npc['name']}:{target['id']}"})
    print(f"[ok] {display} 已评论：{content}")
    from homeland_ingest import homeland_ingest
    homeland_ingest(char_config, "moment_npc_comment", "朋友圈NPC评论",
                    f"{display}评论了我的朋友圈「{target['content'][:40]}」", content)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--actor", default="xiazhou")
    ap.add_argument("--api", default="http://127.0.0.1:7842")
    ap.add_argument("--ga-root", default=DEFAULT_GA_ROOT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="当日已发也强制发")
    ap.add_argument("--free", action="store_true", help="自由发圈模式(1020周轮值): 记忆驱动不限命题, 失败自动回落种子池")
    ap.add_argument("--interact", action="store_true", help="回评主人模式")
    ap.add_argument("--cross", action="store_true", help="互评模式")
    ap.add_argument("--npc-comment", action="store_true", help="剧情NPC评论模式")
    ap.add_argument("--roster", action="store_true",
                    help="日轮值门禁: 仅配合 --free 或 --npc-comment 生效, 当日轮值者不是 --actor 时打印[roster]并 exit 0; 单独配 --interact/--cross/裸跑无影响; --force 可穿透")
    ap.add_argument("--lore-file", help="世界知识文件路径（注入模板 {{lore}}，位于 persona 之后；不传则置空）")
    args = ap.parse_args()
    if args.actor not in CHAR_NAME:
        raise SystemExit(f"未知角色 {args.actor}，可选：{'/'.join(CHAR_NAME)}")
    # 日轮值门禁(1226): 只在 free/npc-comment 且未 --force 时生效, 在 setup_ga / 任何 HTTP 前拦截
    if args.roster and (args.free or args.npc_comment) and not args.force:
        today = datetime.date.today()
        holder = roster_holder(today.timetuple().tm_yday)
        if args.actor != holder:
            mode = "npc-comment" if args.npc_comment else "free"
            print(f"[roster] {today.isoformat()} 轮值={holder}, 非{args.actor}, 跳过{mode}")
            sys.exit(0)
    llmcore, char_config, persona = setup_ga(args.ga_root, args.actor)
    args.actor_id = actor_id_of(args.api, args.actor)
    if args.interact:
        return run_interact(args, llmcore, char_config, persona)
    if args.cross:
        return run_cross(args, llmcore, char_config, persona)
    if args.npc_comment:
        return run_npc_comment(args, llmcore, char_config)
    return run_post(args, llmcore, char_config, persona)


if __name__ == "__main__":
    sys.exit(main())
