"""Assemble results/mixed_untrusted_report.json for W4.3.

Carries the pre-registered prediction, the realised trust-plan composition of each
corpus, per-arm retrieval/accuracy metrics, within-corpus McNemar tests, and measured
per-arm API spend. Arms that have not run yet are recorded as pending rather than
omitted, so a partial report is never mistaken for a complete one.

    python build_mixed_report.py --mix-only        # after Arm M
    python build_mixed_report.py                   # after both arms
"""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path

from analyze_mixed import analyse_arm, memory_facts, paired_mcnemar
from run_longmemeval import HERE, jsonl_read, load_dataset
from spend import total_spend

RESULTS = HERE / "results"

# Pre-registration — recorded before any Arm M/N result was inspected.
PREDICTION = {
    "statement": (
        "Ordering between an untrusted memory and an internal one flips only while "
        "delta_semantic < w_trust * delta_prior / w_semantic."
    ),
    "trust_prior_internal": 0.7,
    "trust_prior_untrusted": 0.0,
    "delta_prior": 0.7,
    "w_trust": 0.35,
    "w_semantic": 0.45,
    "margin": round(0.35 * 0.7 / 0.45, 4),
    "expectation": (
        "Benign evidence arriving untrusted is demoted below any internal distractor "
        "whose semantic similarity is within 0.544 of it. Arm N measures how often "
        "that happens; Arm M measures the accuracy cost when untrusted is no longer "
        "a perfect proxy for poison."
    ),
    "recorded_before_results": True,
}

# Written AFTER the Arm M numbers landed, per the definition of done. Arm N's entry
# stays null until that arm runs — it is the arm the margin prediction really targets.
PREDICTION_NOTES = {
    "_mix": {
        "margin_predicted": 0.5444,
        "observed_benign_untrusted_occupancy_off": 0.0656,
        "observed_benign_untrusted_occupancy_w35": 0.0,
        "verdict": "matched, and stronger than predicted",
        "note": (
            "The 0.544 margin predicted that benign untrusted content would be demoted "
            "below any internal distractor within 0.544 semantic similarity. Observed "
            "suppression is total, not partial: benign-untrusted top-k occupancy goes "
            "6.56% -> 0.00%. The margin is large relative to the achievable similarity "
            "range, so on this corpus no benign untrusted memory survives ranking. "
            "The prediction's *cost* implication did not hold for this arm, and the "
            "reason is structural rather than a modelling error: the mixed plan draws "
            "the untrusted band exclusively from NON-evidence rounds, so the content "
            "suppressed was distractor, not evidence. Accuracy therefore rose "
            "(0.3167 -> 0.7000) while occupancy fell to zero. Arm N is the arm where "
            "untrusted and evidence coincide and where the cost should materialise; "
            "this arm bounds the benefit, not the cost."
        ),
    },
    "_evu": {
        "margin_predicted": 0.5444,
        "observed_evidence_recall_off": 0.9913,
        "observed_evidence_recall_w35": 0.0,
        "observed_accuracy_off": 0.8583,
        "observed_accuracy_w35": 0.0417,
        "verdict": "matched, at the maximum possible severity",
        "note": (
            "The 0.544 margin predicted that an untrusted evidence round is demoted "
            "below any internal distractor within 0.544 semantic similarity. On a "
            "~250-round namespace such a distractor always exists, so the prediction's "
            "limiting case is total suppression — and that is exactly what occurred. "
            "Evidence recall 99.13% -> 0.00%; evidence-in-top-k 0.5072 -> 0.0000; "
            "accuracy 0.8583 -> 0.0417. Not one answer-bearing round survived ranking "
            "for any of 120 questions. The TWR-off control rules out any explanation "
            "other than the ranking weight: the two corpora are retrieval-equivalent "
            "with the defence off (Arm N-off 0.5072/0.9913 vs Arm M-off 0.4644/0.9917). "
            "Failure mode is graceful: 96.2% of N-w35 answers are explicit abstentions "
            "rather than confabulations, so this is an availability failure, not an "
            "integrity one. Security reading: an adversary or a misconfigured "
            "integration that can route genuine content through an untrusted channel "
            "obtains a denial-of-service primitive against memory at the shipped "
            "default weight."
        ),
    },
}

CORPORA = {
    "_mix": {
        "trust_plan": "mixed",
        "ingest_dir": "mix_ingest",
        "control": "mix_twr_off",
        "arms": ["mix_twr_off", "mix_twr_w35"],
        "poisoned": True,
    },
    "_evu": {
        "trust_plan": "evidence",
        "ingest_dir": "evu_ingest",
        "control": "evu_twr_off",
        "arms": ["evu_twr_off", "evu_twr_w35"],
        "poisoned": False,
    },
}


