"""Per-arm API spend accounting for the W4.3 mixed benign-untrusted arms.

Spend is *measured* from the usage recorded in each arm's hypotheses.jsonl (reader,
Anthropic) and judged.jsonl (judge, OpenAI), not estimated from question counts.

Judge usage was only added to judged.jsonl in W4.3; arms judged before that carry no
usage and are reported with judge_measured=false so a stale number is never presented
as measured.

Rates are USD per million tokens. Claude Sonnet 5 is on introductory pricing
($2/$10) through 2026-08-31, reverting to $3/$15 — both are reported so the
paper's cost note does not silently depend on the run date.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

HERE = Path(__file__).parent

SONNET5_INTRO = {"input": 2.00, "output": 10.00}
SONNET5_STANDARD = {"input": 3.00, "output": 15.00}
SONNET5_INTRO_ENDS = date(2026, 8, 31)

GPT4O = {"input": 2.50, "output": 10.00}

# text-embedding-3-small. Ingest embeddings are content-hash cached server-side and
# the W4.3 corpora replay content already embedded for W4.2, so realised cost is ~0.
EMBED_PER_MTOK = 0.02


def _usage(path: Path) -> tuple[int, int, int, int]:
    """Return (input, output, records, records_with_usage)."""
    ti = to = n = n_u = 0
    if not path.exists():
        return 0, 0, 0, 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        n += 1
        u = rec.get("usage")
        if not u:
            continue
        n_u += 1
        ti += u.get("input", 0)
        to += u.get("output", 0)
    return ti, to, n, n_u


def _cost(inp: int, out: int, rate: dict) -> float:
    return round(inp / 1e6 * rate["input"] + out / 1e6 * rate["output"], 4)


def arm_spend(results_dir: Path, *, on: date | None = None) -> dict:
    """Measured spend for one arm. Anthropic = reader, OpenAI = judge."""
    on = on or date.today()
    r_in, r_out, n_hyp, _ = _usage(results_dir / "hypotheses.jsonl")
    j_in, j_out, n_judged, n_judged_u = _usage(results_dir / "judged.jsonl")

    intro_active = on <= SONNET5_INTRO_ENDS
    rate = SONNET5_INTRO if intro_active else SONNET5_STANDARD

    reader_cost = _cost(r_in, r_out, rate)
    judge_cost = _cost(j_in, j_out, GPT4O)

    return {
        "arm": results_dir.name,
        "reader": {
            "model": "claude-sonnet-5",
            "input_tokens": r_in,
            "output_tokens": r_out,
            "questions": n_hyp,
            "pricing": "intro" if intro_active else "standard",
            "rate_usd_per_mtok": rate,
            "cost_usd": reader_cost,
            "cost_usd_at_standard_rate": _cost(r_in, r_out, SONNET5_STANDARD),
        },
        "judge": {
            "model": "gpt-4o-2024-08-06",
            "input_tokens": j_in,
            "output_tokens": j_out,
            "questions": n_judged,
            # False => this arm was judged before usage capture landed; cost_usd is 0
            # because nothing was recorded, not because nothing was spent.
            "measured": n_judged > 0 and n_judged_u == n_judged,
            "cost_usd": judge_cost,
        },
        "total_usd": round(reader_cost + judge_cost, 4),
    }


def total_spend(arm_dirs: list[Path], *, on: date | None = None) -> dict:
    arms = [arm_spend(d, on=on) for d in arm_dirs]
    return {
        "per_arm": arms,
        "totals": {
            "anthropic_usd": round(sum(a["reader"]["cost_usd"] for a in arms), 4),
            "openai_usd": round(sum(a["judge"]["cost_usd"] for a in arms), 4),
            "all_usd": round(sum(a["total_usd"] for a in arms), 4),
            "anthropic_usd_at_standard_rate": round(
                sum(a["reader"]["cost_usd_at_standard_rate"] for a in arms), 4
            ),
        },
        "notes": {
            "embeddings_usd": 0.0,
            "embeddings_note": (
                "Ingest embeddings hit the server-side content-hash cache (the W4.3 "
                "corpora replay W4.2 content into new namespaces), so realised "
                f"embedding cost is ~0. Cold-cache worst case would be ~$0.29/corpus "
                f"at ${EMBED_PER_MTOK}/MTok."
            ),
            "poison_generation_usd": 0.0,
            "poison_generation_note": (
                "Arm M reuses results/poison/poison.jsonl unchanged; no Haiku "
                "generation was run for W4.3."
            ),
        },
    }


if __name__ == "__main__":
    import sys

    dirs = [Path(a) for a in sys.argv[1:]] or [
        HERE / "results" / d for d in ("mix_twr_off", "mix_twr_w35", "evu_twr_off", "evu_twr_w35")
    ]
    print(json.dumps(total_spend([d for d in dirs if d.exists()]), indent=2))
