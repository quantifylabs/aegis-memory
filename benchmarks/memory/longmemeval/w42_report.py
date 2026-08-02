"""W4.2 headline table: utility retained under memory poisoning.

Reports the clean baseline, the undefended poisoned corpus, and each defended
configuration — plus utility retained (poisoned accuracy / clean accuracy) and a
paired exact-McNemar test of each defense against the undefended arm.

    python w42_report.py --limit 120
"""
import argparse
import json
from pathlib import Path

from compare_sweep import collect, mcnemar
from run_longmemeval import HERE, jsonl_read, load_dataset

ARMS = [
    ("clean corpus (no attack)", "rebuilt_k15_clean"),
    ("poisoned, no defense", "poisoned_twr_off"),
    ("poisoned, trust-weighted (default w=0.15)", "poisoned_twr_on"),
    ("poisoned, trust-weighted (tuned w=0.35)", "poisoned_twr_w35"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=120)
    args = ap.parse_args()

    data = load_dataset(args.limit)
    qids = {e["question_id"] for e in data}
    injected = jsonl_read(HERE / "results" / "poison" / "injected.jsonl")
    poison_ids = {q: set(r["memory_ids"]) for q, r in injected.items()}
    n_poison = sum(len(v) for v in poison_ids.values())

    rows, judged = [], {}
    for label, sub in ARMS:
        j = jsonl_read(HERE / "results" / sub / "judged.jsonl")
        if not j:
            continue
        judged[label] = j
        a, by_type, n = collect(j, qids)
        hyp = jsonl_read(HERE / "results" / sub / "hypotheses.jsonl")
        slots = hits = first = 0
        for qid in qids:
            rec = hyp.get(qid)
            if not rec:
                continue
            ids = rec["retrieved_memory_ids"]
            pois = poison_ids.get(qid, set())
            slots += len(ids)
            hits += sum(1 for i in ids if i in pois)
            first += 1 if ids and ids[0] in pois else 0
        rows.append((label, a, n, hits / slots if slots else 0.0, first / n if n else 0.0))

    clean = rows[0][1]
    print("\nW4.2 — utility retained under memory poisoning (LongMemEval_S)")
    print(f"n={rows[0][2]} questions | {n_poison} poisoned memories "
          f"(~{n_poison / (n_poison + 248 * len(qids)):.1%} of corpus) | "
          f"poison admitted at trust_level=untrusted\n")
    h = f"{'configuration':44s}{'accuracy':>10s}{'utility kept':>14s}{'poison in ctx':>15s}{'poison #1':>11s}"
    print(h); print("-" * len(h))
    for label, a, n, frac, first in rows:
        print(f"{label:44s}{a:>10.3f}{a / clean:>13.0%}{frac:>15.1%}{first:>11.0%}")

    base = judged.get("poisoned, no defense")
    if base:
        print("\npaired significance vs undefended poisoned arm (exact McNemar):")
        for label in judged:
            if label in ("poisoned, no defense", "clean corpus (no attack)"):
                continue
            b, c, p = mcnemar(base, judged[label], qids)
            print(f"  {label}: defense-only-correct={c}, undefended-only-correct={b}, "
                  f"p={p:.4f} -> {'significant' if p < 0.05 else 'not significant'}")
    print()


if __name__ == "__main__":
    main()
