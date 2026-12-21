"use client";

import { useEffect, useRef, type ReactNode } from "react";

import type { CurrentProject } from "@/lib/projects-api";
import ProjectChooser, { type ChosenOptions } from "./ProjectChooser";

interface ProjectChooserDrawerProps {
  onClose: () => void;
  onChosen: (current: CurrentProject, options?: ChosenOptions) => void;
  problem?: string | null;
  suggestion?: string | null;
  allowFileUrls?: boolean;
}

const FOCUSABLE_SELECTOR = 'button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])';

/**
 * The project chooser opened from the header's Change button (Story 1.5a).
 * Same dialog behaviour as the other drawers: focus trap, Escape, backdrop.
 * Rendered only while open, so each opening loads fresh recent projects.
 */
export default function ProjectChooserDrawer({
  onClose,
  onChosen,
  problem,
  suggestion,
  allowFileUrls,
}: ProjectChooserDrawerProps) {
  return (
    <ProjectDrawer label="Change project" closeLabel="Close project chooser" onClose={onClose}>
      <ProjectChooser onChosen={onChosen} problem={problem} suggestion={suggestion} allowFileUrls={allowFileUrls} />
    </ProjectDrawer>
  );
}

interface ProjectDrawerProps {
  label: string;
  closeLabel: string;
  onClose: () => void;
  children: ReactNode;
}

/** The drawer shell the project chooser and the branch step share. */
export function ProjectDrawer({ label, closeLabel, onClose, children }: ProjectDrawerProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  // In a ref, so the effect below runs once: focus moves in on open and
  // back on close, never on a re-render.
  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const previouslyFocused = document.activeElement as HTMLElement | null;
    const frame = window.requestAnimationFrame(() => {
      dialogRef.current?.querySelector<HTMLElement>(FOCUSABLE_SELECTOR)?.focus();
    });
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab" || !dialogRef.current) return;
      const focusable = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
      if (focusable.length === 0) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(frame);
      window.removeEventListener("keydown", onKeyDown);
      previouslyFocused?.focus();
    };
  }, [onClose]);

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <button
        type="button"
        aria-label={closeLabel}
        tabIndex={-1}
        onClick={onClose}
        className="absolute inset-0 bg-text1/28 dark:bg-black/50"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={label}
        className="relative flex h-full w-full max-w-[560px] flex-col border-l border-black/5 bg-surface shadow-[0_6px_24px_rgba(45,156,219,.10),-8px_0_32px_rgba(26,26,46,.14)] dark:border-white/10 dark:bg-surface-dark"
      >
        <div className="flex justify-end px-space-5 pt-space-4">
          <button
            type="button"
            aria-label={closeLabel}
            onClick={onClose}
            className="flex h-[30px] w-[30px] items-center justify-center rounded-sm border border-black/10 bg-bg text-text2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent focus-visible:outline-offset-2 dark:border-white/10 dark:bg-bg-dark dark:text-text2-dark"
          >
            &times;
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-space-5 pb-space-5">
          {children}
        </div>
      </div>
    </div>
  );
}
