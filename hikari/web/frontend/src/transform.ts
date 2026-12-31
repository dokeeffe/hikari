import { api } from './api';
import { element, errorMessage, esc, toast } from './helpers';

interface StandardField {
  field_id: string;
  name: string;
  ra: number;
  dec: number;
  field_of_view: number;
  star_count: number;
}

interface PreviewGroup {
  object_name: string;
  filter: string;
  exposure_time: number;
  file_count: number;
  selected: boolean;
}

interface TransformationJob {
  id: number;
  field_name: string;
  source_path?: string;
  status: string;
  created_at?: string;
  n_stars: number;
  error_message?: string | null;
  slope?: number | null;
  intercept?: number | null;
  r_squared?: number | null;
  residual_rms?: number | null;
  slope_uncertainty?: number | null;
  intercept_uncertainty?: number | null;
  warnings?: string[];
}

interface SettingsResponse {
  settings: {
    source_snr: number;
  };
}

interface PlotPoint {
  auid: string;
  x: number;
  y: number;
  published_b: number;
  published_v: number;
  instrumental_b: number;
  instrumental_v: number;
  b_exposure: number;
  v_exposure: number;
  x_pixel: number | null;
  y_pixel: number | null;
  excluded: boolean;
}

interface PlotResponse {
  fit: {
    slope: number;
    intercept: number;
    r_squared: number;
    residual_rms: number;
    n_stars: number;
  };
  points: PlotPoint[];
}

interface LinearFit {
  slope: number;
  intercept: number;
  sigma: number;
}

let currentJobId: number | null = null;
let pollTimer: number | null = null;
let selectedAuid: string | null = null;
let selectedExcluded = false;
let imageViewportJobId: number | null = null;
let imageZoom = 1;
let imageOffsetX = 0;
let imageOffsetY = 0;
let redrawTransformImage: (() => void) | null = null;

export function showTransform(): void {
  element('dashboard-main').style.display = 'none';
  element('settings-page').style.display = 'none';
  element('transform-page').style.display = 'block';
  element('runs-nav').classList.remove('primary');
  element('settings-nav').classList.remove('primary');
  element('transform-nav').classList.add('primary');
  void loadPreviousJobs();
}

async function loadFields(): Promise<void> {
  const select = element<HTMLSelectElement>('transform-field');
  try {
    const fields = await api<StandardField[]>('/api/transformation/fields');
    select.innerHTML = fields
      .map(field => `<option value="${esc(field.name)}">${esc(field.name)}</option>`)
      .join('');
  } catch (error) {
    select.innerHTML = '<option>Could not load fields</option>';
    toast(errorMessage(error), true);
  }
}

async function loadSourceSnr(): Promise<void> {
  try {
    const result = await api<SettingsResponse>('/api/settings');
    element<HTMLInputElement>('transform-source-snr').value =
      String(result.settings.source_snr);
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

function getTransformSourceSnr(): number | null {
  const sourceSnr = Number(element<HTMLInputElement>('transform-source-snr').value);
  if (!Number.isFinite(sourceSnr) || sourceSnr <= 0) {
    toast('Source detection threshold must be a positive number', true);
    return null;
  }
  return sourceSnr;
}

async function loadPreviousJobs(): Promise<void> {
  const list = element('transform-job-list');
  try {
    const jobs = await api<TransformationJob[]>('/api/transformation/jobs?limit=50');
    if (!jobs.length) {
      list.innerHTML = '<div class="empty">No previous jobs.</div>';
      return;
    }
    list.innerHTML = jobs.map(job => `
      <button class="transform-job-item ${job.id === currentJobId ? 'active' : ''}"
              onclick="selectTransformJob(${job.id})">
        <strong>${esc(job.field_name)}</strong>
        <span>${esc(job.status)} · ${job.n_stars} stars</span>
        <span>${esc(job.source_path || '')}</span>
        <span>${job.created_at ? esc(new Date(job.created_at).toLocaleString()) : ''}</span>
      </button>`).join('');
  } catch (error) {
    list.innerHTML = `<div class="empty" style="color:var(--fail)">${esc(errorMessage(error))}</div>`;
  }
}

export async function selectTransformJob(jobId: number): Promise<void> {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  currentJobId = jobId;
  void loadPreviousJobs();
  element('transform-result').innerHTML = '<div class="empty"><span class="spinner"></span></div>';
  try {
    const job = await api<TransformationJob>(`/api/transformation/jobs/${jobId}`);
    renderJob(job);
    if (job.status === 'pending' || job.status === 'running') {
      pollTransform(job.id);
    }
  } catch (error) {
    element('transform-result').innerHTML =
      `<div class="empty" style="color:var(--fail)">${esc(errorMessage(error))}</div>`;
  }
}

export async function previewTransform(): Promise<void> {
  const sourcePath = element<HTMLInputElement>('transform-path').value.trim();
  const fieldName = element<HTMLSelectElement>('transform-field').value;
  if (getTransformSourceSnr() === null) return;
  const output = element('transform-preview');
  if (!sourcePath || !fieldName) {
    toast('Choose a field and FITS folder', true);
    return;
  }
  output.innerHTML = '<div class="empty"><span class="spinner"></span></div>';
  try {
    const preview = await api<{
      groups: PreviewGroup[];
      invalid_headers: Array<{ file: string; error: string }>;
    }>('/api/transformation/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_path: sourcePath, field_name: fieldName }),
    });
    const rows = preview.groups.map(group => `
      <tr>
        <td>${esc(group.object_name)}</td>
        <td>${esc(group.filter)}</td>
        <td>${group.exposure_time}</td>
        <td>${group.file_count}</td>
        <td>${group.selected ? 'Yes' : 'No'}</td>
      </tr>`).join('');
    const invalid = preview.invalid_headers.map(item =>
      `<li>${esc(item.file)} — ${esc(item.error)}</li>`
    ).join('');
    output.innerHTML = `
      <table style="width:100%; border-collapse:collapse">
        <thead><tr><th>Object</th><th>Filter</th><th>Exposure</th><th>Files</th><th>Selected</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      ${invalid ? `<div style="color:var(--fail)"><strong>Invalid headers</strong><ul>${invalid}</ul></div>` : ''}
      <button class="primary" onclick="startTransform()">Start transformation</button>`;
  } catch (error) {
    output.innerHTML = `<div class="empty" style="color:var(--fail)">${esc(errorMessage(error))}</div>`;
  }
}

export async function startTransform(): Promise<void> {
  const sourcePath = element<HTMLInputElement>('transform-path').value.trim();
  const fieldName = element<HTMLSelectElement>('transform-field').value;
  const sourceSnr = getTransformSourceSnr();
  if (sourceSnr === null) return;
  try {
    const job = await api<TransformationJob>('/api/transformation/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source_path: sourcePath,
        field_name: fieldName,
        source_snr: sourceSnr,
      }),
    });
    currentJobId = job.id;
    element('transform-result').innerHTML = `<div class="empty">Job #${job.id} started…</div>`;
    void loadPreviousJobs();
    pollTransform(job.id);
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

