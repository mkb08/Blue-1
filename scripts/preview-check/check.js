// Verify the actual tab → preview → worker path without a broker request or credential field.
(async () => {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 20000);
  const req = {
    mode: "same-origin",
    credentials: "same-origin",
    redirect: "error",
    cache: "no-store",
    signal: abort.signal,
  };
  const expected = (s) =>
    s.callback_uri === location.origin + "/auth/callback" &&
    s.protocol === "pkce" &&
    (s.execution_mode === "off" ||
      (s.execution_mode === "demo" && s.desk?.demoAutostart === true)) &&
    s.desk?.worker === true;
  async function read(path) {
    const r = await fetch(path, req);
    if (!r.ok || !expected(await r.json())) throw Error();
  }
  try {
    await read("/api/bootstrap"); // sets the real HttpOnly session cookie
    const post = await fetch("/api/session/check", {
      ...req,
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (post.status !== 204) throw Error(); // actual session + exact browser Origin, no control action
    await read("/api/state"); // the same authenticated poll the dashboard will use
    location.replace("/");
  } catch {
    document.getElementById("status").textContent =
      "Connection check failed. Do not enter Deriv credentials. Open the latest link from your running Cloud Shell in a normal tab signed in to Google, then reload. Allow cookies for this preview.";
  } finally {
    clearTimeout(timer);
  }
})();
