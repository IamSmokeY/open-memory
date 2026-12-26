import { Suspense } from "react";
import { ProjectPage } from "@/components/Project";

export default function Page() {
  return (
    <Suspense>
      <ProjectPage />
    </Suspense>
  );
}
