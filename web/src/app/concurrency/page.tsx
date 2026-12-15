import { notFound } from "next/navigation";
import { ConcurrencyManager } from "@/components/concurrency-manager";
import { cloudMode } from "@/lib/cloud-mode";

export default async function ConcurrencyPage({searchParams}: {searchParams: Promise<{key?: string}>}) {
  if (!cloudMode()) notFound();
  return <ConcurrencyManager initialKey={(await searchParams).key || ""}/>;
}
