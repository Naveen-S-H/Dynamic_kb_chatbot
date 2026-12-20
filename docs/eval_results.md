# RAG Evaluation Results

## Eval Run — 2026-12-18 03:40:21 UTC (`mode=retrieval`)

- **Config:** `similarity_threshold=0.45`, `rag_top_k=5`, `chunk_max_chars=1800`, `model=gemini-2.5-flash`
- **Note:** Baseline retrieval run (default SIMILARITY_THRESHOLD=0.45)

| Metric | Value |
| --- | --- |
| Cases Passed | 17 / 24 |
| Retrieval Recall@K | 100.0% |
| Citation Accuracy | N/A |
| Keyword Grounding Rate | N/A |
| Abstention Accuracy | 0.0% |
| P50 Latency | 485.0 ms |
| P95 Latency | 1657.0 ms |
| Avg Cost / Query | $0.00000000 (INR 0.000000) |

### Failed Cases

- **`unans-01`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``
- **`unans-02`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html'] | retrieved=['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html'] | preview=``
- **`unans-03`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``
- **`unans-04`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html'] | retrieved=['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``
- **`unans-05`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``
- **`unans-06`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/json.html'] | preview=``
- **`unans-07`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/json.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``

---

## Eval Run — 2026-12-18 03:43:46 UTC (`mode=retrieval`)

- **Config:** `similarity_threshold=0.6`, `rag_top_k=5`, `chunk_max_chars=1800`, `model=gemini-2.5-flash`
- **Note:** Tuned SIMILARITY_THRESHOLD=0.60 based on score gap (out-of-domain <=0.545 vs in-domain >=0.675)

| Metric | Value |
| --- | --- |
| Cases Passed | 23 / 24 |
| Retrieval Recall@K | 100.0% |
| Citation Accuracy | N/A |
| Keyword Grounding Rate | N/A |
| Abstention Accuracy | 85.71% |
| P50 Latency | 567.0 ms |
| P95 Latency | 1458.0 ms |
| Avg Cost / Query | $0.00000000 (INR 0.000000) |

### Failed Cases

- **`unans-03`** (unanswerable): False positive retrieval on ['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | preview=``

---

## Eval Run — 2026-12-18 03:45:33 UTC (`mode=full`)

- **Config:** `similarity_threshold=0.6`, `rag_top_k=5`, `chunk_max_chars=1800`, `model=gemini-2.5-flash`
- **Note:** Full end-to-end RAG evaluation with SIMILARITY_THRESHOLD=0.60

| Metric | Value |
| --- | --- |
| Cases Passed | 23 / 24 |
| Retrieval Recall@K | 100.0% |
| Citation Accuracy | 100.0 |
| Keyword Grounding Rate | 100.0 |
| Abstention Accuracy | 85.71% |
| P50 Latency | 3039.0 ms |
| P95 Latency | 3883.0 ms |
| Avg Cost / Query | $0.00084947 (INR 0.072205) |

### Failed Cases

- **`unans-03`** (unanswerable): Did not abstain with fallback message; Hallucinated citations: ['https://docs.python.org/3/library/uuid.html'] | retrieved=['https://docs.python.org/3/library/uuid.html', 'https://docs.python.org/3/library/uuid.html'] | preview=`Based on the provided documentation, Python's `uuid` module does not contain a `uuid.uuid9()` functi`
