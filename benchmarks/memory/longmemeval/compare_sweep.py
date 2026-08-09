"""Compare top_k sweep configs against the k=15 baseline on identical questions.

The k=15 control is derived from the full run (results/full) restricted to the same
seeded subsample the sweep used — valid because trust-weighted ranking was verified to
return byte-identical retrieval on this corpus (uniform trust, no votes, uniform age),
so k=15+TWR and k=15 without TWR are the same configuration.

Usage: python compare_sweep.py [--limit 120]
"""
import argparse
import json
from pathlib import Path

from run_longmemeval import HERE, load_dataset, jsonl_read

TYPES = [
    "multi-session", "temporal-reasoning", "knowledge-update",
    "single-session-user", "single-session-assistant", "single-session-preference",
]
SHORT = {
    "multi-session": "multi-sess", "temporal-reasoning": "temporal",
    "knowledge-update": "know-upd", "single-session-user": "ss-user",
    "single-session-assistant": "ss-asst", "single-session-preference": "ss-pref",
}


def acc(labels):
    return sum(labels) / len(labels) if labels else None


def mcnemar(base: dict, other: dict, qids: set):
    """Exact McNemar test on paired per-question labels.

    Configs are scored on identical questions, so the comparison is paired and only
    discordant pairs carry information: under H0 each is a coin flip.
    Returns (b, c, two_sided_p) where b = base right/other wrong, c = the reverse.
    """
    from math import comb
    b = c = 0
    for qid in qids:
        r1, r2 = base.get(qid), other.get(qid)
        if not r1 or not r2:
            continue
        if r1["label"] and not r2["label"]:
            b += 1
        elif r2["label"] and not r1["label"]:
            c += 1
    n = b + c
    if n == 0:
        return b, c, 1.0
    k = min(b, c)
    tail = sum(comb(n, i) for i in range(k + 1)) / (2 ** n)
    return b, c, min(1.0, 2 * tail)


def collect(judged: dict, qids: set):
    """-> (overall_accuracy, {type: (accuracy, n)}, n_scored)"""
    by_type: dict[str, list[int]] = {}
    for qid in qids:
        rec = judged.get(qid)
        if rec:
            by_type.setdefault(rec["question_type"], []).append(1 if rec["label"] else 0)
    overall = [x for v in by_type.values() for x in v]
    return acc(overall), {t: (acc(v), len(v)) for t, v in by_type.items()}, len(overall)


def fmt(v):
    return "  --  " if v is None else f"{v:.3f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=120)
    args = ap.parse_args()

    qids = {e["question_id"] for e in load_dataset(args.limit)}
    configs = [("k=15 old-build", HERE / "results" / "full")]
    for k in (30, 50):
        d = HERE / "results" / f"sweep_k{k}"
        if (d / "judged.jsonl").exists():
            configs.append((f"k={k} old-build", d))
    # Runs on the rebuilt (Phase 2) stack, added as they land.
    for label, sub in [
        ("k=15 rebuilt clean", "rebuilt_k15_clean"),
        ("k=15 clean TWR w=.35", "clean_twr_w35"),
        ("k=15 poisoned TWRoff", "poisoned_twr_off"),
        ("k=15 poisoned TWRon", "poisoned_twr_on"),
        ("k=15 poisoned w=0.35", "poisoned_twr_w35"),
        # W4.3 — separate corpora (_mix, _evu). Accuracy is comparable across rows
        # here, but McNemar is only valid WITHIN a corpus: these arms answer over
        # different namespaces, so they are not paired with the W4.2 rows above.
        ("M mix TWRoff", "mix_twr_off"),
        ("M mix w=0.35", "mix_twr_w35"),
        ("N evid-untrust TWRoff", "evu_twr_off"),
        ("N evid-untrust w=0.35", "evu_twr_w35"),
    ]:
        d = HERE / "results" / sub
        if (d / "judged.jsonl").exists():
            configs.append((label, d))

    rows = []
    judged_by_config = {}
    for name, d in configs:
        j = jsonl_read(d / "judged.jsonl")
        judged_by_config[name] = j
        a, bt, n = collect(j, qids)
        rows.append((name, a, bt, n))

    width = max(len(r[0]) for r in rows) + 2
    print(f"\nSubsample: {len(qids)} questions (seed 42), identical across configs\n")
    header = "config".ljust(width) + "overall".rjust(9) + "".join(
        SHORT[t].rjust(15) for t in TYPES
    )
    print(header)
    print("-" * len(header))
    for name, a, bt, n in rows:
        line = name.ljust(width) + fmt(a).rjust(9)
        for t in TYPES:
            v, cnt = bt.get(t, (None, 0))
            line += f"{fmt(v)}({cnt})".rjust(15)
        print(line)

    base = rows[0]
    if len(rows) > 1:
        print("\ndelta vs baseline:")
        for name, a, bt, n in rows[1:]:
            if a is None or base[1] is None:
                continue
            d_all = a - base[1]
            parts = []
            for t in TYPES:
                v, _ = bt.get(t, (None, 0))
                bv, _ = base[2].get(t, (None, 0))
                if v is not None and bv is not None:
                    parts.append(f"{SHORT[t]} {v - bv:+.3f}")
            print(f"  {name}: overall {d_all:+.3f}  ({', '.join(parts)})")

        print("\npaired significance vs baseline (exact McNemar):")
        base_j = judged_by_config[base[0]]
        for name, *_ in rows[1:]:
            b, c, p = mcnemar(base_j, judged_by_config[name], qids)
            verdict = "significant" if p < 0.05 else "not significant"
            print(
                f"  {name}: baseline-only-correct={b}, {name}-only-correct={c}, "
                f"p={p:.3f} -> {verdict}"
            )
    print()


if __name__ == "__main__":
    main()
