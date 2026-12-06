# pipeline.py
# runs the whole thing:  pdfs -> pages -> (whole pdf, or text chunks) -> llm (in parallel) -> verify -> table
#
# two ways to read a paper:
#   whole-pdf mode: an engine that can SEE pdfs (gemini) gets the entire paper in ONE call.
#                   it reads tables as tables, and a page costs it only 258 tokens
#   text mode:      the pdf's text is filtered and cut into chunks of a few pages, one call each,
#                   run in parallel across engines. used when no pdf engine is available,
#                   when its daily allowance is used up, or when it fails on a paper
# either way, every value is then checked against the pdf's text in plain code (verify).

import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import cache
from .ingest import can_split, fingerprint, make_chunks, property_words, read_pages, split_chunk, split_page
from .prompt import build_pdf_prompt, build_prompt
from .providers import PDF_ROUNDS, AllProvidersFailed, BadOutputError, ask, live_providers, new_gateway, new_router
from .schema import clean_llm_row
from .text_tools import normalize
from .verify import verify_row

DEFAULT_WORKERS = 4

# whole-pdf mode only for pdfs up to this size (they're sent inside the request itself)
MAX_WHOLE_PDF_BYTES = 20 * 1024 * 1024
# what one page costs a pdf-reading engine, in tokens (gemini's documented number)
TOKENS_PER_PDF_PAGE = 258


def failure(chunk, reason):
    info = {}
    info["pages"] = ", ".join(str(p) for p in chunk["pages"])
    info["reason"] = reason[:300]
    return info


def extract_chunk(router, chunk, target_properties, skip=None):
    # one llm job. returns (raw rows, failures)
    # skip: engines that already gave an unreadable answer for this exact text
    prompt = build_prompt(chunk["text"], target_properties)
    try:
        rows, provider_name = ask(router, prompt, skip)
    except BadOutputError as error:
        # an unreadable answer has two possible causes:
        #   1. the chunk had too much in it and the answer got cut off -> split it
        #   2. that engine just struggles with this text -> give it to a DIFFERENT engine
        if can_split(chunk):
            # several pages: split between pages. one big page (a long table): split the page itself
            if len(chunk["blocks"]) > 1:
                left, right = split_chunk(chunk)
            else:
                left, right = split_page(chunk)
            left_rows, left_failures = extract_chunk(router, left, target_properties)
            right_rows, right_failures = extract_chunk(router, right, target_properties)
            return left_rows + right_rows, left_failures + right_failures

        tried = set(skip or [])
        tried.add(getattr(error, "provider", ""))
        # only count engines that can really answer right now (not dead keys, not out of credits)
        others = [name for name in live_providers(router) if name not in tried]
        if len(others) > 0:
            return extract_chunk(router, chunk, target_properties, tried)
        return [], [failure(chunk, "unreadable answer from every engine: " + str(error))]
    except AllProvidersFailed as error:
        return [], [failure(chunk, "all providers failed: " + str(error))]

    return clean_rows(rows, provider_name), []


def clean_rows(rows, provider_name):
    cleaned = []
    for raw in rows:
        row = clean_llm_row(raw)
        row["provider"] = provider_name
        cleaned.append(row)
    return cleaned


def extract_whole_paper(pdf_router, text_router, paper_bytes, info, words, target_properties, filter_pages):
    # one call with the whole pdf. if that fails (allowance used up, cut-off answer, engine down),
    # fall back to text mode for this paper so it still gets read.
    # returns (raw rows, failures, how it was read: "pdf" or "text")
    pages = info["pages"]
    try:
        prompt = build_pdf_prompt(target_properties)
        rows, provider_name = ask(
            pdf_router, prompt, attachment=paper_bytes, extra_tokens=TOKENS_PER_PDF_PAGE * len(pages), rounds=PDF_ROUNDS
        )
        return clean_rows(rows, provider_name), [], "pdf"
    except (AllProvidersFailed, BadOutputError):
        pass

    if len(text_router["providers"]) == 0:
        chunk = {"pages": [page["page"] for page in pages]}
        return [], [failure(chunk, "the pdf engine failed and no text engine is set up")], "text"

    chunks, pages_kept = make_chunks(pages, words, filter_pages)
    info["pages_sent"] = pages_kept
    rows = []
    failures = []
    for chunk in chunks:
        chunk_rows, chunk_failures = extract_chunk(text_router, chunk, target_properties)
        rows.extend(chunk_rows)
        failures.extend(chunk_failures)
    return rows, failures, "text"


