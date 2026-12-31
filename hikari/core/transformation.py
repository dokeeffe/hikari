"""Transformation-coefficient determination for AAVSO standard fields."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, cast
from xml.etree import ElementTree

import numpy as np
from astropy.io import fits
from astropy.stats import sigma_clipped_stats
from astropy.wcs import WCS
from loguru import logger
from scipy.ndimage import affine_transform

from hikari.core.catalog import download_standard_stars
from hikari.core.detection import detect_sources, match_standard_stars
from hikari.core.fits_reader import read_fits_metadata
from hikari.core.models import (
    PhotometricFilter,
    StandardField,
    TransformationFit,
    TransformationResult,
    TransformationStarResult,
)
from hikari.core.photometry import measure_all

ProgressCallback = Callable[[str, int, int], None]


@dataclass
class StackResult:
    """A sigma-clipped mean stack and its provenance."""

    data: np.ndarray
    wcs: WCS
    header: fits.Header
    input_files: list[Path]
    rejected_files: list[Path]
    alignment_method: str
    warnings: list[str]


def load_standard_fields(xml_path: Path) -> list[StandardField]:
    """Parse the AAVSO standard-fields.xml field list."""
    root = ElementTree.parse(xml_path).getroot()
    fields: list[StandardField] = []
    for node in root.findall("StandardField"):
        fields.append(
            StandardField(
                field_id=node.findtext("Id", ""),
                name=node.findtext("Name", ""),
                ra=float(node.findtext("RA", "0")),
                dec=float(node.findtext("Dec", "0")),
                field_of_view=float(node.findtext("Fov", "0")),
                star_count=int(node.findtext("Count", "0")),
            )
        )
    return fields


def group_by_object_filter_exposure(
    files: list[Path],
) -> dict[tuple[str, PhotometricFilter, float], list[Path]]:
    """Group FITS files by object, filter, and exposure time."""
    groups: dict[tuple[str, PhotometricFilter, float], list[Path]] = {}
    for file_path in files:
        try:
            metadata = read_fits_metadata(file_path)
            key = (metadata.object_name, metadata.filter, metadata.exposure_time)
            groups.setdefault(key, []).append(file_path)
        except Exception as exc:
            logger.warning("Could not read metadata from {}: {}", file_path.name, exc)
    return groups


def align_and_stack(
    files: list[Path],
    *,
    sigma: float = 3.0,
) -> StackResult:
    """Align frames to the first WCS and create a sigma-clipped mean stack."""
    if not files:
        raise ValueError("No FITS files supplied for stacking")

    arrays: list[np.ndarray] = []
    headers: list[fits.Header] = []
    wcs_list: list[WCS] = []
    rejected: list[Path] = []
    warnings: list[str] = []

    for file_path in files:
        try:
            with fits.open(file_path, memmap=False) as hdul:
                data = np.asarray(hdul[0].data, dtype=float)
                header = hdul[0].header.copy()
                wcs = WCS(header)
            arrays.append(data)
            headers.append(header)
            wcs_list.append(wcs)
        except Exception as exc:
            logger.warning("Could not load {}: {}", file_path.name, exc)
            rejected.append(file_path)

    if not arrays:
        raise ValueError("No usable FITS frames")

    reference_wcs = wcs_list[0]
    reference_shape = arrays[0].shape
    aligned: list[np.ndarray] = []
    method = "wcs"

    for data, wcs in zip(arrays, wcs_list):
        if wcs.has_celestial and reference_wcs.has_celestial:
            try:
                aligned.append(_warp_to_reference(data, wcs, reference_wcs, reference_shape))
                continue
            except Exception as exc:
                logger.warning("WCS alignment failed: {}", exc)
                warnings.append("WCS alignment failed; using detected-star alignment")
        else:
            warnings.append("Missing celestial WCS; using detected-star alignment")
        method = "star-matching"
        aligned.append(_star_align(data, arrays[0], reference_shape))

    stack = np.stack(aligned)
    mean, _, _ = sigma_clipped_stats(stack, sigma=sigma, axis=0, cenfunc="mean")
    header = headers[0].copy()
    header["NCOMBINE"] = len(aligned)
    header["NREJECT"] = len(rejected)
    header["ALIGNMTH"] = method
    return StackResult(
        data=np.asarray(mean, dtype=float),
        wcs=reference_wcs,
        header=header,
        input_files=[f for f in files if f not in rejected],
        rejected_files=rejected,
        alignment_method=method,
        warnings=warnings,
    )


def create_combined_field_stack(
    field: StandardField,
    files: list[Path],
    output_dir: Path,
) -> tuple[StackResult, Path]:
    """Align and sigma-clipped stack every selected B/V field frame."""
    groups = group_by_object_filter_exposure(files)
    relevant = [
        path
        for (object_name, filter_band, _), group in groups.items()
        if object_name == field.name
        and filter_band in (PhotometricFilter.B, PhotometricFilter.V)
        for path in group
    ]
    if not relevant:
        raise ValueError(f"No B or V observations found for {field.name}")

    stack = align_and_stack(relevant)
    stack_dir = output_dir / "hikari-transforms" / field.name
    stack_dir.mkdir(parents=True, exist_ok=True)
    stack_path = stack_dir / "combined.fits"
    fits.PrimaryHDU(stack.data, header=stack.header).writeto(stack_path, overwrite=True)
    return stack, stack_path


def _warp_to_reference(
    data: np.ndarray,
    source_wcs: WCS,
    reference_wcs: WCS,
    output_shape: tuple[int, ...],
) -> np.ndarray:
    """Warp a frame to a reference WCS using a fitted affine transform."""
    source_y, source_x = np.indices(data.shape)
    source_world = source_wcs.pixel_to_world(source_x.ravel(), source_y.ravel())
    reference_x, reference_y = reference_wcs.world_to_pixel(source_world)

    points = np.column_stack(
        [
            source_x.ravel(),
            source_y.ravel(),
            np.ones(source_x.size),
        ]
    )
    x_coeff = np.linalg.lstsq(points, reference_x, rcond=None)[0]
    y_coeff = np.linalg.lstsq(points, reference_y, rcond=None)[0]
    matrix = np.array([[y_coeff[1], y_coeff[0]], [x_coeff[1], x_coeff[0]]])
    offset = np.array([y_coeff[2], x_coeff[2]])
    matrix = np.round(matrix, decimals=12)
    offset = np.round(offset, decimals=12)
    matrix[np.abs(matrix) < 1e-10] = 0.0
    offset[np.abs(offset) < 1e-10] = 0.0
    return cast(
        np.ndarray,
        affine_transform(
            data,
            matrix,
            offset=offset,
            output_shape=output_shape,
            order=1,
            mode="constant",
            cval=np.nan,
        ),
    )


def _star_align(
    data: np.ndarray,
    reference: np.ndarray,
    output_shape: tuple[int, ...],
) -> np.ndarray:
    """Fallback affine alignment using detected source coordinates."""
    reference_sources = detect_sources(reference)
    sources = detect_sources(data)
    if len(reference_sources) < 3 or len(sources) < 3:
        raise ValueError("Not enough detected stars for fallback alignment")

    ref_points = np.array([[s.x, s.y] for s in reference_sources])
    points = np.array([[s.x, s.y] for s in sources])
    nearest = np.linalg.norm(points[:, None, :] - ref_points[None, :, :], axis=2)
    indices = nearest.argmin(axis=1)
    pairs = np.column_stack([points, ref_points[indices]])
    design = np.column_stack([pairs[:, :2], np.ones(len(pairs))])
    x_coeff = np.linalg.lstsq(design, pairs[:, 2], rcond=None)[0]
    y_coeff = np.linalg.lstsq(design, pairs[:, 3], rcond=None)[0]
    matrix = np.array([[y_coeff[1], y_coeff[0]], [x_coeff[1], x_coeff[0]]])
    offset = np.array([y_coeff[2], x_coeff[2]])
    matrix = np.round(matrix, decimals=12)
    offset = np.round(offset, decimals=12)
    matrix[np.abs(matrix) < 1e-10] = 0.0
    offset[np.abs(offset) < 1e-10] = 0.0
    return cast(
        np.ndarray,
        affine_transform(
            data,
            matrix,
            offset=offset,
            output_shape=output_shape,
            order=1,
            mode="constant",
            cval=np.nan,
        ),
    )


def determine_transformation(
    field: StandardField,
    files: list[Path],
    *,
    linear_limit: float = 60_000.0,
    aperture_radius: float = 4.0,
    sky_inner_radius: float = 6.0,
    sky_outer_radius: float = 10.0,
    fwhm: float = 1.5,
    source_snr: float = 2.0,
    cache_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    progress: ProgressCallback = lambda *_: None,
) -> TransformationResult:
    """Process standard-field frames and fit the B-V transformation."""
    logger.debug(
        "Starting transformation for {} with {} FITS files; photometry settings: "
        "aperture={}px, sky annulus={}–{}px, linear limit={} ADU, fwhm={}, source SNR={}",
        field.name,
        len(files),
        aperture_radius,
        sky_inner_radius,
        sky_outer_radius,
        linear_limit,
        fwhm,
        source_snr,
    )
    groups = group_by_object_filter_exposure(files)
    relevant = [
        (key, group)
        for key, group in groups.items()
        if key[0] == field.name and key[1] in (PhotometricFilter.B, PhotometricFilter.V)
    ]
    if not relevant:
        raise ValueError(f"No B or V observations found for {field.name}")
    for (object_name, filter_band, exposure), group in relevant:
        logger.debug(
            "Selected transform frames: object={} filter={} exposure={}s files={}",
            object_name,
            filter_band.value,
            exposure,
            [path.name for path in group],
        )

    standard_stars = download_standard_stars(
        field,
        cache_dir=cache_dir,
    )
    logger.debug(
        "Downloaded {} standard stars for transformation field {}",
        len(standard_stars),
        field.name,
    )
    stars_by_auid = {s.auid: s for s in standard_stars}
    measurements: dict[str, dict[PhotometricFilter, tuple[float, float]]] = {}
    saturated: dict[PhotometricFilter, set[str]] = {
        PhotometricFilter.B: set(),
        PhotometricFilter.V: set(),
    }
    usable: dict[PhotometricFilter, set[str]] = {
        PhotometricFilter.B: set(),
        PhotometricFilter.V: set(),
    }
    warnings: list[str] = []
    stack_paths: list[Path] = []
    combined_stack_path: Optional[Path] = None
    combined_positions: dict[str, tuple[float, float]] = {}

    if output_dir is not None:
        combined_stack, combined_path = create_combined_field_stack(
            field, files, output_dir
        )
        combined_stack_path = combined_path
        warnings.extend(combined_stack.warnings)
        combined_sources = detect_sources(
            combined_stack.data,
            fwhm=fwhm,
            source_snr=source_snr,
        )
        combined_matched = match_standard_stars(
            combined_sources,
            combined_stack.wcs,
            standard_stars,
        )
        logger.debug(
            "Combined B/V stack for {}: detected {} sources and matched {} standard stars",
            field.name,
            len(combined_sources),
            len(combined_matched),
        )
        combined_positions = {
            star.auid: (star.x, star.y) for star in combined_matched
        }

    for index, ((_, filter_band, exposure), group) in enumerate(relevant, start=1):
        progress(f"Stacking {filter_band.value} {exposure:g}s", index, len(relevant))
        stack = align_and_stack(group)
        logger.debug(
            "Stacked {} {}s group from {} frames using {} alignment; rejected frames={}",
            filter_band.value,
            exposure,
            len(group),
            stack.alignment_method,
            [path.name for path in stack.rejected_files],
        )
        warnings.extend(stack.warnings)
        if output_dir is not None:
            stack_dir = output_dir / "hikari-transforms" / field.name
            stack_dir.mkdir(parents=True, exist_ok=True)
            stack_path = stack_dir / (
                f"{filter_band.value}_{exposure:g}s_{index}.fits"
            )
            fits.PrimaryHDU(stack.data, header=stack.header).writeto(
                stack_path, overwrite=True
            )
            stack_paths.append(stack_path)
        sources = detect_sources(stack.data, fwhm=fwhm, source_snr=source_snr)
        matched = match_standard_stars(sources, stack.wcs, standard_stars)
        logger.debug(
            "Matched {} of {} AAVSO standards in {} {}s stack ({} detected sources)",
            len(matched),
            len(standard_stars),
            filter_band.value,
            exposure,
            len(sources),
        )
        photometry = measure_all(
            stack.data,
            matched,
            aperture_radius=aperture_radius,
            sky_inner_radius=sky_inner_radius,
            sky_outer_radius=sky_outer_radius,
            linear_limit=linear_limit,
        )
        for phot_result in photometry:
            logger.debug(
                "Transform photometry: filter={} exposure={}s star={} position=({:.1f}, {:.1f}) "
                "flux={:.2f} sky={:.2f} peak={:.2f} instrumental_mag={} saturated={}",
                filter_band.value,
                exposure,
                phot_result.auid,
                phot_result.x,
                phot_result.y,
                phot_result.aperture_sum,
                phot_result.sky_background,
                phot_result.peak_flux,
                phot_result.instrumental_magnitude,
                phot_result.saturated,
            )
            if phot_result.instrumental_magnitude is None:
                continue
            current = measurements.setdefault(phot_result.auid, {})
            candidate = (exposure, phot_result.instrumental_magnitude)
            previous = current.get(filter_band)
            if phot_result.saturated:
                saturated[filter_band].add(phot_result.auid)
                logger.debug(
                    "Ignoring saturated {} measurement for {} at {}s",
                    filter_band.value,
                    phot_result.auid,
                    exposure,
                )
                continue
            usable[filter_band].add(phot_result.auid)
            if previous is None or exposure > previous[0]:
                current[filter_band] = candidate
                logger.debug(
                    "Selected {} measurement for {} from {}s exposure: "
                    "instrumental magnitude={:.4f}",
                    filter_band.value,
                    phot_result.auid,
                    exposure,
                    phot_result.instrumental_magnitude,
                )
            else:
                logger.debug(
                    "Keeping {} measurement for {} from {}s exposure; {}s exposure was not longer",
                    filter_band.value,
                    phot_result.auid,
                    previous[0],
                    exposure,
                )

    results: list[TransformationStarResult] = []
    true_x: list[float] = []
    measured_y: list[float] = []
    for auid, star in stars_by_auid.items():
        values = measurements.get(auid, {})
        b = values.get(PhotometricFilter.B)
        v = values.get(PhotometricFilter.V)
        result = TransformationStarResult(
            auid=auid,
            published_b=star.b_magnitude,
            published_v=star.v_magnitude,
            instrumental_b=b[1] if b else None,
            instrumental_v=v[1] if v else None,
            b_exposure=b[0] if b else None,
            v_exposure=v[0] if v else None,
            b_saturated=auid in saturated[PhotometricFilter.B]
            and auid not in usable[PhotometricFilter.B],
            v_saturated=auid in saturated[PhotometricFilter.V]
            and auid not in usable[PhotometricFilter.V],
            included=b is not None and v is not None,
            x=combined_positions.get(auid, (None, None))[0],
            y=combined_positions.get(auid, (None, None))[1],
        )
        if result.included:
            true_x.append(result.true_b_minus_v)
            measured_y.append(result.measured_b_minus_v or 0.0)
        else:
            if b is None and result.b_saturated:
                result.error = "All B exposures were saturated"
            elif v is None and result.v_saturated:
                result.error = "All V exposures were saturated"
            else:
                result.error = "Missing usable B or V measurement"
            warnings.append(f"{auid}: {result.error}")
        results.append(result)
        logger.debug(
            "Transformation inputs for {}: published B={} V={}, instrumental B={} V={}, "
            "selected exposures B={}s V={}s, included={}, reason={}",
            auid,
            result.published_b,
            result.published_v,
            result.instrumental_b,
            result.instrumental_v,
            result.b_exposure,
            result.v_exposure,
            result.included,
            result.error,
        )

    fit = _fit_transformation(true_x, measured_y)
    logger.debug(
        "Transformation fit for {}: slope={:.6f}, intercept={:.6f}, R²={:.6f}, "
        "residual RMS={:.6f}, stars={}",
        field.name,
        fit.slope,
        fit.intercept,
        fit.r_squared,
        fit.residual_rms,
        fit.n_stars,
    )
    return TransformationResult(
        field_name=field.name,
        fit=fit,
        stars=results,
        warnings=warnings,
        stack_paths=stack_paths,
        combined_stack_path=combined_stack_path,
    )


def _fit_transformation(x_values: list[float], y_values: list[float]) -> TransformationFit:
    """Fit y = slope*x + intercept using ordinary least squares."""
    if len(x_values) < 3:
        raise ValueError("At least 3 usable stars are required for a transformation fit")
    x = np.asarray(x_values)
    y = np.asarray(y_values)
    design = np.column_stack([x, np.ones_like(x)])
    coefficients, _, _, _ = np.linalg.lstsq(design, y, rcond=None)
    slope, intercept = coefficients
    predicted = slope * x + intercept
    residuals = y - predicted
    ss_res = float(np.sum(residuals**2))
    ss_tot = float(np.sum((y - np.mean(y)) ** 2))
    r_squared = 1.0 - ss_res / ss_tot if ss_tot else 0.0
    dof = len(x) - 2
    residual_variance = ss_res / dof
    x_centered = x - np.mean(x)
    x_ss = float(np.sum(x_centered**2))
    slope_uncertainty = float(np.sqrt(residual_variance / x_ss))
    intercept_uncertainty = float(
        np.sqrt(residual_variance * (1.0 / len(x) + np.mean(x) ** 2 / x_ss))
    )
    return TransformationFit(
        slope=float(slope),
        intercept=float(intercept),
        r_squared=float(r_squared),
        residual_rms=float(np.sqrt(np.mean(residuals**2))),
        n_stars=len(x),
        slope_uncertainty=slope_uncertainty,
        intercept_uncertainty=intercept_uncertainty,
    )
