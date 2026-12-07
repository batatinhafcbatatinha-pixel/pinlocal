"use strict";
const $ = (s, el = document) => el.querySelector(s);
const app = $("#app");
const isLocal = () => ["127.0.0.1", "localhost"].includes(location.hostname);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-PinLocal": "1" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || `Erro ${r.status}`);
  return j;
}

let toastTimer;
function toast(msg, undo) {
  const t = $("#toast");
  t.innerHTML = `<span>${esc(msg)}</span>`;
  if (undo) {
    const b = document.createElement("button");
    b.textContent = "Desfazer";
    b.onclick = () => { t.classList.add("hidden"); undo(); };
    t.append(b);
  }
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 4000);
}

// ------------------------------------------------------------ estado
const pins = new Map();          // sig -> pin (com status e saved_in)
let collections = [];
async function loadCollections() { collections = await api("/api/collections"); return collections; }

// ------------------------------------------------------------ grade masonry
class Grid {
  constructor(el, opts = {}) {
    this.el = el; this.items = []; this.opts = opts;
    this.layout();
    this._onResize = () => { if (this.colCount() !== this.cols.length) this.layout(); };
    window.addEventListener("resize", this._onResize);
  }
  destroy() { window.removeEventListener("resize", this._onResize); }
  colCount() { return Math.max(2, Math.floor((this.el.clientWidth || window.innerWidth) / 250)); }
  layout() {
    this.el.innerHTML = "";
    this.cols = Array.from({ length: this.colCount() }, () => {
      const c = document.createElement("div"); c.className = "col"; this.el.append(c); return { el: c, h: 0 };
    });
    const old = this.items; this.items = [];
    old.forEach(p => this.add(p));
  }
  add(p) {
    if (this.items.some(x => x.sig === p.sig)) return;
    this.items.push(p);
    const col = this.cols.reduce((a, b) => (b.h < a.h ? b : a));
    col.h += (p.h / p.w) + 0.25;
    col.el.append(card(p, this.opts));
  }
}

function card(p, opts) {
  pins.set(p.sig, p);
  const el = document.createElement("div");
  el.className = "card"; el.dataset.sig = p.sig;
  const src = opts.local ? `/img/${p.sig}` : p.thumb;
  el.innerHTML = `
    <div class="imgwrap" style="background:${esc(p.color)};aspect-ratio:${p.w}/${p.h}">
      <img loading="lazy" referrerpolicy="no-referrer" src="${esc(src)}" alt="${esc(p.alt || p.title)}">
      <div class="badges"></div>
      <div class="overlay">
        <div class="row">${opts.local
          ? `<button class="primary" data-act="save" title="Salvar em outra coleção">Salvar em…</button><button data-act="remove">Remover</button>`
          : `<button class="primary" data-act="save">Salvar</button>`}</div>
        <div class="row bottom">
          <button data-act="like" title="Mostrar mais disso">👍<span class="lbl"> Mais</span></button>
          <button data-act="dislike" title="Mostrar menos disso">👎<span class="lbl"> Menos</span></button>
          ${opts.local ? "" : `<button data-act="ai" title="É conteúdo de IA: esconde e aprende a esconder parecidos">🤖<span class="lbl"> É IA</span></button>`}
        </div>
      </div>
    </div>
    ${p.title ? `<div class="title">${esc(p.title)}</div>` : ""}`;
  el.addEventListener("click", e => onCardClick(e, el, p, opts));
  if (isVideo(p)) hoverPlay(el, p, opts);
  paint(el, p);
  return el;
}

// ------------------------------------------------------------ vídeos
const isVideo = p => !!(p.video || p.is_video || p.local_video);
async function videoSrc(p, opts = {}) {
  if (opts.local && p.local_video) return `/media/${p.sig}`;
  if (p.video) return p.video;
  if (!p.is_video) return null;
  try { p.video = (await api(`/api/video?sig=${encodeURIComponent(p.sig)}`)).url; } catch { p.video = null; }
  return p.video;
}
function hoverPlay(el, p, opts) {
  const wrap = $(".imgwrap", el);
  let v = null, on = false;
  wrap.addEventListener("mouseenter", async () => {
    on = true;
    if (!(p.video || (opts.local && p.local_video))) return;   // na grade só toca se a URL já veio; o resto no clique
    const src = await videoSrc(p, opts);
    if (!on || !src || v) return;
    v = document.createElement("video");
    Object.assign(v, { src, muted: true, loop: true, playsInline: true, autoplay: true });
    v.className = "preview";
    v.addEventListener("loadedmetadata", () => noteDuration(p, v.duration), { once: true });
    wrap.insertBefore(v, $(".badges", wrap));
  });
  wrap.addEventListener("mouseleave", () => { on = false; if (v) { v.remove(); v = null; } });
}

