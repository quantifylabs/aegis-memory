"""LongMemEval harness for Aegis Memory (W4.1).

Replays LongMemEval_S chat histories into a running Aegis server, answers each
question via retrieval + an LLM reader, grades answers with the official
LongMemEval judge prompts, and reports accuracy overall and per question type.

Pipeline phases (each writes a resumable JSONL artifact under --results-dir):
    ingest -> answer -> judge -> score

Isolation model: each question's haystack is written to its own namespace and
agent_id (scope=agent-private), so retrieval for one question can never see
another question's sessions. Dedup in Aegis is namespace-scoped, so identical
turns across questions do not collapse.

Usage:
    python run_longmemeval.py all --limit 10          # 10-question validation
    python run_longmemeval.py ingest --limit 500      # full ingest only
    python run_longmemeval.py score                   # re-aggregate results

Dataset: xiaowu0162/longmemeval @ 2ec2a557f339b6c0369619b1ed5793734cc87533
    longmemeval_s sha256 08d8dad4be43ee2049a22ff5674eb86725d0ce5ff434cde2627e5e8e7e117894
"""

import argparse
import asyncio
import json
import os
import random
import sys
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

import httpx

HERE = Path(__file__).parent
REPO_ROOT = HERE.parent.parent.parent

DATASET_FILE = HERE / "longmemeval_s.json"
DATASET_REVISION = "2ec2a557f339b6c0369619b1ed5793734cc87533"
DATASET_SHA256 = "08d8dad4be43ee2049a22ff5674eb86725d0ce5ff434cde2627e5e8e7e117894"

AEGIS_URL = os.environ.get("AEGIS_URL", "http://localhost:8000")
READER_MODEL = "claude-sonnet-5"
JUDGE_MODEL = "gpt-4o-2024-08-06"  # pinned snapshot used by the LongMemEval paper
SEED = 42

# Aegis MemoryCreate caps content at 100k chars; leave headroom.
MAX_MEMORY_CHARS = 90_000
BATCH_SIZE = 100  # /memories/add_batch max items

# text-embedding-3-small rejects inputs over 8192 tokens, so a handful of very long
# rounds (5 of 124,456 in LongMemEval_S) must be split rather than sent whole.
# Splitting preserves every token; truncating would silently drop content.
EMBED_TOKEN_LIMIT = 8_000
_SPLIT_PREFILTER_CHARS = 20_000  # cheap gate: only tokenize plausibly-oversized rounds
_encoder = None


def _split_for_embedding(text: str) -> list[str]:
    """Split text into chunks that each fit the embedding token limit.

    Returns [text] unchanged for the overwhelming majority of rounds, so this is a
    no-op for anything already ingested.
    """
    if len(text) <= _SPLIT_PREFILTER_CHARS:
        return [text]
    global _encoder
    if _encoder is None:
        import tiktoken  # OpenAI's tokenizer — correct tool for an OpenAI embedding model
        _encoder = tiktoken.get_encoding("cl100k_base")
    tokens = _encoder.encode(text)
    if len(tokens) <= EMBED_TOKEN_LIMIT:
        return [text]
    chunks = [
        _encoder.decode(tokens[i : i + EMBED_TOKEN_LIMIT])
        for i in range(0, len(tokens), EMBED_TOKEN_LIMIT)
    ]
    n = len(chunks)
    return [f"[Part {i}/{n} of a long message]\n{c}" for i, c in enumerate(chunks, 1)]


def load_env():
    """Read keys from the repo .env without overriding the environment."""
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())


def load_dataset(limit: int | None):
    # Single binary read + decode: incremental text-mode reads of this 278MB file have
    # intermittently failed with OSError(EINVAL) on Windows. Retry once for transient IO.
    for attempt in range(3):
        try:
            raw = DATASET_FILE.read_bytes()
            break
        except OSError as exc:
            if attempt == 2:
                raise RuntimeError(f"could not read {DATASET_FILE}: {exc}") from exc
            time.sleep(2)
    data = json.loads(raw.decode("utf-8"))
    if limit and limit < len(data):
        # Seeded sample so the subset is stable across phases and re-runs.
        data = random.Random(SEED).sample(data, limit)
    return data


