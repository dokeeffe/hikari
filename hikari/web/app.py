"""FastAPI web dashboard for Hikari.

Provides a REST API consumed by the single-page HTML dashboard,
enabling monitoring of batch jobs and browsing observation history.
"""

from __future__ import annotations

import csv
import datetime
import math
import shutil
import threading
from contextlib import asynccontextmanager
from io import BytesIO, StringIO
from pathlib import Path
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from astropy.io import fits as astropy_fits
from astropy.visualization import simple_norm
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from hikari.config import HikariSettings, get_config_path, load_settings, save_settings
from hikari.core.catalog import download_standard_stars
from hikari.core.detection import detect_sources, match_standard_stars
from hikari.core.fits_reader import discover_fits_files, load_fits_data, read_fits_metadata
from hikari.core.models import (
    AavsoObservation,
    PhotometricFilter,
    StandardField,
)
from hikari.core.runner import run_directory
from hikari.core.transformation import (
    _fit_transformation,
    create_combined_field_stack,
    determine_transformation,
    load_standard_fields,
)
from hikari.output.aavso import format_aavso_csv
from hikari.output.database import (
    ObservationORM,
    RunORM,
    TransformationJobORM,
    TransformationStarORM,
    clear_all_data,
    create_run,
    get_job,
    get_run,
    get_session,
    init_db,
    list_jobs,
    list_observations,
    list_observations_for_run,
    list_runs,
    update_run,
)

# ---------------------------------------------------------------------------
# FastAPI app with lifespan (initialise DB on startup)
# ---------------------------------------------------------------------------

_settings = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _settings
    _settings = load_settings()
    init_db(_settings.database_url)
    logger.info("Hikari dashboard started — DB: {}", _settings.database_url)
    yield


app = FastAPI(
    title="Hikari Dashboard",
    description="Variable star photometry batch monitoring",
    version="0.1.0",
    lifespan=lifespan,
)

STATIC_DIR = Path(__file__).parent / "static"

# Serve the SPA at /
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/api/settings")
def api_get_settings():
    """Return the active configuration values and file path."""
    settings = load_settings()
    return {
        "config_path": str(get_config_path()),
        "settings": settings.model_dump(mode="json"),
    }


@app.put("/api/settings")
def api_save_settings(payload: HikariSettings):
    """Validate and save dashboard settings to the active hikari.toml."""
    config_path = save_settings(payload)
    logger.info("Settings saved to {}", config_path)
    return {
        "status": "saved",
        "config_path": str(config_path),
        "settings": payload.model_dump(mode="json"),
    }


def _configured_obs_code() -> str:
    """Return the observer code from the active config file or raise a UI-visible error."""
    obs_code = load_settings().obs_code
    if obs_code is None or not obs_code.strip():
        raise HTTPException(
            status_code=400,
            detail="AAVSO observer code is missing. Set a non-empty obs_code in hikari.toml.",
        )
    return obs_code.strip()


def _standard_fields() -> list[StandardField]:
    xml_path = Path(__file__).resolve().parents[2] / "docs" / "standard-fields.xml"
    return load_standard_fields(xml_path)


def _standard_field(name: str) -> StandardField:
    for field in _standard_fields():
        if field.name == name:
            return field
    raise HTTPException(status_code=404, detail=f"Standard field not found: {name}")


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


# ---------------------------------------------------------------------------
# Pydantic response schemas
# ---------------------------------------------------------------------------

class JobSummary(BaseModel):
    id: int
    object_name: str
    filter: str
    status: str
    created_at: datetime.datetime
    completed_at: Optional[datetime.datetime]
    n_observations: int
    n_failed: int
    n_rejected: int = 0
    chart_id: Optional[str]
    aavso_csv_path: Optional[str]

    model_config = {"from_attributes": True}


class ObservationSummary(BaseModel):
    id: int
    job_id: int
    file_name: str
    star_name: str
    julian_date: float
    magnitude: Optional[float]
    magnitude_error: Optional[float]
    filter: str
    airmass: Optional[float]
    fit_rms: Optional[float]
    n_ensemble_stars: Optional[int]
    check_star_auid: Optional[str]
    check_star_magnitude: Optional[float]
    check_star_published_magnitude: Optional[float] = None
    status: str
    rejected: bool
    rejection_reason: Optional[str]
    error_message: Optional[str] = None
    extra: Optional[dict] = None

    model_config = {"from_attributes": True}


class RunJobSummary(BaseModel):
    id: int
    object_name: str
    filter: str
    status: str
    n_observations: int
    n_failed: int

    model_config = {"from_attributes": True}


class RunSummary(BaseModel):
    id: int
    source_path: str
    status: str
    created_at: datetime.datetime
    completed_at: Optional[datetime.datetime]
    progress: Optional[dict]
    n_jobs: int
    n_observations: int
    notes: Optional[str] = None

    model_config = {"from_attributes": True}


class CreateRunRequest(BaseModel):
    source_path: str


class TransformationPreviewRequest(BaseModel):
    source_path: str
    field_name: str


class TransformationJobRequest(BaseModel):
    source_path: str
    field_name: str
    source_snr: Optional[float] = Field(default=None, gt=0)


