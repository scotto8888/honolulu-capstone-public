// Honolulu 311 Explorer v2 — Interactive Map, Timeline, Analytics Drawer & NB Overlay

const OAHU_CENTER = [21.3069, -157.8583];
const OAHU_BOUNDS = { minLat: 21.20, maxLat: 21.75, minLon: -158.35, maxLon: -157.60 };

// Basemaps
const streetLayer = L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  attribution: "&copy; OpenStreetMap contributors",
  maxZoom: 19,
});

const darkLayer = L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
  attribution: "&copy; OpenStreetMap &copy; CARTO",
  maxZoom: 19,
});

const satelliteLayer = L.tileLayer(
  "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
  {
    attribution: "Tiles &copy; Esri",
    maxZoom: 19,
  }
);

const map = L.map("map", {
  center: OAHU_CENTER,
  zoom: 12,
  layers: [streetLayer],
});

L.control.layers(
  { Street: streetLayer, Dark: darkLayer, Satellite: satelliteLayer },
  {},
  { position: "topright" }
).addTo(map);

// Application State
const state = {
  viewMode: "cluster", // 'cluster' | 'heat'
  nbOverlayEnabled: false,
  selectedBoardNum: null,
  selectedBoardName: null,
  selectedBoardPage: null,
  nbGeoJson: null,
  nbLayer: null,
  rawFeatures: [],
  visibleFeatures: [],
  clusterGroup: null,
  heatLayer: null,
  userMarker: null,
  activeDaysPreset: "",
  charts: {},
  analyticsOpen: false,
};

// Utilities
function escapeHtml(value) {
  if (value === null || value === undefined) return "";
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function parseUtcDate(isoStr) {
  if (!isoStr) return null;
  const normalized = /([zZ]|[+-]\d{2}:\d{2})$/.test(isoStr) ? isoStr : `${isoStr}Z`;
  const dt = new Date(normalized);
  return Number.isNaN(dt.getTime()) ? null : dt;
}

function formatHstDateTime(isoStr) {
  const dt = parseUtcDate(isoStr);
  if (!dt) return "Unknown date";
  return dt.toLocaleString("en-US", {
    timeZone: "Pacific/Honolulu",
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  }) + " HST";
}

function formatDurationHours(hours) {
  if (hours === null || hours === undefined) return null;
  if (hours < 24) return `${hours.toFixed(1)}h`;
  return `${(hours / 24).toFixed(1)}d`;
}

function formatRelativeTime(isoStr) {
  const dt = parseUtcDate(isoStr);
  if (!dt) return "never";
  const diffMin = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
  if (diffMin < 2) return "just now";
  if (diffMin < 60) return `${diffMin}m ago`;
  const diffHr = Math.round(diffMin / 60);
  if (diffHr < 48) return `${diffHr}h ago`;
  return `${Math.round(diffHr / 24)}d ago`;
}

function statusClass(statusName) {
  const s = (statusName || "").toLowerCase();
  if (s === "in progress") return "progress";
  if (s === "closed" || s === "completed" || s === "resolved") return "closed";
  if (s === "canceled" || s === "cancelled") return "canceled";
  if (s === "aged out") return "aged";
  return "open";
}

function debounce(fn, delay) {
  let timer;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), delay);
  };
}

let toastTimer = null;
function showToast(msg, durationMs = 3500) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), durationMs);
}

// Client-side Ray-Casting Point-in-Polygon (GeoJSON [lon, lat] rings)
function pointInRing(lon, lat, ring) {
  let inside = false;
  for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
    const xi = ring[i][0];
    const yi = ring[i][1];
    const xj = ring[j][0];
    const yj = ring[j][1];
    const intersect = yi > lat !== yj > lat && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi;
    if (intersect) inside = !inside;
  }
  return inside;
}

function pointInGeometry(lon, lat, geometry) {
  if (!geometry) return false;
  if (geometry.type === "Polygon") {
    if (!pointInRing(lon, lat, geometry.coordinates[0])) return false;
    for (let i = 1; i < geometry.coordinates.length; i++) {
      if (pointInRing(lon, lat, geometry.coordinates[i])) return false;
    }
    return true;
  }
  if (geometry.type === "MultiPolygon") {
    return geometry.coordinates.some((poly) => {
      if (!pointInRing(lon, lat, poly[0])) return false;
      for (let i = 1; i < poly.length; i++) {
        if (pointInRing(lon, lat, poly[i])) return false;
      }
      return true;
    });
  }
  return false;
}

