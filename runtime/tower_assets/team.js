"use strict";
// The member's page while the team screens are built (#166). Shows who is
// signed in; Sign out ends the session.
(async () => {
  const me = await fetch("/api/team/me", {cache: "no-store", credentials: "same-origin"})
    .then((r) => (r.ok ? r.json() : null)).catch(() => null);
  if (!me) { window.location.assign("/login"); return; }
  document.getElementById("who").textContent = me.login || "an administrator";
})();
document.getElementById("sign-out").addEventListener("click", async () => {
  await fetch("/logout", {method: "POST", cache: "no-store", credentials: "same-origin",
    headers: {"X-Requested-With": "ledgerslab-admin"}}).catch(() => null);
  window.location.assign("/login");
});