class TransformationStarSummary(BaseModel):
    auid: str
    published_b: float
    published_v: float
    instrumental_b: Optional[float]
    instrumental_v: Optional[float]
    b_exposure: Optional[float]
    v_exposure: Optional[float]
    b_saturated: bool
    v_saturated: bool
    included: bool
    excluded: bool
    x: Optional[float]
    y: Optional[float]
    error: Optional[str]

    model_config = {"from_attributes": True}


class TransformationJobSummary(BaseModel):
    id: int
    field_id: str
    field_name: str
    source_path: str
    status: str
    created_at: datetime.datetime
    completed_at: Optional[datetime.datetime]
    n_stars: int
    error_message: Optional[str]

    model_config = {"from_attributes": True}


class TransformationJobDetail(TransformationJobSummary):
    slope: Optional[float]
    intercept: Optional[float]
    r_squared: Optional[float]
    residual_rms: Optional[float]
    slope_uncertainty: Optional[float]
    intercept_uncertainty: Optional[float]
    warnings: list[str]
    stars: list[TransformationStarSummary]


class StarExclusionRequest(BaseModel):
    excluded: bool


class TransformationJobListItem(TransformationJobSummary):
    pass


def get_db():
    with get_session() as session:
        yield session


# ---------------------------------------------------------------------------
# Transformation endpoints
# ---------------------------------------------------------------------------

@app.get("/api/transformation/fields")
def api_transformation_fields():
    """List AAVSO standard fields from the bundled XML."""
    return [field.model_dump(mode="json") for field in _standard_fields()]