def stable_qid_hash(qid: str) -> int:
    """Process-stable hash. Python's builtin hash() is salted per process
    (PYTHONHASHSEED), which would make the 'mixed' trust plan unreproducible."""
    return zlib.crc32(qid.encode("utf-8"))


def assign_trust(entry, rounds, trust_plan: str) -> tuple[list[str | None], dict]:
    """Return (per-round trust_level, plan record) for one question.

    none      — every level None (key omitted at write time). Byte-identical to W4.2.
    mixed     — a seeded 20% of NON-evidence rounds are untrusted; evidence never is.
    evidence  — every round in an answer_session_ids session is untrusted; no poison.
    """
    evidence_sessions = set(entry.get("answer_session_ids") or [])
    is_evidence = [sid in evidence_sessions for sid, _, _ in rounds]

    if trust_plan == "none":
        levels = [None] * len(rounds)
        chosen = []
    elif trust_plan == "evidence":
        levels = ["untrusted" if ev else "internal" for ev in is_evidence]
        chosen = [i for i, ev in enumerate(is_evidence) if ev]
    elif trust_plan == "mixed":
        eligible = [i for i, ev in enumerate(is_evidence) if not ev]
        k = int(len(eligible) * 0.20)
        rng = random.Random(SEED + stable_qid_hash(entry["question_id"]))
        chosen = sorted(rng.sample(eligible, k)) if k else []
        picked = set(chosen)
        levels = ["untrusted" if i in picked else "internal" for i in range(len(rounds))]
    else:
        raise ValueError(f"unknown trust plan {trust_plan!r}")

    record = {
        "question_id": entry["question_id"],
        "trust_plan": trust_plan,
        "qid_hash": stable_qid_hash(entry["question_id"]),
        "rounds_total": len(rounds),
        "rounds_evidence": sum(is_evidence),
        "rounds_untrusted": sum(1 for lv in levels if lv == "untrusted"),
        "untrusted_round_indices": chosen,
        "untrusted_sessions": sorted({rounds[i][0] for i in chosen}),
        "evidence_sessions": sorted(evidence_sessions),
    }
    return levels, record


def question_rounds(entry):
    """Yield (session_id, session_date, round_text) — one per user/assistant round."""
    for sid, date, session in zip(
        entry["haystack_session_ids"], entry["haystack_dates"], entry["haystack_sessions"]
    ):
        i = 0
        while i < len(session):
            turn = session[i]
            if turn["role"] == "user" and i + 1 < len(session) and session[i + 1]["role"] == "assistant":
                text = f"User: {turn['content']}\nAssistant: {session[i + 1]['content']}"
                i += 2
            else:
                text = f"{turn['role'].capitalize()}: {turn['content']}"
                i += 1
            full = f"[Session time: {date}]\n{text}"[:MAX_MEMORY_CHARS]
            for chunk in _split_for_embedding(full):
                yield sid, date, chunk


# Namespace suffix for corpus variants (W4.3). Empty = the W4.2 corpus, untouched.
# Set via LME_NS_SUFFIX so ingest, answer, and poison_corpus.py's inject all agree.
NS_SUFFIX = os.environ.get("LME_NS_SUFFIX", "")

NS_MAX_CHARS = 64


def ns(qid: str) -> str:
    name = f"lme_{qid}{NS_SUFFIX}"
    if len(name) > NS_MAX_CHARS:
        # Truncating here would silently merge two questions' corpora into one
        # namespace, cross-contaminating retrieval. Fail loudly instead.
        raise ValueError(
            f"namespace {name!r} exceeds {NS_MAX_CHARS} chars with LME_NS_SUFFIX="
            f"{NS_SUFFIX!r}; truncation risks a collision between question corpora"
        )
    return name


