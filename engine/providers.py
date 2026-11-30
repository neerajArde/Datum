# providers.py
# stage 3 helper: talk to the llms.
#
# two layers live here, and each decision has exactly ONE owner:
#
#   transport (litellm):  prompt in -> answer text + token usage out, for any provider.
#                         litellm only SENDS the request. its retries are switched off
#                         (num_retries=0, max_retries=0), so it never retries behind our back.
#
#   decisions (us):       who gets the call, when to wait, when to hedge, when to retry.
#     - budgets: every provider has a per-minute allowance (requests and tokens). we wait for
#       room BEFORE calling instead of crashing into the limit and cooling down after (token bucket)
#     - the least busy provider with room goes first
#     - if it hasnt answered after HEDGE_SECONDS, ALSO ask the next provider (only if that one
#       has spare room right now) and take whichever answers first (a "race")
#     - if one is busy (429 / 503 / timeout) it "cools down" for a bit and we hop to the next
#     - if one is broken (bad key, no credits, wrong model name) it is switched off for a while
#
# the state behind those decisions (cooldowns, budgets, calls in flight) can be SHARED by every
# run on the server (see new_gateway), because rate limits belong to the api key, not to a run.
#
# every call is timed and logged with its tokens, so the app can show exactly where time went.

import base64
import json
import os
import re
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

# model names. you can override any of them with an environment variable
# (or streamlit secret) of the same name, without touching code.
DEFAULT_MODELS = {
    "CEREBRAS_MODEL": "gpt-oss-120b",
    # flash-lite: reads a whole 7-page paper in ~6 s. the full 3.8 / 3.7 flash models were
    # overloaded on the free tier ("503 high demand") when we tested them (nov 29)
    "GEMINI_MODEL": "gemini-3.5-flash-lite",
    "GROQ_MODEL": "openai/gpt-oss-120b",
    "CLAUDE_MODEL": "claude-haiku-5-5",
    "OPENAI_MODEL": "gpt-5-mini",
    # same model as groq and cerebras on purpose: when every engine runs the same model, accuracy
    # doesn't depend on WHICH engine answered, and the prompt is tuned for one model's habits
    "CLOUDFLARE_MODEL": "@cf/openai/gpt-oss-120b",
}

# cerebras and groq speak the same "language" as openai, just at a different address
CEREBRAS_URL = "https://api.cerebras.ai/v1"
GROQ_URL = "https://api.groq.com/openai/v1"
# cloudflare's openai-compatible address includes your account id
CLOUDFLARE_URL = "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"

# cloudflare workers ai doesn't count tokens against its free tier, it counts "neurons":
# its own unit of compute. 10,000 neurons a day are free, reset at 00:00 UTC.
# price per token, in neurons, from developers.cloudflare.com/workers-ai/platform/pricing (checked nov 2026).
# (input, output). a model missing here gets no daily budget: set CLOUDFLARE_DAILY_PRICE to add one.
CLOUDFLARE_FREE_NEURONS_PER_DAY = 10000
CLOUDFLARE_MAX_TOKENS = 16000
CLOUDFLARE_NEURONS_PER_TOKEN = {
    "@cf/openai/gpt-oss-120b": (0.031818, 0.068182),
    "@cf/openai/gpt-oss-20b": (0.018182, 0.027273),
}

# healthy calls take 1-5 s, so anything past this is a stuck call
REQUEST_TIMEOUT_SECONDS = 45
# a WHOLE paper in one call takes much longer (the model reads every page, then writes every row).
# 45 s cut gemini off on a 7-page paper 4 times in a row (real run, nov 29)
PDF_REQUEST_TIMEOUT_SECONDS = 150
# whole-pdf mode tries ONCE, then the paper is read as text chunks instead. a whole paper that timed out
# would most likely time out again, and the fallback works, so one try caps the worst-case extra wait
PDF_ROUNDS = 1

# if the provider we asked hasnt answered after this long, start the next one too
# (healthy cerebras / groq calls take about 1 s)
HEDGE_SECONDS = 8

# how long a provider is skipped after a problem, depending on the problem.
# rate limits (429) on free tiers reset within seconds, so we only step aside briefly
COOLDOWN_SECONDS = 20          # timeouts and unknown problems
BUSY_COOLDOWN_SECONDS = 8      # 500 / 503 "overloaded"
RATE_LIMIT_COOLDOWN_SECONDS = 3  # 429, unless the provider tells us how long to wait
MAX_COOLDOWN_SECONDS = 30

# an engine that fails this many times in a row is switched off for the rest of the run
MAX_FAILS_IN_A_ROW = 4

# how many times we go around the whole provider list before giving up on a chunk
ROUNDS = 5

