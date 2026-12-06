# Datum

**Turn materials papers into a dataset where every number traces back to its source.**

Researchers build datasets by copying measurements out of papers by hand. It's slow and error-prone, and sources and experimental conditions get lost along the way. Datum reads the papers with an LLM, then **checks every value against the PDF with plain code**. Each number in the table comes with its evidence sentence, its page and a verdict:

| Status | Meaning |
|---|---|
| ✅ verified | evidence exists in the paper and contains the value |
| 🟡 review | probably right, worth a glance (cited from another paper, approximate match, no unit…) |
| 🚩 flagged | failed a hard check: evidence not in the paper, or value not in the evidence (likely hallucination) |

Built at HackPSU Fall 2026 by team **Ground Truth**.

## Project layout

```
engine/        the core, in Python: read PDFs, filter, extract with AI, verify, build the table
  tests/       engine tests (fake AI, no keys needed)
api/           Datum v2 backend: FastAPI server the website talks to (upload, runs, progress)
  tests/       API tests (fake AI, no keys needed)
web/           Datum v2 frontend: Next.js + React + TypeScript
app.py, ui.py, threads.py   Datum v1: the Streamlit app (live until v2 replaces it)
tests/         tests for the v1 app's saved threads
docs/          the v1 landing page (GitHub Pages)
```

## How it works

```
PDFs → 1 Ingest → 2 Whole PDF (Gemini) or Filter + chunk → 3 Extract (parallel) → 4 Verify → 5 Table / CSV / evidence viewer
                                          │
                          Datum router (budgets, hedging, cooldowns)
                                          │
           LiteLLM transport → Claude · OpenAI · Cerebras · Groq · Cloudflare Workers AI · Gemini
```

1. **Ingest** (`engine/ingest.py`): reads each PDF page by page and fingerprints it by content.
2. **Filter + chunk** (`engine/ingest.py`): skips pages that never mention a target property (references, acknowledgements) and groups the rest a few pages per AI call, with `=== PAGE n ===` markers.
3. **Extract** (`engine/pipeline.py`, `engine/providers.py`, `engine/prompt.py`): **whole-PDF mode first.** If Gemini is set up, each paper goes to it as the actual PDF in one call: it reads tables visually, and a page costs about 258 tokens. Datum uses `gemini-3.5-flash-lite` (a 7-page paper in about 6 seconds; free tier about 500 requests a day), so papers past that, or papers it fails on, are read in text mode instead (set `DATUM_WHOLE_PDF=0` to always use text mode). **Text mode:** runs chunks from all papers in parallel. LiteLLM is only the transport (one client for every provider, its own retries switched off); every decision is Datum's router:
   - **budgets:** a token bucket per provider (requests and tokens per minute) so calls wait for room instead of hitting 429s. Limits start from settings (e.g. `GROQ_TPM`) and are corrected by the rate-limit headers providers send back.
   - **routing:** the provider with room and the fewest calls in flight goes first; a slow call gets a backup (hedge) at another provider with spare room.
   - **daily allowances:** Cloudflare's free tier is 10,000 "neurons" a day (its compute unit, priced per model). Datum converts each call's tokens into neurons and stops using Cloudflare until 00:00 UTC once the allowance is used. Any provider can get a daily token cap too (e.g. `GROQ_TPD=200000`).
   - **failures:** busy providers cool down, broken ones (bad key, no credits) are switched off for 10 minutes. One gateway is shared by every run on the API server.
   - **bad answers:** a cut-off answer splits the chunk in half; an unreadable one goes to a different engine.

   Every run reports its time, AI calls, rate limits and tokens. To compare setups on real papers: `python -m engine.benchmark papers/ --properties "..." --arms default,low-effort,20b`.
4. **Verify** (`engine/verify.py`, `engine/units.py`): no LLM here. It checks that the evidence exists in the paper (fixing wrong page numbers), that the value is inside the evidence, the material, unit and origin, and converts units to a standard form.
5. **Results** (`app.py`, `engine/highlight.py`, `engine/evaluate.py`): a filterable table, click-to-source page highlighting, CSV export, and an accuracy check against a hand-made answer key.

Answers are cached by paper content (`engine/cache.py`), so re-running a paper is instant and makes no API calls.

## Run Datum v2 (website + API)

Two terminals, both started from the repo root:

```bash
# terminal 1: the API, on http://localhost:8000 (try every endpoint at /docs)
pip install -r requirements.txt
uvicorn api.main:app --reload --port 8000

# terminal 2: the website, on http://localhost:3000
cd web
npm install
npm run dev
```

The API reads the AI keys from environment variables or `.streamlit/secrets.toml` (same names as below).
The website finds the API through `NEXT_PUBLIC_API_URL` (default `http://localhost:8000`; see `web/.env.example`).

## Run Datum v1 (Streamlit)

```bash
pip install -r requirements.txt
# set at least one key. engines are tried in this order:
export CEREBRAS_API_KEY="..."        # free, very fast (cloud.cerebras.ai)
export GEMINI_API_KEY="..."          # free tier (Google AI Studio)
export GROQ_API_KEY="..."            # free, fast (console.groq.com)
export CLOUDFLARE_API_TOKEN="..."    # free daily allowance (Workers AI); also needs:
export CLOUDFLARE_ACCOUNT_ID="..."   #   your Cloudflare account id
export ANTHROPIC_API_KEY="..."       # paid backup (console.anthropic.com)
export OPENAI_API_KEY="..."          # paid backup (platform.openai.com)
python -m streamlit run app.py
```

Model names can be changed without touching code by setting `CEREBRAS_MODEL`, `GEMINI_MODEL`, `GROQ_MODEL`, `CLAUDE_MODEL` or `OPENAI_MODEL`.

On Streamlit Community Cloud, put the same keys in the app's **Secrets**.

## Tests

```bash
python -m pytest -q          # from the repo root: engine + API + v1 tests
cd web && npm run lint && npm run build   # frontend checks
```

GitHub Actions runs both on every pull request (`.github/workflows/ci.yml`).

The engine tests use a fake LLM, so they need no key and no internet. They cover provider fallback, hallucination flagging, page correction, unit conversion, caching, cut-off answers and the accuracy report.

## Accuracy check

Download the blank answer key in the app, fill in the true values for a few papers (`material, property, value`) and upload it. Datum reports:
- **precision:** how many extracted values were right
- **recall:** how many true values it found
- **errors caught:** how many of its wrong values verification had already marked review or flagged