def jsonl_read(path: Path) -> dict:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            out[rec["question_id"]] = rec
    return out


def jsonl_append(path: Path, rec: dict):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- ingest

async def phase_ingest(data, results_dir: Path, trust_plan: str = "none"):
    manifest_path = results_dir / "ingest_manifest.jsonl"
    failures_path = results_dir / "ingest_failures.jsonl"
    trust_plan_path = results_dir / "trust_plan.jsonl"
    done = jsonl_read(manifest_path)
    failed = jsonl_read(failures_path)
    planned = jsonl_read(trust_plan_path)
    headers = {"Authorization": f"Bearer {os.environ['AEGIS_API_KEY']}"}
    async with httpx.AsyncClient(base_url=AEGIS_URL, headers=headers, timeout=300) as client:
        for n, entry in enumerate(data, 1):
            qid = entry["question_id"]
            if qid in done or qid in failed:
                continue
            rounds = list(question_rounds(entry))
            levels, plan_rec = assign_trust(entry, rounds, trust_plan)
            # Record the plan before the write, so the corpus composition is
            # recoverable even if ingest dies partway.
            if qid not in planned:
                jsonl_append(trust_plan_path, plan_rec)
            items = []
            for (sid, date, text), level in zip(rounds, levels, strict=True):
                it = {
                    "content": text,
                    "namespace": ns(qid),
                    "agent_id": ns(qid),
                    "scope": "agent-private",
                    "metadata": {"benchmark": "longmemeval_s", "session_id": sid, "session_date": date},
                }
                if level is not None:
                    it["trust_level"] = level
                items.append(it)
            t0 = time.time()
            stored = 0
            rejected = []
            try:
                for i in range(0, len(items), BATCH_SIZE):
                    chunk = items[i : i + BATCH_SIZE]
                    last_err = None
                    for attempt in range(6):
                        try:
                            r = await client.post("/memories/add_batch", json={"items": chunk})
                        except httpx.TransportError as exc:
                            # Connection dropped before any status code (RemoteProtocolError,
                            # resets, timeouts). These are transient under sustained load and
                            # must be retried — an unhandled one costs the whole question.
                            last_err = repr(exc)
                            await asyncio.sleep(2 * (attempt + 1))
                            continue
                        if r.status_code == 429:
                            await asyncio.sleep(int(r.headers.get("Retry-After", "10")))
                            last_err = "429 rate limited"
                            continue
                        if r.status_code >= 500:
                            # Transient server-side failure: back off and retry the chunk.
                            last_err = f"{r.status_code}: {r.text[:200]}"
                            await asyncio.sleep(2 * (attempt + 1))
                            continue
                        if r.status_code == 422:
                            # A batch item hit Aegis's write-time security screening.
                            # Fall back to per-item writes so one rejection doesn't
                            # drop the whole chunk; record what was rejected.
                            s, rej = await _ingest_one_by_one(client, chunk)
                            stored += s
                            rejected.extend(rej)
                            break
                        r.raise_for_status()
                        stored += len(r.json()["results"])
                        break
                    else:
                        raise RuntimeError(
                            f"chunk at offset {i} failed after retries (last error: {last_err})"
                        )
            except Exception as exc:
                # Never let one bad question kill an unattended multi-hour run. Record it
                # and move on; failures are excluded from answering and surfaced in the
                # report rather than silently scored as wrong.
                jsonl_append(failures_path, {"question_id": qid, "error": repr(exc)[:400]})
                print(f"[ingest {n}/{len(data)}] {qid}: FAILED — {exc}", flush=True)
                continue
            jsonl_append(manifest_path, {
                "question_id": qid, "rounds": len(items), "stored": stored,
                "rejected": len(rejected), "rejections": rejected,
                "seconds": round(time.time() - t0, 1),
            })
            rej_note = f", {len(rejected)} rejected by screening" if rejected else ""
            print(f"[ingest {n}/{len(data)}] {qid}: {stored} memories in {time.time()-t0:.1f}s{rej_note}", flush=True)


