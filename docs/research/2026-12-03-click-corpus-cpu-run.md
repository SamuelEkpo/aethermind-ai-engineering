# Experiment note — first real-corpus training run (CPU, reduced scale)

Date: 2026-12-03 · Run by: Muse (Edith), on Samuel's explicit approval ·
Status: local only — nothing pushed, published, or deployed.

## Purpose

Close the Phase 5 gap "run initial training experiments, evaluate, document
results" at a scale that is honestly feasible on a CPU-only machine, using a
real licensed corpus instead of the seed corpus. This is **not** the
`small.toml` run: `small.toml` is a GPU preset (20,000 steps, device=cuda,
~15–20M params). This run uses the `tiny` preset on CPU and is labelled as
such everywhere.

## Corpus (Phase 3: select initial training corpus / prepare datasets)

- Source: pallets/click, commit `08b803cf32ceb2ae6a772c62d5da42757a897d44`
  (BSD-3-Clause), cloned locally and ingested with the project's own
  pipeline: `python -m packages.data_pipeline.cli --source <click checkout>
  --name click --source-url https://github.com/pallets/click --commit 08b803…`
- Result reproduced the existing manifest exactly: 128 of 134 files kept,
  1,317,903 bytes → `datasets/processed/click.txt`
  (manifest regenerated in place: `datasets/manifests/click.md`).
- Tokenized with the v2 tokenizer below: **363,194 tokens**.
- Split (chronological, per train_lm): train 80% / val 10% (36,319 tokens) /
  test 10% (36,320 tokens, held out, used once at the end on the best
  checkpoint).

## Tokenizer v2

- Command: `python -m training.scripts.train_tokenizer --input-dir
  datasets/processed --vocab-size 4000 --output
  training/checkpoints/tokenizer/tokenizer.json` (took ~2m29s)
- Achieved vocab: 4,000. Sanity evaluation (`evaluate_tokenizer`):
  2.92 bytes/token on its held-out samples, lossless round-trip OK.
- This replaces the v1 seed tokenizer (2,000 vocab, 37 KB seed corpus) for
  local work. See `datasets/manifests/tokenizer_v2.md`.

## Training run

- Command: `python -m training.scripts.train_lm --config-file
  training/configs/tiny.toml --corpus-dir datasets/processed --steps 500
  --eval-every 50`
- Config: tiny preset — d_model 128, 2 layers, 4 heads, seq_len 64,
  batch 8, lr 3e-4, warmup 50, seed 42, device CPU. Vocab 4,000 (from the
  v2 tokenizer) → **925,184 parameters**.
- Wall time: ~7.5 min total, of which the training loop was 142 s
  (the rest is pure-Python BPE encoding of the corpus).
- Train loss: 8.246 (step 1) → 5.983 (step 500, noisy per-step values).
- Validation (every 50 steps, best-checkpoint selection):
  val loss 7.525 → **5.3273 best**, val perplexity **205.88**.
- Checkpoints: best `training/checkpoints/lm_tiny/`, final
  `training/checkpoints/lm_tiny_final/`, resumable state in
  `training/checkpoints/lm_tiny_state/`, metrics JSONL in
  `training/checkpoints/lm_tiny_logs/metrics.jsonl`.

## Evaluation

- Held-out test, reported by train_lm on the best checkpoint:
  **loss 5.9273, perplexity 375.14** (test split never used for selection).
- Standalone re-check: `python -m training.scripts.evaluate_lm --checkpoint
  training/checkpoints/lm_tiny --corpus-dir datasets/processed`
  → loss **5.8425**, perplexity **344.65** over 25,600 tokens
  (its last-15% slice, 50-batch cap — a different slice from the test
  split, hence the different number).

## Honest limitations

- Tiny model + 500 steps + a single small corpus: perplexity in the
  hundreds means this proves the pipeline end-to-end on real data; it is
  not a useful language model yet.
- A faithful `small.toml` (or base) run still needs GPU compute
  (Phase 2 cloud workflow, still open) — that decision is Samuel's,
  at the deployment/scale-up stage.
- Corpus is one project (Click) only; diversity is minimal.

## Also done alongside this run (local code changes)

- Phase 8 TODOs: graceful DB/Redis init in `apps/api/main.py`
  (`_try_init_db` / `_try_init_redis`, following `_try_load_engine`),
  real readiness checks in `apps/api/routes/health.py`
  (reports `degraded` when Postgres/Redis are unreachable).
- Phase 7 remainder: BM25 code retrieval exposed as `GET /v1/search`
  (`apps/api/routes/search.py`, root configurable via `CODE_INDEX_ROOT`).
