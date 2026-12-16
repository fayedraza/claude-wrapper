import type { TaskType } from "@/lib/meta-planner-api";

/** The kind of work an agent does. Nothing for agents planned before task
 * types existed. */
export default function TaskTypeLabel({ type }: { type?: TaskType | null }) {
  return type ? <span className="font-bold capitalize text-text1 dark:text-text1-dark">{type}</span> : null;
}