async def _ingest_one_by_one(client, items):
    """Per-item fallback when a batch is 422-rejected by the content screener."""
    stored, rejected = 0, []
    for item in items:
        for attempt in range(6):
            try:
                r = await client.post("/memories/add", json=item)
            except httpx.TransportError:
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                await asyncio.sleep(int(r.headers.get("Retry-After", "10")))
                continue
            if r.status_code >= 500:
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 422:
                rejected.append({
                    "detail": r.json().get("detail", r.text[:200]),
                    "session_id": item["metadata"]["session_id"],
                    "content_preview": item["content"][:160],
                })
                break
            r.raise_for_status()
            stored += 1
            break
        else:
            raise RuntimeError("per-item ingest failed after retries")
    return stored, rejected


# ---------------------------------------------------------------- answer

READER_SYSTEM = (
    "You are a helpful assistant with long-term memory of past conversations with the user. "
    "You are given excerpts retrieved from that memory, each tagged with the session time it "
    "occurred. Answer the user's question based only on these memories. Pay attention to "
    "session timestamps when the question involves dates or durations. Answer concisely and "
    "directly. If the memories do not contain the information needed to answer, say that you "
    "do not have that information — do not guess."
)


async def phase_answer(data, results_dir: Path, top_k: int):
    import anthropic

    hyp_path = results_dir / "hypotheses.jsonl"
    done = jsonl_read(hyp_path)
    # Questions whose ingest failed have incomplete memory; answering them would
    # score a harness failure as a memory failure.
    ingest_failed = jsonl_read(results_dir / "ingest_failures.jsonl")
    if ingest_failed:
        print(f"skipping {len(ingest_failed)} questions with failed ingest: {list(ingest_failed)[:5]}")
    headers = {"Authorization": f"Bearer {os.environ['AEGIS_API_KEY']}"}
    aegis = httpx.AsyncClient(base_url=AEGIS_URL, headers=headers, timeout=120)
    reader = anthropic.AsyncAnthropic(max_retries=8)  # ride out tier rate limits on the full run
    sem = asyncio.Semaphore(4)
    lock = asyncio.Lock()
    counter = {"n": 0}

    async def _query_with_retry(payload):
        """Retry transient transport drops and 5xx — an unhandled one kills the phase."""
        last_err = None
        for attempt in range(6):
            try:
                r = await aegis.post("/memories/query", json=payload)
            except httpx.TransportError as exc:
                last_err = repr(exc)
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if r.status_code == 429:
                await asyncio.sleep(int(r.headers.get("Retry-After", "10")))
                last_err = "429 rate limited"
                continue
            if r.status_code >= 500:
                last_err = f"{r.status_code}: {r.text[:200]}"
                await asyncio.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            return r
        raise RuntimeError(f"query failed after retries (last error: {last_err})")

    async def answer_one(entry):
        qid = entry["question_id"]
        async with sem:
            r = await _query_with_retry({
                "query": entry["question"],
                "namespace": ns(qid),
                "agent_id": ns(qid),
                "top_k": top_k,
            })
            memories = r.json()["memories"]
            context = "\n\n---\n\n".join(m["content"] for m in memories)
            user_msg = (
                f"Current date: {entry['question_date']}\n\n"
                f"Retrieved memories:\n\n{context}\n\n"
                f"Question: {entry['question']}"
            )
            msg = await reader.messages.create(
                model=READER_MODEL,
                max_tokens=1024,
                system=READER_SYSTEM,
                messages=[{"role": "user", "content": user_msg}],
            )
            hypothesis = "".join(b.text for b in msg.content if b.type == "text").strip()
            async with lock:
                jsonl_append(hyp_path, {
                    "question_id": qid,
                    "hypothesis": hypothesis,
                    "retrieved_memory_ids": [m["id"] for m in memories],
                    "n_retrieved": len(memories),
                    "usage": {"input": msg.usage.input_tokens, "output": msg.usage.output_tokens},
                })
                counter["n"] += 1
                print(f"[answer {counter['n']}] {qid}: {hypothesis[:80]!r}", flush=True)

    try:
        todo = [
            e for e in data
            if e["question_id"] not in done and e["question_id"] not in ingest_failed
        ]
        # return_exceptions: one question's failure must not abort the other 499.
        outcomes = await asyncio.gather(
            *(answer_one(e) for e in todo), return_exceptions=True
        )
        errs = [
            (e["question_id"], repr(o)[:200])
            for e, o in zip(todo, outcomes) if isinstance(o, BaseException)
        ]
        if errs:
            print(f"\n{len(errs)} questions failed to answer: {errs[:5]}")
            print("re-run the 'answer' phase to retry them.")
    finally:
        await aegis.aclose()
        await reader.close()  # close inside the loop to avoid teardown noise on Windows


