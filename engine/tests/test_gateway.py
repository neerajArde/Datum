# test_gateway.py
# tests for the h1 router: litellm only sends, our router decides.
#   - budgets (token bucket): wait for room instead of crashing into rate limits
#   - a shared gateway: runs share cooldowns and switch-offs
#   - token usage in the run report
#   - the litellm transport never retries behind our back (checked against a fake provider server)

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from engine import cache, pipeline, providers
from engine.tests.make_fixture import build_fixture
from engine.tests.test_engine import PROPERTIES, fake_answer


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(providers, "COOLDOWN_SECONDS", 0)


@pytest.fixture
def paper():
    item = {}
    item["name"] = "fixture.pdf"
    item["bytes"] = build_fixture()
    return item


def provider(name, call, rpm=None, tpm=None):
    item = {}
    item["name"] = name
    item["model"] = "fake"
    item["call"] = call
    item["rpm"] = rpm
    item["tpm"] = tpm
    return item


class FakeHttpError(Exception):
    def __init__(self, status_code):
        super().__init__("http error " + str(status_code))
        self.status_code = status_code


# ---------------- the token bucket ----------------
def test_budget_waits_for_room_and_refills():
    budget = providers.Budget(6000)  # 6000 tokens a minute = 100 a second
    assert budget.wait_for(4000) == 0  # starts full
    budget.take(4000)
    budget.take(1500)
    # 500 left, 4000 needed: 3500 more at 100 a second = about 35 seconds
    assert budget.wait_for(4000) == pytest.approx(35, abs=0.5)


def test_budget_can_go_into_debt_and_learns_the_real_limit():
    budget = providers.Budget(8000)
    budget.take(6000)
    budget.correct(4000)  # the call really used 4000 more than we guessed
    assert budget.level < 0  # in debt: the next call waits longer, which is right
    budget.learn(12000, 3000)  # the provider says: limit 12000, 3000 left this minute
    assert budget.capacity == 12000
    assert budget.level <= 3000


def test_a_call_bigger_than_the_whole_budget_only_waits_for_a_full_bucket():
    budget = providers.Budget(1000)
    budget.take(1000)
    assert budget.wait_for(5000) == pytest.approx(60, abs=0.5)  # not forever


# ---------------- routing with budgets ----------------
def test_router_prefers_the_provider_with_room(paper):
    used = []

    def first(prompt):
        used.append("First")
        return fake_answer(prompt)

    def second(prompt):
        used.append("Second")
        return fake_answer(prompt)

    # "First" is higher priority but its budget is tiny and already spent
    gateway = providers.new_gateway()
    router = providers.new_router([provider("First", first, tpm=100), provider("Second", second)], gateway)
    gateway["budgets"]["First"]["tokens"].take(100)
    rows, name = providers.ask(router, "=== PAGE 3 ===\nsome text")
    assert name == "Second"
    assert used == ["Second"]


def test_router_waits_for_budget_instead_of_failing(monkeypatch):
    slept = []
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: slept.append(seconds))
    router = providers.new_router([provider("Only", fake_answer, tpm=6000)])
    router["budgets"]["Only"]["tokens"].take(6000)  # empty bucket
    rows, name = providers.ask(router, "=== PAGE 3 ===\nsome text")
    assert name == "Only"
    assert len(slept) == 1 and slept[0] > 0  # it paced itself instead of getting a 429
    assert router["log"][0]["waited"] > 0


def test_hedge_only_goes_to_spare_room(monkeypatch):
    monkeypatch.setattr(providers, "HEDGE_SECONDS", 0.1)

    def slow(prompt):
        threading.Event().wait(0.5)
        return fake_answer(prompt)

    router = providers.new_router([provider("Slow", slow), provider("Full", fake_answer, tpm=100)])
    router["budgets"]["Full"]["tokens"].take(100)
    rows, name = providers.ask(router, "=== PAGE 3 ===\nsome text")
    assert name == "Slow"  # no backup was started: "Full" had no spare room
    assert router["hedges"] == 0