# a provider switched off because it's broken (bad key, no credits) gets another chance after this long,
# so topping up credits doesn't need a server restart
BROKEN_SECONDS = 600
# a provider that failed MAX_FAILS_IN_A_ROW times sits out this long
STRUGGLING_SECONDS = 60

# budgets (token bucket). the budget check needs a token count BEFORE the call, so we estimate:
# ~3.5 characters per token for english with numbers, plus room for the answer.
# after the call the real numbers from the provider correct the estimate.
CHARS_PER_TOKEN = 3.5
ANSWER_TOKENS_GUESS = 1500

# http codes that mean "try again later" rather than "this will never work"
TEMPORARY_CODES = [408, 409, 425, 429, 500, 502, 503, 504, 529]
TEMPORARY_WORDS = [
    "unavailable", "overloaded", "resource_exhausted", "rate limit", "rate_limit",
    "timeout", "timed out", "connection", "high demand", "try again",
]


class TemporaryError(Exception):
    # provider is busy / rate limited / slow. worth trying again or hopping
    pass


class PermanentError(Exception):
    # bad key, wrong model name... retrying the same provider wont help
    pass


class BadOutputError(Exception):
    # .provider is filled in by the router, so the pipeline can ask a DIFFERENT engine next time
    # provider answered, but not with valid json (often: answer got cut off)
    pass


class AllProvidersFailed(Exception):
    pass


# ---------------------------------------------------------
# turning errors and answers into something we understand
# ---------------------------------------------------------
def classify_error(error):
    message = str(error)

    # each sdk stores the http code in a different place
    code = getattr(error, "status_code", None)
    if code is None:
        code = getattr(error, "code", None)

    if isinstance(code, int):
        if code in TEMPORARY_CODES:
            return TemporaryError(message[:300])
        return PermanentError(message[:300])

    lower = message.lower()
    for word in TEMPORARY_WORDS:
        if word in lower:
            return TemporaryError(message[:300])

    # unknown problem: treat it as temporary, the router will hop anyway
    return TemporaryError(message[:300])


def parse_rows(text):
    # the answer should be {"rows": [...]}, but models sometimes wrap it
    # in ```json fences or add a sentence, so we dig the json out
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()

    data = None
    try:
        data = json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise BadOutputError("no json in the answer, it started with: " + text[:80].replace("\n", " "))
        try:
            data = json.loads(text[start:end + 1])
        except Exception:
            raise BadOutputError("broken json, answer started with: " + text[:80].replace("\n", " "))

    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        if "rows" in data:
            rows = data["rows"]
        elif "material" in data:
            rows = [data]

    if not isinstance(rows, list):
        raise BadOutputError("'rows' is not a list")

    clean = []
    for row in rows:
        if isinstance(row, dict):
            clean.append(row)
    return clean


# ---------------------------------------------------------
# transport: one function for every provider, through litellm
# ---------------------------------------------------------
# litellm downloads a model price list when imported; use the copy inside the package instead
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# every provider datum knows. a provider only turns on if its key exists.
# order = priority: paid engines first (only used if their key exists, and their limits are far
# higher than free tiers), then the fast free engines, gemini last.
#   prefix:    how litellm names the provider ("anthropic/" + model name)
#   api_base:  for providers that speak openai's format at their own address (cerebras, groq).
#              we use litellm's plain openai path for them: it's what v1 used and it keeps the
#              rate-limit headers (litellm's own groq path dropped them when we tested it)
#   json_mode: ask for strict json. only where we know every model supports it;
#              for the others the prompt already demands json and parse_rows cleans it up
#   rpm / tpm: requests and tokens per minute, the starting budget. None = unknown,
#              so we don't throttle until the provider tells us its limit in a response.
#              override any of them with a setting, e.g. GROQ_TPM=12000
RECIPES = [
    {"name": "Claude", "key": "ANTHROPIC_API_KEY", "model_setting": "CLAUDE_MODEL", "prefix": "anthropic/", "json_mode": False, "rpm": None, "tpm": None},
    {"name": "OpenAI", "key": "OPENAI_API_KEY", "model_setting": "OPENAI_MODEL", "prefix": "openai/", "json_mode": True, "rpm": None, "tpm": None},
    {"name": "Cerebras", "key": "CEREBRAS_API_KEY", "model_setting": "CEREBRAS_MODEL", "prefix": "openai/", "api_base": CEREBRAS_URL, "json_mode": False, "rpm": None, "tpm": None},
    # groq's documented base limits for gpt-oss-120b (console.groq.com/docs/rate-limits, checked nov 2026).
    # your account's real limits can differ; groq also sends them back with every answer and we learn them
    {"name": "Groq", "key": "GROQ_API_KEY", "model_setting": "GROQ_MODEL", "prefix": "openai/", "api_base": GROQ_URL, "json_mode": False, "rpm": 30, "tpm": 8000},
    # cloudflare: free daily allowance in neurons (see above), 300 requests a minute for free-tier
    # text models (developers.cloudflare.com/workers-ai/platform/limits). it sends no token-limit headers
    {"name": "Cloudflare", "key": "CLOUDFLARE_API_TOKEN", "model_setting": "CLOUDFLARE_MODEL", "prefix": "openai/", "api_base": CLOUDFLARE_URL, "json_mode": False, "rpm": 300, "tpm": None},
    # gemini reads whole pdfs (it SEES the pages, 258 tokens a page), so it gets whole papers in one call.
    # free tier limits for gemini 3.5 flash lite, read from your ai studio rate-limit page (nov 2026):
    # 15 requests a minute, 250k input tokens a minute, 500 requests a DAY (resets at midnight pacific).
    # if you switch GEMINI_MODEL, set GEMINI_RPM / GEMINI_TPM / GEMINI_RPD to that model's limits
    # (e.g. gemini-3.8-flash: 5 / 250000 / 20)
    {"name": "Gemini", "key": "GEMINI_API_KEY", "model_setting": "GEMINI_MODEL", "prefix": "gemini/", "json_mode": True, "rpm": 15, "tpm": 250000,
     "reads_pdf": True, "requests_per_day": 500, "day_starts_utc_offset": -8},
]


