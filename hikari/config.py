"""Load Hikari settings from the current directory's hikari.toml."""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


class HikariSettings(BaseModel):
    """Application-wide settings loaded from hikari.toml."""

    # --- Observer ---
    obs_code: str = Field(
        default="",
        description="AAVSO observatory code (e.g. 'MUY')",
    )
    observer_notes: str = Field(
        default="",
        description="Free-text notes appended to each AAVSO observation",
    )

    # --- Photometry defaults ---
    aperture_radius: float = Field(default=4.0, gt=0, description="Aperture radius in pixels")
    sky_inner_radius: float = Field(default=6.0, gt=0, description="Inner sky annulus radius (px)")
    sky_outer_radius: float = Field(default=10.0, gt=0, description="Outer sky annulus radius (px)")
    fwhm: float = Field(default=1.5, gt=0, description="FWHM for DAOStarFinder (pixels)")
    source_snr: float = Field(default=2.0, gt=0, description="Detection threshold in sigma")
    ensemble_size: int = Field(
        default=5, gt=0, description="Number of comparison stars for ensemble"
    )
    linear_limit: float = Field(default=60000.0, description="ADU limit for linearity check")

    # --- Transformation coefficients ---
    tv_bv: float | None = Field(
        default=None, description="V-band transformation slope for B-V"
    )
    tb_bv: float | None = Field(
        default=None, description="B-band transformation slope for B-V"
    )
    tbv: float | None = Field(
        default=None, description="Instrumental b-v versus standard B-V slope"
    )
    apply_transform_coefficients: bool = Field(
        default=False,
        description="Whether transformation coefficients should be applied to photometry",
    )

    # --- Comparison star selection ---
    brightest_comp_star: float = Field(
        default=7.0, description="Brightest allowed comparison star (mag)"
    )
    dimmest_comp_star: float = Field(
        default=17.0, description="Dimmest allowed comparison star (mag)"
    )
    field_of_view: float = Field(default=18.5, description="VSP query field of view (arcminutes)")
    excluded_auids: list[str] = Field(
        default_factory=list, description="Comparison star AUIDs to exclude"
    )

    # --- File I/O ---
    output_dir: Path = Field(
        default=Path.home() / "Downloads",
        description="Directory for generated files (CSV, plots)",
    )

    # --- Database ---
    # Use an absolute path by default so the DB location is consistent
    # regardless of the working directory the process is launched from.
    database_url: str = Field(
        default=f"sqlite:///{Path.home() / '.local' / 'share' / 'hikari' / 'hikari.db'}",
        description="SQLAlchemy database URL",
    )

    # --- Web dashboard ---
    web_host: str = Field(default="127.0.0.1", description="Web dashboard host")
    web_port: int = Field(default=8181, description="Web dashboard port")

    # --- Caching ---
    cache_dir: Path | None = Field(
        default=None,
        description="Directory for API response cache (None = ~/.cache/hikari)",
    )

    @property
    def resolved_cache_dir(self) -> Path:
        if self.cache_dir:
            return self.cache_dir
        return Path.home() / ".cache" / "hikari"


def load_settings() -> HikariSettings:
    """Load settings from ./hikari.toml, using model defaults for omitted values."""
    config_path = get_config_path()
    if not config_path.is_file():
        raise FileNotFoundError(
            f"Configuration file not found: {config_path}. Run `hikari config` to create it."
        )
    with config_path.open("rb") as config_file:
        file_data = tomllib.load(config_file)
    return HikariSettings.model_validate(_flatten_config(file_data))


def get_config_path() -> Path:
    """Return the configuration file used by the current Hikari process."""
    return Path.cwd() / "hikari.toml"


