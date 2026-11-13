"""Tests for persisted photometry results."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from hikari.config import HikariSettings
from hikari.core.models import (
    ApertureResult,
    CalibratedMagnitude,
    CalibrationFit,
    ComparisonStar,
    MatchedStar,
    PhotometricFilter,
    TargetStar,
    VspChart,
)
from hikari.core.pipeline import BatchResult, SingleFileResult
from hikari.core.runner import _save_results, process_group


@pytest.mark.parametrize(
    ("quality_error", "expected_status"),
    [(None, "success"), ("No acceptable check star", "failed")],
)
def test_save_results_persists_check_star_coordinates(
    monkeypatch, quality_error, expected_status
):
    aperture = ApertureResult(
        auid="check-star",
        x=123.5,
        y=456.5,
        aperture_sum=1000.0,
        sky_background=5.0,
        peak_flux=500.0,
        instrumental_magnitude=-7.5,
    )
    calibrated = CalibratedMagnitude(
        file_path=Path("observation.fits"),
        julian_date=2460000.0,
        magnitude=12.0,
        magnitude_error=0.02,
        filter=PhotometricFilter.V,
        airmass=1.2,
        calibration_fit=CalibrationFit(
            slope=1.0,
            intercept=20.0,
            residual_rms=0.02,
            n_stars=3,
        ),
        check_star_auid="check-star",
        check_star_magnitude=12.1,
        check_star_published_magnitude=12.0,
        quality_error=quality_error,
    )
    ensemble_star = MatchedStar(
        auid="ensemble-star",
        x=10.0,
        y=20.0,
        peak_flux=500.0,
        ra="00 00 00",
        dec="00 00 00",
    )
    check_star = MatchedStar(
        auid="check-star",
        x=123.5,
        y=456.5,
        peak_flux=500.0,
        ra="00 00 00",
        dec="00 00 00",
    )
    target_star = MatchedStar(
        auid="Target",
        x=300.0,
        y=400.0,
        peak_flux=800.0,
        ra="00 00 00",
        dec="00 00 00",
        is_target=True,
    )
    file_result = SingleFileResult(
        file_path=Path("observation.fits"),
        all_matched_comps=[ensemble_star, check_star],
        all_matched_targets=[target_star],
        comp_aperture_results=[aperture],
        ensemble_stars=[ensemble_star],
        calibrated_magnitude=calibrated,
    )
    batch = BatchResult(
        object_name="Target",
        filter="V",
        file_results=[file_result],
    )
    saved_observations = []

    @contextmanager
    def fake_get_session():
        yield object()

    monkeypatch.setattr("hikari.core.runner.get_session", fake_get_session)
    monkeypatch.setattr(
        "hikari.core.runner.save_batch_job",
        lambda db, data: SimpleNamespace(id=1),
    )
    monkeypatch.setattr(
        "hikari.core.runner.save_observation",
        lambda db, data: saved_observations.append(data),
    )

    assert _save_results(batch, "chart", HikariSettings()) == 1
    assert saved_observations[0]["status"] == expected_status
    assert saved_observations[0]["error_message"] == quality_error
    assert saved_observations[0]["extra"].get("quality_failed", False) is (
        quality_error is not None
    )
    assert saved_observations[0]["extra"]["check_x"] == 123.5
    assert saved_observations[0]["extra"]["check_y"] == 456.5
    chart_stars = saved_observations[0]["extra"]["chart_stars"]
    assert chart_stars == [
        {"auid": "ensemble-star", "x": 10.0, "y": 20.0, "role": "ensemble"},
        {"auid": "check-star", "x": 123.5, "y": 456.5, "role": "check"},
        {"auid": "Target", "x": 300.0, "y": 400.0, "role": "target"},
    ]


def test_process_group_does_not_export_quality_failed_observation(monkeypatch, tmp_path):
    target = TargetStar(name="Target", ra="00 00 00", dec="+00 00 00")
    comp_star = ComparisonStar(
        auid="comp",
        ra="00 00 01",
        dec="+00 00 01",
        magnitude=12.0,
        magnitude_error=0.01,
        filter=PhotometricFilter.V,
    )
    chart = VspChart(
        chart_id="chart",
        ra=target.ra,
        dec=target.dec,
        field_of_view=18.5,
        comparison_stars=[comp_star],
    )
    calibrated = CalibratedMagnitude(
        file_path=tmp_path / "frame.fits",
        julian_date=2460000.0,
        magnitude=12.0,
        magnitude_error=0.02,
        filter=PhotometricFilter.V,
        airmass=1.2,
        calibration_fit=CalibrationFit(
            slope=1.0,
            intercept=20.0,
            residual_rms=0.02,
            n_stars=3,
        ),
        quality_error="No acceptable check star",
    )
    file_result = SingleFileResult(
        file_path=calibrated.file_path,
        calibrated_magnitude=calibrated,
    )
    batch = BatchResult(object_name="Target", filter="V", file_results=[file_result])

    monkeypatch.setattr("hikari.core.runner.resolve_target", lambda *args, **kwargs: target)
    monkeypatch.setattr(
        "hikari.core.runner.download_comparison_stars",
        lambda *args, **kwargs: chart,
    )
    monkeypatch.setattr("hikari.core.runner.process_batch", lambda **kwargs: batch)
    monkeypatch.setattr("hikari.core.runner._save_results", lambda *args, **kwargs: 1)

    result = process_group(
        fits_files=[calibrated.file_path],
        star_name="Target",
        filter_band=PhotometricFilter.V,
        settings=HikariSettings(),
    )

    assert result.n_succeeded == 0
    assert result.n_failed == 1
    assert result.aavso_obs == []
    assert result.failed_files == [("frame.fits", "No acceptable check star")]