function filterFeaturesBySelectedBoard(features) {
  if (!state.selectedBoardNum || !state.nbGeoJson) return features;
  const boardPolygons = state.nbGeoJson.features.filter(
    (f) => String(f.properties.board_num) === String(state.selectedBoardNum)
  );
  if (!boardPolygons.length) return features;
  return features.filter((feat) => {
    const [lon, lat] = feat.geometry.coordinates;
    return boardPolygons.some((poly) => pointInGeometry(lon, lat, poly.geometry));
  });
}

// URL State Sync
function readFiltersFromInputs() {
  return {
    category: document.getElementById("categoryFilter").value,
    status: document.getElementById("statusFilter").value,
    city: document.getElementById("cityFilter").value,
    zip: document.getElementById("zipFilter").value,
    desc: document.getElementById("searchDescription").value.trim(),
    start: document.getElementById("startDate").value,
    end: document.getElementById("endDate").value,
  };
}

function syncUrlFromState() {
  const f = readFiltersFromInputs();
  const params = new URLSearchParams();
  if (f.category) params.set("category", f.category);
  if (f.status && f.status !== "active") params.set("status", f.status);
  if (f.city) params.set("city", f.city);
  if (f.zip) params.set("zip", f.zip);
  if (f.desc) params.set("desc", f.desc);
  if (state.activeDaysPreset) {
    params.set("days", state.activeDaysPreset);
  } else {
    if (f.start) params.set("start", f.start);
    if (f.end) params.set("end", f.end);
  }
  if (state.viewMode !== "cluster") params.set("view", state.viewMode);
  if (state.selectedBoardNum) params.set("nb", String(state.selectedBoardNum));

  const qs = params.toString();
  const nextUrl = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
  window.history.replaceState({}, "", nextUrl);
}

function applyDatePreset(daysStr) {
  state.activeDaysPreset = daysStr;
  document.querySelectorAll(".preset-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.days === daysStr);
  });

  const startEl = document.getElementById("startDate");
  const endEl = document.getElementById("endDate");
  if (!daysStr) {
    startEl.value = "";
    endEl.value = "";
    return;
  }
  const days = parseInt(daysStr, 10);
  const now = new Date();
  const start = new Date(now.getTime() - days * 86400000);
  startEl.value = start.toISOString().slice(0, 10);
  endEl.value = now.toISOString().slice(0, 10);
}

// Health / Sync Badge
async function loadHealthBadge() {
  const badge = document.getElementById("syncStatusBadge");
  const textEl = document.getElementById("syncStatusText");
  try {
    const resp = await fetch("/api/health");
    const data = await resp.json();
    const ing = data.last_ingestion || {};
    const archived = (data.counts && data.counts.archived_requests_total) || 0;

    badge.classList.remove("stale", "failed");
    if (ing.run_status === "FAILED") {
      badge.classList.add("failed");
      textEl.textContent = "Last sync failed";
      badge.title = `Last ingestion run failed. Archived history: ${archived.toLocaleString()} requests.`;
    } else if (ing.is_stale) {
      badge.classList.add("stale");
      textEl.textContent = `Stale (${formatRelativeTime(ing.finished_at)})`;
      badge.title = `Data may be stale (>36h). Last synced ${formatHstDateTime(ing.finished_at)}.`;
    } else {
      textEl.textContent = `Synced ${formatRelativeTime(ing.finished_at)}`;
      badge.title = `Last synced ${formatHstDateTime(ing.finished_at)} · ${archived.toLocaleString()} archived historical requests`;
    }
  } catch (err) {
    badge.classList.add("failed");
    textEl.textContent = "Health unavailable";
  }
}

