import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { decodeSession, encodeSession, mintDevStubToken } from "../src/lib/auth/session";
import en from "../messages/en.json";
import ja from "../messages/ja.json";

function keys(obj: unknown, prefix = ""): string[] {
  if (!obj || typeof obj !== "object") return [prefix];
  return Object.entries(obj as Record<string, unknown>).flatMap(([k, v]) => keys(v, prefix ? `${prefix}.${k}` : k));
}

describe("Step 9 frontend contracts", () => {
  it("EN/JP message catalogues have identical keys", () => {
    expect(keys(en).sort()).toEqual(keys(ja).sort());
    expect(Object.keys(en.app).length).toBeGreaterThan(100);
  });

  it("session cookie is signed, expires, and rejects tampering", () => {
    process.env.APP_ENV = "test";
    const raw = encodeSession({ accessToken: "tok", authMode: "oidc", expiresAt: Date.now() + 60_000 });
    expect(decodeSession(raw)?.accessToken).toBe("tok");
    expect(decodeSession(raw.replace(/.$/, "x"))).toBeNull();
    const expired = encodeSession({ accessToken: "tok", authMode: "oidc", expiresAt: Date.now() - 1 });
    expect(decodeSession(expired)).toBeNull();
  });

  it("dev stub token matches backend AUTH_STUB claim shape", () => {
    const token = mintDevStubToken({ userId: "u1", tenantId: "tenant_alba_demo", role: "approver", lang: "en" });
    const payload = JSON.parse(Buffer.from(token.split(".")[1], "base64url").toString());
    expect(payload).toMatchObject({ sub: "u1", tenant_id: "tenant_alba_demo", role: "approver" });
  });

  it("normal pages do not seed from mocks; mock banner is explicit", () => {
    const appDir = path.resolve(__dirname, "../src/components/app");
    const pageDir = path.resolve(__dirname, "../src/app/[locale]");
    const readAll = (dir: string): string => fs.readdirSync(dir, { recursive: true })
      .filter((f) => String(f).endsWith(".tsx"))
      .map((f) => fs.readFileSync(path.join(dir, String(f)), "utf8")).join("\n");
    expect(readAll(appDir)).not.toContain("MOCK_DECISIONS");
    expect(readAll(pageDir)).not.toContain("MOCK_");
    expect(readAll(pageDir)).toContain("mock-data-banner");
  });

  it("generated OpenAPI types include Step 9 endpoints", () => {
    const schema = fs.readFileSync(path.resolve(__dirname, "../src/lib/api/schema.d.ts"), "utf8");
    for (const p of ["/api/v1/me", "/api/v1/outcomes", "/api/v1/memory", "/api/v1/decisions/{decision_id}/events"]) {
      expect(schema).toContain(p);
    }
  });
});
