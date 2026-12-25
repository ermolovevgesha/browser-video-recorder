from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

import pipeline
import run_pipeline


class FakePipelineStore:
    def __init__(self, companies: list[dict[str, Any]] | None = None) -> None:
        self._lock = threading.Lock()
        self.companies: dict[int, dict[str, Any]] = {}
        self.states: dict[int, dict[str, dict[str, Any]]] = {}
        self.runs: dict[int, dict[str, Any]] = {}
        self.next_run_id = 1
        self.write_count = 0
        self.init_called = False
        for row in companies or []:
            self.companies[int(row["id"])] = dict(row)

    def init_db(self) -> None:
        self.init_called = True

    def select_candidates(
        self,
        company_name: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(self.companies[cid]) for cid in sorted(self.companies)]
        if company_name:
            rows = [r for r in rows if r["company_name"] == company_name]
        if limit is not None:
            rows = rows[:limit]
        return rows

    def fetch_company(self, company_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.companies.get(int(company_id))
            return dict(row) if row is not None else None

    def get_pipeline_states(
        self,
        company_ids: list[int] | None = None,
    ) -> dict[int, dict[str, dict[str, Any]]]:
        with self._lock:
            target_ids = set(company_ids) if company_ids is not None else set(self.states)
            return {
                cid: {st: dict(row) for st, row in self.states.get(cid, {}).items()}
                for cid in target_ids
                if cid in self.states
            }

    def upsert_pipeline_state(
        self,
        company_id: int,
        stage: str,
        status: str,
        error: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self.write_count += 1
            self.states.setdefault(int(company_id), {})[stage] = {
                "company_id": int(company_id),
                "stage": stage,
                "status": status,
                "error": error,
                "detail": dict(detail) if detail is not None else None,
            }

    def open_pipeline_run(self, total: int) -> int:
        with self._lock:
            self.write_count += 1
            run_id = self.next_run_id
            self.next_run_id += 1
            self.runs[run_id] = {"id": run_id, "status": "running", "total": total, "summary": None}
            return run_id

    def close_pipeline_run(
        self,
        run_id: int,
        status: str,
        summary: dict[str, Any],
    ) -> None:
        with self._lock:
            self.write_count += 1
            self.runs[run_id]["status"] = status
            self.runs[run_id]["summary"] = summary


class FakeAdapter:
    def __init__(
        self,
        stage: str,
        handler: Callable[[Mapping[str, Any], int], pipeline.StageResult],
    ) -> None:
        self.stage = stage
        self._handler = handler
        self._lock = threading.Lock()
        self.calls: list[str] = []
        self.call_counts: dict[str, int] = {}

    def run(self, company: Mapping[str, Any]) -> pipeline.StageResult:
        name = str(company["company_name"])
        with self._lock:
            self.calls.append(name)
            attempt = self.call_counts.get(name, 0) + 1
            self.call_counts[name] = attempt
        return self._handler(company, attempt)


def _complete_company(
    company_id: int,
    name: str,
    *,
    video_url: str | None = None,
    link_token: str | None = None,
    status: int | None = 0,
) -> dict[str, Any]:
    return {
        "id": company_id,
        "company_name": name,
        "status": status,
        "postcode": "10115",
        "city": "Berlin",
        "street": "Main St",
        "house_no": "1",
        "video_url": video_url,
        "link_token": link_token,
    }


def _incomplete_company(
    company_id: int,
    name: str,
    *,
    status: int | None = None,
    video_url: str | None = None,
    link_token: str | None = None,
) -> dict[str, Any]:
    return {
        "id": company_id,
        "company_name": name,
        "status": status,
        "postcode": "",
        "city": "Berlin",
        "street": None,
        "house_no": "1",
        "video_url": video_url,
        "link_token": link_token,
    }


def test_is_due_gates():
    incomplete = _incomplete_company(1, "Raw GmbH", status=None)
    assert pipeline.is_due("enrich", incomplete) is True
    assert pipeline.is_due("record", incomplete) is True
    assert pipeline.is_due("link", incomplete) is False

    complete_no_video = _complete_company(2, "Ready GmbH")
    assert pipeline.is_due("enrich", complete_no_video) is False
    assert pipeline.is_due("record", complete_no_video) is True
    assert pipeline.is_due("link", complete_no_video) is False

    with_video = _complete_company(3, "Recorded GmbH", video_url="http://localhost:8000/media/rec.webm")
    assert pipeline.is_due("enrich", with_video) is False
    assert pipeline.is_due("record", with_video) is False
    assert pipeline.is_due("link", with_video) is True

    fully_done = _complete_company(
        4,
        "Done GmbH",
        video_url="http://localhost:8000/media/done.webm",
        link_token="abc123",
    )
    assert pipeline.is_due("enrich", fully_done) is False
    assert pipeline.is_due("record", fully_done) is False
    assert pipeline.is_due("link", fully_done) is False

    # status != 0 makes enrich due even if address columns look filled
    bad_status = _complete_company(5, "Retry GmbH", status=4)
    assert pipeline.is_due("enrich", bad_status) is True

    with pytest.raises(ValueError):
        pipeline.is_due("unknown", fully_done)


def test_plan_stages_ordering_and_filters():
    raw = _incomplete_company(1, "Raw GmbH")
    assert pipeline.plan_stages(raw) == ["enrich", "record", "link"]
    assert pipeline.plan_stages(raw, selected_stages=pipeline.apply_from_stage(pipeline.STAGES, "record")) == [
        "record",
        "link",
    ]
    assert pipeline.plan_stages(raw, selected_stages=("link",)) == []

    ready = _complete_company(2, "Ready GmbH")
    assert pipeline.plan_stages(ready) == ["record", "link"]

    recorded = _complete_company(3, "Recorded GmbH", video_url="http://localhost:8000/media/a.webm")
    assert pipeline.plan_stages(recorded) == ["link"]

    done = _complete_company(4, "Done GmbH", video_url="http://localhost:8000/media/a.webm", link_token="tok")
    assert pipeline.plan_stages(done) == []
    assert pipeline.plan_stages(done, force=True) == ["enrich", "record", "link"]
    assert pipeline.plan_stages(done, force_stage="record") == ["record"]

    no_site = _incomplete_company(5, "NoSite GmbH", status=5)
    assert pipeline.plan_stages(no_site) == []

    # Resume skips terminal done/skipped states, but retries failed and unblocks blocked stages
    resumed_states = {
        "enrich": {"status": "done", "detail": None},
        "record": {"status": "skipped", "detail": {"reason": "already_satisfied"}},
    }
    assert pipeline.plan_stages(recorded, state_rows=resumed_states) == ["link"]

    failed_states = {
        "enrich": {"status": "failed", "detail": {"retryable": True}},
        "record": {"status": "skipped", "detail": {"reason": "blocked"}},
        "link": {"status": "skipped", "detail": {"reason": "blocked"}},
    }
    assert pipeline.plan_stages(raw, state_rows=failed_states) == ["enrich", "record", "link"]


def test_dry_run_has_no_side_effects(tmp_path: Path):
    store = FakePipelineStore(
        [
            _incomplete_company(1, "Raw GmbH"),
            _complete_company(2, "Ready GmbH"),
            _complete_company(3, "Done GmbH", video_url="http://localhost:8000/media/d.webm", link_token="tok"),
        ]
    )
    called = False

    def boom(_c, _attempt):
        nonlocal called
        called = True
        return pipeline.StageResult("enrich", "done")

    adapters = {s: FakeAdapter(s, boom) for s in pipeline.STAGES}
    report_path = tmp_path / "dry_report.json"

    report, code = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        dry_run=True,
        output_path=report_path,
        base_url="http://localhost:8000",
    )

    assert code == 0
    assert called is False
    assert store.init_called is False
    assert store.write_count == 0
    assert report["status"] == "dry_run"
    assert report_path.is_file()
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["total"] == 3


def test_full_run_failure_isolation_and_idempotency(tmp_path: Path):
    store = FakePipelineStore(
        [
            _incomplete_company(1, "Alpha GmbH"),
            _incomplete_company(2, "Broken GmbH"),
            _complete_company(3, "Beta AG"),
            _complete_company(4, "Already Done", video_url="http://localhost:8000/media/done.webm", link_token="tok4"),
            _incomplete_company(5, "NoWeb GmbH", status=5),
        ]
    )
    order: list[tuple[str, str]] = []

    def enrich_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        order.append((company["company_name"], "enrich"))
        if company["company_name"] == "Broken GmbH":
            store.companies[2]["status"] = 2
            return pipeline.StageResult("enrich", "failed", "DeepSeek API 500", {"retryable": False})
        row = store.companies[int(company["id"])]
        row.update({"status": 0, "postcode": "10115", "city": "Berlin", "street": "Str", "house_no": "10"})
        return pipeline.StageResult("enrich", "done", "address complete")

    def record_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        order.append((company["company_name"], "record"))
        cid = int(company["id"])
        store.companies[cid]["video_url"] = f"http://localhost:8000/media/{cid}.webm"
        return pipeline.StageResult("record", "done", "video uploaded")

    def link_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        order.append((company["company_name"], "link"))
        cid = int(company["id"])
        store.companies[cid]["link_token"] = f"tok{cid}"
        return pipeline.StageResult("link", "done", "link minted")

    adapters = {
        "enrich": FakeAdapter("enrich", enrich_fn),
        "record": FakeAdapter("record", record_fn),
        "link": FakeAdapter("link", link_fn),
    }
    report_path = tmp_path / "pipeline_report.json"

    report, code = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        retries=1,
        output_path=report_path,
        base_url="http://localhost:8000",
    )

    assert code == 0
    assert report["status"] == "completed"
    assert order == [
        ("Alpha GmbH", "enrich"),
        ("Alpha GmbH", "record"),
        ("Alpha GmbH", "link"),
        ("Broken GmbH", "enrich"),
        ("Beta AG", "record"),
        ("Beta AG", "link"),
    ]
    assert report["summary"] == {
        "enrich": {"done": 1, "skipped": 3, "failed": 1, "blocked": 0},
        "record": {"done": 2, "skipped": 2, "failed": 0, "blocked": 1},
        "link": {"done": 2, "skipped": 2, "failed": 0, "blocked": 1},
    }
    assert store.runs[report["run_id"]]["summary"] == report["summary"]

    by_name = {c["company_name"]: c for c in report["companies"]}
    assert by_name["Alpha GmbH"]["watch_url"] == "http://localhost:8000/watch?id=tok1"
    assert by_name["Broken GmbH"]["stages"] == {"enrich": "failed", "record": "blocked", "link": "blocked"}
    assert by_name["Broken GmbH"]["error"] == "DeepSeek API 500"
    assert by_name["Beta AG"]["stages"] == {"enrich": "skipped", "record": "done", "link": "done"}
    assert by_name["Already Done"]["stages"] == {"enrich": "skipped", "record": "skipped", "link": "skipped"}
    assert by_name["NoWeb GmbH"]["stages"] == {"enrich": "skipped", "record": "skipped", "link": "skipped"}

    # Re-running skips all done/skipped companies and only retries Broken GmbH (failed)
    adapters["enrich"].calls.clear()
    adapters["record"].calls.clear()
    adapters["link"].calls.clear()
    # Suppose Broken GmbH still fails on re-run
    report2, _ = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        retries=1,
        output_path=report_path,
        base_url="http://localhost:8000",
    )
    assert adapters["enrich"].calls == ["Broken GmbH"]
    assert adapters["record"].calls == []
    assert adapters["link"].calls == []
    assert report2["summary"]["enrich"]["done"] == 1