// Dynamic Filter Dropdowns
async function loadFilterOptions(initialUrlParams) {
  try {
    const resp = await fetch("/api/filters");
    const data = await resp.json();

    const populate = (selectId, items, defaultLabel) => {
      const sel = document.getElementById(selectId);
      sel.innerHTML = "";
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = defaultLabel;
      sel.appendChild(defOpt);
      (items || []).forEach((item) => {
        const opt = document.createElement("option");
        opt.value = item.name;
        opt.textContent = `${item.name} (${item.count})`;
        sel.appendChild(opt);
      });
    };

    populate("categoryFilter", data.categories, "All Categories");
    populate("cityFilter", data.cities, "All Areas");
    populate("zipFilter", data.zip_codes, "All ZIPs");

    // Restore dropdown values from URL if present
    if (initialUrlParams.get("category")) {
      document.getElementById("categoryFilter").value = initialUrlParams.get("category");
    }
    if (initialUrlParams.get("city")) {
      document.getElementById("cityFilter").value = initialUrlParams.get("city");
    }
    if (initialUrlParams.get("zip")) {
      document.getElementById("zipFilter").value = initialUrlParams.get("zip");
    }
  } catch (err) {
    console.error("Failed to load filter options:", err);
  }
}

// Map Rendering (Clusters & Heatmap)
function buildPopupHtml(props) {
  const cls = statusClass(props.status);
  const addrParts = [props.street_address, props.city, props.zip_code].filter(Boolean);
  const addrLine = addrParts.length ? escapeHtml(addrParts.join(", ")) : "Location on Oʻahu";
  const precisionBadge =
    props.geocode_precision === "zip_centroid"
      ? '<span class="precision-tag">Approx. ZIP area</span>'
      : "";
  const reqDate = formatHstDateTime(props.requested_datetime);
  const desc = props.description ? escapeHtml(props.description) : "No description provided.";

  return `
    <div class="req-popup" data-request-id="${escapeHtml(props.id)}">
      <div class="popup-header">
        <span class="popup-badge badge-${cls}">${escapeHtml(props.status || "Unknown")}</span>
        <span class="popup-id">${escapeHtml(props.source_request_id || `#${props.id}`)}</span>
      </div>
      <div class="popup-title">${escapeHtml(props.service || "Service Request")}</div>
      <div class="popup-meta">
        <div>${addrLine}${precisionBadge}</div>
        <div>Reported: ${escapeHtml(reqDate)}</div>
      </div>
      <div class="popup-desc">${desc}</div>
      <div class="popup-timeline" id="timeline-box-${escapeHtml(props.id)}">
        <div class="timeline-heading"><span>Status History</span></div>
        <div style="color:#64748b;">Loading timeline...</div>
      </div>
    </div>
  `;
}

async function loadPopupTimeline(requestId) {
  const box = document.getElementById(`timeline-box-${requestId}`);
  if (!box) return;
  try {
    const resp = await fetch(`/api/requests/${encodeURIComponent(requestId)}/timeline`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();

    let durationText = "";
    if (data.is_closed && data.resolution_hours !== null) {
      durationText = `Resolved in ${formatDurationHours(data.resolution_hours)}`;
    } else if (!data.is_closed && data.age_hours !== null) {
      durationText = `Open ${formatDurationHours(data.age_hours)}`;
    }

    const itemsHtml = (data.events || [])
      .map((ev) => {
        const label = ev.old_status
          ? `${escapeHtml(ev.old_status)} → ${escapeHtml(ev.new_status)}`
          : `Opened (${escapeHtml(ev.new_status)})`;
        const ts = escapeHtml(formatHstDateTime(ev.changed_at));
        return `<li><strong>${label}</strong> · ${ts}</li>`;
      })
      .join("");

    box.innerHTML = `
      <div class="timeline-heading">
        <span>Status History</span>
        ${durationText ? `<span class="timeline-duration">${escapeHtml(durationText)}</span>` : ""}
      </div>
      <ul class="timeline-list">
        ${itemsHtml || "<li>No status events recorded yet.</li>"}
      </ul>
    `;
  } catch (err) {
    box.innerHTML = `<div class="timeline-heading"><span>Status History</span></div><div style="color:#dc2626;">Could not load timeline.</div>`;
  }
}

function renderMapLayers() {
  if (state.clusterGroup) {
    map.removeLayer(state.clusterGroup);
    state.clusterGroup = null;
  }
  if (state.heatLayer) {
    map.removeLayer(state.heatLayer);
    state.heatLayer = null;
  }

  state.visibleFeatures = filterFeaturesBySelectedBoard(state.rawFeatures);
  const countBadge = document.getElementById("resultCountBadge");
  const totalTxt = state.visibleFeatures.length.toLocaleString();
  countBadge.textContent = state.selectedBoardNum
    ? `Showing ${totalTxt} in NB #${state.selectedBoardNum}`
    : `Showing ${totalTxt} request${state.visibleFeatures.length === 1 ? "" : "s"}`;

  if (state.viewMode === "heat") {
    const heatPoints = state.visibleFeatures.map((f) => [
      f.geometry.coordinates[1],
      f.geometry.coordinates[0],
      0.8,
    ]);
    state.heatLayer = L.heatLayer(heatPoints, {
      radius: 22,
      blur: 18,
      maxZoom: 16,
    }).addTo(map);
    return;
  }

  const clusterGroup = L.markerClusterGroup({
    chunkedLoading: true,
    maxClusterRadius: 48,
    spiderfyOnMaxZoom: true,
    showCoverageOnHover: false,
  });

  const markers = state.visibleFeatures.map((feature) => {
    const [lon, lat] = feature.geometry.coordinates;
    const props = feature.properties;
    const cls = statusClass(props.status);
    const icon = L.divIcon({
      className: "",
      html: `<div class="custom-pin pin-${cls}"></div>`,
      iconSize: [14, 14],
      iconAnchor: [7, 7],
    });
    const marker = L.marker([lat, lon], { icon });
    marker.bindPopup(buildPopupHtml(props), { maxWidth: 320 });
    marker.on("popupopen", () => loadPopupTimeline(props.id));
    return marker;
  });

  clusterGroup.addLayers(markers);
  clusterGroup.addTo(map);
  state.clusterGroup = clusterGroup;
}

