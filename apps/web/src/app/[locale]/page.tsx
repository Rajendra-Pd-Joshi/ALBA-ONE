import { setRequestLocale } from "next-intl/server";
import { WorkspaceClient } from "@/components/app/pages";
export default async function WorkspacePage({ params }: { params: Promise<{ locale: string }> }) {
  const { locale } = await params;
  setRequestLocale(locale);
  return <WorkspaceClient />;
}