def test_retries_only_transient_errors():
    slept: list[float] = []

    def transient_then_ok(_c: Mapping[str, Any], attempt: int) -> pipeline.StageResult:
        if attempt == 1:
            return pipeline.StageResult("enrich", "failed", "transport/API error", {"retryable": True, "status": 4})
        return pipeline.StageResult("enrich", "done", "address complete")

    transient_adapter = FakeAdapter("enrich", transient_then_ok)
    res = run_pipeline.run_stage_with_retries(
        transient_adapter,
        {"id": 1, "company_name": "Transient GmbH"},
        retries=2,
        sleep_fn=slept.append,
    )
    assert res.status == "done"
    assert transient_adapter.call_counts["Transient GmbH"] == 2
    assert slept == [2.0]

    slept.clear()
    perm_adapter = FakeAdapter(
        "enrich",
        lambda _c, _a: pipeline.StageResult("enrich", "failed", "status=1", {"retryable": False, "status": 1}),
    )
    perm_res = run_pipeline.run_stage_with_retries(
        perm_adapter,
        {"id": 2, "company_name": "Perm GmbH"},
        retries=3,
        sleep_fn=slept.append,
    )
    assert perm_res.status == "failed"
    assert perm_adapter.call_counts["Perm GmbH"] == 1
    assert slept == []