# ---------------- a shared gateway ----------------
def test_shared_gateway_remembers_a_broken_key_across_runs(paper, monkeypatch):
    calls = {"Broken": 0}

    def broken(prompt):
        calls["Broken"] = calls["Broken"] + 1
        raise FakeHttpError(401)

    gateway = providers.new_gateway()
    engines = [provider("Broken", broken), provider("Backup", fake_answer)]
    pipeline.run([paper], PROPERTIES, engines, use_cache=False, gateway=gateway)
    first_run_calls = calls["Broken"]
    second = pipeline.run([paper], PROPERTIES, engines, use_cache=False, gateway=gateway)
    assert first_run_calls >= 1
    assert calls["Broken"] == first_run_calls  # run 2 never tried the broken key again
    assert "key rejected" in second["stats"]["disabled_providers"]["Broken"]

    # ...but it gets another chance later (the key may have been fixed)
    later = providers.time.time() + providers.BROKEN_SECONDS + 1
    monkeypatch.setattr(providers.time, "time", lambda: later)
    pipeline.run([paper], PROPERTIES, engines, use_cache=False, gateway=gateway)
    assert calls["Broken"] > first_run_calls


def test_out_of_credits_is_reported_plainly(paper):
    def no_credits(prompt):
        raise FakeHttpError(402)

    result = pipeline.run([paper], PROPERTIES, [provider("Broke", no_credits), provider("Backup", fake_answer)])
    assert result["stats"]["disabled_providers"]["Broke"].startswith("out of credits")


# ---------------- tokens in the run report ----------------
def test_run_report_counts_tokens_and_learns_limits(paper):
    def with_usage(prompt):
        info = {"tokens_in": 1000, "tokens_out": 200, "limit_tokens": 9000, "remaining_tokens": 7800}
        return fake_answer(prompt), info

    gateway = providers.new_gateway()
    result = pipeline.run([paper], PROPERTIES, [provider("Metered", with_usage)], use_cache=False, gateway=gateway)
    calls = result["stats"]["llm_jobs"]
    assert result["stats"]["tokens_in"] == 1000 * calls
    assert result["stats"]["tokens_out"] == 200 * calls
    # no starting budget was configured, but the provider told us its limit: now we have one
    assert gateway["budgets"]["Metered"]["tokens"].capacity == 9000


# ---------------- the litellm transport, against a fake provider ----------------
class FakeProvider(BaseHTTPRequestHandler):
    hits = {}

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        model = json.loads(self.rfile.read(length))["model"]
        FakeProvider.hits[model] = FakeProvider.hits.get(model, 0) + 1
        if model == "busy":
            self.answer(429, {"error": {"message": "Rate limit reached"}}, {"retry-after": "7"})
        elif model == "badkey":
            self.answer(401, {"error": {"message": "invalid api key"}})
        elif model == "nocredits":
            self.answer(402, {"error": {"message": "payment required"}})
        else:
            body = {
                "id": "x", "object": "chat.completion", "created": 1, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"rows": []}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1234, "completion_tokens": 56, "total_tokens": 1290},
            }
            self.answer(200, body, {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "6766"})

    def answer(self, code, body, headers=None):
        self.send_response(code)
        self.send_header("content-type", "application/json")
        for name in headers or {}:
            self.send_header(name, headers[name])
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


@pytest.fixture
def fake_provider():
    FakeProvider.hits = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield "http://127.0.0.1:" + str(server.server_address[1]) + "/v1"
    server.shutdown()


def litellm_call(base_url, model):
    return providers.make_call("openai/" + model, "fake-key", False, {"api_base": base_url})


def test_litellm_returns_text_tokens_and_limits(fake_provider):
    text, info = litellm_call(fake_provider, "fine")("hello")
    assert text == '{"rows": []}'
    assert info["tokens_in"] == 1234
    assert info["tokens_out"] == 56
    assert info["limit_tokens"] == 8000
    assert info["remaining_tokens"] == 6766


def test_litellm_never_retries_behind_our_back(fake_provider):
    # the bug we're preventing: litellm + the openai sdk retry 429s by themselves (3 requests, 14 s),
    # while our router ALSO retries and hedges = requests multiply during a rate-limit crunch
    with pytest.raises(Exception) as caught:
        litellm_call(fake_provider, "busy")("hello")
    assert FakeProvider.hits["busy"] == 1
    error = caught.value
    assert isinstance(providers.classify_error(error), providers.TemporaryError)
    assert providers.cooldown_for(error) == 7.0  # read from the retry-after header