def to_number(value):
    # "7000" -> 7000.0, anything unreadable -> None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def make_call(model, api_key, json_mode, extra_settings=None):
    # returns a function: prompt -> (answer text, info about the call)
    # info = {"tokens_in", "tokens_out", "limit_tokens", "remaining_tokens"} (None when unknown)
    import litellm

    litellm.suppress_debug_info = True  # no "give feedback" banners in our logs

    def call(prompt, pdf_bytes=None):
        settings = {}
        settings["model"] = model
        settings["api_key"] = api_key
        if pdf_bytes is None:
            settings["messages"] = [{"role": "user", "content": prompt}]
        else:
            # whole-pdf mode: the instructions + the pdf itself, so the model can SEE the tables
            pdf_text = "data:application/pdf;base64," + base64.b64encode(pdf_bytes).decode("ascii")
            content = []
            content.append({"type": "text", "text": prompt})
            content.append({"type": "file", "file": {"file_data": pdf_text}})
            settings["messages"] = [{"role": "user", "content": content}]
        settings["timeout"] = REQUEST_TIMEOUT_SECONDS
        if pdf_bytes is not None:
            settings["timeout"] = PDF_REQUEST_TIMEOUT_SECONDS  # a whole paper takes longer than a chunk
        # OUR router owns retries. without these two lines litellm (and the openai sdk under it)
        # quietly retry rate limits by themselves: we measured 3 requests and 14 s for ONE call
        settings["num_retries"] = 0
        settings["max_retries"] = 0
        # if a provider doesnt support a setting (like json mode), drop it instead of failing
        settings["drop_params"] = True
        if json_mode:
            settings["response_format"] = {"type": "json_object"}
        if extra_settings:
            for name in extra_settings:
                settings[name] = extra_settings[name]

        response = litellm.completion(**settings)
        text = response.choices[0].message.content or ""

        info = {}
        # "stop" = the model finished. "length" = it hit the output limit and was CUT OFF mid-answer
        info["finish_reason"] = getattr(response.choices[0], "finish_reason", None)
        usage = getattr(response, "usage", None)
        info["tokens_in"] = getattr(usage, "prompt_tokens", None)
        info["tokens_out"] = getattr(usage, "completion_tokens", None)
        # providers like groq and openai say how much of the per-minute token budget is left
        hidden = getattr(response, "_hidden_params", None) or {}
        headers = hidden.get("additional_headers") or {}
        info["limit_tokens"] = to_number(headers.get("llm_provider-x-ratelimit-limit-tokens"))
        info["remaining_tokens"] = to_number(headers.get("llm_provider-x-ratelimit-remaining-tokens"))
        return text, info

    return call