def test_resume_after_interruption(tmp_path: Path):
    store = FakePipelineStore(
        [
            _incomplete_company(1, "One GmbH"),
            _incomplete_company(2, "Two GmbH"),
        ]
    )
    # Simulate crash after One GmbH completed enrich+record+link
    store.companies[1].update(
        {
            "status": 0,
            "postcode": "10115",
            "city": "Berlin",
            "street": "Main",
            "house_no": "1",
            "video_url": "http://localhost:8000/media/1.webm",
            "link_token": "tok1",
        }
    )
    store.upsert_pipeline_state(1, "enrich", "done")
    store.upsert_pipeline_state(1, "record", "done")
    store.upsert_pipeline_state(1, "link", "done")

    def enrich_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        row = store.companies[int(company["id"])]
        row.update({"status": 0, "postcode": "20095", "city": "Hamburg", "street": "A", "house_no": "2"})
        return pipeline.StageResult("enrich", "done")

    def record_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        store.companies[int(company["id"])]["video_url"] = "http://localhost:8000/media/2.webm"
        return pipeline.StageResult("record", "done")

    def link_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        store.companies[int(company["id"])]["link_token"] = "tok2"
        return pipeline.StageResult("link", "done")

    adapters = {
        "enrich": FakeAdapter("enrich", enrich_fn),
        "record": FakeAdapter("record", record_fn),
        "link": FakeAdapter("link", link_fn),
    }

    report, code = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        output_path=tmp_path / "resume.json",
    )
    assert code == 0
    assert adapters["enrich"].calls == ["Two GmbH"]
    assert adapters["record"].calls == ["Two GmbH"]
    assert adapters["link"].calls == ["Two GmbH"]
    assert report["summary"]["enrich"] == {"done": 2, "skipped": 0, "failed": 0, "blocked": 0}