// Fetch Requests from Backend
async function applyFilters() {
  syncUrlFromState();
  const f = readFiltersFromInputs();
  const params = new URLSearchParams();
  if (f.category) params.set("category", f.category);
  if (f.status) params.set("status", f.status);
  if (f.city) params.set("city", f.city);
  if (f.zip) params.set("zip", f.zip);
  if (f.desc) params.set("desc", f.desc);
  if (f.start) params.set("start", f.start);
  if (f.end) params.set("end", f.end);

  try {
    const resp = await fetch(`/api/requests?${params.toString()}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    state.rawFeatures = data.features || [];
    renderMapLayers();
    if (state.analyticsOpen) {
      loadAnalytics();
    }
  } catch (err) {
    console.error("Failed to fetch requests:", err);
    showToast("Could not load 311 requests. Please retry.");
  }
}

// Honolulu Neighborhood Board Overlay
function styleNbFeature(feature) {
  const isSelected =
    state.selectedBoardNum &&
    String(feature.properties.board_num) === String(state.selectedBoardNum);
  return {
    color: isSelected ? "#0f766e" : "#0284c7",
    weight: isSelected ? 2.5 : 1.2,
    fillColor: isSelected ? "#14b8a6" : "#38bdf8",
    fillOpacity: isSelected ? 0.24 : 0.06,
  };
}

function updateBoardChip() {
  const chip = document.getElementById("activeBoardChip");
  const label = document.getElementById("activeBoardLabel");
  const link = document.getElementById("activeBoardLink");

  if (!state.selectedBoardNum) {
    chip.classList.add("hidden");
    return;
  }
  label.textContent = `Neighborhood Board #${state.selectedBoardNum}: ${state.selectedBoardName || "Honolulu"}`;
  if (state.selectedBoardPage) {
    link.href = state.selectedBoardPage;
    link.classList.remove("hidden");
  } else {
    link.classList.add("hidden");
  }
  chip.classList.remove("hidden");
}

function selectNeighborhoodBoard(boardNum, boardName, boardPage, fitToBounds = true) {
  if (String(state.selectedBoardNum) === String(boardNum)) {
    state.selectedBoardNum = null;
    state.selectedBoardName = null;
    state.selectedBoardPage = null;
  } else {
    state.selectedBoardNum = boardNum;
    state.selectedBoardName = boardName;
    state.selectedBoardPage = boardPage;
  }

  if (state.nbLayer) {
    state.nbLayer.setStyle(styleNbFeature);
    if (fitToBounds && state.selectedBoardNum) {
      const matchingLayers = [];
      state.nbLayer.eachLayer((lyr) => {
        if (String(lyr.feature.properties.board_num) === String(state.selectedBoardNum)) {
          matchingLayers.push(lyr);
        }
      });
      if (matchingLayers.length) {
        const group = L.featureGroup(matchingLayers);
        map.fitBounds(group.getBounds(), { padding: [30, 30] });
      }
    }
  }

  updateBoardChip();
  syncUrlFromState();
  renderMapLayers();
}

async function ensureNbGeoJsonLoaded() {
  if (state.nbGeoJson) return state.nbGeoJson;
  const resp = await fetch("/static/data/neighborhood_boards.geojson");
  if (!resp.ok) throw new Error("Failed to load Neighborhood Boards GeoJSON");
  state.nbGeoJson = await resp.json();
  return state.nbGeoJson;
}

async function toggleNeighborhoodOverlay(forceEnable = null) {
  const next = forceEnable !== null ? forceEnable : !state.nbOverlayEnabled;
  state.nbOverlayEnabled = next;
  const btn = document.getElementById("toggleNbOverlay");
  btn.classList.toggle("active", next);

  if (!next) {
    if (state.nbLayer) {
      map.removeLayer(state.nbLayer);
      state.nbLayer = null;
    }
    return;
  }

  try {
    const geojson = await ensureNbGeoJsonLoaded();
    if (state.nbLayer) map.removeLayer(state.nbLayer);

    state.nbLayer = L.geoJSON(geojson, {
      style: styleNbFeature,
      onEachFeature: (feature, layer) => {
        const p = feature.properties;
        const label = `NB #${p.board_num}: ${p.towns || "Honolulu"}${p.sd_desc ? ` (${p.sd_desc})` : ""}`;
        layer.bindTooltip(escapeHtml(label), { sticky: true });
        layer.on("mouseover", () => {
          layer.setStyle({ fillOpacity: 0.22, weight: 2 });
        });
        layer.on("mouseout", () => {
          if (state.nbLayer) state.nbLayer.resetStyle(layer);
        });
        layer.on("click", () => {
          selectNeighborhoodBoard(p.board_num, p.towns, p.Board_Page, true);
        });
      },
    }).addTo(map);
    state.nbLayer.bringToBack();
  } catch (err) {
    console.error(err);
    state.nbOverlayEnabled = false;
    btn.classList.remove("active");
    showToast("Could not load Neighborhood Board boundaries.");
  }
}

// Export CSV / GeoJSON
function triggerDownload(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function exportFiltered(format) {
  if (state.selectedBoardNum) {
    if (format === "geojson") {
      const fc = { type: "FeatureCollection", features: state.visibleFeatures };
      triggerDownload(
        new Blob([JSON.stringify(fc, null, 2)], { type: "application/geo+json" }),
        `honolulu_311_nb${state.selectedBoardNum}.geojson`
      );
      return;
    }
    const headers = [
      "source_request_id",
      "request_type",
      "status",
      "requested_datetime",
      "closed_at",
      "street_address",
      "city",
      "zip_code",
      "latitude",
      "longitude",
      "geocode_precision",
      "description",
    ];
    const csvEscape = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const lines = [headers.join(",")];
    state.visibleFeatures.forEach((f) => {
      const p = f.properties;
      const [lon, lat] = f.geometry.coordinates;
      lines.push(
        [
          p.source_request_id,
          p.service,
          p.status,
          p.requested_datetime || "",
          p.closed_at || "",
          p.street_address || "",
          p.city || "",
          p.zip_code || "",
          lat,
          lon,
          p.geocode_precision || "",
          p.description || "",
        ]
          .map(csvEscape)
          .join(",")
      );
    });
    triggerDownload(
      new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" }),
      `honolulu_311_nb${state.selectedBoardNum}.csv`
    );
    return;
  }

  const f = readFiltersFromInputs();
  const params = new URLSearchParams();
  if (f.category) params.set("category", f.category);
  if (f.status) params.set("status", f.status);
  if (f.city) params.set("city", f.city);
  if (f.zip) params.set("zip", f.zip);
  if (f.desc) params.set("desc", f.desc);
  if (f.start) params.set("start", f.start);
  if (f.end) params.set("end", f.end);
  params.set("format", format);
  window.location.href = `/api/requests?${params.toString()}`;
}

// Near Me Geolocation
function handleNearMe() {
  if (!navigator.geolocation) {
    showToast("Geolocation is not supported by your browser.");
    return;
  }
  showToast("Locating you on Oʻahu...", 2000);
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      const { latitude, longitude } = pos.coords;
      const onOahu =
        latitude >= OAHU_BOUNDS.minLat &&
        latitude <= OAHU_BOUNDS.maxLat &&
        longitude >= OAHU_BOUNDS.minLon &&
        longitude <= OAHU_BOUNDS.maxLon;
      if (!onOahu) {
        showToast("You appear to be outside Oʻahu — keeping map centered on Honolulu.");
        return;
      }
      if (state.userMarker) map.removeLayer(state.userMarker);
      const icon = L.divIcon({
        className: "",
        html: '<div class="user-loc-pin"></div>',
        iconSize: [16, 16],
        iconAnchor: [8, 8],
      });
      state.userMarker = L.marker([latitude, longitude], { icon })
        .addTo(map)
        .bindPopup("<strong>Your Location</strong>");
      map.setView([latitude, longitude], 15);
    },
    () => showToast("Location permission was denied or unavailable."),
    { enableHighAccuracy: false, timeout: 8000 }
  );
}

// Civic Insights & Analytics Drawer (Chart.js)
function renderChart(key, canvasId, config) {
  if (state.charts[key]) {
    state.charts[key].destroy();
  }
  const ctx = document.getElementById(canvasId).getContext("2d");
  state.charts[key] = new Chart(ctx, config);
}

async function loadAnalytics() {
  const f = readFiltersFromInputs();
  const params = new URLSearchParams();
  if (f.category) params.set("category", f.category);
  if (f.city) params.set("city", f.city);
  if (f.zip) params.set("zip", f.zip);

  const scopeParts = [f.category, f.city, f.zip].filter(Boolean);
  document.getElementById("analyticsScopeNote").textContent = scopeParts.length
    ? `Filtered: ${scopeParts.join(" · ")}`
    : "Island-wide live + archived 311 history";

  try {
    const resp = await fetch(`/api/analytics?${params.toString()}`);
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    const k = data.kpis;

    document.getElementById("kpiLiveTotal").textContent = k.live_total.toLocaleString();
    document.getElementById("kpiLiveOpen").textContent = k.live_open.toLocaleString();
    document.getElementById("kpiAllTime").textContent = k.all_time_total.toLocaleString();
    document.getElementById("kpiAvgRes").textContent =
      k.avg_resolution_hours !== null ? formatDurationHours(k.avg_resolution_hours) : "Collecting";

    // Chart 1: Top Active Categories (stacked Open vs Closed)
    const topCats = data.live_top_categories || [];
    renderChart("topCategories", "topCategoriesChart", {
      type: "bar",
      data: {
        labels: topCats.map((c) => (c.category.length > 26 ? `${c.category.slice(0, 24)}…` : c.category)),
        datasets: [
          { label: "Open / Active", data: topCats.map((c) => c.open), backgroundColor: "#f59e0b" },
          { label: "Closed", data: topCats.map((c) => c.closed), backgroundColor: "#10b981" },
        ],
      },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        scales: { x: { stacked: true, beginAtZero: true }, y: { stacked: true } },
        plugins: { legend: { position: "bottom" } },
      },
    });

    // Chart 2: Live Status Breakdown
    const statuses = data.status_breakdown || [];
    const colorMap = {
      open: "#f59e0b",
      progress: "#0284c7",
      closed: "#10b981",
      canceled: "#64748b",
      aged: "#8b5cf6",
    };
    renderChart("statusBreakdown", "statusBreakdownChart", {
      type: "doughnut",
      data: {
        labels: statuses.map((s) => s.status),
        datasets: [
          {
            data: statuses.map((s) => s.count),
            backgroundColor: statuses.map((s) => colorMap[statusClass(s.status)] || "#94a3b8"),
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: { legend: { position: "right" } },
      },
    });

    // Chart 3: Historical Monthly Trends
    const trends = data.monthly_trends || [];
    renderChart("monthlyTrends", "monthlyTrendsChart", {
      type: "bar",
      data: {
        labels: trends.map((m) => m.year_month),
        datasets: [
          { label: "Closed", data: trends.map((m) => m.closed), backgroundColor: "#10b981" },
          { label: "Open / Other", data: trends.map((m) => m.open_or_other), backgroundColor: "#0284c7" },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: { x: { stacked: true }, y: { stacked: true, beginAtZero: true } },
        plugins: { legend: { position: "bottom" } },
      },
    });

    // Chart 4: Resolution Time by Category
    const resCats = data.resolution_by_category || [];
    const emptyEl = document.getElementById("resolutionEmptyState");
    const wrapEl = document.getElementById("resolutionChartWrap");
    if (!resCats.length) {
      emptyEl.classList.remove("hidden");
      wrapEl.classList.add("hidden");
    } else {
      emptyEl.classList.add("hidden");
      wrapEl.classList.remove("hidden");
      renderChart("resolutionCategory", "resolutionCategoryChart", {
        type: "bar",
        data: {
          labels: resCats.map((c) => (c.category.length > 26 ? `${c.category.slice(0, 24)}…` : c.category)),
          datasets: [
            {
              label: "Avg Resolution (hrs)",
              data: resCats.map((c) => c.avg_hours),
              backgroundColor: "#0d9488",
            },
          ],
        },
        options: {
          indexAxis: "y",
          responsive: true,
          maintainAspectRatio: false,
          scales: { x: { beginAtZero: true } },
          plugins: { legend: { display: false } },
        },
      });
    }
  } catch (err) {
    console.error("Failed to load analytics:", err);
    showToast("Could not load civic analytics.");
  }
}

function setAnalyticsDrawer(open) {
  state.analyticsOpen = open;
  const drawer = document.getElementById("analytics-drawer");
  drawer.classList.toggle("closed", !open);
  if (open) {
    loadAnalytics();
  }
}

// Wire Event Listeners & Boot
const debouncedFilter = debounce(applyFilters, 300);

["categoryFilter", "statusFilter", "cityFilter", "zipFilter"].forEach((id) => {
  document.getElementById(id).addEventListener("change", applyFilters);
});

document.getElementById("searchDescription").addEventListener("input", debouncedFilter);

["startDate", "endDate"].forEach((id) => {
  document.getElementById(id).addEventListener("change", () => {
    state.activeDaysPreset = "";
    document.querySelectorAll(".preset-btn").forEach((b) => b.classList.remove("active"));
    applyFilters();
  });
});

document.querySelectorAll(".preset-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    applyDatePreset(btn.dataset.days);
    applyFilters();
  });
});

