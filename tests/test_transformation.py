from io import StringIO
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS
from loguru import logger

from hikari.core import catalog
from hikari.core.detection import detect_sources
from hikari.core.models import PhotometricFilter, StandardField
from hikari.core.transformation import (
    _fit_transformation,
    align_and_stack,
    group_by_object_filter_exposure,
    load_standard_fields,
)


def test_load_standard_fields(tmp_path: Path) -> None:
    xml = tmp_path / "standard-fields.xml"
    xml.write_text(
        '<StandardFields><StandardField><Id>3002</Id><Name>SA92</Name>'
        "<RA>13.814583</RA><Dec>0.790556</Dec><Fov>70</Fov><Count>41</Count>"
        "</StandardField></StandardFields>"
    )

    fields = load_standard_fields(xml)

    assert fields[0].field_id == "3002"
    assert fields[0].name == "SA92"
    assert fields[0].field_of_view == 70.0


def test_group_by_object_filter_exposure(tmp_path: Path) -> None:
    for index, (filter_name, exposure) in enumerate((("B", 10.0), ("B", 10.0), ("V", 5.0))):
        path = tmp_path / f"{index}.fits"
        fits.HDUList(
            [
                fits.PrimaryHDU(
                    np.ones((4, 4)),
                    header=fits.Header(
                        {
                            "OBJECT": "SA92",
                            "FILTER": filter_name,
                            "EXPTIME": exposure,
                            "DATE-OBS": "2024-01-01T00:00:00",
                        }
                    ),
                )
            ]
        ).writeto(path)

    groups = group_by_object_filter_exposure(sorted(tmp_path.glob("*.fits")))

    assert len(groups[("SA92", PhotometricFilter.B, 10.0)]) == 2
    assert len(groups[("SA92", PhotometricFilter.V, 5.0)]) == 1


def test_fit_transformation() -> None:
    fit = _fit_transformation([0.0, 1.0, 2.0, 3.0], [1.0, 3.0, 5.0, 7.0])

    assert fit.slope == pytest.approx(2.0)
    assert fit.intercept == pytest.approx(1.0)
    assert fit.r_squared == pytest.approx(1.0)
    assert fit.residual_rms == pytest.approx(0.0)
    assert fit.n_stars == 4


def test_download_standard_stars_logs_request_and_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    field = StandardField(
        field_id="3002",
        name="SA92",
        ra=13.814583,
        dec=0.790556,
        field_of_view=70,
        star_count=41,
    )

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return {
                "photometry": [
                    {
                        "auid": "000-BFX-117",
                        "ra": "00:55:14.2",
                        "dec": "+00:47:26",
                        "bands": [
                            {"band": "B", "mag": "12.34", "error": "0.02"},
                            {"band": "V", "mag": "11.56", "error": "0.01"},
                        ],
                    }
                ]
            }

    def fake_get(url: str, *, params: dict, timeout: float, follow_redirects: bool):
        assert url == catalog.VSP_BASE_URL
        assert params["format"] == "json"
        assert params["fov"] == 179
        assert params["maglimit"] == 16.5
        assert params["special"] == "std_field"
        assert timeout == 30.0
        assert follow_redirects is True
        return FakeResponse()

    monkeypatch.setattr(catalog.httpx, "get", fake_get)
    output = StringIO()
    sink_id = logger.add(output, format="{message}", level="DEBUG")
    try:
        stars = catalog.download_standard_stars(field, cache_dir=tmp_path)
    finally:
        logger.remove(sink_id)

    assert len(stars) == 1
    assert stars[0].auid == "000-BFX-117"
    logs = output.getvalue()
    assert "Requesting AAVSO standard-field chart" in logs
    assert "'fov': 179" in logs
    assert "returned HTTP 200" in logs
    assert "AAVSO standard star 000-BFX-117: B=12.340 +/- 0.020, V=11.560 +/- 0.010" in logs


def test_align_and_stack_uses_sigma_clipped_mean(tmp_path: Path) -> None:
    path1 = tmp_path / "1.fits"
    path2 = tmp_path / "2.fits"
    path3 = tmp_path / "3.fits"
    wcs = WCS(naxis=2)
    wcs.wcs.crpix = [2.0, 2.0]
    wcs.wcs.crval = [10.0, 20.0]
    wcs.wcs.cdelt = [-0.01, 0.01]
    wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    header = wcs.to_header()
    for path, value in ((path1, 10.0), (path2, 10.0), (path3, 100.0)):
        fits.HDUList(
            [fits.PrimaryHDU(np.full((4, 4), value), header=header)]
        ).writeto(path)

    stack = align_and_stack([path1, path2, path3], sigma=1.0)

    assert np.allclose(stack.data, 10.0)
    assert stack.input_files == [path1, path2, path3]


def test_detect_sources_ignores_nan_pixels() -> None:
    data = np.full((50, 50), 10.0)
    y, x = np.indices(data.shape)
    data += 100.0 * np.exp(-((x - 25) ** 2 + (y - 25) ** 2) / 4.0)
    data[:3, :] = np.nan

    sources = detect_sources(data, fwhm=2.0, source_snr=5.0)

    assert sources
    assert any(abs(source.x - 25.0) < 1.0 for source in sources)
