import { NextResponse, type NextRequest } from "next/server";
import { devAuthEnabled, encodeSession, mintDevStubToken, SESSION_COOKIE, sessionCookieOptions } from "@/lib/auth/session";

const ROLES = new Set(["viewer", "analyst", "knowledge_steward", "approver", "admin"]);

export async function POST(req: NextRequest) {
  if (!devAuthEnabled()) {
    return NextResponse.json({ detail: "Local dev auth is disabled (requires WEB_AUTH_MODE=dev_stub outside staging/production)" }, { status: 403 });
  }
  const body = (await req.json().catch(() => ({}))) as Record<string, string>;
  const role = ROLES.has(body.role) ? body.role : "analyst";
  const lang = body.lang === "en" ? "en" : "ja";
  const userId = (body.user_id || "dev-user").slice(0, 64);
  const tenantId = (body.tenant_id || "tenant_alba_demo").slice(0, 128);
  const res = NextResponse.json({ ok: true, auth_mode: "dev_stub", role, tenant_id: tenantId, user_id: userId });
  res.cookies.set(SESSION_COOKIE, encodeSession({
    accessToken: mintDevStubToken({ userId, tenantId, role, lang }),
    authMode: "dev_stub",
    expiresAt: Date.now() + 8 * 60 * 60 * 1000,
  }), sessionCookieOptions());
  return res;
}
