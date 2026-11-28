// lib/papers.ts
// Helpers for the papers a researcher adds in the composer. Plain logic, no UI.

// Where a paper's upload to the server stands. Each paper is uploaded as soon as it's added,
// so by the time Extract is clicked the server already has it.
export type Upload =
  | { state: "uploading" }
  | { state: "ready"; serverId: string; pages: number } // serverId: the id the server gave it
  | { state: "failed"; error: string };

// A paper in a thread. `file` is the PDF in the browser; `upload` is how its upload is going.
export type Paper = {
  id: string;
  file: File;
  upload: Upload;
};

export const MAX_PAPER_BYTES = 50 * 1024 * 1024; // 50 MB, the same limit the server enforces

// "1.2 MB", "507 KB"
export function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function isPdf(file: File): boolean {
  return file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
}

// Adds newly chosen files to the list. Skips anything that isn't a PDF or is too big,
// and replaces a paper with the same name instead of adding a duplicate.
// New papers start as "uploading"; ThreadsShell then sends them to the server.
// Returns the new list plus a plain-English note for every file that was skipped.
export function addPapers(current: Paper[], files: File[]): { papers: Paper[]; skipped: string[] } {
  const papers = [...current];
  const skipped: string[] = [];
  for (const file of files) {
    if (!isPdf(file)) {
      skipped.push(`${file.name} isn't a PDF`);
      continue;
    }
    if (file.size > MAX_PAPER_BYTES) {
      skipped.push(`${file.name} is over 50 MB`);
      continue;
    }
    const paper: Paper = { id: `${file.name}-${file.size}-${file.lastModified}`, file, upload: { state: "uploading" } };
    const sameName = papers.findIndex((p) => p.file.name === file.name);
    if (sameName >= 0) papers[sameName] = paper;
    else papers.push(paper);
  }
  return { papers, skipped };
}

export function allUploaded(papers: Paper[]): boolean {
  return papers.length > 0 && papers.every((paper) => paper.upload.state === "ready");
}

export function anyUploading(papers: Paper[]): boolean {
  return papers.some((paper) => paper.upload.state === "uploading");
}

export function anyFailed(papers: Paper[]): boolean {
  return papers.some((paper) => paper.upload.state === "failed");
}

// the server ids of the papers that finished uploading, in order
export function serverIds(papers: Paper[]): string[] {
  return papers.flatMap((paper) => (paper.upload.state === "ready" ? [paper.upload.serverId] : []));
}
