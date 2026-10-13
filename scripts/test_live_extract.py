"""Full end-to-end test of all 3 live-AI steps.

What it does:
    Acts like the browser: drives a RUNNING server (python server.py) through
    its HTTP API using the Alfa Laval sample manual:
        1. POST /api/extract (Live mode, dry_run=false) then poll
           /api/status/{sid} every 2 s for up to 3 minutes
        2. POST /api/generate-docs approving every extracted job
        3. POST /api/generate-html
    It is a manual smoke test, not part of the pytest suite.

Before running:
    - Start the server in another terminal: python server.py
    - Needs `httpx` (a dev dependency: pip install httpx, or
      pip install -e .[dev]). It is also what the pytest suite uses.
    - Azure OpenAI must be configured in .env. This makes REAL AI calls and
      costs money (unless the response is already in .cache/amd/).

Run:  python scripts/test_live_extract.py
"""
import json, time, os, sys

import httpx

BASE = "http://127.0.0.1:7860"
# One client for every request. httpx's default timeout is only 5 s, which
# generating many Word documents can exceed, so allow up to 2 minutes.
http = httpx.Client(timeout=120)
ROOT = os.path.join(os.path.dirname(__file__), "..")

# Try PDF first, fall back to TXT
for fname in ("Alfa_Laval_WHPX413_Separator_Manual.pdf",
               "Alfa_Laval_WHPX413_Separator_Manual.txt"):
    p = os.path.join(ROOT, "input", "manuals", fname)
    if os.path.exists(p):
        manual_path = p
        break
else:
    sys.exit("No manual found in input/manuals/")

print(f"Using manual: {os.path.basename(manual_path)}")

# ── STEP 1: extract ─────────────────────────────────────────────────────────
ctype = "application/pdf" if manual_path.endswith(".pdf") else "text/plain"
with open(manual_path, "rb") as f:
    resp = http.post(BASE + "/api/extract",
        files=[("files", (os.path.basename(manual_path), f, ctype))],
        data={"vessel": "Test", "preparer": "Test", "dry_run": "false"})

print("POST /api/extract:", resp.status_code)
if resp.status_code != 200:
    print("ERROR:", resp.text); sys.exit(1)

sid = resp.json().get("session")
print("Session:", sid)

for i in range(90):
    time.sleep(2)
    s = http.get(f"{BASE}/api/status/{sid}").json()
    status = s.get("status", "")
    msg = s.get("msg", "")[:120]
    print(f"  [{i*2}s] {status}: {msg}")
    if status == "error":
        print("\nEXTRACTION FAILED:", json.dumps(s, indent=2)[:3000])
        sys.exit(1)
    if status == "done":
        jobs = s.get("result", {}).get("jobs", [])
        print(f"  ✓ Extraction done — {len(jobs)} job(s)")
        break
else:
    print("TIMEOUT waiting for extraction"); sys.exit(1)

# ── STEP 2: generate-docs ───────────────────────────────────────────────────
print("\nPOST /api/generate-docs ...")
all_idx = [j["index"] for j in jobs]
resp2 = http.post(BASE + "/api/generate-docs",
    json={"session": sid, "approved_indices": all_idx, "edits": {}, "manual_jobs": []})
print("Status:", resp2.status_code)
if resp2.status_code != 200:
    print("ERROR:", resp2.text[:1000]); sys.exit(1)
docs = resp2.json().get("docs", [])
print(f"  ✓ {len(docs)} doc(s) generated")

# ── STEP 3: generate-html ───────────────────────────────────────────────────
print("\nPOST /api/generate-html ...")
resp3 = http.post(BASE + "/api/generate-html",
    json={"session": sid})
print("Status:", resp3.status_code)
if resp3.status_code != 200:
    print("ERROR:", resp3.text[:1000]); sys.exit(1)
result = resp3.json()
plans = result.get("plans", [])
print(f"  ✓ {len(plans)} plan(s) in final export")
print("\nAll 3 steps completed successfully.")
print("Telemetry:", json.dumps(result.get("metrics"), indent=2))