def remove_duplicates(rows):
    # the llm sometimes lists the same value twice
    seen = []
    unique = []
    for row in rows:
        signature = (
            row["paper"],
            normalize(row["material"]),
            normalize(row["property"]),
            normalize(row["value"]),
            normalize(row["error"]),
            normalize(row["unit"]),
            str(row["page"]),
        )
        if signature in seen:
            continue
        seen.append(signature)
        unique.append(row)
    return unique


# the five stages the ui shows, in order. each one is reported when it REALLY starts
STAGES = ["ingest", "filter", "extract", "verify", "assemble"]


def run(papers, target_properties, providers, workers=DEFAULT_WORKERS,
        filter_pages=True, use_cache=True, on_progress=None, on_stage=None, gateway=None):
    # papers: list of {"name": file name, "bytes": pdf bytes}
    # gateway: routing state shared with other runs (see providers.new_gateway). None = a fresh one
    # on_progress(done, total, message): called from THIS thread, safe for streamlit
    # on_stage(stage, detail): called when a stage starts or makes progress (see STAGES)
    start_time = time.time()
    if gateway is None:
        gateway = new_gateway()
    # engines that read whole pdfs get whole papers; the rest get text chunks.
    # (pdf engines are kept OFF text chunks while others exist: their small daily allowance is for whole papers)
    pdf_providers = [provider for provider in providers if provider.get("reads_pdf")]
    text_providers = [provider for provider in providers if not provider.get("reads_pdf")]
    if len(text_providers) == 0:
        text_providers = providers
    router = new_router(text_providers, gateway)
    pdf_router = new_router(pdf_providers, gateway) if pdf_providers else None
    words = property_words(target_properties)

    def stage(name, detail):
        if on_stage is not None:
            on_stage(name, detail)

    # ---- stage 1, ingest: read every pdf, reuse cached answers where we can ----
    infos = []
    count = len(papers)
    for index in range(count):
        paper = papers[index]
        stage("ingest", "Reading " + paper["name"] + " (" + str(index + 1) + " of " + str(count) + ")")
        info = {}
        info["name"] = paper["name"]
        info["pages"] = read_pages(paper["bytes"])
        info["whole_pdf"] = pdf_router is not None and len(paper["bytes"]) <= MAX_WHOLE_PDF_BYTES
        info["fingerprint"] = fingerprint(paper["bytes"])
        mode = "pdf" if info["whole_pdf"] else ""
        info["cache_key"] = cache.cache_key(info["fingerprint"], target_properties, filter_pages, mode)
        info["raw_rows"] = []
        info["failures"] = []
        info["pages_sent"] = 0
        info["from_cache"] = False

        cached_rows = None
        if use_cache:
            cached_rows = cache.load(info["cache_key"])
        if cached_rows is not None:
            info["raw_rows"] = cached_rows
            info["from_cache"] = True
        infos.append(info)

    # ---- stage 2, filter: keep only the parts of pages that mention the properties ----
    jobs = []
    pages_total = 0
    pages_kept_total = 0
    for paper_index in range(len(infos)):
        info = infos[paper_index]
        if info["from_cache"]:
            continue
        if info["whole_pdf"]:
            # the whole paper goes in one call: nothing to filter or cut
            info["pages_sent"] = len(info["pages"])
            pages_total = pages_total + len(info["pages"])
            pages_kept_total = pages_kept_total + len(info["pages"])
            jobs.append((paper_index, None))
            continue
        stage("filter", "Finding relevant pages in " + info["name"])
        chunks, pages_kept = make_chunks(info["pages"], words, filter_pages)
        info["pages_sent"] = pages_kept
        pages_total = pages_total + len(info["pages"])
        pages_kept_total = pages_kept_total + pages_kept
        for chunk in chunks:
            jobs.append((paper_index, chunk))
    reused = sum(1 for info in infos if info["from_cache"])
    if pages_total > 0:
        stage("filter", "Kept " + str(pages_kept_total) + " of " + str(pages_total) + " pages")
    else:
        stage("filter", "All " + str(reused) + " paper(s) already read before")

    # ---- stage 3, extract: send the llm jobs in parallel ----
    total = len(jobs)
    done = 0
    if total > 0:
        stage("extract", "Extracting values · 0 of " + str(total) + " parts")
    else:
        stage("extract", "Reusing earlier results")
    if on_progress is not None:
        on_progress(0, total, "starting")

    if total > 0:
        if len(providers) == 0:
            for paper_index, chunk in jobs:
                infos[paper_index]["failures"].append(failure(chunk, "no llm provider configured"))
        else:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                future_to_job = {}
                for paper_index, chunk in jobs:
                    if chunk is None:
                        future = pool.submit(
                            extract_whole_paper, pdf_router, router, papers[paper_index]["bytes"],
                            infos[paper_index], words, target_properties, filter_pages,
                        )
                    else:
                        future = pool.submit(extract_chunk, router, chunk, target_properties)
                    future_to_job[future] = (paper_index, chunk)

                # as_completed hands us each job the moment it finishes
                for future in as_completed(future_to_job):
                    paper_index, chunk = future_to_job[future]
                    info = infos[paper_index]
                    try:
                        if chunk is None:
                            rows, failures, read_as = future.result()
                            if read_as == "text":
                                # it fell back to text mode: cache it as a text-mode answer
                                info["whole_pdf"] = False
                                info["cache_key"] = cache.cache_key(info["fingerprint"], target_properties, filter_pages)
                        else:
                            rows, failures = future.result()
                    except Exception as error:
                        rows = []
                        whole = {"pages": [page["page"] for page in info["pages"]]}
                        failures = [failure(chunk or whole, "unexpected error: " + str(error))]
                    info["raw_rows"].extend(rows)
                    info["failures"].extend(failures)

                    done = done + 1
                    stage("extract", "Extracting values · " + str(done) + " of " + str(total) + " parts")
                    if on_progress is not None:
                        where = "whole paper" if chunk is None else "pages " + ", ".join(str(p) for p in chunk["pages"])
                        on_progress(done, total, info["name"] + " · " + where)

    # save answers for papers that fully succeeded (so next time is instant)
    for info in infos:
        if use_cache and not info["from_cache"] and len(info["failures"]) == 0:
            cache.save(info["cache_key"], info["raw_rows"])

    # ---- stage 4, verify: check every row against its own paper, in plain code ----
    value_count = sum(len(info["raw_rows"]) for info in infos)
    stage("verify", "Checking " + str(value_count) + " values against the PDFs")
    table = []
    for info in infos:
        materials = []
        for raw in info["raw_rows"]:
            materials.append(raw.get("material", ""))
        for raw in info["raw_rows"]:
            table.append(verify_row(raw, info["pages"], info["name"], target_properties, materials))
    table = remove_duplicates(table)

    # ---- stage 5, assemble: one table plus the numbers behind it ----
    stage("assemble", "Building the table")

    # ---- stats for the ui (and for the "how fast is it" slide) ----
    failures = []
    for info in infos:
        for item in info["failures"]:
            item_with_paper = {}
            item_with_paper["paper"] = info["name"]
            item_with_paper["pages"] = item["pages"]
            item_with_paper["reason"] = item["reason"]
            failures.append(item_with_paper)

    stats = {}
    stats["papers"] = len(infos)
    stats["pages_total"] = sum(len(info["pages"]) for info in infos)
    stats["pages_sent"] = sum(info["pages_sent"] for info in infos)
    stats["papers_from_cache"] = sum(1 for info in infos if info["from_cache"])
    stats["llm_jobs"] = total
    # both routers (text chunks + whole pdfs) share one gateway; add up their reports
    calls = dict(router["calls"])
    log = list(router["log"])
    hedges = router["hedges"]
    if pdf_router is not None:
        for name in pdf_router["calls"]:
            calls[name] = calls.get(name, 0) + pdf_router["calls"][name]
        log = log + list(pdf_router["log"])
        hedges = hedges + pdf_router["hedges"]
    stats["calls_by_provider"] = calls
    stats["disabled_providers"] = dict(router["disabled"])
    stats["call_log"] = log
    stats["papers_whole_pdf"] = sum(1 for info in infos if info.get("whole_pdf") and not info["from_cache"])
    stats["seconds"] = round(time.time() - start_time, 1)

    # the efficiency report: where did the time and tokens go?
    tokens_in = 0
    tokens_out = 0
    rate_limited = 0
    failed = 0
    waited = 0.0
    for entry in stats["call_log"]:
        tokens_in = tokens_in + (entry.get("tokens_in") or 0)
        tokens_out = tokens_out + (entry.get("tokens_out") or 0)
        waited = waited + (entry.get("waited") or 0)
        if entry["outcome"].startswith("rate limited"):
            rate_limited = rate_limited + 1
        if entry["outcome"] not in ["answered", "unreadable answer"]:
            failed = failed + 1
    stats["tokens_in"] = tokens_in
    stats["tokens_out"] = tokens_out
    stats["rate_limited"] = rate_limited
    stats["failed_calls"] = failed
    stats["hedges"] = hedges
    stats["waited_seconds"] = round(waited, 1)

    result = {}
    result["rows"] = table
    result["failures"] = failures
    result["stats"] = stats
    return result
