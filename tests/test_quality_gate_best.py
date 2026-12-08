"""Repair rounds must preserve the highest-scoring draft."""

from intelligence import quality_gate as qg


def test_enforce_keeps_best_sections_when_repair_score_drops(monkeypatch):
    scores = iter((82.0, 61.0))

    def score_draft(sections, analysis):
        score = next(scores)
        return {
            "status": qg.BLOCKED,
            "score": score,
            "blockers": [],
            "rows": [],
        }

    monkeypatch.setattr(qg, "score_draft", score_draft)
    original = {"methodology": "best draft"}

    def repair(sections, gate):
        return {"methodology": "worse draft"}

    result = qg.enforce(original, {}, repair=repair, max_rounds=1)

    assert result["methodology"] == "best draft"
    assert result["quality_gate"]["score"] == 82.0
    assert result["quality_gate"]["score_history"] == [82.0, 61.0]
    assert result["quality_gate"]["repair_rounds"] == 1
