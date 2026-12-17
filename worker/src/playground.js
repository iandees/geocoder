// The playground page served at GET /: one self-contained HTML string (inline CSS and JS, no build step).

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
  --bias: #f29900; --bias-edge: #1b1f24;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14171b; --panel: #1c2026; --text: #e6e9ee; --muted: #9aa4b2; --border: #323944;
    --accent: #6ea8ff; --accent-text: #0b1220; --hover: #262d38; --error: #ff8a80;
    --bias: #ffb74d; --bias-edge: #ffffff;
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
header nav { margin-top: 4px; display: flex; gap: 16px; font-size: 0.875rem; }
header nav a { color: var(--accent); }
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
input[type=search], button {
  font: inherit; color: var(--text); background: var(--bg);
  border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px;
}
input[type=search] { flex: 1 1 220px; min-width: 0; }
button { cursor: pointer; }
.biasbar { display: flex; gap: 8px; align-items: center; font-size: 0.875rem; color: var(--muted); }
.biasbar .swatch { flex: none; width: 12px; height: 12px; background: var(--bias); border: 2px solid var(--bias-edge); transform: rotate(45deg); }
.biasbar output { flex: 1; min-width: 0; color: var(--text); }
.biasbar button { padding: 2px 10px; font-size: 0.85rem; }
.biasbar button[hidden] { display: none; }
.biasmarker {
  width: 20px; height: 20px; background: var(--bias); border: 3px solid var(--bias-edge); transform: rotate(45deg);
  box-shadow: 0 1px 4px rgba(0,0,0,0.5); cursor: grab; padding: 0; border-radius: 3px;
}
.biasmarker:active { cursor: grabbing; }
.clickmode { display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: center; margin: 0; padding: 0; border: 0; font-size: 0.875rem; color: var(--muted); }
.clickmode legend { float: left; padding: 0; margin-right: 12px; }
.clickmode label { color: var(--text); cursor: pointer; }
.querymarker { width: 22px; height: 22px; border-radius: 50%; border: 3px solid var(--error); background: transparent; box-shadow: 0 0 0 1px var(--accent-text), inset 0 0 0 1px var(--accent-text); pointer-events: none; }
button:hover { background: var(--hover); }
.examples { font-size: 0.875rem; color: var(--muted); display: flex; flex-wrap: wrap; gap: 4px 8px; align-items: center; }
.examples button { padding: 2px 8px; font-size: 0.85rem; border-radius: 999px; background: var(--panel); }
.stats { font-size: 0.85rem; color: var(--muted); min-height: 1.3em; font-variant-numeric: tabular-nums; }
.status { color: var(--muted); padding: 8px 0; }
.status.error { color: var(--error); }
.admin { border: 1px solid var(--border); border-radius: 6px; background: var(--panel); padding: 8px 10px; }
.admin[hidden] { display: none; }
.adminlabel { font-weight: 600; }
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
.marker.place { border-radius: 3px; background: var(--panel); border: 3px solid var(--accent); box-shadow: 0 0 0 1px var(--accent-text); }
.marker.place.active { background: var(--error); border-color: var(--accent-text); }
.tag { display: inline-block; margin-right: 6px; padding: 0 6px; border: 1px solid var(--border); border-radius: 999px; font-size: 0.72rem; color: var(--text); background: var(--panel); }
.tag.place { border-color: var(--accent); color: var(--accent); }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
</style>
</head>
<body>
<header>
  <h1>Address geocoder playground</h1>
  <p>Search US addresses from OpenAddresses and the National Address Database, and US cities and towns from the Census Bureau. Or click the map to find the addresses nearest a point.</p>
  <nav aria-label="Project links"><a href="https://github.com/iandees/geocoder/blob/main/docs/api.md">API docs</a> <a href="https://github.com/iandees/geocoder">GitHub</a></nav>