// "1:05" / "12:30" / "1:02:03"
function fmtDuration(s) {
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}
// Pin antigo sem duração: usa a do próprio vídeo quando ele carrega.
function noteDuration(p, d) {
  if (!p.duration && isFinite(d) && d > 0) { p.duration = Math.round(d); repaint(p); }
}

function paint(el, p) {
  if (!el) return;
  const like = $('[data-act="like"]', el), dis = $('[data-act="dislike"]', el);
  like && like.classList.toggle("on", p.status === "liked");
  dis && dis.classList.toggle("on", p.status === "disliked");
  const badges = $(".badges", el);
  if (badges) {
    const n = (p.saved_in || []).length;
    badges.innerHTML = (isVideo(p) ? `<span class="badge video">▶ ${p.duration ? fmtDuration(p.duration) : "Vídeo"}</span>` : "")
      + (n ? `<span class="badge saved">Salvo${n > 1 ? ` (${n})` : ""}</span>` : "");
  }
}
const repaint = p => document.querySelectorAll(`.card[data-sig="${p.sig}"]`).forEach(el => paint(el, p));

async function onCardClick(e, el, p, opts) {
  const btn = e.target.closest("button");
  if (!btn) return openPin(p, opts);
  e.stopPropagation();
  const act = btn.dataset.act;
  if (act === "save") return savePopover(btn, p, opts.collectionId);
  if (act === "like") return setStatus(p, "like");
  if (act === "dislike") {
    await setStatus(p, "dislike");
    if (p.status === "disliked" && !opts.local) dismiss(el, p);
  }
  if (act === "ai" && await setAI(p, true))
    dismiss(el, p, "Marcado como IA. Vou esconder imagens quase iguais a essa.", () => setAI(p, false));
  if (act === "remove") {
    await api("/api/unsave", { sig: p.sig, collection_id: opts.collectionId });
    el.classList.add("gone"); setTimeout(() => el.remove(), 250);
    toast("Removido da coleção", async () => { await api("/api/save", { sig: p.sig, collection_id: opts.collectionId }); route(); });
  }
}

async function setStatus(p, action) {
  try {
    const r = await api("/api/action", { sig: p.sig, action });
    p.status = r.status; repaint(p);
  } catch (err) { toast(err.message); }
}

async function setAI(p, on) {
  try { await api("/api/ai", { sig: p.sig, on }); p.ai = on; return true; }
  catch (err) { toast(err.message); return false; }
}

function dismiss(el, p, msg = "Beleza, vou mostrar menos coisas assim.", undo = () => setStatus(p, "clear")) {
  const wrap = $(".imgwrap", el); const h = wrap.offsetHeight;
  const box = document.createElement("div");
  box.className = "dismissed"; box.style.minHeight = Math.min(h, 160) + "px";
  box.innerHTML = `${esc(msg)}<br><button>Desfazer</button>`;
  $("button", box).onclick = async ev => {
    ev.stopPropagation(); await undo(); box.replaceWith(wrap);
  };
  wrap.replaceWith(box);
}

// ------------------------------------------------------------ salvar
function closePopover() { $("#popover").classList.add("hidden"); $("#backdrop").classList.add("hidden"); }
document.addEventListener("click", e => { if (!e.target.closest("#popover") && !e.target.closest('[data-act="save"]')) closePopover(); });