@app.post("/api/transformation/preview")
def api_transformation_preview(payload: TransformationPreviewRequest):
    """Validate files and return proposed object/filter/exposure groups."""
    source_path = str(Path(payload.source_path.strip()).expanduser())
    try:
        files = discover_fits_files(source_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    groups: dict[tuple[str, PhotometricFilter, float], list[Path]] = {}
    invalid: list[dict[str, str]] = []
    for file_path in files:
        try:
            metadata = read_fits_metadata(file_path)
            key = (metadata.object_name, metadata.filter, metadata.exposure_time)
            groups.setdefault(key, []).append(file_path)
        except Exception as exc:
            invalid.append({"file": str(file_path), "error": str(exc)})

    field = _standard_field(payload.field_name)
    summaries = [
        {
            "object_name": object_name,
            "filter": filter_band.value,
            "exposure_time": exposure,
            "file_count": len(group),
            "files": [str(path) for path in group],
            "selected": object_name == field.name
            and filter_band in (PhotometricFilter.B, PhotometricFilter.V),
        }
        for (object_name, filter_band, exposure), group in sorted(
            groups.items(), key=lambda item: item[0]
        )
    ]
    return {
        "field": field.model_dump(mode="json"),
        "groups": summaries,
        "invalid_headers": invalid,
    }


def _process_transformation_job(
    job_id: int,
    field_name: str,
    source_path: str,
    source_snr: float,
) -> None:
    """Background worker that determines coefficients and persists results."""
    try:
        settings = load_settings()
        field = _standard_field(field_name)
        files = discover_fits_files(source_path)
        result = determine_transformation(
            field,
            files,
            linear_limit=settings.linear_limit,
            aperture_radius=settings.aperture_radius,
            sky_inner_radius=settings.sky_inner_radius,
            sky_outer_radius=settings.sky_outer_radius,
            fwhm=settings.fwhm,
            source_snr=source_snr,
            cache_dir=settings.resolved_cache_dir,
            output_dir=settings.output_dir,
        )
        with get_session() as db:
            job = db.get(TransformationJobORM, job_id)
            if job is None:
                return
            job.status = "complete"
            job.completed_at = datetime.datetime.utcnow()
            job.slope = result.fit.slope
            job.intercept = result.fit.intercept
            job.r_squared = result.fit.r_squared
            job.residual_rms = result.fit.residual_rms
            job.n_stars = result.fit.n_stars
            job.slope_uncertainty = result.fit.slope_uncertainty
            job.intercept_uncertainty = result.fit.intercept_uncertainty
            job.warnings = result.warnings
            job.stack_paths = [str(path) for path in result.stack_paths]
            job.combined_stack_path = (
                str(result.combined_stack_path)
                if result.combined_stack_path is not None
                else None
            )
            for star in result.stars:
                db.add(
                    TransformationStarORM(
                        job_id=job.id,
                        auid=star.auid,
                        published_b=star.published_b,
                        published_v=star.published_v,
                        instrumental_b=star.instrumental_b,
                        instrumental_v=star.instrumental_v,
                        b_exposure=star.b_exposure,
                        v_exposure=star.v_exposure,
                        b_saturated=star.b_saturated,
                        v_saturated=star.v_saturated,
                        included=star.included,
                        excluded=star.excluded,
                        x=star.x,
                        y=star.y,
                        error=star.error,
                    )
                )
    except Exception as exc:
        logger.exception("Transformation job {} failed", job_id)
        with get_session() as db:
            job = db.get(TransformationJobORM, job_id)
            if job is not None:
                job.status = "failed"
                job.completed_at = datetime.datetime.utcnow()
                job.error_message = str(exc)


@app.post("/api/transformation/jobs", response_model=TransformationJobSummary)
def api_create_transformation_job(
    payload: TransformationJobRequest,
    db: Session = Depends(get_db),
):
    """Create and start a standard-field transformation job."""
    field = _standard_field(payload.field_name)
    source_path = str(Path(payload.source_path.strip()).expanduser())
    if not Path(source_path).exists():
        raise HTTPException(status_code=400, detail=f"Path does not exist: {source_path}")

    settings = load_settings()
    source_snr = (
        payload.source_snr
        if payload.source_snr is not None
        else settings.source_snr
    )
    job_settings = settings.model_dump(mode="json")
    job_settings["source_snr"] = source_snr
    job = TransformationJobORM(
        field_id=field.field_id,
        field_name=field.name,
        source_path=source_path,
        status="pending",
        settings=job_settings,
    )
    db.add(job)
    db.flush()
    job_id = job.id

    thread = threading.Thread(
        target=_process_transformation_job,
        args=(job_id, field.name, source_path, source_snr),
        daemon=True,
        name=f"hikari-transformation-{job_id}",
    )
    thread.start()
    return TransformationJobSummary(
        id=job.id,
        field_id=job.field_id,
        field_name=job.field_name,
        source_path=job.source_path,
        status=job.status,
        created_at=job.created_at,
        completed_at=job.completed_at,
        n_stars=0,
        error_message=job.error_message,
    )


@app.get("/api/transformation/jobs", response_model=list[TransformationJobListItem])
def api_list_transformation_jobs(
    limit: int = 50,
    db: Session = Depends(get_db),
):
    """List recent transformation jobs."""
    jobs = (
        db.query(TransformationJobORM)
        .order_by(TransformationJobORM.created_at.desc())
        .limit(limit)
        .all()
    )
    return [
        TransformationJobListItem(
            id=job.id,
            field_id=job.field_id,
            field_name=job.field_name,
            source_path=job.source_path,
            status=job.status,
            created_at=job.created_at,
            completed_at=job.completed_at,
            n_stars=job.n_stars or 0,
            error_message=job.error_message,
        )
        for job in jobs
    ]


@app.get("/api/transformation/jobs/{job_id}", response_model=TransformationJobDetail)
def api_get_transformation_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    return TransformationJobDetail(
        id=job.id,
        field_id=job.field_id,
        field_name=job.field_name,
        source_path=job.source_path,
        status=job.status,
        created_at=job.created_at,
        completed_at=job.completed_at,
        n_stars=job.n_stars or 0,
        error_message=job.error_message,
        slope=job.slope,
        intercept=job.intercept,
        r_squared=job.r_squared,
        residual_rms=job.residual_rms,
        slope_uncertainty=job.slope_uncertainty,
        intercept_uncertainty=job.intercept_uncertainty,
        warnings=job.warnings or [],
        stars=[TransformationStarSummary.model_validate(star) for star in job.stars],
    )


@app.get("/api/transformation/jobs/{job_id}/plot")
def api_transformation_plot(job_id: int, db: Session = Depends(get_db)):
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    if job.status != "complete":
        raise HTTPException(status_code=409, detail=f"Transformation job is {job.status}")
    _ensure_transformation_positions(job, db)
    points = []
    for star in job.stars:
        if not star.included:
            continue
        points.append(
            {
                "auid": star.auid,
                "x": star.published_b - star.published_v,
                "y": (star.instrumental_b or 0.0) - (star.instrumental_v or 0.0),
                "x_pixel": star.x,
                "y_pixel": star.y,
                "excluded": star.excluded,
                "published_b": star.published_b,
                "published_v": star.published_v,
                "instrumental_b": star.instrumental_b,
                "instrumental_v": star.instrumental_v,
                "b_exposure": star.b_exposure,
                "v_exposure": star.v_exposure,
            }
        )
    return {
        "fit": {
            "slope": job.slope,
            "intercept": job.intercept,
            "r_squared": job.r_squared,
            "residual_rms": job.residual_rms,
            "n_stars": job.n_stars,
            "slope_uncertainty": job.slope_uncertainty,
            "intercept_uncertainty": job.intercept_uncertainty,
        },
        "points": points,
    }


@app.get(
    "/api/transformation/jobs/{job_id}/tg-export",
    response_class=PlainTextResponse,
)
def api_transformation_tg_export(job_id: int, db: Session = Depends(get_db)):
    """Return active B/V instrumental magnitudes in TG/AIP4WIN format."""
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    if job.status != "complete":
        raise HTTPException(status_code=409, detail=f"Transformation job is {job.status}")

    field = _standard_field(job.field_name)
    standard_auids = {
        star.auid for star in download_standard_stars(field)
    }
    rows: list[tuple[str, float, float]] = []
    for star in job.stars:
        b_magnitude = star.instrumental_b
        v_magnitude = star.instrumental_v
        if (
            not star.included
            or star.excluded
            or star.auid not in standard_auids
            or b_magnitude is None
            or v_magnitude is None
        ):
            continue
        rows.append((star.auid, b_magnitude, v_magnitude))
    rows.sort(key=lambda row: row[0])
    if not rows:
        raise HTTPException(
            status_code=400,
            detail=(
                "No active measurements match the AAVSO standard-field reference list. "
                "Rerun this transformation before exporting."
            ),
        )

    output = StringIO(newline="")
    writer = csv.writer(output, delimiter=";", lineterminator="\n")
    writer.writerow(
        (f"Target name = {field.name} at RA={field.ra} DEC={field.dec}",)
    )
    writer.writerow(("Filt", "B", "V"))
    writer.writerows(
        (auid, f"{b_magnitude:.6f}", f"{v_magnitude:.6f}")
        for auid, b_magnitude, v_magnitude in rows
    )
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="hikari-transform-{job_id}-tg.csv"'
        },
    )