document.getElementById("clearFilters").addEventListener("click", () => {
  document.getElementById("categoryFilter").value = "";
  document.getElementById("statusFilter").value = "active";
  document.getElementById("cityFilter").value = "";
  document.getElementById("zipFilter").value = "";
  document.getElementById("searchDescription").value = "";
  applyDatePreset("");
  if (state.selectedBoardNum) {
    state.selectedBoardNum = null;
    state.selectedBoardName = null;
    state.selectedBoardPage = null;
    updateBoardChip();
    if (state.nbLayer) state.nbLayer.setStyle(styleNbFeature);
  }
  map.setView(OAHU_CENTER, 12);
  applyFilters();
});

document.querySelectorAll(".seg-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.viewMode = btn.dataset.view;
    document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
    syncUrlFromState();
    renderMapLayers();
  });
});

document.getElementById("toggleNbOverlay").addEventListener("click", () => toggleNeighborhoodOverlay());
document.getElementById("clearBoardFilter").addEventListener("click", () => {
  selectNeighborhoodBoard(state.selectedBoardNum, null, null, false);
});

document.getElementById("nearMeBtn").addEventListener("click", handleNearMe);

// Export dropdown menu
const exportMenuBtn = document.getElementById("exportMenuBtn");
const exportMenu = document.getElementById("exportMenu");
const exportDropdown = document.getElementById("exportDropdown");

