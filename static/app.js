"use strict";
const $ = (s, el = document) => el.querySelector(s);
const app = $("#app");
const isLocal = () => ["127.0.0.1", "localhost"].includes(location.hostname);
// Ícones de traço, no lugar de emoji: mesma espessura em todos.
const ICON = {
  up: '<path d="M7 10v11M7 10l4-8a3 3 0 0 1 3 3v4h5.5a2 2 0 0 1 2 2.3l-1.4 8A2 2 0 0 1 18 21H7m0-11H4v11h3"/>',
  down: '<path d="M17 14V3m0 11-4 8a3 3 0 0 1-3-3v-4H4.5a2 2 0 0 1-2-2.3l1.4-8A2 2 0 0 1 6 3h11m0 11h3V3h-3"/>',
  ai: '<path d="M3 3l18 18M10.6 5.1A9.8 9.8 0 0 1 12 5c5 0 9 4.5 10 7a13 13 0 0 1-3 4.3M6.6 6.6C4.4 8 2.8 10.2 2 12c1 2.5 5 7 10 7a9.6 9.6 0 0 0 5.4-1.6M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
};
const icon = (name, cls = "ic") => `<svg class="${cls}" viewBox="0 0 24 24" aria-hidden="true">${ICON[name]}</svg>`;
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

// ------------------------------------------------------------ o que você vê
// O feed aprende também com o que aparece na tela e você passa reto, e com o tempo que você fica
// olhando um pin aberto. Nada sai do seu computador: vai só pro servidor local.
function beacon(path, body) {
  fetch(path, { method: "POST", keepalive: true, body: JSON.stringify(body),
    headers: { "Content-Type": "application/json", "X-PinLocal": "1" } }).catch(() => {});
}
const seenQueue = new Set(), seenSent = new Set();
function flushSeen() {
  if (!seenQueue.size) return;
  beacon("/api/seen", { sigs: [...seenQueue] }); seenQueue.clear();
}
setInterval(flushSeen, 5000);
document.addEventListener("visibilitychange", () => { if (document.hidden) { flushSeen(); flushView(false); } else viewing && (viewing.t0 = performance.now()); });
window.addEventListener("pagehide", () => { flushSeen(); flushView(true); });
const seenTimers = new WeakMap();
const seenObs = new IntersectionObserver(es => es.forEach(e => {
  const el = e.target, sig = el.dataset.sig;
  if (e.isIntersecting) {
    if (!seenTimers.has(el)) seenTimers.set(el, setTimeout(() => {   // ficou 1 s na tela: viu
      seenObs.unobserve(el);
      if (!seenSent.has(sig)) { seenSent.add(sig); seenQueue.add(sig); }
    }, 1000));
  } else { clearTimeout(seenTimers.get(el)); seenTimers.delete(el); }
}), { threshold: 0.6 });

let viewing = null;   // { sig, t0, ms } do pin aberto
function flushView(end) {
  if (!viewing) return;
  if (viewing.t0 != null) { viewing.ms += performance.now() - viewing.t0; viewing.t0 = null; }
  if (end) { if (viewing.ms > 500) beacon("/api/view", { sig: viewing.sig, ms: Math.round(viewing.ms) }); viewing = null; }
}