def test_parallel_enrich_keeps_record_serial(tmp_path: Path):
    store = FakePipelineStore(
        [
            _incomplete_company(1, "C1"),
            _incomplete_company(2, "C2"),
            _incomplete_company(3, "C3"),
        ]
    )
    active_record = 0
    max_active_record = 0
    guard = threading.Lock()

    def enrich_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        time.sleep(0.02)
        row = store.companies[int(company["id"])]
        row.update({"status": 0, "postcode": "10115", "city": "Berlin", "street": "S", "house_no": "1"})
        return pipeline.StageResult("enrich", "done")

    def record_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        nonlocal active_record, max_active_record
        with guard:
            active_record += 1
            max_active_record = max(max_active_record, active_record)
        time.sleep(0.02)
        store.companies[int(company["id"])]["video_url"] = f"http://localhost:8000/media/{company['id']}.webm"
        with guard:
            active_record -= 1
        return pipeline.StageResult("record", "done")

    def link_fn(company: Mapping[str, Any], _attempt: int) -> pipeline.StageResult:
        store.companies[int(company["id"])]["link_token"] = f"tok{company['id']}"
        return pipeline.StageResult("link", "done")

    adapters = {
        "enrich": FakeAdapter("enrich", enrich_fn),
        "record": FakeAdapter("record", record_fn),
        "link": FakeAdapter("link", link_fn),
    }

    report, code = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        workers=3,
        output_path=tmp_path / "parallel.json",
    )
    assert code == 0
    assert max_active_record == 1
    assert report["summary"]["enrich"]["done"] == 3
    assert report["summary"]["record"]["done"] == 3
    assert report["summary"]["link"]["done"] == 3