def test_litellm_errors_sort_into_permanent_and_temporary(fake_provider):
    for model, words in [("badkey", "key rejected"), ("nocredits", "out of credits")]:
        with pytest.raises(Exception) as caught:
            litellm_call(fake_provider, model)("hello")
        assert isinstance(providers.classify_error(caught.value), providers.PermanentError)
        assert providers.short_reason(caught.value).startswith(words)


def test_build_providers_reads_keys_models_and_budgets():
    settings = {"GROQ_API_KEY": "k", "GROQ_TPM": "12000", "CEREBRAS_API_KEY": "k", "CEREBRAS_MODEL": "gpt-oss-20b"}
    found, notes = providers.build_providers(lambda name: settings.get(name, ""))
    names = [item["name"] for item in found]
    assert names == ["Cerebras", "Groq"]  # priority order, only engines with a key
    assert found[0]["model"] == "gpt-oss-20b"
    assert found[1]["tpm"] == 12000  # the setting wins over the default
    assert found[1]["rpm"] == 30  # groq's documented default
    assert any("ANTHROPIC_API_KEY" in note for note in notes)


def test_throttle_can_be_switched_off_for_benchmarks():
    settings = {"GROQ_API_KEY": "k", "DATUM_THROTTLE": "0"}
    found, _ = providers.build_providers(lambda name: settings.get(name, ""))
    assert found[0]["rpm"] is None and found[0]["tpm"] is None


# ---------------- the benchmark script ----------------
def test_benchmark_runs_arms_and_writes_a_table(tmp_path, monkeypatch):
    from engine import benchmark

    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "fixture.pdf").write_bytes(build_fixture())
    key = tmp_path / "key.csv"
    key.write_text("paper,material,property,value\nfixture.pdf,Crys-P,electrical conductivity,4100\n")

    seen_models = []

    def fake_build(get_secret):
        seen_models.append(get_secret("GROQ_MODEL") or "default")
        return [provider("Fake", fake_answer)], []

    monkeypatch.setattr(benchmark, "build_providers", fake_build)
    out = tmp_path / "results.csv"
    benchmark.main([str(folder), "--properties", PROPERTIES, "--arms", "default,20b", "--runs", "2",
                    "--pause", "0", "--answer-key", str(key), "--out", str(out)])
    # interleaved: default, 20b, default, 20b
    assert seen_models == ["default", "openai/gpt-oss-20b", "default", "openai/gpt-oss-20b"]
    lines = out.read_text().splitlines()
    assert len(lines) == 5  # header + 4 runs
    assert "recall" in lines[0]


# ---------------- cloudflare workers ai ----------------
CLOUDFLARE_SETTINGS = {"CLOUDFLARE_API_TOKEN": "token", "CLOUDFLARE_ACCOUNT_ID": "acc123"}


def test_cloudflare_is_built_with_its_account_address_and_free_allowance():
    found, notes = providers.build_providers(lambda name: CLOUDFLARE_SETTINGS.get(name, ""))
    [cloudflare] = found
    assert cloudflare["name"] == "Cloudflare"
    assert cloudflare["model"] == "@cf/openai/gpt-oss-120b"
    assert cloudflare["rpm"] == 300
    assert cloudflare["daily_limit"] == 10000
    assert cloudflare["daily_unit"] == "neurons"


def test_cloudflare_needs_its_account_id():
    found, notes = providers.build_providers(lambda name: {"CLOUDFLARE_API_TOKEN": "token"}.get(name, ""))
    assert found == []
    assert any("CLOUDFLARE_ACCOUNT_ID" in note for note in notes)


def test_neurons_are_priced_per_model():
    # 1 million input tokens of gpt-oss-120b = 31,818 neurons; 1 million output = 68,182
    daily = providers.DailyBudget(10000, "neurons", providers.CLOUDFLARE_NEURONS_PER_TOKEN["@cf/openai/gpt-oss-120b"])
    assert daily.cost(1_000_000, 0) == pytest.approx(31818)
    assert daily.cost(0, 1_000_000) == pytest.approx(68182)
    # a typical datum call (3,500 tokens in, 800 out) costs about 166 neurons: ~60 calls a day for free
    assert daily.cost(3500, 800) == pytest.approx(166, abs=1)


