import { notFound } from "next/navigation";
import { cloudMode } from "@/lib/cloud-mode";
import { LiveExperience } from "./live-experience";

export default function LivePage() {
  if (!cloudMode()) notFound();
  return <LiveExperience />;
}