def build_providers(get_secret):
    # get_secret(name) -> the key/value or "" (so this file doesnt depend on streamlit)
    # returns (providers in priority order, notes about anything skipped)
    providers = []
    notes = []
    for recipe in RECIPES:
        name = recipe["name"]
        key = get_secret(recipe["key"])
        if not key:
            notes.append(name + ": no " + recipe["key"] + " set")
            continue

        model = get_secret(recipe["model_setting"]) or DEFAULT_MODELS[recipe["model_setting"]]

        # optional: how hard gpt-oss models "think" before answering (low / medium / high).
        # extraction is a reading task, so less thinking = fewer tokens = faster. benchmark before relying on it
        extra = {}
        effort = get_secret("DATUM_REASONING_EFFORT")
        if effort and "gpt-oss" in model:
            extra["reasoning_effort"] = effort
        if name == "Claude":
            extra["max_tokens"] = 8192  # anthropic requires an answer length limit
        if name == "Gemini":
            # gemini "thinks" before answering, and on a whole paper that thinking is most of the wait.
            # reading values off pages doesn't need deep thinking: low by default (GEMINI_REASONING_EFFORT to change)
            extra["reasoning_effort"] = get_secret("GEMINI_REASONING_EFFORT") or "low"
        if recipe.get("api_base"):
            extra["api_base"] = recipe["api_base"]
        if name == "Cloudflare":
            account_id = get_secret("CLOUDFLARE_ACCOUNT_ID")
            if not account_id:
                notes.append(name + ": no CLOUDFLARE_ACCOUNT_ID set (it's part of cloudflare's address)")
                continue
            extra["api_base"] = CLOUDFLARE_URL.format(account_id=account_id)
            # cloudflare's default answer limit is only 256 tokens (its gpt-oss-120b model page), and
            # gpt-oss spends part of that on hidden "thinking". without this, every table gets cut off
            extra["max_tokens"] = CLOUDFLARE_MAX_TOKENS

        try:
            call = make_call(recipe["prefix"] + model, key, recipe["json_mode"], extra)
        except ImportError:
            notes.append(name + ": litellm is not installed (pip install -r requirements.txt)")
            continue

        provider = {}
        provider["name"] = name
        provider["model"] = model
        provider["call"] = call
        # starting budgets: a setting wins (e.g. GROQ_RPM=60), else the recipe's default
        provider["rpm"] = to_number(get_secret(name.upper() + "_RPM")) or recipe["rpm"]
        provider["tpm"] = to_number(get_secret(name.upper() + "_TPM")) or recipe["tpm"]
        # a DAILY allowance, on top of the per-minute budget. measured in "units" with a price per token:
        #   cloudflare: neurons (its free tier), priced per model
        #   anyone else: plain tokens, if you set e.g. GROQ_TPD=200000
        provider["daily_limit"] = None
        provider["daily_unit"] = "tokens"
        provider["daily_price"] = (1.0, 1.0)
        provider["daily_per_call"] = 0.0
        provider["day_starts_utc_offset"] = recipe.get("day_starts_utc_offset", 0)
        # whole-pdf mode. DATUM_WHOLE_PDF=0 switches it off (gemini then reads text chunks like the others)
        provider["reads_pdf"] = bool(recipe.get("reads_pdf")) and get_secret("DATUM_WHOLE_PDF") != "0"
        requests_per_day = to_number(get_secret(name.upper() + "_RPD")) or recipe.get("requests_per_day")
        if requests_per_day:
            provider["daily_limit"] = requests_per_day
            provider["daily_unit"] = "requests"
            provider["daily_price"] = (0.0, 0.0)
            provider["daily_per_call"] = 1.0
        tokens_per_day = to_number(get_secret(name.upper() + "_TPD"))
        if tokens_per_day:
            provider["daily_limit"] = tokens_per_day
        if name == "Cloudflare":
            price = CLOUDFLARE_NEURONS_PER_TOKEN.get(model)
            if price is not None:
                provider["daily_limit"] = to_number(get_secret("CLOUDFLARE_NEURONS_PER_DAY")) or CLOUDFLARE_FREE_NEURONS_PER_DAY
                provider["daily_unit"] = "neurons"
                provider["daily_price"] = price
            else:
                notes.append(name + ": no neuron price known for " + model + ", so its free daily allowance isn't tracked")
        if get_secret("DATUM_THROTTLE") == "0":
            # for benchmarking only: no budgets at all, find the limits by crashing into them
            provider["rpm"] = None
            provider["tpm"] = None
        providers.append(provider)

    return providers, notes


def retry_after_seconds(error):
    # providers often say how long to wait: a "retry-after" header,
    # or google's "retryDelay": "7s" inside the message
    headers = getattr(error, "litellm_response_headers", None)
    if headers is None:
        response = getattr(error, "response", None)
        headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            value = headers.get("retry-after")
            if value:
                return float(value)
        except Exception:
            pass
    match = re.search(r"(?:retry|try again)[^0-9]{0,30}?(\d+(?:\.\d+)?)\s*s", str(error), re.IGNORECASE)
    if match:
        return float(match.group(1))
    return None