async function savePopover(anchor, p, excludeId) {
  const pop = $("#popover");
  await loadCollections();
  const ordered = collections.filter(c => c.id !== excludeId);   // já vem: onde salvou por último primeiro
  pop.innerHTML = `<h4>Salvar em</h4>
    <div class="list">${ordered.map(c => `
      <div class="item" data-id="${c.id}"><span>${esc(c.name)}</span>
        <span class="tag">${(p.saved_in || []).includes(c.id) ? "Salvo ✓" : ""}</span></div>`).join("")
      || `<div class="status" style="padding:10px">${excludeId ? "Nenhuma outra coleção" : "Nenhuma coleção ainda"}</div>`}</div>
    <form><input type="text" placeholder="Nova coleção" required><button class="primary">Criar</button></form>`;
  const r = anchor.getBoundingClientRect();
  pop.style.top = (r.bottom + window.scrollY + 6) + "px";
  pop.style.left = Math.max(8, Math.min(r.right + window.scrollX - 280, window.innerWidth - 290)) + "px";
  pop.classList.remove("hidden");
  $("#backdrop").classList.remove("hidden");
  pop.querySelectorAll(".item").forEach(it => it.onclick = () => doSave(p, { collection_id: Number(it.dataset.id) }));
  const form = $("form", pop);
  form.onsubmit = e => { e.preventDefault(); doSave(p, { new_name: $("input", form).value }); };
  if (!collections.length) $("input", form).focus();
}

async function doSave(p, target) {
  closePopover();
  const cid = target.collection_id;
  if (cid && (p.saved_in || []).includes(cid)) {
    await api("/api/unsave", { sig: p.sig, collection_id: cid });
    p.saved_in = p.saved_in.filter(x => x !== cid); repaint(p);
    return toast("Removido da coleção");
  }
  toast("Salvando…");
  try {
    const r = await api("/api/save", { sig: p.sig, ...target });
    localStorage.lastCollection = r.collection_id;
    p.saved_in = [...(p.saved_in || []), Number(r.collection_id)]; repaint(p);
    await loadCollections();
    const name = (collections.find(c => c.id === Number(r.collection_id)) || {}).name || "coleção";
    toast(`Salvo em “${name}”`);
  } catch (err) { toast("Não deu pra salvar: " + err.message); }
}

