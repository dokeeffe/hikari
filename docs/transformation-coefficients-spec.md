# Transformation Coefficients – Specification Draft

## 1. Purpose

Add a third top-navigation area, labelled **“Transform”**, for determining
photometric filter and colour transformation coefficients from AAVSO
standard-field observations.

The initial functional target is:

- Select an AAVSO standard field.
- Select FITS files taken of that field.
- Group files by filter and exposure time.
- Align and stack each group.
- Measure all available standard stars using the existing photometry functions.
- Produce a scatter plot of:
  - **X:** published `B − V`
  - **Y:** measured instrumental `b − v`
- Fit a linear relationship and expose its slope, intercept, and quality.

Extinction determination is related but separate and requires additional
requirements.

## 2. Proposed User Workflow

1. The user chooses **Transform** in the top navigation.
2. The user selects a standard field from a field list.
3. The user selects a folder or files containing observations of that field.
4. The application validates headers and displays:
   - Object name
   - Filter
   - Exposure time
   - Number of files
   - WCS availability
5. The user confirms the selected files.
6. The application processes each `(object, filter, exposure_time)` group:
   - Align frames.
   - Stack frames.
   - Detect sources.
   - Match catalog standard stars.
   - Perform aperture photometry.
7. The application produces a result table and a `B−V` scatter plot.
8. The user can inspect per-star values, saturated measurements, and excluded
   files.

## 3. Core Processing Rules

### Grouping

Add a grouping utility that returns:

```text
(object, filter, exposure_time) -> [FITS files]
```

The existing `hikari/core/fits_reader.py` already extracts filter and exposure
metadata, but its current grouping only uses object/filter.

### Alignment and stacking

- Align every frame in a group to a common reference.
- Prefer WCS-based alignment when WCS is reliable.
- Use detected-star matching as a fallback if WCS alignment is inaccurate.
- Produce a median stack with sigma clipping.
- A group containing one image should remain usable without stacking.
- Preserve:
  - Filter
  - Exposure time
  - Reference WCS
  - Number of input frames
  - Frame rejection information
- Save the resulting stack as a FITS file for review if persistent output is
  selected.

The alignment algorithm and whether to use `reproject`, affine transforms, or
WCS-only registration remain open decisions.

### Photometry

The transformation workflow must call the existing:

- `detect_sources()` in `hikari/core/detection.py`
- `measure_all()` in `hikari/core/photometry.py`

The existing `match_catalog_stars()` should be generalized so matching can
operate on standard stars without requiring a variable-star target.

### Saturation and exposure selection

For each standard star and filter:

1. Evaluate exposure groups from longest to shortest.
2. Choose the longest exposure whose measured peak is below the configured
   linear limit.
3. If the longest group is saturated, fall back to a shorter group.
4. Exclude the star if every available exposure is saturated or otherwise
   unusable.
5. Report which exposure group supplied each final measurement.

This is preferable to always using the shortest exposure, because longer
exposures provide better SNR when they are unsaturated.

## 4. Catalog Data Requirements

The current `hikari/core/catalog.py` downloads one requested filter at a time,
and `ComparisonStar` stores only one published magnitude.

The transformation workflow needs a separate standard-star model containing,
for each AUID:

- RA/DEC
- Published B magnitude and error
- Published V magnitude and error
- Field/chart identifier
- Any standard-field designation or metadata

The catalog code must be able to return both B and V data for the same AUID.

The source and exact API/schema for the standard-field list remain unknown.
A hard-coded field list should not be introduced until the authoritative AAVSO
VSD source and field identifiers are confirmed.

## 5. Plot and Fit

Each usable star produces:

```text
true B−V = published B − published V
measured b−v = instrumental b − instrumental v
```

The plot should be a scatter chart with:

- X: true `B−V`
- Y: measured `b−v`
- Point labels/AUIDs
- Saturated/excluded points clearly separated
- Optional error bars

The initial fit should be ordinary least squares:

```text
measured b−v = slope × (true B−V) + intercept
```

Report:

- Slope
- Intercept
- R²
- Residual RMS
- Number of stars
- Fit uncertainty

A weighted fit and robust outlier handling should be considered after initial
review.

## 6. UI/API Shape

The existing top navigation is implemented in
`hikari/web/frontend/index.html`, and page switching is handled in
`hikari/web/frontend/src/dashboard.ts`.

Recommended nav label: **“Transform”**.

Suggested backend endpoints:

```text
GET  /api/transformation/fields
POST /api/transformation/preview
POST /api/transformation/jobs
GET  /api/transformation/jobs/{id}
GET  /api/transformation/jobs/{id}/plot
```

The preview endpoint should validate files and return proposed filter/exposure
groups before processing.

The existing directory picker is directory-oriented. A transformation workflow
needs either:

- A server-side file checkbox picker, or
- Folder selection followed by metadata filtering and confirmation.

## 7. Persistence

Recommended v1 persistence:

- One transformation job containing field, source path, status, settings, and
  timestamps.
- One row per standard-star result containing:
  - AUID
  - Published B/V
  - Instrumental B/V
  - Exposure groups used
  - Saturation status
  - Fit point inclusion status
- One serialized fit summary.

Dedicated SQLAlchemy tables are preferable to storing the entire workflow in a
generic JSON field.

## 8. Open Decisions

1. What is the authoritative API or data source for the standard-field list?
ANSWER: This is in the xml file standard-fields.xml which I scraped from AAVSO

2. Which field identifiers should the UI display?
ANSWER: Use the <name> property from the xml

3. What alignment method should be used for imperfect WCS?
ANSWER: I think there is an astropy package that can do stellar alignment.

4. Should stacks be median or sigma-clipped mean?
ANSWER: Sigma clipped mean please. Use a sensible value for sigma.

5. Should all selected files be stacked, or should nearby times/airmass values
   be kept separate?
ANSWER: All. Most likely they will be taken on the same night anyway.

6. Is `b−v` pairing permitted across different observation times?
ANSWER: Yes.

7. Should the fit use all points, weighted values, or robust outlier rejection?
ANSWER: For now use all. I'm not sure how good my data is.

8. Should transformation jobs and stack FITS files be persisted?
ANSWER: Yes but add some option to delete too. I might have some bad data.

9. Is extinction coefficient determination in scope for this feature?
ANSWER: No.

10. If extinction is included, what exact equation and plot are required?
ANSWER: Not needed

## 9. Extinction Scope

Not Applicable.

## 10. Acceptance Criteria

- A standard field can be selected.
- Files are grouped by object/filter/exposure.
- Multiple frames are aligned and stacked.
- Existing `detect_sources()` and `measure_all()` are used.
- A saturated long exposure falls back to a shorter unsaturated exposure.
- A B−V point is produced only when both B and V data are usable.
- The plot contains true `B−V` on X and measured `b−v` on Y.
- The fit reports slope, intercept, R², residual RMS, and point count.
- Invalid headers, missing WCS, missing B/V catalog data, and all-saturated
  stars produce explicit user-visible errors/warnings.
- Existing Runs and Settings behavior remains unchanged.

The existing `README.md` currently describes only future transformation
coefficient application to variable-star output. This new feature is a separate
coefficient-determination workflow and should be documented as such.