function setExportMenuOpen(open) {
  exportMenu.classList.toggle("hidden", !open);
  exportMenuBtn.setAttribute("aria-expanded", String(open));
}

exportMenuBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  setExportMenuOpen(exportMenu.classList.contains("hidden"));
});

document.addEventListener("click", (e) => {
  if (!exportDropdown.contains(e.target)) {
    setExportMenuOpen(false);
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    setExportMenuOpen(false);
  }
});

document.getElementById("exportCsvBtn").addEventListener("click", () => {
  setExportMenuOpen(false);
  exportFiltered("csv");
});
document.getElementById("exportGeojsonBtn").addEventListener("click", () => {
  setExportMenuOpen(false);
  exportFiltered("geojson");
});

document.getElementById("toggleAnalyticsBtn").addEventListener("click", () => {
  setAnalyticsDrawer(!state.analyticsOpen);
});
document.getElementById("closeAnalyticsBtn").addEventListener("click", () => setAnalyticsDrawer(false));

document.getElementById("toggleFiltersBtn").addEventListener("click", (e) => {
  const bar = document.getElementById("filter-bar");
  const collapsed = bar.classList.toggle("collapsed");
  e.currentTarget.setAttribute("aria-expanded", String(!collapsed));
  e.currentTarget.classList.toggle("active", !collapsed);
  // Let Leaflet recalculate map height after filter bar toggles
  setTimeout(() => map.invalidateSize(), 50);
});

