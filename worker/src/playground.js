// The playground page served at GET /: one self-contained HTML string (inline CSS and JS, no build step).
import { STATE_NAMES } from './states.js';

const stateOptions = Object.entries(STATE_NAMES)
  .sort((a, b) => a[1].localeCompare(b[1]))
  .map(([code, name]) => `<option value="${code}">${name} (${code})</option>`)
  .join('');

export const PLAYGROUND_HTML = `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Address geocoder playground</title>
<link rel="stylesheet" href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css">
<style>
:root {
  color-scheme: light dark;
  --bg: #ffffff; --panel: #f6f7f9; --text: #1b1f24; --muted: #5d6673; --border: #d3d8df;
  --accent: #0b5fd6; --accent-text: #ffffff; --hover: #e9eef7; --error: #b3261e;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171b; --panel: #1c2026; --text: #e6e9ee; --muted: #9aa4b2; --border: #323944;
    --accent: #6ea8ff; --accent-text: #0b1220; --hover: #262d38; --error: #ff8a80;
  }
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  display: flex; flex-direction: column;
}
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
header { padding: 14px 16px 10px; border-bottom: 1px solid var(--border); }
h1 { margin: 0 0 2px; font-size: 1.25rem; }
header p { margin: 0; color: var(--muted); }
main { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.side { display: flex; flex-direction: column; min-height: 0; padding: 12px 16px; gap: 10px; overflow: auto; }
.map-wrap { position: relative; min-height: 320px; flex: 1; border-top: 1px solid var(--border); }
#map { position: absolute; inset: 0; }
@media (min-width: 860px) {
  main { flex-direction: row; }
  .side { width: 440px; flex: none; border-right: 1px solid var(--border); }
  .map-wrap { border-top: 0; }
}
form { display: flex; gap: 8px; flex-wrap: wrap; }
input[type=search], select, button {
  font: inherit; color: var(--text); background: var(--bg);
  border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px;
}
input[type=search] { flex: 1 1 220px; min-width: 0; }
select { flex: 0 1 170px; }
button { cursor: pointer; }
button:hover { background: var(--hover); }
.examples { font-size: 0.875rem; color: var(--muted); display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: center; }
.examples button { padding: 2px 8px; font-size: 0.85rem; border-radius: 999px; background: var(--panel); }
.stats { font-size: 0.85rem; color: var(--muted); min-height: 1.3em; font-variant-numeric: tabular-nums; }
.status { color: var(--muted); padding: 8px 0; }
.status.error { color: var(--error); }
ul#results { list-style: none; margin: 0; padding: 0; border: 1px solid var(--border); border-radius: 6px; }
ul#results:empty { display: none; }
#results li { padding: 8px 10px; cursor: pointer; border-bottom: 1px solid var(--border); }
#results li:last-child { border-bottom: 0; }
#results li:hover, #results li.active { background: var(--hover); }
#results li[aria-selected=true] { box-shadow: inset 3px 0 0 var(--accent); }
#results li:focus-visible { outline-offset: -2px; }
.label { display: block; }
.meta { display: block; font-size: 0.8rem; color: var(--muted); }
details { border: 1px solid var(--border); border-radius: 6px; background: var(--panel); }
summary { cursor: pointer; padding: 8px 10px; }
.raw { padding: 0 10px 10px; }
.urlrow { display: flex; gap: 6px; margin-bottom: 8px; }
.urlrow code { flex: 1; min-width: 0; overflow-wrap: anywhere; padding: 6px 8px; background: var(--bg); border: 1px solid var(--border); border-radius: 6px; font-size: 0.8rem; }
pre { margin: 0; max-height: 300px; overflow: auto; padding: 8px; background: var(--bg); border: 1px solid var(--border); border-radius: 6px; font-size: 0.78rem; }
.marker {
  width: 16px; height: 16px; border-radius: 50%; background: var(--accent);
  border: 2px solid var(--accent-text); box-shadow: 0 0 0 1px var(--accent); cursor: pointer; padding: 0;
}
.marker.active { width: 22px; height: 22px; background: var(--error); box-shadow: 0 0 0 2px var(--error); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
</style>
</head>
<body>
<header>
  <h1>Address geocoder playground</h1>
  <p>Search US addresses from OpenAddresses and the National Address Database.</p>
</header>
<main>
  <section class="side" aria-label="Search">
    <form id="form" role="search" autocomplete="off">
      <label class="sr" for="q">Address</label>
      <input id="q" type="search" placeholder="Start typing an address, e.g. 450 lak" autofocus
        role="combobox" aria-expanded="false" aria-controls="results" aria-autocomplete="list" spellcheck="false">
      <label class="sr" for="state">State hint</label>
      <select id="state" title="State hint (ranking only)"><option value="">State: automatic</option>${stateOptions}</select>
    </form>
    <div class="examples" id="examples"><span>Try:</span></div>
    <div class="stats" id="stats" aria-live="polite"></div>
    <div class="status" id="status" role="status">Type a house number and street to search.</div>
    <ul id="results" role="listbox" aria-label="Results"></ul>
    <details id="rawpanel">
      <summary>Raw response</summary>
      <div class="raw">
        <div class="urlrow"><code id="url">No request yet.</code><button type="button" id="copy">Copy</button></div>
        <pre id="raw">{}</pre>
      </div>
    </details>
  </section>
  <section class="map-wrap" aria-label="Map"><div id="map"></div></section>
</main>
<script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>
<script>
(function () {
  var EXAMPLES = ['300 Washington Ave N Minneapolis MN', '350 5th Ave New York NY 10118', '1600 Pennsylvania Ave NW Washington', '450 lak'];
  var $ = function (id) { return document.getElementById(id); };
  var qEl = $('q'), stateEl = $('state'), statusEl = $('status'), listEl = $('results'), statsEl = $('stats');
  var urlEl = $('url'), rawEl = $('raw');

  var map = null, markers = [], features = [], active = -1;
  if (window.maplibregl) {
    map = new maplibregl.Map({
      container: 'map',
      style: {
        version: 8,
        sources: { osm: { type: 'raster', tiles: ['https://tile.openstreetmap.org/{z}/{x}/{y}.png'], tileSize: 256, maxzoom: 19,
          attribution: '\\u00a9 <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors' } },
        layers: [{ id: 'osm', type: 'raster', source: 'osm' }]
      },
      center: [-98.5, 39.5], zoom: 3
    });
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), 'top-right');
  } else {
    $('map').textContent = 'The map library failed to load.';
  }

  EXAMPLES.forEach(function (ex) {
    var b = document.createElement('button');
    b.type = 'button'; b.textContent = ex;
    b.addEventListener('click', function () { qEl.value = ex; qEl.focus(); search(); });
    $('examples').appendChild(b);
  });

  function setStatus(text, isError) { statusEl.textContent = text; statusEl.className = 'status' + (isError ? ' error' : ''); statusEl.hidden = !text; }

  function clearResults() {
    markers.forEach(function (m) { m.remove(); });
    markers = []; features = []; active = -1;
    listEl.textContent = '';
    qEl.setAttribute('aria-expanded', 'false');
    qEl.removeAttribute('aria-activedescendant');
  }

  function setActive(i, fly) {
    if (active >= 0 && markers[active]) markers[active].getElement().classList.remove('active');
    var items = listEl.children;
    for (var k = 0; k < items.length; k++) { items[k].classList.toggle('active', k === i); items[k].setAttribute('aria-selected', k === i ? 'true' : 'false'); }
    active = i;
    if (i < 0) { qEl.removeAttribute('aria-activedescendant'); return; }
    qEl.setAttribute('aria-activedescendant', 'r' + i);
    if (markers[i]) markers[i].getElement().classList.add('active');
    items[i].scrollIntoView({ block: 'nearest' });
    if (fly && map) map.flyTo({ center: features[i].geometry.coordinates, zoom: Math.max(map.getZoom(), 16), essential: true });
  }

  function render(fc) {
    clearResults();
    features = (fc.features || []).filter(function (f) { return f && f.geometry && f.geometry.coordinates; });
    var bounds = map ? new maplibregl.LngLatBounds() : null;
    features.forEach(function (f, i) {
      var p = f.properties || {};
      var li = document.createElement('li');
      li.id = 'r' + i; li.tabIndex = -1; li.setAttribute('role', 'option'); li.setAttribute('aria-selected', 'false');
      var label = document.createElement('span'); label.className = 'label'; label.textContent = p.label || '(no label)';
      var meta = document.createElement('span'); meta.className = 'meta';
      meta.textContent = p.source === 'census' ? 'Census fallback' : 'Index' + (p.dataset ? ' \\u00b7 ' + (p.dataset === 'nad' ? 'National Address Database' : p.dataset === 'openaddresses' ? 'OpenAddresses' : p.dataset) : '');
      li.appendChild(label); li.appendChild(meta);
      li.addEventListener('click', function () { setActive(i, true); qEl.focus(); });
      li.addEventListener('mouseenter', function () { if (markers[i]) markers[i].getElement().classList.add('active'); });
      li.addEventListener('mouseleave', function () { if (markers[i] && i !== active) markers[i].getElement().classList.remove('active'); });
      listEl.appendChild(li);
      if (map) {
        var el = document.createElement('button');
        el.type = 'button'; el.className = 'marker'; el.setAttribute('aria-label', p.label || 'Result ' + (i + 1)); el.tabIndex = -1;
        el.addEventListener('click', function (e) { e.stopPropagation(); setActive(i, true); });
        markers.push(new maplibregl.Marker({ element: el }).setLngLat(f.geometry.coordinates).addTo(map));
        bounds.extend(f.geometry.coordinates);
      }
    });
    qEl.setAttribute('aria-expanded', features.length ? 'true' : 'false');
    if (map && features.length === 1) map.flyTo({ center: features[0].geometry.coordinates, zoom: 16, essential: true });
    else if (map && features.length) map.fitBounds(bounds, { padding: 60, maxZoom: 16, duration: 600 });
  }

  var timer = null, controller = null, seq = 0;
  function search() {
    clearTimeout(timer);
    var q = qEl.value.trim();
    if (controller) controller.abort();
    if (q.length < 3) {
      seq++; controller = null; clearResults(); statsEl.textContent = '';
      setStatus('Type a house number and street to search.', false);
      return;
    }
    var params = new URLSearchParams({ q: q });
    if (stateEl.value) params.set('state', stateEl.value);
    var path = '/v1/geocode?' + params.toString();
    var mine = ++seq;
    controller = new AbortController();
    var t0 = performance.now();
    setStatus('Searching\\u2026', false);
    urlEl.textContent = location.origin + path;
    fetch(path, { signal: controller.signal, headers: { Accept: 'application/geo+json, application/json' } }).then(function (res) {
      return res.text().then(function (text) { return { res: res, text: text }; });
    }).then(function (r) {
      if (mine !== seq) return;
      var ms = Math.round(performance.now() - t0);
      var body = null;
      try { body = JSON.parse(r.text); } catch (e) { /* not JSON */ }
      rawEl.textContent = body ? JSON.stringify(body, null, 2) : r.text;
      var st = /dur=([\\d.]+)/.exec(r.res.headers.get('Server-Timing') || '');
      var reads = r.res.headers.get('X-Range-Reads');
      var n = body && body.features ? body.features.length : 0;
      statsEl.textContent = 'HTTP ' + r.res.status + ' \\u00b7 server ' + (st ? st[1] + ' ms' : 'n/a') + ' \\u00b7 range reads ' + (reads == null ? 'n/a' : reads) + ' \\u00b7 round trip ' + ms + ' ms \\u00b7 ' + n + ' feature' + (n === 1 ? '' : 's');
      if (!r.res.ok || !body) {
        clearResults();
        setStatus('Error ' + r.res.status + ': ' + ((body && body.error) || r.text.slice(0, 200) || 'request failed'), true);
        return;
      }
      render(body);
      setStatus(n ? '' : 'No results. Include a house number and street, e.g. "450 lak".', false);
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return;
      if (mine !== seq) return;
      clearResults(); statsEl.textContent = '';
      setStatus('Network error: ' + (err && err.message ? err.message : err), true);
    });
  }

  qEl.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(search, 200); });
  stateEl.addEventListener('change', search);
  $('form').addEventListener('submit', function (e) { e.preventDefault(); search(); });
  qEl.addEventListener('keydown', function (e) {
    if (!features.length) return;
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive(active < features.length - 1 ? active + 1 : 0, false); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive(active > 0 ? active - 1 : features.length - 1, false); }
    else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); setActive(active, true); }
    else if (e.key === 'Escape') { setActive(-1, false); }
  });

  $('copy').addEventListener('click', function () {
    var b = $('copy'), text = urlEl.textContent;
    var done = function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy'; }, 1200); };
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, function () {});
    else { var r = document.createRange(); r.selectNodeContents(urlEl); var s = getSelection(); s.removeAllRanges(); s.addRange(r); try { document.execCommand('copy'); done(); } catch (e) {} }
  });
})();
</script>
</body>
</html>
`;