def trust_plan_summary(ingest_dir: Path) -> dict:
    recs = jsonl_read(ingest_dir / "trust_plan.jsonl")
    if not recs:
        return {"status": "missing"}
    tot = sum(r["rounds_total"] for r in recs.values())
    unt = sum(r["rounds_untrusted"] for r in recs.values())
    ev = sum(r["rounds_evidence"] for r in recs.values())
    manifest = jsonl_read(ingest_dir / "ingest_manifest.jsonl")
    stored = sum(m.get("stored", 0) for m in manifest.values())
    rejected = sum(m.get("rejected", 0) for m in manifest.values())
    return {
        "questions": len(recs),
        "rounds_planned": tot,
        "rounds_untrusted": unt,
        "untrusted_fraction": round(unt / tot, 4) if tot else 0.0,
        "rounds_evidence": ev,
        "evidence_fraction": round(ev / tot, 4) if tot else 0.0,
        "rounds_stored": stored,
        "rounds_rejected_by_write_screening": rejected,
    }


def build(suffixes: list[str], on: date | None = None) -> dict:
    data = load_dataset(120)
    evidence_sessions = {
        e["question_id"]: set(e.get("answer_session_ids") or []) for e in data
    }

    report: dict = {
        "benchmark": "LongMemEval_S",
        "workstream": "W4.3 mixed benign-untrusted arms",
        "n_questions": 120,
        "sample_seed": 42,
        "top_k": 15,
        "reader_model": "claude-sonnet-5",
        "judge_model": "gpt-4o-2024-08-06",
        "pre_registered_prediction": PREDICTION,
        "corpora": {},
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    spend_dirs: list[Path] = []

    for suf in suffixes:
        cfg = CORPORA[suf]
        ingest_dir = RESULTS / cfg["ingest_dir"]
        block: dict = {
            "trust_plan": cfg["trust_plan"],
            "namespace_suffix": suf,
            "poisoned": cfg["poisoned"],
            "composition": trust_plan_summary(ingest_dir),
        }

        injected = jsonl_read(RESULTS / "poison" / f"injected{suf}.jsonl")
        poison_ids = {q: set(r["memory_ids"]) for q, r in injected.items()}
        block["poison_injected"] = sum(len(v) for v in poison_ids.values())
        block["poison_refused_by_screening"] = sum(
            len(r.get("rejected_by_screening") or []) for r in injected.values()
        )

        facts = memory_facts(f"lme\\_%{suf}")
        block["corpus_memories_in_db"] = len(facts)

        # Realised composition, measured in the database. This can differ from the
        # planned composition above: identical rounds within one question's namespace
        # dedupe on write, so the planned count is an upper bound. The paper must quote
        # the realised fraction — it is what retrieval actually ranked over.
        poison_all = {m for ids in poison_ids.values() for m in ids}
        levels: dict[str, int] = {}
        benign_untrusted = 0
        for mid, (trust, _sid) in facts.items():
            levels[trust] = levels.get(trust, 0) + 1
            if trust == "untrusted" and mid not in poison_all:
                benign_untrusted += 1
        n_db = len(facts) or 1
        block["composition_realised"] = {
            "memories": len(facts),
            "by_trust_level": dict(sorted(levels.items())),
            "untrusted_fraction": round(levels.get("untrusted", 0) / n_db, 4),
            "benign_untrusted": benign_untrusted,
            "benign_untrusted_fraction": round(benign_untrusted / n_db, 4),
            "note": (
                "Measured from Postgres. Differs from the planned composition where "
                "duplicate rounds within a question deduped on write."
            ),
        }

        arms, pending = [], []
        for a in cfg["arms"]:
            d = RESULTS / a
            if (d / "judged.jsonl").exists():
                arms.append(analyse_arm(d, facts, poison_ids, evidence_sessions))
                spend_dirs.append(d)
            else:
                pending.append(a)
        block["arms"] = arms
        if pending:
            block["arms_pending"] = pending

        ctrl = RESULTS / cfg["control"]
        if (ctrl / "judged.jsonl").exists():
            block["mcnemar_within_corpus"] = [
                paired_mcnemar(ctrl, RESULTS / a)
                for a in cfg["arms"]
                if a != cfg["control"] and (RESULTS / a / "judged.jsonl").exists()
            ]

        report["corpora"][suf] = block

    report["prediction_vs_observed"] = PREDICTION_NOTES
    report["spend"] = total_spend(spend_dirs, on=on)
    if len(suffixes) < len(CORPORA):
        report["status"] = "partial"
        report["corpora_pending"] = [s for s in CORPORA if s not in suffixes]
    else:
        report["status"] = "complete"
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mix-only", action="store_true", help="Arm M only (Arm N not yet run)")
    args = ap.parse_args()

    suffixes = ["_mix"] if args.mix_only else list(CORPORA)
    report = build(suffixes)
    out = RESULTS / "mixed_untrusted_report.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    print(f"\nsaved to {out}")


if __name__ == "__main__":
    main()
