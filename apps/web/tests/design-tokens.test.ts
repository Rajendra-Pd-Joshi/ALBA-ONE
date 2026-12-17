import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { ALBA_BRAND_COLORS, ALBA_BRAND_FONTS } from "../tailwind.config";
import { assertProductionBuildRejectsMocks } from "../next.config.mjs";
import { computeDiffSegments } from "../src/lib/diff";
import { parseAndValidateSSEFrame } from "../src/lib/api/sse";

const APPROVED_HEX_SET = new Set([
  "#0052FF", "#0B0C0E",
  "#FAFAF8", "#F5F4F0", "#FFFFFF", "#1C1B18", "#6F6A61", "#E7E4DC",
  "#1A1A19", "#111110", "#222221", "#F2F0EA", "#A8A29A", "#333331",
]);
const EXPECTED_LOGO_SHA256 = "5e77186d156577cc589b350f9d1f17a0e58df92596268f14cf83267695223e52";

describe("ALBA ONE Muse-like design tokens (approved 2026-12-17)", () => {
  it("asserts approved light/dark token colours and no unapproved colour", () => {
    expect(ALBA_BRAND_COLORS.brand).toBe("#0052FF");
    expect(ALBA_BRAND_COLORS.light.bg).toBe("#FAFAF8");
    expect(ALBA_BRAND_COLORS.light.sidebar).toBe("#F5F4F0");
    expect(ALBA_BRAND_COLORS.dark.bg).toBe("#1A1A19");
    expect(ALBA_BRAND_COLORS.dark.sidebar).toBe("#111110");
    const collectHex = (obj: unknown): string[] => {
      if (typeof obj === "string") return [obj.toUpperCase()];
      if (obj && typeof obj === "object") return Object.values(obj).flatMap(collectHex);
      return [];
    };
    for (const hex of collectHex(ALBA_BRAND_COLORS)) expect(APPROVED_HEX_SET.has(hex)).toBe(true);
    const tokens = fs.readFileSync(path.resolve(__dirname, "../src/app/design-tokens.css"), "utf8");
    for (const needle of ['[data-theme="dark"]', "--sidebar-bg: #f5f4f0", "--sidebar-bg: #111110",
      "--bubble-user", "--radius-xl", "prefers-reduced-motion", "prefers-color-scheme: dark"]) {
      expect(tokens).toContain(needle);
    }
    const tailwind = fs.readFileSync(path.resolve(__dirname, "../tailwind.config.ts"), "utf8");
    expect(tailwind).not.toContain("never-dark");
    expect(tailwind).toContain("[data-theme='dark']");
  });

  it("theme resolution: light/dark explicit, system follows OS", async () => {
    const { resolveTheme, isThemeMode, THEME_INIT_SCRIPT } = await import("../src/lib/theme");
    expect(resolveTheme("light", true)).toBe("light");
    expect(resolveTheme("dark", false)).toBe("dark");
    expect(resolveTheme("system", true)).toBe("dark");
    expect(resolveTheme("system", false)).toBe("light");
    expect(isThemeMode("system")).toBe(true);
    expect(isThemeMode("blue")).toBe(false);
    expect(THEME_INIT_SCRIPT).toContain("dataset.theme");
    expect(THEME_INIT_SCRIPT).toContain("localStorage");
  });

  it("supplied ALBA ONE logo variants exist as transparent PNGs", () => {
    for (const f of ["alba-one-logo-white.png", "alba-one-logo-black.png", "alba-one-icon-white.png", "favicon.png"]) {
      const bytes = fs.readFileSync(path.resolve(__dirname, `../public/brand/${f}`));
      expect(bytes.subarray(1, 4).toString()).toBe("PNG");
      expect(bytes.length).toBeGreaterThan(1000);
    }
  });

  it("asserts exact ALBACONNECT font families", () => {
    expect(ALBA_BRAND_FONTS.ja[0]).toBe("Zen Kaku Gothic New");
    expect(ALBA_BRAND_FONTS.sans[0]).toBe("Manrope");
    expect(ALBA_BRAND_FONTS.display[0]).toBe("Inter Tight");
  });

  it("verifies committed ALBACONNECT logo SVG hash is unmodified", () => {
    const svgPath = path.resolve(__dirname, "../public/brand/albaconnect-logo.svg");
    const bytes = fs.readFileSync(svgPath);
    const sha = crypto.createHash("sha256").update(bytes).digest("hex");
    expect(sha).toBe(EXPECTED_LOGO_SHA256);
  });

  it("fails production build when NEXT_PUBLIC_USE_MOCKS=true", () => {
    expect(() =>
      assertProductionBuildRejectsMocks({
        NODE_ENV: "production",
        NEXT_PUBLIC_USE_MOCKS: "true",
      } as unknown as NodeJS.ProcessEnv)
    ).toThrow(/NEXT_PUBLIC_USE_MOCKS=true is forbidden/);
  });

  it("computes character-level diff for Japanese and word-level diff for English", () => {
    const jaSegs = computeDiffSegments("東京港B3着岸", "東京港B4優先着岸", "ja");
    expect(jaSegs.some((s) => s.type === "removed" && s.text === "3")).toBe(true);
    expect(jaSegs.some((s) => s.type === "added" && s.text === "4優先")).toBe(true);

    const enSegs = computeDiffSegments("berth B3 ready", "berth B4 ready", "en");
    expect(enSegs.some((s) => s.type === "removed" && s.text === "B3")).toBe(true);
    expect(enSegs.some((s) => s.type === "added" && s.text === "B4")).toBe(true);
  });

  it("deduplicates SSE events by event_id and ignores unknown event types without crashing", () => {
    const seen = new Set<string>();
    const validRaw = JSON.stringify({
      schema_version: "1.0",
      event_id: "ev_sse_1",
      decision_id: "dec_1",
      event_type: "state_changed",
      state: "approved",
      timestamp: "2026-10-24T00:00:00Z",
    });
    expect(parseAndValidateSSEFrame(validRaw, seen)).not.toBeNull();
    expect(parseAndValidateSSEFrame(validRaw, seen)).toBeNull(); // duplicate ignored

    const unknownRaw = JSON.stringify({
      schema_version: "1.0",
      event_id: "ev_sse_2",
      decision_id: "dec_1",
      event_type: "future_unknown_type",
    });
    expect(parseAndValidateSSEFrame(unknownRaw, seen)).toBeNull();
  });
});
