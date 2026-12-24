"use client";

import { useSyncExternalStore } from "react";
import { currentTheme, setTheme, subscribeTheme, THEMES, type Theme } from "@/lib/theme";

const LABELS: Record<Theme, string> = { light: "Light", dark: "Dark", system: "System" };

export default function ThemeToggle() {
  const theme = useSyncExternalStore<Theme>(subscribeTheme, currentTheme, () => "system");
  return (
    <span className="relative inline-flex items-center text-muted">
      <select
        aria-label="Theme"
        value={theme}
        onChange={(event) => setTheme(event.target.value as Theme)}
        className="btn btn-quiet appearance-none bg-canvas pr-7"
      >
        {THEMES.map((value) => (
          <option key={value} value={value}>
            {LABELS[value]}
          </option>
        ))}
      </select>
      <svg
        aria-hidden="true"
        viewBox="0 0 10 6"
        className="pointer-events-none absolute right-2.5 w-2.5 fill-none stroke-current"
      >
        <path d="m1 1 4 4 4-4" strokeWidth="1.25" />
      </svg>
    </span>
  );
}
