"""
Test suite for the Damen AMD agent.

Run everything from the project root:
    python -m pytest            (settings come from [tool.pytest.ini_options]
                                 in pyproject.toml)
Needs `pytest` and `httpx` (httpx is used by FastAPI's TestClient) in addition
to requirements.txt.

None of these tests call Azure OpenAI: the ones that drive extraction pass a
fake key with an invalid endpoint, stop before the AI step, or replace the
client with a stub. They run offline and cost nothing. Several of them read
the synthetic sample manuals in input/manuals/, so do not delete those.

What each file covers:
    test_regressions.py              Pinned bugs from the full review: crashes,
                                     data corruption, server endpoints (via
                                     TestClient), cancellation, cost caps, uploads.
    test_step2_helpers.py            Parsing the AI's JSON reply, confidence
                                     coercion, language detection, page selection.
    test_interval_parsing.py         agent/jobplans._parse_interval — how an
                                     interval fills the Word "Master PM" row.
    test_image_extraction.py         Figure extraction from PDFs (needs PyMuPDF;
                                     skipped without it).
    test_image_pipeline_e2e.py       Figures flowing from PDF → PMSection →
                                     embedded in the .docx and Maximo HTML.
    test_accuracy_benchmark.py       Scores the deterministic pipeline parts
                                     (normalisation, grounding, tables, dedup)
                                     against an 80% accuracy target.
    test_gold_evaluation.py          Field-level F1 against hand-checked answers
                                     in tests/gold/*.gold.json (skipped when no
                                     gold files exist). scripts/bootstrap_gold.py
                                     helps create those files.
    test_pipeline_accuracy_objective.py  Same gold files, but runs the real
                                     non-AI extraction code on the sample PDFs.
"""