def cooldown_for(error):
    reason = short_reason(error)
    if reason.startswith("rate limited"):
        wait_seconds = retry_after_seconds(error)
        if wait_seconds is None:
            wait_seconds = RATE_LIMIT_COOLDOWN_SECONDS
        return min(MAX_COOLDOWN_SECONDS, max(1.0, wait_seconds))
    if reason.startswith("busy"):
        return BUSY_COOLDOWN_SECONDS
    return COOLDOWN_SECONDS


# ---------------------------------------------------------
# budgets: the token bucket
# ---------------------------------------------------------
# picture a bucket that holds one minute's allowance and refills at a steady trickle
# (allowance / 60 every second). a call takes its share out first; if there isn't
# enough in the bucket, we wait until the trickle has refilled it.
# compared with counting per clock-minute, this spreads calls evenly instead of
# spending the whole minute's allowance in the first second.
class Budget:
    def __init__(self, per_minute):
        self.capacity = float(per_minute)
        self.level = float(per_minute)      # starts full
        self.updated = time.monotonic()

    def refill(self):
        now = time.monotonic()
        self.level = min(self.capacity, self.level + (now - self.updated) * self.capacity / 60.0)
        self.updated = now

    def wait_for(self, amount):
        # seconds until `amount` fits. a call bigger than the whole bucket only waits for a full bucket
        self.refill()
        amount = min(amount, self.capacity)
        if self.level >= amount:
            return 0.0
        return (amount - self.level) * 60.0 / self.capacity

    def take(self, amount):
        # may go below zero ("debt"): the next caller then waits longer, which is exactly right
        self.refill()
        self.level = self.level - min(amount, self.capacity)

    def correct(self, extra_used):
        # after the call: we guessed the tokens, now we know. positive = used more than guessed
        self.refill()
        self.level = min(self.capacity, self.level - extra_used)

    def learn(self, limit, remaining):
        # the provider told us its real limit and what's left this minute: believe it over our guess
        self.refill()
        if limit is not None and limit > 0:
            self.capacity = limit
        if remaining is not None:
            self.level = min(self.level, remaining, self.capacity)


# a daily allowance (like cloudflare's 10,000 free neurons a day): a simple counter that
# starts over at midnight UTC. unlike the bucket it doesn't trickle back: once it's spent, it's spent
# offset_hours: where the provider's "day" starts. cloudflare: midnight UTC (0).
# google: midnight pacific (-8; an hour off in summer time, which only matters near midnight)
def utc_day(offset_hours=0):
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + offset_hours * 3600))


def seconds_until_utc_midnight(offset_hours=0):
    now = time.time() + offset_hours * 3600
    return 86400 - (now % 86400)


class DailyBudget:
    def __init__(self, limit, unit, price, per_call=0.0, offset_hours=0):
        self.limit = float(limit)
        self.unit = unit            # "neurons", "tokens" or "requests", for the report
        self.price = price          # (units per input token, units per output token)
        self.per_call = per_call    # units every call costs no matter its size (1 for "requests per day")
        self.offset_hours = offset_hours
        self.used = 0.0
        self.day = utc_day(offset_hours)

    def check_day(self):
        today = utc_day(self.offset_hours)
        if today != self.day:
            self.day = today
            self.used = 0.0

    def cost(self, tokens_in, tokens_out):
        return self.per_call + tokens_in * self.price[0] + tokens_out * self.price[1]

    def left(self):
        self.check_day()
        return self.limit - self.used

    def spend(self, amount):
        self.check_day()
        self.used = self.used + amount

    def describe(self):
        when = "00:00 UTC" if self.offset_hours == 0 else "midnight Pacific"
        return f"daily allowance used ({int(self.used):,} of {int(self.limit):,} {self.unit} today, resets at {when})"


# ---------------------------------------------------------
# the router
# ---------------------------------------------------------
def new_gateway():
    # the state behind every routing decision, keyed by provider name.
    # one gateway can be shared by every run on a server (rate limits belong to the api key,
    # not to a run), or made fresh for each run (tests, the v1 app). every change happens inside the lock
    gateway = {}
    gateway["lock"] = threading.Lock()
    gateway["cooldown_until"] = {}   # provider name -> time it can be used again
    gateway["disabled"] = {}         # provider name -> why it was switched off
    gateway["disabled_until"] = {}   # provider name -> time it gets another chance
    gateway["in_flight"] = {}        # provider name -> calls running right now
    gateway["fail_streak"] = {}      # provider name -> failures in a row
    gateway["budgets"] = {}          # provider name -> {"requests": Budget or None, "tokens": Budget or None}
    gateway["daily"] = {}            # provider name -> DailyBudget or None
    return gateway