</header>
<main>
  <section class="side" aria-label="Search">
    <form id="form" role="search" autocomplete="off">
      <label class="sr" for="q">Address</label>
      <input id="q" type="search" placeholder="Start typing an address, e.g. 450 lak" autofocus
        role="combobox" aria-expanded="false" aria-controls="results" aria-autocomplete="list" spellcheck="false">
    </form>
    <div class="biasbar" title="Results nearer to the bias point are listed first. It only ranks; it never hides results.">
      <span class="swatch" aria-hidden="true"></span>
      <output id="bias" aria-live="polite">Bias: automatic (your approximate location)</output>
      <button type="button" id="biasclear" hidden>Clear</button>
    </div>
    <fieldset class="clickmode">
      <legend>A map click:</legend>
      <label><input type="radio" name="clickmode" value="bias" checked> sets the bias point</label>
      <label><input type="radio" name="clickmode" value="reverse"> reverse geocodes</label>
    </fieldset>
    <div class="examples" id="examples"><span>Try:</span></div>
    <div class="stats" id="stats" aria-live="polite"></div>
    <div class="admin" id="admin" aria-label="Administrative areas" hidden></div>
    <div class="status" id="status" role="status">Type a house number and street, or a city or town name.</div>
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
  var EXAMPLES = ['300 Washington Ave N Minneapolis MN', '350 5th Ave New York NY 10118', '1600 Pennsylvania Ave NW Washington', '450 lak', 'Springfield, IL', 'minneap'];
  var $ = function (id) { return document.getElementById(id); };
  var qEl = $('q'), biasEl = $('bias'), biasClearEl = $('biasclear'), statusEl = $('status'), listEl = $('results'), statsEl = $('stats');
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
    // A click on empty map sets the bias point or, in the other click mode, runs a reverse lookup there. MapLibre does not fire click after a drag-pan, and the extra checks
    // below also ignore clicks that end a gesture or land on a result / bias marker.
    var lastMoveEnd = 0;
    map.on('moveend', function () { lastMoveEnd = Date.now(); });
    map.on('click', function (e) {
      var t = e.originalEvent && e.originalEvent.target;
      if (t && t.closest && t.closest('.marker, .biasmarker')) return;
      if (map.isMoving() || Date.now() - lastMoveEnd < 150) return;
      var mode = document.querySelector('input[name=clickmode]:checked');
      if (mode && mode.value === 'reverse') reverse(e.lngLat.lat, e.lngLat.lng);
      else setBias(e.lngLat.lat, e.lngLat.lng, true);
    });
  } else {
    $('map').textContent = 'The map library failed to load.';
  }

  EXAMPLES.forEach(function (ex) {
    var b = document.createElement('button');
    b.type = 'button'; b.textContent = ex;
    b.addEventListener('click', function () { qEl.value = ex; qEl.focus(); search(); });
    $('examples').appendChild(b);
  });

  // The bias point: null means automatic (the server uses the visitor's approximate location). Sent only when set.
  var bias = null, biasMarker = null;
  function fmt(n) { return n.toFixed(4); }
  function updateBiasUi() {
    biasEl.textContent = bias ? 'Bias: ' + fmt(bias.lat) + ', ' + fmt(bias.lon) : 'Bias: automatic (your approximate location)';
    biasClearEl.hidden = !bias;
  }
  function setBias(lat, lon, rerun) {
    bias = { lat: Math.max(-90, Math.min(90, lat)), lon: ((lon + 540) % 360) - 180 };
    if (map) {
      if (!biasMarker) {
        var el = document.createElement('div');
        el.className = 'biasmarker'; el.title = 'Bias point (drag to move)';
        el.addEventListener('click', function (e) { e.stopPropagation(); });
        biasMarker = new maplibregl.Marker({ element: el, draggable: true }).setLngLat([bias.lon, bias.lat]).addTo(map);
        biasMarker.on('dragend', function () { var p = biasMarker.getLngLat(); setBias(p.lat, p.lng, true); });
      } else {
        biasMarker.setLngLat([bias.lon, bias.lat]);
      }
    }
    updateBiasUi();
    if (rerun) search();
  }
  function clearBias() {
    bias = null;
    if (biasMarker) { biasMarker.remove(); biasMarker = null; }
    updateBiasUi();
    search();
  }
  biasClearEl.addEventListener('click', clearBias);

  function setStatus(text, isError) { statusEl.textContent = text; statusEl.className = 'status' + (isError ? ' error' : ''); statusEl.hidden = !text; }

  // The "admin" member of a reverse response, above the address list: the label, then the state, county, place and county
  // subdivision with their geoids. {} (open water, outside the US) says so; null (a geocode response, an error) hides the box.
  function showAdmin(a) {
    var box = $('admin');
    box.textContent = '';
    box.hidden = !a;
    if (!a) return;
    var head = document.createElement('div'); head.className = 'adminlabel';
    head.textContent = a.label || 'No administrative area here (open water or outside the US).';
    box.appendChild(head);
    [['state', 'State'], ['county', 'County'], ['place', 'Place'], ['county_subdivision', 'Subdivision']].forEach(function (k) {
      var x = a[k[0]];
      if (!x) return;
      var row = document.createElement('div'); row.className = 'meta';
      row.textContent = k[1] + ': ' + x.name + (x.kind ? ' (' + x.kind + ')' : '') + (x.functioning === false ? ' [statistical]' : '') + ' \\u00b7 ' + x.geoid;
      box.appendChild(row);
    });
  }

  function clearResults() {
    markers.forEach(function (m) { m.remove(); });
    markers = []; features = []; active = -1;
    listEl.textContent = '';
    qEl.setAttribute('aria-expanded', 'false');
    qEl.removeAttribute('aria-activedescendant');
  }

  // A place is a town, not a building: zoom to a level that shows it (bigger places farther out); an address gets street level.
  function zoomFor(f) {
    var p = f.properties || {};
    if (p.accuracy !== 'place') return 16;
    var pop = p.population || 0;
    return pop >= 1000000 ? 9 : pop >= 250000 ? 10 : pop >= 50000 ? 11 : pop >= 5000 ? 12 : 13;
  }
  function describe(p) {
    if (p.source === 'census-geocoder') return { tag: 'Census geocoder', text: 'Census geocoder fallback' };
    if (p.source === 'census-places') {
      return { tag: 'Census place', text: (p.kind || 'place') + (p.population ? ' \\u00b7 population ' + p.population.toLocaleString() : '') + (p.geoid ? ' \\u00b7 ' + p.geoid : '') };
    }
    if (p.source === 'census-ranges') return { tag: 'Interpolated', text: 'Estimated position on the street (TIGER address range)' };
    var away = typeof p.distance === 'number' ? ' \\u00b7 ' + p.distance.toFixed(1) + ' m away' : '';
    return p.source === 'nad' ? { tag: 'NAD', text: 'National Address Database' + away } : { tag: 'OA', text: 'OpenAddresses' + away };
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
    if (fly && map) showFeature(features[i], true);
  }

  // Show one result: a place with a bbox is fitted to it (a little padding, never closer than zoom 14); a box that crosses the
  // antimeridian (west > east: the Aleutians) or no box at all falls back to the centre point and the population-based zoom.
  function showFeature(f, keepZoom) {
    var p = f.properties || {}, b = f.bbox;
    if (p.accuracy === 'place' && b && b.length === 4 && b.every(isFinite) && b[0] <= b[2] && b[1] <= b[3]) {
      try { map.fitBounds([[b[0], b[1]], [b[2], b[3]]], { padding: 40, maxZoom: 14, essential: true }); return; } catch (e) { /* fall through */ }
    }
    map.flyTo({ center: f.geometry.coordinates, zoom: p.accuracy === 'place' ? zoomFor(f) : (keepZoom ? Math.max(map.getZoom(), 16) : zoomFor(f)), essential: true });
  }

  // stay: keep the map where it is (reverse results are all next to the clicked point, which the user is already looking at)
  function render(fc, stay) {
    clearResults();
    features = (fc.features || []).filter(function (f) { return f && f.geometry && f.geometry.coordinates; });
    var bounds = map ? new maplibregl.LngLatBounds() : null;
    features.forEach(function (f, i) {
      var p = f.properties || {};
      var li = document.createElement('li');
      li.id = 'r' + i; li.tabIndex = -1; li.setAttribute('role', 'option'); li.setAttribute('aria-selected', 'false');
      var label = document.createElement('span'); label.className = 'label'; label.textContent = p.label || '(no label)';
      var meta = document.createElement('span'); meta.className = 'meta';
      var d = describe(p);
      var tag = document.createElement('span'); tag.className = 'tag' + (p.accuracy === 'place' ? ' place' : ''); tag.textContent = d.tag;
      meta.appendChild(tag); meta.appendChild(document.createTextNode(d.text));
      li.appendChild(label); li.appendChild(meta);
      li.addEventListener('click', function () { setActive(i, true); qEl.focus(); });
      li.addEventListener('mouseenter', function () { if (markers[i]) markers[i].getElement().classList.add('active'); });
      li.addEventListener('mouseleave', function () { if (markers[i] && i !== active) markers[i].getElement().classList.remove('active'); });
      listEl.appendChild(li);
      if (map) {
        var el = document.createElement('button');
        el.type = 'button'; el.className = 'marker' + (p.accuracy === 'place' ? ' place' : ''); el.setAttribute('aria-label', p.label || 'Result ' + (i + 1)); el.tabIndex = -1;
        el.addEventListener('click', function (e) { e.stopPropagation(); setActive(i, true); });
        markers.push(new maplibregl.Marker({ element: el }).setLngLat(f.geometry.coordinates).addTo(map));
        bounds.extend(f.geometry.coordinates);
      }
    });
    qEl.setAttribute('aria-expanded', features.length ? 'true' : 'false');
    var allPlaces = features.length > 0 && features.every(function (f) { return f.properties && f.properties.accuracy === 'place'; });
    if (stay) return;
    if (map && features.length === 1) showFeature(features[0], false);
    else if (map && features.length) map.fitBounds(bounds, { padding: 60, maxZoom: allPlaces ? 11 : 16, duration: 600 });
  }

  var timer = null, controller = null, seq = 0, queryMarker = null;
  function clearQueryMarker() { if (queryMarker) { queryMarker.remove(); queryMarker = null; } }
  function search() {
    clearTimeout(timer);
    clearQueryMarker();
    var q = qEl.value.trim();
    if (controller) controller.abort();
    if (q.length < 3) {
      seq++; controller = null; clearResults(); showAdmin(null); statsEl.textContent = '';
      setStatus('Type a house number and street, or a city or town name.', false);
      return;
    }
    var params = new URLSearchParams({ q: q });
    if (bias) { params.set('lat', String(bias.lat)); params.set('lon', String(bias.lon)); }
    request('/v1/geocode?' + params.toString(), 'No results. Include a house number and street, e.g. "450 lak".', false);
  }

  // Reverse lookup at a clicked point: up to 5 addresses within 150 m (the most the endpoint allows), nearest first. The ring
  // marks the clicked point; the search box is emptied because the results no longer belong to its text.
  function reverse(lat, lon) {
    clearTimeout(timer);
    lat = Math.max(-90, Math.min(90, lat)); lon = ((lon + 540) % 360) - 180;
    qEl.value = '';
    clearQueryMarker();
    if (map) {
      var el = document.createElement('div');
      el.className = 'querymarker'; el.title = 'Reverse lookup point';
      queryMarker = new maplibregl.Marker({ element: el }).setLngLat([lon, lat]).addTo(map);
    }
    if (controller) controller.abort();
    var params = new URLSearchParams({ lat: lat.toFixed(6), lon: lon.toFixed(6), limit: '5', radius: '150' });
    request('/v1/reverse?' + params.toString(), 'No address within 150 m of ' + fmt(lat) + ', ' + fmt(lon) + '.', true);
  }

  function request(path, emptyText, stay) {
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
      var xbias = r.res.headers.get('X-Bias');
      var n = body && body.features ? body.features.length : 0;
      statsEl.textContent = 'HTTP ' + r.res.status + ' \\u00b7 server ' + (st ? st[1] + ' ms' : 'n/a') + ' \\u00b7 range reads ' + (reads == null ? 'n/a' : reads) + ' \\u00b7 bias ' + (xbias || 'none') + ' \\u00b7 round trip ' + ms + ' ms \\u00b7 ' + n + ' feature' + (n === 1 ? '' : 's');
      if (!r.res.ok || !body) {
        clearResults(); showAdmin(null);
        setStatus('Error ' + r.res.status + ': ' + ((body && body.error) || r.text.slice(0, 200) || 'request failed'), true);
        return;
      }
      render(body, stay);
      showAdmin(body.admin || null);
      setStatus(n ? '' : emptyText, false);
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return;
      if (mine !== seq) return;
      clearResults(); showAdmin(null); statsEl.textContent = '';
      setStatus('Network error: ' + (err && err.message ? err.message : err), true);
    });
  }

  qEl.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(search, 200); });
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
