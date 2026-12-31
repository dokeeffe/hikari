import datetime
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from fastapi import HTTPException

from hikari.config import HikariSettings, load_settings
from hikari.web import app as web_app


def test_configured_obs_code_comes_from_config_file(monkeypatch):
    monkeypatch.setattr(web_app, "load_settings", lambda: HikariSettings(obs_code="ODEA"))

    assert web_app._configured_obs_code() == "ODEA"


def test_settings_api_reads_and_saves_current_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    web_app.save_settings(HikariSettings(obs_code="OLD"))

    current = web_app.api_get_settings()
    assert current["config_path"] == str(tmp_path / "hikari.toml")
    assert current["settings"]["obs_code"] == "OLD"

    updated = web_app.api_save_settings(HikariSettings(obs_code="NEW"))

    assert updated["status"] == "saved"
    assert updated["settings"]["obs_code"] == "NEW"
    assert load_settings().obs_code == "NEW"


def test_job_csv_uses_configured_obs_code(monkeypatch):
    monkeypatch.setattr(
        web_app,
        "get_job",
        lambda db, job_id: SimpleNamespace(chart_id="chart", obs_code="OLD"),
    )
    monkeypatch.setattr(web_app, "list_observations", lambda db, job_id: [])
    monkeypatch.setattr(web_app, "load_settings", lambda: HikariSettings(obs_code="ODEA"))

    csv = web_app.api_aavso_csv(1, db=None)

    assert "#OBSCODE=ODEA" in csv


def test_run_csv_uses_configured_obs_code(monkeypatch):
    monkeypatch.setattr(web_app, "get_run", lambda db, run_id: SimpleNamespace(jobs=[]))
    monkeypatch.setattr(web_app, "list_observations_for_run", lambda db, run_id: [])
    monkeypatch.setattr(web_app, "load_settings", lambda: HikariSettings(obs_code="ODEA"))

    csv = web_app.api_run_aavso_csv(1, db=None)

    assert "#OBSCODE=ODEA" in csv


def test_run_job_summary_separates_accepted_rejected_and_failed(monkeypatch):
    now = datetime.datetime.now()
    observations = [
        SimpleNamespace(status="success", rejected=False),
        SimpleNamespace(status="success", rejected=True),
        SimpleNamespace(status="failed", rejected=False),
    ]
    job = SimpleNamespace(
        id=1,
        object_name="Target",
        filter="V",
        status="complete",
        created_at=now,
        completed_at=now,
        observations=observations,
        chart_id="chart",
        aavso_csv_path=None,
    )
    monkeypatch.setattr(
        web_app,
        "get_run",
        lambda db, run_id: SimpleNamespace(jobs=[job]),
    )

    summary = web_app.api_run_jobs(1, db=None)[0]

    assert summary.n_observations == 1
    assert summary.n_rejected == 1
    assert summary.n_failed == 1


def test_transformation_plot_includes_hover_details():
    star = SimpleNamespace(
        auid="000-BFX-117",
        included=True,
        published_b=12.3,
        published_v=11.8,
        instrumental_b=10.1,
        instrumental_v=9.5,
        b_exposure=60.0,
        v_exposure=20.0,
        x=100.0,
        y=200.0,
        excluded=False,
    )
    job = SimpleNamespace(
        status="complete",
        stars=[star],
        slope=1.0,
        intercept=0.0,
        r_squared=1.0,
        residual_rms=0.0,
        n_stars=1,
        slope_uncertainty=0.1,
        intercept_uncertainty=0.1,
    )
    db = SimpleNamespace(get=lambda model, job_id: job)

    plot = web_app.api_transformation_plot(1, db=db)

    assert plot["points"][0]["published_b"] == 12.3
    assert plot["points"][0]["instrumental_v"] == 9.5
    assert plot["points"][0]["b_exposure"] == 60.0
    assert plot["points"][0]["x_pixel"] == 100.0


