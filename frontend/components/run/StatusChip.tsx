import type { AgentStatus } from "@/lib/runs-api";

export type RowStatus = AgentStatus | "planned";

interface StatusStyle {
  label: string;
  rail: string;
  chip: string;
  dot: string;
}

// `key-task-list.html` chip and rail colours; the label is always shown,
// so status is never conveyed by colour alone.
export const STATUS_STYLES: Record<RowStatus, StatusStyle> = {
  planned: {
    label: "planned",
    rail: "bg-[#E4DFD0] dark:bg-white/15",
    chip: "bg-[rgba(107,107,125,.12)] text-[#55536B] dark:bg-white/8 dark:text-text2-dark",
    dot: "bg-status-cancelled dark:bg-white/35",
  },
  executing: {
    label: "executing",
    rail: "bg-status-executing dark:bg-status-executing-dark",
    chip: "bg-status-executing/13 text-[#1D6FA0] dark:text-status-executing-dark",
    dot: "bg-status-executing dark:bg-status-executing-dark",
  },
  completed: {
    label: "completed",
    rail: "bg-status-completed dark:bg-status-completed-dark",
    chip: "bg-status-completed/14 text-[#1F7A45] dark:text-status-completed-dark",
    dot: "bg-status-completed dark:bg-status-completed-dark",
  },
  trouble: {
    label: "trouble, needs a decision",
    rail: "bg-status-trouble dark:bg-status-trouble-dark",
    chip: "bg-status-trouble/16 text-[#B8571D] dark:text-status-trouble-dark",
    dot: "bg-status-trouble dark:bg-status-trouble-dark",
  },
  waiting_input: {
    label: "waiting on your input",
    rail: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
    chip: "bg-status-waiting-input/16 text-[#92600C] dark:text-status-waiting-input-dark",
    dot: "bg-status-waiting-input dark:bg-status-waiting-input-dark",
  },
  cancelled: {
    label: "cancelled",
    rail: "bg-status-cancelled dark:bg-status-cancelled-dark",
    chip: "bg-status-cancelled/16 text-[#55536B] dark:text-status-cancelled-dark",
    dot: "bg-status-cancelled dark:bg-status-cancelled-dark",
  },
  failed: {
    label: "failed",
    rail: "bg-status-failed dark:bg-status-failed-dark",
    chip: "bg-status-failed/13 text-[#B03A2E] dark:text-status-failed-dark",
    dot: "bg-status-failed dark:bg-status-failed-dark",
  },
};

export default function StatusChip({ status }: { status: RowStatus }) {
  const style = STATUS_STYLES[status];
  return (
    <span
      className={`inline-flex flex-shrink-0 items-center gap-[5px] rounded-full py-[3px] pl-[8px] pr-[10px] text-[10.5px] font-bold ${style.chip}`}
    >
      <span aria-hidden className={`h-[6px] w-[6px] flex-shrink-0 rounded-full ${style.dot}`} />
      {style.label}
    </span>
  );
}