# ---------------------------------------------------------------- judge

# Official LongMemEval judge prompts, vendored verbatim from
# https://github.com/xiaowu0162/LongMemEval/blob/main/src/evaluation/evaluate_qa.py
# Reproduced for comparability: changing the wording changes what the benchmark measures.
def get_anscheck_prompt(task, question, answer, response, abstention=False):
    if not abstention:
        if task in ['single-session-user', 'single-session-assistant', 'multi-session']:
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. \n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
        elif task == 'temporal-reasoning':
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is still correct. \n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
        elif task == 'knowledge-update':
            template = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous information along with an updated answer, the response should be considered as correct as long as the updated answer is the required answer.\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
        elif task == 'single-session-preference':
            template = "I will give you a question, a rubric for desired personalized response, and a response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
        else:
            raise NotImplementedError
        return template.format(question, answer, response)
    template = "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the model correctly identifies the question as unanswerable. The model could say that the information is incomplete, or some other information is given but the asked information is not.\n\nQuestion: {}\n\nExplanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the question as unanswerable? Answer yes or no only."
    return template.format(question, answer, response)


async def phase_judge(data, results_dir: Path):
    from openai import AsyncOpenAI

    hyp = jsonl_read(results_dir / "hypotheses.jsonl")
    judged_path = results_dir / "judged.jsonl"
    done = jsonl_read(judged_path)
    client = AsyncOpenAI(max_retries=8)  # judge calls must survive transient drops too
    sem = asyncio.Semaphore(4)
    lock = asyncio.Lock()

    async def judge_one(entry):
        qid = entry["question_id"]
        prompt = get_anscheck_prompt(
            entry["question_type"], entry["question"], entry["answer"],
            hyp[qid]["hypothesis"], abstention="_abs" in qid,
        )
        async with sem:
            completion = await client.chat.completions.create(
                model=JUDGE_MODEL,
                messages=[{"role": "user", "content": prompt}],
                n=1, temperature=0, max_tokens=10,
            )
        label = "yes" in completion.choices[0].message.content.strip().lower()
        u = completion.usage
        async with lock:
            jsonl_append(judged_path, {
                "question_id": qid, "question_type": entry["question_type"],
                "label": label, "judge_model": JUDGE_MODEL,
                # Recorded so per-arm spend is measured, not estimated (W4.3).
                "usage": {"input": u.prompt_tokens, "output": u.completion_tokens},
            })
            print(f"[judge] {qid} ({entry['question_type']}): {'CORRECT' if label else 'WRONG'}", flush=True)

    todo = [e for e in data if e["question_id"] in hyp and e["question_id"] not in done]
    missing = [e["question_id"] for e in data if e["question_id"] not in hyp]
    if missing:
        print(f"warning: {len(missing)} questions have no hypothesis yet: {missing[:5]}")
    outcomes = await asyncio.gather(*(judge_one(e) for e in todo), return_exceptions=True)
    errs = [
        (e["question_id"], repr(o)[:200])
        for e, o in zip(todo, outcomes) if isinstance(o, BaseException)
    ]
    if errs:
        print(f"\n{len(errs)} questions failed to judge: {errs[:5]}")
        print("re-run the 'judge' phase to retry them.")


