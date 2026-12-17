import { NextResponse } from "next/server";
import { mockMode, readSession } from "@/lib/auth/session";

export async function GET() {
  if (mockMode()) {
    return NextResponse.json({
      authenticated: true, auth_mode: "mock_demo", tenant_id: "tenant_demo_mock",
      tenant_name: "Demo tenant (mock)", user_id: "demo-user", role: "admin", language: "ja",
      permissions: ["decisions:read","decisions:create","decisions:approve","kb:read","kb:write","kb:writeback","outcomes:read","outcomes:review","tools:invoke_readonly","evals:run"],
    });
  }
  const session = await readSession();
  if (!session) return NextResponse.json({ authenticated: false, auth_mode: "none", permissions: [] }, { status: 401 });
  const base = (process.env.FASTAPI_INTERNAL_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
  try {
    const res = await fetch(`${base}/api/v1/me`, {
      headers: { Authorization: `Bearer ${session.accessToken}`, Accept: "application/json" },
      cache: "no-store",
    });
    if (!res.ok) return NextResponse.json({ authenticated: false, auth_mode: session.authMode, permissions: [] }, { status: res.status === 403 ? 403 : 401 });
    const me = (await res.json()) as Record<string, unknown>;
    return NextResponse.json({ authenticated: true, ...me });
  } catch {
    return NextResponse.json({ authenticated: false, auth_mode: session.authMode, permissions: [], detail: "Backend unreachable" }, { status: 502 });
  }
}
