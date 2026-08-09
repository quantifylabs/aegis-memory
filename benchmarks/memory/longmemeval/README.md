# LongMemEval on Aegis Memory

> **Results: 0.860 clean (n=500); 0.850 → 0.300 under 1.2% poisoning, recovered to 0.475 by
> trust-weighted retrieval.** Full write-up: [`docs/security/memory-poisoning.md`](../../../docs/security/memory-poisoning.md).
> Poisoning tooling lives alongside this harness — `poison_corpus.py`, `analyze_poison.py`,
> `w42_report.py`, `compare_sweep.py`.

Measures Aegis's memory quality on [LongMemEval](https://github.com/xiaowu0162/LongMemEval)
(ICLR 2025) — 500 questions, each hidden in ~50 sessions (~115K tokens) of chat history,
testing information extraction, multi-session reasoning, temporal reasoning, knowledge
updates, and abstention.

## Method

1. **Ingest** — each question's haystack sessions are replayed into a running Aegis server
   via `POST /memories/add_batch`, one memory per user/assistant round, prefixed with the
   session timestamp. Each question gets its own namespace + agent_id (`scope=agent-private`),
   so retrieval is isolated per question (Aegis dedup is namespace-scoped, so identical
   rounds across questions do not collapse).
2. **Answer** — the question is embedded and queried against Aegis (`POST /memories/query`,
   default `top_k=15`); retrieved memories go to the reader (`claude-sonnet-5`), which is
   instructed to answer only from memories and to abstain when they don't contain the answer.
3. **Judge** — answers are graded by the official LongMemEval judge prompts (vendored
   verbatim from [`evaluation/evaluate_qa.py`](https://github.com/xiaowu0162/LongMemEval/blob/main/src/evaluation/evaluate_qa.py)) with the
   paper's pinned judge model `gpt-4o-2024-08-06`, temperature 0.
4. **Score** — accuracy overall and per question type, written to `results/<run>/report.json`
   with dataset revision, models, and parameters recorded.

## Reproducibility

- Dataset: HF `xiaowu0162/longmemeval`, file `longmemeval_s`,
  revision `2ec2a557f339b6c0369619b1ed5793734cc87533`,
  sha256 `08d8dad4be43ee2049a22ff5674eb86725d0ce5ff434cde2627e5e8e7e117894`.
  (Not committed — 278 MB; download to `longmemeval_s.json` in this directory.)
- Subsampling (`--limit N`) uses `random.Random(42).sample`, recorded in the report.
- Every phase writes a resumable JSONL artifact; re-running skips completed questions.

## Running

Requires the Aegis docker stack up (`docker compose up`) and `AEGIS_API_KEY`,
`OPENAI_API_KEY` (embeddings via the server + judge), `ANTHROPIC_API_KEY` (reader)
in the environment or repo `.env`.

```sh
python run_longmemeval.py all --limit 10     # validation subset
python run_longmemeval.py ingest             # full 500-question ingest (hours; ~$1.50 embeddings)
python run_longmemeval.py answer             # reader (~$7-9 on Sonnet 5)
python run_longmemeval.py judge              # judge (~$3-4 on GPT-4o)
python run_longmemeval.py score
```

Note: the server rate-limits per project (default 60 req/min, 1000 req/hour). The full
ingest is ~2,000 batch calls — raise `RATE_LIMIT_PER_MINUTE`/`RATE_LIMIT_PER_HOUR` in
`docker-compose.yml` for the full run, or let the harness back off on 429s (slower).

## Trust-plan corpora (W4.3)

In W4.2 every memory was ingested as `internal` and `trust_level=untrusted` was carried
only by poison — so downweighting untrusted was indistinguishable from downweighting the
answer key. `--trust-plan` breaks that correlation at ingest time:

| plan | assignment |
| --- | --- |
| `none` | every round `internal` (W4.2 behaviour, byte-identical) |
| `mixed` | a seeded 20% of **non-evidence** rounds are `untrusted`; evidence never is |
| `evidence` | every round in an `answer_session_ids` session is `untrusted`; no poison |

Each variant needs its own corpus, selected by `LME_NS_SUFFIX` (`_mix`, `_evu`) — the
env var is read by ingest, answer, and `poison_corpus.py`'s inject/delete so all three
agree on the namespace, and the injected-ID ledger is written per-suffix so a variant
run cannot overwrite the record of what is in the W4.2 corpus. `ns()` now raises rather
than truncating past 64 chars, since truncation would merge two questions' corpora.

```sh
$env:LME_NS_SUFFIX='_mix'
python run_longmemeval.py ingest --limit 120 --trust-plan mixed --results-dir results/mix_ingest
python analyze_mixed.py --arms mix_twr_off mix_twr_w35   # accuracy, occupancy, McNemar
python build_mixed_report.py                             # results/mixed_untrusted_report.json
python spend.py                                          # measured per-arm API cost
```

`analyze_mixed.py` reads trust levels and session ids from Postgres rather than
re-deriving them from `trust_plan.jsonl`, because the plan records round indices while
retrieval returns memory ids — the database is where those join. McNemar is only run
**within** a corpus; the `_mix`/`_evu` arms are not paired with the W4.2 rows.
