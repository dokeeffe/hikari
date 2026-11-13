"""Regression test for the AL Cep frame with a discrepant check star."""

from __future__ import annotations

from pathlib import Path

import pytest

from hikari.config import HikariSettings
from hikari.core.models import ComparisonStar, PhotometricFilter, TargetStar, VspChart
from hikari.core.pipeline import process_batch

FITS_PATH = Path(
    "/home/dokeeffe/pCloudDrive/ObservatoryMain/2026-11-02/"
    "AL_Cep--2026-11-02-01-47-58--PV--Light__001.fits"
)

# The five ensemble stars and two brightness-ranked check candidates from chart X43364EFD.
COMPARISON_STARS = [
    ComparisonStar(
        auid="000-BCQ-764",
        ra="22:49:02.72",
        dec="58:35:15.3",
        magnitude=14.405,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-850",
        ra="22:50:20.26",
        dec="58:31:56.3",
        magnitude=14.339,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-803",
        ra="22:49:43.38",
        dec="58:32:23.5",
        magnitude=14.543,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-818",
        ra="22:49:51.21",
        dec="58:26:11.9",
        magnitude=14.642,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-769",
        ra="22:49:09.88",
        dec="58:35:03.9",
        magnitude=14.191,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-837",
        ra="22:50:04.81",
        dec="58:29:32.3",
        magnitude=12.930,
        magnitude_error=0.009,
        filter=PhotometricFilter.V,
    ),
    ComparisonStar(
        auid="000-BCQ-848",
        ra="22:50:17.48",
        dec="58:27:59.1",
        magnitude=14.623,
        magnitude_error=0.0,
        filter=PhotometricFilter.V,
    ),
]


@pytest.mark.skipif(not FITS_PATH.is_file(), reason="local AL Cep FITS frame is unavailable")
def test_al_cep_frame_uses_alternative_after_check_star_disagrees() -> None:
    target = TargetStar(name="AL Cep", ra="22:49:16.94", dec="58:35:07.0")
    chart = VspChart(
        chart_id="X43364EFD",
        ra=target.ra,
        dec=target.dec,
        field_of_view=18.5,
        comparison_stars=COMPARISON_STARS,
    )

    batch = process_batch(
        fits_files=[FITS_PATH],
        target=target,
        vsp_chart=chart,
        settings=HikariSettings(),
    )

    result = batch.file_results[0]
    assert result.success, result.error
    assert result.target_aperture_result is not None
    assert result.calibration_fit is not None
    assert result.calibrated_magnitude is not None

    calibrated = result.calibrated_magnitude
    assert len(result.all_matched_targets) == 1
    assert len(result.ensemble_stars) == 5
    assert result.calibration_fit.residual_rms == pytest.approx(0.0166, abs=0.001)
    assert calibrated.magnitude == pytest.approx(14.416, abs=0.001)
    assert calibrated.check_star_auid == "000-BCQ-848"
    assert calibrated.check_star_magnitude == pytest.approx(14.7307, abs=0.001)
    assert calibrated.check_star_published_magnitude == pytest.approx(14.623)
    assert calibrated.magnitude_error == pytest.approx(0.1077, abs=0.001)
    assert calibrated.quality_error is None
