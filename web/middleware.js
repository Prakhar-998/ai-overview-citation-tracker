// Basic-auth password on every route, the page and /api/data alike (the Hobby plan can't password-protect
// production). Any user name; the password is the DASH_PASSWORD Vercel environment variable. Without it,
// nothing is served.
const REALM = 'Basic realm="Acme AI Overview report", charset="UTF-8"';

function sameString(a, b) {
  // compares every character, so the time taken doesn't reveal how much of the password matched
  let diff = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  return diff === 0;
}

export default function middleware(request) {
  const password = process.env.DASH_PASSWORD;
  if (!password) return new Response("DASH_PASSWORD is not set", { status: 500 });
  const [scheme, encoded] = (request.headers.get("authorization") || "").split(" ");
  if (scheme === "Basic" && encoded) {
    try {
      const decoded = atob(encoded);
      if (sameString(decoded.slice(decoded.indexOf(":") + 1), password)) return; // carry on to the route
    } catch {
      // malformed header: ask again
    }
  }
  return new Response("Password required", {
    status: 401,
    headers: { "WWW-Authenticate": REALM, "Cache-Control": "no-store" },
  });
}
