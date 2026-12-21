import { safeEqual, sha256Hex } from "./crypto";
import type { Env } from "./env";
import { agentNames, handleRpc } from "./mcp";
import { authenticate, challenge, handleOAuth } from "./oauth";

export { AgentInbox } from "./agent";

const MAX_BODY = 64 * 1024;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" } });

function bearer(req: Request): string | null {
  const h = req.headers.get("authorization") ?? "";
  return h.toLowerCase().startsWith("bearer ") ? h.slice(7).trim() : null;
}

async function readJson(req: Request): Promise<unknown> {
  if (Number(req.headers.get("content-length") ?? 0) > MAX_BODY) throw new Error("too large");
  const text = await req.text();
  if (new TextEncoder().encode(text).length > MAX_BODY) throw new Error("too large");
  return JSON.parse(text);
}

export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    const url = new URL(req.url);
    const path = url.pathname;

    if (path === "/mcp") {
      if (req.method !== "POST") return json({ error: "method not allowed" }, 405);
      const agent = await authenticate(env, bearer(req));
      if (!agent) return challenge(url.origin);
      let payload: unknown;
      try {
        payload = await readJson(req);
      } catch {
        return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } }, 400);
      }
      const out = await handleRpc(env, agent, payload as any);
      return out ? json(out) : new Response(null, { status: 202 });
    }

    // Poll-only hook: answers "idle" or an opaque batch digest. Never returns message content.
    const hook = /^\/hook\/([a-z0-9][a-z0-9_-]{0,31})$/.exec(path);
    if (hook && req.method === "POST") {
      const agent = hook[1];
      const hooks = JSON.parse(env.HOOK_TOKEN_HASHES ?? "{}");
      const expected = Object.hasOwn(hooks, agent) ? hooks[agent] : undefined;
      const token = bearer(req);
      if (!expected || !token || !safeEqual(await sha256Hex(token), expected)) return json({ error: "unauthorized" }, 401);
      const batch = await env.AGENT.get(env.AGENT.idFromName(agent)).hookBatch(expected);
      return json({ result: { batch } });
    }

    if (path === "/admin/status" && req.method === "GET") {
      const token = bearer(req);
      if (!token || !safeEqual(await sha256Hex(token), env.ADMIN_TOKEN_HASH)) return json({ error: "unauthorized" }, 401);
      const agents = Object.keys(agentNames(env));
      const rows = await Promise.all(agents.map((a) => env.AGENT.get(env.AGENT.idFromName(a)).summary()));
      return json({ agents: Object.fromEntries(agents.map((a, i) => [a, rows[i]])) });
    }

    return (await handleOAuth(req, env, url)) ?? json({ error: "not found" }, 404);
  },

  async scheduled(_event: ScheduledController, env: Env): Promise<void> {
    await Promise.all(Object.keys(agentNames(env)).map((a) => env.AGENT.get(env.AGENT.idFromName(a)).cleanup()));
  },
} satisfies ExportedHandler<Env>;
