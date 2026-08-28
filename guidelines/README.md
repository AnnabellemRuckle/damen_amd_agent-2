# Damen guidelines

Put **`Create maintenance tasks Guidelines_Maximo 2.0.docx`** in this folder.

## Why it matters

Without it the agent falls back to a built-in *summary* of the Damen rules that
lives in `agent/guidelines.py`. The summary is a paraphrase; the real document is
authoritative and, when present, is appended verbatim to the system prompt and
**overrides the summary on any conflict**.

This is the cheapest available improvement to extraction quality — no code
change, no extra cost per run.

## How to confirm it was picked up

```
GET /api/health   ->   "guidelines_docx_loaded": true
```

The startup log also prints `Damen guidelines loaded from: <path>`. If the file
is missing you get a warning instead, naming this folder.

## Alternative location

Set `DAMEN_GUIDELINES_PATH` to the file, or to a folder containing it:

```
DAMEN_GUIDELINES_PATH=C:\path\to\Create maintenance tasks Guidelines_Maximo 2.0.docx
```

## Note

The `.docx` is Damen internal material and is **git-ignored** here on purpose —
it should not be committed to a shared repository.
