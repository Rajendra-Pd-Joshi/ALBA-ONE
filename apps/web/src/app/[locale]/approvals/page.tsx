import { setRequestLocale } from "next-intl/server";
import { ApprovalsClient } from "@/components/app/pages";
export default async function Page({ params }: { params: Promise<{ locale: string }> }) {
  setRequestLocale((await params).locale);
  return <ApprovalsClient />;
}
