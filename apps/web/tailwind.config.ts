import type { Config } from "tailwindcss";

/**
 * ALBA ONE — Muse-like UI theme (user-approved override, 2026-12-17).
 * Rajendra approved the Step 2 design tokens exactly ("Approve tokens,
 * apply UI restyle"), replacing the previous light-only ALBACONNECT brand
 * rule for the web app. Tokens live in src/app/design-tokens.css
 * (estimated Muse-like reconstruction, not extracted source); this config
 * only maps Tailwind names onto those CSS variables.
 * Fonts kept: Zen Kaku Gothic New (Japanese), Manrope (Latin/numerals),
 * Inter Tight (large English headings). #0052FF remains a small accent.
 */
export const ALBA_BRAND_COLORS = {
  brand: "#0052FF",
  ink: "#0B0C0E",
  light: { bg: "#FAFAF8", sidebar: "#F5F4F0", card: "#FFFFFF", text: "#1C1B18", muted: "#6F6A61", border: "#E7E4DC" },
  dark: { bg: "#1A1A19", sidebar: "#111110", card: "#222221", text: "#F2F0EA", muted: "#A8A29A", border: "#333331" },
} as const;

export const ALBA_BRAND_FONTS = {
  ja: ["Zen Kaku Gothic New", "sans-serif"],
  sans: ["Manrope", "Zen Kaku Gothic New", "sans-serif"],
  display: ["Inter Tight", "Manrope", "Zen Kaku Gothic New", "sans-serif"],
  mono: ["ui-monospace", "SF Mono", "Menlo", "Consolas", "monospace"],
} as const;

const config: Config = {
  darkMode: ["class", "[data-theme='dark']"],
  content: ["./src/**/*.{ts,tsx}"],
  theme: {
    colors: {
      transparent: "transparent",
      current: "currentColor",
      bg: "var(--bg)",
      elevated: "var(--bg-elevated)",
      sidebar: "var(--sidebar-bg)",
      card: "var(--card-bg)",
      bubble: "var(--bubble-user)",
      line: "var(--border)",
      "line-strong": "var(--border-strong)",
      ink: "var(--text)",
      muted: "var(--text-muted)",
      faint: "var(--text-faint)",
      hoverbg: "var(--hover)",
      activebg: "var(--active)",
      primarybg: "var(--primary-bg)",
      primarytext: "var(--primary-text)",
      primaryhover: "var(--primary-hover)",
      brand: "var(--brand-text)",
      success: "var(--success)",
      warning: "var(--warning)",
      error: "var(--error)",
      "success-bg": "var(--success-bg)",
      "warning-bg": "var(--warning-bg)",
      "error-bg": "var(--error-bg)",
      white: "#FFFFFF",
      black: "#000000",
    },
    fontFamily: {
      ja: [...ALBA_BRAND_FONTS.ja],
      sans: [...ALBA_BRAND_FONTS.sans],
      display: [...ALBA_BRAND_FONTS.display],
      mono: [...ALBA_BRAND_FONTS.mono],
    },
    extend: {
      borderRadius: {
        sm: "var(--radius-sm)",
        md: "var(--radius-md)",
        lg: "var(--radius-lg)",
        xl: "var(--radius-xl)",
      },
      boxShadow: {
        none: "none",
        card: "var(--shadow-card)",
        popover: "var(--shadow-popover)",
        composer: "var(--shadow-composer)",
        hairline: "0 1px 0 0 var(--border)",
      },
      transitionDuration: { fast: "140ms", base: "200ms", slow: "260ms" },
      maxWidth: { chat: "var(--content-chat)", wide: "var(--content-wide)" },
    },
  },
  plugins: [],
};

export default config;
