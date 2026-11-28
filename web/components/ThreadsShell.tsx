// components/ThreadsShell.tsx
// The app frame: the sidebar on the left, the active thread on the right.
// It OWNS every thread's data (properties, papers, run, decisions), so switching threads
// never loses anything, and a run keeps going while you look at another thread.
// It's also where the app talks to the backend (through lib/api.ts): uploading papers,
// asking for suggestions, starting runs and following their progress.

"use client";

import { useEffect, useRef, useState } from "react";
import { errorMessage, failedRun, followRun, getSuggestions, startRun, uploadPaper } from "@/lib/api";
import { serverIds, type Paper, type Upload } from "@/lib/papers";
import { autoTitle, inputsKey, isEmpty, newThread, type Thread, type ThreadPatch } from "@/lib/threads";
import Sidebar from "./Sidebar";
import Workspace from "./Workspace";
import ServerStatus from "./ServerStatus";

export default function ThreadsShell() {
  // STATE: all threads, which one is open, and a counter for new ids.
  // (A counter, not a random id: the first render happens on the server AND in the browser,
  // and a random id would differ between the two.)
  const [threads, setThreads] = useState<Thread[]>([newThread("t1")]);
  const [activeId, setActiveId] = useState("t1");
  const [nextNumber, setNextNumber] = useState(2);

  // the "stop following" function of each thread's current run, by thread id
  const cancels = useRef(new Map<string, () => void>());
  useEffect(() => {
    const running = cancels.current;
    return () => running.forEach((cancel) => cancel()); // leaving the page stops watching every run
  }, []);

  const active = threads.find((thread) => thread.id === activeId) ?? threads[0];

  function update(id: string, patch: ThreadPatch) {
    setThreads((current) =>
      current.map((thread) => (thread.id === id ? { ...thread, ...(typeof patch === "function" ? patch(thread) : patch) } : thread)),
    );
  }

  function addThread() {
    // don't pile up empty threads: if the open one is empty, just stay on it
    if (isEmpty(active)) return;
    const id = `t${nextNumber}`;
    setNextNumber(nextNumber + 1);
    setThreads([newThread(id), ...threads]); // newest on top
    setActiveId(id);
  }

  function deleteThread(id: string) {
    cancels.current.get(id)?.();
    cancels.current.delete(id);
    const remaining = threads.filter((thread) => thread.id !== id);
    if (remaining.length === 0) {
      // never leave the app with no thread at all
      const fresh = newThread(`t${nextNumber}`);
      setNextNumber(nextNumber + 1);
      setThreads([fresh]);
      setActiveId(fresh.id);
      return;
    }
    setThreads(remaining);
    if (id === activeId) setActiveId(remaining[0].id);
  }

  // ---- papers: every newly added paper is uploaded right away ----

  function changePapers(threadId: string, papers: Paper[]) {
    const before = new Set(threads.find((thread) => thread.id === threadId)?.papers.map((paper) => paper.id));
    update(threadId, (thread) => ({
      papers,
      title: thread.autoTitle ? autoTitle(papers) : thread.title,
      suggestions: { status: "idle" }, // different papers = the old suggestions may not apply
    }));
    for (const paper of papers) {
      if (!before.has(paper.id)) upload(threadId, paper);
    }
  }

  async function upload(threadId: string, paper: Paper) {
    // async/await: `await` pauses THIS function until the server answers; the rest of the app keeps running
    try {
      const saved = await uploadPaper(paper.file);
      setUpload(threadId, paper.id, { state: "ready", serverId: saved.id, pages: saved.pages });
    } catch (error) {
      setUpload(threadId, paper.id, { state: "failed", error: errorMessage(error) });
    }
  }

  function retryUpload(threadId: string, paper: Paper) {
    setUpload(threadId, paper.id, { state: "uploading" });
    upload(threadId, paper);
  }

  function setUpload(threadId: string, paperId: string, upload: Upload) {
    // the function form: the paper list may have changed while the upload was travelling
    // (if the paper was removed meanwhile, nothing matches and nothing happens)
    update(threadId, (thread) => ({
      papers: thread.papers.map((paper) => (paper.id === paperId ? { ...paper, upload } : paper)),
    }));
  }

  // ---- suggestions: "which properties do these papers report?" ----

  async function suggest(thread: Thread) {
    update(thread.id, { suggestions: { status: "loading" } });
    try {
      const items = await getSuggestions(serverIds(thread.papers));
      update(thread.id, { suggestions: { status: "done", items } });
    } catch (error) {
      update(thread.id, { suggestions: { status: "failed", error: errorMessage(error) } });
    }
  }

  // ---- runs: start one on the server, then ask about it every second ----

  async function extract(thread: Thread) {
    cancels.current.get(thread.id)?.(); // a new Extract replaces this thread's previous run
    update(thread.id, {
      decisions: {}, // new results = a fresh review
      extractedWith: inputsKey(thread),
      run: { id: "", status: "queued", stage: null, detail: "Starting", rows: [], failures: [] },
    });

    let cancelled = false;
    let stopFollowing = () => {};
    cancels.current.set(thread.id, () => {
      cancelled = true;
      stopFollowing();
    });

    try {
      const run = await startRun(serverIds(thread.papers), thread.properties);
      if (cancelled) return; // Extract was clicked again (or the thread deleted) while we waited
      update(thread.id, { run });
      stopFollowing = followRun(run.id, (latest) => update(thread.id, { run: latest }));
    } catch (error) {
      if (!cancelled) update(thread.id, { run: failedRun(errorMessage(error)) });
    }
  }

  return (
    <div className="flex min-h-screen flex-col md:flex-row">
      <Sidebar
        threads={threads}
        activeId={active.id}
        onSelect={setActiveId}
        onNew={addThread}
        onRename={(id, title) => update(id, { title, autoTitle: false })}
        onDelete={deleteThread}
      />
      <main className="min-w-0 flex-1 md:h-screen md:overflow-y-auto">
        <div className="mx-auto w-full max-w-7xl space-y-4 px-6 py-10">
          <ServerStatus />
          <h1 className="mb-4 truncate text-2xl font-semibold tracking-tight text-ink">{active.title}</h1>
          <Workspace
            // key: a different thread = a fresh Workspace, so things like the review queue
            // or the selected row never leak from one thread into another
            key={active.id}
            thread={active}
            onChange={(patch) => update(active.id, patch)}
            onPapersChange={(papers) => changePapers(active.id, papers)}
            onRetryUpload={(paper) => retryUpload(active.id, paper)}
            onSuggest={() => suggest(active)}
            onExtract={() => extract(active)}
          />
        </div>
      </main>
    </div>
  );
}
