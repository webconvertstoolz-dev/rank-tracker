# LocalSignal

LocalSignal is a Flask dashboard for managing local businesses and checking
keyword-specific Google organic positions through SerpApi. It keeps client
records in SQLite and includes a separate local OpenStreetMap view with
category-matched places and an illustrative density overlay.

The app also includes a first-party website event API. Google OAuth and Google
Business Profile analytics are not used. Report exports are generated in the
browser from the currently displayed results; report-frequency preferences
do not schedule automatic delivery.

## Project structure

```text
rank-tracker/
├── app.py               # Flask API, login, and client persistence
├── openai_insights.py   # Structured insights from first-party website metrics
├── serpapi_search.py    # Google organic position checks through SerpApi
├── osm_map.py           # Local OSM extract and nearby category matches
├── website_analytics.py # First-party website event API
├── data/map.osm         # Supplied OpenStreetMap XML extract
├── requirements.txt     # Python server dependencies
├── .env.example         # Local environment template
├── render.yaml          # Render service and persistent disk
├── public/
│   ├── index.html       # Page content and layout
│   ├── css/
│   │   └── styles.css   # Design tokens, components, and responsive styles
│   └── js/
│       ├── app.js       # Login, client form, API calls, and dashboard
│       ├── osm-map.js   # Local map and density visualization
│       └── website-analytics.js # Client-site event tracker
├── tests/
│   └── test_app.py      # API and persistence tests
└── README.md
```

## Run locally

Use Python 3.10 or later. `.env` is ignored by Git. If it does not exist yet,
copy the template once; preserve the existing `SECRET_KEY` when updating an
installation:

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
python -m pip install -r requirements.txt
python app.py
```

Run only `app.py` to start the application; its Python helper modules are
imported automatically. The website tracker must be installed separately on
each client's website.

Add `SERPAPI_API_KEY=your-key` to your existing `.env` and restart `app.py` to
enable organic Google Search position checks. Keep this key private. On Render,
set it in the service environment instead. Add the client's full website URL
and saved city, region, country, and keywords before generating insights.
Set `OPENAI_API_KEY` to enable manually requested insights; `OPENAI_MODEL`
is optional and defaults to `gpt-4o-mini`. SerpApi position checks work without
OpenAI; the app displays deterministic, evidence-based suggestions if AI is not
configured or unavailable. The keyword and website insight action sends
aggregate first-party website event counts, selected business
details/keywords entered by the agency, and any verified organic position/status
facts. It does not send search snippets, competitor listings, client contact
details, or page-level visitor data.

The local default login is `user1` / `user123`; change it before exposing the
app to a network. Set a stable random `SECRET_KEY` in `.env`:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Start the server and visit `http://127.0.0.1:5000`. Add a client with its
website, service area, and tracked keywords. The dashboard checks each keyword
only when **Generate insights** is clicked; it does not make paid searches
automatically when a client is added or selected.

The manual **Generate insights** action checks both Google organic results and
nearby Google Maps listings through SerpApi. It uses saved business coordinates;
the local-ranking radius is independently configurable from the OpenStreetMap
map radius. The organic request uses mobile results and the provider-supported
radius of up to 1 km. The local request searches around the coordinates and
filters returned listings by distance to the configured radius; the provider
may not return every listing in that area. Local position is the order among
returned listings inside the radius. Organic position is matched by website
hostname; local position is matched by hostname or exact business name.

Each keyword can use up to two SerpApi searches per click, one per source.
Positions are snapshots and vary by location and time. "Not found" means the
business did not match among the results checked; it does not prove that the
business has no ranking or that no nearby competitor exists. Provider errors
are reported separately. OpenAI and SerpApi can be used independently, so
usable rankings remain visible if OpenAI fails. There is no background polling
or automatic refresh.

OpenAI receives the period's first-party website event totals, business
name/category/service area, agency-entered keywords, and organic/local
position/status facts when available. Counts represent events (for example, clicks), not
unique visitors or completed calls. OpenAI usage can incur charges.
OpenAI returns a suggestion for each keyword and additional ideas; these are
unverified suggestions. Displayed positions come from SerpApi, not the AI.
When no website events have been recorded, the app still displays search-based
insights and suggestions, adds organic/local visibility summaries, and provides
tracker setup guidance. Zero recorded events do not prove the website had no
visitors.

