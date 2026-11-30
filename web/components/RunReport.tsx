// components/RunReport.tsx
// One line under a finished run saying where the time and tokens went, e.g.
// "Took 42 s · 6 AI calls (Groq 6) · 15.2k tokens in, 3.1k out · waited 12 s for rate limits".
// Click it for the details. Also warns when an engine was switched off (a rejected key, no credits).

import type { RunStats } from "@/lib/types";

// 15234 -> "15.2k"
function short(count: number): string {
  return count >= 1000 ? `${(count / 1000).toFixed(1)}k` : String(count);
}

export default function RunReport({ stats }: { stats: RunStats }) {
  const engines = Object.entries(stats.calls_by_engine)
    .map(([name, count]) => `${name} ${count}`)
    .join(", ");
  const off = Object.entries(stats.engines_off);

  const parts = [`Took ${stats.seconds < 10 ? stats.seconds.toFixed(1) : Math.round(stats.seconds)} s`];
  if (stats.ai_calls > 0) parts.push(`${stats.ai_calls} AI ${stats.ai_calls === 1 ? "call" : "calls"}${engines ? ` (${engines})` : ""}`);
  if (stats.tokens_in + stats.tokens_out > 0) parts.push(`${short(stats.tokens_in)} tokens in, ${short(stats.tokens_out)} out`);
  if (stats.waited_seconds >= 1) parts.push(`waited ${Math.round(stats.waited_seconds)} s for rate limits`);
  if (stats.papers_from_cache > 0) parts.push(`${stats.papers_from_cache} from cache`);

  return (
    <div className="space-y-2 text-sm">
      <details className="text-soft">
        <summary className="cursor-pointer">{parts.join(" · ")}</summary>
        <dl className="mt-2 grid grid-cols-2 gap-x-6 gap-y-1 rounded-lg border border-line bg-surface px-4 py-3 sm:grid-cols-4">
          <Fact label="Pages sent to AI" value={`${stats.pages_sent} of ${stats.pages_total}`} />
          <Fact label="Answers used" value={String(stats.ai_calls)} />
          <Fact label="Failed calls" value={`${stats.failed_calls} (${stats.rate_limited} rate-limited)`} />
          <Fact label="Backups for slow calls" value={String(stats.hedges)} />
          <Fact label="Tokens in" value={short(stats.tokens_in)} />
          <Fact label="Tokens out" value={short(stats.tokens_out)} />
          <Fact label="Waited for rate limits" value={`${stats.waited_seconds} s`} />
          <Fact label="Total time" value={`${stats.seconds} s`} />
        </dl>
      </details>
      {off.length > 0 && (
        <div className="rounded-lg border border-review-line bg-review-bg px-4 py-3 text-review-ink">
          <p>
            {off.length === 1 ? "One AI engine was" : `${off.length} AI engines were`} switched off during this run, so it had less capacity:
          </p>
          <ul className="mt-1 list-disc pl-5">
            {off.map(([name, reason]) => (
              <li key={name}>
                <span className="font-medium">{name}</span>: {reason}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <dt className="text-xs text-faint">{label}</dt>
      <dd className="text-ink">{value}</dd>
    </div>
  );
}