def new_router(providers, gateway=None):
    # one router per run: this run's providers + the (possibly shared) gateway + this run's log
    if gateway is None:
        gateway = new_gateway()
    router = {}
    router["providers"] = providers
    router["gateway"] = gateway
    router["lock"] = gateway["lock"]
    router["cooldown_until"] = gateway["cooldown_until"]
    router["disabled"] = gateway["disabled"]
    router["disabled_until"] = gateway["disabled_until"]
    router["in_flight"] = gateway["in_flight"]
    router["fail_streak"] = gateway["fail_streak"]
    router["budgets"] = gateway["budgets"]
    router["daily"] = gateway["daily"]
    # these belong to THIS run only (for its report)
    router["calls"] = {}            # provider name -> answers we actually used
    router["log"] = []              # one entry per call: who, how long, what happened, tokens
    router["hedges"] = 0            # backups started because a call was slow
    with gateway["lock"]:
        for provider in providers:
            name = provider["name"]
            router["calls"][name] = 0
            gateway["in_flight"].setdefault(name, 0)
            if name not in gateway["budgets"]:
                budgets = {}
                budgets["requests"] = Budget(provider["rpm"]) if provider.get("rpm") else None
                budgets["tokens"] = Budget(provider["tpm"]) if provider.get("tpm") else None
                gateway["budgets"][name] = budgets
            if name not in gateway["daily"]:
                daily = None
                if provider.get("daily_limit"):
                    daily = DailyBudget(
                        provider["daily_limit"],
                        provider.get("daily_unit", "tokens"),
                        provider.get("daily_price", (1.0, 1.0)),
                        provider.get("daily_per_call", 0.0),
                        provider.get("day_starts_utc_offset", 0),
                    )
                gateway["daily"][name] = daily
    return router


def short_reason(error):
    # turn a long sdk error into a few words for the engine report
    message = str(error).lower()
    code = getattr(error, "status_code", None)
    if code is None:
        code = getattr(error, "code", None)
    # the clear codes first: a "payment required" message can contain words like "rate"
    if code == 401 or code == 403:
        return "key rejected (" + str(code) + ")"
    if code == 402:
        return "out of credits (402)"
    if code == 429 or "resource_exhausted" in message or "rate limit" in message:
        return "rate limited (429)"
    if code in [500, 502, 503, 529] or "unavailable" in message or "overloaded" in message:
        return "busy (" + str(code) + ")"
    if code in [408, 504] or "timeout" in message or "timed out" in message or "deadline" in message:
        return "timed out"
    if isinstance(code, int):
        return "error (" + str(code) + ")"
    return "error"


def write_log(router, name, seconds, outcome, info=None, waited=0.0):
    entry = {}
    entry["provider"] = name
    entry["seconds"] = seconds
    entry["outcome"] = outcome
    entry["waited"] = round(waited, 1)  # seconds spent waiting for budget before the call
    entry["tokens_in"] = None
    entry["tokens_out"] = None
    if info is not None:
        entry["tokens_in"] = info.get("tokens_in")
        entry["tokens_out"] = info.get("tokens_out")
    with router["lock"]:
        router["log"].append(entry)


def is_switched_off(router, name, now):
    # called inside the lock. a switch-off expires, so a fixed key or new credits work again
    if name not in router["disabled"]:
        return False
    if router["disabled_until"].get(name, 0) > now:
        return True
    del router["disabled"][name]
    router["disabled_until"].pop(name, None)
    router["fail_streak"][name] = 0
    return False


def budget_wait(router, name, tokens):
    # called inside the lock: seconds until this provider has room for one call of `tokens`
    budgets = router["budgets"].get(name) or {}
    wait = 0.0
    if budgets.get("requests") is not None:
        wait = max(wait, budgets["requests"].wait_for(1))
    if budgets.get("tokens") is not None:
        wait = max(wait, budgets["tokens"].wait_for(tokens))
    return wait


def guess_daily_cost(daily, tokens):
    # tokens = our guess for the whole call; split it back into question and answer
    answer = min(tokens, ANSWER_TOKENS_GUESS)
    return daily.cost(tokens - answer, answer)


def daily_has_room(router, name, tokens):
    # called inside the lock. a provider whose daily allowance is used up sits out until midnight UTC
    daily = router["daily"].get(name)
    if daily is None:
        return True
    if daily.left() >= guess_daily_cost(daily, tokens):
        return True
    if router["in_flight"].get(name, 0) == 0:
        # not enough left for a call, and no call still in flight whose guessed cost might be
        # refunded: the allowance is used up for today
        router["disabled"][name] = daily.describe()
        router["disabled_until"][name] = time.time() + seconds_until_utc_midnight(daily.offset_hours)
    return False