async function pollTransform(jobId: number): Promise<void> {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  const refresh = async (): Promise<boolean> => {
    try {
      const job = await api<TransformationJob>(`/api/transformation/jobs/${jobId}`);
      renderJob(job);
      if (job.status === 'complete' || job.status === 'failed') {
        void loadPreviousJobs();
        return false;
      }
      return true;
    } catch (error) {
      element('transform-result').innerHTML =
        `<div class="empty" style="color:var(--fail)">${esc(errorMessage(error))}</div>`;
      return false;
    }
  };
  const shouldContinue = await refresh();
  if (shouldContinue) {
    pollTimer = window.setInterval(async () => {
      const continuePolling = await refresh();
      if (!continuePolling && pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }, 2000);
  }
}

function renderJob(job: TransformationJob): void {
  const result = element('transform-result');
  if (job.status !== 'complete') {
    result.innerHTML =
      `<div class="empty">Status: ${esc(job.status)}${job.error_message ? ` — ${esc(job.error_message)}` : ''}</div>
       <button class="danger" onclick="deleteTransform()">Delete Run</button>`;
    return;
  }
  selectedAuid = null;
  selectedExcluded = false;
  const warnings = job.warnings || [];
  result.innerHTML = `
    <h3>${esc(job.field_name)} transformation</h3>
    <div>Slope: ${job.slope?.toFixed(5)} ± ${job.slope_uncertainty?.toFixed(5)}</div>
    <div>Intercept: ${job.intercept?.toFixed(5)} ± ${job.intercept_uncertainty?.toFixed(5)}</div>
    <div>R²: ${job.r_squared?.toFixed(4)} · RMS: ${job.residual_rms?.toFixed(4)} · Stars: ${job.n_stars}</div>
    ${warnings.length
      ? `<details style="color:var(--warn)"><summary>Warnings (${warnings.length})</summary>
         <div style="margin:6px 0">${warnings.map(esc).join('<br>')}</div></details>`
      : ''}
    <div style="display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:16px">
      <div id="transform-chart-wrap" style="position:relative">
        <canvas id="transform-chart" width="720" height="420"
                style="width:100%; display:block" aria-label="B-V transformation plot"></canvas>
        <div id="transform-tooltip" style="display:none; position:absolute; pointer-events:none;
             background:#0d1117; border:1px solid #30363d; border-radius:5px; padding:7px 9px;
             color:#c9d1d9; font-size:0.78rem; white-space:nowrap"></div>
      </div>
      <div id="transform-image-wrap" style="position:relative">
        <div style="display:flex; gap:6px; align-items:center; margin-bottom:8px">
          <button class="primary" onclick="zoomTransformImage(1.5)" aria-label="Zoom in">+</button>
          <button class="primary" onclick="zoomTransformImage(1 / 1.5)" aria-label="Zoom out">−</button>
          <button class="primary" onclick="resetTransformImageView()">Reset view</button>
          <span class="muted">Scroll to zoom · drag to pan</span>
          <span id="transform-image-zoom" class="muted" style="margin-left:auto">100%</span>
        </div>
        <canvas id="transform-image" style="width:100%; display:block"
                aria-label="Combined standard-field image"></canvas>
        <div id="transform-image-tooltip" style="display:none; position:absolute; pointer-events:none;
             background:#0d1117; border:1px solid #30363d; border-radius:5px; padding:7px 9px;
             color:#c9d1d9; font-size:0.78rem"></div>
      </div>
    </div>
    <div style="display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:16px; margin-top:16px">
      <div>
        <h4>Tv_bv — V − v = Tv + Tv_bv × (B−V)</h4>
        <div id="transform-tv-chart-wrap" style="position:relative">
          <canvas id="transform-tv-chart" width="720" height="420"
                  style="width:100%; display:block" aria-label="V-band magnitude transformation plot"></canvas>
          <div id="transform-tv-tooltip" style="display:none; position:absolute; pointer-events:none;
               background:#0d1117; border:1px solid #30363d; border-radius:5px; padding:7px 9px;
               color:#c9d1d9; font-size:0.78rem; white-space:nowrap"></div>
        </div>
      </div>
      <div>
        <h4>Tb_bv — B − b = Tb + Tb_bv × (B−V)</h4>
        <div id="transform-tb-chart-wrap" style="position:relative">
          <canvas id="transform-tb-chart" width="720" height="420"
                  style="width:100%; display:block" aria-label="B-band magnitude transformation plot"></canvas>
          <div id="transform-tb-tooltip" style="display:none; position:absolute; pointer-events:none;
               background:#0d1117; border:1px solid #30363d; border-radius:5px; padding:7px 9px;
               color:#c9d1d9; font-size:0.78rem; white-space:nowrap"></div>
        </div>
      </div>
    </div>
    <div class="muted" style="margin-top:8px">
      2σ bands are guides, not automatic exclusions. Exclude stars from the field image, then regenerate the fit.
    </div>
    <div style="display:flex; gap:8px; align-items:center; margin-top:12px">
      <span id="transform-selected-star">Click a star in the image or any plot to select it.</span>
      <button id="transform-toggle-star" class="primary" onclick="toggleTransformStar()" disabled>
        Exclude selected star
      </button>
      <button class="primary" onclick="regenerateTransform()">Regenerate plot</button>
      <button class="primary" onclick="saveTransformCoefficients()"
              title="Save Tv_bv and Tb_bv as fit slopes and Tbv as the reciprocal fit slope, without changing the apply toggle.">
        Save coefficients to settings
      </button>
      <button class="primary" onclick="downloadTransformTg()">Export for TG</button>
      <button class="danger" onclick="deleteTransform()" style="margin-left:auto">Delete Run</button>
    </div>`;
  void loadPlot(job.id);
  void loadImage(job.id);
}

async function loadPlot(jobId: number): Promise<void> {
  const plot = await api<PlotResponse>(`/api/transformation/jobs/${jobId}/plot`);
  const canvas = element<HTMLCanvasElement>('transform-chart');
  const context = canvas.getContext('2d');
  if (!context) return;
  const allPoints = plot.points;
  const activePoints = allPoints.filter(point => !point.excluded);
  context.clearRect(0, 0, canvas.width, canvas.height);
  context.fillStyle = '#e6edf3';
  context.font = '12px sans-serif';
  if (!allPoints.length) {
    context.textAlign = 'center';
    context.textBaseline = 'middle';
    context.fillText('No usable color measurements to plot', canvas.width / 2, canvas.height / 2);
    element('transform-tooltip').style.display = 'none';
    drawMagnitudeCoefficientPlot('transform-tv-chart', 'transform-tv-tooltip', allPoints, activePoints, 'V');
    drawMagnitudeCoefficientPlot('transform-tb-chart', 'transform-tb-tooltip', allPoints, activePoints, 'B');
    return;
  }

  const getY = (point: PlotPoint) => point.y;
  const currentFit = fitLine(activePoints, getY);
  const allFit = fitLine(allPoints, getY);
  const margin = { left: 76, right: 24, top: 26, bottom: 78 };
  const plotWidth = canvas.width - margin.left - margin.right;
  const plotHeight = canvas.height - margin.top - margin.bottom;
  const xs = allPoints.map(point => point.x);
  const ys = [
    ...allPoints.map(point => point.y),
    ...fitBandValues(currentFit, xs),
    ...fitBandValues(allFit, xs),
  ];
  const xMin = Math.min(...xs);
  const xMax = Math.max(...xs);
  const yMin = Math.min(...ys);
  const yMax = Math.max(...ys);
  const xPadding = (xMax - xMin || 1) * 0.08;
  const yPadding = (yMax - yMin || 1) * 0.08;
  const xLo = xMin - xPadding;
  const xHi = xMax + xPadding;
  const yLo = yMin - yPadding;
  const yHi = yMax + yPadding;
  const scaleX = (value: number) => margin.left + ((value - xLo) / (xHi - xLo)) * plotWidth;
  const scaleY = (value: number) =>
    margin.top + plotHeight - ((value - yLo) / (yHi - yLo)) * plotHeight;

  context.strokeStyle = '#30363d';
  context.beginPath();
  context.rect(margin.left, margin.top, plotWidth, plotHeight);
  context.stroke();
  context.textAlign = 'center';
  context.textBaseline = 'top';
  for (let tick = 0; tick <= 5; tick += 1) {
    const value = xLo + ((xHi - xLo) * tick) / 5;
    const px = scaleX(value);
    context.beginPath();
    context.moveTo(px, margin.top + plotHeight);
    context.lineTo(px, margin.top + plotHeight + 6);
    context.stroke();
    context.fillText(value.toFixed(2), px, margin.top + plotHeight + 9);
  }
  context.textAlign = 'right';
  context.textBaseline = 'middle';
  for (let tick = 0; tick <= 5; tick += 1) {
    const value = yLo + ((yHi - yLo) * tick) / 5;
    const py = scaleY(value);
    context.beginPath();
    context.moveTo(margin.left - 6, py);
    context.lineTo(margin.left, py);
    context.stroke();
    context.fillText(value.toFixed(2), margin.left - 9, py);
  }
  context.textAlign = 'center';
  context.textBaseline = 'bottom';
  context.fillText('True B−V', margin.left + plotWidth / 2, canvas.height - 8);
  context.save();
  context.translate(16, margin.top + plotHeight / 2);
  context.rotate(-Math.PI / 2);
  context.fillText('Measured b−v', 0, 0);
  context.restore();

  drawFitGuides(context, scaleX, scaleY, xMin, xMax, currentFit, allFit);
  for (const point of allPoints) {
    context.fillStyle = point.excluded ? '#8b949e' : '#f85149';
    context.beginPath();
    context.arc(scaleX(point.x), scaleY(point.y), 4, 0, Math.PI * 2);
    context.fill();
    if (point.auid === selectedAuid) {
      context.beginPath();
      context.arc(scaleX(point.x), scaleY(point.y), 7, 0, Math.PI * 2);
      context.strokeStyle = '#e3b341';
      context.lineWidth = 2;
      context.stroke();
    }
  }
  drawFitLegend(context, canvas.width);

  const tooltip = element('transform-tooltip');
  canvas.style.cursor = 'pointer';
  canvas.onmousemove = event => {
    const rect = canvas.getBoundingClientRect();
    const mouseX = ((event.clientX - rect.left) / rect.width) * canvas.width;
    const mouseY = ((event.clientY - rect.top) / rect.height) * canvas.height;
    const closest = findNearestPlotPoint(canvas, event, allPoints, scaleX, scaleY, getY);
    if (!closest) {
      tooltip.style.display = 'none';
      return;
    }
    tooltip.innerHTML = `
      <strong>${esc(closest.auid)}</strong> — ${closest.excluded ? 'excluded' : 'active'}<br>
      True B−V: ${closest.x.toFixed(3)}<br>
      Measured b−v: ${closest.y.toFixed(3)}<br>
      Published B/V: ${closest.published_b.toFixed(3)} / ${closest.published_v.toFixed(3)}<br>
      Instrumental b/v: ${closest.instrumental_b.toFixed(3)} / ${closest.instrumental_v.toFixed(3)}<br>
      Exposure B/V: ${closest.b_exposure.toFixed(0)} / ${closest.v_exposure.toFixed(0)} s<br>
      <em>Click to select</em>`;
    tooltip.style.display = 'block';
    tooltip.style.left = `${Math.min(mouseX * rect.width / canvas.width + 12, rect.width - 240)}px`;
    tooltip.style.top = `${Math.max(mouseY * rect.height / canvas.height - 80, 8)}px`;
  };
  canvas.onclick = event => {
    const closest = findNearestPlotPoint(canvas, event, allPoints, scaleX, scaleY, getY);
    if (!closest) return;
    selectTransformStar(closest);
    if (currentJobId !== null) {
      void loadPlot(currentJobId);
      void loadImage(currentJobId);
    }
  };
  canvas.onmouseleave = () => {
    tooltip.style.display = 'none';
  };
  drawMagnitudeCoefficientPlot(
    'transform-tv-chart',
    'transform-tv-tooltip',
    allPoints,
    activePoints,
    'V',
  );
  drawMagnitudeCoefficientPlot(
    'transform-tb-chart',
    'transform-tb-tooltip',
    allPoints,
    activePoints,
    'B',
  );
}

function fitLine(
  points: PlotPoint[],
  getY: (point: PlotPoint) => number,
): LinearFit | null {
  if (points.length < 3) return null;
  const xMean = points.reduce((sum, point) => sum + point.x, 0) / points.length;
  const yMean = points.reduce((sum, point) => sum + getY(point), 0) / points.length;
  const xVariance = points.reduce((sum, point) => sum + (point.x - xMean) ** 2, 0);
  if (xVariance === 0) return null;
  const slope = points.reduce(
    (sum, point) => sum + (point.x - xMean) * (getY(point) - yMean),
    0,
  ) / xVariance;
  const intercept = yMean - slope * xMean;
  const residualSum = points.reduce(
    (sum, point) => sum + (getY(point) - slope * point.x - intercept) ** 2,
    0,
  );
  return {
    slope,
    intercept,
    sigma: Math.sqrt(residualSum / (points.length - 2)),
  };
}

function findNearestPlotPoint(
  canvas: HTMLCanvasElement,
  event: MouseEvent,
  points: PlotPoint[],
  scaleX: (value: number) => number,
  scaleY: (value: number) => number,
  getY: (point: PlotPoint) => number,
): PlotPoint | null {
  const rect = canvas.getBoundingClientRect();
  const mouseX = ((event.clientX - rect.left) / rect.width) * canvas.width;
  const mouseY = ((event.clientY - rect.top) / rect.height) * canvas.height;
  let closest: PlotPoint | null = null;
  let closestDistance = 14;
  for (const point of points) {
    const distance = Math.hypot(
      scaleX(point.x) - mouseX,
      scaleY(getY(point)) - mouseY,
    );
    if (distance < closestDistance) {
      closest = point;
      closestDistance = distance;
    }
  }
  return closest;
}

function fitBandValues(fit: LinearFit | null, xValues: number[]): number[] {
  if (!fit) return [];
  return xValues.flatMap(x => {
    const predicted = fit.slope * x + fit.intercept;
    return [predicted - 2 * fit.sigma, predicted + 2 * fit.sigma];
  });
}

function drawFitLine(
  context: CanvasRenderingContext2D,
  scaleX: (value: number) => number,
  scaleY: (value: number) => number,
  xMin: number,
  xMax: number,
  fit: LinearFit | null,
  sigmaOffset: number,
  color: string,
  dash: number[],
): void {
  if (!fit) return;
  context.beginPath();
  context.strokeStyle = color;
  context.lineWidth = 2;
  context.setLineDash(dash);
  const offset = sigmaOffset * fit.sigma;
  context.moveTo(scaleX(xMin), scaleY(fit.slope * xMin + fit.intercept + offset));
  context.lineTo(scaleX(xMax), scaleY(fit.slope * xMax + fit.intercept + offset));
  context.stroke();
  context.setLineDash([]);
}

function drawFitGuides(
  context: CanvasRenderingContext2D,
  scaleX: (value: number) => number,
  scaleY: (value: number) => number,
  xMin: number,
  xMax: number,
  currentFit: LinearFit | null,
  allFit: LinearFit | null,
): void {
  drawFitLine(context, scaleX, scaleY, xMin, xMax, allFit, -2, '#d2a8ff', []);
  drawFitLine(context, scaleX, scaleY, xMin, xMax, allFit, 2, '#d2a8ff', []);
  drawFitLine(context, scaleX, scaleY, xMin, xMax, currentFit, -2, '#58a6ff', [2, 4]);
  drawFitLine(context, scaleX, scaleY, xMin, xMax, currentFit, 2, '#58a6ff', [2, 4]);
  drawFitLine(context, scaleX, scaleY, xMin, xMax, currentFit, 0, '#f85149', []);
}

function drawFitLegend(context: CanvasRenderingContext2D, width: number): void {
  const entries = [
    { x: 82, color: '#f85149', dash: [], label: 'Current fit' },
    { x: 246, color: '#58a6ff', dash: [2, 4], label: 'Current 2σ' },
    { x: 420, color: '#d2a8ff', dash: [], label: 'All measurements 2σ' },
  ];
  context.font = '12px sans-serif';
  context.textAlign = 'left';
  context.textBaseline = 'middle';
  for (const entry of entries) {
    context.beginPath();
    context.strokeStyle = entry.color;
    context.lineWidth = 2;
    context.setLineDash(entry.dash);
    context.moveTo(entry.x, 379);
    context.lineTo(entry.x + 24, 379);
    context.stroke();
    context.setLineDash([]);
    context.fillStyle = '#e6edf3';
    context.fillText(entry.label, entry.x + 30, 379, Math.max(0, width - entry.x - 32));
  }
}

function drawMagnitudeCoefficientPlot(
  canvasId: string,
  tooltipId: string,
  allPoints: PlotPoint[],
  activePoints: PlotPoint[],
  band: 'B' | 'V',
): void {
  const canvas = element<HTMLCanvasElement>(canvasId);
  const context = canvas.getContext('2d');
  if (!context) return;
  const tooltip = element(tooltipId);
  const ordinate = band === 'V'
    ? (point: PlotPoint) => point.published_v - point.instrumental_v
    : (point: PlotPoint) => point.published_b - point.instrumental_b;
  const coefficient = band === 'V' ? 'Tv_bv' : 'Tb_bv';
  const constant = band === 'V' ? 'Tv' : 'Tb';
  const ordinateLabel = band === 'V' ? 'V − v (mag)' : 'B − b (mag)';
  context.clearRect(0, 0, canvas.width, canvas.height);
  context.fillStyle = '#e6edf3';
  context.strokeStyle = '#30363d';
  context.font = '12px sans-serif';
  if (!allPoints.length) {
    context.textAlign = 'center';
    context.textBaseline = 'middle';
    context.fillText('No usable measurements to plot', canvas.width / 2, canvas.height / 2);
    tooltip.style.display = 'none';
    return;
  }

  const currentFit = fitLine(activePoints, ordinate);
  const allFit = fitLine(allPoints, ordinate);
  const xValues = allPoints.map(point => point.x);
  const yValues = [
    ...allPoints.map(ordinate),
    ...fitBandValues(currentFit, xValues),
    ...fitBandValues(allFit, xValues),
  ];
  const xMin = Math.min(...xValues);
  const xMax = Math.max(...xValues);
  const yMin = Math.min(...yValues);
  const yMax = Math.max(...yValues);
  const margin = { left: 76, right: 24, top: 44, bottom: 78 };
  const plotWidth = canvas.width - margin.left - margin.right;
  const plotHeight = canvas.height - margin.top - margin.bottom;

  const xPadding = (xMax - xMin || 1) * 0.08;
  const yPadding = (yMax - yMin || 1) * 0.08;
  const xLo = xMin - xPadding;
  const xHi = xMax + xPadding;
  const yLo = yMin - yPadding;
  const yHi = yMax + yPadding;
  const scaleX = (value: number) => margin.left + ((value - xLo) / (xHi - xLo)) * plotWidth;
  const scaleY = (value: number) =>
    margin.top + plotHeight - ((value - yLo) / (yHi - yLo)) * plotHeight;

  context.textAlign = 'left';
  context.textBaseline = 'top';
  context.fillText(
    currentFit === null
      ? 'Need at least three stars with different B−V values to fit'
      : `${coefficient} = ${currentFit.slope.toFixed(5)}   ${constant} = ${currentFit.intercept.toFixed(5)}`,
    margin.left,
    10,
  );
  context.beginPath();
  context.rect(margin.left, margin.top, plotWidth, plotHeight);
  context.stroke();
  context.textAlign = 'center';
  context.textBaseline = 'top';
  for (let tick = 0; tick <= 5; tick += 1) {
    const value = xLo + ((xHi - xLo) * tick) / 5;
    const px = scaleX(value);
    context.beginPath();
    context.moveTo(px, margin.top + plotHeight);
    context.lineTo(px, margin.top + plotHeight + 6);
    context.stroke();
    context.fillText(value.toFixed(2), px, margin.top + plotHeight + 9);
  }
  context.textAlign = 'right';
  context.textBaseline = 'middle';
  for (let tick = 0; tick <= 5; tick += 1) {
    const value = yLo + ((yHi - yLo) * tick) / 5;
    const py = scaleY(value);
    context.beginPath();
    context.moveTo(margin.left - 6, py);
    context.lineTo(margin.left, py);
    context.stroke();
    context.fillText(value.toFixed(2), margin.left - 9, py);
  }
  context.textAlign = 'center';
  context.textBaseline = 'bottom';
  context.fillText('True Color Index (B−V)', margin.left + plotWidth / 2, canvas.height - 8);
  context.save();
  context.translate(16, margin.top + plotHeight / 2);
  context.rotate(-Math.PI / 2);
  context.fillText(ordinateLabel, 0, 0);
  context.restore();

  drawFitGuides(context, scaleX, scaleY, xMin, xMax, currentFit, allFit);
  for (const point of allPoints) {
    context.fillStyle = point.excluded ? '#8b949e' : '#f85149';
    context.beginPath();
    context.arc(scaleX(point.x), scaleY(ordinate(point)), 4, 0, Math.PI * 2);
    context.fill();
    if (point.auid === selectedAuid) {
      context.beginPath();
      context.arc(scaleX(point.x), scaleY(ordinate(point)), 7, 0, Math.PI * 2);
      context.strokeStyle = '#e3b341';
      context.lineWidth = 2;
      context.stroke();
    }
  }
  drawFitLegend(context, canvas.width);

  canvas.style.cursor = 'pointer';
  canvas.onmousemove = event => {
    const rect = canvas.getBoundingClientRect();
    const mouseX = ((event.clientX - rect.left) / rect.width) * canvas.width;
    const mouseY = ((event.clientY - rect.top) / rect.height) * canvas.height;
    const closest = findNearestPlotPoint(
      canvas,
      event,
      allPoints,
      scaleX,
      scaleY,
      ordinate,
    );
    if (!closest) {
      tooltip.style.display = 'none';
      return;
    }
    tooltip.innerHTML = `
      <strong>${esc(closest.auid)}</strong> — ${closest.excluded ? 'excluded' : 'active'}<br>
      True B−V: ${closest.x.toFixed(3)}<br>
      ${ordinateLabel}: ${ordinate(closest).toFixed(3)}<br>
      <em>Click to select</em>`;
    tooltip.style.display = 'block';
    tooltip.style.left = `${Math.min(mouseX * rect.width / canvas.width + 12, rect.width - 210)}px`;
    tooltip.style.top = `${Math.max(mouseY * rect.height / canvas.height - 56, 8)}px`;
  };
  canvas.onclick = event => {
    const closest = findNearestPlotPoint(
      canvas,
      event,
      allPoints,
      scaleX,
      scaleY,
      ordinate,
    );
    if (!closest) return;
    selectTransformStar(closest);
    if (currentJobId !== null) {
      void loadPlot(currentJobId);
      void loadImage(currentJobId);
    }
  };
  canvas.onmouseleave = () => {
    tooltip.style.display = 'none';
  };
}

async function loadImage(jobId: number): Promise<void> {
  const canvas = element<HTMLCanvasElement>('transform-image');
  const context = canvas.getContext('2d');
  if (!context) return;
  try {
    const [plot, imageResponse] = await Promise.all([
      api<PlotResponse>(`/api/transformation/jobs/${jobId}/plot`),
      fetch(`/api/transformation/jobs/${jobId}/image`),
    ]);
    if (!imageResponse.ok) {
      throw new Error(`Could not load field image (${imageResponse.status})`);
    }
    const image = new Image();
    image.src = URL.createObjectURL(await imageResponse.blob());
    await image.decode();
    canvas.width = image.naturalWidth;
    canvas.height = image.naturalHeight;
    if (imageViewportJobId !== jobId) {
      imageViewportJobId = jobId;
      imageZoom = 1;
      imageOffsetX = 0;
      imageOffsetY = 0;
    }
    const annotated = plot.points.filter(
      point => point.x_pixel !== null && point.y_pixel !== null,
    );
    const drawAnnotations = () => {
      context.setTransform(1, 0, 0, 1, 0, 0);
      context.clearRect(0, 0, canvas.width, canvas.height);
      context.save();
      context.setTransform(imageZoom, 0, 0, imageZoom, imageOffsetX, imageOffsetY);
      context.drawImage(image, 0, 0);
      context.font = `${12 / imageZoom}px sans-serif`;
      context.textBaseline = 'middle';
      for (const point of annotated) {
        const px = point.x_pixel as number;
        const py = canvas.height - (point.y_pixel as number);
        const selected = point.auid === selectedAuid;
        context.beginPath();
        context.arc(px, py, (selected ? 8 : 5) / imageZoom, 0, Math.PI * 2);
        context.fillStyle = point.excluded ? '#8b949e' : selected ? '#e3b341' : '#f85149';
        context.fill();
        context.strokeStyle = '#ffffff';
        context.lineWidth = (selected ? 2 : 1) / imageZoom;
        context.stroke();
        context.fillStyle = '#ffffff';
        context.fillText(point.auid, px + 9 / imageZoom, py);
      }
      context.restore();
      canvas.style.cursor = imageZoom > 1 ? 'grab' : 'crosshair';
      updateTransformImageZoomLabel();
    };
    drawAnnotations();
    redrawTransformImage = drawAnnotations;
    URL.revokeObjectURL(image.src);

    const tooltip = element('transform-image-tooltip');
    canvas.style.touchAction = 'none';
    let isPanning = false;
    let didPan = false;
    let panStartX = 0;
    let panStartY = 0;
    let offsetStartX = 0;
    let offsetStartY = 0;
    canvas.onmousemove = event => {
      const rect = canvas.getBoundingClientRect();
      const mouseX = ((event.clientX - rect.left) / rect.width) * canvas.width;
      const mouseY = ((event.clientY - rect.top) / rect.height) * canvas.height;
      if (isPanning) {
        tooltip.style.display = 'none';
        return;
      }
      let closest: PlotPoint | null = null;
      let closestDistance = 14;
      for (const point of annotated) {
        const distance = Math.hypot(
          ((point.x_pixel as number) * imageZoom + imageOffsetX - mouseX) *
            rect.width / canvas.width,
          ((canvas.height - (point.y_pixel as number)) * imageZoom + imageOffsetY - mouseY) *
            rect.height / canvas.height,
        );
        if (distance < closestDistance) {
          closest = point;
          closestDistance = distance;
        }
      }
      if (!closest) {
        tooltip.style.display = 'none';
        return;
      }
      tooltip.innerHTML =
        `<strong>${esc(closest.auid)}</strong><br>${closest.excluded ? 'Excluded' : 'Included'}<br><em>Click to select</em>`;
      tooltip.style.display = 'block';
      tooltip.style.left = `${Math.min(mouseX * rect.width / canvas.width + 12, rect.width - 180)}px`;
      tooltip.style.top = `${Math.max(mouseY * rect.height / canvas.height - 40, 8)}px`;
    };
    canvas.onwheel = event => {
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const anchorX = ((event.clientX - rect.left) / rect.width) * canvas.width;
      const anchorY = ((event.clientY - rect.top) / rect.height) * canvas.height;
      setTransformImageZoom(
        imageZoom * (event.deltaY < 0 ? 1.2 : 1 / 1.2),
        anchorX,
        anchorY,
      );
    };
    canvas.onpointerdown = event => {
      if (imageZoom <= 1 || event.button !== 0) return;
      isPanning = true;
      didPan = false;
      panStartX = event.clientX;
      panStartY = event.clientY;
      offsetStartX = imageOffsetX;
      offsetStartY = imageOffsetY;
      canvas.setPointerCapture(event.pointerId);
      canvas.style.cursor = 'grabbing';
      tooltip.style.display = 'none';
    };
    canvas.onpointermove = event => {
      if (!isPanning) return;
      const rect = canvas.getBoundingClientRect();
      const deltaX = ((event.clientX - panStartX) / rect.width) * canvas.width;
      const deltaY = ((event.clientY - panStartY) / rect.height) * canvas.height;
      if (Math.hypot(event.clientX - panStartX, event.clientY - panStartY) > 3) {
        didPan = true;
      }
      imageOffsetX = offsetStartX + deltaX;
      imageOffsetY = offsetStartY + deltaY;
      constrainTransformImagePan(canvas);
      drawAnnotations();
      canvas.style.cursor = 'grabbing';
    };
    const finishPan = (event: PointerEvent) => {
      if (!isPanning) return;
      isPanning = false;
      if (canvas.hasPointerCapture(event.pointerId)) {
        canvas.releasePointerCapture(event.pointerId);
      }
      canvas.style.cursor = imageZoom > 1 ? 'grab' : 'crosshair';
    };
    canvas.onpointerup = finishPan;
    canvas.onpointercancel = finishPan;
    canvas.onmouseleave = () => {
      tooltip.style.display = 'none';
    };
    canvas.onclick = event => {
      if (didPan) {
        didPan = false;
        return;
      }
      const rect = canvas.getBoundingClientRect();
      const mouseX = ((event.clientX - rect.left) / rect.width) * canvas.width;
      const mouseY = ((event.clientY - rect.top) / rect.height) * canvas.height;
      let closest: PlotPoint | null = null;
      let closestDistance = 14;
      for (const point of annotated) {
        const distance = Math.hypot(
          ((point.x_pixel as number) * imageZoom + imageOffsetX - mouseX) *
            rect.width / canvas.width,
          ((canvas.height - (point.y_pixel as number)) * imageZoom + imageOffsetY - mouseY) *
            rect.height / canvas.height,
        );
        if (distance < closestDistance) {
          closest = point;
          closestDistance = distance;
        }
      }
      if (!closest) return;
      selectTransformStar(closest);
      drawAnnotations();
      void loadPlot(jobId);
    };
  } catch (error) {
    canvas.parentElement!.innerHTML =
      `<div class="empty" style="color:var(--fail)">${esc(errorMessage(error))}</div>`;
  }
}

function constrainTransformImagePan(canvas: HTMLCanvasElement): void {
  imageOffsetX = Math.min(0, Math.max(canvas.width * (1 - imageZoom), imageOffsetX));
  imageOffsetY = Math.min(0, Math.max(canvas.height * (1 - imageZoom), imageOffsetY));
}

function setTransformImageZoom(zoom: number, anchorX: number, anchorY: number): void {
  const canvas = element<HTMLCanvasElement>('transform-image');
  const nextZoom = Math.max(1, Math.min(12, zoom));
  const imageX = (anchorX - imageOffsetX) / imageZoom;
  const imageY = (anchorY - imageOffsetY) / imageZoom;
  imageZoom = nextZoom;
  imageOffsetX = anchorX - imageX * imageZoom;
  imageOffsetY = anchorY - imageY * imageZoom;
  constrainTransformImagePan(canvas);
  redrawTransformImage?.();
}

export function zoomTransformImage(factor: number): void {
  const canvas = element<HTMLCanvasElement>('transform-image');
  setTransformImageZoom(
    imageZoom * factor,
    canvas.width / 2,
    canvas.height / 2,
  );
}

export function resetTransformImageView(): void {
  imageZoom = 1;
  imageOffsetX = 0;
  imageOffsetY = 0;
  redrawTransformImage?.();
}

function updateTransformImageZoomLabel(): void {
  const label = document.getElementById('transform-image-zoom');
  if (label) label.textContent = `${Math.round(imageZoom * 100)}%`;
}

function selectTransformStar(point: PlotPoint): void {
  selectedAuid = point.auid;
  selectedExcluded = point.excluded;
  element('transform-selected-star').textContent =
    `${point.auid} — ${point.excluded ? 'excluded' : 'included'}`;
  const toggle = element<HTMLButtonElement>('transform-toggle-star');
  toggle.disabled = false;
  toggle.textContent = point.excluded ? 'Include selected star' : 'Exclude selected star';
}

export async function toggleTransformStar(): Promise<void> {
  if (currentJobId === null || selectedAuid === null) return;
  try {
    await api(`/api/transformation/jobs/${currentJobId}/stars/${encodeURIComponent(selectedAuid)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ excluded: !selectedExcluded }),
    });
    selectedExcluded = !selectedExcluded;
    element('transform-selected-star').textContent =
      `${selectedAuid} — ${selectedExcluded ? 'excluded' : 'included'} (regenerate to update fit)`;
    element<HTMLButtonElement>('transform-toggle-star').textContent =
      selectedExcluded ? 'Include selected star' : 'Exclude selected star';
    await loadImage(currentJobId);
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

export async function regenerateTransform(): Promise<void> {
  if (currentJobId === null) return;
  try {
    await api(`/api/transformation/jobs/${currentJobId}/regenerate`, { method: 'POST' });
    const job = await api<TransformationJob>(`/api/transformation/jobs/${currentJobId}`);
    renderJob(job);
    toast('Transformation regenerated');
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

export async function saveTransformCoefficients(): Promise<void> {
  if (currentJobId === null) return;
  try {
    const result = await api<{
      config_path: string;
      coefficients: { tv_bv: number; tb_bv: number; tbv: number };
    }>(`/api/transformation/jobs/${currentJobId}/save-coefficients`, { method: 'POST' });
    toast(`Transformation coefficients saved to ${result.config_path}`);
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

export async function downloadTransformTg(): Promise<void> {
  if (currentJobId === null) return;
  try {
    const response = await fetch(
      `/api/transformation/jobs/${currentJobId}/tg-export`,
    );
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new Error(
        typeof error?.detail === 'string' ? error.detail : 'Failed to generate TG export',
      );
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `hikari-transform-${currentJobId}-tg.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast('TG/AIP4WIN export downloaded');
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

export async function deleteTransform(): Promise<void> {
  if (currentJobId === null) return;
  try {
    await api(`/api/transformation/jobs/${currentJobId}`, { method: 'DELETE' });
    currentJobId = null;
    element('transform-result').innerHTML = '<div class="empty">Run deleted.</div>';
    void loadPreviousJobs();
  } catch (error) {
    toast(errorMessage(error), true);
  }
}

export function initializeTransform(): void {
  void loadFields();
  void loadSourceSnr();
  void loadPreviousJobs();
}

Object.assign(window, {
  deleteTransform,
  downloadTransformTg,
  previewTransform,
  regenerateTransform,
  saveTransformCoefficients,
  selectTransformJob,
  showTransform,
  startTransform,
  toggleTransformStar,
  zoomTransformImage,
  resetTransformImageView,
});

initializeTransform();