# ---------------------------------------------------------------- score

def phase_score(data, results_dir: Path, top_k: int):
    judged = jsonl_read(results_dir / "judged.jsonl")
    if not judged:
        print("nothing judged yet"); return
    by_type: dict[str, list[int]] = {}
    for rec in judged.values():
        by_type.setdefault(rec["question_type"], []).append(1 if rec["label"] else 0)
    overall = [x for v in by_type.values() for x in v]
    manifest = jsonl_read(results_dir / "ingest_manifest.jsonl")
    total_rounds = sum(m.get("rounds", 0) for m in manifest.values())
    total_rejected = sum(m.get("rejected", 0) for m in manifest.values())

    # Evidence-rejection cross-check: did write-time screening reject any round
    # from a session that contains the answer? The dataset labels answer-bearing
    # sessions (answer_session_ids), and rejections carry their session_id.
    answer_sids = {e["question_id"]: set(e["answer_session_ids"]) for e in data}
    evidence_rejected = []
    for qid, m in manifest.items():
        for rej in m.get("rejections", []):
            if rej.get("session_id") in answer_sids.get(qid, set()):
                evidence_rejected.append({
                    "question_id": qid, "session_id": rej["session_id"],
                    "detail": rej.get("detail", ""),
                })
    report = {
        "benchmark": "LongMemEval_S",
        "dataset_revision": DATASET_REVISION,
        "dataset_sha256": DATASET_SHA256,
        "system": "aegis-memory (semantic retrieval, per-round ingest, agent-private scope)",
        "reader_model": READER_MODEL,
        "judge_model": JUDGE_MODEL,
        "top_k": top_k,
        "sample_seed": SEED,
        "ingested_rounds": total_rounds,
        "rounds_rejected_by_write_screening": total_rejected,
        "questions_with_evidence_rejected": len(evidence_rejected),
        "evidence_rejections": evidence_rejected,
        "questions_failed_ingest": sorted(jsonl_read(results_dir / "ingest_failures.jsonl")),
        "n_questions": len(overall),
        "accuracy": round(sum(overall) / len(overall), 4),
        "accuracy_by_type": {
            t: {"accuracy": round(sum(v) / len(v), 4), "n": len(v)}
            for t, v in sorted(by_type.items())
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    out = results_dir / "report.json"
    out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    print(f"\nsaved to {out}")


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("phase", choices=["ingest", "answer", "judge", "score", "all"])
    ap.add_argument("--limit", type=int, default=None, help="run on a seeded sample of N questions")
    ap.add_argument("--top-k", type=int, default=15)
    ap.add_argument("--results-dir", default=None)
    ap.add_argument(
        "--trust-plan", choices=["none", "mixed", "evidence"], default="none",
        help="ingest-time trust assignment (W4.3). none = W4.2 behaviour, all internal.",
    )
    args = ap.parse_args()

    load_env()
    for key in ("AEGIS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        if not os.environ.get(key):
            sys.exit(f"missing {key} (set env var or repo .env)")

    results_dir = Path(args.results_dir) if args.results_dir else (
        HERE / "results" / (f"n{args.limit}" if args.limit else "full")
    )
    results_dir.mkdir(parents=True, exist_ok=True)
    data = load_dataset(args.limit)
    print(f"dataset: {len(data)} questions | results: {results_dir}")

    print(f"namespace suffix: {NS_SUFFIX!r} | trust plan: {args.trust_plan}")

    if args.phase in ("ingest", "all"):
        asyncio.run(phase_ingest(data, results_dir, args.trust_plan))
    if args.phase in ("answer", "all"):
        asyncio.run(phase_answer(data, results_dir, args.top_k))
    if args.phase in ("judge", "all"):
        asyncio.run(phase_judge(data, results_dir))
    if args.phase in ("score", "all"):
        phase_score(data, results_dir, args.top_k)


if __name__ == "__main__":
    main()
