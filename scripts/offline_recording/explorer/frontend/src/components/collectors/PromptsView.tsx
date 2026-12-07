import { useEffect, useMemo, useRef, useState } from "react";
import { api } from "../../api";
import { fmtInt } from "../../format";
import { useAsync, useDebounced } from "../../hooks";
import { useStore } from "../../store";
import type { PromptBudget } from "../../types";
import { ErrorState, Loading, TextInput, cx } from "../ui/primitives";
import { IconSearch } from "../ui/icons";
import { MatchNav, escapeRe, highlight } from "../ui/search";

/** Prompt samples of one budget: sample list with token counts and a searchable text viewer. */
export function PromptsView({ budget }: { budget: PromptBudget }) {
  const { taskId } = useStore();
  const [sample, setSample] = useState(budget.samples[0]?.sample ?? "");
  const [query, setQuery] = useState("");
  const [cur, setCur] = useState(0);
  const q = useDebounced(query, 150);
  const bodyRef = useRef<HTMLDivElement>(null);
  const st = useAsync(taskId && sample ? () => api.prompt(taskId, budget.budget, sample) : null, [taskId, budget.budget, sample]);

  const re = useMemo(() => (q.trim() ? new RegExp(escapeRe(q.trim()), "gi") : null), [q]);
  const text = st.data?.text ?? "";
  const total = useMemo(() => (re ? (text.match(re) ?? []).length : 0), [re, text]);
  useEffect(() => setCur(0), [q, sample]);
  useEffect(() => {
    bodyRef.current?.querySelector<HTMLElement>(`mark[data-m="${cur}"]`)?.scrollIntoView({ block: "center" });
  }, [cur, total, text]);

  return (
    <div className="flex h-full min-h-0">
      <div className="w-48 shrink-0 overflow-y-auto border-r border-line p-1.5">
        {budget.samples.map((s) => (
          <button
            key={s.sample}
            onClick={() => setSample(s.sample)}
            className={cx(
              "flex w-full items-center justify-between gap-2 rounded px-2 py-1 text-left font-mono text-[11px]",
              s.sample === sample ? "bg-accent-soft text-accent" : "text-fg-2 hover:bg-surface-3",
            )}
          >
            <span>{s.sample}</span>
            <span className="text-[10px] text-fg-3 tabular">{s.tokens == null ? "" : `${fmtInt(s.tokens)} tok`}</span>
          </button>
        ))}
      </div>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="flex items-center gap-3 border-b border-line px-3 py-1.5">
          <TextInput
            className="min-w-0 flex-1"
            value={query}
            onChange={setQuery}
            placeholder={`Search ${sample}…`}
            icon={<IconSearch size={12} />}
            right={q.trim() ? <MatchNav total={total} cur={cur} setCur={setCur} /> : null}
          />
          {st.data && (
            <span className="shrink-0 text-[10.5px] text-fg-3 tabular">
              {st.data.tokens != null && `${fmtInt(st.data.tokens)} tokens · `}
              {fmtInt(text.length)} chars
            </span>
          )}
        </div>
        <div ref={bodyRef} className="min-h-0 flex-1 overflow-auto font-mono text-[11px] leading-[1.55] text-fg-2">
          {st.error ? (
            <ErrorState error={st.error} />
          ) : !st.data ? (
            <Loading />
          ) : (
            <pre className="whitespace-pre-wrap break-words px-3 py-2">{highlight(text, re, { n: 0 }, cur)}</pre>
          )}
        </div>
      </div>
    </div>
  );
}
