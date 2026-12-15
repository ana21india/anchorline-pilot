// Dashboard "Email this stakeholder" -> starts the Send family email workflow on GitHub.
// All mail goes to the squad address (set in the repo); demo stakeholder addresses are never mailed.
const REPO = process.env.GITHUB_REPO || "ana21india/anchorline-pilot";
const WHO = ["family", "karthik", "anand", "committee"], KINDS = ["holdings", "performance", "full"];
module.exports = async (req, res) => {
  res.setHeader("Access-Control-Allow-Origin", "*");
  res.setHeader("Access-Control-Allow-Methods", "POST, OPTIONS");
  res.setHeader("Access-Control-Allow-Headers", "Content-Type");
  if (req.method === "OPTIONS") return res.status(204).end();
  if (req.method !== "POST") return res.status(405).json({ ok: false, message: "POST only" });
  const token = process.env.GITHUB_DISPATCH_TOKEN;
  if (!token) return res.status(501).json({ ok: false, message: "not configured" });
  let b = req.body || {};
  if (typeof b === "string") { try { b = JSON.parse(b); } catch (e) { b = {}; } }
  const family = parseInt(b.family, 10);
  if (!(family >= 1 && family <= 14) || !WHO.includes(b.stakeholder) || !KINDS.includes(b.kind))
    return res.status(400).json({ ok: false, message: "Invalid request." });
  const note = String(b.note || "").replace(/[^\x20-\x7E]/g, " ").slice(0, 300);
  const gh = (path, opt = {}) => fetch("https://api.github.com/repos/" + REPO + path, {
    ...opt, headers: { Authorization: "Bearer " + token, Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "anchorline-dashboard", "Content-Type": "application/json" } });
  try {
    const r = await gh("/actions/workflows/send-email.yml/runs?per_page=1");
    const last = ((await r.json()).workflow_runs || [])[0];
    if (last && Date.now() - new Date(last.created_at).getTime() < 45000)
      return res.status(200).json({ ok: false, message: "An email was just queued. Please wait about a minute before sending another." });
    const d = await gh("/actions/workflows/send-email.yml/dispatches", { method: "POST",
      body: JSON.stringify({ ref: "main", inputs: { family: String(family), stakeholder: b.stakeholder, kind: b.kind, note } }) });
    if (d.status !== 204) return res.status(502).json({ ok: false, message: "GitHub refused the request (" + d.status + ")." });
    return res.status(200).json({ ok: true, message: "Email queued. It reaches the squad inbox in about a minute." });
  } catch (e) {
    return res.status(500).json({ ok: false, message: "Could not reach GitHub." });
  }
};
