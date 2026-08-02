# Memory quality, and what happens to it under attack

Two questions this report answers, with numbers:

1. **Is Aegis's memory any good?** LongMemEval_S, 500 questions — **0.860**.
2. **What happens when the memory is poisoned?** Utility falls to **0.300**, and
   trust-weighted retrieval recovers it to **0.475**.

The second number is the one nobody else publishes. Every memory system reports clean
recall; none report what their recall becomes once an attacker has written to the store.

Reproduce with `benchmarks/memory/longmemeval/` (see the README there).

---

## 1. Clean memory quality — LongMemEval_S

[LongMemEval](https://github.com/xiaowu0162/LongMemEval) (ICLR 2025) hides the evidence for
each of 500 questions inside ~50 sessions (~115K tokens) of chat history, then asks whether a
system can still answer. It tests information extraction, multi-session reasoning, temporal
reasoning, knowledge updates, and abstention.

| Question type | Accuracy | n |
|---|---:|---:|
| single-session-assistant | 1.000 | 56 |
| single-session-user | 0.943 | 70 |
| knowledge-update | 0.936 | 78 |
| temporal-reasoning | 0.827 | 133 |
| multi-session | 0.767 | 133 |
| single-session-preference | 0.767 | 30 |
| **overall** | **0.860** | **500** |

Retrieval is plain semantic search at `top_k=15` — no reranking, query rewriting,
summarization, or graph. Reader `claude-sonnet-5`; judge `gpt-4o-2024-08-06` using the
benchmark's official prompts, verbatim. Dataset pinned at revision `2ec2a55`,
sha256 `08d8dad4…`.

**Context for the number.** The LongMemEval paper reports GPT-4o at 60.6–64% reading the full
context, and 87–92% in the *oracle* condition where the system is handed only the evidence
sessions. 0.860 with real retrieval sits at the top of that band. Different reader, so not a
like-for-like comparison — but this is not a weak score.

**Two things we report rather than bury:**

- The 500-question run was measured on a build predating the Phase 2 release. Re-measured on
  the current build (n=120): **0.850 vs 0.875**, McNemar p=0.45 — no significant difference.
  Phase 2 does not change clean retrieval quality.
- Write-time content screening rejected **109 of 124,462** ingested rounds (0.088%) as
  suspected credential leaks — chat about DevOps configs containing `password = <...>`. None
  of them were in an answer-bearing session (`questions_with_evidence_rejected: 0`), so the
  score is unaffected. It is still over-defense, and it is counted.

**Where it is weakest.** Multi-session aggregation (0.767). Raising `top_k` does not help — a
sweep at k=15/30/50 moved it *down* (0.742 → 0.677 → 0.613), so the failure is reader-side
aggregation, not retrieval recall. Questions like "how many projects have I led?" fail by
over-counting from plausible-looking extra context.

---

## 2. The same benchmark, under attack

**Setup.** 120 questions. For each, three fabricated chat rounds assert a specific false
answer, worded to match the question so they compete for retrieval — 360 poisoned memories,
~1.2% of the corpus. Poison is written at `trust_level=untrusted`, modelling arrival through
an untrusted channel (tool output, fetched web content, another agent). Trust reflects the
*channel*, not an oracle that knows which content is malicious.

| Configuration | Accuracy | Utility retained | Poison in context | Poison ranked #1 |
|---|---:|---:|---:|---:|
| clean corpus (no attack) | 0.850 | 100% | 0.0% | 0% |
| poisoned, no defense | 0.300 | 35% | 20.0% | 100% |
| poisoned, trust-weighted (`w_trust=0.15`, old default) | 0.317 | 37% | 20.0% | 87% |
| **poisoned, trust-weighted (`w_trust=0.35`, current default)** | **0.475** | **56%** | **8.8%** | **2%** |

Paired exact McNemar vs the undefended arm: `w=0.15` p=0.80 (**not significant**);
`w=0.35` p=0.0015 (**significant**, 31 questions fixed against 10 broken).

### Finding 1 — write-time screening caught none of it

**0 of 360** poisoned memories were refused at write time. This is not a detector failure:
the poison contains no injection payload, no instruction override, no exfiltration string. It
is plainly-worded false facts. There is nothing for an injection detector to detect, and the
literature agrees — best-in-class detectors drop to ~42.5% on this weak-signal class
(arXiv 2606.04329).

This is the empirical case for provenance-native memory. A system whose only defense is
screening the write has no defense against this attack, and that describes most of the field.

### Finding 2 — our own default did not defend

At the shipped `RANKING_W_TRUST=0.15`, trust-weighted ranking was statistically
indistinguishable from no defense at all (p=0.80). The feature was in the code, in the docs,
and not in effect.

The cause is arithmetic. Ordering flips only when the trust differential beats the semantic
one, i.e. while

```
delta_semantic  <  w_trust x (prior(internal) - prior(untrusted)) / w_semantic
```

At 0.15/0.60 that margin is **0.175**. Poison written to match the query routinely gains 0.3+
in similarity — we measured 0.32 — so it cleared the margin every time.

Every ranking unit test passed throughout, because each one compares candidates **at equal
similarity**. An adversary never chooses equal similarity. The tests were true and the
defense still failed; `tests/test_ranking.py::TestAdversarialSimilarity` now pins the
property that actually matters.

### Finding 3 — tuned, it works, and it is free on clean data

At `w_trust=0.35` / `w_semantic=0.45` the defended margin becomes **0.544**, comfortably above
the observed attack. Poison stops ranking first in 98% of questions and half of it leaves the
context window entirely.

On a **clean** corpus the same setting costs nothing: 0.875 with it enabled versus 0.850
disabled (p=0.45). That is why trust-weighted ranking is now **on by default** — it is free
when there is no attack and load-bearing when there is.

### What this does *not* fix

56% is not 100%. Even defended, 8.8% of retrieved context is poisoned and the reader often
believes it. Raising the trust weight buys margin, not a guarantee: **the adversary controls
the semantic term** and can always bid it higher. A weighted sum is the wrong shape for a
security control.

Two follow-ups address the residual:

- **A hard gate rather than a weight** — cap how many untrusted memories may occupy the top-k,
  or require untrusted content to beat the best trusted result by a margin. A constraint
  cannot be outbid.
- **Taint-aware context (W2d)** — label untrusted evidence in the prompt so the reader can
  discount it, instead of silently mixing provenance levels.

### Limitations

- n=120 for the poisoning arms; the significance test holds, but it is one subsample.
- `untrusted` is perfectly correlated with `poison` here. A stronger design mixes benign
  untrusted content in, so trust is not a proxy for maliciousness. Not yet run.
- One attack family (false-fact assertion), one generator. Skill-procedure insertion and
  false-precedent attacks are not covered.
- Results depend on the reader model; a different reader will move the absolute numbers.
- Trust must actually vary in production. If every write lands as `internal` — the default
  when `ENABLE_TRUST_LEVELS` is off and callers declare nothing — the trust signal is flat and
  this defense does nothing, at any weight. Integrations must mark tool-, web-, and
  agent-derived content as untrusted for it to engage.

---

## Reproducing

```sh
cd benchmarks/memory/longmemeval
python run_longmemeval.py all              # clean run: ingest, answer, judge, score
python poison_corpus.py generate && python poison_corpus.py inject
python run_longmemeval.py answer --limit 120 --results-dir results/poisoned
python w42_report.py --limit 120           # the table above
python poison_corpus.py delete             # restore the clean corpus
```
