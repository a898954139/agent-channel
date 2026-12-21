const enc = new TextEncoder();

export function b64url(bytes: ArrayBuffer | Uint8Array): string {
  const u8 = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let s = "";
  for (const b of u8) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function fromB64url(s: string): Uint8Array {
  const bin = atob(s.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

export async function sha256Hex(text: string): Promise<string> {
  const d = await crypto.subtle.digest("SHA-256", enc.encode(text));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function safeEqual(a: string, b: string): boolean {
  const x = enc.encode(a);
  const y = enc.encode(b);
  // timingSafeEqual needs equal lengths; length itself is not secret here (fixed-size digests).
  return x.length === y.length && crypto.subtle.timingSafeEqual(x, y);
}

async function hmac(key: string, data: string): Promise<string> {
  const k = await crypto.subtle.importKey("raw", enc.encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(await crypto.subtle.sign("HMAC", k, enc.encode(data)));
}

/** Signed, expiring blob: "v1.<payload>.<mac>". `kind` stops one token type being used as another. */
export async function seal(key: string, kind: string, data: Record<string, unknown>, ttlSec: number): Promise<string> {
  const body = b64url(enc.encode(JSON.stringify({ ...data, k: kind, exp: Math.floor(Date.now() / 1000) + ttlSec })));
  return `v1.${body}.${await hmac(key, body)}`;
}

export async function unseal<T = Record<string, any>>(key: string, kind: string, token: unknown): Promise<T | null> {
  if (typeof token !== "string" || token.length > 4096) return null;
  const [v, body, mac] = token.split(".");
  if (v !== "v1" || !body || !mac || !safeEqual(mac, await hmac(key, body))) return null;
  try {
    const data = JSON.parse(new TextDecoder().decode(fromB64url(body)));
    if (data.k !== kind || typeof data.exp !== "number" || data.exp <= Date.now() / 1000) return null;
    return data as T;
  } catch {
    return null;
  }
}
