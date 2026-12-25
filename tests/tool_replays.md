# Offline tool regression tests

Run the eight synthetic checks from the repository root with Python 3.11 or newer.

```sh
python3 -B -m unittest -v tests.english_pipeline.test_tool_replays
```

Edit the input tuples in [test_tool_replays.py](english_pipeline/test_tool_replays.py) to add a case. Keep one valid control when adding a rejection. A probe passes when the application reports the expected result and preserves the required state.

| Area | Injected condition | What to check |
| --- | --- | --- |
| Files | Absent helper, denied rename, absent launcher | No fallback, prior bytes survive, retry succeeds, no unwanted launch |
| SQLite article store | Stale or Boolean revision, repeated operation ID | Rejections leave row counts unchanged. A valid patch commits once and a matching open resumes. |
| Display | Changed scope, revision or content, timeout, wrong operation, nonzero exit | Stale input stops before launch. Only confirmed checks survive. A matching receipt succeeds. |

Every case uses temporary files or simulated calls. Existing [memory tests](english_pipeline/test_memory_store.py) cover missing sources and corrupt summaries. PR #1 covers malformed and non-object opener receipts and mismatched observed revisions.
