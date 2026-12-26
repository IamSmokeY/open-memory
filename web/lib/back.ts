"use client";

import { useCallback, useEffect, useState } from "react";

// Things that open over the page (the chart, the wide panel, a memory in the graph) each put a
// mark in the address, so the browser's Back closes them and Forward opens them again.

/** The marks this visit added itself, newest last: closing one of these steps back instead of leaving a dead entry. */
const mine: string[] = [];

const read = (name: string) => new URLSearchParams(window.location.search).get(name);

function address(name: string, value: string | null) {
  const url = new URL(window.location.href);
  if (value === null) url.searchParams.delete(name);
  else url.searchParams.set(name, value);
  return url.pathname + url.search + url.hash;
}

/** A value kept in the address under `name`. Setting it adds a step to the browser's history;
 * clearing it steps back when that step is the latest one, and Back or Forward change it too. */
export function useBack(name: string): [string | null, (next: string | null) => void] {
  const [value, setValue] = useState<string | null>(null);

  useEffect(() => {
    const sync = () => {
      const now = read(name);
      if (now === null) for (let i = mine.lastIndexOf(name); i >= 0; i = mine.lastIndexOf(name)) mine.splice(i, 1);
      setValue(now);
    };
    sync();
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, [name]);

  const set = useCallback(
    (next: string | null) => {
      const now = read(name);
      setValue(next);
      if (next === now) return;
      if (next !== null) {
        window.history.pushState(null, "", address(name, next));
        mine.push(name);
      } else if (mine[mine.length - 1] === name && mine.indexOf(name) === mine.length - 1) {
        mine.pop();
        window.history.back();
      } else {
        for (let i = mine.lastIndexOf(name); i >= 0; i = mine.lastIndexOf(name)) mine.splice(i, 1);
        window.history.replaceState(null, "", address(name, null));
      }
    },
    [name],
  );

  return [value, set];
}
