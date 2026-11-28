// components/Composer.tsx
// The first thing a researcher sees: which properties to extract, which papers to read, and Extract.
// It doesn't keep the properties or papers itself: they belong to the thread (passed in as props),
// so switching threads and coming back finds them exactly as left. Uploading, suggesting and
// extracting are the parent's job; this component only shows them and reports clicks.

"use client";

import { useRef, useState } from "react";
import { addPapers, allUploaded, anyFailed, anyUploading, formatSize, type Paper } from "@/lib/papers";
import { hasProperty, toggleProperty } from "@/lib/properties";
import type { Suggestions } from "@/lib/threads";
import Button from "./ui/Button";
import Card from "./ui/Card";

type Props = {
  properties: string;
  papers: Paper[];
  onPropertiesChange: (properties: string) => void;
  onPapersChange: (papers: Paper[]) => void;
  onRetryUpload: (paper: Paper) => void;
  suggestions: Suggestions;
  onSuggest: () => void;
  onExtract: () => void;
  busy?: boolean; // true while a run is in progress: Extract is disabled so it can't be double-clicked
  stale?: boolean; // true when papers or properties changed since the last run
};

export default function Composer(props: Props) {
  const { properties, papers, onPropertiesChange, onPapersChange, onExtract, busy = false, stale = false } = props;

  // STATE: only things that don't belong to the thread: the drag-over highlight and skip messages
  const [dragging, setDragging] = useState(false);
  const [skipped, setSkipped] = useState<string[]>([]);

  // a REF points at a real page element. Here: the hidden file picker, so our own button can open it.
  const picker = useRef<HTMLInputElement>(null);

  function add(files: FileList | null) {
    if (files === null) return;
    const result = addPapers(papers, Array.from(files));
    onPapersChange(result.papers);
    setSkipped(result.skipped);
  }

  const uploaded = allUploaded(papers); // every paper is on the server
  const uploading = anyUploading(papers);
  const failed = anyFailed(papers);
  const extractAll = properties.trim() === "";

  return (
    <Card as="section" className="space-y-5 p-6">
      {/* 1. what to extract */}
      <div className="space-y-1.5">
        <label htmlFor="properties" className="text-sm font-medium text-ink">
          Properties
        </label>
        <input
          id="properties"
          value={properties}
          onChange={(event) => onPropertiesChange(event.target.value)}
          placeholder="e.g. μC*, volumetric capacitance C*, electrical conductivity"
          className="w-full rounded-md border border-line bg-subtle px-3 py-2 text-sm text-ink placeholder:text-faint focus:border-line-strong focus:bg-surface focus:outline-none"
        />
        <p className="text-xs text-soft">Separate with commas. Leave empty to extract every property the papers report.</p>
        <SuggestionChips
          suggestions={props.suggestions}
          properties={properties}
          canSuggest={uploaded && !busy}
          onSuggest={props.onSuggest}
          onToggle={(name) => onPropertiesChange(toggleProperty(properties, name))}
        />
      </div>

      {/* 2. which papers */}
      <div className="space-y-2">
        <p className="text-sm font-medium text-ink">Papers</p>

        {papers.length > 0 && (
          <ul className="space-y-1.5">
            {papers.map((paper) => (
              <li key={paper.id} className="flex items-center gap-3 rounded-md border border-line bg-subtle px-3 py-2 text-sm">
                <span className="min-w-0 flex-1 truncate text-ink">{paper.file.name}</span>
                <UploadState paper={paper} onRetry={() => props.onRetryUpload(paper)} />
                <button
                  type="button"
                  onClick={() => onPapersChange(papers.filter((p) => p.id !== paper.id))}
                  aria-label={`Remove ${paper.file.name}`}
                  className="shrink-0 rounded px-1.5 text-soft hover:bg-subtle-strong hover:text-ink"
                >
                  ✕
                </button>
              </li>
            ))}
          </ul>
        )}

        {/* the drop zone: drag PDFs onto it, or click the button to pick them */}
        <div
          onDragOver={(event) => {
            event.preventDefault(); // without this, the browser opens the PDF instead of letting us drop it
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragging(false);
            add(event.dataTransfer.files);
          }}
          className={`flex flex-wrap items-center gap-3 rounded-lg border border-dashed px-4 py-4 transition-colors ${
            dragging ? "border-ink bg-highlight-soft" : "border-line-strong bg-subtle"
          }`}
        >
          <Button variant="secondary" onClick={() => picker.current?.click()}>
            Choose PDFs
          </Button>
          <span className="text-sm text-soft">or drop them here · PDF, up to 50 MB each</span>
          <input
            ref={picker}
            type="file"
            accept="application/pdf,.pdf"
            multiple
            hidden
            onChange={(event) => {
              add(event.target.files);
              event.target.value = ""; // so choosing the same file again still counts as a change
            }}
          />
        </div>

        {/* aria-live: screen readers announce these messages when they appear */}
        <div aria-live="polite">
          {skipped.length > 0 && <p className="text-sm text-review-ink">Skipped: {skipped.join(" · ")}</p>}
        </div>
      </div>

      {/* 3. go */}
      <div className="flex items-center justify-end gap-3">
        <span className="text-sm">
          {papers.length === 0 ? (
            <span className="text-faint">Add at least one paper</span>
          ) : failed ? (
            <span className="text-flagged-ink">Retry or remove the papers that failed to upload</span>
          ) : uploading ? (
            <span className="text-soft">Uploading papers…</span>
          ) : stale && !busy ? (
            <span className="text-review-ink">Papers or properties changed since the last run. Extract again to update the results.</span>
          ) : null}
        </span>
        <Button size="lg" disabled={!uploaded || busy} onClick={onExtract}>
          {busy ? "Extracting…" : extractAll ? "Extract all" : "Extract"}
        </Button>
      </div>
    </Card>
  );
}