def test_adapters_verify_db_not_exit_code(monkeypatch: pytest.MonkeyPatch):
    store = FakePipelineStore([_incomplete_company(1, "Silent GmbH", status=4)])
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(run_pipeline.subprocess, "run", fake_run)

    # Subprocess returns 0, but DB still has incomplete address and status=4 -> failed + retryable
    res = run_pipeline.EnrichAdapter(store).run(store.companies[1])
    assert res.status == "failed"
    assert res.detail["retryable"] is True
    assert seen_cmds[0][0] == sys.executable
    assert "--company" in seen_cmds[0]

    # Record subprocess returns 0, but videos row missing -> failed
    rec_res = run_pipeline.RecordAdapter(store).run(store.companies[1])
    assert rec_res.status == "failed"

    # Link subprocess returns 0, but link_token missing -> failed
    link_res = run_pipeline.LinkAdapter(store, base_url="http://localhost:8000").run(store.companies[1])
    assert link_res.status == "failed"

    # Once DB actually updates, adapters report done
    store.companies[1].update(
        {
            "status": 0,
            "postcode": "10115",
            "city": "Berlin",
            "street": "Main",
            "house_no": "1",
            "video_url": "http://localhost:8000/media/1.webm",
            "link_token": "tok1",
        }
    )
    assert run_pipeline.EnrichAdapter(store).run(store.companies[1]).status == "done"
    assert run_pipeline.RecordAdapter(store).run(store.companies[1]).status == "done"
    assert run_pipeline.LinkAdapter(store, base_url="http://localhost:8000").run(store.companies[1]).status == "done"


def test_adapter_catches_subprocess_exception(monkeypatch: pytest.MonkeyPatch):
    store = FakePipelineStore([_incomplete_company(1, "Crash GmbH")])

    def fake_run(cmd, **kwargs):
        raise subprocess.CalledProcessError(1, cmd, stderr="boom error")

    monkeypatch.setattr(run_pipeline.subprocess, "run", fake_run)
    res = run_pipeline.EnrichAdapter(store).run(store.companies[1])
    assert res.status == "failed"
    assert "boom error" in res.message


def test_parse_args_loads_env_file_before_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env_file = tmp_path / "custom.env"
    env_file.write_text(
        "PIPELINE_WORKERS=4\nPIPELINE_RETRIES=3\nPIPELINE_OUTPUT=custom_report.json\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("PIPELINE_WORKERS", raising=False)
    monkeypatch.delenv("PIPELINE_RETRIES", raising=False)
    monkeypatch.delenv("PIPELINE_OUTPUT", raising=False)

    args = run_pipeline.parse_args(["--env-file", str(env_file)])
    assert args.workers == 4
    assert args.retries == 3
    assert args.output == "custom_report.json"


def test_stop_on_first_aborts_batch(tmp_path: Path):
    store = FakePipelineStore(
        [
            _incomplete_company(1, "First Fail"),
            _incomplete_company(2, "Second Skipped"),
        ]
    )
    adapters = {
        "enrich": FakeAdapter(
            "enrich",
            lambda _c, _a: pipeline.StageResult("enrich", "failed", "boom", {"retryable": False}),
        ),
        "record": FakeAdapter("record", lambda _c, _a: pipeline.StageResult("record", "done")),
        "link": FakeAdapter("link", lambda _c, _a: pipeline.StageResult("link", "done")),
    }
    report, code = run_pipeline.execute_pipeline(
        store=store,
        adapters=adapters,
        stop_on_first=True,
        output_path=tmp_path / "abort.json",
    )
    assert code == 1
    assert report["status"] == "aborted"
    assert adapters["enrich"].calls == ["First Fail"]
    assert store.runs[report["run_id"]]["status"] == "aborted"
