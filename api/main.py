# api/main.py
# The Datum API. Start it from the repo root with:
#     uvicorn api.main:app --reload --port 8000
# then open http://localhost:8000/docs to see and try every endpoint.
#
# Each endpoint below is a function with a decorator like @app.post("/runs"):
# "when a POST request arrives at /runs, run this function". FastAPI checks the incoming data
# against the Pydantic models, turns the return value into JSON, and documents it all at /docs.

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from engine import suggest
from engine.providers import build_providers

from . import settings
from .models import Health, Paper, Run, RunRequest, SuggestRequest, SuggestResponse, Suggestion
from .runner import ProvidersFactory, Runner
from .store import NotAPdf, Store


def default_providers():
    return build_providers(settings.get_secret)


def create_app(store: Store | None = None, providers_factory: ProvidersFactory | None = None) -> FastAPI:
    """Builds the app. Tests call this with a temporary folder and a fake AI engine."""
    store = store or Store(settings.DATA_DIR)
    providers_factory = providers_factory or default_providers
    runner = Runner(store, providers_factory, settings.MAX_PARALLEL_RUNS)

    app = FastAPI(
        title="Datum API",
        version="0.1.0",
        description="Turns research papers into a verified dataset: upload papers, start a run, follow its progress, get the rows.",
    )

    # CORS: browsers block a page on one address (localhost:3000) from calling an API on another
    # (localhost:8000) unless the API says that's allowed. This says: allow our own frontend only.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.WEB_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    def require_papers(paper_ids: list[str]) -> list[Paper]:
        papers = []
        for paper_id in paper_ids:
            paper = store.paper(paper_id)
            if paper is None:
                raise HTTPException(status_code=404, detail=f"Unknown paper: {paper_id}")
            papers.append(paper)
        return papers

    @app.get("/health", response_model=Health)
    def health():
        """Is the API up, and which AI engines does it have keys for?"""
        providers, _notes = providers_factory()
        return Health(status="ok", engines=[provider["name"] for provider in providers])

    @app.post("/papers", response_model=Paper, status_code=201)
    async def upload_paper(file: UploadFile):
        """Upload one PDF. Returns its id; uploading the same PDF again returns the same id."""
        data = await file.read(settings.MAX_PAPER_BYTES + 1)
        if len(data) > settings.MAX_PAPER_BYTES:
            raise HTTPException(status_code=413, detail=f"{file.filename} is over 50 MB")
        try:
            return store.save_paper(file.filename or "paper.pdf", data)
        except NotAPdf as error:
            raise HTTPException(status_code=400, detail=f"{file.filename}: {error}")

    # a plain `def` (not async): FastAPI runs it in a worker thread, so a slow AI call
    # doesn't freeze the server for everyone else
    @app.post("/suggestions", response_model=SuggestResponse)
    def suggest_properties(request: SuggestRequest):
        """Which properties do these papers report numbers for? Names are checked against each paper's text."""
        papers = require_papers(request.paper_ids)
        providers, _notes = providers_factory()
        if not providers:
            raise HTTPException(status_code=503, detail="No AI engine is set up on the server.")
        found = suggest.suggest({p.name: store.paper_bytes(p.id) for p in papers}, providers, gateway=runner.gateway)
        return SuggestResponse(items=[Suggestion(**item) for item in found["items"]], failures=found["failures"])

    @app.post("/runs", response_model=Run, status_code=202)
    def start_run(request: RunRequest):
        """Start extracting. Returns at once (202 Accepted) with a run id; the work happens in the background."""
        require_papers(request.paper_ids)
        return runner.start(request.paper_ids, request.properties)

    @app.get("/runs/{run_id}", response_model=Run)
    def get_run(run_id: str):
        """A run's progress. Poll this every second; when status is "done", rows holds the results."""
        run = store.run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Unknown run")
        return run

    return app


app = create_app()