@pytest.mark.parametrize(("source_snr", "expected_snr"), [(5.0, 5.0), (None, 2.0)])
def test_transformation_job_uses_override_or_configured_source_snr(
    tmp_path, monkeypatch, source_snr, expected_snr
):
    field = SimpleNamespace(field_id="3002", name="SA92")
    settings = HikariSettings(source_snr=2.0)
    thread_call = {}

    class FakeThread:
        def __init__(self, *, target, args, daemon, name):
            thread_call["args"] = args

        def start(self):
            pass

    class FakeSession:
        def add(self, job):
            self.job = job

        def flush(self):
            self.job.id = 7
            self.job.created_at = datetime.datetime.now()

    db = FakeSession()
    monkeypatch.setattr(web_app, "_standard_field", lambda name: field)
    monkeypatch.setattr(web_app, "load_settings", lambda: settings)
    monkeypatch.setattr(web_app.threading, "Thread", FakeThread)

    job = web_app.api_create_transformation_job(
        web_app.TransformationJobRequest(
            source_path=str(tmp_path),
            field_name="SA92",
            source_snr=source_snr,
        ),
        db=db,
    )

    assert job.id == 7
    assert thread_call["args"] == (7, "SA92", str(tmp_path), expected_snr)
    assert db.job.settings["source_snr"] == expected_snr


def test_transformation_job_detail_reports_fit_star_count():
    job = SimpleNamespace(
        id=1,
        field_id="1001",
        field_name="NGC 1252",
        source_path="/fits",
        status="complete",
        created_at=datetime.datetime.now(),
        completed_at=datetime.datetime.now(),
        n_stars=13,
        stars=[
            SimpleNamespace(
                auid="000-BFX-117",
                published_b=12.3,
                published_v=11.8,
                instrumental_b=10.1,
                instrumental_v=9.5,
                b_exposure=60.0,
                v_exposure=20.0,
                b_saturated=False,
                v_saturated=False,
                included=True,
                excluded=False,
                x=100.0,
                y=200.0,
                error=None,
            )
        ],
        error_message=None,
        slope=1.0,
        intercept=0.0,
        r_squared=1.0,
        residual_rms=0.0,
        slope_uncertainty=0.1,
        intercept_uncertainty=0.1,
        warnings=[],
    )
    db = SimpleNamespace(get=lambda model, job_id: job)

    detail = web_app.api_get_transformation_job(1, db=db)

    assert detail.n_stars == 13


def test_save_transformation_coefficients_preserves_apply_toggle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    web_app.save_settings(HikariSettings(apply_transform_coefficients=True))
    stars = []
    for color in range(4):
        published_v = 10.0
        published_b = published_v + color
        stars.append(
            SimpleNamespace(
                included=True,
                excluded=False,
                published_b=published_b,
                published_v=published_v,
                instrumental_b=published_b - (0.50149 * color + 0.2),
                instrumental_v=published_v - (0.25467 * color + 0.1),
            )
        )
    stars.append(
        SimpleNamespace(
            included=True,
            excluded=True,
            published_b=14.0,
            published_v=10.0,
            instrumental_b=-100.0,
            instrumental_v=100.0,
        )
    )
    job = SimpleNamespace(status="complete", stars=stars)
    db = SimpleNamespace(get=lambda model, job_id: job)

    result = web_app.api_save_transformation_coefficients(7, db=db)
    saved_settings = load_settings()

    assert result["coefficients"]["tv_bv"] == pytest.approx(0.255)
    assert result["coefficients"]["tb_bv"] == pytest.approx(0.501)
    assert result["coefficients"]["tbv"] == pytest.approx(1.328)
    assert saved_settings.tv_bv == pytest.approx(0.255)
    assert saved_settings.tb_bv == pytest.approx(0.501)
    assert saved_settings.tbv == pytest.approx(1.328)
    assert saved_settings.apply_transform_coefficients is True


