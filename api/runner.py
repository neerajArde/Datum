# api/runner.py
# Runs extractions in the BACKGROUND. Starting a run returns immediately with a run id;
# the pipeline then works in a separate thread and writes each stage into the store,
# which is what the frontend's pipeline bar reads every second.

import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from engine import pipeline, suggest
from engine.providers import new_gateway

from .models import Row, Run, RunStats
from .store import Store

log = logging.getLogger("datum.runner")

STATUSES = {"verified", "review", "flagged"}

# returns (providers, notes) like engine.providers.build_providers; swapped for a fake engine in tests
ProvidersFactory = Callable[[], tuple[list, list]]


class Runner:
    def __init__(self, store: Store, providers_factory: ProvidersFactory, max_parallel: int):
        self.store = store
        self.providers_factory = providers_factory
        # a small pool of worker threads: at most `max_parallel` extractions run at once,
        # the rest wait their turn (status "queued")
        self.pool = ThreadPoolExecutor(max_workers=max_parallel, thread_name_prefix="datum-run")
        # ONE gateway for the whole server: every run (and every suggestion request) shares the
        # same cooldowns and rate-limit budgets, because the limits belong to the api keys, not to a run
        self.gateway = new_gateway()

    def start(self, paper_ids: list[str], properties: str) -> Run:
        run = self.store.new_run()
        self.pool.submit(self._work, run.id, paper_ids, properties)
        return run  # returned at once, while the work happens in the background

    def _work(self, run_id: str, paper_ids: list[str], properties: str) -> None:
        try:
            papers = []
            for paper_id in paper_ids:
                paper = self.store.paper(paper_id)
                papers.append({"name": paper.name, "bytes": self.store.paper_bytes(paper_id)})

            providers, _notes = self.providers_factory()
            if not providers:
                self._fail(run_id, "No AI engine is set up on the server. Add an API key and restart.")
                return

            def on_stage(stage: str, detail: str) -> None:
                self.store.update_run(run_id, status="running", stage=stage, detail=detail)

            # empty properties = "extract everything the papers report": ask for suggestions first
            if properties.strip() == "":
                on_stage("ingest", "Finding the properties your papers report")
                found = suggest.suggest({p["name"]: p["bytes"] for p in papers}, providers, gateway=self.gateway)
                names = [item["name"] for item in found["items"]]
                if not names:
                    self._fail(run_id, "Couldn't find any reported properties. Type the ones you want.")
                    return
                properties = ", ".join(names)

            result = pipeline.run(papers, properties, providers, on_stage=on_stage, gateway=self.gateway)

            rows = [to_api_row(run_id, index, raw) for index, raw in enumerate(result["rows"])]
            failures = [f"{f['paper']}, pages {', '.join(str(p) for p in f['pages'])}: {f['reason']}" for f in result["failures"]]
            detail = f"{plural(len(rows), 'value')} from {plural(len(papers), 'paper')}"
            if failures:
                detail += f" · {plural(len(failures), 'part')} couldn't be read"
            self.store.update_run(
                run_id, status="done", stage="assemble", detail=detail, rows=rows, failures=failures, stats=to_run_stats(result["stats"])
            )
        except Exception:
            # never let a crash leave a run stuck on "running": record it as failed, and log the details
            log.exception("run %s failed", run_id)
            self._fail(run_id, "Something went wrong while extracting. Try again.")

    def _fail(self, run_id: str, message: str) -> None:
        self.store.update_run(run_id, status="failed", detail=message)


def to_run_stats(stats: dict) -> RunStats:
    """The engine's stats dict -> the API's efficiency report."""
    return RunStats(
        seconds=stats.get("seconds", 0),
        papers=stats.get("papers", 0),
        pages_total=stats.get("pages_total", 0),
        pages_sent=stats.get("pages_sent", 0),
        papers_from_cache=stats.get("papers_from_cache", 0),
        ai_calls=sum(stats.get("calls_by_provider", {}).values()),
        failed_calls=stats.get("failed_calls", 0),
        rate_limited=stats.get("rate_limited", 0),
        hedges=stats.get("hedges", 0),
        tokens_in=stats.get("tokens_in", 0),
        tokens_out=stats.get("tokens_out", 0),
        waited_seconds=stats.get("waited_seconds", 0),
        calls_by_engine={name: count for name, count in stats.get("calls_by_provider", {}).items() if count > 0},
        engines_off=dict(stats.get("disabled_providers", {})),
    )


def plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _number(value) -> float | None:
    try:
        return float(value) if value not in ("", None) else None
    except (TypeError, ValueError):
        return None


def to_api_row(run_id: str, index: int, raw: dict) -> Row:
    """The engine's row (a plain dict) -> the API's Row (checked by Pydantic)."""
    try:
        page = int(raw.get("page") or 0)
    except (TypeError, ValueError):
        page = 0
    status = raw.get("status", "review")
    return Row(
        id=f"{run_id}-{index}",
        status=status if status in STATUSES else "review",
        material=str(raw.get("material", "")),
        property=str(raw.get("property", "")),
        property_std=str(raw.get("property_std", "")),
        value=str(raw.get("value", "")),
        error=str(raw.get("error", "")),
        unit=str(raw.get("unit", "")),
        value_std=_number(raw.get("value_std")),
        error_std=_number(raw.get("error_std")),
        unit_std=str(raw.get("unit_std", "")),
        conditions=str(raw.get("conditions", "")),
        origin="cited" if raw.get("origin") == "cited" else "this paper",
        reference=str(raw.get("reference", "")),
        paper=str(raw.get("paper", "")),
        page=page,
        evidence=str(raw.get("evidence", "")),
        # the engine joins its notes with "; " for the old CSV; the API sends a proper list
        checks=[check.strip() for check in str(raw.get("checks", "")).split(";") if check.strip()],
        provider=str(raw.get("provider", "")),
    )