## OpenStreetMap map and insights

The separate map reads the supplied `data/map.osm` extract locally; it does
not use external map tiles or send coordinates to a tile provider. Restart
the server and select a client to view the map. The
extract's coverage is roughly 0.84 by 1.38 km in Bengaluru; search areas outside
the extract cannot be analyzed. If only part of the search circle is covered,
the dashboard warns that results are incomplete. Replace the extract with a
broader OSM XML file with `bounds` and complete node references, or set
`OSM_MAP_PATH` to its path. This simple in-memory reader is intended for
small extracts rather than regional or planet-scale files.

The map uses named nodes and ways with matching category tags, not live search
rankings. Category matching is exact after normalization, with a few common
aliases (such as dental clinic to dentist); unmatched categories return no
results. Ways use approximate centers; named relations and ways with missing
nodes are excluded and reported. Other limitations include incomplete,
outdated, duplicated or misclassified OSM data. A nearby matching place is
only a potential competitor. The heat overlay uses a 100 m visual influence
radius for each matching place; it does not measure customer density, demand,
performance or ranking. Map data is &copy; [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)
and subject to the ODbL.

**Generate map insights** sends OpenAI the user-entered category, search
radius, OSM coverage and aggregate match count, extract timestamp, omitted
feature count, and first-party website event totals for the selected period.
It sends neither individual locations nor names. If a
website is not configured, website counts are unavailable rather than zero.
This optional request may incur OpenAI charges. The website-insights
action remains separate.

## Website activity

The website activity section reads the first-party event tracker totals for
7-, 30-, or 90-day periods. Find the client ID under **Client details** in the
dashboard. Install `public/js/website-analytics.js` on the client's site with
that client ID and the exact site origin:

```html
<script
  async
  src="https://YOUR-LOCALSIGNAL-HOST/js/website-analytics.js"
  data-client-id="CLIENT_ID"
  data-website-origin="https://client.example">
</script>
```

The dashboard also displays a snippet for the selected client. Its script URL
must point to a LocalSignal server that website visitors can reach. For a
public HTTPS website, use a publicly reachable HTTPS deployment of LocalSignal;
a localhost address refers to each visitor's own computer. Events are recorded
only after installation and cannot be recovered for earlier visits.

The server accepts events only for the configured website origin and stores
daily aggregate counts by event type and page path. Query strings are excluded;
visitor-level identifiers and raw IP addresses are not stored.

These figures are not Google Business Profile views, calls, or direction
requests. Direction and phone metrics count clicks on links on the client's
own website, not completed navigation or calls.

The local SQLite database is created at `instance/localsignal.sqlite3`.

Run the API tests with:

```powershell
python -m unittest discover -s tests
```

## Deploy on Render

The included `render.yaml` deploys the Flask app with Gunicorn and attaches a
persistent disk for SQLite. A Render persistent disk requires a paid web
service; without persistent storage, business records can be lost when an
instance restarts or is redeployed. The SQLite setup is intended for a single
service instance.

1. Push this project to a Git provider supported by Render.
2. In Render, create a **Blueprint** and select the repository.
3. Set strong, unique `ADMIN_USERNAME` and `ADMIN_PASSWORD` values.
4. Add `SERPAPI_API_KEY` for organic keyword positions.
5. Add `OPENAI_API_KEY` if you want to enable AI suggestions; optionally set
   `OPENAI_MODEL`. Do not commit either value or put them in browser files.
6. Add a strong, stable `SECRET_KEY`, confirm the persistent disk, and deploy.

## Editing

- Update page sections and labels in `public/index.html`.
- Adjust colors, spacing, and responsive breakpoints in `public/css/styles.css`.
- Change client behavior and API requests in `public/js/app.js`.
- Change API validation and client persistence in `app.py`.
- Keep provider keys in server environment variables only.
- Keep the input assembled in `app.py` for `openai_insights.py` limited to
  first-party event aggregates, user-entered business context, and organic
  position/status facts; do not send search snippets or competitor records.