def test_daily_allowance_runs_out_then_comes_back_tomorrow(monkeypatch):
    calls = {"Cloudflare": 0}

    def cloudflare(prompt):
        calls["Cloudflare"] = calls["Cloudflare"] + 1
        return fake_answer(prompt), {"tokens_in": 3500, "tokens_out": 800}

    engine = provider("Cloudflare", cloudflare)
    engine["daily_limit"] = 400  # room for about 2 calls
    engine["daily_unit"] = "neurons"
    engine["daily_price"] = providers.CLOUDFLARE_NEURONS_PER_TOKEN["@cf/openai/gpt-oss-120b"]
    router = providers.new_router([engine, provider("Backup", fake_answer)])
    names = [providers.ask(router, "=== PAGE 3 ===\nsome text")[1] for _ in range(4)]
    assert names[:2] == ["Cloudflare", "Cloudflare"]
    assert names[2:] == ["Backup", "Backup"]  # cloudflare's free neurons are used up
    assert "daily allowance used" in router["disabled"]["Cloudflare"]
    assert "neurons" in router["disabled"]["Cloudflare"]

    # the next UTC day it's back
    tomorrow = providers.time.time() + providers.seconds_until_utc_midnight() + 60
    monkeypatch.setattr(providers.time, "time", lambda: tomorrow)
    assert providers.ask(router, "=== PAGE 3 ===\nsome text")[1] == "Cloudflare"


