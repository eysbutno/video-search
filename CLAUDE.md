# video-search

## What this is
Local multimodal video search. Videos from MEGA → clips → Qwen3-VL-Embedding-2B
→ FAISS + SQLite → FastAPI → web UI. Single user, runs on an RTX 5070 Ti (16 GB).

## Layout
- vsearch/  shared code (config, db, embed, search). Scripts import from here.
- scripts/  numbered pipeline steps; ingest.py runs them in order.
- data/     gitignored. raw/, proxies/, work/, labels/, db.sqlite, index.faiss
- eval/     hand-labeled test set. NEVER read for training or tuning.
- app/      web UI.

## Rules
- DO NOT edit vsearch/search.py, scripts/eval.py, scripts/train_probe.py,
  or eval/ — I write those myself. Ask if a change seems needed there.
- Every pipeline step is idempotent: check files.status in SQLite, skip done work.
- All embeddings are L2-normalized before storage or search.
- Paths and settings come from config.yaml, never hardcoded.
- Python 3.12, type hints, no new dependencies without asking.
- Never touch MEGA remote files/paths, for privacy reasons.

## Commands
- python scripts/ingest.py --limit 5   # small test run
- python scripts/eval.py
- uvicorn vsearch.api.main:app --reload