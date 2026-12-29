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


def test_bootstrap_median_ci_known_data() -> None:
    # Constant series collapses to an exact zero-width interval.
    med_c, lo_c, hi_c = sampler_mod.bootstrap_median_ci([5.0, 5.0, 5.0, 5.0, 5.0])
    assert med_c == pytest.approx(5.0)
    assert lo_c == pytest.approx(5.0)
    assert hi_c == pytest.approx(5.0)

    # Single point returns itself.
    med_1, lo_1, hi_1 = sampler_mod.bootstrap_median_ci([2.5])
    assert med_1 == pytest.approx(2.5)
    assert lo_1 == pytest.approx(2.5)
    assert hi_1 == pytest.approx(2.5)

    # Known symmetric data centered on 5.0 with tight spread.
    known = [4.2, 4.4, 4.6, 4.8, 4.9, 5.0, 5.0, 5.1, 5.2, 5.4, 5.6, 5.8]
    med, lo, hi = sampler_mod.bootstrap_median_ci(known)
    assert med == pytest.approx(5.0)
    assert lo < med
    assert hi > med
    assert lo >= min(known)
    assert hi <= max(known)
    assert lo > 4.0
    assert hi < 6.0

    # Deterministic across repeated calls with the fixed default seed.
    assert sampler_mod.bootstrap_median_ci(known) == (med, lo, hi)

    # Rejects empty input or non-positive resample count.
    with pytest.raises(ValueError, match="at least one"):
        sampler_mod.bootstrap_median_ci([])
    with pytest.raises(ValueError, match="resamples"):
        sampler_mod.bootstrap_median_ci(known, resamples=0)


def test_parse_args_throughput_options_and_defaults() -> None:
    default_args = sampler_mod.parse_args([])
    assert default_args.periods_ms == (10, 20, 50)
    assert default_args.rounds is None
    assert default_args.self_check_planted_5 is False

    single = sampler_mod.parse_args(["--step", "throughput", "--period-ms", "50", "--rounds", "25"])
    assert single.step == "throughput"
    assert single.periods_ms == (50,)
    assert single.rounds == 25

    multi = sampler_mod.parse_args(["--period-ms", "50", "--period-ms", "20", "--period-ms", "50"])
    assert multi.periods_ms == (50, 20)

    hidden = sampler_mod.parse_args(["--period-ms", "50", "--self-check-planted-5"])
    assert hidden.self_check_planted_5 is True

    help_text = sampler_mod.build_parser().format_help()
    assert "--period-ms" in help_text
    assert "--rounds" in help_text
    assert "--self-check-planted-5" not in help_text

    with pytest.raises(SystemExit):
        sampler_mod.parse_args(["--period-ms", "0"])
    with pytest.raises(SystemExit):
        sampler_mod.parse_args(["--rounds", "0"])


def test_interleaved_throughput_uses_abba_interleaves_modes_and_reports_ci() -> None:
    events: list[str] = []

    def make_side(label: str, work: float, elapsed: float, ticks: int = 0) -> object:
        def _run() -> object:
            events.append(label)
            return sampler_mod._SideSample(
                work=work,
                elapsed_s=elapsed,
                ticks=ticks,
                active_samples=ticks * 2,
                total_samples=ticks * 3,
                tick_durations_s=(0.0005,) * ticks,
            )

        return _run

    modes = (
        sampler_mod._ModeSpec("A/A off vs off", None, make_side("aa:A", 100.0, 1.0), make_side("aa:B", 100.0, 1.0)),
        sampler_mod._ModeSpec("50 ms", 50, make_side("50:A", 100.0, 1.0), make_side("50:B", 100.0, 1.05, ticks=22)),
    )
    rows = sampler_mod._interleaved_throughput(
        "demo",
        "req/s",
        modes,
        rounds=2,
        warmup=1,
        gc_between_waves=False,
    )

    # Warmup runs one A+B per mode (4 calls), then round 0 rotates [aa, 50] with ABBA,
    # and round 1 rotates [50, aa] with BAAB.
    assert events == [
        "aa:A",
        "aa:B",
        "50:A",
        "50:B",
        "aa:A",
        "aa:B",
        "aa:B",
        "aa:A",
        "50:A",
        "50:B",
        "50:B",
        "50:A",
        "50:B",
        "50:A",
        "50:A",
        "50:B",
        "aa:B",
        "aa:A",
        "aa:A",
        "aa:B",
    ]
    assert len(rows) == 2
    aa_row, p50_row = rows
    assert aa_row.rounds == 2
    assert aa_row.median_loss_pct == pytest.approx(0.0)
    assert aa_row.ci_low_pct == pytest.approx(0.0)
    assert aa_row.ci_high_pct == pytest.approx(0.0)
    assert p50_row.rounds == 2
    expected_loss = (1.0 - 1.0 / 1.05) * 100.0
    assert p50_row.median_loss_pct == pytest.approx(expected_loss)
    assert p50_row.spread_pct == pytest.approx(0.0)
    assert p50_row.min_ticks_per_wave == 22
    assert p50_row.tick_count == 88
    assert p50_row.tick_mean_ms == pytest.approx(0.5)
    assert p50_row.tick_p95_ms == pytest.approx(0.5)
    assert p50_row.tick_mean_share_pct == pytest.approx(1.0)


def test_target_wave_seconds_covers_at_least_twenty_ticks() -> None:
    assert sampler_mod.target_wave_seconds((50,), min_ticks=20, min_wave_s=1.0) >= 1.0
    assert sampler_mod.target_wave_seconds((50,), min_ticks=20, min_wave_s=1.0) >= 20 * 0.050
    assert sampler_mod.target_wave_seconds((100,), min_ticks=20, min_wave_s=1.0) >= 20 * 0.100
    assert sampler_mod.target_wave_seconds((10,), min_ticks=20, min_wave_s=1.0) >= 1.0
    assert sampler_mod.target_wave_seconds((50,), min_ticks=0, min_wave_s=0.0) == 0.0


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
    assert "95% CI" in out
    assert "supporting, not the decision" in out
    assert "--self-check-planted-5" in out
    assert "Best loss" not in out
    assert "Internal names read by the sampler:" in out
    assert "not measured" in out
    assert "3. Waiting vs working" in out
    assert "4. Thread churn" in out


def test_single_period_and_planted_self_check_cli(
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

    rc = sampler_mod.main(["--quick", "--step", "throughput", "--period-ms", "50", "--rounds", "2"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "async endpoint   50 ms" in out
    assert "async endpoint   10 ms" not in out
    assert "async endpoint   20 ms" not in out
    assert "supporting, not the decision" in out

    rc_pl = sampler_mod.main(
        ["--quick", "--step", "throughput", "--period-ms", "50", "--rounds", "2", "--self-check-planted-5"]
    )
    out_pl = capsys.readouterr().out
    assert rc_pl == 0
    assert "planted +5%" in out_pl
    assert "Planted +5% self-check:" in out_pl
    assert "async endpoint   50 ms" not in out_pl
    assert "Sampler own tick cost" not in out_pl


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
