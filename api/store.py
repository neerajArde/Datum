# api/store.py
# Where the backend keeps things.
#   papers: on disk (one PDF + one small JSON file each), so they survive a server restart
#   runs:   in memory, so a restart forgets them (fine for now; the database arrives in Phase C)

import json
import os
import re
import threading
import uuid

import pymupdf

from engine.ingest import fingerprint

from .models import Paper, Run

PAPER_ID = re.compile(r"[a-f0-9]{16}")  # what engine.ingest.fingerprint produces


class NotAPdf(ValueError):
    pass


class Store:
    def __init__(self, folder: str):
        self.folder = os.path.join(folder, "papers")
        os.makedirs(self.folder, exist_ok=True)
        self._runs: dict[str, Run] = {}
        # a LOCK: runs are updated from background threads while web requests read them,
        # so only one thread may touch the runs at a time
        self._lock = threading.Lock()

    # ---------- papers ----------
    def save_paper(self, name: str, data: bytes) -> Paper:
        if not data.startswith(b"%PDF"):
            raise NotAPdf("not a PDF file")
        try:
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                pages = doc.page_count
        except Exception as error:
            raise NotAPdf("the PDF could not be opened") from error
        paper_id = fingerprint(data)
        name = os.path.basename(name or "paper.pdf")  # never trust a path sent by a browser
        with open(self._path(paper_id, ".pdf"), "wb") as file:
            file.write(data)
        paper = Paper(id=paper_id, name=name, size=len(data), pages=pages)
        with open(self._path(paper_id, ".json"), "w", encoding="utf-8") as file:
            file.write(paper.model_dump_json())
        return paper

    def paper(self, paper_id: str) -> Paper | None:
        if not PAPER_ID.fullmatch(paper_id):
            return None  # junk ids can't be used to read other files
        path = self._path(paper_id, ".json")
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as file:
            return Paper(**json.load(file))

    def paper_bytes(self, paper_id: str) -> bytes:
        with open(self._path(paper_id, ".pdf"), "rb") as file:
            return file.read()

    def _path(self, paper_id: str, extension: str) -> str:
        return os.path.join(self.folder, paper_id + extension)

    # ---------- runs ----------
    def new_run(self) -> Run:
        run = Run(id=uuid.uuid4().hex[:12], status="queued", stage=None, detail="Waiting to start")
        with self._lock:
            self._runs[run.id] = run
        return run

    def update_run(self, run_id: str, **changes) -> None:
        with self._lock:
            current = self._runs[run_id]
            self._runs[run_id] = current.model_copy(update=changes)

    def run(self, run_id: str) -> Run | None:
        with self._lock:
            return self._runs.get(run_id)
