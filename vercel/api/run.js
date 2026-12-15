// Vercel serverless function: starts one "Pilot tick" run on GitHub when the dashboard's "Run now" button is pressed.
// Needs the env var GITHUB_DISPATCH_TOKEN (fine-grained token: this repo only, Actions = read & write).
// It can only start the tick workflow on branch main; at most one start per 2 minutes.
const REPO = process.env.GITHUB_REPO || "ana21india/anchorline-pilot";
module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type");
  if (req.method === "OPTIONS") return res.status(204).end();
  if (req.method !== "POST") return res.status(405).json({ ok: false, message: "POST only" });
  const token = process.env.GITHUB_DISPATCH_TOKEN;
  if (!token) return res.status(501).json({ ok: false, message: "not configured" });
  const gh = (path, opt = {}) => fetch("https://api.github.com/repos/" + REPO + path, {
    ...opt, headers: { Authorization: "Bearer " + token, Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "anchorline-dashboard", "Content-Type": "application/json" } });
  try {
    const r = await gh("/actions/workflows/tick.yml/runs?per_page=1");
    const j = await r.json();
    const last = (j.workflow_runs || [])[0];
    if (last && Date.now() - new Date(last.created_at).getTime() < 120000)
      return res.status(200).json({ ok: true, message: "A run is already in progress or has just finished, so no new one was needed. Data refreshes within about 2 minutes. Press again after that for a fresh run." });
    const d = await gh("/actions/workflows/tick.yml/dispatches", { method: "POST", body: JSON.stringify({ ref: "main" }) });
    if (d.status !== 204) return res.status(502).json({ ok: false, message: "GitHub refused the request (" + d.status + ")." });
    return res.status(200).json({ ok: true, message: "Run started. The dashboard data refreshes in about 2 minutes." });
  } catch (e) {
    return res.status(500).json({ ok: false, message: "Could not reach GitHub." });
  }
};
