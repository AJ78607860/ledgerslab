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
  error.textContent = !response ? "Couldn't reach JARVIS. Check your connection and try again."
    : response.status === 429 ? "Too many attempts. Try again in a few minutes." : "That password wasn't accepted.";
  error.hidden = false;
  field.focus();
});
