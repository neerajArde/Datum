// components/ServerStatus.tsx
// A small banner at the top of the app that checks the backend once when the page opens.
// Silent when all is well. Red when the server can't be reached; amber when it has no AI engine keys.

"use client";

import { useEffect, useState } from "react";
import { API_URL, errorMessage, getHealth } from "@/lib/api";
import Button from "./ui/Button";

type Check = { state: "checking" } | { state: "ok"; engines: string[] } | { state: "down"; error: string };

export default function ServerStatus() {
  const [check, setCheck] = useState<Check>({ state: "checking" });
  const [attempt, setAttempt] = useState(0); // bumping this re-runs the check ("Try again")

  useEffect(() => {
    let current = true; // ignore a late answer if the check was restarted
    getHealth()
      .then((health) => current && setCheck({ state: "ok", engines: health.engines }))
      .catch((error) => current && setCheck({ state: "down", error: errorMessage(error) }));
    return () => {
      current = false;
    };
  }, [attempt]);

  if (check.state === "down") {
    return (
      <div role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-flagged-line bg-flagged-bg px-4 py-3 text-sm text-flagged-ink">
        <span className="min-w-0 flex-1">
          {check.error} Papers can&apos;t be uploaded or extracted until it is. (Developers: start it with{" "}
          <code className="font-mono">uvicorn api.main:app --port 8000</code>.)
        </span>
        <Button
          variant="secondary"
          onClick={() => {
            setCheck({ state: "checking" });
            setAttempt(attempt + 1);
          }}
        >
          Try again
        </Button>
      </div>
    );
  }
  if (check.state === "ok" && check.engines.length === 0) {
    return (
      <div role="alert" className="rounded-lg border border-review-line bg-review-bg px-4 py-3 text-sm text-review-ink">
        The server at {API_URL} is running but has no AI engine keys, so extractions will fail. Add a key and restart it.
      </div>
    );
  }
  return null;
}
