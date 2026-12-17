import { NextResponse, type NextRequest } from "next/server";
import { encodeSession, oidcConfig, OIDC_COOKIE, SESSION_COOKIE, sessionCookieOptions } from "@/lib/auth/session";

export async function GET(req: NextRequest) {
  const locale = req.nextUrl.searchParams.get("locale") === "en" ? "en" : "ja";
  const fail = (msg: string) => {
    const url = new URL(`/${locale}/login`, req.url);
    url.searchParams.set("error", msg);
    return NextResponse.redirect(url);
  };
  const code = req.nextUrl.searchParams.get("code");
  const state = req.nextUrl.searchParams.get("state");
  const raw = req.cookies.get(OIDC_COOKIE)?.value;
  if (!code || !raw) return fail("Missing authorization code or PKCE state");
  let saved: { codeVerifier: string; state: string };
  try { saved = JSON.parse(raw); } catch { return fail("Invalid PKCE state cookie"); }
  if (!state || state !== saved.state) return fail("OIDC state mismatch");
  try {
    const cfg = await oidcConfig(req.nextUrl.origin, locale);
    const body = new URLSearchParams({
      grant_type: "authorization_code",
      code,
      redirect_uri: cfg.redirectUri,
      client_id: cfg.clientId,
      code_verifier: saved.codeVerifier,
    });
    if (cfg.clientSecret) body.set("client_secret", cfg.clientSecret);
    const tokenRes = await fetch(cfg.tokenEndpoint, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body,
      cache: "no-store",
    });
    if (!tokenRes.ok) return fail(`OIDC token exchange failed: HTTP ${tokenRes.status}`);
    const tokens = (await tokenRes.json()) as Record<string, unknown>;
    if (typeof tokens.access_token !== "string") return fail("OIDC token response missing access_token");
    const expiresIn = typeof tokens.expires_in === "number" ? tokens.expires_in : 3600;
    const res = NextResponse.redirect(new URL(`/${locale}`, req.url));
    res.cookies.set(SESSION_COOKIE, encodeSession({
      accessToken: tokens.access_token,
      refreshToken: typeof tokens.refresh_token === "string" ? tokens.refresh_token : undefined,
      idToken: typeof tokens.id_token === "string" ? tokens.id_token : undefined,
      authMode: "oidc",
      expiresAt: Date.now() + expiresIn * 1000,
    }), sessionCookieOptions());
    res.cookies.delete(OIDC_COOKIE);
    return res;
  } catch (err) {
    return fail(err instanceof Error ? err.message : "OIDC callback failed");
  }
}
