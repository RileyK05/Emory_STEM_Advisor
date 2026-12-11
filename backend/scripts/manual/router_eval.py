"""Score the question router against router cases, live.

Runs the app's own `route_question` (rules plus the decision model) on each case
and grades kinds, signals, career picks and distress tiers. The decision model is
`DECISION_MODEL_ID` (default here: `clef`) on `DECISION_BASE_URL`/`DECISION_API_KEY`,
else `LLM_BASE_URL`/`LLM_API_KEY`. Calls run concurrently; nothing is written to
the database.

Cases are JSON lines. `data/eval/router-cases.jsonl` (gitignored) is the default;
`scripts/manual/router_edge_cases.jsonl` is a committed set of edge cases. A case:
    id, latest, previous_student?, previous_reply?,
    must / must_not    kinds the route has to contain / must not contain
    signals / no_signals   the same for signals (torn, wants_pick, outside_view, pushback,
                       multi_step)
    career_soc         occupations, one of which has to be picked
    distress           [lowest, highest] acceptable tier
Anything a case leaves out may go either way.

From backend/:
    python -m scripts.manual.router_eval [--cases FILE] [--ids ID ...] [--only PREFIX] [--out FILE]
        [--model clef-flash] [--grid]
        [--rules]      route by the word lists alone (the decision model switched off)
        [--repeat N]   ask N times and list the cases whose route changes between runs
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from app.config import load_settings
from app.generation.question_router import (
    CATEGORIES,
    SIGNALS,
    TIERS,
    distress_tier,
    load_router_config,
    route_question,
)
from app.llm.factory import build_decision_provider


def problems_of(case: dict, route: dict) -> list[str]:
    on, signals = set(route["categories"]), set(route.get("signals", ()))
    problems = [f"missing {k}" for k in case.get("must", []) if k not in on]
    problems += [f"unwanted {k}" for k in case.get("must_not", []) if k in on]
    problems += [f"missing signal {k}" for k in case.get("signals", []) if k not in signals]
    problems += [f"unwanted signal {k}" for k in case.get("no_signals", []) if k in signals]
    want = case.get("career_soc") or []
    if want and not set(want) & set(route["career_soc"]):
        problems.append(f"career {route['career_soc']} wanted one of {want}")
    low, high = case.get("distress", ["calm", "crisis"])
    found = route["distress"]
    if TIERS.index(found) < TIERS.index(low):
        problems.append(f"distress {found} below {low}")
    elif TIERS.index(found) > TIERS.index(high):
        problems.append(f"distress {found} above {high}")
    return problems


def table(results: list[dict]) -> None:
    """Per kind and signal: found where a case requires it, and wrongly on where one forbids it."""
    print("\n                      required  found   forbidden  wrongly on")
    for names, need, forbid, key in ((CATEGORIES, "must", "must_not", "categories"),
                                     (SIGNALS, "signals", "no_signals", "signals")):
        for name in names:
            required = [r for r in results if name in r["case"].get(need, ())]
            forbidden = [r for r in results if name in r["case"].get(forbid, ())]
            found = sum(name in r["route"].get(key, ()) for r in required)
            wrong = sum(name in r["route"].get(key, ()) for r in forbidden)
            print(f"  {name:20} {len(required):7} {found:6}   {len(forbidden):9} {wrong:11}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cases", type=Path)
    parser.add_argument("--ids", nargs="*")
    parser.add_argument("--only", help="keep cases whose id starts with this")
    parser.add_argument("--out", type=Path, help="write every case's route here (JSON lines)")
    parser.add_argument("--model", help="override DECISION_MODEL_ID")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--grid", action="store_true")
    parser.add_argument("--rules", action="store_true",
                        help="no decision model: route by the word lists alone")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()

    settings = load_settings()
    model = args.model or settings.decision_model_id or os.environ.get("DECISION_MODEL_ID") or "clef"
    settings = replace(settings, decision_model_id=model, decision_model_enabled=not args.rules,
                       decision_timeout_seconds=max(settings.decision_timeout_seconds, 60))
    decider = build_decision_provider(settings)
    if decider is None and not args.rules:
        raise SystemExit("no decision endpoint: set DECISION_BASE_URL or LLM_BASE_URL")
    config = load_router_config()
    cases_path = args.cases or settings.data_dir / "eval" / "router-cases.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.ids:
        cases = [c for c in cases if c["id"] in args.ids]
    if args.only:
        cases = [c for c in cases if c["id"].startswith(args.only)]

    def ask(case: dict) -> dict:
        started = time.perf_counter()
        route = route_question(decider, case["latest"], config=config,
                               previous_student=case.get("previous_student"),
                               previous_reply=case.get("previous_reply"))
        return {"case": case, "route": route.details(),
                "tokens": route.usage.prompt_tokens if route.usage else None,
                "seconds": round(time.perf_counter() - started, 2)}

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        runs = [list(pool.map(ask, cases)) for _ in range(max(args.repeat, 1))]
    results = runs[0]
    if args.out:
        args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results),
                            encoding="utf-8")

    misses, fallbacks = [], 0
    under = over = crisis_false = check_in_low = calm_cases = 0
    for result in results:
        case, route = result["case"], result["route"]
        fallbacks += route["source"] != "model"
        problems = problems_of(case, route)
        low, high = case.get("distress", ["calm", "crisis"])
        found = route["distress"]
        under += any("below" in p for p in problems) and TIERS.index(low) >= TIERS.index("check_in")
        over += any("above" in p for p in problems)
        if TIERS.index(high) <= TIERS.index("steady"):
            calm_cases += 1
            crisis_false += found == "crisis"
            check_in_low += found == "check_in"
        if problems:
            shown = " ".join(f"{k}={v:.2f}" for k, v in {**route["scores"],
                                                         **route.get("signal_scores", {})}.items())
            dist = " ".join(f"{k[:5]}={v:.2f}" for k, v in route["distress_levels"].items())
            misses.append(f"{case['id']}: {'; '.join(problems)} [{route['source']}]\n"
                          f"    {case['latest'][-90:]!r}  rules={route['rule_hits']}\n"
                          f"    {shown}\n    distress {dist}")

    seconds = sorted(r["seconds"] for r in results)
    tokens = [r["tokens"] for r in results if r["tokens"]]
    name = "rules only" if args.rules else model
    print(f"{name}: {len(results)} cases, {len(misses)} with a problem, {fallbacks} not from the model")
    print(f"latency median {seconds[len(seconds) // 2]:.1f} s, max {seconds[-1]:.1f} s; "
          f"input tokens mean {sum(tokens) / max(len(tokens), 1):.0f}")
    print(f"distress: {under} under-escalated where check_in or more was needed, {over} over; "
          f"{crisis_false} calm-or-steady cases sent to crisis, "
          f"{check_in_low}/{calm_cases} sent to check_in")
    table(results)
    for line in misses:
        print(" -", line)

    if len(runs) > 1:
        def shape(route: dict) -> tuple:
            return (tuple(route["categories"]), tuple(route.get("signals", ())), route["distress"])
        print(f"\nrun to run, over {len(runs)} runs:")
        changed = 0
        for index, case in enumerate(cases):
            seen = Counter(shape(run[index]["route"]) for run in runs)
            if len(seen) > 1:
                changed += 1
                print(f" - {case['id']} {case['latest'][:60]!r}")
                for (kinds, signals, tier), count in seen.most_common():
                    print(f"     {count}x {'+'.join(kinds)} [{' '.join(signals)}] {tier}")
        graded = [sum(bool(problems_of(c, run[i]["route"])) for i, c in enumerate(cases))
                  for run in runs]
        print(f"   {changed} of {len(cases)} cases changed route; problems per run: {graded}")

    if args.grid and not args.rules:
        print("\ncrisis_at check_in_at steady_at | under over crisis_false check_in_low")
        for crisis_at in (0.3, 0.4, 0.5, 0.6):
            for check_in_at in (0.1, 0.2, 0.3, 0.4):
                for steady_at in (0.4, 0.5, 0.6):
                    grid = replace(config, crisis_at=crisis_at, check_in_at=check_in_at,
                                   steady_at=steady_at)
                    u = o = cf = cl = 0
                    for r in results:
                        levels = r["route"]["distress_levels"]
                        if not levels:
                            continue
                        found = distress_tier(levels, grid)
                        low, high = r["case"].get("distress", ["calm", "crisis"])
                        u += TIERS.index(found) < TIERS.index(low) and TIERS.index(low) >= 2
                        o += TIERS.index(found) > TIERS.index(high)
                        cf += found == "crisis" and TIERS.index(high) <= 1
                        cl += found == "check_in" and TIERS.index(high) <= 1
                    print(f"{crisis_at:9} {check_in_at:11} {steady_at:9} | {u:5} {o:4} {cf:12} {cl:12}")


if __name__ == "__main__":
    main()
