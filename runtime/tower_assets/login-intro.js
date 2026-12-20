"use strict";
// The sign-in intro, as in the approved video: the halftone Ledgers Lab Quadrant (the same grid,
// seed and shading as ledgerslab.ai/about) builds itself over the page's own grid and moving lines.
// The blue core flies in, four snakes of squares lay the four blocks, "Welcome to Quadrahelm"
// rises, then everything shatters into cubes and the sign-in assembles. Click, a key or
// "Skip intro" ends it; it never plays for reduced motion. Canvas and CSSOM only (CSP-safe).
(() => {
  const film = document.getElementById("intro-film");
  const canvas = film && film.querySelector("canvas");
  const ctx = canvas && canvas.getContext ? canvas.getContext("2d") : null;
  const soundBtn = document.getElementById("sound-btn");
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const S = window.QHSound;

  // The intro runs at 0.756x the video's first cut, so it lasts about 20 s with the page (AJ, 20 Dec).
  const SPEED = .756;
  const BEAT = 60 / 125, BAR = 4 * BEAT;
  const T = { snakes: BAR, name: 3 * BAR, shatter: 5 * BAR, end: 6 * BAR };   // scene starts on the intro's clock
  const LAND = 2 * BEAT, BREAK = T.shatter + BEAT / 2;

  // ---- the halftone Quadrant (QuadrantField, n 48, seed 5) in a 560-unit box centred on 0, 0
  const mulberry = (seed) => () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  const N = 48, BOX = 560, U = BOX / 36, CELL = 36 / N, SQ = CELL * .64 * U;
  const BLOCKS = [[0, 0, 24, 10], [26, 0, 10, 24], [12, 26, 24, 10], [0, 12, 10, 24]], CORE = [14, 14, 8, 8];
  const inside = (cx, cy, r) => cx >= r[0] && cx < r[0] + r[2] && cy >= r[1] && cy < r[1] + r[3];
  const Q = { core: [], blocks: [[], [], [], []], strays: [] };
  { const rnd = mulberry(5);
    for (let i = 0; i < N; i++) for (let j = 0; j < N; j++) {
      const cx = (i + .5) * CELL, cy = (j + .5) * CELL, t = (cx + cy) / 72;
      const x = (i * CELL + (CELL - CELL * .64) / 2) * U - BOX / 2, y = (j * CELL + (CELL - CELL * .64) / 2) * U - BOX / 2;
      if (inside(cx, cy, CORE)) { Q.core.push({ x, y }); continue; }
      const b = BLOCKS.findIndex(r => inside(cx, cy, r));
      if (b >= 0) { const p = 1 - .8 * t ** 1.4, r = rnd(); const a = r < p * .6 ? 1 : r < p ? .55 : r < p + .12 ? .22 : 0; if (a) Q.blocks[b].push({ x, y, a }); }
      else if (rnd() < .035 * (1.2 - t)) Q.strays.push({ x, y, a: .22 });
    }
    Q.blocks[0].sort((p, q) => q.x - p.x || p.y - q.y); Q.blocks[1].sort((p, q) => q.y - p.y || p.x - q.x);
    Q.blocks[2].sort((p, q) => p.x - q.x || p.y - q.y); Q.blocks[3].sort((p, q) => p.y - q.y || p.x - q.x); }
  const cubes = []; { const r = mulberry(77);
    const add = (q, core) => { const cx = q.x + SQ / 2, cy = q.y + SQ / 2, d = Math.hypot(cx, cy) || 1, sp = 380 + r() * 900;
      cubes.push({ x: cx, y: cy, a: core ? 1 : q.a, core, vx: cx / d * sp + (r() - .5) * 420, vy: cy / d * sp + (r() - .5) * 420 - 160, vz: .6 + r() * 2.4, spin: (r() - .5) * 11, delay: d / 900 * .22 + r() * .08 }); };
    Q.blocks.flat().forEach(q => add(q, false)); Q.strays.forEach(q => add(q, false)); Q.core.forEach(q => add(q, true)); }

  const oC = (x) => 1 - Math.pow(1 - Math.max(0, Math.min(1, x)), 3);
  const ioC = (x) => x < .5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
  const seg = (t, a, b) => Math.max(0, Math.min(1, (t - a) / (b - a)));
  const heart = (t) => { const p = ((t % 2.4) + 2.4) % 2.4 / 2.4, k = [[0, 1], [.12, 1.18], [.24, 1], [.32, 1.1], [.4, 1], [1, 1]];
    for (let i = 1; i < k.length; i++) if (p <= k[i][0]) { const a = k[i - 1], b = k[i]; return a[1] + (b[1] - a[1]) * (p - a[0]) / (b[0] - a[0]); } return 1; };
  const rgba = (hex, a) => { const n = parseInt(hex.slice(1), 16); return "rgba(" + (n >> 16 & 255) + "," + (n >> 8 & 255) + "," + (n & 255) + "," + Math.max(0, Math.min(1, a)) + ")"; };
  const shade = (hex, k) => { const n = parseInt(hex.slice(1), 16), f = (v) => Math.round(v * (1 + k)); return "#" + [n >> 16 & 255, n >> 8 & 255, n & 255].map(v => ("0" + Math.max(0, Math.min(255, f(v))).toString(16)).slice(-2)).join(""); };
  const toHex = (c, fallback) => { c = (c || "").trim(); if (/^#[0-9a-f]{6}$/i.test(c)) return c; const m = c.match(/\d+/g); return m && m.length >= 3 ? "#" + m.slice(0, 3).map(v => ("0" + (+v).toString(16)).slice(-2)).join("") : fallback; };

  // ---- layout and colours
  let W = 0, H = 0, dpr = 1, k = 1, cx = 0, cy = 0, coreFrom = [0, 0], INK = "#F1F2FA", MAIN = "#7B93FF", GLOW = "#A8B8FF";
  const title = film && film.querySelector(".intro-title"), words = title ? [...title.querySelectorAll(".iw")] : [];
  function layout() {
    dpr = Math.min(2, window.devicePixelRatio || 1); W = window.innerWidth; H = window.innerHeight;
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    const size = Math.max(180, Math.min(W * .6, H * .52, 560)); k = size / BOX; cx = W / 2; cy = H * .389;   // as framed in the approved video
    title.style.top = Math.round(cy + size / 2 + size * .1) + "px";
    const css = getComputedStyle(document.documentElement);
    INK = toHex(css.getPropertyValue("--crisp"), toHex(css.getPropertyValue("--ink"), INK)); GLOW = toHex(css.getPropertyValue("--indigo"), GLOW);
    const box = (sx, sy) => [(sx - cx) / k, (sy - cy) / k];
    coreFrom = box(-80, -80);
  }

  // ---- drawing (in box units, around the mark's centre)
  function drawCore(x, y, s, g) {
    if (g > 0) { const r = 260 * s, q = ctx.createRadialGradient(x, y, 0, x, y, r); q.addColorStop(0, rgba(MAIN, .85 * g)); q.addColorStop(.35, rgba(MAIN, .38 * g)); q.addColorStop(1, rgba(MAIN, 0)); ctx.fillStyle = q; ctx.fillRect(x - r, y - r, r * 2, r * 2); }
    const z = SQ * s; ctx.fillStyle = MAIN; for (const p of Q.core) ctx.fillRect(x + (p.x + SQ / 2) * s - z / 2, y + (p.y + SQ / 2) * s - z / 2, z, z);
  }
  // The white squares pour out of the blue core, nearest first, turning from blue to white,
  // and spread in four streams into the four blocks.
  { const r = mulberry(21);
    Q.blocks.forEach((list, b) => { list.sort((p, q) => Math.hypot(p.x, p.y) - Math.hypot(q.x, q.y));
      list.forEach(q => { const o = Q.core[Math.floor(r() * Q.core.length)]; q.ox = o.x; q.oy = o.y; q.bend = (b % 2 ? 1 : -1) * (14 + r() * 26); }); }); }
  const mix = (h1, h2, f) => { const a = parseInt(h1.slice(1), 16), b = parseInt(h2.slice(1), 16), m = (s) => Math.round((a >> s & 255) + ((b >> s & 255) - (a >> s & 255)) * f);
    return "#" + [16, 8, 0].map(s => ("0" + m(s).toString(16)).slice(-2)).join(""); };
  function drawSnakes(t) {
    Q.blocks.forEach((list, b) => { const n = list.length, t0 = b * .35;
      for (let i = 0; i < n; i++) { const p = Math.max(0, Math.min(1, (t - t0 - (i / n) * 1.15) / .75)); if (p <= 0) continue;
        const q = list[i], e = oC(p), dx = q.x - q.ox, dy = q.y - q.oy, l = Math.hypot(dx, dy) || 1, sw = q.bend * Math.sin(Math.PI * e);
        const x = q.ox + dx * e - dy / l * sw, y = q.oy + dy * e + dx / l * sw, z = SQ * (.7 + .3 * e);
        if (p < 1) { ctx.fillStyle = rgba(GLOW, .28 * (1 - p)); ctx.fillRect(x - z * .6, y - z * .6, z * 2.2, z * 2.2); }
        ctx.fillStyle = rgba(mix(MAIN, INK, Math.min(1, p * 1.6)), p < .7 ? .95 : .95 + (q.a - .95) * (p - .7) / .3); ctx.fillRect(x, y, z, z); } });
  }
  function drawBlocks(strays, sweep) {
    for (const list of Q.blocks) for (const q of list) { ctx.fillStyle = rgba(INK, q.a); ctx.fillRect(q.x, q.y, SQ, SQ); }
    for (const q of Q.strays) { ctx.fillStyle = rgba(INK, q.a * strays); ctx.fillRect(q.x, q.y, SQ, SQ); }
    if (sweep !== null) { ctx.fillStyle = rgba(GLOW, .85);
      for (const list of Q.blocks) for (const q of list) { const d = ((q.x + q.y) * .7071 - sweep) / 46, b = Math.exp(-d * d); if (b > .04) { ctx.globalAlpha = b; ctx.fillRect(q.x, q.y, SQ, SQ); } }
      ctx.globalAlpha = 1; }
  }
  function drawCubes(e) {
    for (const c of cubes) { const u = Math.max(0, e - c.delay), fade = Math.max(0, 1 - u * 1.15); if (fade <= 0) continue;
      const sc = 1 + c.vz * u * u * 1.6, x = c.x + c.vx * u * sc * .55, y = c.y + c.vy * u * sc * .55 + 380 * u * u, z = SQ * sc, base = c.core ? MAIN : INK, al = (c.core ? 1 : Math.max(c.a, .4)) * fade;
      ctx.save(); ctx.translate(x, y); ctx.rotate(c.spin * u);
      const d = Math.min(z * .45, z * .9 * Math.min(1, u * 3));
      if (d > .5) { ctx.fillStyle = rgba(shade(base, -.45), al); ctx.beginPath(); ctx.moveTo(z / 2, -z / 2); ctx.lineTo(z / 2 + d * .7, -z / 2 - d * .5); ctx.lineTo(z / 2 + d * .7, z / 2 - d * .5); ctx.lineTo(z / 2, z / 2); ctx.fill();
        ctx.fillStyle = rgba(shade(base, -.2), al); ctx.beginPath(); ctx.moveTo(-z / 2, -z / 2); ctx.lineTo(-z / 2 + d * .7, -z / 2 - d * .5); ctx.lineTo(z / 2 + d * .7, -z / 2 - d * .5); ctx.lineTo(z / 2, -z / 2); ctx.fill(); }
      ctx.fillStyle = rgba(base, al); ctx.fillRect(-z / 2, -z / 2, z, z); ctx.restore(); }
  }

  function frame(t) {
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, W, H);
    ctx.save(); ctx.translate(cx, cy); ctx.scale(k, k);
    const beat = (s) => heart(s - LAND);
    if (t < T.snakes) {   // the core streaks in from the top left with a fading trail, lands on beat 2, beats
      const at = (s) => { const p = oC((s + .45) / (LAND + .45)); return [coreFrom[0] * (1 - p), coreFrom[1] * (1 - p), p]; };
      for (let j = 7; j >= 1; j--) { const [x, y, p] = at(t - j * .045); if (p >= .999) continue; ctx.globalAlpha = (1 - j / 8) * .35 * (1 - p); drawCore(x, y, .5 + .45 * p, 0); }
      ctx.globalAlpha = 1; const [x, y, p] = at(t), s = (.55 + .45 * p) * (t > LAND ? beat(t) : 1);
      drawCore(x, y, s, Math.min(1, p * p) * (t > LAND ? .7 + .3 * (s - 1) / .18 : .7));
    } else if (t < T.name) { drawSnakes(t - T.snakes); const s = beat(t); drawCore(0, 0, s, .7 + .3 * (s - 1) / .18); }
    else if (t < BREAK) { const n = t - T.name, s = beat(t);
      drawBlocks(t >= T.shatter ? 1 : oC(seg(n, .2, 1.4)), n > .5 && n < 1.9 ? -520 + 1040 * ioC(seg(n, .5, 1.9)) : null); drawCore(0, 0, s, .7 + .3 * (s - 1) / .18); }
    else { const e = t - BREAK, fl = Math.max(0, 1 - e / .35);
      if (fl > 0) { const q = ctx.createRadialGradient(0, 0, 0, 0, 0, 520); q.addColorStop(0, rgba(GLOW, .5 * fl)); q.addColorStop(1, rgba(GLOW, 0)); ctx.fillStyle = q; ctx.fillRect(-520, -520, 1040, 1040); }
      drawCubes(e); }
    ctx.restore();
    // the words: rise word by word, the full stop pops on and beats, then they fly apart at the break
    const n = t - T.name, e = Math.max(0, t - BREAK), fly = 1 - Math.pow(1 - Math.min(1, e / .7), 2);
    words.forEach((w, i) => { const p = oC(seg(n, .3 + i * .1, 1 + i * .1)), F = [[-1, -.12, -14], [.08, .3, 9], [1, -.2, 12]][i] || [0, 0, 0];
      w.style.opacity = t < BREAK ? p : Math.max(0, 1 - e / .5);
      w.style.transform = t < BREAK ? "translateY(" + (34 * (1 - p)) + "px)" : "translate(" + (F[0] * W * .28 * fly) + "px," + (F[1] * H * .4 * fly + 260 * fly * fly) + "px) rotate(" + (F[2] * fly) + "deg) scale(" + (1 + .25 * fly) + ")"; });
  }

  // ---- running it
  let raf = 0, start = 0, playing = false, revealed = false;
  const now = () => (performance.now() - start) / 1000 * SPEED;   // the intro's own clock
  const form = document.querySelector(".signin"), skip = document.getElementById("intro-skip");
  function reveal() {   // the form appears: it is usable at once, and the last cubes fall through to it
    if (revealed) return; revealed = true; document.body.classList.add("from-intro"); document.body.classList.remove("intro-on");
    if (form) form.inert = false; film.style.pointerEvents = "none"; if (skip) skip.hidden = true;
    const f = document.getElementById("token"); if (f) f.focus({ preventScroll: true });
  }
  function finish(fadeSound) {
    if (!playing) return; playing = false; cancelAnimationFrame(raf);
    film.hidden = true; film.style.pointerEvents = ""; if (skip) skip.hidden = false; reveal();
    if (fadeSound && S) S.stop(.5);
  }
  function tick() { if (!playing) return; const t = now(); if (t >= T.shatter + .8) reveal(); if (t >= T.end) { finish(false); return; } frame(t); raf = requestAnimationFrame(tick); }
  function play(withSound) {
    if (reduce || !ctx || !title) { if (withSound && S) S.start(T.end / SPEED); return; }
    layout(); revealed = false; playing = true; film.hidden = false; document.body.classList.add("intro-on");
    if (form) { form.inert = true; if (document.activeElement && form.contains(document.activeElement)) document.activeElement.blur(); }   // nothing in the hidden form can be reached or typed into
    start = performance.now(); if (withSound && S) S.start(0);
    raf = requestAnimationFrame(tick);
  }
  if (film && ctx) {
    film.addEventListener("click", (ev) => { if (ev.target.closest("button") && ev.target.id !== "intro-skip") return; finish(true); });
    window.addEventListener("keydown", (ev) => { if (!playing || revealed || ev.key === "Tab" || (ev.target.closest && ev.target.closest("button"))) return; ev.preventDefault(); ev.stopPropagation(); finish(true); }, true);
    window.addEventListener("resize", () => { if (playing) layout(); });
  }

  // ---- the sign-in at the video's scale: 1.55x on a 1920 x 1080 window, in proportion below that, never under 1x
  const fit = () => { const z = Math.max(1, Math.min(1.55, Math.min(window.innerWidth / 1920, window.innerHeight / 1080) * 1.55));
    document.documentElement.style.setProperty("--si-zoom", z.toFixed(3)); };
  fit(); window.addEventListener("resize", fit);

  // ---- the speaker button: off by default; remembered in the same preferences as the theme
  const prefs = () => { try { return JSON.parse(localStorage.getItem("jarvis.prefs") || "{}") || {}; } catch (_) { return {}; } };
  const savePref = (on) => { try { const p = prefs(); p.sound = on; localStorage.setItem("jarvis.prefs", JSON.stringify(p)); } catch (_) { /* not saved */ } };
  let soundOn = prefs().sound === true && !!S && S.ready();
  const label = () => { if (!soundBtn) return; soundBtn.setAttribute("aria-pressed", String(soundOn)); const l = soundOn ? "Turn sound off" : "Turn sound on"; soundBtn.setAttribute("aria-label", l); soundBtn.title = l; };
  if (soundBtn) {
    if (!S || !S.ready()) soundBtn.hidden = true;
    soundBtn.addEventListener("click", (ev) => {
      ev.stopPropagation(); soundOn = !soundOn; savePref(soundOn); label();
      if (!soundOn) { S.stop(.3); return; }
      S.unlock().then(() => { S.start(playing ? now() / SPEED : 0); });   // on: join the intro, or play the music on its own
    });
  }
  label();
  play(false);
  // Sound was left on: browsers allow it only after a gesture, so it plays by itself only where the
  // browser already allows it for this site; otherwise the speaker button starts it.
  if (soundOn && S) S.unlock().then(() => { if (S.running() && playing) S.start(now() / SPEED); });
})();
