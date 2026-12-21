import { createHash } from "node:crypto";
import { cloudflareTest } from "@cloudflare/vitest-pool-workers";
import { defineConfig } from "vitest/config";

const h = (s: string) => createHash("sha256").update(s).digest("hex");

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: {
        bindings: {
          TOKEN_HASHES: JSON.stringify({ duet: h("duet-token"), muse: h("muse-token") }),
          HOOK_TOKEN_HASHES: JSON.stringify({ muse: h("muse-hook-token") }),
          ADMIN_TOKEN_HASH: h("admin-token"),
          OAUTH_KEY: "test-oauth-key-0123456789abcdef",
          GITHUB_TOKEN: "gh-test",
          GITHUB_REPO: "owner/wake-inbox",
          GITHUB_PR: "1",
        },
      },
    }),
  ],
});
