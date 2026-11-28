// app/workspace/page.tsx
// The app, at the URL "/workspace".
// No "use client": this is a SERVER component. It just places ThreadsShell, which runs the whole app
// in the browser and talks to the Datum backend (see lib/api.ts).

import ThreadsShell from "@/components/ThreadsShell";

export default function WorkspacePage() {
  return <ThreadsShell />;
}
