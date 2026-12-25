from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from dotenv import load_dotenv

from pipeline import (
    STAGES,
    STATUS_ERROR,
    STATUS_NO_WEBSITE,
    StageResult,
    _is_terminal_for_resume,
    address_complete,
    apply_from_stage,
    build_report,
    explain_plan,
    has_link_token,
    has_video,
    is_stage_forced,
    parse_stages,
    plan_stages,
)

REPO_ROOT = Path(__file__).resolve().parent
DEFAULT_BASE_URL = "http://localhost:8000"
DEFAULT_OUTPUT = "pipeline_report.json"


class StageAdapter(Protocol):
    def run(self, company: Mapping[str, Any]) -> StageResult:
        ...


class PipelineStore(Protocol):
    def init_db(self) -> None:
        ...

    def select_candidates(
        self,
        company_name: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        ...

    def fetch_company(self, company_id: int) -> dict[str, Any] | None:
        ...

    def get_pipeline_states(
        self,
        company_ids: list[int] | None = None,
    ) -> dict[int, dict[str, dict[str, Any]]]:
        ...

    def upsert_pipeline_state(
        self,
        company_id: int,
        stage: str,
        status: str,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        ...

    def open_pipeline_run(self, total: int) -> int:
        ...

    def close_pipeline_run(
        self,
        run_id: int,
        status: str,
        summary: dict[str, Any],
    ) -> None:
        ...


class PostgresPipelineStore:
    def init_db(self) -> None:
        from storage.connection import init_db

        init_db()

    def select_candidates(
        self,
        company_name: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        from storage.pipeline import select_candidates

        return select_candidates(company_name=company_name, limit=limit)

    def fetch_company(self, company_id: int) -> dict[str, Any] | None:
        from storage.pipeline import fetch_company

        return fetch_company(company_id)

    def get_pipeline_states(
        self,
        company_ids: list[int] | None = None,
    ) -> dict[int, dict[str, dict[str, Any]]]:
        from storage.pipeline import get_pipeline_states

        return get_pipeline_states(company_ids=company_ids)

    def upsert_pipeline_state(
        self,
        company_id: int,
        stage: str,
        status: str,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        from storage.pipeline import upsert_pipeline_state

        upsert_pipeline_state(
            company_id=company_id,
            stage=stage,
            status=status,
            error=error,
            detail=detail,
        )

    def open_pipeline_run(self, total: int) -> int:
        from storage.pipeline import open_pipeline_run

        return open_pipeline_run(total)

    def close_pipeline_run(
        self,
        run_id: int,
        status: str,
        summary: dict[str, Any],
    ) -> None:
        from storage.pipeline import close_pipeline_run

        close_pipeline_run(run_id=run_id, status=status, summary=summary)


def resolve_host_db_env() -> None:
    """Map Docker-internal DB_HOST='db' to 127.0.0.1 when running on the host."""
    current_host = os.environ.get("DB_HOST", "")
    if current_host == "db" and not Path("/.dockerenv").exists():
        try:
            socket.getaddrinfo(current_host, None)
        except OSError:
            os.environ["DB_HOST"] = "127.0.0.1"
            host_port = os.environ.get("DB_HOST_PORT")
            if host_port:
                os.environ["DB_PORT"] = str(host_port)


def _format_subprocess_error(exc: subprocess.CalledProcessError) -> str:
    detail = (exc.stderr or exc.stdout or "").strip()
    if detail:
        lines = [line.strip() for line in detail.splitlines() if line.strip()]
        for line in lines:
            if "error while loading shared libraries" in line:
                return f"exit {exc.returncode}: {line}"
        for line in reversed(lines):
            if not line.startswith("- ") and "Call log:" not in line and "gracefully close" not in line:
                return f"exit {exc.returncode}: {line}"
        return f"exit {exc.returncode}: {lines[-1]}"
    return f"exit {exc.returncode}"


def _subprocess_env() -> dict[str, str]:
    return os.environ.copy()


class EnrichAdapter:
    def __init__(self, store: PipelineStore, repo_root: Path = REPO_ROOT) -> None:
        self._store = store
        self._script = repo_root / "enrich_companies.py"

    def run(self, company: Mapping[str, Any]) -> StageResult:
        company_id = int(company["id"])
        company_name = str(company["company_name"])
        try:
            subprocess.run(
                [sys.executable, str(self._script), "--company", company_name],
                check=True,
                cwd=str(self._script.parent),
                env=_subprocess_env(),
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            return StageResult(
                "enrich",
                "failed",
                _format_subprocess_error(exc),
                {"retryable": False},
            )
        except Exception as exc:
            return StageResult("enrich", "failed", str(exc), {"retryable": False})

        row = self._store.fetch_company(company_id)
        if row is None:
            return StageResult("enrich", "failed", "company not found in DB", {"retryable": False})
        if address_complete(row):
            return StageResult("enrich", "done", "address complete")
        status = row.get("status")
        if status == STATUS_ERROR:
            return StageResult(
                "enrich",
                "failed",
                "transport/API error",
                {"retryable": True, "status": status},
            )
        return StageResult(
            "enrich",
            "failed",
            f"status={status}",
            {"retryable": False, "status": status},
        )


class RecordAdapter:
    def __init__(self, store: PipelineStore, repo_root: Path = REPO_ROOT) -> None:
        self._store = store
        self._script = repo_root / "capture_address_video.py"

    def run(self, company: Mapping[str, Any]) -> StageResult:
        company_id = int(company["id"])
        company_name = str(company["company_name"])
        cmd = [sys.executable, str(self._script), "--company", company_name]
        try:
            subprocess.run(
                cmd,
                check=True,
                cwd=str(self._script.parent),
                env=_subprocess_env(),
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            return StageResult(
                "record",
                "failed",
                _format_subprocess_error(exc),
                {"retryable": False},
            )
        except Exception as exc:
            return StageResult("record", "failed", str(exc), {"retryable": False})

        row = self._store.fetch_company(company_id)
        if row is None:
            return StageResult("record", "failed", "company not found in DB", {"retryable": False})
        if has_video(row):
            return StageResult(
                "record",
                "done",
                "video uploaded",
                {"video_url": str(row["video_url"])},
            )
        return StageResult(
            "record",
            "failed",
            "videos row missing or video_url empty",
            {"retryable": False},
        )


class LinkAdapter:
    def __init__(
        self,
        store: PipelineStore,
        base_url: str,
        repo_root: Path = REPO_ROOT,
        force: bool = False,
        force_stage: str | None = None,
    ) -> None:
        self._store = store
        self._base_url = base_url.rstrip("/")
        self._script = repo_root / "make_video_links.py"
        self._force = force
        self._force_stage = force_stage

    def run(self, company: Mapping[str, Any]) -> StageResult:
        company_id = int(company["id"])
        company_name = str(company["company_name"])
        cmd = [
            sys.executable,
            str(self._script),
            "--company",
            company_name,
            "--base-url",
            self._base_url,
        ]
        if is_stage_forced("link", force=self._force, force_stage=self._force_stage):
            cmd.append("--force")

        try:
            subprocess.run(
                cmd,
                check=True,
                cwd=str(self._script.parent),
                env=_subprocess_env(),
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:
            return StageResult(
                "link",
                "failed",
                _format_subprocess_error(exc),
                {"retryable": False},
            )
        except Exception as exc:
            return StageResult("link", "failed", str(exc), {"retryable": False})

        row = self._store.fetch_company(company_id)
        if row is None:
            return StageResult("link", "failed", "company not found in DB", {"retryable": False})
        if has_link_token(row):
            watch_url = f"{self._base_url}/watch?id={row['link_token']}"
            return StageResult("link", "done", "link minted", {"watch_url": watch_url})
        return StageResult("link", "failed", "link_token not set in DB", {"retryable": False})


def build_default_adapters(
    store: PipelineStore,
    base_url: str,
    force: bool = False,
    force_stage: str | None = None,
) -> dict[str, StageAdapter]:
    return {
        "enrich": EnrichAdapter(store),
        "record": RecordAdapter(store),
        "link": LinkAdapter(store, base_url=base_url, force=force, force_stage=force_stage),
    }


def run_stage_with_retries(
    adapter: StageAdapter,
    company: Mapping[str, Any],
    retries: int = 1,
    sleep_fn: Callable[[float], None] = time.sleep,
    stage: str = "",
) -> StageResult:
    max_attempts = 1 + max(0, retries)
    last_result: StageResult | None = None
    for attempt in range(max_attempts):
        try:
            result = adapter.run(company)
        except Exception as exc:
            result = StageResult(stage, "failed", str(exc), {"retryable": False})
        last_result = result

        if result.status != "failed":
            return result
        if not result.detail.get("retryable"):
            return result
        if attempt < retries:
            delay = 2.0 * (2**attempt)
            sleep_fn(delay)

    assert last_result is not None
    return last_result


def _write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _print_summary(report: dict[str, Any]) -> None:
    print(
        f"Pipeline run={report['run_id']} status={report['status']} total={report['total']}"
    )
    for stage in STAGES:
        counts = report["summary"][stage]
        print(
            f"  {stage:6s}: done={counts['done']} skipped={counts['skipped']} "
            f"failed={counts['failed']} blocked={counts['blocked']}"
        )


def _log_stage(company_name: str, stage: str, status: str, note: str = "") -> None:
    suffix = f" ({note})" if note else ""
    print(f"[{company_name}] {stage} -> {status}{suffix}", flush=True)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_optional_int(name: str) -> int | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return None
    return int(raw)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)

    env_path = Path(pre_args.env_file)
    load_dotenv(env_path if env_path.is_file() else None, override=False)

    parser = argparse.ArgumentParser(
        description="Orchestrate enrich -> record -> link across PostgreSQL companies.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file loaded before defaults.")
    parser.add_argument("--company", default=os.environ.get("PIPELINE_COMPANY"), help="Limit to a single company_name.")
    parser.add_argument("--limit", type=int, default=_env_optional_int("PIPELINE_LIMIT"), help="Cap the batch size.")
    parser.add_argument(
        "--stages",
        default=os.environ.get("PIPELINE_STAGES", ",".join(STAGES)),
        help="Comma-separated subset of stages to consider.",
    )
    parser.add_argument(
        "--from-stage",
        default=os.environ.get("PIPELINE_FROM_STAGE"),
        help="Drop stages before this stage (enrich, record, link).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=_env_bool("PIPELINE_FORCE", False),
        help="Re-run all selected stages even if already done/skipped.",
    )
    parser.add_argument(
        "--force-stage",
        choices=STAGES,
        default=os.environ.get("PIPELINE_FORCE_STAGE") or None,
        help="Re-run only the named stage.",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=_env_int("PIPELINE_RETRIES", 1),
        help="Retry attempts for transient (status=4) failures.",
    )
    parser.add_argument(
        "--stop-on-first",
        action="store_true",
        default=_env_bool("PIPELINE_STOP_ON_FIRST", False),
        help="Abort the batch on the first stage failure.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=_env_int("PIPELINE_WORKERS", 1),
        help="Parallel worker threads for the enrich stage only (record/link stay serial).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read DB and print the per-company stage plan without side effects.",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("PIPELINE_OUTPUT", DEFAULT_OUTPUT),
        help="Output path for the machine-readable JSON report.",
    )
    return parser.parse_args(argv)


def _record_state(
    store: PipelineStore,
    states_by_company: dict[int, dict[str, dict[str, Any]]],
    lock: threading.Lock,
    company_id: int,
    stage: str,
    status: str,
    error: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    store.upsert_pipeline_state(
        company_id=company_id,
        stage=stage,
        status=status,
        error=error,
        detail=detail,
    )
    with lock:
        states_by_company.setdefault(company_id, {})[stage] = {
            "company_id": company_id,
            "stage": stage,
            "status": status,
            "error": error,
            "detail": detail,
        }


def _record_pre_skipped(
    store: PipelineStore,
    states_by_company: dict[int, dict[str, dict[str, Any]]],
    lock: threading.Lock,
    company: Mapping[str, Any],
    selected_stages: Sequence[str],
    planned: Sequence[str],
) -> None:
    cid = int(company["id"])
    company_name = str(company["company_name"])
    planned_set = set(planned)
    no_website = company.get("status") == STATUS_NO_WEBSITE
    existing_states = states_by_company.get(cid, {})

    for stage in selected_stages:
        if stage in planned_set:
            continue
        existing = existing_states.get(stage)
        if _is_terminal_for_resume(existing):
            continue
        if no_website and stage in ("enrich", "record"):
            reason = "no_website"
        elif stage == "link" and not has_video(company) and "record" not in planned_set:
            reason = "no_video"
        else:
            reason = "already_satisfied"
        _record_state(
            store,
            states_by_company,
            lock,
            cid,
            stage,
            "skipped",
            detail={"reason": reason},
        )
        _log_stage(company_name, stage, "skipped", reason)


def _execute_stage(
    store: PipelineStore,
    adapter: StageAdapter,
    states_by_company: dict[int, dict[str, dict[str, Any]]],
    lock: threading.Lock,
    company: Mapping[str, Any],
    stage: str,
    retries: int,
    sleep_fn: Callable[[float], None],
) -> StageResult:
    cid = int(company["id"])
    company_name = str(company["company_name"])
    _record_state(store, states_by_company, lock, cid, stage, "running")
    _log_stage(company_name, stage, "running")

    result = run_stage_with_retries(
        adapter,
        company,
        retries=retries,
        sleep_fn=sleep_fn,
        stage=stage,
    )
    error = result.message if result.status == "failed" else None
    detail = dict(result.detail) if result.detail else None
    _record_state(
        store,
        states_by_company,
        lock,
        cid,
        stage,
        result.status,
        error=error,
        detail=detail,
    )
    _log_stage(company_name, stage, result.status, result.message)
    return result


def _mark_remaining_blocked(
    store: PipelineStore,
    states_by_company: dict[int, dict[str, dict[str, Any]]],
    lock: threading.Lock,
    company: Mapping[str, Any],
    remaining_stages: Sequence[str],
) -> None:
    cid = int(company["id"])
    company_name = str(company["company_name"])
    for blocked_stage in remaining_stages:
        _record_state(
            store,
            states_by_company,
            lock,
            cid,
            blocked_stage,
            "skipped",
            detail={"reason": "blocked"},
        )
        _log_stage(company_name, blocked_stage, "skipped", "blocked")


def _refresh_company(
    store: PipelineStore,
    companies_by_id: dict[int, dict[str, Any]],
    lock: threading.Lock,
    company_id: int,
) -> dict[str, Any]:
    refreshed = store.fetch_company(company_id)
    with lock:
        if refreshed is not None:
            companies_by_id[company_id] = refreshed
        return companies_by_id[company_id]


def execute_pipeline(
    *,
    store: PipelineStore,
    adapters: Mapping[str, StageAdapter],
    company_name: str | None = None,
    limit: int | None = None,
    selected_stages: Sequence[str] = STAGES,
    force: bool = False,
    force_stage: str | None = None,
    retries: int = 1,
    stop_on_first: bool = False,
    workers: int = 1,
    dry_run: bool = False,
    output_path: str | Path = DEFAULT_OUTPUT,
    base_url: str = DEFAULT_BASE_URL,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], int]:
    """Run (or dry-run) the pipeline and return (report_dict, exit_code)."""
    if dry_run:
        candidates = store.select_candidates(company_name=company_name, limit=limit)
        try:
            states_by_company = store.get_pipeline_states([int(c["id"]) for c in candidates])
        except Exception:
            states_by_company = {}

        dry_states: dict[int, dict[str, dict[str, Any]]] = {}
        for company in candidates:
            cid = int(company["id"])
            existing = states_by_company.get(cid, {})
            plan = explain_plan(
                company,
                state_rows=existing,
                selected_stages=selected_stages,
                force=force,
                force_stage=force_stage,
            )
            per_stage: dict[str, dict[str, Any]] = {}
            for item in plan:
                if item.action == "run":
                    _log_stage(str(company["company_name"]), item.stage, "planned", item.reason)
                else:
                    _log_stage(str(company["company_name"]), item.stage, "skip", item.reason)
                    per_stage[item.stage] = {
                        "company_id": cid,
                        "stage": item.stage,
                        "status": "skipped",
                        "error": None,
                        "detail": {"reason": item.reason},
                    }
            for st_name, st_row in existing.items():
                if st_name not in per_stage and st_row.get("status") in ("done", "skipped", "failed"):
                    per_stage[st_name] = dict(st_row)
            dry_states[cid] = per_stage

        report = build_report(
            run_id=None,
            status="dry_run",
            companies=candidates,
            states_by_company=dry_states,
            base_url=base_url,
        )
        _write_report(Path(output_path), report)
        _print_summary(report)
        return report, 0

    store.init_db()
    candidates = store.select_candidates(company_name=company_name, limit=limit)
    company_ids = [int(c["id"]) for c in candidates]
    states_by_company = store.get_pipeline_states(company_ids)
    companies_by_id = {int(c["id"]): dict(c) for c in candidates}
    lock = threading.Lock()

    plans: dict[int, list[str]] = {}
    for company in candidates:
        cid = int(company["id"])
        planned = plan_stages(
            company,
            state_rows=states_by_company.get(cid, {}),
            selected_stages=selected_stages,
            force=force,
            force_stage=force_stage,
        )
        plans[cid] = planned

    run_id = store.open_pipeline_run(len(candidates))
    run_status = "completed"
    exit_code = 0

    def run_company_stages(company_id: int, stages_to_run: Sequence[str]) -> bool:
        """Run stages sequentially for one company. Returns False if stop_on_first triggered."""
        for idx, stage in enumerate(stages_to_run):
            current = companies_by_id[company_id]
            result = _execute_stage(
                store,
                adapters[stage],
                states_by_company,
                lock,
                current,
                stage,
                retries=retries,
                sleep_fn=sleep_fn,
            )
            if result.status == "failed":
                _mark_remaining_blocked(
                    store,
                    states_by_company,
                    lock,
                    current,
                    stages_to_run[idx + 1 :],
                )
                return not stop_on_first
            _refresh_company(store, companies_by_id, lock, company_id)
        return True

    try:
        for company in candidates:
            cid = int(company["id"])
            _record_pre_skipped(
                store,
                states_by_company,
                lock,
                company,
                selected_stages=selected_stages,
                planned=plans[cid],
            )

        max_enrich_workers = max(1, int(workers))
        if max_enrich_workers <= 1:
            for company in candidates:
                cid = int(company["id"])
                stages_to_run = plans[cid]
                if not stages_to_run:
                    continue
                keep_going = run_company_stages(cid, stages_to_run)
                if not keep_going:
                    run_status = "aborted"
                    exit_code = 1
                    break
        else:
            # Stage-aware parallelism: only enrich runs concurrently;
            # as soon as a company finishes enrich, its serial record->link run immediately.
            enrich_futures: dict[Any, tuple[int, list[str]]] = {}
            no_enrich_queue: list[tuple[int, list[str]]] = []

            for company in candidates:
                cid = int(company["id"])
                stages_to_run = plans[cid]
                if not stages_to_run:
                    continue
                if stages_to_run[0] == "enrich":
                    no_enrich_queue.append((cid, stages_to_run))
                else:
                    if not run_company_stages(cid, stages_to_run):
                        run_status = "aborted"
                        exit_code = 1
                        break

            if run_status == "completed" and no_enrich_queue:
                with ThreadPoolExecutor(max_workers=max_enrich_workers) as pool:
                    for cid, stages_to_run in no_enrich_queue:
                        current = companies_by_id[cid]
                        fut = pool.submit(
                            _execute_stage,
                            store,
                            adapters["enrich"],
                            states_by_company,
                            lock,
                            current,
                            "enrich",
                            retries,
                            sleep_fn,
                        )
                        enrich_futures[fut] = (cid, stages_to_run[1:])

                    for fut in as_completed(enrich_futures):
                        cid, remaining = enrich_futures[fut]
                        enrich_result = fut.result()
                        if enrich_result.status == "failed":
                            _mark_remaining_blocked(
                                store,
                                states_by_company,
                                lock,
                                companies_by_id[cid],
                                remaining,
                            )
                            if stop_on_first:
                                run_status = "aborted"
                                exit_code = 1
                                for pending_fut in enrich_futures:
                                    pending_fut.cancel()
                                break
                            continue

                        _refresh_company(store, companies_by_id, lock, cid)
                        if remaining:
                            if not run_company_stages(cid, remaining):
                                run_status = "aborted"
                                exit_code = 1
                                for pending_fut in enrich_futures:
                                    pending_fut.cancel()
                                break
    except KeyboardInterrupt:
        run_status = "aborted"
        exit_code = 130

    ordered_companies = [companies_by_id[int(c["id"])] for c in candidates]
    report = build_report(
        run_id=run_id,
        status=run_status,
        companies=ordered_companies,
        states_by_company=states_by_company,
        base_url=base_url,
    )
    store.close_pipeline_run(run_id, run_status, report["summary"])
    _write_report(Path(output_path), report)
    _print_summary(report)
    return report, exit_code


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    resolve_host_db_env()

    try:
        stages = apply_from_stage(parse_stages(args.stages), args.from_stage)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not stages:
        print("No stages left to run after applying --stages/--from-stage.", file=sys.stderr)
        return 2

    if args.workers < 1:
        print("--workers must be >= 1", file=sys.stderr)
        return 2

    if args.retries < 0:
        print("--retries must be >= 0", file=sys.stderr)
        return 2

    base_url = (os.environ.get("VIDEO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    store = PostgresPipelineStore()
    adapters = build_default_adapters(
        store,
        base_url=base_url,
        force=args.force,
        force_stage=args.force_stage,
    )
    _, code = execute_pipeline(
        store=store,
        adapters=adapters,
        company_name=args.company,
        limit=args.limit,
        selected_stages=stages,
        force=args.force,
        force_stage=args.force_stage,
        retries=args.retries,
        stop_on_first=args.stop_on_first,
        workers=args.workers,
        dry_run=args.dry_run,
        output_path=args.output,
        base_url=base_url,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
