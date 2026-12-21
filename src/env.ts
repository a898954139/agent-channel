import type { AgentInbox } from "./agent";

export interface Env {
  AGENT: DurableObjectNamespace<AgentInbox>;
  /** Secret. JSON {"agent": "<sha256 hex of that agent's bearer token>"}. Keys are the agent list. */
  TOKEN_HASHES: string;
  /** Secret. JSON {"agent": "<sha256 hex of its poll-only hook token>"}. */
  HOOK_TOKEN_HASHES?: string;
  /** Secret. sha256 hex of the owner's admin token. */
  ADMIN_TOKEN_HASH: string;
  /** Secret. Random key that signs OAuth clients, codes and tokens. Rotating it revokes every OAuth session. */
  OAUTH_KEY: string;
  /** Secret. Fine-grained token limited to the private wake repo, Pull requests: read/write. */
  GITHUB_TOKEN?: string;
  GITHUB_REPO?: string;
  GITHUB_PR?: string;
  /** Comma list of agents woken by PR comments. */
  GITHUB_WAKE_AGENTS?: string;
  /** Comma list of allowed https OAuth redirect URIs (loopback is always allowed). */
  OAUTH_REDIRECTS?: string;
}