// Collapsible Status Legend + auto-hide when a request popup opens
const legendToggleBtn = document.getElementById("legendToggleBtn");
const legendBody = document.getElementById("legendBody");
const LEGEND_STORAGE_KEY = "hnl311_legend_state";

function setLegendOpen(open, persist = false) {
  legendBody.classList.toggle("hidden", !open);
  legendToggleBtn.setAttribute("aria-expanded", String(open));
  if (persist) {
    try {
      window.localStorage.setItem(LEGEND_STORAGE_KEY, open ? "open" : "closed");
    } catch (_) {
      // Ignore storage errors in private browsing modes
    }
  }
}

legendToggleBtn.addEventListener("click", () => {
  const nextOpen = legendBody.classList.contains("hidden");
  setLegendOpen(nextOpen, true);
});

// Auto-collapse legend whenever a 311 request popup opens so it never blocks reading
map.on("popupopen", () => setLegendOpen(false, false));

(function initLegendState() {
  let saved = null;
  try {
    saved = window.localStorage.getItem(LEGEND_STORAGE_KEY);
  } catch (_) {
    saved = null;
  }
  if (saved === "open") {
    setLegendOpen(true, false);
  } else if (saved === "closed") {
    setLegendOpen(false, false);
  } else {
    // Default collapsed on tablets & phones (<= 1024px), expanded on larger desktops
    setLegendOpen(window.innerWidth > 1024, false);
  }
})();