// ------------------------------------------------------------ modal do pin
function closeModal() { $("#modal").classList.add("hidden"); $("#modal").innerHTML = ""; }
$("#modal").addEventListener("click", e => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") { closeModal(); closePopover(); } });

function openPin(p, opts = {}) {
  const m = $("#modal");
  const src = opts.local ? `/img/${p.sig}` : p.image;
  const similar = (p.annotations || []).slice(0, 2).join(" ") || p.title;
  m.innerHTML = `<div class="sheet">
    <div class="pic"><img referrerpolicy="no-referrer" src="${esc(opts.local ? src : (isVideo(p) ? p.thumb : src))}" alt="${esc(p.alt)}"></div>
    <div class="info">
      <button class="ghost close" data-x>✕</button>
      <div class="acts">
        <button class="primary" data-act="save">${opts.local ? "Salvar em…" : "Salvar"}</button>
        <button data-a="like">👍 Mais</button><button data-a="dislike">👎 Menos</button>
        <button data-a="similar">Buscar parecidos</button>
        <button data-a="ai" title="É conteúdo de IA: esconde parecidos">🤖 É IA</button>
        <button data-a="why">Por que estou vendo isso?</button>
      </div>
      <div class="why hidden"></div>
      ${p.title ? `<h2>${esc(p.title)}</h2>` : ""}
      ${p.description ? `<p>${esc(p.description)}</p>` : ""}
      ${p.alt ? `<div class="muted">${esc(p.alt)}</div>` : ""}
      ${p.link ? `<a class="muted" href="${esc(p.link)}" target="_blank" rel="noreferrer noopener">Fonte: ${esc(p.link)}</a>` : ""}
      <a class="muted" data-orig href="${esc(src)}" target="_blank" rel="noreferrer noopener">Abrir imagem em tamanho original</a>
      ${(p.annotations || []).length ? `<div class="muted">Tags (clique pra buscar):</div>
        <div class="tags">${p.annotations.map(a => `<span data-tag="${esc(a)}">${esc(a)}</span>`).join("")}</div>` : ""}
    </div></div>`;
  m.classList.remove("hidden");
  if (isVideo(p)) {
    videoSrc(p, opts).then(vsrc => {
      const pic = $(".pic", m);
      if (!vsrc || !pic || !m.contains(pic)) return;
      const v = document.createElement("video");
      Object.assign(v, { src: vsrc, controls: true, autoplay: true, loop: true, playsInline: true, poster: opts.local ? src : p.thumb });
      v.addEventListener("loadedmetadata", () => noteDuration(p, v.duration), { once: true });
      pic.replaceChildren(v);
      const a = $("[data-orig]", m);
      if (a) { a.href = vsrc; a.textContent = "Abrir vídeo"; }
    });
  }
  const sync = () => {
    $('[data-a="like"]', m).classList.toggle("primary", p.status === "liked");
    $('[data-a="dislike"]', m).classList.toggle("primary", p.status === "disliked");
    const ai = $('[data-a="ai"]', m);
    ai.classList.toggle("primary", !!p.ai); ai.textContent = p.ai ? "🤖 Marcado como IA" : "🤖 É IA";
  };
  sync();
  m.onclick = async e => {
    if (e.target.id === "modal" || e.target.closest("[data-x]")) return closeModal();
    const tag = e.target.closest("[data-tag]");
    if (tag) { closeModal(); return go("/?q=" + encodeURIComponent(tag.dataset.tag)); }
    const b = e.target.closest("button"); if (!b) return;
    if (b.dataset.act === "save") return savePopover(b, p, opts.collectionId);
    if (b.dataset.a === "similar") { closeModal(); return go("/?q=" + encodeURIComponent(similar)); }
    if (b.dataset.a === "why") return showWhy($(".why", m), p);
    if (b.dataset.a === "ai") {
      if (await setAI(p, !p.ai)) {
        sync();
        if (p.ai) { toast("Marcado como IA", async () => { await setAI(p, false); sync(); });
          document.querySelectorAll(`.card[data-sig="${p.sig}"]`).forEach(el => !opts.local && dismiss(el, p,
            "Marcado como IA. Vou esconder imagens quase iguais a essa.", () => setAI(p, false))); }
      }
      return;
    }
    if (b.dataset.mute) return muteTerm(b.dataset.mute, b.closest(".wterm"));
    if (b.dataset.a) { await setStatus(p, b.dataset.a); sync(); }
  };
}

async function muteTerm(term, el) {
  try {
    await api("/api/terms/mute", { term });
    if (el) el.remove();
    toast(`Tag “${term}” apagada do seu gosto`, async () => { await api("/api/terms/unmute", { term }); });
  } catch (err) { toast(err.message); }
}

function aiLine(ai) {
  if (!ai) return "";
  if (ai.flag) return `<div class="neg-note">Filtro de IA: <b>${esc(ai.flag)}</b> (seria escondido)</div>`;
  if (ai.marks < ai.need) return `<div class="muted">Filtro de IA visual: ainda aprendendo (${ai.marks}/${ai.need} pins marcados “É IA”)</div>`;
  if (ai.ai_sim == null) return `<div class="muted">Filtro de IA: sem vetor visual pra esse pin ainda</div>`;
  const close = ai.ai_sim >= ai.threshold - 0.05;
  return `<div class="${close ? "neg-note" : "muted"}">Filtro de IA: semelhança com o que você marcou ${Math.round(ai.ai_sim * 100)}%
    (esconde a partir de ${Math.round(ai.threshold * 100)}% e se for mais parecido com IA do que com seus favoritos, ${Math.round(ai.real_sim * 100)}%)
    ${close ? "— passou raspando" : ""}</div>`;
}

async function showWhy(box, p) {
  if (!box.classList.contains("hidden")) return box.classList.add("hidden");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="muted">Analisando…</div>`;
  let w;
  try { w = await api(`/api/why?sig=${encodeURIComponent(p.sig)}`); }
  catch (err) { box.innerHTML = `<div class="muted">Não deu: ${esc(err.message)}</div>`; return; }
  const terms = (arr, cls) => arr.map(t => `<span class="wterm ${cls}">${esc(t.term)} <b>${t.w > 0 ? "+" : ""}${t.w}</b>
      <button data-mute="${esc(t.term)}" title="Apagar essa tag do seu gosto">×</button></span>`).join("");
  const sim = w.similar;
  box.innerHTML = `
    ${sim ? `<div class="wsim"><img referrerpolicy="no-referrer" src="${esc(sim.src)}" alt="">
      <div><b>Imagem ${esc(sim.label)}</b> com uma que você ${sim.saved ? "salvou" : "curtiu"}
      <span class="muted">(${Math.round(sim.sim * 100)}%)</span>${sim.title ? `<br><span class="muted">${esc(sim.title)}</span>` : ""}</div></div>`
      : `<div class="muted">Ainda sem comparação visual pra esse pin.</div>`}
    ${w.topic ? `<div>Tema do seu feed: <b>${esc(w.topic)}</b></div>` : `<div>Fora dos seus temas (exploração)</div>`}
    ${w.query ? `<div class="muted">Veio da busca “${esc(w.query)}”</div>` : ""}
    ${aiLine(w.ai)}
    ${w.avoided.length ? `<div class="neg-note">Tem tema que você marcou pra mostrar menos: <b>${w.avoided.map(esc).join(", ")}</b></div>` : ""}
    ${w.up.length ? `<div class="muted">Tags que puxaram pra cima (× apaga do seu gosto):</div><div class="wterms">${terms(w.up, "up")}</div>` : ""}
    ${w.down.length ? `<div class="muted">Tags que puxaram pra baixo:</div><div class="wterms">${terms(w.down, "down")}</div>` : ""}`;
}

// ------------------------------------------------------------ páginas
let current = null;           // { grid, observer }
function teardown() {
  if (current) { current.grid?.destroy(); current.observer?.disconnect(); }
  current = null; closeModal(); closePopover();
}

function infinite(grid, loader) {
  const status = document.createElement("div");
  status.className = "status"; app.append(status);
  let loading = false, done = false;
  const more = async () => {
    if (loading || done) return;
    loading = true; status.textContent = "Carregando…";
    try {
      const items = await loader();
      items.forEach(p => grid.add(p));
      if (!items.length) { done = true; status.textContent = grid.items.length ? "Isso é tudo por aqui." : "Nada encontrado."; }
      else status.textContent = "";
    } catch (err) {
      status.innerHTML = `Erro ao buscar: ${esc(err.message)} <button>Tentar de novo</button>`;
      $("button", status).onclick = () => { loading = false; more(); };
      return;
    }
    loading = false;
    if (status.getBoundingClientRect().top < window.innerHeight + 600) more();
  };
  const obs = new IntersectionObserver(es => es[0].isIntersecting && more(), { rootMargin: "800px" });
  obs.observe(status);
  return obs;
}

// Uma linha de temas (chips) com o campo de adicionar no início; Enter adiciona sem recarregar.
function topicRow({ label, list, api: base, placeholder, neg, added }) {
  const bar = document.createElement("div");
  bar.className = "bar" + (neg ? " neg" : "");
  const chip = t => `<span class="chip${neg ? " neg" : ""}">${neg ? `<span>${esc(t)}</span>`
      : `<a href="/?q=${encodeURIComponent(t)}" data-nav>${esc(t)}</a>`}
      <button data-rm="${esc(t)}" title="Remover">×</button></span>`;
  bar.innerHTML = `<span class="label">${esc(label)}</span>
    <form class="chip add"><input type="text" placeholder="${esc(placeholder)}" enterkeyhint="done"></form>
    ${list.map(chip).join("")}`;
  bar.onclick = async e => {
    const rm = e.target.closest("[data-rm]");
    if (rm) { await api(base + "/remove", { topic: rm.dataset.rm }); rm.parentElement.remove(); }
  };
  $("form", bar).onsubmit = async e => {
    e.preventDefault();
    const input = $("input", bar);
    const v = input.value.trim().toLowerCase().slice(0, 80); if (!v) return;
    try { await api(base + "/add", { topic: v }); } catch (err) { return toast(err.message); }
    input.value = "";
    if (![...bar.querySelectorAll("[data-rm]")].some(b => b.dataset.rm === v)) {
      list.push(v);
      $("form", bar).insertAdjacentHTML("afterend", chip(v));
    }
    toast(added(v));
  };
  return bar;
}

async function interestsBar() {
  const [list, avoid] = await Promise.all([api("/api/interests"), api("/api/avoid")]);
  const bar = document.createElement("div");
  bar.append(
    topicRow({ label: "Seus temas:", list, api: "/api/interests", placeholder: "+ adicionar tema",
      added: v => `Tema “${v}” adicionado` }),
    topicRow({ label: "Mostrar menos:", list: avoid, api: "/api/avoid", placeholder: "+ tema indesejado", neg: true,
      added: v => `Vou mostrar menos “${v}”` }));
  return { bar, list };
}

const STARTERS = ["minimalist poster design", "brand identity", "ui design", "interior design", "illustration",
  "typography", "packaging design", "color palette", "photography lighting", "editorial layout"];

async function feedPage() {
  const params = new URLSearchParams(location.search);
  const q = params.get("q"), col = Number(params.get("col")) || 0;
  $("#searchInput").value = q || "";
  app.innerHTML = "";
  if (col) {
    const c = (await loadCollections()).find(x => x.id === col);
    const head = document.createElement("div");
    head.className = "searchhead";
    head.innerHTML = `<h2>Mais como “${esc(c ? c.name : "coleção")}”</h2>
      <a href="/colecao?id=${col}" data-nav><button>← Voltar pra coleção</button></a>`;
    app.append(head);
  } else if (q) {
    const list = await api("/api/interests");
    const head = document.createElement("div");
    head.className = "searchhead";
    const isInterest = list.includes(q.toLowerCase());
    head.innerHTML = `<h2>${esc(q)}</h2>
      ${isInterest ? `<span class="muted">Já é um dos seus temas</span>` : `<button data-add>+ Usar como tema no feed</button>`}`;
    const add = $("[data-add]", head);
    if (add) add.onclick = async () => { await api("/api/interests/add", { topic: q }); add.replaceWith("Adicionado aos seus temas ✓"); };
    app.append(head);
  } else {
    const { bar, list } = await interestsBar();
    const profile = await api("/api/profile");
    if (!list.length && !profile.top.length) {
      app.innerHTML = `<div class="empty">
        <h2>O que você quer ver?</h2>
        <p>Adicione alguns temas pra começar. Depois, cada 👍, 👎 e cada pin salvo ajusta o feed pro seu gosto.
        Tudo fica no seu computador: nada é salvo na sua conta do Pinterest.</p>
        <form><input type="text" placeholder="ex.: identidade visual, cozinha escandinava…"><button class="primary">Adicionar</button></form>
        <div class="suggest">${STARTERS.map(s => `<button data-s="${esc(s)}">${esc(s)}</button>`).join("")}</div></div>`;
      $("form", app).onsubmit = async e => {
        e.preventDefault(); const v = $("input", app).value.trim();
        if (v) { await api("/api/interests/add", { topic: v }); route(); }
      };
      app.querySelectorAll("[data-s]").forEach(b => b.onclick = async () => {
        await api("/api/interests/add", { topic: b.dataset.s }); b.disabled = true; b.textContent = "✓ " + b.dataset.s;
        const go2 = $("#startBtn") || Object.assign(document.createElement("button"), { id: "startBtn", className: "primary", textContent: "Ver meu feed →", onclick: route });
        $(".empty", app).append(go2);
      });
      return;
    }
    app.append(bar);
  }
  const gridEl = document.createElement("div");
  gridEl.className = "grid"; app.append(gridEl);
  const grid = new Grid(gridEl);
  let page = 0;   // página 0 da busca = resultados combinados com seu gosto primeiro
  const url = () => col ? `/api/feed?col=${col}&page=${page++}`
    : q ? `/api/feed?q=${encodeURIComponent(q)}&page=${page++}` : "/api/feed?n=30";
  current = { grid, observer: infinite(grid, () => api(url())) };
}

async function collectionsPage() {
  await loadCollections();
  app.innerHTML = `<div class="pagehead"><h1>Suas coleções</h1><button class="primary" data-new>+ Nova coleção</button></div>
    ${collections.length ? "" : `<div class="empty"><p>Nenhuma coleção ainda. Salve pins do feed ou crie uma aqui.</p></div>`}
    <div class="colls">${collections.map(c => `
      <a class="coll" href="/colecao?id=${c.id}" data-nav>
        <div class="cover">${[0, 1, 2].map(i => `<div style="${c.covers[i] ? `background-image:url('/img/${c.covers[i]}')` : ""}"></div>`).join("")}</div>
        <h3>${esc(c.name)}</h3><small>${c.count} ${c.count === 1 ? "pin" : "pins"}</small></a>`).join("")}</div>`;
  $("[data-new]", app).onclick = async () => {
    const name = prompt("Nome da coleção:"); if (!name) return;
    try { await api("/api/collections/create", { name }); route(); } catch (err) { toast(err.message); }
  };
}

async function collectionPage() {
  const id = Number(new URLSearchParams(location.search).get("id"));
  const data = await api(`/api/collection?id=${id}`);
  app.innerHTML = `<div class="collhead"><h1>${esc(data.name)}</h1>
    <div class="muted">${data.pins.length} ${data.pins.length === 1 ? "pin" : "pins"}${isLocal() ? " · imagens salvas em data/colecoes/" : ""}</div>
    <div class="actions">
      <button class="primary" data-a="more" title="Feed com coisas parecidas com essa coleção">Mais disso</button>
      ${isLocal() ? `<button data-a="open">Abrir pasta</button>` : ""}<button data-a="rename">Renomear</button>
      <button class="danger" data-a="delete">Excluir</button>
      <a href="/colecoes" data-nav><button>← Coleções</button></a></div></div>`;
  $(".actions", app).onclick = async e => {
    const a = e.target.closest("[data-a]")?.dataset.a;
    try {
      if (a === "more") return go(`/?col=${id}`);
      if (a === "open") await api("/api/collections/open", { id });
      if (a === "rename") {
        const name = prompt("Novo nome:", data.name);
        if (name) { await api("/api/collections/rename", { id, name }); route(); }
      }
      if (a === "delete" && confirm(`Excluir “${data.name}” e as imagens dela?`)) {
        await api("/api/collections/delete", { id }); go("/colecoes");
      }
    } catch (err) { toast(err.message); }
  };
  const gridEl = document.createElement("div");
  gridEl.className = "grid"; app.append(gridEl);
  const grid = new Grid(gridEl, { local: true, collectionId: id });
  data.pins.forEach(p => grid.add(p));
  current = { grid };
}

function visualBox(v) {
  if (!v || !v.enabled) return `<p class="muted"><b>Aprendizado pela imagem: desligado.</b> ${esc(v?.error || "")}<br>
    Rode <code>setup.py</code> (o iniciar.bat faz isso) pra ligar.</p>`;
  const ready = v.pos >= 2;
  return `<p><b>Aprendizado pela imagem: ${ready ? "ativo" : "aguardando"}</b><br>
    <span class="muted">${v.pos} imagens que você curtiu/salvou e ${v.neg} rejeitadas já foram analisadas
    (${v.embedded} no total). ${ready ? "O feed prioriza imagens que se parecem visualmente com as suas favoritas (80%) e usa as tags como apoio (20%). Uma tag só vira tema ou busca se aparecer em 3+ pins que você curtiu/salvou."
      : "Curta ou salve pelo menos 2 imagens pra o visual começar a contar."}</span></p>`;
}

async function profileModal() {
  const p = await api("/api/profile");
  const m = $("#modal");
  const rows = arr => arr.map(t => `<div class="term"><span>${esc(t.term)}</span>
      <span><b>${t.w > 0 ? "+" : ""}${t.w}</b><button class="ghost" data-mute="${esc(t.term)}" title="Apagar essa tag do seu gosto">×</button></span></div>`).join("")
    || `<div class="muted">Nada ainda</div>`;
  const groups = (p.groups || []).map(g => `<div class="term"><span>${g.phrases.map(esc).join(" · ")}</span>
      <span class="muted">${g.size} fotos</span></div>`).join("");
  m.innerHTML = `<div class="profile"><button class="ghost" data-x style="float:right;margin:-6px -6px 0 0">✕</button><h2>O que o algoritmo aprendeu</h2>
    <p class="muted">Além do visual, conta as tags das imagens que você curtiu (+1), salvou (+2) ou marcou como "mostrar menos" (−1,5).
    O que você fez há ${p.half_life} dias vale metade (o gosto muda); nunca menos que 20%.
    Tag sem sentido? Clique no × pra apagar ela do seu gosto.</p>
    ${visualBox(p.visual)}
    <p><b>Filtro de IA</b><br><span class="muted">O Pinterest só filtra IA pra quem está logado, então o PinLocal filtra sozinho:
      esconde pins com “midjourney”, “ai-generated”, “gerada com IA” e parecidos no texto, e aprende pelo visual com o
      que você marca 🤖 “É IA” (${p.ai.marked} marcados${p.ai.marked < p.ai.need ? `, o visual começa com ${p.ai.need}` : ""}).
      ${p.ai.hidden} pins escondidos até agora.</span></p>
    ${groups ? `<h3>Grupos de imagens parecidas</h3><p class="muted">Suas fotos curtidas/salvas agrupadas pelo visual.
      Cada grupo vira buscas pelas tags que as fotos dele têm em comum.</p>${groups}` : ""}
    <h3>Tags que você curte</h3>${rows(p.top.filter(t => t.w > 0))}
    <h3>Mostrar menos</h3>${rows(p.low)}
    ${p.muted.length ? `<h3>Tags apagadas</h3><div class="wterms">${p.muted.map(t =>
      `<span class="wterm">${esc(t)} <button data-unmute="${esc(t)}" title="Voltar a contar">↺</button></span>`).join("")}</div>` : ""}
    <p><button data-x>Fechar</button></p></div>`;
  m.classList.remove("hidden");
  m.onclick = async e => {
    if (e.target.id === "modal" || e.target.closest("[data-x]")) return closeModal();
    const mu = e.target.closest("[data-mute]");
    if (mu) { await api("/api/terms/mute", { term: mu.dataset.mute }); return profileModal(); }
    const un = e.target.closest("[data-unmute]");
    if (un) { await api("/api/terms/unmute", { term: un.dataset.unmute }); return profileModal(); }
  };
}

// ------------------------------------------------------------ roteamento
function go(url) { history.pushState(null, "", url); route(); }
async function route() {
  teardown();
  window.scrollTo(0, 0);
  const path = location.pathname;
  document.querySelectorAll("[data-tab]").forEach(a =>
    a.classList.toggle("active", (a.dataset.tab === "feed" && path === "/") || (a.dataset.tab === "colecoes" && path.startsWith("/colec"))));
  try {
    if (path === "/colecoes") await collectionsPage();
    else if (path === "/colecao") await collectionPage();
    else await feedPage();
  } catch (err) { app.innerHTML = `<div class="status">Erro: ${esc(err.message)}</div>`; }
}
document.addEventListener("click", e => {
  const a = e.target.closest("a[data-nav]");
  if (a && !e.ctrlKey && !e.metaKey) { e.preventDefault(); go(a.getAttribute("href")); }
});
window.addEventListener("popstate", route);
$("#searchForm").onsubmit = e => {
  e.preventDefault(); const q = $("#searchInput").value.trim();
  go(q ? "/?q=" + encodeURIComponent(q) : "/");
};
$("#profileBtn").onclick = profileModal;
$("#profileTab").onclick = profileModal;
$("#phoneBtn").onclick = async () => {
  const r = await api("/api/lan");
  const m = $("#modal");
  m.innerHTML = `<div class="profile" style="text-align:center"><h2>Abrir no celular</h2>
    ${r.url ? `<p class="muted">Com o celular no mesmo Wi-Fi, aponte a câmera pro código ou digite o endereço:</p>
      <div class="qr">${r.qr || ""}</div><p><b style="font-size:20px">${esc(r.url)}</b></p>
      <p class="muted">Dica: no navegador do celular, use "Adicionar à tela inicial" pra virar um ícone de app.</p>`
    : `<p class="muted">O acesso pela rede está desligado. Abra o PinLocal pelo <b>iniciar.bat</b> pra liberar.</p>`}
    <p><button data-x>Fechar</button></p></div>`;
  m.classList.remove("hidden");
  m.onclick = e => { if (e.target.id === "modal" || e.target.closest("[data-x]")) closeModal(); };
};
if (window.matchMedia("(hover: none)").matches || location.hostname !== "127.0.0.1") $("#phoneBtn").classList.add("hidden");
route();
