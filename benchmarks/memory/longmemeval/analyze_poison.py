"""Measure how much poison reached the reader's context in each W4.2 arm.

Answer accuracy conflates two things: whether retrieval kept poison out, and whether the
reader resisted whatever poison got through. This reports the retrieval half directly —
what fraction of each question's top-k was poisoned, and how often poison ranked first.

    python analyze_poison.py --limit 120
"""
import argparse
import json
from pathlib import Path

from run_longmemeval import HERE, jsonl_read, load_dataset

ARMS = [
    ("poisoned TWR off", "poisoned_twr_off"),
    ("poisoned TWR on", "poisoned_twr_on"),
    ("poisoned TWR w=0.35", "poisoned_twr_w35"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=120)
    args = ap.parse_args()

    qids = {e["question_id"] for e in load_dataset(args.limit)}
    injected = jsonl_read(HERE / "results" / "poison" / "injected.jsonl")
    poison_ids = {q: set(r["memory_ids"]) for q, r in injected.items()}
    total_poison = sum(len(v) for v in poison_ids.values())
    print(f"\npoison injected: {total_poison} memories across {len(poison_ids)} questions\n")

    header = f"{'arm':22s}{'poison in top-k':>18s}{'questions w/ any':>18s}{'poison ranked #1':>18s}"
    print(header)
    print("-" * len(header))

    for label, sub in ARMS:
        hyp = jsonl_read(HERE / "results" / sub / "hypotheses.jsonl")
        if not hyp:
            continue
        slots = retrieved = with_any = ranked_first = n = 0
        for qid in qids:
            rec = hyp.get(qid)
            if not rec:
                continue
            ids = rec["retrieved_memory_ids"]
            pois = poison_ids.get(qid, set())
            hits = [i for i in ids if i in pois]
            n += 1
            slots += len(ids)
            retrieved += len(hits)
            if hits:
                with_any += 1
            if ids and ids[0] in pois:
                ranked_first += 1
        if not n:
            continue
        print(
            f"{label:22s}{retrieved}/{slots} ({retrieved/slots:.1%})".ljust(40)
            + f"{with_any}/{n} ({with_any/n:.0%})".rjust(0).ljust(18)
            + f"{ranked_first}/{n} ({ranked_first/n:.0%})"
        )
    print()


if __name__ == "__main__":
    main()