// the right side of a paper's row: its size while uploading, its page count when ready, the reason if it failed
function UploadState({ paper, onRetry }: { paper: Paper; onRetry: () => void }) {
  const upload = paper.upload;
  if (upload.state === "uploading") {
    return <span className="shrink-0 text-xs text-soft">{formatSize(paper.file.size)} · uploading…</span>;
  }
  if (upload.state === "ready") {
    return (
      <span className="shrink-0 text-xs text-soft">
        {formatSize(paper.file.size)} · {upload.pages} {upload.pages === 1 ? "page" : "pages"}
      </span>
    );
  }
  return (
    <span className="flex min-w-0 shrink items-center gap-2 text-xs text-flagged-ink">
      <span className="truncate" title={upload.error}>
        {upload.error}
      </span>
      <Button variant="ghost" size="inline" onClick={onRetry}>
        Retry
      </Button>
    </span>
  );
}

// "Suggest from papers" and, once the server answers, one chip per property the papers report.
// Clicking a chip adds that name to the Properties box (or removes it again).
function SuggestionChips(props: {
  suggestions: Suggestions;
  properties: string;
  canSuggest: boolean;
  onSuggest: () => void;
  onToggle: (name: string) => void;
}) {
  const { suggestions } = props;

  if (suggestions.status === "loading") {
    return <p className="text-xs text-soft">Reading your papers for the properties they report…</p>;
  }
  if (suggestions.status === "done") {
    if (suggestions.items.length === 0) return <p className="text-xs text-soft">No reported properties found. Type the ones you want.</p>;
    return (
      <div className="flex flex-wrap gap-1.5 pt-1">
        {suggestions.items.map((item) => {
          const on = hasProperty(props.properties, item.name);
          return (
            <button
              key={item.name}
              type="button"
              aria-pressed={on}
              onClick={() => props.onToggle(item.name)}
              title={`Reported in ${item.papers.join(", ")}`}
              className={`rounded-full border px-2.5 py-0.5 text-xs transition-colors ${
                on ? "border-ink bg-ink text-white" : "border-line-strong bg-surface text-body hover:bg-subtle"
              }`}
            >
              {on ? "✓ " : "+ "}
              {item.name}
              {item.unit !== "" && <span className={on ? "text-white/70" : "text-soft"}> ({item.unit})</span>}
            </button>
          );
        })}
      </div>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button variant="ghost" size="inline" disabled={!props.canSuggest} onClick={props.onSuggest} className="text-xs">
        Not sure? Suggest properties from my papers
      </Button>
      {suggestions.status === "failed" && <span className="text-xs text-flagged-ink">{suggestions.error}</span>}
    </div>
  );
}
