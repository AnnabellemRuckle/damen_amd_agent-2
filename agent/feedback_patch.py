"""
agent/feedback_patch.py
Correction-feedback injection (Feature 5 — Round 5).

When a human corrects an extracted field (e.g. interval was "500 hours" but
the correct value is "250 hours"), the correction is written to
logs/feedback.jsonl.  At the next extraction for similar equipment the top-k
most relevant past corrections are injected into the prompt as negative few-shot
examples so the same mistake is never repeated on similar manuals.

This requires no new ML dependencies — similarity is computed with difflib.
An optional FAISS upgrade path is noted in comments but not required.

Usage
-----
  from agent.feedback_patch import get_patch_store

  # Record a human correction (call from the review/edit API endpoint):
  get_patch_store().record_correction(
      equipment_class="diesel_engine",
      component_tag="fuel_filter",
      field="interval",
      wrong_value="500 hours",
      correct_value="250 hours",
      manual_sid="Caterpillar_C18",
  )

  # At extraction time (called automatically by _build_user_prompt_auto):
  prefix = get_patch_store().build_patch_prompt(
      equipment_class="diesel_engine",
      component_tag="lube_oil_filter",
  )
  # prefix is injected at the top of the user prompt.

Where it fits (the feedback loop):
    1. A reviewer edits a job in the web UI and the browser (web/app.js) POSTs
       the before/after values to the feedback endpoint in server.py.
    2. server.py calls get_patch_store().record_correction(...), which appends
       one JSON line to logs/feedback.jsonl.
    3. On the next extraction, agent/step2_analyze_manuals.py calls
       get_patch_store().reload() to pick up new lines, then
       build_patch_prompt(...) to prepend the most similar past corrections
       to the AI prompt.

    logs/feedback.jsonl is git-ignored (it contains extraction content). To
    "reset" what the agent has learned, delete or edit that file.
"""

import json
import logging
import os
from difflib import SequenceMatcher
from pathlib import Path
from threading import Lock

logger = logging.getLogger(__name__)

_FEEDBACK_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "logs", "feedback.jsonl"
)

_TOP_K = 4          # max corrections injected per prompt
_MIN_SCORE = 0.30   # minimum similarity to be considered relevant


class FeedbackPatchStore:
    """Load, record, and retrieve extraction corrections.

    Thread-safe: all mutation goes through a Lock so the store can be used
    from the parallel extraction executor without races.
    """

    def __init__(self, feedback_path: str = _FEEDBACK_PATH):
        self._path = Path(feedback_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._patches: list[dict] = []
        self._lock = Lock()
        self._load()

    # ── persistence ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        """Read all corrections from disk into memory.  Must be called with lock held
        or during single-threaded init.  Replaces the current in-memory list."""
        if not self._path.exists():
            return
        loaded = 0
        new_patches: list[dict] = []
        try:
            with self._path.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if rec.get("type") == "correction":
                            new_patches.append(rec)
                            loaded += 1
                    except json.JSONDecodeError:
                        pass
        except OSError:
            pass
        self._patches = new_patches
        if loaded:
            logger.debug("FeedbackPatchStore: loaded %d correction(s)", loaded)

    def reload(self) -> None:
        """Re-read corrections from disk.  Call at extraction start so corrections
        written since the server started (e.g. by human reviewers) are picked up."""
        with self._lock:
            self._load()
        logger.debug("FeedbackPatchStore: reloaded from disk (%d entries)", len(self._patches))

    def record_correction(
        self,
        equipment_class: str,
        component_tag: str,
        field: str,
        wrong_value: str,
        correct_value: str,
        manual_sid: str = "",
    ) -> None:
        """Persist a human correction and add it to the in-memory index."""
        rec = {
            "type": "correction",
            "equipment_class": (equipment_class or "").strip(),
            "component_tag": (component_tag or "").strip(),
            "field": (field or "").strip(),
            "wrong_value": (wrong_value or "").strip(),
            "correct_value": (correct_value or "").strip(),
            "manual_sid": (manual_sid or "").strip(),
        }
        with self._lock:
            try:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError as e:
                logger.warning("FeedbackPatchStore: could not write correction: %s", e)
                return
            self._patches.append(rec)
        logger.info(
            "FeedbackPatchStore: recorded correction %s/%s field='%s'",
            equipment_class, component_tag, field,
        )

    # ── retrieval ─────────────────────────────────────────────────────────────

    @staticmethod
    def _sim(a: str, b: str) -> float:
        """Token-order-insensitive similarity.

        Sorts tokens alphabetically before comparing so "fuel_filter" and
        "filter_fuel" score the same — prevents false near-miss failures when
        the same part is described with different word order across manuals.
        """
        if not a or not b:
            return 0.0
        def _norm(s: str) -> str:
            return " ".join(sorted(s.lower().replace("_", " ").split()))
        return SequenceMatcher(None, _norm(a), _norm(b)).ratio()

    def _score(self, patch: dict, equipment_class: str, component_tag: str) -> float:
        """Relevance (0–1) of a stored correction to the equipment being extracted now."""
        eq_sim   = self._sim(patch.get("equipment_class", ""), equipment_class)
        comp_sim = self._sim(patch.get("component_tag", ""), component_tag)
        # Component tag weighted higher: a wrong interval on a different component
        # within the same equipment class is more misleading than a right interval
        # on a similar component in a different class.
        return 0.40 * eq_sim + 0.60 * comp_sim

    def build_patch_prompt(
        self,
        equipment_class: str = "",
        component_tag: str = "",
        top_k: int = _TOP_K,
    ) -> str:
        """Return a prompt prefix listing the most relevant past corrections.

        Returns an empty string when no relevant corrections exist.
        The prefix is designed to be prepended to the user prompt so the model
        sees real past mistakes before reading the document.
        """
        with self._lock:
            patches = list(self._patches)

        if not patches:
            return ""

        scored = sorted(
            patches,
            key=lambda p: self._score(p, equipment_class, component_tag),
            reverse=True,
        )
        relevant = [
            p for p in scored[:top_k]
            if self._score(p, equipment_class, component_tag) >= _MIN_SCORE
        ]
        if not relevant:
            return ""

        lines = ["[CORRECTION HISTORY - these were past extraction mistakes; do NOT repeat them:]"]
        for p in relevant:
            eq   = p.get("equipment_class", "?")
            comp = p.get("component_tag", "?")
            fld  = p.get("field", "?")
            wrong  = p.get("wrong_value", "?")
            right  = p.get("correct_value", "?")
            lines.append(
                f"  [WRONG] {eq}/{comp} field '{fld}': "
                f"'{wrong}' was incorrect. Correct value: '{right}'."
            )
        return "\n".join(lines) + "\n\n"

    def __len__(self) -> int:
        with self._lock:
            return len(self._patches)


# ── module-level singleton ────────────────────────────────────────────────────

_store: FeedbackPatchStore | None = None
_store_lock = Lock()


def get_patch_store(feedback_path: str = _FEEDBACK_PATH) -> FeedbackPatchStore:
    """Return the module-level singleton FeedbackPatchStore (lazy init)."""
    global _store
    # Double-checked locking: the cheap unlocked check avoids taking the lock on
    # every call; the second check inside the lock stops two threads that both
    # saw None from each creating their own store.
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = FeedbackPatchStore(feedback_path)
    return _store