def save_settings(settings: HikariSettings) -> Path:
    """Write validated settings to hikari.toml, replacing it atomically."""
    content = _serialize_settings(settings)
    config_path = get_config_path()
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=".hikari.",
            suffix=".toml.tmp",
            delete=False,
        ) as config_file:
            temp_path = Path(config_file.name)
            config_file.write(content)
            config_file.flush()
            os.fsync(config_file.fileno())
        os.replace(temp_path, config_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return config_path


def _serialize_settings(settings: HikariSettings) -> str:
    """Serialize all editable settings using the documented TOML sections."""
    values = settings.model_dump(mode="python")

    def toml_string(value: str | Path) -> str:
        return json.dumps(str(value), ensure_ascii=True)

    def toml_string_list(items: list[str]) -> str:
        return "[" + ", ".join(toml_string(item) for item in items) + "]"

    lines = [
        "# Hikari configuration file",
        "",
        "# AAVSO observer code (required for submission)",
        f"obs_code = {toml_string(values['obs_code'])}",
        f"observer_notes = {toml_string(values['observer_notes'])}",
    ]
    if values["cache_dir"] is not None:
        lines.append("# Optional API cache directory")
        lines.append(f"cache_dir = {toml_string(values['cache_dir'])}")
    lines.extend(
        [
            "",
            "[photometry]",
            f"aperture_radius = {values['aperture_radius']}       # pixels",
            f"sky_inner_radius = {values['sky_inner_radius']}     # pixels",
            f"sky_outer_radius = {values['sky_outer_radius']}     # pixels",
            f"fwhm = {values['fwhm']}                             # pixels (for source detection)",
            f"source_snr = {values['source_snr']}                 # detection threshold (sigma)",
            f"ensemble_size = {values['ensemble_size']}           # ensemble stars",
            f"linear_limit = {values['linear_limit']}             # ADU linearity limit",
            "",
            "[transformation]",
            "# Transformation slopes; saved from the Transform page.",
            *(
                [f"tv_bv = {values['tv_bv']}"]
                if values["tv_bv"] is not None
                else []
            ),
            *(
                [f"tb_bv = {values['tb_bv']}"]
                if values["tb_bv"] is not None
                else []
            ),
            *(
                [f"tbv = {values['tbv']}"]
                if values["tbv"] is not None
                else []
            ),
            f"apply_transform_coefficients = {str(values['apply_transform_coefficients']).lower()}",
            "",
            "[comparison_stars]",
            f"brightest_comp_star = {values['brightest_comp_star']}",
            f"dimmest_comp_star = {values['dimmest_comp_star']}",
            f"field_of_view = {values['field_of_view']}          # arcminutes",
        ]
    )
    lines.append(f"excluded_auids = {toml_string_list(values['excluded_auids'])}")
    lines.extend(
        [
            "",
            "[output]",
            "# Directory for generated files (CSV, plots)",
            f"output_dir = {toml_string(values['output_dir'])}",
            "",
            "[database]",
            "# SQLAlchemy database URL",
            f"database_url = {toml_string(values['database_url'])}",
            "",
            "[web]",
            "# Dashboard listening address and port",
            f"host = {toml_string(values['web_host'])}",
            f"port = {values['web_port']}",
        ]
    )
    return "\n".join(lines) + "\n"


def _flatten_config(data: dict[str, object]) -> dict[str, object]:
    """Flatten the supported TOML sections into HikariSettings fields.

    The [web] section keys are prefixed with 'web_' (host → web_host).
    All other sections are merged directly into the top level.
    """
    flat: dict[str, object] = {}
    for key, value in data.items():
        if isinstance(value, dict):
            prefix = "web_" if key == "web" else ""
            for subkey, subvalue in value.items():
                flat[f"{prefix}{subkey}"] = subvalue
        else:
            flat[key] = value
    return flat


def write_default_config() -> None:
    """Write the default configuration to ./hikari.toml."""
    settings = HikariSettings()
    content = f"""# Hikari configuration file

# AAVSO observer code (required for submission)
obs_code = "{settings.obs_code}"
observer_notes = "{settings.observer_notes}"

[photometry]
aperture_radius = {settings.aperture_radius}       # pixels
sky_inner_radius = {settings.sky_inner_radius}     # pixels
sky_outer_radius = {settings.sky_outer_radius}    # pixels
fwhm = {settings.fwhm}                            # pixels (for source detection)
source_snr = {settings.source_snr}                # detection threshold (sigma)
ensemble_size = {settings.ensemble_size}           # comparison stars in ensemble fit
linear_limit = {settings.linear_limit}            # ADU linearity limit

[transformation]
# Slopes can be saved from the Transform page after completing a fit.
# tv_bv =
# tb_bv =
# tbv =
apply_transform_coefficients = {str(settings.apply_transform_coefficients).lower()}

[comparison_stars]
brightest_comp_star = {settings.brightest_comp_star}
dimmest_comp_star = {settings.dimmest_comp_star}
field_of_view = {settings.field_of_view}          # arcminutes
excluded_auids = []

[output]
output_dir = "{settings.output_dir}"

[database]
database_url = "{settings.database_url}"

[web]
host = "{settings.web_host}"
port = {settings.web_port}
"""
    (Path.cwd() / "hikari.toml").write_text(content)