def _ensure_transformation_positions(job: TransformationJobORM, db: Session) -> None:
    """Populate pixel coordinates for older jobs that lack them."""
    if all(star.x is not None and star.y is not None for star in job.stars):
        return
    settings = load_settings()
    field = _standard_field(job.field_name)
    stack_path = Path(job.combined_stack_path) if job.combined_stack_path else None
    if stack_path is None or not stack_path.exists():
        files = discover_fits_files(job.source_path)
        _, stack_path = create_combined_field_stack(field, files, settings.output_dir)
        job.combined_stack_path = str(stack_path)
    data, wcs, _ = load_fits_data(stack_path)
    standard_stars = download_standard_stars(
        field,
        cache_dir=settings.resolved_cache_dir,
    )
    sources = detect_sources(data, fwhm=settings.fwhm, source_snr=settings.source_snr)
    matched = match_standard_stars(sources, wcs, standard_stars)
    positions = {star.auid: (star.x, star.y) for star in matched}
    for star in job.stars:
        if star.auid in positions:
            star.x, star.y = positions[star.auid]
    db.flush()


@app.patch("/api/transformation/jobs/{job_id}/stars/{auid}")
def api_set_transformation_star_exclusion(
    job_id: int,
    auid: str,
    payload: StarExclusionRequest,
    db: Session = Depends(get_db),
):
    """Exclude or reinclude a star without regenerating the fit."""
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    star = next((item for item in job.stars if item.auid == auid), None)
    if star is None:
        raise HTTPException(status_code=404, detail="Transformation star not found")
    star.excluded = payload.excluded
    db.flush()
    return {"status": "updated", "auid": auid, "excluded": star.excluded}


