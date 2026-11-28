// lib/api.ts
// Every call from the browser to the Datum backend lives here, and only here.
// Components never call fetch() themselves: they call these functions, which send the request,
// check the answer and turn any problem into an ApiError with a message a person can read.
//
// The backend's address comes from NEXT_PUBLIC_API_URL (set in web/.env.local; see .env.example).
// Today it's your laptop (http://localhost:8000); after deploying it's the real server's address.

import type { Run } from "./types";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

// What the backend sends back. Same shapes as the Pydantic models in api/models.py.
export type ServerPaper = { id: string; name: string; size: number; pages: number };
export type Suggestion = { name: string; unit: string; papers: string[] };
export type Health = { status: "ok"; engines: string[] };

// status 0 = we never got an answer (server not running, no internet); otherwise the HTTP status code
export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "Something went wrong.";
}

// The one place that talks to the network. Every function below goes through it.
async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(API_URL + path, init);
  } catch {
    // fetch only THROWS when there's no answer at all; an error answer (404, 500) still arrives below
    throw new ApiError(0, `Can't reach the Datum server at ${API_URL}. Is it running?`);
  }
  if (!response.ok) {
    // FastAPI puts its reason in "detail": a sentence for our own errors, a list for validation errors (422)
    const body = await response.json().catch(() => null);
    const detail = typeof body?.detail === "string" ? body.detail : `The server answered ${response.status}.`;
    throw new ApiError(response.status, detail);
  }
  return response.json() as Promise<T>;
}

function postJson<T>(path: string, body: unknown): Promise<T> {
  return request<T>(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

// GET /health: is the server up, and which AI engines does it have keys for?
export function getHealth(): Promise<Health> {
  return request<Health>("/health");
}

// POST /papers: upload one PDF. A file upload is sent as "form data", like an HTML form with a file field.
export function uploadPaper(file: File): Promise<ServerPaper> {
  const form = new FormData();
  form.append("file", file);
  return request<ServerPaper>("/papers", { method: "POST", body: form });
}

// POST /suggestions: which properties do these papers report numbers for?
export async function getSuggestions(paperIds: string[]): Promise<Suggestion[]> {
  const answer = await postJson<{ items: Suggestion[] }>("/suggestions", { paper_ids: paperIds });
  return answer.items;
}

// POST /runs: start extracting. Answers at once with a run id; the work happens on the server.
export function startRun(paperIds: string[], properties: string): Promise<Run> {
  return postJson<Run>("/runs", { paper_ids: paperIds, properties });
}

// GET /runs/{id}: how is that run doing?
export function getRun(runId: string): Promise<Run> {
  return request<Run>(`/runs/${encodeURIComponent(runId)}`);
}

// A finished run that never got going, for errors that happen before the server has a run to report on.
export function failedRun(detail: string, id = ""): Run {
  return { id, status: "failed", stage: null, detail, rows: [], failures: [] };
}

const MISSES_ALLOWED = 5; // this many failed checks in a row = we've lost the server

// POLLING: ask "how's it going?" every second until the run is done or failed, reporting each answer.
// Returns a function that stops asking (used when Extract is clicked again or the thread is deleted).
// Stopping only stops WATCHING: the server finishes the run anyway.
export function followRun(runId: string, onUpdate: (run: Run) => void, everyMs = 1000): () => void {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let misses = 0;

  async function check() {
    try {
      const run = await getRun(runId);
      if (stopped) return;
      misses = 0;
      onUpdate(run);
      if (run.status === "done" || run.status === "failed") return; // finished: stop asking
    } catch (error) {
      if (stopped) return;
      if (error instanceof ApiError && error.status === 404) {
        // the server keeps runs in memory, so a restart forgets them
        onUpdate(failedRun("The server restarted and lost this run. Extract again.", runId));
        return;
      }
      misses += 1;
      if (misses >= MISSES_ALLOWED) {
        onUpdate(failedRun(`Lost the connection to the server. ${errorMessage(error)}`, runId));
        return;
      }
    }
    // setTimeout, not setInterval: the next check is only scheduled once this one has answered,
    // so a slow server never gets a pile of overlapping requests
    timer = setTimeout(check, everyMs);
  }

  timer = setTimeout(check, everyMs);
  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}
