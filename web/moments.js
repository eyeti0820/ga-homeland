/* 家园朋友圈 · 前端逻辑（vanilla，无构建链）
   API 约定见 server/app/routers/moments.py
   渲染策略同便签墙：增量更新，不打断正在输入的卡片；
   首屏 15 条 + 下滑加载更早（before_id），轮询拉最新做增量同步。
   视觉仿微信朋友圈（iOS），角色仅靠头像 + 昵称辨识（无角色代表色）。 */
"use strict";

const API = {
  actors: "/api/actors",
  posts: "/api/posts",
  post: (id) => `/api/posts/${id}`,
  comments: (id) => `/api/posts/${id}/comments`,
  like: (id) => `/api/posts/${id}/likes`,
};

const AVATARS = {
  1: "avatars/xiazhou.jpg",
  2: "avatars/shenxinghui.jpg",
  3: "avatars/qinche.jpg",
  4: "avatars/lishen.jpg",
  5: "avatars/qiyu.jpg",
  6: "avatars/user.jpg",
  7: "avatars/mephisto.jpg",
};
// NPC / 未知 id 的内联 SVG 占位头像（浅灰圆底 + 白色人形剪影）
const NPC_AVATAR = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">' +
  '<defs><clipPath id="npcClip"><circle cx="32" cy="32" r="32"/></clipPath></defs>' +
  '<circle cx="32" cy="32" r="32" fill="#E3E3E3"/>' +
  '<g clip-path="url(#npcClip)">' +
  '<circle cx="32" cy="24" r="11" fill="#FFFFFF"/>' +
  '<path d="M9 66c1.5-14 10.5-22 23-22s21.5 8 23 22z" fill="#FFFFFF"/>' +
  "</g></svg>"
);

const $ = (s, el = document) => el.querySelector(s);
const feed = $("#feed");
let masterId = null;
let actorsById = {};            // id -> {name, type}
let postsCache = new Map();     // id -> post 对象
let oldestId = null;            // 无限加载游标
let loading = false, done = false;
let sentinelObserver = null;

function pad2(n) { return String(n).padStart(2, "0"); }

function fmtTime(s) {
  if (!s) return "";
  const d = new Date(String(s).replace(" ", "T"));
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  const diff = now.getTime() - d.getTime();
  if (diff < 60 * 1000) return "刚刚";
  if (diff < 60 * 60 * 1000) return `${Math.floor(diff / 60000)}分钟前`;
  const hm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  const startNow = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startDay = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const dayDiff = Math.round((startNow - startDay) / 86400000);
  if (dayDiff <= 0) return `${Math.max(1, Math.floor(diff / 3600000))}小时前`;
  if (dayDiff === 1) return `昨天 ${hm}`;
  if (dayDiff > 1 && dayDiff <= 7) return `${dayDiff}天前`;
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function avatarFor(actorId, authorType) {
  if (authorType === "master") return AVATARS[6];
  return AVATARS[actorId] || NPC_AVATAR;
}

function parseImages(p) {
  let arr = [];
  const raw = p && p.images_json;
  if (Array.isArray(raw)) arr = raw;
  else if (typeof raw === "string" && raw.trim()) {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) arr = parsed;
    } catch (e) { arr = []; }
  }
  return arr.filter((s) =>
    typeof s === "string" && s && !s.startsWith("/") && !s.includes("..")
  ).slice(0, 9);
}

