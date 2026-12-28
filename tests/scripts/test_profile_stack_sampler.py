"""Unit tests for ``scripts/dev/profile_stack_sampler.py``."""

from __future__ import annotations

import contextlib
import queue
import sys
import threading
import time

import pytest
from _load import load_script

sampler_mod = load_script("scripts/dev/profile_stack_sampler.py")


def test_evaluate_attribution_counts_right_wrong_and_unknown() -> None:
    ground_truth = {"req-a": "_gt_async_0", "req-b": "_gt_async_1"}
    samples = (
        sampler_mod.AttributionSample("req-a", "_gt_async_0", "capture-middleware"),
        sampler_mod.AttributionSample("req-b", "_gt_async_0", "capture-middleware"),
        sampler_mod.AttributionSample(None, "_gt_async_0", "none"),
        sampler_mod.AttributionSample("req-b", "_gt_async_1", "capture-middleware"),
        sampler_mod.AttributionSample(None, "_gt_outside_0", "none"),
        sampler_mod.AttributionSample("req-a", "_gt_outside_0", "capture-middleware"),
    )

    req_row = sampler_mod.evaluate_attribution(samples, ground_truth, "_gt_async_")
    out_row = sampler_mod.evaluate_attribution(samples, ground_truth, "_gt_outside_", expect_outside=True)

    assert req_row.total == 4
    assert req_row.right == 2
    assert req_row.wrong == 1
    assert req_row.unknown == 1
    assert out_row.total == 2
    assert out_row.right == 1
    assert out_row.wrong == 1
    assert out_row.unknown == 0


def test_paired_throughput_alternates_order_and_discards_warmup() -> None:
    order: list[str] = []

    def side_a() -> tuple[float, int, int]:
        order.append("A")
        return 100.0, 0, 0

    def side_b() -> tuple[float, int, int]:
        order.append("B")
        return 95.0, 4, 5

    row = sampler_mod._paired_throughput("demo", "10 ms", "req/s", side_a, side_b, rounds=4, warmup=1)

    assert order == ["A", "B", "A", "B", "B", "A", "A", "B", "B", "A"]
    assert row.rounds == 4
    assert row.active_samples == 16
    assert row.total_samples == 20
    assert row.best_loss_pct == pytest.approx(5.0)
    assert row.median_loss_pct == pytest.approx(5.0)
    assert row.spread_pct == pytest.approx(0.0)


def test_retained_frame_count_catches_leak_and_sampler_keeps_none() -> None:
    holder = {"leaked": sys._getframe()}
    assert sampler_mod.retained_frame_count(holder) == 1
    holder.clear()

    sampler = sampler_mod.StackSampler(0.010)
    sampler.start()
    try:
        time.sleep(0.04)
    finally:
        stats = sampler.stop()

    assert stats.ticks >= 1
    assert stats.error_count == 0
    assert sampler_mod.retained_frame_count(sampler) == 0


def test_idle_frame_list_recognises_queue_wait_and_excludes_working_frame() -> None:
    assert sampler_mod.is_idle_frame(sys._getframe()) is False

    q: queue.Queue[int] = queue.Queue()
    entered = threading.Event()
    stop = threading.Event()
    tid_box: list[int] = []

    def _waiter() -> None:
        tid_box.append(threading.get_ident())
        entered.set()
        while not stop.is_set():
            with contextlib.suppress(queue.Empty):
                q.get(timeout=0.05)

    th = threading.Thread(target=_waiter, daemon=True)
    th.start()
    entered.wait(timeout=2.0)
    time.sleep(0.025)
    try:
        frame = sys._current_frames().get(tid_box[0])
        assert frame is not None
        assert sampler_mod.is_idle_frame(frame) is True
    finally:
        stop.set()
        th.join(timeout=2.0)


def test_attribution_end_to_end_records_right_and_zero_wrong() -> None:
    cfg = sampler_mod.ProfileConfig(
        throughput_rounds=1,
        warmup_rounds=0,
        async_batch=2,
        async_waves=1,
        async_work=50,
        sync_batch=2,
        sync_waves=1,
        sync_work=50,
        threads_window_s=0.05,
        threads_work=20,
        attribution_waves=2,
        attribution_slices=3,
        attribution_slice_ms=4.0,
        idle_duration_s=0.06,
        churn_seconds=0.1,
        churn_workers=2,
    )
    report = sampler_mod.run_attribution(cfg)
    by_cat = {row.category: row for row in report.rows}

    assert report.stdlib_cross_thread.ok is True
    for category in ("async endpoint", "sync endpoint", "async child task", "background task", "outside request"):
        row = by_cat[category]
        assert row.total > 0, f"{category} collected no samples"
        assert row.wrong == 0, f"{category} had wrong attributions: {row}"
        assert row.right > 0, f"{category} had no right attributions: {row}"


def test_cli_prints_compact_report_and_version_matrix(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tiny = sampler_mod.ProfileConfig(
        throughput_rounds=2,
        warmup_rounds=0,
        async_batch=2,
        async_waves=1,
        async_work=30,
        sync_batch=2,
        sync_waves=1,
        sync_work=30,
        threads_window_s=0.04,
        threads_work=15,
        attribution_waves=1,
        attribution_slices=2,
        attribution_slice_ms=4.0,
        idle_duration_s=0.05,
        churn_seconds=0.08,
        churn_workers=2,
    )
    monkeypatch.setattr(sampler_mod, "QUICK_CONFIG", tiny)

    rc = sampler_mod.main(["--quick"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "A/A control" in out
    assert "Internal names read by the sampler:" in out
    assert "not measured" in out
    assert "3. Waiting vs working" in out
    assert "4. Thread churn" in out


def test_thread_churn_samples_canary_frames_without_retaining_them() -> None:
    cfg = sampler_mod.ProfileConfig(
        throughput_rounds=1,
        warmup_rounds=0,
        async_batch=2,
        async_waves=1,
        async_work=30,
        sync_batch=2,
        sync_waves=1,
        sync_work=30,
        threads_window_s=0.04,
        threads_work=15,
        attribution_waves=1,
        attribution_slices=1,
        attribution_slice_ms=4.0,
        idle_duration_s=0.05,
        churn_seconds=0.35,
        churn_workers=4,
    )
    report = sampler_mod.run_thread_churn(cfg)

    assert report.threads_spawned > 0
    assert report.canary_frames_sampled > 0
    assert report.sampler_errors == 0
    assert report.canaries_alive_end == 0
    assert report.frames_retained_by_sampler == 0
