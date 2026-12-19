"use strict";
// Same theme choice as JARVIS (saved in its preferences).
try {
  const theme = (JSON.parse(localStorage.getItem("jarvis.prefs") || "{}") || {}).theme;
  if (theme === "dark" || theme === "light") document.documentElement.dataset.theme = theme;
} catch (_) { /* private mode: follow the system */ }

const field = document.getElementById("token");
const error = document.getElementById("login-error");
const submit = document.getElementById("submit");
const reveal = document.getElementById("reveal");
const caps = document.getElementById("caps");

reveal.addEventListener("click", () => {
  const show = field.type === "password";
  field.type = show ? "text" : "password";
  reveal.textContent = show ? "Hide" : "Show";
  reveal.setAttribute("aria-pressed", String(show));
  field.focus();
});
const capsCheck = (e) => { caps.hidden = !(e.getModifierState && e.getModifierState("CapsLock")); };
field.addEventListener("keydown", capsCheck);
field.addEventListener("keyup", capsCheck);

document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  error.hidden = true;
  submit.disabled = true; submit.textContent = "Signing in…";
  const response = await fetch("/login", {
    method: "POST", cache: "no-store", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"},
    body: JSON.stringify({token: field.value}),
  }).catch(() => null);
  field.value = ""; field.type = "password"; reveal.textContent = "Show"; reveal.setAttribute("aria-pressed", "false");
  if (response && response.ok) { window.location.assign("/"); return; }
  submit.disabled = false; submit.textContent = "Sign in";
  error.textContent = !response ? "Couldn't reach Quadrahelm. Check your connection and try again."
    : response.status === 429 ? "Too many attempts. Try again in a few minutes." : "That password wasn't accepted.";
  error.hidden = false;
  field.focus();
});

// The moving lines behind the page, the same as inside JARVIS: streaks along
// the 44 px grid and soft rings (decorative; hidden for reduced motion).
(function ambient() {
  const back = document.querySelector(".backdrop"); if (!back || back.querySelector(".fx")) return;
  const el = (cls) => { const e = document.createElement("span"); e.className = cls; return e; };
  const layer = document.createElement("div"); layer.className = "fx";
  const G = 44, cols = ["var(--cyan)", "var(--indigo)", "var(--good)"];
  let seed = 11; const rnd = (a, b) => { seed = (seed * 9301 + 49297) % 233280; return a + Math.floor(seed / 233280 * (b - a + 1)); };
  const H = Math.max(900, window.innerHeight), W = Math.max(1440, window.innerWidth);
  for (let i = 0; i < 10; i++) { const e = el("fx-h"), c = cols[i % 3];
    e.style.top = G * rnd(1, Math.floor(H / G) - 1) + "px"; e.style.background = `linear-gradient(90deg, transparent, ${c})`; e.style.boxShadow = `0 0 12px 1px ${c}`;
    e.style.animationDuration = 9 + rnd(0, 8) + "s"; e.style.animationDelay = -rnd(0, 14) + "s"; layer.append(e); }
  for (let i = 0; i < 6; i++) { const e = el("fx-v"), c = cols[(i + 1) % 3];
    e.style.left = G * rnd(1, Math.floor(W / G) - 1) + "px"; e.style.background = `linear-gradient(180deg, transparent, ${c})`; e.style.boxShadow = `0 0 12px 1px ${c}`;
    e.style.animationDuration = 11 + rnd(0, 8) + "s"; e.style.animationDelay = -rnd(0, 14) + "s"; layer.append(e); }
  [[9, 6], [24, 15], [30, 4]].forEach(([x, y], i) => { const c = i === 1 ? "var(--cyan)" : "var(--good)";
    const r = el("fx-ring"), d = el("fx-dot");
    r.style.left = (G * x - 60) + "px"; r.style.top = (G * y - 60) + "px"; r.style.borderColor = c; r.style.boxShadow = `0 0 24px ${c}`; r.style.animationDelay = (-i * 2.3) + "s";
    d.style.left = (G * x - 3) + "px"; d.style.top = (G * y - 3) + "px"; d.style.background = c; d.style.boxShadow = `0 0 10px 2px ${c}`;
    layer.append(r, d); });
  back.append(layer);
})();