// ------------------------------------------------------------ grade masonry
class Grid {
  constructor(el, opts = {}) {
    this.el = el; this.items = []; this.opts = opts;
    this.layout();
    this._onResize = () => { if (this.colCount() !== this.cols.length) this.layout(); };
    window.addEventListener("resize", this._onResize);
  }
  destroy() { window.removeEventListener("resize", this._onResize); flushSeen(); }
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
          <button data-act="like" title="Mostrar mais disso" aria-label="Mais disso">${icon("up")}<span class="lbl">Mais</span></button>
          <button data-act="dislike" title="Mostrar menos disso" aria-label="Menos disso">${icon("down")}<span class="lbl">Menos</span></button>
          ${opts.local ? "" : `<button data-act="ai" title="É conteúdo de IA: esconde" aria-label="É IA">${icon("ai")}<span class="lbl">É IA</span></button>`}
        </div>
      </div>
    </div>
    ${p.title ? `<div class="title">${esc(p.title)}</div>` : ""}`;
  el.addEventListener("click", e => onCardClick(e, el, p, opts));
  if (isVideo(p)) hoverPlay(el, p, opts);
  if (!opts.local) seenObs.observe(el);
  paint(el, p);
  return el;
}

// ------------------------------------------------------------ vídeos
const isVideo = p => !!(p.video || p.is_video || p.local_video);
async function videoSrc(p, opts = {}) {
  if (opts.local && p.local_video) return `/media/${p.sig}`;
  if (p.video) return playable(p);
  if (!p.is_video) return null;
  try { p.video = (await api(`/api/video?sig=${encodeURIComponent(p.sig)}`)).url; } catch { p.video = null; }
  return playable(p);
}
// Vídeo que só existe em HLS: o servidor junta imagem e som num MP4.
const playable = p => /\.m3u8/.test(p.video || "") ? `/hls/${p.sig}.mp4` : p.video;
// O endereço do vídeo pode não existir no Pinterest: na 1ª falha o servidor procura o certo; na 2ª, desiste.
function repairVideo(v, p, opts, { onFixed, onFail } = {}) {
  let tried = false;
  v.addEventListener("error", async () => {
    let url = null, off = false;
    if (!tried && !(opts.local && p.local_video)) {
      tried = true;
      try { ({ url, off } = await api(`/api/video?check=1&sig=${encodeURIComponent(p.sig)}`)); } catch { /* sem conserto */ }
    }
    if (off && !opts.local) {      // não existe mais no Pinterest: tira da tela
      document.querySelectorAll(`.card[data-sig="${p.sig}"]`).forEach(el => el.remove());
      if (v.closest("#modal")) { closeModal(); toast("Esse vídeo saiu do ar; tirei do feed."); }
      return;
    }
    if (!v.isConnected) return;
    if (!url) return onFail && onFail();
    p.video = url; v.src = playable(p);
    onFixed && onFixed(playable(p));
  });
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
    repairVideo(v, p, opts, { onFail: () => { if (v) { v.remove(); v = null; } } });
    v.addEventListener("loadedmetadata", e => noteDuration(p, e.target.duration), { once: true });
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
    dismiss(el, p, "Marcado como IA.", () => setAI(p, false));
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
  try {
    await api("/api/ai", { sig: p.sig, on }); p.ai = on;
    if (!on) document.querySelectorAll(`.card[data-sig="${p.sig}"]`).forEach(el => el.voltar && el.voltar());
    return true;
  }
  catch (err) { toast(err.message); return false; }
}

// Pins já na tela somem quando a análise de IA (em segundo plano no PC) termina.
const iaVistos = new Set();   // já resolvidos ou desfeitos: não pergunta de novo
async function vigiarIA() {
  let espera = 15000;
  try {
    const cards = document.hidden || location.pathname !== "/" ? [] : [...document.querySelectorAll(".card[data-sig]")]
      .filter(el => !iaVistos.has(el.dataset.sig) && el.getBoundingClientRect().bottom > -300)
      .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top).slice(0, 60);
    if (cards.length) {
      const r = await api("/api/ai/tela", { sigs: cards.map(el => el.dataset.sig) });
      for (const el of cards) {
        const p = pins.get(el.dataset.sig);
        if (!p || !r.hide.includes(p.sig)) continue;
        iaVistos.add(p.sig);
        dismiss(el, p, "Parece feita por IA.", () => setAI(p, false));
      }
      if (r.wait) espera = 4000;
    }
  } catch { /* servidor fechado: tenta depois */ }
  setTimeout(vigiarIA, espera);
}

function dismiss(el, p, msg = "Beleza, vou mostrar menos coisas assim.", undo = () => setStatus(p, "clear")) {
  const wrap = $(".imgwrap", el); const h = wrap.offsetHeight;
  const box = document.createElement("div");
  box.className = "dismissed"; box.style.minHeight = Math.min(h, 160) + "px";
  box.innerHTML = `${esc(msg)}<br><button>Desfazer</button>`;
  el.voltar = () => { if (box.isConnected) box.replaceWith(wrap); paint(el, p); };   // o botão reflete o estado de agora
  $("button", box).onclick = async ev => { ev.stopPropagation(); await undo(); el.voltar(); };
  wrap.replaceWith(box);
}

// ------------------------------------------------------------ salvar
function closePopover() { $("#popover").classList.add("hidden"); $("#backdrop").classList.add("hidden"); }
document.addEventListener("click", e => { if (!e.target.closest("#popover") && !e.target.closest('[data-act="save"]')) closePopover(); });

let lastAnchor = null;
function placePopover(pop, r) {
  pop.style.top = (r.bottom + window.scrollY + 6) + "px";
  pop.style.left = Math.max(8, Math.min(r.right + window.scrollX - 280, window.innerWidth - 290)) + "px";
}
async function savePopover(anchor, p, excludeId) {
  const pop = $("#popover");
  lastAnchor = anchor.getBoundingClientRect();
  await loadCollections();
  const ordered = collections.filter(c => c.id !== excludeId);   // já vem: onde salvou por último primeiro
  pop.innerHTML = `<h4>Salvar em</h4>
    <div class="list">${ordered.map(c => `
      <div class="item" data-id="${c.id}"><span>${esc(c.name)}</span>
        <span class="tag">${(p.saved_in || []).includes(c.id) ? "Salvo" : ""}</span></div>`).join("")
      || `<div class="status" style="padding:10px">${excludeId ? "Nenhuma outra coleção" : "Nenhuma coleção ainda"}</div>`}</div>
    <form><input type="text" placeholder="Nova coleção" required><button class="primary">Criar</button></form>`;
  placePopover(pop, anchor.getBoundingClientRect());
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
    if (r.ask_focus && !localStorage.noFocusAsk) focusPrompt(p);
  } catch (err) { toast("Não deu pra salvar: " + err.message); }
}

// ------------------------------------------------- o que te chamou atenção?
const VISUAL = "__visual__";
async function focusPanel(box, p, { prompt = false, done = () => {} } = {}) {
  let f;
  try { f = await api(`/api/focus?sig=${encodeURIComponent(p.sig)}`); } catch (err) { return toast(err.message); }
  if (f.options.length < 1) { box.innerHTML = `<div class="muted">Esse pin não tem tags pra escolher.</div>`; return; }
  const chosen = new Set(f.chosen);
  const chip = (t, label) => `<span class="fchip${chosen.has(t) ? " on" : ""}" data-t="${esc(t)}">${esc(label)}</span>`;
  box.innerHTML = `<h4>O que te chamou atenção?</h4>
    <div class="muted fhint">Opcional. Escolha uma ou mais: o feed passa a buscar mais disso${prompt ? "" : ", e o resto desse pin quase não conta"}.</div>
    <div class="fchips">${chip(VISUAL, "O visual em geral")}${f.options.map(t => chip(t, t)).join("")}</div>
    <div class="facts"><button class="primary" data-ok>Pronto</button>
      ${prompt ? `<button data-skip>Agora não</button><button class="ghost" data-never>Não perguntar mais</button>`
        : f.chosen.length ? `<button data-clear>Limpar</button>` : ""}</div>`;
  box.onclick = async e => {
    e.stopPropagation();
    const c = e.target.closest("[data-t]");
    if (c) { const t = c.dataset.t; chosen.has(t) ? chosen.delete(t) : chosen.add(t); c.classList.toggle("on"); return; }
    if (e.target.closest("[data-never]")) { localStorage.noFocusAsk = "1"; toast("Beleza. Dá pra responder pelo pin aberto quando quiser."); return done(); }
    if (e.target.closest("[data-skip]")) return done();
    const clear = e.target.closest("[data-clear]");
    if (clear || e.target.closest("[data-ok]")) {
      try { await api("/api/focus", { sig: p.sig, terms: clear ? [] : [...chosen] }); }
      catch (err) { return toast(err.message); }
      toast(clear ? "Escolha apagada" : chosen.size ? "Anotado: vou buscar mais disso" : "Ok");
      done();
    }
  };
}
function focusPrompt(p) {
  const pop = $("#popover");
  pop.innerHTML = `<div class="focus"></div>`;
  if (lastAnchor) placePopover(pop, lastAnchor);
  pop.classList.remove("hidden");
  focusPanel($(".focus", pop), p, { prompt: true, done: closePopover });
}

// ------------------------------------------------------------ modal do pin
function closeModal() { flushView(true); $("#modal").classList.add("hidden"); $("#modal").innerHTML = ""; }
$("#modal").addEventListener("click", e => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") { closeModal(); closePopover(); } });

function openPin(p, opts = {}) {
  const m = $("#modal");
  flushView(true);
  viewing = { sig: p.sig, t0: performance.now(), ms: 0 };
  const src = opts.local ? `/img/${p.sig}` : p.image;
  const similar = (p.annotations || []).slice(0, 2).join(" ") || p.title;
  m.innerHTML = `<div class="sheet">
    <div class="pic"><img referrerpolicy="no-referrer" src="${esc(opts.local ? src : (isVideo(p) ? p.thumb : src))}" alt="${esc(p.alt)}"></div>
    <div class="info">
      <button class="ghost close" data-x aria-label="Fechar">${icon("close")}</button>
      <div class="acts">
        <button class="primary" data-act="save">${opts.local ? "Salvar em…" : "Salvar"}</button>
        <button data-a="like" title="Mostrar mais disso">${icon("up")}Mais</button>
        <button data-a="dislike" title="Mostrar menos disso">${icon("down")}Menos</button>
        <button data-a="ai" title="É conteúdo de IA: esconde"></button>
      </div>
      <div class="links">
        <button data-a="similar">Buscar parecidos</button>
        <button data-a="why">Por que estou vendo isso?</button>
        <button data-a="focus" title="Diga qual parte dessa imagem você curtiu">O que chamou atenção?</button>
      </div>
      <div class="why hidden"></div>
      <div class="focus hidden"></div>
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
      const a = $("[data-orig]", m), img = $("img", pic), href = a && a.href, label = a && a.textContent;
      repairVideo(v, p, opts, {
        onFixed: url => { if (a) a.href = url; },
        onFail: () => {
          if (img) pic.replaceChildren(img);
          if (a) { a.href = href; a.textContent = label; }
          toast("Não deu pra tocar esse vídeo.");
        },
      });
      pic.replaceChildren(v);
      if (a) { a.href = vsrc; a.textContent = "Abrir vídeo"; }
    });
  }
  const sync = () => {
    $('[data-a="like"]', m).classList.toggle("primary", p.status === "liked");
    $('[data-a="dislike"]', m).classList.toggle("primary", p.status === "disliked");
    const ai = $('[data-a="ai"]', m);
    ai.classList.toggle("primary", !!p.ai); ai.innerHTML = icon("ai") + (p.ai ? "Marcado como IA" : "É IA");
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
    if (b.dataset.a === "focus") {
      const box = $(".focus", m);
      if (!box.classList.contains("hidden")) return box.classList.add("hidden");
      box.classList.remove("hidden");
      return focusPanel(box, p, { done: () => box.classList.add("hidden") });
    }
    if (b.dataset.a === "ai") {
      if (await setAI(p, !p.ai)) {
        sync();
        if (p.ai) { toast("Marcado como IA", async () => { await setAI(p, false); sync(); });
          document.querySelectorAll(`.card[data-sig="${p.sig}"]`).forEach(el => !opts.local && dismiss(el, p,
            "Marcado como IA.", () => setAI(p, false))); }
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
  if (!ai.on) return `<div class="muted">Filtro de IA pela imagem: modelos não baixados (rode setup.py). Só o texto está valendo.</div>`;
  if (ai.nota == null) return `<div class="muted">Filtro de IA: essa imagem ainda não foi analisada</div>`;
  if (ai.nota < 0) return `<div class="muted">Filtro de IA: não deu pra analisar essa imagem</div>`;
  const close = ai.nota >= ai.corte - 0.2;
  return `<div class="${close ? "neg-note" : "muted"}">Filtro de IA: ${Math.round(ai.nota * 100)}% de chance de ser IA (esconde a partir de ${Math.round(ai.corte * 100)}%)</div>`;
}

async function showWhy(box, p) {
  if (!box.classList.contains("hidden")) return box.classList.add("hidden");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="muted">Analisando…</div>`;
  let w;
  try { w = await api(`/api/why?sig=${encodeURIComponent(p.sig)}`); }
  catch (err) { box.innerHTML = `<div class="muted">Não deu: ${esc(err.message)}</div>`; return; }
  const terms = (arr, cls) => arr.map(t => `<span class="wterm ${cls}">${esc(t.term)} <b>${t.w > 0 ? "+" : ""}${t.w}</b>
      <button data-mute="${esc(t.term)}" title="Apagar essa tag do seu gosto">${icon("close")}</button></span>`).join("");
  const sim = w.similar;
  box.innerHTML = `
    ${sim ? `<div class="wsim"><img referrerpolicy="no-referrer" src="${esc(sim.src)}" alt="">
      <div><b>Imagem ${esc(sim.label)}</b> com uma que você ${esc(sim.how || (sim.saved ? "salvou" : "curtiu"))}
      <span class="muted">(${Math.round(sim.sim * 100)}%)</span>${sim.title ? `<br><span class="muted">${esc(sim.title)}</span>` : ""}</div></div>`
      : `<div class="muted">Ainda sem comparação visual pra esse pin.</div>`}
    ${w.probe ? `<div class="wsim">${w.probe.src ? `<img referrerpolicy="no-referrer" src="${esc(w.probe.src)}" alt="">` : ""}
      <div><b>Teste:</b> você ${w.probe.saved ? "salvou" : "curtiu"} essa imagem${w.probe.title ? ` (“${esc(w.probe.title)}”)` : ""}.
      Esse pin veio da tag <b>${esc(w.probe.term)}</b> sozinha, pra ver se era isso que te interessou.</div></div>`
      : (w.slot || "").startsWith("s:") ? `<div>Baseado no que você curtiu/abriu agora há pouco${w.cluster ? ` · estilo <b>${esc(w.cluster)}</b>` : ""}</div>`
      : w.topic ? `<div>Tema do seu feed: <b>${esc(w.topic)}</b>${w.cluster ? ` · estilo <b>${esc(w.cluster)}</b>` : ""}</div>`
      : w.cluster ? `<div>Estilo visual: <b>${esc(w.cluster)}</b></div>`
      : `<div>Fora dos seus temas (exploração)</div>`}
    ${w.session_sim >= 0.65 ? `<div class="muted">Combina com o que você está vendo agora (${Math.round(w.session_sim * 100)}%)</div>` : ""}
    ${w.rate ? `<div class="muted">Você interage com esse tipo de vaga ${w.rate >= 1.1 ? "mais" : w.rate <= 0.9 ? "menos" : "mais ou menos"} que a média (×${w.rate})</div>` : ""}
    ${w.board ? `<div class="muted">Board original: “${esc(w.board)}”</div>` : ""}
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
      <button data-rm="${esc(t)}" title="Remover">${icon("close")}</button></span>`;
  bar.innerHTML = `<span class="label">${esc(label)}</span>
    <div class="chips"><form class="chip add"><input type="text" placeholder="${esc(placeholder)}" enterkeyhint="done"></form>
      ${list.map(chip).join("")}</div>
    ${list.length > 6 ? `<button class="ghost more" aria-expanded="false">Ver todos (${list.length})</button>` : ""}`;
  const more = $(".more", bar);
  if (more) more.onclick = () => {
    const open = bar.classList.toggle("all");
    more.setAttribute("aria-expanded", open);
    more.textContent = open ? "Ver menos" : `Ver todos (${bar.querySelectorAll("[data-rm]").length})`;
  };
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
      <a href="/colecao?id=${col}" data-nav><button>Voltar pra coleção</button></a>`;
    app.append(head);
  } else if (q) {
    const list = await api("/api/interests");
    const head = document.createElement("div");
    head.className = "searchhead";
    const isInterest = list.includes(q.toLowerCase());
    head.innerHTML = `<h2>${esc(q)}</h2>
      ${isInterest ? `<span class="muted">Já é um dos seus temas</span>` : `<button data-add>+ Usar como tema no feed</button>`}`;
    const add = $("[data-add]", head);
    if (add) add.onclick = async () => { await api("/api/interests/add", { topic: q }); add.replaceWith("Adicionado aos seus temas"); };
    app.append(head);
  } else {
    const { bar, list } = await interestsBar();
    const profile = await api("/api/profile");
    if (!list.length && !profile.top.length) {
      app.innerHTML = `<div class="empty">
        <h2>O que você quer ver?</h2>
        <p>Adicione alguns temas pra começar. Depois, cada "mais", "menos" e cada pin salvo ajusta o feed pro seu gosto.
        Tudo fica no seu computador: nada é salvo na sua conta do Pinterest.</p>
        <form><input type="text" placeholder="ex.: identidade visual, cozinha escandinava…"><button class="primary">Adicionar</button></form>
        <div class="suggest">${STARTERS.map(s => `<button data-s="${esc(s)}">${esc(s)}</button>`).join("")}</div></div>`;
      $("form", app).onsubmit = async e => {
        e.preventDefault(); const v = $("input", app).value.trim();
        if (v) { await api("/api/interests/add", { topic: v }); route(); }
      };
      app.querySelectorAll("[data-s]").forEach(b => b.onclick = async () => {
        await api("/api/interests/add", { topic: b.dataset.s }); b.disabled = true; b.classList.add("on");
        const go2 = $("#startBtn") || Object.assign(document.createElement("button"), { id: "startBtn", className: "primary", textContent: "Ver meu feed", onclick: route });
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
      <a href="/colecoes" data-nav><button>Todas as coleções</button></a></div></div>`;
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
  const peak = Math.max(1, ...[...p.top, ...p.low].map(t => Math.abs(t.w)));
  const rows = arr => arr.map(t => `<div class="term${t.w < 0 ? " neg" : ""}"><span>${esc(t.term)}</span>
      <i style="--w:${Math.round(100 * Math.abs(t.w) / peak)}%"></i>
      <b>${t.w > 0 ? "+" : ""}${t.w}</b><button class="ghost" data-mute="${esc(t.term)}" title="Apagar essa tag do seu gosto" aria-label="Apagar ${esc(t.term)}">${icon("close")}</button></div>`).join("")
    || `<div class="muted">Nada ainda</div>`;
  const groups = (p.groups || []).map(g => `<div class="term"><span>${g.phrases.map(esc).join(" · ")}</span>
      <span class="muted">${g.size} fotos</span></div>`).join("");
  m.innerHTML = `<div class="profile"><button class="ghost close" data-x aria-label="Fechar">${icon("close")}</button><h2>O que o algoritmo aprendeu</h2>
    <details class="how"><summary>Como o gosto é calculado</summary><p class="muted">Além do visual, conta as tags das imagens que você curtiu (+1), salvou (+1,4), abriu e ficou olhando (+0,3 a +0,5)
    ou marcou como "mostrar menos" (−1,5). Se você disse o que te chamou atenção num pin, as tags escolhidas valem quase o dobro
    e as outras dele quase nada; se não disse, o feed testa cada tag sozinha e aprende pelo que você faz.
    Tema que você vê e passa reto ganha menos espaço. O que você fez há ${p.half_life} dias vale metade (o gosto muda); nunca menos que 20%.
    Tag sem sentido? Clique no × pra apagar ela do seu gosto.</p></details>
    ${visualBox(p.visual)}
    <p><b>Filtro de IA</b><br><span class="muted">O Pinterest só filtra IA pra quem está logado, então o PinLocal filtra sozinho:
      esconde pins com “midjourney”, “ai-generated”, “gerada com IA” e parecidos no texto, e analisa cada imagem neste PC
      com um modelo que reconhece as marcas dos geradores ${p.ai.on ? `(${p.ai.seen} analisadas)` : "(modelos não baixados: rode setup.py)"}.
      Errou? Use “Desfazer” ou marque “É IA” no que passar (${p.ai.marked} marcados).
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
vigiarIA();
