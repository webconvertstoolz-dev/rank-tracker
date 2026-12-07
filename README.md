# LocalSignal

LocalSignal is a Flask dashboard for managing local businesses and checking
Google organic search positions through SerpApi. Client records are stored in
SQLite. Report exports are generated in the browser; report-frequency
preferences do not schedule automatic delivery.

## Run locally

Use Python 3.10 or later. `.env` is ignored by Git. If it does not exist yet,
copy the template once; preserve the existing `SECRET_KEY` when updating an
installation:

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
python -m pip install -r requirements.txt
python app.py
```

Add `SERPAPI_API_KEY=your-key` and/or `OPENAI_API_KEY=your-key` to your existing
`.env` and restart `app.py`. On Render, set keys in the service environment
instead. SerpApi checks organic positions; OpenAI generates suggestions.
They work independently. Enter a website and business coordinates for SerpApi.
An OpenAI model can optionally be chosen using `OPENAI_MODEL` (default
`gpt-4o-mini`). Website tracking is optional.

The local default login is `user1` / `user123`; change it before exposing the
app to a network. Set a stable random `SECRET_KEY` in `.env`:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Start the server and visit `http://127.0.0.1:5000`. Add a client with its
website, service area, and tracked keywords. The dashboard checks each keyword
only when **Generate insights** is clicked; it does not make paid searches
automatically when a client is added or selected.

Each **Generate insights** action sends one organic Google Search request per
keyword through SerpApi. Searches use mobile results with a 1 km location bias
around the saved coordinates; results outside that area can still appear.
SerpApi may charge for each request. Positions are snapshots and vary by
location and time. A not-found result means the website did not match among
the results checked, not that it has no ranking. Failed searches are reported
separately, and successful results remain visible if other searches fail.

With OpenAI configured, generated suggestions use business details, organic
position/status facts, and aggregate first-party website events for the
selected period. OpenAI does not receive search snippets, individual page
data, or contact details. Its suggestions are hypotheses, not a website
inspection. If OpenAI is unavailable, SerpApi results still produce
deterministic guidance. OpenStreetMap and Google Maps local listings are not
used. When no website events are recorded, search and AI insights can still
be generated; zero events do not prove the site had no visitors.

Website event tracking is optional. The dashboard provides a client-specific
snippet that must be installed on the client's site. A public HTTPS site needs
a publicly reachable HTTPS LocalSignal deployment; localhost cannot collect
other visitors' events. The server stores daily event totals by page path and
discards query strings. The tracker cannot recover activity from before
installation.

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
4. Add `SERPAPI_API_KEY` for organic positions and `OPENAI_API_KEY` for AI
   suggestions. Keep both keys private.
5. Add a strong, stable `SECRET_KEY`, confirm the persistent disk, and deploy.

For a manually configured web service, use `pip install -r requirements.txt` as
the build command and `gunicorn --timeout 300 app:app` as the start command.
Set `APP_ENV=production` and `COOKIE_SECURE=true` in the environment. If the
dashboard reports that SerpApi is not configured, add `SERPAPI_API_KEY` in the
Render service's environment and redeploy or restart the service.

## Editing

- Update page sections and labels in `public/index.html`.
- Adjust colors, spacing, and responsive breakpoints in `public/css/styles.css`.
- Change client behavior and API requests in `public/js/app.js`.
- Change API validation and client persistence in `app.py`.
- Keep provider keys in server environment variables only.
