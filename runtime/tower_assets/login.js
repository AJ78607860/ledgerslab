"use strict";
// Same theme choice as Quadrahelm (saved in its preferences).
try {
  const theme = (JSON.parse(localStorage.getItem("jarvis.prefs") || "{}") || {}).theme;
  if (theme === "dark" || theme === "light") document.documentElement.dataset.theme = theme;
} catch (_) { /* private mode: follow the system */ }

// Team sign-in with GitHub (#166): the button shows only when it is switched on.
(async () => {
  const box = document.getElementById("team");
  const params = new URLSearchParams(window.location.search);
  const status = await fetch("/auth/github/status", {cache: "no-store", credentials: "same-origin"})
    .then((r) => (r.ok ? r.json() : {})).catch(() => ({}));
  if (!box || !status.on) return;
  box.hidden = false;
  const problem = params.get("team");
  if (problem) {
    const who = (params.get("as") || "").replace(/[^A-Za-z0-9-]/g, "").slice(0, 39);
    const error = document.getElementById("team-error");
    error.textContent = problem === "not-invited"
      ? `You signed in to GitHub as ${who || "an account"} that isn't on the invitation list yet. Ask AJ to invite it, then try again.`
      : "GitHub sign-in didn't finish. Please try again.";
    error.hidden = false;
  }
})();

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

// The moving lines behind the page, the same as inside Quadrahelm: streaks along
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

// Dark / light switch, top right. Saved in the same preferences as Quadrahelm.
(() => {
  const btn = document.getElementById("theme-btn"); if (!btn) return;
  const root = document.documentElement;
  const current = () => root.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
  const label = () => { const next = current() === "dark" ? "light" : "dark"; btn.setAttribute("aria-label", `Switch to ${next} mode`); btn.title = `Switch to ${next} mode`; };
  btn.addEventListener("click", () => {
    const next = current() === "dark" ? "light" : "dark";
    root.dataset.theme = next;
    try { const p = JSON.parse(localStorage.getItem("jarvis.prefs") || "{}") || {}; p.theme = next; localStorage.setItem("jarvis.prefs", JSON.stringify(p)); } catch (_) { /* not saved */ }
    label();
  });
  label();
})();