async function jget(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${r.status} ${url}`);
  return r.json();
}
async function jsend(url, method, body) {
  const r = await fetch(url, {
    method, headers: { "Content-Type": "application/json" },
    body: body == null ? null : JSON.stringify(body),
  });
  if (!r.ok && !(method === "DELETE" && r.status === 404)) {
    const t = await r.text(); throw new Error(`${r.status} ${t}`);
  }
  return r.status === 204 ? null : r.json();
}

/* ---------- 渲染 ---------- */
function renderCard(p) {
  const likes = p.likes || [];
  const comments = p.comments || [];
  const liked = likes.some((l) => l.actor_id === masterId);
  const imgs = parseImages(p);
  const isMaster = p.author_type === "master";
  const avatar = avatarFor(p.actor_id, p.author_type);
  const avatarCls = avatar === NPC_AVATAR ? "m-avatar m-avatar--npc" : "m-avatar";
  const card = document.createElement("article");
  card.className = "m-post" + (isMaster ? " m-post--master" : "");
  card.dataset.id = p.id;
  card.innerHTML = `
    ${isMaster ? `<button class="m-del-post" type="button" data-del-post="${p.id}" title="删除这条动态">删除</button>` : ""}
    <img class="${avatarCls}" src="${esc(avatar)}" alt="${esc(p.author_name || "")}" loading="lazy">
    <div class="m-body">
      <div class="m-head"><span class="m-name">${esc(p.author_name || "")}</span></div>
      <div class="m-content">${esc(p.content || "")}</div>
      ${imgs.length ? `<div class="m-imgs n${imgs.length}">${imgs.map((src) =>
        `<img class="m-img" src="${esc(src)}" alt="" loading="lazy">`).join("")}</div>` : ""}
      <div class="m-meta"><span>${esc(fmtTime(p.created_at))}</span><span>来自家园</span></div>
      <div class="m-ops">
        <div class="m-act-pill">
          <button class="m-op m-like${liked ? " on" : ""}" type="button"><span class="m-heart-ico">${liked ? "♥" : "♡"}</span>赞</button>
          <button class="m-op m-cmt-btn" type="button">评论</button>
        </div>
      </div>
      ${likes.length ? `<div class="m-likebar"><span class="m-like-heart">♥</span><span class="m-like-names">${likes.map((l) => esc(l.name || "")).filter(Boolean).join("、")}</span></div>` : ""}
      ${comments.length ? `<div class="m-commentbar"></div>` : ""}
      <form class="m-form" hidden>
        <input type="text" maxlength="140" placeholder="说点什么…" autocomplete="off">
        <button type="submit">发送</button>
      </form>
    </div>`;
  renderComments(card, p);
  wireCard(card, p);
  return card;
}

function renderComments(card, p) {
  const box = $(".m-commentbar", card);
  if (!box) return;
  const all = p.comments || [];
  const byId = new Map(all.map((c) => [c.id, c]));
  // 楼中楼归属：沿 parent_id 链上溯到顶层评论
  const rootOf = (c) => {
    let n = c, guard = 0;
    while (n && n.parent_id && byId.has(n.parent_id) && guard++ < 20)
      n = byId.get(n.parent_id);
    return n && !n.parent_id ? n : null;
  };
  const tops = all.filter((c) => !c.parent_id);
  const kids = all.filter((c) => c.parent_id);
  box.innerHTML = "";
  for (const c of tops) {
    const thread = document.createElement("div");
    thread.className = "m-cmt-thread";
    thread.appendChild(cmtNode(c, false));
    const floor = document.createElement("div");
    floor.className = "m-cmt-floor";
    for (const k of kids) {
      if (rootOf(k) !== c) continue;
      const parentC = byId.get(k.parent_id);   // 直接被回复者
      floor.appendChild(cmtNode(k, true, parentC || c));
    }
    if (floor.childElementCount) thread.appendChild(floor);
    box.appendChild(thread);
  }
}

function cmtNode(c, isFloor, parent = null) {
  const div = document.createElement("div");
  div.className = "m-cmt";
  div.dataset.id = c.id;
  div.dataset.author = c.author_name || "";
  div.title = "回复 TA";
  const nameHtml = `<span class="m-cname">${esc(c.author_name || "")}</span>`;
  const body = isFloor && parent
    ? `${nameHtml} 回复 <span class="m-cname">@${esc(parent.author_name || "")}</span>：${esc(c.content)}`
    : `${nameHtml}：${esc(c.content)}`;
  div.innerHTML = body +
    (c.author_type === "master"
      ? `<button class="c-del" type="button" data-del-cmt="${c.id}" title="删除评论">删除</button>`
      : "");
  return div;
}

/* ---------- 灯箱 ---------- */
const lightbox = $("#lightbox");
const lightboxImg = $("#lightbox-img");
function openLightbox(img) {
  lightboxImg.src = img.currentSrc || img.src;
  lightbox.hidden = false;
  document.body.style.overflow = "hidden";
}
function closeLightbox() {
  lightbox.hidden = true;
  lightboxImg.removeAttribute("src");
  document.body.style.overflow = "";
}
lightbox.addEventListener("click", closeLightbox);
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && !lightbox.hidden) closeLightbox();
});

/* ---------- 交互 ---------- */
function cardBusy(card) {   // 输入中/聚焦 → 轮询跳过重渲染
  return card.contains(document.activeElement) &&
         ["INPUT", "TEXTAREA"].includes(document.activeElement.tagName);
}

function wireCard(card, p) {
  const likeBtn = $(".m-like", card);
  likeBtn.onclick = async () => {
    const liked = likeBtn.classList.toggle("on");
    const ico = $(".m-heart-ico", likeBtn);
    if (ico) ico.textContent = liked ? "♥" : "♡";
    try {
      if (liked) await jsend(API.like(p.id), "POST", { actor_id: masterId });
      else await jsend(`${API.like(p.id)}?actor_id=${masterId}`, "DELETE", null);
    } catch (e) { alert("操作失败：" + e.message); }
    await refreshOne(p.id);
  };

  $(".m-cmt-btn", card).onclick = () => {
    const f = $(".m-form", card); f.hidden = !f.hidden;
    if (!f.hidden) {
      f.dataset.parent = "";
      const inp = $("input", f);
      inp.placeholder = "说点什么…";
      inp.focus();
    }
  };

  card.addEventListener("click", async (ev) => {
    const dc = ev.target.closest("[data-del-cmt]");
    if (dc) {
      if (!confirm("删掉这条评论？（楼中楼一起）")) return;
      try { await jsend(`/api/comments/${dc.dataset.delCmt}`, "DELETE", null); await refreshOne(p.id); }
      catch (e) { alert("没删掉：" + e.message); }
      return;
    }
    const dp = ev.target.closest("[data-del-post]");
    if (dp) {
      if (!confirm("删除这条动态？（评论和赞一起消失）")) return;
      try {
        await jsend(`/api/posts/${dp.dataset.delPost}`, "DELETE", null);
        postsCache.delete(p.id); card.remove();
        $("#feed-empty").style.display = postsCache.size ? "none" : "";
        updateMeta();
      } catch (e) { alert("没删掉：" + e.message); }
      return;
    }
    const img = ev.target.closest(".m-img");
    if (img) { openLightbox(img); return; }
    const cmt = ev.target.closest(".m-cmt");
    if (!cmt) return;
    const f = $(".m-form", card);
    f.hidden = false;
    f.dataset.parent = cmt.dataset.id;
    const inp = $("input", f);
    inp.placeholder = `回复 ${cmt.dataset.author || ""}…`;
    inp.focus();
  });

  const f = $(".m-form", card);
  f.onsubmit = async (ev) => {
    ev.preventDefault();
    const inp = $("input", f); const content = inp.value.trim();
    if (!content || masterId == null) return;
    const btn = $("button", f); btn.disabled = true;
    try {
      await jsend(API.comments(p.id), "POST", {
        actor_id: masterId, content,
        parent_id: f.dataset.parent ? +f.dataset.parent : null,
      });
      inp.value = ""; f.dataset.parent = ""; inp.placeholder = "说点什么…";
      inp.blur();
      await refreshOne(p.id);
    } catch (e) { alert("发送失败：" + e.message); }
    btn.disabled = false;
  };
}

async function refreshOne(id) {
  const p = await jget(API.post(id));
  postsCache.set(id, p);
  const card = feed.querySelector(`.m-post[data-id="${id}"]`);
  if (card && !cardBusy(card)) {
    card.replaceWith(renderCard(p));
    updateMeta();
  }
}

/* ---------- 加载 ---------- */
function updateMeta() {
  $("#feed-meta").textContent = `共 ${postsCache.size} 条 · 15s 自动刷新`;
}

function mergePosts(list) {
  let changed = false;
  for (const p of list) {
    if (!postsCache.has(p.id)) changed = true;
    postsCache.set(p.id, p);
  }
  return changed;
}

async function loadFirst() {
  const d = await jget(`${API.posts}?limit=15`);
  mergePosts(d.posts || []);
  paintAll();
  $("#feed-empty").style.display = postsCache.size ? "none" : "";
  updateMeta();
  if (d.posts && d.posts.length) {
    oldestId = Math.min(...postsCache.keys());
    $("#sentinel").hidden = !d.has_more;
    watchSentinel();
  } else {
    $("#sentinel").hidden = true;
  }
}

function paintAll() {
  const ids = [...postsCache.keys()].sort((a, b) => b - a);
  const emptyEl = $("#feed-empty");
  for (const id of ids) {
    if (!feed.querySelector(`.m-post[data-id="${id}"]`)) {
      feed.insertBefore(renderCard(postsCache.get(id)), emptyEl);
    }
  }
}

async function loadMore() {
  if (loading || done || oldestId == null) return;
  loading = true;
  try {
    const d = await jget(`${API.posts}?limit=15&before_id=${oldestId}`);
    const list = d.posts || [];
    if (!list.length) { done = true; $("#sentinel").hidden = true; }
    else {
      mergePosts(list); paintAll();
      oldestId = Math.min(...postsCache.keys());
      $("#sentinel").hidden = !d.has_more;
    }
    updateMeta();
  } catch (e) {
    /* 静默，下次滚动/轮询再试 */
  } finally {
    loading = false;
  }
}

function watchSentinel() {
  if (!("IntersectionObserver" in window)) return;
  if (sentinelObserver) sentinelObserver.disconnect();
  sentinelObserver = new IntersectionObserver((es) => {
    if (es.some((e) => e.isIntersecting)) loadMore();
  }, { rootMargin: "200px" });
  sentinelObserver.observe($("#sentinel"));
}

/* ---------- 轮询（增量：只拉比现有最新的，不打断输入） ---------- */
setInterval(async () => {
  try {
    const maxId = Math.max(0, ...postsCache.keys());
    const d = await jget(`${API.posts}?limit=15&after_id=${maxId}`);
    for (const p of d.posts || []) {
      postsCache.set(p.id, p);
      const card = feed.querySelector(`.m-post[data-id="${p.id}"]`);
      if (card) { if (!cardBusy(card)) card.replaceWith(renderCard(p)); }
      else feed.insertBefore(renderCard(p), $("#feed-empty"));
    }
    $("#feed-empty").style.display = postsCache.size ? "none" : "";
    updateMeta();
  } catch (e) { /* 静默，下轮再试 */ }
}, 15000);

(async function init() {
  try {
    const actors = await jget(API.actors);
    for (const a of actors) {
      actorsById[a.id] = a;
      if (a.type === "master") masterId = a.id;
    }
    await loadFirst();
  } catch (e) {
    $("#feed-meta").textContent = "加载失败：" + e.message;
  }
})();
