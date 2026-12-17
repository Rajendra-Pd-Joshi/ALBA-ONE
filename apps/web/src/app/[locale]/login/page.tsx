export const dynamic = "force-dynamic";
import { setRequestLocale } from "next-intl/server";
import { LoginClient } from "@/components/app/pages";
import { devAuthEnabled, mockMode } from "@/lib/auth/session";
export default async function Page({ params }: { params: Promise<{ locale: string }> }) {
  setRequestLocale((await params).locale);
  return <LoginClient devAuth={devAuthEnabled()} mock={mockMode()} />;
}
