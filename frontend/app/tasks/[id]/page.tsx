import { Suspense } from "react";
import { Loading } from "@/components/Notice";
import TaskView from "./TaskView";

// The id is only known per request, so it is read inside a Suspense boundary.
export default function TaskPage({ params }: PageProps<"/tasks/[id]">) {
  return (
    <Suspense fallback={<Loading>Loading task…</Loading>}>
      {params.then(({ id }) => (
        <TaskView key={id} id={id} />
      ))}
    </Suspense>
  );
}