// Initial Boot: restore URL params, load health + filters + requests
(async function init() {
  const params = new URLSearchParams(window.location.search);

  if (params.get("status")) {
    document.getElementById("statusFilter").value = params.get("status");
  }
  if (params.get("desc")) {
    document.getElementById("searchDescription").value = params.get("desc");
  }
  if (params.get("days")) {
    applyDatePreset(params.get("days"));
  } else {
    if (params.get("start")) document.getElementById("startDate").value = params.get("start");
    if (params.get("end")) document.getElementById("endDate").value = params.get("end");
  }
  if (params.get("view") === "heat") {
    state.viewMode = "heat";
    document.getElementById("modeClusters").classList.remove("active");
    document.getElementById("modeHeatmap").classList.add("active");
  }

  await Promise.all([loadHealthBadge(), loadFilterOptions(params)]);

  const urlNb = params.get("nb");
  if (urlNb) {
    await toggleNeighborhoodOverlay(true);
    if (state.nbGeoJson) {
      const match = state.nbGeoJson.features.find(
        (f) => String(f.properties.board_num) === String(urlNb)
      );
      if (match) {
        state.selectedBoardNum = match.properties.board_num;
        state.selectedBoardName = match.properties.towns;
        state.selectedBoardPage = match.properties.Board_Page;
        updateBoardChip();
        if (state.nbLayer) state.nbLayer.setStyle(styleNbFeature);
      }
    }
  }

  await applyFilters();
})();