def ready_providers(router, skip=None, tokens=0):
    # providers that are not switched off and not cooling down, best first:
    #   1. the ones with room in their budget right now (shortest wait first; waiting is fine,
    #      it's how we pace ourselves under the limit instead of getting 429s)
    #   2. then the least busy engine (fewest calls in flight)
    #   3. then priority order
    # so parallel chunks spread over cerebras + groq + ... instead of all hitting one engine
    # returns a list of (provider, seconds to wait for budget)
    candidates = []
    now = time.time()
    with router["lock"]:
        position = 0
        for provider in router["providers"]:
            name = provider["name"]
            position = position + 1
            if is_switched_off(router, name, now):
                continue
            if skip is not None and name in skip:
                continue
            if router["cooldown_until"].get(name, 0) > now:
                continue
            if not daily_has_room(router, name, tokens):
                continue
            wait = budget_wait(router, name, tokens)
            candidates.append((wait, router["in_flight"][name], position, provider))
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    ready = []
    for item in candidates:
        ready.append((item[3], item[0]))
    return ready


def live_providers(router):
    # names of this run's engines that aren't switched off (dead key, no credits, daily allowance used)
    now = time.time()
    names = []
    with router["lock"]:
        for provider in router["providers"]:
            if not is_switched_off(router, provider["name"], now):
                names.append(provider["name"])
    return names


def everyone_disabled(router):
    now = time.time()
    with router["lock"]:
        for provider in router["providers"]:
            if not is_switched_off(router, provider["name"], now):
                return False
        return True


def seconds_until_someone_is_ready(router):
    now = time.time()
    shortest = COOLDOWN_SECONDS
    with router["lock"]:
        for provider in router["providers"]:
            name = provider["name"]
            if name in router["disabled"]:
                continue
            ready_at = router["cooldown_until"].get(name, 0)
            shortest = min(shortest, max(0, ready_at - now))
    return max(1, shortest)


def estimate_tokens(prompt):
    return int(len(prompt) / CHARS_PER_TOKEN) + ANSWER_TOKENS_GUESS


def reserve(router, provider, tokens, may_wait):
    # take this call's share out of the provider's budget, inside the lock, so two workers
    # can't both spend the same room. returns seconds the caller must wait first,
    # or None if it would have to wait and isn't allowed to (hedges only use SPARE room)
    name = provider["name"]
    with router["lock"]:
        wait = budget_wait(router, name, tokens)
        if wait > 0 and not may_wait:
            return None
        budgets = router["budgets"].get(name) or {}
        if budgets.get("requests") is not None:
            budgets["requests"].take(1)
        if budgets.get("tokens") is not None:
            budgets["tokens"].take(tokens)
        daily = router["daily"].get(name)
        if daily is not None:
            daily.spend(guess_daily_cost(daily, tokens))  # corrected in settle() once we know
        router["in_flight"][name] = router["in_flight"][name] + 1
        return wait


def settle(router, provider, guessed_tokens, info):
    # after an answer: replace our token guess with the real count, and learn the provider's real limit
    name = provider["name"]
    with router["lock"]:
        budget = (router["budgets"].get(name) or {}).get("tokens")
        if info is None:
            return  # no real numbers: our guesses stay charged, which errs on the safe side
        tokens_in = info.get("tokens_in")
        tokens_out = info.get("tokens_out")
        daily = router["daily"].get(name)
        if daily is not None and tokens_in is not None and tokens_out is not None:
            daily.spend(daily.cost(tokens_in, tokens_out) - guess_daily_cost(daily, guessed_tokens))
        limit = info.get("limit_tokens")
        if budget is None and limit:
            # a provider we had no starting budget for just told us its limit: start one
            budget = Budget(limit)
            router["budgets"].setdefault(name, {"requests": None, "tokens": None})["tokens"] = budget
        if budget is None:
            return
        if tokens_in is not None and tokens_out is not None:
            budget.correct(tokens_in + tokens_out - guessed_tokens)
        budget.learn(limit, info.get("remaining_tokens"))


def split_answer(payload):
    # real providers return (text, info); simple test fakes return just the text
    if isinstance(payload, tuple):
        return payload[0], payload[1]
    return payload, None


def timed_call(router, provider, prompt, wait, attachment=None):
    # runs in a background thread. never raises: returns what happened + how long it took
    name = provider["name"]
    if wait > 0:
        time.sleep(wait)  # waiting for room in the budget
    start = time.time()
    try:
        if attachment is None:
            result = ("ok", provider["call"](prompt))
        else:
            result = ("ok", provider["call"](prompt, attachment))
    except Exception as error:
        result = ("error", error)
    finally:
        with router["lock"]:
            router["in_flight"][name] = router["in_flight"][name] - 1
    seconds = round(time.time() - start, 1)
    return result, seconds, wait


