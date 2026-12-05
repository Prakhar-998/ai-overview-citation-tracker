// GET /api/data: the LookerData tab as JSON objects keyed by header, only the columns the dashboard reads.
// Reads the Sheet with the tracker's service account (GOOGLE_SERVICE_ACCOUNT_JSON, the key file's JSON,
// and SHEET_ID: Vercel environment variables, never committed). Cached for 5 minutes.
import { createSign } from "node:crypto";

const COLUMNS = ["run", "date", "prompt", "prompt key", "active prompt", "cluster", "answered", "aio with sources",
  "blog cited", "acme or hub cited", "our cited page", "our position", "competitors cited", "check status",
  "set group", "prompt type", "funnel", "brand"];
const TAB = "LookerData";
const SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly";
const TTL_MS = 5 * 60 * 1000;

let cached = null; // {at, rows}: a warm instance answers from memory between CDN refreshes

const b64url = (s) => Buffer.from(s).toString("base64url");

async function accessToken(key) {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iss: key.client_email, scope: SCOPE, aud: key.token_uri || "https://oauth2.googleapis.com/token",
    iat: now, exp: now + 3600 };
  const unsigned = `${b64url(JSON.stringify({ alg: "RS256", typ: "JWT" }))}.${b64url(JSON.stringify(claims))}`;
  const signature = createSign("RSA-SHA256").update(unsigned).sign(key.private_key, "base64url");
  const resp = await fetch(claims.aud, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
      assertion: `${unsigned}.${signature}` }),
  });
  if (!resp.ok) throw new Error(`token request failed: HTTP ${resp.status}`);
  return (await resp.json()).access_token;
}

async function lookerRows() {
  const key = JSON.parse(process.env.GOOGLE_SERVICE_ACCOUNT_JSON || "");
  const sheet = process.env.SHEET_ID;
  if (!sheet) throw new Error("SHEET_ID is not set");
  const url = `https://sheets.googleapis.com/v4/spreadsheets/${encodeURIComponent(sheet)}/values/` +
    `${encodeURIComponent(TAB)}?valueRenderOption=UNFORMATTED_VALUE`;
  const resp = await fetch(url, { headers: { Authorization: `Bearer ${await accessToken(key)}` } });
  if (!resp.ok) throw new Error(`Sheets read failed: HTTP ${resp.status}`);
  const [header = [], ...values] = (await resp.json()).values || [];
  const index = COLUMNS.map((name) => [name, header.indexOf(name)]);
  return values
    .filter((row) => row.some((v) => v !== ""))
    .map((row) => Object.fromEntries(index.map(([name, i]) => [name, i < 0 ? "" : row[i] ?? ""])));
}

export default async function handler(req, res) {
  try {
    if (!cached || Date.now() - cached.at > TTL_MS) cached = { at: Date.now(), rows: await lookerRows() };
    res.setHeader("Cache-Control", "s-maxage=300, stale-while-revalidate=60");
    res.status(200).json(cached.rows);
  } catch (err) {
    console.error("api/data:", err.message); // no key material or Sheet contents in the logs
    res.setHeader("Cache-Control", "no-store");
    res.status(500).json({ error: "could not read LookerData" });
  }
}
