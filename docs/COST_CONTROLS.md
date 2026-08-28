# Cost Controls

Every figure below is measured against this codebase, not estimated from
pricing pages. Prices come from `AZURE_OPENAI_PRICE_INPUT` / `_OUTPUT`
(defaults: $0.002 / $0.008 per 1k tokens).

## Where the money goes

The system prompt — extraction rules, Damen guidelines and any gold examples —
is **resent with every extraction call**:

| Component | Tokens |
|---|---|
| `SYSTEM_PROMPT_AUTO` | 4,512 |
| Damen guidelines | 6,993 |
| json-mode override | 100 |
| **Total, every call** | **~11,605** |

That is **32% of a full extraction call**, before any manual text. It is why the
number of calls — not their size — is the thing worth capping.

| Call | Approx. cost |
|---|---|
| Extraction pass (100k chars of manual) | **$0.073** |
| Triage chunk | $0.013 |
| Judge (per 5 jobs) | $0.0015 |
| Coherence agent (per call, 2 per job) | $0.0012 |

## What a run costs

**Small manual** (fits one call — most manuals): **1 extraction call, no triage.**
Identical to before any of this work. Roughly **$0.08–0.10** all in.

**Large manual** (needs several passes), at default settings:

| Stage | Calls | Cost |
|---|---|---|
| Triage | ≤ 8 | ≤ $0.10 |
| Extraction | ≤ 5 | ≤ $0.37 |
| Judge | ~1 per 5 jobs | ~$0.01 |
| Coherence | ≤ 8 jobs × 2 | ≤ $0.02 |
| **Ceiling** | | **~$0.50** |

Before this work the same manual cost about $0.09 — and silently discarded
everything past the first ~5% of its maintenance content. The extra spend buys
the rest of the manual.

## The controls

| Setting | Default | Effect |
|---|---|---|
| `AMD_MAX_EXTRACTION_CHUNKS` | `5` | Hard ceiling on extraction passes per manual. **`1` reproduces the old cost exactly**, at the old recall. |
| `AMD_MAX_TRIAGE_CHUNKS` | `8` | Ceiling on triage calls. |
| `AMD_MAX_COHERENCE_SECTIONS` | `8` | Jobs given the coherence check, lowest confidence first. `0` disables it. |
| `AMD_MAX_COST_USD` | `0` | Hard budget. Checked **before** each pass, so a run aborts rather than overspending. |
| `AMD_CACHE_ENABLED` | `true` | Re-running an unchanged manual costs nothing. |

Free savings applied automatically:

- **Small manuals never pay for triage** — the whole document already fits.
- **Chunks with no maintenance vocabulary are skipped locally.** Dimension
  tables and parts lists cannot contain PM procedures, so no model call is made
  to confirm it. On a spec-heavy manual this removed most triage calls.
- **Images are sent with the first pass only.** Repeating them per pass would
  repeat their token cost for no gain.
- **Extraction stops early** if the first two passes find no PM content — that
  is a specification sheet, not a service manual.
- **The validation retry sends only the invalid jobs**, not the manual. It used
  to resend the whole prompt: 99.9% of the retry was the original text.

## Seeing the cost before it happens

A multi-pass manual reports its estimate in the progress line before spending:

```
340-JE~1.PDF: 3 extraction passes needed (~109,815 input tokens, est. $0.32)
```

When the cap truncates a manual, the log says exactly what was left out:

```
Cost cap: 1025 PM page(s) need 5 extraction pass(es) but the limit is 3.
Extracting the 3 most maintenance-dense pass(es); 2 pass(es) (~400 pages)
NOT extracted. Raise AMD_MAX_EXTRACTION_CHUNKS to cover the whole manual at
proportionally higher cost.
```

Nothing is dropped silently.

## Tuning

- **Cost matters more than completeness** → `AMD_MAX_EXTRACTION_CHUNKS=1`,
  `AMD_MAX_COHERENCE_SECTIONS=0`. Back to the original spend.
- **Completeness matters more than cost** → raise
  `AMD_MAX_EXTRACTION_CHUNKS` until the "NOT extracted" warning stops appearing.
  Cost rises roughly linearly: each pass is about $0.073.
- **Hard limit per run** → set `AMD_MAX_COST_USD`. It aborts cleanly and reports
  what was spent.

## Pre-run estimate

Before extraction starts, the sidebar shows the page count, how many AI passes
the manual needs and what it will cost. Page counts are read from the PDF in the
browser with pdf.js, so the estimate needs no upload and costs nothing. If the
manual needs more passes than the cap allows, the estimate says so explicitly.

## Token ceiling

`AZURE_OPENAI_MAX_TOKENS` defaults to **16384**. Reasoning deployments spend part
of that budget on reasoning before producing any output, so a ceiling tuned for a
plain completion model truncates the JSON mid-array. The response then parses to
zero jobs and the run reports "no maintenance content found" — blaming the manual
rather than the ceiling.

Measured on a real 24-job manual: 7,324 completion tokens against an 8,192 limit.
A truncated response is now logged explicitly and names the setting to raise.