// Sign-in intro. The blue core flies in from a random edge, four lines snake
// in from other edges and become the Quadrant blocks, "Quadrahelm" appears
// with its blue full stop, then everything shatters into cubes and the
// sign-in card is underneath. Click, any key or "Skip intro" ends it; it
// never runs for reduced motion. Canvas only, so it keeps the page's CSP.
(function intro() {
  const box = document.getElementById("intro");
  if (!box) return;
  const canvas = box.querySelector("canvas");
  const ctx = canvas && canvas.getContext ? canvas.getContext("2d") : null;
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!ctx || reduce) { box.hidden = true; return; }
  document.body.classList.add("intro-on");

  const css = getComputedStyle(document.documentElement);
  const INK = (css.getPropertyValue("--ink") || "#F6F6F3").trim();
  const BG = (css.getPropertyValue("--bg-solid") || "#08090A").trim();
  const CORE = "#7B93FF";
  const BLOCKS = [[0, 0, 24, 10], [26, 0, 10, 24], [12, 26, 24, 10], [0, 12, 10, 24]];
  const T = { coreIn: 750, snake0: 380, snakeGap: 190, snake: 1150, name: 2250, nameDur: 650, shatter: 3500, end: 4600 };

  let W = 0, H = 0, dpr = 1, S = 0, u = 0, mx = 0, my = 0, fs = 0, nameY = 0;
  const ease = (x) => 1 - Math.pow(1 - x, 3);
  const easeIO = (x) => x < .5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
  const clamp = (x) => Math.max(0, Math.min(1, x));
  const edgePoint = (avoid) => { // a random point just off one screen edge
    let side; do { side = Math.floor(Math.random() * 4); } while (avoid.includes(side) && avoid.length < 4);
    avoid.push(side);
    const r = Math.random(), m = 40;
    return side === 0 ? [r * W, -m] : side === 1 ? [W + m, r * H] : side === 2 ? [r * W, H + m] : [-m, r * H];
  };
  const heart = (t) => { // the 2.4 s Ledgers Lab heartbeat, as a scale
    const p = (t % 2400) / 2400, k = [[0, 1], [.12, 1.18], [.24, 1], [.32, 1.1], [.4, 1], [1, 1]];
    for (let i = 1; i < k.length; i++) if (p <= k[i][0]) { const [a, va] = k[i - 1], [b, vb] = k[i]; return va + (vb - va) * (p - a) / (b - a); }
    return 1;
  };

  function layout() {
    dpr = Math.min(2, window.devicePixelRatio || 1);
    W = window.innerWidth; H = window.innerHeight;
    canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
    S = Math.max(96, Math.min(200, Math.min(W, H) * .26)); u = S / 36;
    fs = Math.min(S * .5, W * .8 / 5.4);
    const total = S + S * .34 + fs;
    mx = W / 2 - S / 2; my = (H - total) / 2;
    nameY = my + S + S * .34 + fs * .78;
  }
  layout();

  const used = [];
  const coreFrom = edgePoint(used);
  const snakes = BLOCKS.map((b, i) => {
    const from = edgePoint(used.length >= 4 ? [] : used);
    const to = [mx + (b[0] + b[2] / 2) * u, my + (b[1] + b[3] / 2) * u];
    const dx = to[0] - from[0], dy = to[1] - from[1], len = Math.hypot(dx, dy) || 1;
    return { b, from, to, nx: -dy / len, ny: dx / len, amp: (40 + Math.random() * 70) * (Math.random() < .5 ? -1 : 1),
      waves: 1.5 + Math.random() * 1.5, start: T.snake0 + i * T.snakeGap };
  });
  const along = (s, k) => {
    const x = s.from[0] + (s.to[0] - s.from[0]) * k, y = s.from[1] + (s.to[1] - s.from[1]) * k;
    const w = s.amp * Math.sin(k * Math.PI * s.waves) * (1 - k);
    return [x + s.nx * w, y + s.ny * w];
  };

  function drawName(g, a, t) {
    if (a <= 0) return;
    g.save();
    g.globalAlpha = a;
    g.font = `600 ${fs}px "Inter Tight", ui-sans-serif, sans-serif`;
    if ("letterSpacing" in g) g.letterSpacing = (-.035 * fs) + "px";
    g.textBaseline = "alphabetic";
    const word = "Quadrahelm", w = g.measureText(word).width, c = fs * .26, gap = fs * .12;
    const x = W / 2 - (w + gap + c) / 2, y = nameY + (1 - a) * fs * .25;
    g.fillStyle = INK; g.fillText(word, x, y);
    const k = heart(t);
    g.shadowColor = CORE; g.shadowBlur = c * 1.2; g.fillStyle = CORE;
    g.fillRect(x + w + gap + c / 2 - c * k / 2, y - c / 2 - c * k / 2, c * k, c * k);
    g.restore();
  }

  function scene(g, t, shadows) { // everything except the shatter, at time t
    // Snakes: the head runs ahead, the tail catches up, the block fills in.
    for (const s of snakes) {
      const p = clamp((t - s.start) / T.snake); if (p <= 0) continue;
      const head = easeIO(clamp(p / .78)), tail = Math.max(0, head - .32) + easeIO(clamp((p - .66) / .34)) * .32;
      if (head - tail > .002) {
        g.save();
        g.strokeStyle = INK; g.lineWidth = Math.max(2, u * 1.6); g.lineCap = "square"; g.lineJoin = "round";
        if (shadows) { g.shadowColor = CORE; g.shadowBlur = u * 3; }
        g.beginPath();
        for (let i = 0; i <= 28; i++) { const q = along(s, tail + (head - tail) * i / 28); i ? g.lineTo(q[0], q[1]) : g.moveTo(q[0], q[1]); }
        g.stroke(); g.restore();
      }
      const f = clamp((p - .7) / .3);
      if (f > 0) {
        const [bx, by, bw, bh] = s.b, cx = mx + (bx + bw / 2) * u, cy = my + (by + bh / 2) * u, e = ease(f);
        g.save(); g.globalAlpha = e; g.fillStyle = INK;
        g.fillRect(cx - bw * u * e / 2, cy - bh * u * e / 2, bw * u * e, bh * u * e); g.restore();
      }
    }
    // Core: flies in from its edge, then beats.
    const cp = ease(clamp(t / T.coreIn));
    const cx = coreFrom[0] + (mx + 18 * u - coreFrom[0]) * cp, cy = coreFrom[1] + (my + 18 * u - coreFrom[1]) * cp;
    const size = 8 * u * (.6 + .4 * cp) * (cp >= 1 ? heart(t - T.coreIn) : 1);
    g.save();
    if (shadows) { g.shadowColor = CORE; g.shadowBlur = u * 5; }
    g.fillStyle = CORE; g.fillRect(cx - size / 2, cy - size / 2, size, size); g.restore();
    drawName(g, ease(clamp((t - T.name) / T.nameDur)), t);
  }

  let shards = null, t0 = 0, raf = 0, done = false;
  function makeShards(t) { // cut the finished picture into cubes
    const off = document.createElement("canvas"); off.width = canvas.width; off.height = canvas.height;
    const o = off.getContext("2d"); o.setTransform(dpr, 0, 0, dpr, 0, 0);
    scene(o, t, false);
    const size = Math.max(6, Math.round(u * 2.2)), px = Math.round(size * dpr);
    const x0 = Math.floor(Math.min(mx, W / 2 - fs * 3.2) - size), x1 = Math.ceil(Math.max(mx + S, W / 2 + fs * 3.2) + size);
    const y0 = Math.floor(my - size), y1 = Math.ceil(nameY + fs * .35);
    const data = o.getImageData(0, 0, off.width, off.height).data, out = [];
    const ccx = W / 2, ccy = (my + nameY) / 2;
    for (let y = y0; y < y1; y += size) for (let x = x0; x < x1; x += size) {
      const sx = Math.round((x + size / 2) * dpr), sy = Math.round((y + size / 2) * dpr);
      if (sx < 0 || sy < 0 || sx >= off.width || sy >= off.height || data[(sy * off.width + sx) * 4 + 3] < 40) continue;
      const dx = x + size / 2 - ccx, dy = y + size / 2 - ccy, d = Math.hypot(dx, dy) || 1, sp = 260 + Math.random() * 520;
      out.push({ x, y, vx: dx / d * sp + (Math.random() - .5) * 160, vy: dy / d * sp + (Math.random() - .5) * 160 - 80,
        r: 0, vr: (Math.random() - .5) * 9, delay: Math.random() * 140 + d * .35 });
    }
    shards = { off, size, px, out };
  }

  function frame(now) {
    if (done) return;
    if (!t0) t0 = now;
    const t = now - t0;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    if (t < T.shatter) {
      ctx.fillStyle = BG; ctx.fillRect(0, 0, W, H);
      scene(ctx, t, true);
    } else {
      if (!shards) { box.style.background = "transparent"; makeShards(T.shatter); }
      const k = (t - T.shatter) / (T.end - T.shatter);
      ctx.globalAlpha = 1 - ease(clamp(k * 1.25)); ctx.fillStyle = BG; ctx.fillRect(0, 0, W, H); ctx.globalAlpha = 1;
      const { off, size, px, out } = shards;
      for (const s of out) {
        const e = Math.max(0, (t - T.shatter - s.delay) / 1000);
        const x = s.x + s.vx * e, y = s.y + s.vy * e + 520 * e * e, a = clamp(1 - e * 1.4), sc = 1 - e * .5;
        if (a <= 0) continue;
        ctx.save(); ctx.globalAlpha = a; ctx.translate(x + size / 2, y + size / 2); ctx.rotate(s.vr * e); ctx.scale(sc, sc);
        ctx.drawImage(off, Math.round(s.x * dpr), Math.round(s.y * dpr), px, px, -size / 2, -size / 2, size, size);
        ctx.restore();
      }
      if (t >= T.end) return finish();
    }
    raf = requestAnimationFrame(frame);
  }

  function finish() {
    if (done) return; done = true;
    cancelAnimationFrame(raf);
    box.hidden = true; document.body.classList.remove("intro-on");
    window.removeEventListener("keydown", finish, true);
    const f = document.getElementById("token"); if (f) f.focus();
  }
  box.addEventListener("click", finish);
  window.addEventListener("keydown", finish, true);
  window.addEventListener("resize", () => { if (!done) finish(); });

  const go = () => { if (!done) raf = requestAnimationFrame(frame); };
  if (document.fonts && document.fonts.load) {
    Promise.race([document.fonts.load(`600 ${Math.round(fs)}px "Inter Tight"`), new Promise((r) => setTimeout(r, 500))]).then(go, go);
  } else go();
})();
