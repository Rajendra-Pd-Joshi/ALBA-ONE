export type ThemeMode = "light" | "dark" | "system";
export type ResolvedTheme = "light" | "dark";
export const THEME_STORAGE_KEY = "alba-one-theme";

export function isThemeMode(v: unknown): v is ThemeMode {
  return v === "light" || v === "dark" || v === "system";
}
export function resolveTheme(mode: ThemeMode, systemPrefersDark: boolean): ResolvedTheme {
  if (mode === "system") return systemPrefersDark ? "dark" : "light";
  return mode;
}
/** Inline no-flash script: runs before paint, reads cookie/localStorage. */
export const THEME_INIT_SCRIPT = `(function(){try{var m=null;var c=document.cookie.match(/(?:^|; )alba-one-theme=([^;]+)/);if(c)m=decodeURIComponent(c[1]);if(!m)m=localStorage.getItem("alba-one-theme");if(m!=="light"&&m!=="dark"&&m!=="system")m="system";var d=m==="dark"||(m==="system"&&window.matchMedia("(prefers-color-scheme: dark)").matches);document.documentElement.dataset.theme=d?"dark":"light";document.documentElement.dataset.themeMode=m;}catch(e){document.documentElement.dataset.theme="light";document.documentElement.dataset.themeMode="system";}})();`;

export function applyThemeMode(mode: ThemeMode): ResolvedTheme {
  const resolved = resolveTheme(mode, window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.dataset.theme = resolved;
  document.documentElement.dataset.themeMode = mode;
  try { localStorage.setItem(THEME_STORAGE_KEY, mode); } catch { /* private mode */ }
  document.cookie = `${THEME_STORAGE_KEY}=${mode}; path=/; max-age=31536000; samesite=lax`;
  return resolved;
}
export function currentThemeMode(): ThemeMode {
  const m = document.documentElement.dataset.themeMode;
  return isThemeMode(m) ? m : "system";
}