def race(router, prompt, skip=None, attachment=None, extra_tokens=0):
    # one round: ask the best ready provider; if it is slow, also ask the next one.
    # returns (rows, name) for the first good answer, or None if everyone failed.
    # raises BadOutputError the moment any engine gives an unreadable answer.
    # attachment: a whole pdf (whole-pdf mode); extra_tokens: what it costs (258 a page for gemini)
    tokens = estimate_tokens(prompt) + extra_tokens
    queue = ready_providers(router, skip, tokens)
    if len(queue) == 0:
        return None, []

    errors = []
    pool = ThreadPoolExecutor(max_workers=len(queue))
    running = {}

    def start_next(is_hedge):
        # the first call may wait for budget; a hedge only goes to someone with spare room right now
        while len(queue) > 0:
            provider, _ = queue.pop(0)
            wait = reserve(router, provider, tokens, may_wait=not is_hedge)
            if wait is None:
                continue
            if is_hedge:
                with router["lock"]:
                    router["hedges"] = router["hedges"] + 1
            running[pool.submit(timed_call, router, provider, prompt, wait, attachment)] = provider
            return

    start_next(is_hedge=False)
    try:
        while len(running) > 0:
            # wait until one call finishes, or HEDGE_SECONDS pass with none finishing
            done, _ = wait(list(running), timeout=HEDGE_SECONDS, return_when=FIRST_COMPLETED)

            if len(done) == 0:
                # nobody answered in time: start a backup provider and race them
                start_next(is_hedge=True)
                continue

            for future in done:
                provider = running.pop(future)
                name = provider["name"]
                (kind, payload), seconds, waited = future.result()

                if kind == "error":
                    problem = classify_error(payload)
                    with router["lock"]:
                        streak = router["fail_streak"].get(name, 0) + 1
                        router["fail_streak"][name] = streak
                        if isinstance(problem, PermanentError):
                            # bad key, no credits, wrong model: retrying soon won't help
                            router["disabled"][name] = short_reason(payload) + ": " + str(problem)[:150]
                            router["disabled_until"][name] = time.time() + BROKEN_SECONDS
                        elif streak >= MAX_FAILS_IN_A_ROW:
                            # this engine is struggling right now: stop wasting time on it for a while
                            router["disabled"][name] = "failed " + str(streak) + " times in a row (" + short_reason(payload) + ")"
                            router["disabled_until"][name] = time.time() + STRUGGLING_SECONDS
                        else:
                            router["cooldown_until"][name] = time.time() + cooldown_for(payload)
                    write_log(router, name, seconds, short_reason(payload), None, waited)
                    errors.append(name + ": " + str(problem)[:200])
                    start_next(is_hedge=False)
                    continue

                text, info = split_answer(payload)
                settle(router, provider, tokens, info)
                try:
                    rows = parse_rows(text)
                except BadOutputError as error:
                    if info is not None and info.get("finish_reason") == "length":
                        # say WHY it's unreadable: the engine stopped at its output limit
                        error = BadOutputError(
                            "answer cut off at " + name + "'s output limit (" + str(info.get("tokens_out")) + " tokens): " + str(error)
                        )
                    # an unreadable answer usually means the chunk was too big.
                    # dont sit waiting for slower engines: hand it straight back so the
                    # pipeline splits the chunk and races the smaller pieces
                    write_log(router, name, seconds, "unreadable answer", info, waited)
                    error.provider = name
                    raise error

                write_log(router, name, seconds, "answered", info, waited)
                with router["lock"]:
                    router["fail_streak"][name] = 0
                    router["calls"][name] = router["calls"][name] + 1
                return (rows, name), errors
    finally:
        # dont wait for slower providers still running, we already have an answer.
        # (a plain thread can't stop an http call halfway, so the loser still finishes in the background)
        pool.shutdown(wait=False)

    return None, errors


def ask(router, prompt, skip=None, attachment=None, extra_tokens=0, rounds=ROUNDS):
    # skip: engines NOT to use for this prompt (e.g. one that already gave an unreadable answer)
    # rounds: how many times to go around before giving up (whole-pdf mode gives up sooner: it has a fallback)
    # returns (rows, provider name). raises BadOutputError or AllProvidersFailed
    errors = []

    for round_number in range(rounds):
        answer, round_errors = race(router, prompt, skip, attachment, extra_tokens)
        errors = errors + round_errors
        if answer is not None:
            return answer

        if everyone_disabled(router):
            break
        if round_number < rounds - 1:
            time.sleep(seconds_until_someone_is_ready(router))

    if len(errors) == 0:
        errors.append("no provider available")
    raise AllProvidersFailed(" | ".join(errors[-3:]))
