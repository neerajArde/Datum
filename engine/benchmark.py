# benchmark.py
# "which setup extracts fastest without losing accuracy?" answered with numbers, not guesses.
#
# runs the real pipeline (real api keys, cache OFF) on a folder of papers, once per "arm"
# (one setup to compare), and prints a table: time, ai calls, rate limits, tokens, accuracy.
#
#   python -m engine.benchmark path/to/papers --properties "density, ionic conductivity" --arms default,low-effort,20b
#   python -m engine.benchmark path/to/papers --properties "μC*, volumetric capacitance C*" --answer-key answer_key_inal.csv
#
# careful: every run spends real tokens. groq's free tier allows about 200k tokens a DAY,
# and one paper can take 10-20k. start with 1-3 papers and --runs 1.

import argparse
import csv
import os
import sys
import time
import tomllib

from . import pipeline
from .providers import build_providers, new_gateway

# each arm = settings changed for that setup. everything else stays the same.
ARMS = {
    "default": {},
    # whole-pdf mode off: every engine reads text chunks (how datum worked before gemini read pdfs)
    "chunks-only": {"DATUM_WHOLE_PDF": "0"},
    # no budgets: find the rate limits by crashing into them (how datum worked before)
    "no-throttle": {"DATUM_THROTTLE": "0"},
    # gpt-oss models "think" less before answering
    "low-effort": {"DATUM_REASONING_EFFORT": "low"},
    # the smaller, faster model on the same providers
    "20b": {"GROQ_MODEL": "openai/gpt-oss-20b", "CEREBRAS_MODEL": "gpt-oss-20b"},
    "20b-low": {"GROQ_MODEL": "openai/gpt-oss-20b", "CEREBRAS_MODEL": "gpt-oss-20b", "DATUM_REASONING_EFFORT": "low"},
}

SECRETS_FILE = os.path.join(".streamlit", "secrets.toml")


def make_get_secret(overrides):
    # the arm's settings first, then environment variables, then .streamlit/secrets.toml
    secrets = {}
    if os.path.exists(SECRETS_FILE):
        with open(SECRETS_FILE, "rb") as file:
            secrets = tomllib.load(file)

    def get_secret(name):
        if name in overrides:
            return overrides[name]
        return os.environ.get(name, "") or str(secrets.get(name, ""))

    return get_secret


def read_papers(folder):
    papers = []
    for name in sorted(os.listdir(folder)):
        if name.lower().endswith(".pdf"):
            with open(os.path.join(folder, name), "rb") as file:
                item = {}
                item["name"] = name
                item["bytes"] = file.read()
                papers.append(item)
    return papers


def read_answers(path, paper_names):
    # only the answer-key lines for papers in this benchmark
    import pandas
    from .evaluate import read_answer_key

    table = pandas.read_csv(path)
    if "paper" in [str(column).strip().lower() for column in table.columns]:
        column = [c for c in table.columns if str(c).strip().lower() == "paper"][0]
        table = table[table[column].isin(paper_names)]
    return read_answer_key(table)


def run_once(arm, papers, properties, workers, answers):
    providers, notes = build_providers(make_get_secret(ARMS[arm]))
    if len(providers) == 0:
        raise SystemExit("no AI engine has a key: " + "; ".join(notes))

    started = time.time()
    # a fresh gateway: arms don't share budgets or cooldowns. cache off: every run really calls the AI
    result = pipeline.run(papers, properties, providers, workers=workers, use_cache=False, gateway=new_gateway())
    stats = result["stats"]

    line = {}
    line["arm"] = arm
    line["engines"] = ",".join(provider["name"] + ":" + provider["model"] for provider in providers)
    line["seconds"] = round(time.time() - started, 1)
    line["ai_calls"] = sum(stats["calls_by_provider"].values())
    line["failed_calls"] = stats["failed_calls"]
    line["rate_limited"] = stats["rate_limited"]
    line["hedges"] = stats["hedges"]
    line["waited_s"] = stats["waited_seconds"]
    line["tokens_in"] = stats["tokens_in"]
    line["tokens_out"] = stats["tokens_out"]
    line["rows"] = len(result["rows"])
    verified = sum(1 for row in result["rows"] if row["status"] == "verified")
    line["verified_pct"] = round(100 * verified / len(result["rows"])) if result["rows"] else 0
    line["parts_failed"] = len(result["failures"])
    line["precision"] = ""
    line["recall"] = ""
    if answers:
        from .evaluate import evaluate

        report = evaluate(result["rows"], answers)
        line["precision"] = round(report["precision"], 2)
        line["recall"] = round(report["recall"], 2)
    return line


def print_table(lines):
    columns = ["arm", "seconds", "ai_calls", "failed_calls", "rate_limited", "hedges", "waited_s",
               "tokens_in", "tokens_out", "rows", "verified_pct", "precision", "recall"]
    widths = {}
    for column in columns:
        widths[column] = max(len(column), max(len(str(line[column])) for line in lines))
    print("  ".join(column.ljust(widths[column]) for column in columns))
    for line in lines:
        print("  ".join(str(line[column]).ljust(widths[column]) for column in columns))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare Datum setups on real papers.")
    parser.add_argument("folder", help="folder of PDF papers")
    parser.add_argument("--properties", required=True, help='e.g. "density, ionic conductivity"')
    parser.add_argument("--arms", default="default", help="comma-separated: " + ", ".join(ARMS))
    parser.add_argument("--runs", type=int, default=1, help="runs per arm (arms are interleaved)")
    parser.add_argument("--workers", type=int, default=pipeline.DEFAULT_WORKERS, help="AI calls at once")
    parser.add_argument("--answer-key", help="CSV with paper, material, property, value: adds precision and recall")
    parser.add_argument("--pause", type=float, default=60, help="seconds between runs, so per-minute limits refill")
    parser.add_argument("--out", default="benchmark_results.csv")
    args = parser.parse_args(argv)

    arms = [arm.strip() for arm in args.arms.split(",") if arm.strip()]
    for arm in arms:
        if arm not in ARMS:
            raise SystemExit("unknown arm '" + arm + "'. choose from: " + ", ".join(ARMS))

    papers = read_papers(args.folder)
    if len(papers) == 0:
        raise SystemExit("no PDFs in " + args.folder)
    answers = read_answers(args.answer_key, [paper["name"] for paper in papers]) if args.answer_key else None
    if args.answer_key and not answers:
        print("note: no answer-key lines match these paper file names, so no precision/recall", file=sys.stderr)

    # interleaved: A, B, C, A, B, C... so a slow minute at a provider doesn't land on one arm only
    lines = []
    order = []
    for run_number in range(args.runs):
        for arm in arms:
            order.append(arm)
    for index in range(len(order)):
        arm = order[index]
        print(f"[{index + 1}/{len(order)}] {arm} on {len(papers)} papers...", flush=True)
        line = run_once(arm, papers, args.properties, args.workers, answers)
        print(f"    {line['seconds']} s, {line['ai_calls']} calls, {line['rate_limited']} rate-limited, "
              f"{line['tokens_in']}+{line['tokens_out']} tokens, {line['rows']} rows", flush=True)
        lines.append(line)
        if index < len(order) - 1 and args.pause > 0:
            time.sleep(args.pause)

    print()
    print_table(lines)
    with open(args.out, "w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(lines[0].keys()))
        writer.writeheader()
        writer.writerows(lines)
    print("\nsaved to " + args.out)


if __name__ == "__main__":
    main()
