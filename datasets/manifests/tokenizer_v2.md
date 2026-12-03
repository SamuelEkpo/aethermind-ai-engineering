# Tokenizer artifact manifest - v2 (Click corpus run)

Reproducible record of the second trained tokenizer artifact, following the
v1 manifest pattern. The artifact itself
(training/checkpoints/tokenizer/tokenizer.json) is gitignored; this manifest
is the durable record.

## Corpus

| File | Source | Bytes |
|---|---|---|
| click.txt | pallets/click @ 08b803cf32ceb2ae6a772c62d5da42757a897d44 (BSD-3-Clause), ingested via packages.data_pipeline.cli — see datasets/manifests/click.md | 1,317,903 |

## Training run

- Algorithm: byte-level BPE (packages/tokenizer.BPETokenizer.train)
- Requested vocab_size: 4000 — achieved: 4000
- Command: python -m training.scripts.train_tokenizer --input-dir datasets/processed --vocab-size 4000 --output training/checkpoints/tokenizer/tokenizer.json
- Date: 2026-12-03 (local run, CPU)

## Evaluation (python -m training.scripts.evaluate_tokenizer)

- Compression: 2.92 bytes per token on the evaluator's held-out samples
- Lossless round-trip: verified on all samples

## Known limitations

- Single-project corpus (Click only): merges reflect Click's code and docs,
  not general Python or prose. Retrain on a multi-project corpus before any
  scaled LM run.
- Supersedes v1 (seed corpus, vocab 2000) for local training; v1's record
  remains in datasets/manifests/tokenizer_v1.md.