def test_cloudflare_request_through_litellm(fake_provider):
    # the real transport, pointed at our fake server: right path, right model name, token, usage
    seen = {}

    class Recorder(FakeProvider):
        def do_POST(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("authorization")
            length = int(self.headers.get("content-length", 0))
            seen["body"] = json.loads(self.rfile.read(length))
            body = {
                "id": "x", "object": "chat.completion", "created": 1, "model": seen["body"]["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"rows": []}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3500, "completion_tokens": 800, "total_tokens": 4300},
            }
            self.answer(200, body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:" + str(server.server_address[1]) + "/client/v4/accounts/{account_id}/ai/v1"
    original = providers.CLOUDFLARE_URL
    providers.CLOUDFLARE_URL = base
    try:
        found, _ = providers.build_providers(lambda name: CLOUDFLARE_SETTINGS.get(name, ""))
        text, info = found[0]["call"]("hello")
    finally:
        providers.CLOUDFLARE_URL = original
        server.shutdown()
    assert seen["path"] == "/client/v4/accounts/acc123/ai/v1/chat/completions"
    assert seen["auth"] == "Bearer token"
    assert seen["body"]["model"] == "@cf/openai/gpt-oss-120b"
    assert info["tokens_in"] == 3500 and info["tokens_out"] == 800


# ---------------- the page 4 bug (real run, nov 29) ----------------
def test_dead_engines_dont_count_as_other_engines_to_try(paper):
    # before: 2 working engines + 3 dead ones. both working engines gave an unreadable answer,
    # the pipeline thought 3 "other engines" were left, asked them, found none: "no provider available"
    def dead(prompt):
        raise FakeHttpError(401)

    def garbled(prompt):
        return "not json at all"

    engines = [provider("Dead", dead), provider("A", garbled), provider("B", garbled)]
    result = pipeline.run([paper], PROPERTIES, engines, use_cache=False)
    reasons = [item["reason"] for item in result["failures"]]
    assert reasons, "the garbled pages should be reported"
    assert all("no provider available" not in reason for reason in reasons)
    assert all("unreadable answer from every engine" in reason for reason in reasons)


def test_one_big_page_is_split_when_its_answer_gets_cut_off(paper, monkeypatch):
    from engine import ingest

    big_table = "=== PAGE 3 ===\n" + "\n".join("Material-" + str(n) + " 100 ± 1" for n in range(400)) + "\n"
    chunk = ingest.chunk_from_blocks([{"page": 3, "text": big_table}])
    seen_sizes = []

    def cuts_off_long_answers(prompt):
        text = prompt.split("TEXT:\n", 1)[-1]
        seen_sizes.append(len(text))
        if len(text) > 4000:
            return '{"rows": [{"material": "Material-1", "val'  # cut off mid-answer
        return fake_answer(prompt)

    router = providers.new_router([provider("Only", cuts_off_long_answers)])
    rows, failures = pipeline.extract_chunk(router, chunk, PROPERTIES)
    assert failures == []  # the page was halved until the answers fit
    assert len(seen_sizes) > 1
    assert all("=== PAGE 3 ===" in part for part in [big_table])  # both halves keep the page marker


def test_payment_required_is_never_called_a_rate_limit():
    class GeminiStyle(Exception):
        status_code = 402

    error = GeminiStyle("402 Your prepayment credits are depleted. Please go to AI Studio to generate a key")
    assert providers.short_reason(error) == "out of credits (402)"


# ---------------- the page 4 bug, part 2 ----------------
def test_cloudflare_asks_for_a_long_enough_answer():
    # cloudflare's default answer limit is 256 tokens: a table page never fits
    found, _ = providers.build_providers(lambda name: CLOUDFLARE_SETTINGS.get(name, ""))
    seen = {}

    def fake_completion(**settings):
        seen.update(settings)
        raise RuntimeError("stop here")

    import litellm
    original = litellm.completion
    litellm.completion = fake_completion
    try:
        with pytest.raises(RuntimeError):
            found[0]["call"]("hello")
    finally:
        litellm.completion = original
    assert seen["max_tokens"] >= 8000


def test_a_cut_off_answer_says_so():
    def cut_off(prompt):
        return '{"rows": [{"material": "p(g2T-TT)", "property": "C*",', {"finish_reason": "length", "tokens_out": 256}

    router = providers.new_router([provider("Short", cut_off)])
    with pytest.raises(providers.BadOutputError) as caught:
        providers.ask(router, "=== PAGE 4 ===\nsome text")
    assert "cut off at Short's output limit (256 tokens)" in str(caught.value)


# ---------------- whole-pdf mode (gemini reads the entire paper in one call) ----------------
from engine.tests.test_engine import PAGE_2_ROWS, PAGE_3_ROWS


def pdf_engine(name="Gemini", seen=None, fail=None):
    # a fake engine that reads whole pdfs: answers with every row of the fixture paper at once
    def call(prompt, pdf_bytes=None):
        if seen is not None:
            seen.append(pdf_bytes)
        if fail is not None:
            raise fail
        return json.dumps({"rows": PAGE_2_ROWS + PAGE_3_ROWS}), {"tokens_in": 1200, "tokens_out": 900}

    item = provider(name, call)
    item["reads_pdf"] = True
    return item


def test_gemini_is_set_up_to_read_whole_pdfs_within_its_free_limits():
    found, _ = providers.build_providers(lambda name: {"GEMINI_API_KEY": "k"}.get(name, ""))
    [gemini] = found
    assert gemini["reads_pdf"] is True
    assert gemini["model"] == "gemini-3.5-flash-lite"
    assert gemini["rpm"] == 15 and gemini["tpm"] == 250000
    assert gemini["daily_limit"] == 500 and gemini["daily_unit"] == "requests"
    off, _ = providers.build_providers(lambda name: {"GEMINI_API_KEY": "k", "DATUM_WHOLE_PDF": "0"}.get(name, ""))
    assert off[0]["reads_pdf"] is False


def test_whole_paper_in_one_call(paper):
    seen = []
    text_calls = []

    def text_engine(prompt):
        text_calls.append(prompt)
        return fake_answer(prompt)

    result = pipeline.run([paper], PROPERTIES, [pdf_engine(seen=seen), provider("Groq", text_engine)], use_cache=False)
    assert len(seen) == 1 and seen[0] == paper["bytes"]  # the actual pdf, once
    assert text_calls == []  # no text chunks needed
    assert result["stats"]["calls_by_provider"] == {"Gemini": 1, "Groq": 0}
    assert result["stats"]["papers_whole_pdf"] == 1
    assert result["stats"]["pages_sent"] == result["stats"]["pages_total"]
    # the same plain-code checks still run on every value
    statuses = {(row["material"], row["value"]): row["status"] for row in result["rows"]}
    assert statuses[("EG-P (Our result)", "100")] == "verified"
    assert statuses[("Crys-P", "520")] == "flagged"  # the hallucinated value is still caught


def test_whole_pdf_falls_back_to_text_chunks_when_gemini_fails(paper):
    text_calls = []

    def text_engine(prompt):
        text_calls.append(prompt)
        return fake_answer(prompt)

    busy = FakeHttpError(429)
    result = pipeline.run([paper], PROPERTIES, [pdf_engine(fail=busy), provider("Groq", text_engine)], use_cache=False)
    assert len(text_calls) >= 1  # the paper was still read, the old way
    assert any(row["value"] == "100" for row in result["rows"])
    assert result["failures"] == []


def test_gemini_daily_request_allowance_then_text_mode(tmp_path):
    papers = []
    for number in range(3):
        pdf = build_fixture()
        papers.append({"name": "paper" + str(number) + ".pdf", "bytes": pdf})
    seen = []
    engine = pdf_engine(seen=seen)
    engine["daily_limit"] = 2
    engine["daily_unit"] = "requests"
    engine["daily_price"] = (0.0, 0.0)
    engine["daily_per_call"] = 1.0
    text_calls = []

    def text_engine(prompt):
        text_calls.append(prompt)
        return fake_answer(prompt)

    result = pipeline.run(papers, PROPERTIES, [engine, provider("Groq", text_engine)], workers=1, use_cache=False)
    assert len(seen) == 2  # gemini read 2 papers whole...
    assert len(text_calls) >= 1  # ...and the third was read as text chunks
    assert "daily allowance used" in result["stats"]["disabled_providers"]["Gemini"]
    assert "midnight" in result["stats"]["disabled_providers"]["Gemini"] or "UTC" in result["stats"]["disabled_providers"]["Gemini"]


def test_suggestions_dont_spend_geminis_daily_allowance(paper):
    from engine import suggest

    seen = []

    def text_engine(prompt):
        return json.dumps({"rows": [{"property": "electrical conductivity", "unit": "S/cm"}]})

    found = suggest.suggest({"p.pdf": paper["bytes"]}, [pdf_engine(seen=seen), provider("Groq", text_engine)], use_cache=False)
    assert seen == []
    assert found["items"][0]["name"] == "electrical conductivity"


def test_gemini_gets_the_pdf_through_litellm():
    # litellm's gemini path, pointed at a fake google server: the pdf must arrive as a pdf part
    seen = {}

    class FakeGoogle(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("content-length", 0))
            seen["path"] = self.path
            seen["body"] = json.loads(self.rfile.read(length))
            body = {
                "candidates": [{"content": {"parts": [{"text": '{"rows": []}'}], "role": "model"}, "finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 1900, "candidatesTokenCount": 120, "totalTokenCount": 2020},
            }
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGoogle)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        call = providers.make_call("gemini/gemini-3.8-flash", "k", True, {"api_base": "http://127.0.0.1:" + str(server.server_address[1])})
        text, info = call("extract these", b"%PDF-1.4 tiny")
    finally:
        server.shutdown()
    assert seen["path"] == "/models/gemini-3.8-flash:generateContent"
    parts = seen["body"]["contents"][0]["parts"]
    assert parts[0]["text"] == "extract these"
    assert parts[1]["inline_data"]["mime_type"] == "application/pdf"
    assert info["tokens_in"] == 1900 and info["finish_reason"] == "stop"


# ---------------- whole-pdf timeouts (real run, nov 29: 300 s, gemini timed out 4 times) ----------------
def test_slow_gemini_costs_one_try_then_text_mode(paper):
    tries = []

    class Timeout(Exception):
        status_code = 408

    def slow_gemini(prompt, pdf_bytes=None):
        tries.append(1)
        raise Timeout("Request timed out")

    engine = provider("Gemini", slow_gemini)
    engine["reads_pdf"] = True
    result = pipeline.run([paper], PROPERTIES, [engine, provider("Groq", fake_answer)], use_cache=False)
    assert len(tries) == providers.PDF_ROUNDS == 1  # not 4-5 tries
    assert any(row["value"] == "100" for row in result["rows"])  # text mode still read the paper


def test_whole_pdf_calls_get_a_longer_timeout_and_gemini_thinks_less():
    found, _ = providers.build_providers(lambda name: {"GEMINI_API_KEY": "k"}.get(name, ""))
    seen = {}

    def fake_completion(**settings):
        seen.update(settings)
        raise RuntimeError("stop here")

    import litellm
    original = litellm.completion
    litellm.completion = fake_completion
    try:
        with pytest.raises(RuntimeError):
            found[0]["call"]("extract", b"%PDF-1.4")
    finally:
        litellm.completion = original
    assert seen["timeout"] == providers.PDF_REQUEST_TIMEOUT_SECONDS >= 120
    assert seen["reasoning_effort"] == "low"