def test_save_transformation_coefficients_rejects_zero_tbv_slope(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    web_app.save_settings(HikariSettings(tbv=2.0))
    stars = [
        SimpleNamespace(
            included=True,
            excluded=False,
            published_b=10.0 + color,
            published_v=10.0,
            instrumental_b=9.0 + color,
            instrumental_v=9.0 + color,
        )
        for color in range(3)
    ]
    job = SimpleNamespace(status="complete", stars=stars)
    db = SimpleNamespace(get=lambda model, job_id: job)

    with pytest.raises(HTTPException) as exc_info:
        web_app.api_save_transformation_coefficients(7, db=db)

    assert exc_info.value.status_code == 400
    assert "zero or non-finite" in exc_info.value.detail
    assert load_settings().tbv == pytest.approx(2.0)


def test_transformation_tg_export_contains_active_instrumental_magnitudes(monkeypatch):
    stars = [
        SimpleNamespace(
            auid="000-BFX-117",
            included=True,
            excluded=False,
            instrumental_b=10.12345678,
            instrumental_v=9.76543210,
        ),
        SimpleNamespace(
            auid="000-BFX-118",
            included=True,
            excluded=True,
            instrumental_b=11.0,
            instrumental_v=10.0,
        ),
        SimpleNamespace(
            auid="000-BFX-119",
            included=False,
            excluded=False,
            instrumental_b=12.0,
            instrumental_v=11.0,
        ),
        SimpleNamespace(
            auid="000-BFX-120",
            included=True,
            excluded=False,
            instrumental_b=12.0,
            instrumental_v=11.0,
        ),
    ]
    job = SimpleNamespace(status="complete", field_name="SA92", stars=stars)
    db = SimpleNamespace(get=lambda model, job_id: job)
    field = SimpleNamespace(name="SA92", ra=13.814583, dec=0.790556)
    monkeypatch.setattr(web_app, "_standard_field", lambda name: field)
    monkeypatch.setattr(
        web_app,
        "download_standard_stars",
        lambda standard_field: [SimpleNamespace(auid="000-BFX-117")],
    )

    response = web_app.api_transformation_tg_export(1, db=db)

    assert response.media_type == "text/csv"
    assert response.headers["content-disposition"].endswith(
        'filename="hikari-transform-1-tg.csv"'
    )
    assert response.body.decode() == (
        "Target name = SA92 at RA=13.814583 DEC=0.790556\n"
        "Filt;B;V\n"
        "000-BFX-117;10.123457;9.765432\n"
    )


def test_transformation_tg_export_rejects_ids_not_in_standard_field(monkeypatch):
    job = SimpleNamespace(
        status="complete",
        field_name="SA92",
        stars=[
            SimpleNamespace(
                auid="000-BFX-118",
                included=True,
                excluded=False,
                instrumental_b=10.1,
                instrumental_v=9.5,
            )
        ],
    )
    db = SimpleNamespace(get=lambda model, job_id: job)
    monkeypatch.setattr(
        web_app,
        "_standard_field",
        lambda name: SimpleNamespace(name="SA92", ra=13.814583, dec=0.790556),
    )
    monkeypatch.setattr(
        web_app,
        "download_standard_stars",
        lambda field: [SimpleNamespace(auid="000-BLJ-964")],
    )

    with pytest.raises(HTTPException, match="Rerun this transformation") as exc:
        web_app.api_transformation_tg_export(1, db=db)

    assert exc.value.status_code == 400


def test_regenerate_transformation_excludes_selected_star():
    stars = [
        SimpleNamespace(
            auid=f"star-{index}",
            included=True,
            excluded=index == 0,
            published_b=12.0 + index,
            published_v=11.0,
            instrumental_b=10.0 + index,
            instrumental_v=9.0,
        )
        for index in range(4)
    ]
    job = SimpleNamespace(
        stars=stars,
        slope=None,
        intercept=None,
        r_squared=None,
        residual_rms=None,
        n_stars=None,
        slope_uncertainty=None,
        intercept_uncertainty=None,
    )
    db = SimpleNamespace(get=lambda model, job_id: job, flush=lambda: None)

    response = web_app.api_regenerate_transformation(1, db=db)

    assert response["n_stars"] == 3
    assert job.n_stars == 3
    assert job.slope == 1.0


@pytest.mark.parametrize("obs_code", [None, "", "   "])
def test_configured_obs_code_requires_non_empty_value(monkeypatch, obs_code):
    monkeypatch.setattr(
        web_app,
        "load_settings",
        lambda: SimpleNamespace(obs_code=obs_code),
    )

    with pytest.raises(HTTPException) as exc_info:
        web_app._configured_obs_code()

    assert exc_info.value.status_code == 400
    assert "obs_code in hikari.toml" in exc_info.value.detail


def test_check_star_cutout_returns_png(tmp_path):
    fits_path = tmp_path / "observation.fits"
    fits.PrimaryHDU(np.ones((160, 160), dtype=np.float32)).writeto(fits_path)
    observation = SimpleNamespace(
        file_name=str(fits_path),
        extra={"check_x": 80.0, "check_y": 80.0},
    )
    db = SimpleNamespace(get=lambda model, obs_id: observation)

    response = web_app.api_observation_check_cutout(1, db)

    assert response.media_type == "image/png"
    assert response.body.startswith(b"\x89PNG\r\n\x1a\n")


def test_check_star_cutout_reports_missing_coordinates():
    observation = SimpleNamespace(file_name="observation.fits", extra={})
    db = SimpleNamespace(get=lambda model, obs_id: observation)

    with pytest.raises(HTTPException) as exc_info:
        web_app.api_observation_check_cutout(1, db)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "No check-star coordinates available"


def test_annotated_image_returns_full_frame_png(tmp_path):
    fits_path = tmp_path / "observation.fits"
    fits.PrimaryHDU(np.ones((100, 120), dtype=np.float32)).writeto(fits_path)
    observation = SimpleNamespace(
        file_name=str(fits_path),
        extra={
            "chart_stars": [
                {"auid": "000-BCQ-837", "x": 30.0, "y": 40.0, "role": "check"},
                {"auid": "Target", "x": 70.0, "y": 60.0, "role": "target"},
            ]
        },
    )
    db = SimpleNamespace(get=lambda model, obs_id: observation)

    response = web_app.api_observation_annotated_image(1, db)

    assert response.media_type == "image/png"
    assert response.body.startswith(b"\x89PNG\r\n\x1a\n")


def test_annotated_image_reports_missing_star_positions():
    observation = SimpleNamespace(file_name="observation.fits", extra={})
    db = SimpleNamespace(get=lambda model, obs_id: observation)

    with pytest.raises(HTTPException) as exc_info:
        web_app.api_observation_annotated_image(1, db)

    assert exc_info.value.status_code == 404
    assert "reprocess this observation" in exc_info.value.detail


def test_accept_observation_clears_quality_failure():
    observation = SimpleNamespace(
        magnitude=14.4,
        status="failed",
        rejected=False,
        rejection_reason=None,
        error_message="No acceptable check star",
        extra={"quality_failed": True},
    )
    db = SimpleNamespace(
        get=lambda model, obs_id: observation,
        flush=lambda: None,
    )

    response = web_app.api_accept_observation(1, db)

    assert response["status"] == "accepted"
    assert observation.status == "success"
    assert observation.error_message is None
    assert observation.extra == {}


def test_accept_observation_does_not_clear_processing_failure():
    observation = SimpleNamespace(
        magnitude=None,
        status="failed",
        rejected=False,
        rejection_reason=None,
        error_message="Target not detected",
        extra={},
    )
    db = SimpleNamespace(
        get=lambda model, obs_id: observation,
        flush=lambda: None,
    )

    web_app.api_accept_observation(1, db)

    assert observation.status == "failed"
    assert observation.error_message == "Target not detected"
