import { defineRouting } from "next-intl/routing";
export const routing = defineRouting({
  locales: ["en", "ja"],
  defaultLocale: "ja",
  localePrefix: "always",
});
export type AppLocale = (typeof routing.locales)[number];
