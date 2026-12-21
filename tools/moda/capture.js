// Moda Watch Club capture, run in Claude's browser pane on the group page
// (https://www.facebook.com/groups/Watchtrading/?sorting_setting=CHRONOLOGICAL).
// Read-only: it reads the posts Facebook already sends to the page while
// scrolling. It never clicks, posts or messages anyone.
//
// 1. Paste this file once with javascript_tool (after the page has loaded).
// 2. Call `await window.__modaStep(10, CUTOFF)` until it returns done: true.
//    CUTOFF is the epoch seconds printed by `python3 tools/moda/load.py --cutoff`.
// 3. Start `python3 tools/moda/receiver.py` (background), then call
//    `window.__modaSend()`. The tab moves to the local receiver, which saves
//    the posts to exports/usmoda/fb_raw/ and stops.
window.__moda = {};
const store = window.__moda;
const walk = (root) => { const st = [root]; let c = 0; while (st.length && c < 50000) { c++; const n = st.pop(); if (!n || typeof n !== 'object') continue;
  const id = n?.post_id || null;
  if (id) {
    const author = n?.actors?.[0]?.name || n?.comet_sections?.context_layout?.story?.actors?.[0]?.name || n?.feedback?.owning_profile?.name || null;
    const text = n?.message?.text || n?.comet_sections?.content?.story?.comet_sections?.message?.story?.message?.text || n?.comet_sections?.content?.story?.message?.text || null;
    const time = n?.creation_time || n?.comet_sections?.context_layout?.story?.creation_time || n?.comet_sections?.timestamp?.story?.creation_time || null;
    const o = store[id] || (store[id] = { id }); if (author && !o.author) o.author = author; if (text && !o.text) o.text = text; if (time && !o.time) o.time = time;
  }
  for (const v of (Array.isArray(n) ? n : Object.values(n))) if (v && typeof v === 'object') st.push(v); } };
const parse = (b) => { if (!b || typeof b !== 'string') return; if (b.startsWith('for (;;);')) b = b.slice(9); for (const l of b.split('\n')) { const t = l.trim(); if (t.startsWith('{')) try { walk(JSON.parse(t)) } catch (_) {} } };
window.__modaParse = parse;
for (const sc of document.querySelectorAll('script[type="application/json"]')) { const t = sc.textContent; if (t.includes('post_id')) try { walk(JSON.parse(t)) } catch (_) {} }
if (!window.__modaHooked) {
  const of = window.fetch; window.fetch = function (i, init) { const u = typeof i === 'string' ? i : (i && i.url) || ''; const p = of.apply(this, arguments); if (u.includes('graphql')) p.then(r => r.clone().text().then(t => window.__modaParse(t))).catch(() => {}); return p; };
  const oo = XMLHttpRequest.prototype.open; XMLHttpRequest.prototype.open = function (m, u) { if (String(u).includes('graphql')) this.addEventListener('load', () => { try { window.__modaParse(this.responseText) } catch (_) {} }); return oo.apply(this, arguments); };
  window.__modaHooked = true;
}
// Scroll slowly, like a person reading (2.2–3.4 s per step).
window.__modaStep = async (n, cutoff) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  for (let i = 0; i < n; i++) { window.scrollBy(0, window.innerHeight * 1.5); await sleep(2200 + Math.random() * 1200); }
  const v = Object.values(window.__moda).filter(p => p.text && p.time);
  const oldest = v.length ? Math.min(...v.map(p => p.time)) : null;
  return { posts: v.length, oldest: oldest ? new Date(oldest * 1000).toISOString() : null, done: oldest !== null && oldest < cutoff };
};
window.__modaSend = () => {
  const ok = Object.values(window.__moda).filter(p => p.text && p.time && p.author).sort((a, b) => a.time - b.time);
  const json = JSON.stringify(ok.map(p => [p.id, p.time, p.author, p.text]));
  setTimeout(() => { location.href = 'http://127.0.0.1:8799/#' + encodeURIComponent(json); }, 200);
  return { posts: ok.length, chars: json.length };
};
({ fromPage: Object.keys(store).length })
