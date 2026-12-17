/**
 * Server-side session for the web app (Step 9).
 *
 * Tokens live ONLY in a signed httpOnly cookie (`alba_session`); browser
 * JavaScript never sees them. Production/staging require SESSION_SECRET
 * and OIDC config; local dev auth (WEB_AUTH_MODE=dev_stub + APP_ENV
 * development/test) mints the same unsigned stub JWT the backend accepts
 * only when AUTH_STUB_ENABLED=true — labelled everywhere, refused in
 * staging/production.
 */
import crypto from "node:crypto";
import { cookies } from "next/headers";
import { buildAuthorizationUrl, buildLogoutUrl, generatePKCEPair, type OIDCSessionConfig } from "./oidc-session";

export const SESSION_COOKIE = "alba_session";
export const OIDC_COOKIE = "alba_oidc";

export interface SessionPayload {
  accessToken: string;
  refreshToken?: string;
  idToken?: string;
  authMode: "oidc" | "dev_stub";
  expiresAt: number;
}

export function appEnv(): string {
  return (process.env.APP_ENV || "production").trim().toLowerCase();
}
export function isProdLike(): boolean {
  return appEnv() === "production" || appEnv() === "staging";
}
export function devAuthEnabled(): boolean {
  return process.env.WEB_AUTH_MODE === "dev_stub" && !isProdLike();
}
export function mockMode(): boolean {
  return process.env.NEXT_PUBLIC_USE_MOCKS === "true";
}

function secret(): string {
  const s = process.env.SESSION_SECRET || "";
  if (s) return s;
  if (isProdLike()) throw new Error("SESSION_SECRET is required in staging/production");
  return "alba-one-local-dev-session-secret-labelled";
}

function sign(data: string): string {
  return crypto.createHmac("sha256", secret()).update(data).digest("base64url");
}

export function encodeSession(payload: SessionPayload): string {
  const body = Buffer.from(JSON.stringify(payload)).toString("base64url");
  return `${body}.${sign(body)}`;
}

export function decodeSession(raw: string | undefined): SessionPayload | null {
  if (!raw) return null;
  const [body, sig] = raw.split(".");
  if (!body || !sig) return null;
  try {
    const expected = sign(body);
    if (sig.length !== expected.length || !crypto.timingSafeEqual(Buffer.from(sig), Buffer.from(expected))) return null;
    const payload = JSON.parse(Buffer.from(body, "base64url").toString("utf8")) as SessionPayload;
    if (!payload.accessToken || payload.expiresAt < Date.now()) return null;
    if (payload.authMode === "dev_stub" && isProdLike()) return null;
    return payload;
  } catch {
    return null;
  }
}

export async function readSession(): Promise<SessionPayload | null> {
  const store = await cookies();
  return decodeSession(store.get(SESSION_COOKIE)?.value);
}

export function sessionCookieOptions() {
  return {
    httpOnly: true,
    secure: isProdLike(),
    sameSite: "lax" as const,
    path: "/",
    maxAge: 60 * 60 * 8,
  };
}

/** Unsigned stub JWT in the exact shape backend AUTH_STUB decodes. */
export function mintDevStubToken(input: { userId: string; tenantId: string; role: string; lang: string }): string {
  const payload = { sub: input.userId, tenant_id: input.tenantId, role: input.role, lang: input.lang };
  return `x.${Buffer.from(JSON.stringify(payload)).toString("base64url")}.sig`;
}

async function discover(issuer: string): Promise<Record<string, string>> {
  const res = await fetch(`${issuer.replace(/\/$/, "")}/.well-known/openid-configuration`, { cache: "no-store" });
  if (!res.ok) throw new Error(`OIDC discovery failed: HTTP ${res.status}`);
  return (await res.json()) as Record<string, string>;
}

export async function oidcConfig(origin: string, locale: string): Promise<OIDCSessionConfig> {
  const issuer = process.env.OIDC_ISSUER || "";
  const clientId = process.env.WEB_OIDC_CLIENT_ID || process.env.OIDC_CLIENT_ID || "";
  const clientSecret = process.env.WEB_OIDC_CLIENT_SECRET || process.env.OIDC_CLIENT_SECRET || "";
  if (!issuer || !clientId) throw new Error("OIDC_ISSUER and WEB_OIDC_CLIENT_ID are required for OIDC login");
  let authorizationEndpoint = process.env.OIDC_AUTHORIZATION_ENDPOINT || "";
  let tokenEndpoint = process.env.OIDC_TOKEN_ENDPOINT || "";
  let endSessionEndpoint = process.env.OIDC_END_SESSION_ENDPOINT || undefined;
  if (!authorizationEndpoint || !tokenEndpoint) {
    const doc = await discover(issuer);
    authorizationEndpoint ||= doc.authorization_endpoint;
    tokenEndpoint ||= doc.token_endpoint;
    endSessionEndpoint ||= doc.end_session_endpoint;
  }
  const base = (process.env.WEB_BASE_URL || origin).replace(/\/$/, "");
  return {
    issuer,
    authorizationEndpoint,
    tokenEndpoint,
    endSessionEndpoint,
    clientId,
    clientSecret,
    redirectUri: `${base}/api/auth/callback?locale=${locale}`,
    postLogoutRedirectUri: `${base}/${locale}/login`,
    scopes: (process.env.OIDC_SCOPES || "openid profile email").split(/\s+/).filter(Boolean),
  };
}

export { buildAuthorizationUrl, buildLogoutUrl, generatePKCEPair };
