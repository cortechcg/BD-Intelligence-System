"""Pydantic contract for analyzer JSON.

Derived from intelligence/analyzer.ANALYSIS_SCHEMA plus actual readers:
bid_scorer, main, proposal_writer, cv_matcher, budget_calculator, compliance,
tender_reader, requirement_alignment.
"""

from __future__ import annotations

import math
import re
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class AnalysisSchemaError(ValueError):
    """JSON parsed as an object but did not match the extraction schema."""


class _ExtractionModel(BaseModel):
    model_config = ConfigDict(extra="allow")


def _finite_number(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("boolean/null is not a number")
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            raise ValueError("empty string is not a number")
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"not a number: {value!r}") from exc
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise ValueError(f"not a number: {type(value).__name__}")
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _optional_number(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    return _finite_number(value)


def _optional_bool(value: Any) -> Optional[bool]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    raise ValueError("must be a boolean or null")


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if not isinstance(value, list):
        raise ValueError("expected a list of strings")
    out: list[str] = []
    for item in value:
        if item is None:
            continue
        if isinstance(item, bool) or isinstance(item, (dict, list)):
            raise ValueError("list items must be strings")
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            if not math.isfinite(float(item)):
                raise ValueError("list items must be strings")
            text = str(item).strip()
        else:
            text = str(item).strip()
        if text:
            out.append(text)
    return out


def _lenient_number(value: Any) -> Optional[float]:
    """Pull a finite number out of '75', '75%', '75 points', 75.0. Else None.

    Used for tender-stated thresholds where a strict parse would reject an
    otherwise valid analysis (the model often keeps the unit). Never raises.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:[.,]\d+)?", value.replace(",", ""))
        if not match:
            return None
        try:
            number = float(match.group(0))
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _lenient_bool(value: Any) -> Optional[bool]:
    """True/False/None from booleans or yes/no-style strings. Never raises."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "yes", "y", "allowed", "permitted", "required"}:
            return True
        if text in {"false", "no", "n", "not allowed", "not permitted", "prohibited"}:
            return False
    return None


def _lenient_str_list(value: Any) -> list[str]:
    """Like _str_list, but dict items become their text instead of failing."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if item is None or isinstance(item, bool):
            continue
        if isinstance(item, dict):
            text = " — ".join(
                str(item.get(key)).strip()
                for key in ("requirement", "name", "condition", "text", "description", "quote")
                if item.get(key)
            )
        elif isinstance(item, list):
            text = "; ".join(str(x).strip() for x in item if x)
        else:
            text = str(item).strip()
        text = " ".join(text.split())
        if text:
            out.append(text)
    return out


def _optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool) or isinstance(value, (dict, list)):
        raise ValueError("must be a string or null")
    text = str(value).strip()
    return text or None


class OpportunityExtraction(_ExtractionModel):
    title: Optional[str] = None
    client: Optional[str] = None
    donor: Optional[str] = None
    reference_number: Optional[str] = None
    submission_deadline: Optional[str] = None
    project_location: list[str] = Field(default_factory=list)
    lots_or_sites: list[str] = Field(default_factory=list)
    target_groups: list[str] = Field(default_factory=list)
    project_duration: Optional[str] = None
    estimated_budget_usd: Optional[float] = None
    currency: Optional[str] = None

    @field_validator(
        "title",
        "client",
        "donor",
        "reference_number",
        "submission_deadline",
        "project_duration",
        "currency",
        mode="before",
    )
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)

    @field_validator(
        "project_location",
        "lots_or_sites",
        "target_groups",
        mode="before",
    )
    @classmethod
    def _lists(cls, value: Any) -> list[str]:
        return _str_list(value)

    @field_validator("estimated_budget_usd", mode="before")
    @classmethod
    def _budget(cls, value: Any) -> Optional[float]:
        return _optional_number(value)


class RequirementsExtraction(_ExtractionModel):
    technical: list[str] = Field(default_factory=list)
    thematic_areas: list[str] = Field(default_factory=list)
    geographic_experience: list[str] = Field(default_factory=list)
    language_requirements: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    methodology_requirements: list[str] = Field(default_factory=list)

    @field_validator(
        "technical",
        "thematic_areas",
        "geographic_experience",
        "language_requirements",
        "certifications",
        "methodology_requirements",
        mode="before",
    )
    @classmethod
    def _lists(cls, value: Any) -> list[str]:
        return _str_list(value)


class TeamRequirementExtraction(_ExtractionModel):
    role: Optional[str] = None
    level: Optional[str] = None
    years_experience_minimum: Optional[float] = None
    required_skills: list[str] = Field(default_factory=list)
    required_geographic_experience: list[str] = Field(default_factory=list)
    required_education: Optional[str] = None
    estimated_days_of_effort: Optional[float] = None
    must_be_local: Optional[bool] = None
    local_country: Optional[str] = None

    @field_validator("role", "level", "required_education", "local_country", mode="before")
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)

    @field_validator("required_skills", "required_geographic_experience", mode="before")
    @classmethod
    def _lists(cls, value: Any) -> list[str]:
        return _str_list(value)

    @field_validator("years_experience_minimum", "estimated_days_of_effort", mode="before")
    @classmethod
    def _numbers(cls, value: Any) -> Optional[float]:
        return _optional_number(value)

    @field_validator("must_be_local", mode="before")
    @classmethod
    def _bool(cls, value: Any) -> Optional[bool]:
        return _optional_bool(value)


class DeliverableExtraction(_ExtractionModel):
    name: Optional[str] = None
    description: Optional[str] = None
    timeline: Optional[str] = None

    @field_validator("name", "description", "timeline", mode="before")
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)


class EvaluationCriterionExtraction(_ExtractionModel):
    criterion: Optional[str] = None
    weight_percent: Optional[float] = None
    description: Optional[str] = None

    @field_validator("criterion", "description", mode="before")
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)

    @field_validator("weight_percent", mode="before")
    @classmethod
    def _weight(cls, value: Any) -> Optional[float]:
        return _optional_number(value)


class AssignmentFrameworkExtraction(_ExtractionModel):
    criterion: Optional[str] = None
    description: Optional[str] = None

    @field_validator("criterion", "description", mode="before")
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)


class SubmissionRequirementsExtraction(_ExtractionModel):
    technical_proposal_page_limit: Optional[float] = None
    prescribed_proposal_sections: list[str] = Field(default_factory=list)
    cvs_required: Optional[bool] = None
    past_work_samples_required: Optional[float] = None
    references_required: Optional[float] = None
    financial_proposal_required: Optional[bool] = None
    required_annexes: list[str] = Field(default_factory=list)
    disqualifying_conditions: list[str] = Field(default_factory=list)

    @field_validator("prescribed_proposal_sections", "required_annexes", "disqualifying_conditions", mode="before")
    @classmethod
    def _sections(cls, value: Any) -> list[str]:
        return _str_list(value)

    @field_validator(
        "technical_proposal_page_limit",
        "past_work_samples_required",
        "references_required",
        mode="before",
    )
    @classmethod
    def _numbers(cls, value: Any) -> Optional[float]:
        return _optional_number(value)

    @field_validator("cvs_required", "financial_proposal_required", mode="before")
    @classmethod
    def _bools(cls, value: Any) -> Optional[bool]:
        return _optional_bool(value)


class BidAnalysisExtraction(_ExtractionModel):
    is_consultancy_contract: bool = True
    submission_type: Optional[str] = None
    cortech_fit_score: Optional[float] = None
    win_probability: Optional[float] = None
    bid_recommendation: Optional[str] = None
    effort_required: Optional[str] = None
    key_strengths: list[str] = Field(default_factory=list)
    key_gaps: list[str] = Field(default_factory=list)
    recommended_external_partners: list[str] = Field(default_factory=list)
    rationale: Optional[str] = None
    priority: Optional[str] = None

    @field_validator("is_consultancy_contract", mode="before")
    @classmethod
    def _consultancy_default(cls, value: Any) -> bool:
        # Missing/null → True (CURSOR.md). Garbage types fail, not fail-open.
        if value is None or value == "":
            return True
        if isinstance(value, bool):
            return value
        raise ValueError("is_consultancy_contract must be a boolean")

    @field_validator(
        "submission_type",
        "bid_recommendation",
        "effort_required",
        "rationale",
        "priority",
        mode="before",
    )
    @classmethod
    def _strings(cls, value: Any) -> Optional[str]:
        return _optional_str(value)

    @field_validator("cortech_fit_score", "win_probability", mode="before")
    @classmethod
    def _scores(cls, value: Any) -> Optional[float]:
        return _optional_number(value)

    @field_validator(
        "key_strengths",
        "key_gaps",
        "recommended_external_partners",
        mode="before",
    )
    @classmethod
    def _lists(cls, value: Any) -> list[str]:
        return _str_list(value)


class EligibilityExtraction(_ExtractionModel):
    """Who may bid at all. Every field is optional; older analyses lack it."""

    requirements: list[str] = Field(default_factory=list)
    disqualifiers: list[str] = Field(default_factory=list)
    joint_venture_allowed: Optional[bool] = None
    joint_venture_conditions: list[str] = Field(default_factory=list)
    local_registration_required: Optional[bool] = None
    registration_countries: list[str] = Field(default_factory=list)
    nationality_restrictions: list[str] = Field(default_factory=list)
    minimum_years_experience: Optional[float] = None
    minimum_similar_assignments: Optional[float] = None

    @model_validator(mode="before")
    @classmethod
    def _accept_list(cls, value: Any) -> Any:
        # A bare list of conditions is still eligibility evidence.
        if isinstance(value, list):
            return {"requirements": value}
        if isinstance(value, str):
            return {"requirements": [value]} if value.strip() else {}
        if value is None:
            return {}
        return value

    @field_validator(
        "requirements",
        "disqualifiers",
        "joint_venture_conditions",
        "registration_countries",
        "nationality_restrictions",
        mode="before",
    )
    @classmethod
    def _lists(cls, value: Any) -> list[str]:
        return _lenient_str_list(value)

    @field_validator("joint_venture_allowed", "local_registration_required", mode="before")
    @classmethod
    def _bools(cls, value: Any) -> Optional[bool]:
        return _lenient_bool(value)

    @field_validator("minimum_years_experience", "minimum_similar_assignments", mode="before")
    @classmethod
    def _numbers(cls, value: Any) -> Optional[float]:
        number = _lenient_number(value)
        return number if number is not None and number >= 0 else None


EVALUATION_METHODS = ("QCBS", "QBS", "LCS", "FBS", "CQS", "SSS", "LPTA", "OTHER")


class EvaluationMethodExtraction(_ExtractionModel):
    """How the buyer combines technical and financial scores."""

    method: Optional[str] = None
    technical_weight_percent: Optional[float] = None
    financial_weight_percent: Optional[float] = None
    technical_pass_mark: Optional[float] = None
    technical_max_score: Optional[float] = None
    quote: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _accept_none(cls, value: Any) -> Any:
        if value is None or isinstance(value, (str, list)):
            return {"method": value} if isinstance(value, str) and value.strip() else {}
        return value

    @field_validator("method", mode="before")
    @classmethod
    def _method(cls, value: Any) -> Optional[str]:
        if value is None or isinstance(value, (bool, dict, list)):
            return None
        text = " ".join(str(value).split()).strip()
        if not text:
            return None
        upper = text.upper()
        for code in EVALUATION_METHODS:
            if re.search(rf"\b{code}\b", upper):
                return code
        if re.search(r"QUALITY.{0,5}(AND|&).{0,5}COST", upper):
            return "QCBS"
        if re.search(r"LEAST.{0,3}COST", upper):
            return "LCS"
        if re.search(r"FIXED.{0,3}BUDGET", upper):
            return "FBS"
        if re.search(r"CONSULTANT.{0,3}S?.{0,3}QUALIFICATION", upper):
            return "CQS"
        if re.search(r"QUALITY.{0,3}BASED", upper):
            return "QBS"
        if re.search(r"LOWEST.{0,10}(PRICE|EVALUATED|TECHNICALLY)", upper):
            return "LPTA"
        return text[:80]

    @field_validator("quote", mode="before")
    @classmethod
    def _quote(cls, value: Any) -> Optional[str]:
        if value is None or isinstance(value, (bool, dict, list)):
            return None
        text = " ".join(str(value).split()).strip()
        return text[:400] or None

    @field_validator(
        "technical_weight_percent",
        "financial_weight_percent",
        "technical_pass_mark",
        "technical_max_score",
        mode="before",
    )
    @classmethod
    def _numbers(cls, value: Any) -> Optional[float]:
        number = _lenient_number(value)
        return number if number is not None and number > 0 else None

    def pass_mark_percent(self) -> Optional[float]:
        return technical_pass_mark_percent(self.model_dump())


def technical_pass_mark_percent(evaluation_method: Any) -> Optional[float]:
    """The tender's minimum technical score as a percentage, or None.

    Accepts a raw dict from any analysis vintage. A mark stated on a non-100
    scale ("700 of 1000 points") is converted when the maximum is known; a
    mark that cannot be read as a percentage is ignored rather than guessed.
    """
    if not isinstance(evaluation_method, dict):
        return None
    mark = _lenient_number(evaluation_method.get("technical_pass_mark"))
    if mark is None or mark <= 0:
        return None
    maximum = _lenient_number(evaluation_method.get("technical_max_score"))
    if maximum and maximum > 0 and maximum != 100:
        mark = 100.0 * mark / maximum
    if 0 < mark <= 1:
        mark *= 100.0  # 0.75 written as a fraction
    if mark <= 0 or mark > 100:
        return None
    return round(mark, 2)


def _object_or_empty(value: Any, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _list_or_empty(value: Any, name: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value


class AnalysisPayload(_ExtractionModel):
    opportunity: OpportunityExtraction = Field(default_factory=OpportunityExtraction)
    requirements: RequirementsExtraction = Field(default_factory=RequirementsExtraction)
    team_requirements: list[TeamRequirementExtraction] = Field(default_factory=list)
    deliverables: list[DeliverableExtraction] = Field(default_factory=list)
    evaluation_criteria: list[EvaluationCriterionExtraction] = Field(default_factory=list)
    assignment_evaluation_framework: list[AssignmentFrameworkExtraction] = Field(
        default_factory=list
    )
    submission_requirements: SubmissionRequirementsExtraction = Field(
        default_factory=SubmissionRequirementsExtraction
    )
    bid_analysis: BidAnalysisExtraction = Field(default_factory=BidAnalysisExtraction)
    eligibility: EligibilityExtraction = Field(default_factory=EligibilityExtraction)
    evaluation_method: EvaluationMethodExtraction = Field(
        default_factory=EvaluationMethodExtraction
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_missing_objects(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            raise ValueError("analysis payload must be an object")
        data = dict(value)
        # LLM-supplied provenance is untrusted and often invents pages.
        data.pop("extraction_provenance", None)
        data["opportunity"] = _object_or_empty(data.get("opportunity"), "opportunity")
        data["requirements"] = _object_or_empty(data.get("requirements"), "requirements")
        data["bid_analysis"] = _object_or_empty(data.get("bid_analysis"), "bid_analysis")
        data["submission_requirements"] = _object_or_empty(
            data.get("submission_requirements"), "submission_requirements"
        )
        data["team_requirements"] = _list_or_empty(
            data.get("team_requirements"), "team_requirements"
        )
        data["deliverables"] = _list_or_empty(data.get("deliverables"), "deliverables")
        data["evaluation_criteria"] = _list_or_empty(
            data.get("evaluation_criteria"), "evaluation_criteria"
        )
        data["assignment_evaluation_framework"] = _list_or_empty(
            data.get("assignment_evaluation_framework"),
            "assignment_evaluation_framework",
        )
        return data


def validate_analysis_object(payload: dict) -> dict:
    """Validate a parsed JSON object. Raises AnalysisSchemaError on failure."""
    if not isinstance(payload, dict):
        raise AnalysisSchemaError("analysis payload must be an object")
    try:
        model = AnalysisPayload.model_validate(payload)
    except ValidationError as exc:
        raise AnalysisSchemaError(_format_validation_error(exc)) from exc
    except ValueError as exc:
        raise AnalysisSchemaError(str(exc)) from exc
    return model.model_dump(mode="python")


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        loc = ".".join(str(item) for item in error.get("loc") or ())
        msg = error.get("msg") or "invalid"
        parts.append(f"{loc}: {msg}" if loc else msg)
    text = "; ".join(parts) or str(exc)
    return text[:1500]
