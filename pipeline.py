from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

STAGES: tuple[str, ...] = ("enrich", "record", "link")
TERMINAL_STATES: frozenset[str] = frozenset({"done", "skipped"})
STATUS_OK = 0
STATUS_ERROR = 4
STATUS_NO_WEBSITE = 5
ADDRESS_FIELDS: tuple[str, ...] = ("postcode", "city", "street", "house_no")


@dataclass
class StageResult:
    stage: str
    status: str  # 'done' | 'skipped' | 'failed'
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class PlannedStage:
    stage: str
    action: str  # 'run' | 'skip'
    reason: str = ""


def _non_empty(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def address_complete(row: Mapping[str, Any]) -> bool:
    return all(_non_empty(row.get(col)) for col in ADDRESS_FIELDS)


def has_video(row: Mapping[str, Any]) -> bool:
    return _non_empty(row.get("video_url"))


def has_link_token(row: Mapping[str, Any]) -> bool:
    return _non_empty(row.get("link_token"))


def is_due(stage: str, row: Mapping[str, Any]) -> bool:
    """Pure gate predicate derived solely from the live company+video DB row."""
    if stage == "enrich":
        return row.get("status") != STATUS_OK or not address_complete(row)
    if stage == "record":
        return not has_video(row)
    if stage == "link":
        return has_video(row) and not has_link_token(row)
    raise ValueError(f"Unknown stage: {stage!r}")


def parse_stages(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return STAGES
    requested = {item.strip().lower() for item in raw.split(",") if item.strip()}
    unknown = requested - set(STAGES)
    if unknown:
        raise ValueError(f"Unknown stage(s): {', '.join(sorted(unknown))}")
    ordered = tuple(stage for stage in STAGES if stage in requested)
    if not ordered:
        raise ValueError("At least one valid stage must be selected")
    return ordered


def apply_from_stage(stages: Sequence[str], from_stage: str | None) -> tuple[str, ...]:
    ordered = tuple(stage for stage in STAGES if stage in stages)
    if not from_stage:
        return ordered
    target = from_stage.strip().lower()
    if target not in STAGES:
        raise ValueError(f"Unknown --from-stage: {from_stage!r}")
    start_idx = STAGES.index(target)
    return tuple(stage for stage in ordered if STAGES.index(stage) >= start_idx)


def _is_terminal_for_resume(state_row: Mapping[str, Any] | None) -> bool:
    if not state_row:
        return False
    status = state_row.get("status")
    if status == "done":
        return True
    if status == "skipped":
        detail = state_row.get("detail") or {}
        if isinstance(detail, Mapping) and detail.get("reason") == "blocked":
            return False
        return True
    return False


def is_stage_forced(stage: str, force: bool = False, force_stage: str | None = None) -> bool:
    return bool(force or (force_stage and force_stage.strip().lower() == stage))


def plan_stages(
    company: Mapping[str, Any],
    state_rows: Mapping[str, Mapping[str, Any]] | None = None,
    selected_stages: Sequence[str] = STAGES,
    force: bool = False,
    force_stage: str | None = None,
) -> list[str]:
    """Pure planner: returns the ordered list of stages that must execute for this company."""
    states = state_rows or {}
    ordered = tuple(stage for stage in STAGES if stage in selected_stages)
    planned: list[str] = []

    no_website = company.get("status") == STATUS_NO_WEBSITE

    for stage in ordered:
        forced = is_stage_forced(stage, force=force, force_stage=force_stage)
        existing = states.get(stage)

        if not forced and _is_terminal_for_resume(existing):
            continue

        if stage == "enrich":
            if no_website:
                continue
            if forced or is_due("enrich", company):
                planned.append(stage)
        elif stage == "record":
            if no_website:
                continue
            if forced or is_due("record", company):
                planned.append(stage)
        elif stage == "link":
            will_have_video = has_video(company) or ("record" in planned)
            if forced and will_have_video:
                planned.append(stage)
            elif is_due("link", company):
                planned.append(stage)
            elif not has_video(company) and "record" in planned and not has_link_token(company):
                planned.append(stage)

    return planned


def explain_plan(
    company: Mapping[str, Any],
    state_rows: Mapping[str, Mapping[str, Any]] | None = None,
    selected_stages: Sequence[str] = STAGES,
    force: bool = False,
    force_stage: str | None = None,
) -> list[PlannedStage]:
    """Pure planner variant returning run/skip decisions with reasons for --dry-run."""
    states = state_rows or {}
    ordered = tuple(stage for stage in STAGES if stage in selected_stages)
    run_set = set(
        plan_stages(
            company,
            state_rows=states,
            selected_stages=ordered,
            force=force,
            force_stage=force_stage,
        )
    )
    no_website = company.get("status") == STATUS_NO_WEBSITE
    result: list[PlannedStage] = []

    for stage in ordered:
        if stage in run_set:
            forced = is_stage_forced(stage, force=force, force_stage=force_stage)
            result.append(PlannedStage(stage, "run", "forced" if forced else "due"))
            continue

        existing = states.get(stage)
        if _is_terminal_for_resume(existing):
            result.append(PlannedStage(stage, "skip", f"state={existing['status']}"))
        elif no_website and stage in ("enrich", "record"):
            result.append(PlannedStage(stage, "skip", "no_website"))
        elif stage == "link" and not has_video(company) and "record" not in run_set:
            result.append(PlannedStage(stage, "skip", "no_video"))
        else:
            result.append(PlannedStage(stage, "skip", "already_satisfied"))

    return result


def stage_bucket(state_row: Mapping[str, Any] | None) -> str | None:
    if not state_row:
        return None
    status = state_row.get("status")
    if status == "skipped":
        detail = state_row.get("detail") or {}
        if isinstance(detail, Mapping) and detail.get("reason") == "blocked":
            return "blocked"
        return "skipped"
    if status in ("done", "failed"):
        return str(status)
    return None


def build_summary(
    company_stage_states: Sequence[Mapping[str, Mapping[str, Any]]],
    stages: Sequence[str] = STAGES,
) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {
        stage: {"done": 0, "skipped": 0, "failed": 0, "blocked": 0}
        for stage in stages
    }
    for per_stage in company_stage_states:
        for stage in stages:
            bucket = stage_bucket(per_stage.get(stage))
            if bucket is not None:
                summary[stage][bucket] += 1
    return summary


def build_report(
    run_id: int | None,
    status: str,
    companies: Sequence[Mapping[str, Any]],
    states_by_company: Mapping[int, Mapping[str, Mapping[str, Any]]],
    base_url: str | None = None,
) -> dict[str, Any]:
    resolved_base = (base_url or "").rstrip("/")
    company_entries: list[dict[str, Any]] = []
    per_company_states: list[Mapping[str, Mapping[str, Any]]] = []

    for company in companies:
        cid = int(company["id"])
        per_stage = states_by_company.get(cid, {})
        per_company_states.append(per_stage)

        stage_map: dict[str, str] = {}
        error_msg: str | None = None
        for stage in STAGES:
            row = per_stage.get(stage)
            bucket = stage_bucket(row)
            stage_map[stage] = bucket if bucket is not None else "pending"
            if bucket == "failed" and error_msg is None and row and row.get("error"):
                error_msg = str(row["error"])

        entry: dict[str, Any] = {
            "company_name": str(company["company_name"]),
            "stages": stage_map,
        }
        if _non_empty(company.get("video_url")):
            entry["video_url"] = str(company["video_url"])
        if _non_empty(company.get("link_token")) and resolved_base:
            entry["watch_url"] = f"{resolved_base}/watch?id={company['link_token']}"
        if error_msg:
            entry["error"] = error_msg
        company_entries.append(entry)

    return {
        "run_id": run_id,
        "status": status,
        "total": len(companies),
        "summary": build_summary(per_company_states, STAGES),
        "companies": company_entries,
    }
