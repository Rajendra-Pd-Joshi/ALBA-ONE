/**
 * Fixed proxy contract (Step 9): browser calls /api/proxy/v1/... and this
 * route forwards to FASTAPI_INTERNAL_URL + /api/v1/... with the session
 * token from the httpOnly cookie. No session -> 401 (except explicit
 * mock demo mode, which never reaches here). SSE bodies stream through.
 */
import { NextResponse, type NextRequest } from "next/server";
import { mockMode, readSession } from "@/lib/auth/session";

async function handler(req: NextRequest, ctx: { params: Promise<{ path: string[] }> }) {
  const { path } = await ctx.params;
  if (!path?.length || path.some((p) => p === ".." || p.includes("/") || p.includes("\\"))) {
    return NextResponse.json({ detail: "Invalid proxy path" }, { status: 400 });
  }
  const session = await readSession();
  if (!session && !mockMode()) {
    return NextResponse.json({ detail: { message_en: "Sign in required", message_ja: "ログインが必要です" } }, { status: 401 });
  }
  const base = (process.env.FASTAPI_INTERNAL_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
  const target = `${base}/api/${path.map(encodeURIComponent).join("/")}${req.nextUrl.search}`;
  const headers: Record<string, string> = { Accept: req.headers.get("accept") || "application/json" };
  if (session) headers.Authorization = `Bearer ${session.accessToken}`;
  for (const name of ["content-type", "idempotency-key", "last-event-id", "x-trace-id"]) {
    const v = req.headers.get(name);
    if (v) headers[name] = v;
  }
  const hasBody = !["GET", "HEAD"].includes(req.method);
  const upstream = await fetch(target, {
    method: req.method,
    headers,
    body: hasBody ? await req.text() : undefined,
    cache: "no-store",
  }).catch(() => null);
  if (!upstream) {
    return NextResponse.json({ detail: { message_en: "Backend unreachable", message_ja: "バックエンドに接続できません" } }, { status: 502 });
  }
  const outHeaders = new Headers();
  for (const name of ["content-type", "cache-control", "x-trace-id", "x-request-id"]) {
    const v = upstream.headers.get(name);
    if (v) outHeaders.set(name, v);
  }
  return new NextResponse(upstream.body, { status: upstream.status, headers: outHeaders });
}

export const GET = handler;
export const POST = handler;
export const PUT = handler;
export const PATCH = handler;
export const DELETE = handler;
