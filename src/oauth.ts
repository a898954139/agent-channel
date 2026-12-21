// Stateless OAuth 2.1 (PKCE, public clients) for MCP hosts such as Claude.
// Clients, codes and tokens are HMAC-sealed with OAUTH_KEY; nothing is stored.
// Each grant carries a prefix of the agent's token hash, so rotating that agent's token revokes its sessions.
// shortcut: codes are not single-use within their 90 s life (PKCE still binds them); refresh tokens are not rotated-once.
// Upgrade to a DO-backed store if a host leaks codes or revocation per session is needed.
import { b64url, safeEqual, seal, sha256Hex, unseal } from "./crypto";
import type { Env } from "./env";
import { agentNames } from "./mcp";

const ACCESS_TTL = 3600;
const REFRESH_TTL = 30 * 86400;
const json = (body: unknown, status = 200, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Cache-Control": "no-store", ...headers },
  });
const esc = (s: string) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

function loopback(uri: string) {
  const m = /^http:\/\/(?:127\.0\.0\.1|localhost):(\d{4,5})\/[\w/.-]*$/.exec(uri);
  return !!m && +m[1] >= 1024 && +m[1] <= 65535;
}

function redirectAllowed(env: Env, uri: unknown): uri is string {
  if (typeof uri !== "string" || uri.length > 512 || uri.includes("#")) return false;
  const allowed = (env.OAUTH_REDIRECTS ?? "").split(",").map((s) => s.trim()).filter(Boolean);
  return allowed.includes(uri) || loopback(uri);
}

/** Bearer → agent name, for a raw agent token or an OAuth access token. */
export async function authenticate(env: Env, token: string | null): Promise<string | null> {
  if (!token) return null;
  const hashes = agentNames(env);
  if (token.startsWith("v1.")) {
    const t = await unseal(env.OAUTH_KEY, "access", token);
    return t && hashes[t.a]?.slice(0, 16) === t.h ? t.a : null;
  }
  const h = await sha256Hex(token);
  for (const [agent, expected] of Object.entries(hashes)) if (safeEqual(h, expected)) return agent;
  return null;
}

export function challenge(origin: string) {
  return json({ error: "unauthorized" }, 401, {
    "WWW-Authenticate": `Bearer resource_metadata="${origin}/.well-known/oauth-protected-resource/mcp"`,
  });
}

async function issue(env: Env, agent: string, h: string, client: string) {
  return json({
    access_token: await seal(env.OAUTH_KEY, "access", { a: agent, h }, ACCESS_TTL),
    refresh_token: await seal(env.OAUTH_KEY, "refresh", { a: agent, h, c: client }, REFRESH_TTL),
    token_type: "Bearer",
    expires_in: ACCESS_TTL,
    scope: "channel",
  });
}

/** formAction: extra origin the consent form may redirect to; Chromium applies form-action to the post-submit redirect. */
function page(body: string, status = 200, formAction = "") {
  return new Response(
    `<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width">` +
      `<title>Agent Channel 授權</title><style>body{font:18px/1.6 system-ui;max-width:32em;margin:10vh auto;padding:1em}` +
      `input,button{padding:.6em;font:inherit}input{width:90%}</style>${body}</html>`,
    {
      status,
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "Content-Security-Policy": `default-src 'none'; style-src 'unsafe-inline'; form-action 'self' ${formAction}; frame-ancestors 'none'`,
        "Referrer-Policy": "no-referrer",
      },
    },
  );
}

