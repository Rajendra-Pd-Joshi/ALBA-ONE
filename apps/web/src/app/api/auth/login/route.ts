import { NextResponse, type NextRequest } from "next/server";
import { buildAuthorizationUrl, devAuthEnabled, generatePKCEPair, mockMode, oidcConfig, OIDC_COOKIE, sessionCookieOptions } from "@/lib/auth/session";

export async function GET(req: NextRequest) {
  const locale = req.nextUrl.searchParams.get("locale") === "en" ? "en" : "ja";
  if (mockMode() || devAuthEnabled()) {
    return NextResponse.redirect(new URL(`/${locale}/login`, req.url));
  }
  try {
    const cfg = await oidcConfig(req.nextUrl.origin, locale);
    const { codeVerifier, codeChallenge, state } = generatePKCEPair();
    const res = NextResponse.redirect(buildAuthorizationUrl(cfg, { codeChallenge, state }));
    res.cookies.set(OIDC_COOKIE, JSON.stringify({ codeVerifier, state, locale }), { ...sessionCookieOptions(), maxAge: 600 });
    return res;
  } catch (err) {
    const url = new URL(`/${locale}/login`, req.url);
    url.searchParams.set("error", err instanceof Error ? err.message : "OIDC login unavailable");
    return NextResponse.redirect(url);
  }
}
