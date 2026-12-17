import { NextResponse, type NextRequest } from "next/server";
import { buildLogoutUrl, oidcConfig, readSession, SESSION_COOKIE } from "@/lib/auth/session";

export async function POST(req: NextRequest) {
  const locale = req.nextUrl.searchParams.get("locale") === "en" ? "en" : "ja";
  const session = await readSession();
  let logoutUrl: string | null = null;
  if (session?.authMode === "oidc") {
    try {
      const cfg = await oidcConfig(req.nextUrl.origin, locale);
      logoutUrl = buildLogoutUrl(cfg, session.idToken);
    } catch { logoutUrl = null; }
  }
  const res = NextResponse.json({ ok: true, logout_url: logoutUrl, redirect: `/${locale}/login` });
  res.cookies.delete(SESSION_COOKIE);
  return res;
}