export async function handleOAuth(req: Request, env: Env, url: URL): Promise<Response | null> {
  const origin = url.origin;
  const path = url.pathname;
  const resource = origin + "/mcp";

  if (req.method === "GET" && path.startsWith("/.well-known/oauth-protected-resource")) {
    return json({ resource, authorization_servers: [origin], scopes_supported: ["channel"], bearer_methods_supported: ["header"] });
  }
  if (req.method === "GET" && path === "/.well-known/oauth-authorization-server") {
    return json({
      issuer: origin,
      authorization_endpoint: origin + "/oauth/authorize",
      token_endpoint: origin + "/oauth/token",
      registration_endpoint: origin + "/oauth/register",
      response_types_supported: ["code"],
      grant_types_supported: ["authorization_code", "refresh_token"],
      code_challenge_methods_supported: ["S256"],
      token_endpoint_auth_methods_supported: ["none"],
      scopes_supported: ["channel"],
    });
  }
  if (!path.startsWith("/oauth/")) return null;

  try {
    if (req.method === "POST" && path === "/oauth/register") {
      const body: any = await req.json();
      const uris = body?.redirect_uris;
      if (!Array.isArray(uris) || uris.length < 1 || uris.length > 8 || !uris.every((u) => redirectAllowed(env, u))) {
        return json({ error: "invalid_redirect_uri" }, 400);
      }
      const client_id = await seal(env.OAUTH_KEY, "client", { r: uris }, 365 * 86400);
      if (client_id.length > 4096) return json({ error: "invalid_client_metadata" }, 400); // unseal's limit
      return json(
        {
          client_id,
          redirect_uris: uris,
          token_endpoint_auth_method: "none",
          grant_types: ["authorization_code", "refresh_token"],
          response_types: ["code"],
        },
        201,
      );
    }

    if (req.method === "GET" && path === "/oauth/authorize") {
      const q = Object.fromEntries(url.searchParams);
      const client = await unseal(env.OAUTH_KEY, "client", q.client_id);
      if (!client || !client.r.includes(q.redirect_uri) || !redirectAllowed(env, q.redirect_uri)) {
        return page("<h1>無效的連線請求</h1>", 400);
      }
      if (q.response_type !== "code" || q.code_challenge_method !== "S256" || !/^[A-Za-z0-9_-]{43}$/.test(q.code_challenge ?? "")) {
        return page("<h1>無效的連線請求</h1>", 400);
      }
      if (q.resource && q.resource !== resource) return page("<h1>無效的資源</h1>", 400);
      const pending = await seal(
        env.OAUTH_KEY,
        "authz",
        { c: q.client_id, r: q.redirect_uri, ch: q.code_challenge, s: q.state ?? "" },
        600,
      );
      return page(
        `<h1>連接 Agent Channel</h1><p>授權這個應用程式以某個代理身分收發訊息，最長 30 天。</p>` +
          `<small>回傳至 ${esc(q.redirect_uri)}</small>` +
          `<form method="post" action="/oauth/authorize"><input type="hidden" name="req" value="${esc(pending)}">` +
          `<p><label>代理金鑰 <input type="password" name="credential" required autocomplete="off"></label></p>` +
          `<button>同意並連接</button> <button name="deny" value="1" formnovalidate>取消</button></form>`,
        200,
        new URL(q.redirect_uri).origin,
      );
    }

    if (req.method !== "POST" || !(req.headers.get("content-type") ?? "").startsWith("application/x-www-form-urlencoded")) {
      return json({ error: "invalid_request" }, 400);
    }
    const q = Object.fromEntries(await req.formData()) as Record<string, string>;

    if (path === "/oauth/authorize") {
      const p = await unseal(env.OAUTH_KEY, "authz", q.req);
      if (!p) return page("<h1>授權頁已過期</h1><p>請回到原應用程式重新連接。</p>", 400);
      const back = new URL(p.r);
      back.searchParams.set("iss", origin);
      if (p.s) back.searchParams.set("state", p.s);
      const agent = q.deny ? null : await authenticate(env, q.credential?.startsWith("v1.") ? null : q.credential ?? null);
      if (!agent) {
        if (!q.deny) return page("<h1>金鑰不正確</h1><p>請回上一頁重試。</p>", 403);
        back.searchParams.set("error", "access_denied");
      } else {
        const h = agentNames(env)[agent].slice(0, 16);
        back.searchParams.set("code", await seal(env.OAUTH_KEY, "code", { a: agent, h, c: p.c, r: p.r, ch: p.ch }, 90));
      }
      return Response.redirect(back.toString(), 303);
    }

    if (path === "/oauth/token") {
      const hashes = agentNames(env);
      if (q.grant_type === "authorization_code") {
        const code = await unseal(env.OAUTH_KEY, "code", q.code);
        const verifier = q.code_verifier ?? "";
        if (!code || code.c !== q.client_id || (q.redirect_uri && q.redirect_uri !== code.r) || !/^[A-Za-z0-9._~-]{43,128}$/.test(verifier)) {
          return json({ error: "invalid_grant" }, 400);
        }
        const proof = b64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
        if (!safeEqual(proof, code.ch) || hashes[code.a]?.slice(0, 16) !== code.h) return json({ error: "invalid_grant" }, 400);
        return issue(env, code.a, code.h, code.c);
      }
      if (q.grant_type === "refresh_token") {
        const t = await unseal(env.OAUTH_KEY, "refresh", q.refresh_token);
        if (!t || t.c !== q.client_id || hashes[t.a]?.slice(0, 16) !== t.h) return json({ error: "invalid_grant" }, 400);
        return issue(env, t.a, t.h, t.c);
      }
      return json({ error: "unsupported_grant_type" }, 400);
    }
  } catch {
    return json({ error: "invalid_request" }, 400);
  }
  return json({ error: "not_found" }, 404);
}