@app.post("/api/transformation/jobs/{job_id}/regenerate")
def api_regenerate_transformation(job_id: int, db: Session = Depends(get_db)):
    """Refit from usable stars that are not currently excluded."""
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    usable = [
        star
        for star in job.stars
        if star.included
        and not star.excluded
        and star.instrumental_b is not None
        and star.instrumental_v is not None
    ]
    if len(usable) < 3:
        raise HTTPException(
            status_code=400,
            detail="At least 3 usable, non-excluded stars are required",
        )
    try:
        fit = _fit_transformation(
            [star.published_b - star.published_v for star in usable],
            [
                (star.instrumental_b or 0.0) - (star.instrumental_v or 0.0)
                for star in usable
            ],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    job.slope = fit.slope
    job.intercept = fit.intercept
    job.r_squared = fit.r_squared
    job.residual_rms = fit.residual_rms
    job.n_stars = fit.n_stars
    job.slope_uncertainty = fit.slope_uncertainty
    job.intercept_uncertainty = fit.intercept_uncertainty
    db.flush()
    return {"status": "regenerated", "n_stars": fit.n_stars}


@app.post("/api/transformation/jobs/{job_id}/save-coefficients")
def api_save_transformation_coefficients(
    job_id: int, db: Session = Depends(get_db)
) -> dict[str, object]:
    """Save the transformation coefficients without changing the apply toggle."""
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    if job.status != "complete":
        raise HTTPException(
            status_code=409,
            detail=f"Transformation job is {job.status}; wait for it to complete",
        )

    usable: list[tuple[TransformationStarORM, float, float]] = []
    for star in job.stars:
        instrumental_b = star.instrumental_b
        instrumental_v = star.instrumental_v
        if (
            star.included
            and not star.excluded
            and instrumental_b is not None
            and instrumental_v is not None
        ):
            usable.append((star, instrumental_b, instrumental_v))

    colors = [star.published_b - star.published_v for star, _, _ in usable]
    if len(usable) < 3 or len(set(colors)) < 2:
        raise HTTPException(
            status_code=400,
            detail="At least 3 usable, non-excluded stars with different B−V values are required",
        )

    try:
        tv_fit = _fit_transformation(
            colors,
            [
                star.published_v - instrumental_v
                for star, _, instrumental_v in usable
            ],
        )
        tb_fit = _fit_transformation(
            colors,
            [
                star.published_b - instrumental_b
                for star, instrumental_b, _ in usable
            ],
        )
        tbv_fit = _fit_transformation(
            colors,
            [
                instrumental_b - instrumental_v
                for _, instrumental_b, instrumental_v in usable
            ],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not math.isfinite(tbv_fit.slope) or tbv_fit.slope == 0:
        raise HTTPException(
            status_code=400,
            detail="Tbv cannot be calculated from a zero or non-finite instrumental b−v fit slope",
        )
    try:
        tbv_coefficient = 1.0 / tbv_fit.slope
    except OverflowError as exc:
        raise HTTPException(
            status_code=400,
            detail="Tbv cannot be calculated from the instrumental b−v fit slope",
        ) from exc
    if not math.isfinite(tbv_coefficient):
        raise HTTPException(
            status_code=400,
            detail="Tbv cannot be calculated from the instrumental b−v fit slope",
        )

    coefficients = {
        "tv_bv": round(tv_fit.slope, 3),
        "tb_bv": round(tb_fit.slope, 3),
        "tbv": round(tbv_coefficient, 3),
    }
    settings = load_settings()
    updated_settings = settings.model_copy(
        update=coefficients
    )
    config_path = save_settings(updated_settings)
    logger.info("Saved transformation coefficients from job {} to {}", job_id, config_path)
    return {
        "status": "saved",
        "config_path": str(config_path),
        "coefficients": coefficients,
    }


@app.get("/api/transformation/jobs/{job_id}/image")
def api_transformation_image(job_id: int, db: Session = Depends(get_db)):
    """Render the persisted combined field stack as a PNG."""
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    stack_path = Path(job.combined_stack_path) if job.combined_stack_path else None
    if stack_path is None or not stack_path.exists():
        settings = load_settings()
        field = _standard_field(job.field_name)
        files = discover_fits_files(job.source_path)
        _, stack_path = create_combined_field_stack(
            field,
            files,
            settings.output_dir,
        )
        job.combined_stack_path = str(stack_path)
        db.flush()

    with astropy_fits.open(stack_path) as hdul:
        data = hdul[0].data.astype(float)
    if data.ndim != 2:
        raise HTTPException(status_code=422, detail="Combined stack is not a 2-D image")

    height, width = data.shape
    fig = plt.figure(figsize=(width / 100, height / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.imshow(
        data,
        norm=simple_norm(data, stretch="sqrt", percent=99.5),
        cmap="gray",
        origin="lower",
    )
    ax.axis("off")
    buf = BytesIO()
    try:
        fig.savefig(buf, format="png", dpi=100)
    finally:
        plt.close(fig)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="image/png")


@app.delete("/api/transformation/jobs/{job_id}")
def api_delete_transformation_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(TransformationJobORM, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Transformation job not found")
    stack_paths = list(job.stack_paths or [])
    if job.combined_stack_path:
        stack_paths.append(job.combined_stack_path)
    for stack_path in stack_paths:
        path = Path(stack_path)
        if path.exists():
            path.unlink()
    db.delete(job)
    db.flush()
    return {"status": "deleted", "job_id": job_id}


# ---------------------------------------------------------------------------
# Run endpoints
# ---------------------------------------------------------------------------

def _run_background(run_id: int, source_path: str) -> None:
    """Background thread: process a directory and update run progress in DB."""
    try:
        settings = load_settings()
        total_groups = 0

        def on_group_start(label: str, idx: int, total: int) -> None:
            nonlocal total_groups
            total_groups = total
            with get_session() as db:
                run = db.get(RunORM, run_id)
                if run is None:
                    return
                prog = dict(run.progress or {})
                prog["total"] = total
                prog["completed"] = idx
                prog["current_group"] = label
                run.progress = prog

        result = run_directory(
            source_path=source_path,
            settings=settings,
            run_id=run_id,
            on_group_start=on_group_start,
        )

        # Build final progress summary
        groups_summary = {}
        for g in result.groups:
            groups_summary[f"{g.object_name}/{g.filter}"] = {
                "n_succeeded": g.n_succeeded,
                "n_failed": g.n_failed,
                "error": g.error,
            }

        with get_session() as db:
            update_run(
                db,
                run_id,
                status="complete",
                completed_at=datetime.datetime.utcnow(),
                progress={
                    "total": len(result.groups),
                    "completed": len(result.groups),
                    "current_group": None,
                    "groups": groups_summary,
                },
            )
    except Exception as exc:
        logger.exception("Run {} failed: {}", run_id, exc)
        with get_session() as db:
            update_run(db, run_id, status="failed", completed_at=datetime.datetime.utcnow())


@app.post("/api/runs", response_model=RunSummary)
def api_create_run(payload: CreateRunRequest, db: Session = Depends(get_db)):
    """Create a new processing run and start it in the background."""
    source_path = str(Path(payload.source_path.strip()).expanduser())
    if not Path(source_path).exists():
        raise HTTPException(status_code=400, detail=f"Path does not exist: {source_path}")

    run = create_run(db, source_path=source_path)
    run_id = run.id

    t = threading.Thread(
        target=_run_background,
        args=(run_id, source_path),
        daemon=True,
        name=f"hikari-run-{run_id}",
    )
    t.start()

    return RunSummary(
        id=run.id,
        source_path=run.source_path,
        status=run.status,
        created_at=run.created_at,
        completed_at=run.completed_at,
        progress=run.progress,
        n_jobs=0,
        n_observations=0,
    )


@app.get("/api/runs", response_model=list[RunSummary])
def api_list_runs(limit: int = 50, db: Session = Depends(get_db)):
    """List recent processing runs."""
    runs = list_runs(db, limit=limit)
    result = []
    for run in runs:
        jobs = run.jobs
        n_obs = sum(
            sum(1 for o in j.observations if o.status == "success" and not o.rejected)
            for j in jobs
        )
        result.append(RunSummary(
            id=run.id,
            source_path=run.source_path,
            status=run.status,
            created_at=run.created_at,
            completed_at=run.completed_at,
            progress=run.progress,
            n_jobs=len(jobs),
            n_observations=n_obs,
            notes=run.notes,
        ))
    return result


@app.get("/api/runs/{run_id}", response_model=RunSummary)
def api_get_run(run_id: int, db: Session = Depends(get_db)):
    """Get a single run with its progress and job summaries."""
    run = get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    jobs = run.jobs
    n_obs = sum(
        sum(1 for o in j.observations if o.status == "success" and not o.rejected)
        for j in jobs
    )
    return RunSummary(
        id=run.id,
        source_path=run.source_path,
        status=run.status,
        created_at=run.created_at,
        completed_at=run.completed_at,
        progress=run.progress,
        n_jobs=len(jobs),
        n_observations=n_obs,
        notes=run.notes,
    )


@app.get("/api/runs/{run_id}/jobs", response_model=list[JobSummary])
def api_run_jobs(run_id: int, db: Session = Depends(get_db)):
    """List all batch jobs belonging to a run."""
    run = get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    summaries = []
    for job in run.jobs:
        obs = job.observations
        n_ok = sum(1 for o in obs if o.status == "success" and not o.rejected)
        n_fail = sum(1 for o in obs if o.status == "failed")
        n_rejected = sum(1 for o in obs if o.status == "success" and o.rejected)
        summaries.append(JobSummary(
            id=job.id,
            object_name=job.object_name,
            filter=job.filter,
            status=job.status,
            created_at=job.created_at,
            completed_at=job.completed_at,
            n_observations=n_ok,
            n_failed=n_fail,
            n_rejected=n_rejected,
            chart_id=job.chart_id,
            aavso_csv_path=job.aavso_csv_path,
        ))
    return summaries


class PatchRunRequest(BaseModel):
    notes: str


@app.patch("/api/runs/{run_id}")
def api_patch_run(run_id: int, payload: PatchRunRequest, db: Session = Depends(get_db)):
    """Update mutable fields on a run (currently: notes)."""
    run = update_run(db, run_id, notes=payload.notes)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    return {"status": "ok"}


@app.delete("/api/runs/{run_id}")
def api_delete_run(run_id: int, db: Session = Depends(get_db)):
    """Delete a run and all its jobs and observations."""
    run = get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    for job in run.jobs:
        db.query(ObservationORM).filter(ObservationORM.job_id == job.id).delete()
        db.delete(job)
    db.delete(run)
    db.flush()
    return {"status": "deleted", "run_id": run_id}


@app.get("/api/runs/{run_id}/aavso-csv", response_class=PlainTextResponse)
def api_run_aavso_csv(run_id: int, db: Session = Depends(get_db)):
    """Return a combined AAVSO CSV for all accepted observations in a run."""
    run = get_run(db, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")

    all_obs = list_observations_for_run(db, run_id)
    accepted = [o for o in all_obs if o.status == "success" and not o.rejected]

    obs_code = _configured_obs_code()

    # Need chart_id per-job; build a lookup
    job_chart: dict[int, str] = {j.id: (j.chart_id or "") for j in run.jobs}

    aavso_obs = [
        AavsoObservation(
            name=o.star_name,
            date=o.julian_date,
            magnitude=o.magnitude or 0.0,
            magnitude_error=o.magnitude_error or 0.0,
            filter=PhotometricFilter(o.filter),
            kname=o.check_star_auid,
            kmag=o.check_star_magnitude,
            airmass=o.airmass,
            chart=job_chart.get(o.job_id, ""),
        )
        for o in accepted
    ]
    return format_aavso_csv(aavso_obs, obs_code=obs_code)


# ---------------------------------------------------------------------------
# Jobs endpoints
# ---------------------------------------------------------------------------

@app.get("/api/jobs", response_model=list[JobSummary])
def api_list_jobs(limit: int = 50, db: Session = Depends(get_db)):
    """List recent batch jobs."""
    jobs = list_jobs(db, limit=limit)
    summaries = []
    for job in jobs:
        obs = job.observations
        n_ok = sum(1 for o in obs if o.status == "success" and not o.rejected)
        n_fail = sum(1 for o in obs if o.status == "failed")
        n_rejected = sum(1 for o in obs if o.status == "success" and o.rejected)
        summaries.append(
            JobSummary(
                id=job.id,
                object_name=job.object_name,
                filter=job.filter,
                status=job.status,
                created_at=job.created_at,
                completed_at=job.completed_at,
                n_observations=n_ok,
                n_failed=n_fail,
                n_rejected=n_rejected,
                chart_id=job.chart_id,
                aavso_csv_path=job.aavso_csv_path,
            )
        )
    return summaries


@app.get("/api/jobs/{job_id}", response_model=JobSummary)
def api_get_job(job_id: int, db: Session = Depends(get_db)):
    job = get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    obs = job.observations
    return JobSummary(
        id=job.id,
        object_name=job.object_name,
        filter=job.filter,
        status=job.status,
        created_at=job.created_at,
        completed_at=job.completed_at,
        n_observations=sum(1 for o in obs if o.status == "success" and not o.rejected),
        n_failed=sum(1 for o in obs if o.status == "failed"),
        n_rejected=sum(1 for o in obs if o.status == "success" and o.rejected),
        chart_id=job.chart_id,
        aavso_csv_path=job.aavso_csv_path,
    )


@app.get("/api/jobs/{job_id}/observations", response_model=list[ObservationSummary])
def api_job_observations(job_id: int, db: Session = Depends(get_db)):
    """List all observations for a job."""
    job = get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    obs = list_observations(db, job_id=job_id)
    return [ObservationSummary.model_validate(o) for o in obs]


# ---------------------------------------------------------------------------
# Observations endpoints
# ---------------------------------------------------------------------------

@app.get("/api/observations", response_model=list[ObservationSummary])
def api_list_observations(
    star_name: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
):
    """Query observations across all jobs, optionally filtered by star name."""
    obs = list_observations(db, star_name=star_name, limit=limit)
    return [ObservationSummary.model_validate(o) for o in obs]


class RejectPayload(BaseModel):
    reason: str = ""


@app.post("/api/observations/{obs_id}/reject")
def api_reject_observation(
    obs_id: int,
    payload: RejectPayload,
    db: Session = Depends(get_db),
):
    """Mark an observation as rejected (user quality check)."""
    obs = db.get(ObservationORM, obs_id)
    if not obs:
        raise HTTPException(status_code=404, detail="Observation not found")
    obs.rejected = True
    obs.rejection_reason = payload.reason
    db.flush()
    return {"status": "rejected", "id": obs_id}


@app.post("/api/observations/{obs_id}/accept")
def api_accept_observation(obs_id: int, db: Session = Depends(get_db)):
    """Un-reject a previously rejected observation."""
    obs = db.get(ObservationORM, obs_id)
    if not obs:
        raise HTTPException(status_code=404, detail="Observation not found")
    obs.rejected = False
    obs.rejection_reason = None
    extra = dict(obs.extra or {})
    if obs.magnitude is not None and extra.pop("quality_failed", False):
        obs.status = "success"
        obs.error_message = None
        obs.extra = extra
    db.flush()
    return {"status": "accepted", "id": obs_id}


@app.get("/api/observations/{obs_id}/cutout")
def api_observation_cutout(obs_id: int, db: Session = Depends(get_db)):
    """Return a 120×120 px PNG cutout of the target star from the FITS file."""
    return _observation_cutout_response(
        obs_id,
        db,
        x_key="target_x",
        y_key="target_y",
        missing_coordinates_detail="No target coordinates available",
    )


@app.get("/api/observations/{obs_id}/check-cutout")
def api_observation_check_cutout(obs_id: int, db: Session = Depends(get_db)):
    """Return a 120×120 px PNG cutout of the check star from the FITS file."""
    return _observation_cutout_response(
        obs_id,
        db,
        x_key="check_x",
        y_key="check_y",
        missing_coordinates_detail="No check-star coordinates available",
    )


def _observation_cutout_response(
    obs_id: int,
    db: Session,
    x_key: str,
    y_key: str,
    missing_coordinates_detail: str,
) -> Response:
    obs = db.get(ObservationORM, obs_id)
    if not obs:
        raise HTTPException(status_code=404, detail="Observation not found")
    extra = obs.extra or {}
    x = extra.get(x_key)
    y = extra.get(y_key)
    if x is None or y is None:
        raise HTTPException(status_code=404, detail=missing_coordinates_detail)
    fits_path = Path(obs.file_name)
    if not fits_path.exists():
        raise HTTPException(status_code=404, detail="FITS file not found")

    with astropy_fits.open(str(fits_path)) as hdul:
        data = hdul[0].data.astype(float)

    half = 60
    ix, iy = int(round(x)), int(round(y))
    ny, nx = data.shape
    x0, x1 = max(0, ix - half), min(nx, ix + half)
    y0, y1 = max(0, iy - half), min(ny, iy + half)
    cutout = data[y0:y1, x0:x1]

    norm = simple_norm(cutout, stretch="sqrt")
    fig, ax = plt.subplots(figsize=(3, 3), dpi=40)
    ax.imshow(cutout, norm=norm, cmap="gray", origin="lower")
    ax.axis("off")
    fig.tight_layout(pad=0)

    buf = BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", pad_inches=0)
    plt.close(fig)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="image/png")


@app.get("/api/observations/{obs_id}/annotated-image")
def api_observation_annotated_image(obs_id: int, db: Session = Depends(get_db)):
    """Return a full-frame PNG annotated with matched comparison and target stars."""
    obs = db.get(ObservationORM, obs_id)
    if not obs:
        raise HTTPException(status_code=404, detail="Observation not found")
    chart_stars = (obs.extra or {}).get("chart_stars")
    if not isinstance(chart_stars, list) or not chart_stars:
        raise HTTPException(
            status_code=404,
            detail="No matched star positions available; reprocess this observation",
        )
    if any(
        not isinstance(star, dict)
        or not {"auid", "x", "y", "role"} <= star.keys()
        or star["role"] not in {"comparison", "ensemble", "check", "target"}
        for star in chart_stars
    ):
        raise HTTPException(status_code=422, detail="Invalid matched star positions")

    fits_path = Path(obs.file_name)
    if not fits_path.exists():
        raise HTTPException(status_code=404, detail="FITS file not found")

    with astropy_fits.open(str(fits_path)) as hdul:
        data = hdul[0].data.astype(float)
    if data.ndim != 2:
        raise HTTPException(status_code=422, detail="FITS image is not a 2-D frame")

    styles = {
        "comparison": {"color": "#f0f0f0", "marker": "o", "label": "Comparison"},
        "ensemble": {"color": "#58a6ff", "marker": "o", "label": "Ensemble"},
        "check": {"color": "#e3b341", "marker": "*", "label": "Check star"},
        "target": {"color": "#f85149", "marker": "x", "label": "Target"},
    }

    fig, ax = plt.subplots(figsize=(12, 9), dpi=120)
    try:
        ax.imshow(
            data,
            norm=simple_norm(data, stretch="sqrt", percent=99.5),
            cmap="gray",
            origin="lower",
        )
        for role, style in styles.items():
            stars = [star for star in chart_stars if star["role"] == role]
            if not stars:
                continue
            ax.scatter(
                [star["x"] for star in stars],
                [star["y"] for star in stars],
                color=style["color"],
                marker=style["marker"],
                s=110 if role in {"check", "target"} else 65,
                linewidths=1.5,
                label=style["label"],
            )
            for star in stars:
                label = "Target" if role == "target" else str(star["auid"])[-3:]
                if role == "check":
                    edge_distance = min(
                        star["x"],
                        star["y"],
                        data.shape[1] - 1 - star["x"],
                        data.shape[0] - 1 - star["y"],
                    )
                    label = f"{label} · {edge_distance:.0f}px to edge"
                ax.annotate(
                    label,
                    (star["x"], star["y"]),
                    xytext=(5, 5),
                    textcoords="offset points",
                    color=style["color"],
                    fontsize=8,
                    bbox={"facecolor": "#0d1117", "alpha": 0.7, "edgecolor": "none", "pad": 1},
                )

        ax.set_xlim(-0.5, data.shape[1] - 0.5)
        ax.set_ylim(-0.5, data.shape[0] - 0.5)
        ax.set_xlabel("Image X (pixels)")
        ax.set_ylabel("Image Y (pixels)")
        ax.legend(loc="upper right")
        fig.tight_layout()

        buf = BytesIO()
        fig.savefig(buf, format="png", bbox_inches="tight", pad_inches=0.1)
    finally:
        plt.close(fig)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="image/png")


# ---------------------------------------------------------------------------
# AAVSO CSV download
# ---------------------------------------------------------------------------

@app.get("/api/jobs/{job_id}/aavso-csv", response_class=PlainTextResponse)
def api_aavso_csv(job_id: int, db: Session = Depends(get_db)):
    """Return the AAVSO CSV text for the given job (accepted observations only)."""
    job = get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    obs_rows = [
        o for o in list_observations(db, job_id=job_id)
        if o.status == "success" and not o.rejected
    ]
    aavso_obs = [
        AavsoObservation(
            name=o.star_name,
            date=o.julian_date,
            magnitude=o.magnitude or 0.0,
            magnitude_error=o.magnitude_error or 0.0,
            filter=PhotometricFilter(o.filter),
            kname=o.check_star_auid,
            kmag=o.check_star_magnitude,
            airmass=o.airmass,
            chart=job.chart_id or "",
        )
        for o in obs_rows
    ]
    return format_aavso_csv(aavso_obs, obs_code=_configured_obs_code())


# ---------------------------------------------------------------------------
# Data management
# ---------------------------------------------------------------------------

@app.delete("/api/data")
def api_clear_all_data(db: Session = Depends(get_db)):
    """Delete all batch jobs and observations from the database."""
    n_jobs = clear_all_data(db)
    return {"status": "cleared", "jobs_deleted": n_jobs}


@app.delete("/api/cache")
def api_clear_cache():
    """Delete all on-disk API response caches (Simbad, AAVSO VSP)."""
    cache_dir = load_settings().resolved_cache_dir
    deleted = 0
    if cache_dir.exists():
        for entry in cache_dir.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry)
                deleted += 1
            else:
                entry.unlink()
                deleted += 1
    logger.info("Cache cleared: {} entries removed from {}", deleted, cache_dir)
    return {"status": "cleared", "entries_deleted": deleted, "cache_dir": str(cache_dir)}


# ---------------------------------------------------------------------------
# Directory browser
# ---------------------------------------------------------------------------

@app.get("/api/browse")
def api_browse(path: Optional[str] = None):
    """Return subdirectories of *path* for the directory-picker UI."""
    p = Path(path).expanduser().resolve() if path else Path.home()
    if not p.is_dir():
        raise HTTPException(status_code=400, detail="Not a directory")

    entries = []
    try:
        for entry in sorted(p.iterdir(), key=lambda e: e.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                entries.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass

    parent = str(p.parent) if p != p.parent else None
    return {"path": str(p), "parent": parent, "entries": entries}


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"status": "ok", "version": "0.1.0"}
