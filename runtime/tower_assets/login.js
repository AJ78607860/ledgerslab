"use strict";
document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = document.getElementById("token");
  const error = document.getElementById("login-error");
  error.hidden = true;
  const response = await fetch("/login", {
    method: "POST", cache: "no-store", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"},
    body: JSON.stringify({token: field.value}),
  }).catch(() => null);
  field.value = "";
  if (response && response.ok) { window.location.assign("/admin"); return; }
  error.textContent = response && response.status === 429
    ? "Too many attempts. Try again in a few minutes." : "Sign-in refused.";
  error.hidden = false;
});
