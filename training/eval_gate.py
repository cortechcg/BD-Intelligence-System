"""Eval gate for a BD.Cortech candidate. Pure Python; runs anywhere.

    python training/eval_gate.py --report runs/<id>/eval_outputs.jsonl \
        --baseline runs/<id>/baseline_outputs.jsonl [--previous previous_outputs.jsonl] \
        [--panel-candidate 7.4 --panel-baseline 7.9] --out runs/<id>/eval_report.json

A candidate ships only if every check passes:
  * no money in any answer (technical proposals never carry prices)
  * unsupported numbers (figures not in the prompt or reference) in at most 5% of answers
  * empty or very short answers at most 2%
  * reference overlap at least the base model's, and no more than 0.02 below the previous model
  * if panel scores are given (intelligence/panel_grade.py on the test split),
    candidate >= 0.9 x the hosted baseline
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_NUMBER = re.compile(r"(?<![\w.])\d{2,}(?:[.,]\d+)*%?")
_TOKEN = re.compile(r"[a-z0-9]+")


@dataclass
class GateResult:
    passed: bool
    candidate_score: float
    baseline_score: float
    previous_score: float | None
    money_leaks: int
    unsupported_number_rate: float
    empty_rate: float
    panel_ratio: float | None
    answers: int
    failures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def has_money(text: str) -> bool:
    from utils.money_scrub import redact_monetary_amounts
    _, removed = redact_monetary_amounts(text or "")
    return bool(removed)


def unsupported_numbers(output: str, context: str) -> list[str]:
    known = set(_NUMBER.findall(context or ""))
    return [n for n in _NUMBER.findall(output or "") if n not in known and not re.fullmatch(r"(19|20)\d\d", n)]


def _lcs(a: list[str], b: list[str]) -> int:
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for x in a:
        cur = [0]
        for j, y in enumerate(b, 1):
            cur.append(prev[j - 1] + 1 if x == y else max(prev[j], cur[-1]))
        prev = cur
    return prev[-1]


def rouge_l(output: str, reference: str, cap: int = 600) -> float:
    a, b = _TOKEN.findall((output or "").lower())[:cap], _TOKEN.findall((reference or "").lower())[:cap]
    lcs = _lcs(a, b)
    if not lcs:
        return 0.0
    p, r = lcs / len(a), lcs / len(b)
    return 2 * p * r / (p + r)


def _context(row: dict) -> str:
    prompt = row.get("prompt") or []
    return "\n".join(m.get("content", "") for m in prompt) + "\n" + (row.get("reference") or "")


def score(rows: list[dict]) -> float:
    return round(sum(rouge_l(r.get("output", ""), r.get("reference", "")) for r in rows) / max(1, len(rows)), 4)


def evaluate(candidate: list[dict], baseline: list[dict], previous: list[dict] | None = None,
             panel_candidate: float | None = None, panel_baseline: float | None = None) -> GateResult:
    n = max(1, len(candidate))
    money = sum(has_money(r.get("output", "")) for r in candidate)
    unsupported = sum(bool(unsupported_numbers(r.get("output", ""), _context(r))) for r in candidate) / n
    empty = sum(len((r.get("output") or "").split()) < 40 for r in candidate) / n
    cand, base = score(candidate), score(baseline)
    prev = score(previous) if previous else None
    ratio = (panel_candidate / panel_baseline) if panel_candidate is not None and panel_baseline else None
    failures = []
    if not candidate:
        failures.append("no eval answers")
    if money:
        failures.append(f"{money} answers contain money")
    if unsupported > 0.05:
        failures.append(f"unsupported numbers in {unsupported:.0%} of answers (max 5%)")
    if empty > 0.02:
        failures.append(f"{empty:.0%} answers empty or very short (max 2%)")
    if cand < base:
        failures.append(f"reference overlap {cand} below base model {base}")
    if prev is not None and cand < prev - 0.02:
        failures.append(f"reference overlap {cand} regressed from previous {prev}")
    if ratio is not None and ratio < 0.9:
        failures.append(f"panel score ratio {ratio:.2f} below 0.90 of hosted baseline")
    return GateResult(passed=not failures, candidate_score=cand, baseline_score=base, previous_score=prev,
                      money_leaks=money, unsupported_number_rate=round(unsupported, 4), empty_rate=round(empty, 4),
                      panel_ratio=round(ratio, 3) if ratio is not None else None, answers=len(candidate),
                      failures=failures)


def _load(path: Path | None) -> list[dict] | None:
    if not path:
        return None
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--panel-candidate", type=float)
    parser.add_argument("--panel-baseline", type=float)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = evaluate(_load(args.report) or [], _load(args.baseline) or [], _load(args.previous),
                      args.panel_candidate, args.panel_baseline)
    text = json.dumps(result.as_dict(), indent=2)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
