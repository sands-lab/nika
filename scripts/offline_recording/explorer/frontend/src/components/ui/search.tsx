import type { ReactNode } from "react";
import { IconChevron } from "./icons";
import { cx } from "./primitives";

export function escapeRe(s: string) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Splits text into nodes with <mark> for each match; `counter` tracks global match index. */
export function highlight(text: string, re: RegExp | null, counter: { n: number }, current: number): ReactNode {
  if (!re || !text) return text;
  const out: ReactNode[] = [];
  let last = 0;
  re.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    if (m[0].length === 0) {
      re.lastIndex++;
      continue;
    }
    if (m.index > last) out.push(text.slice(last, m.index));
    const idx = counter.n++;
    out.push(
      <mark key={m.index} data-m={idx} className={cx("hl", idx === current && "cur")}>
        {m[0]}
      </mark>,
    );
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/** Match counter with previous/next buttons, shown inside a search box. */
export function MatchNav({ total, cur, setCur }: { total: number; cur: number; setCur: (f: (c: number) => number) => void }) {
  return (
    <div className="flex shrink-0 items-center gap-0.5">
      <span className={cx("mr-1 text-[10px] tabular", total ? "text-fg-2" : "text-fault")}>{total ? `${cur + 1}/${total}` : "0 matches"}</span>
      <button className="rounded p-0.5 text-fg-3 hover:text-fg disabled:opacity-40" disabled={!total} onClick={() => setCur((c) => (c - 1 + total) % total)} title="Previous match">
        <IconChevron size={12} dir="up" />
      </button>
      <button className="rounded p-0.5 text-fg-3 hover:text-fg disabled:opacity-40" disabled={!total} onClick={() => setCur((c) => (c + 1) % total)} title="Next match">
        <IconChevron size={12} dir="down" />
      </button>
    </div>
  );
}
