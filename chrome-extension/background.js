// Lê os cookies do reddit.com deste perfil e manda pro PinLocal no próprio PC.
// Roda ao abrir o Chrome, a cada 30 min e quando a sessão do Reddit muda.
// O token (cookie token_v2) vale ~24 h: perto de vencer, abre o reddit.com em segundo plano,
// que é o que faz o Reddit entregar um token novo (a sessão longa, reddit_session, continua valendo).
const SERVER = "http://127.0.0.1:8765/api/reddit/cookies";
const RENEW_BEFORE = 3 * 3600;   // segundos

function tokenExp(value) {
  try { return JSON.parse(atob(value.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))).exp || 0; }
  catch { return 0; }
}

async function readCookies() {
  return chrome.cookies.getAll({ domain: "reddit.com" });
}

async function sync() {
  let all = await readCookies();
  const tok = all.find(c => c.name === "token_v2");
  const loggedIn = all.some(c => c.name === "reddit_session");
  if (loggedIn && (!tok || tokenExp(tok.value) - Date.now() / 1000 < RENEW_BEFORE)) {
    try { await fetch("https://www.reddit.com/", { credentials: "include" }); } catch (e) {}
    all = await readCookies();
  }
  if (!all.some(c => c.name === "token_v2")) return;      // não está logado no Reddit
  try {
    await fetch(SERVER, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-PinLocal": "1" },
      body: JSON.stringify({ cookies: all.map(c => ({ name: c.name, value: c.value, domain: c.domain })) }),
    });
  } catch (e) { /* PinLocal desligado: tenta de novo no próximo alarme */ }
}

let timer = null;
chrome.cookies.onChanged.addListener(({ cookie, removed }) => {
  if (removed || !cookie.domain.endsWith("reddit.com") || !["reddit_session", "token_v2"].includes(cookie.name)) return;
  clearTimeout(timer);
  timer = setTimeout(sync, 3000);
});
const start = () => { chrome.alarms.create("sync", { periodInMinutes: 30 }); sync(); };
chrome.runtime.onInstalled.addListener(start);
chrome.runtime.onStartup.addListener(start);
chrome.alarms.onAlarm.addListener(a => { if (a.name === "sync") sync(); });
