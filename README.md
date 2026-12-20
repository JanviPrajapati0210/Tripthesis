# ✈️ Tripthesis — AI-Powered Multi-Agent Travel Planner

Tripthesis is an AI travel planning platform where six specialist agents — flights, hotels, itinerary, budget, culture, and a feasibility reviewer — collaborate under a central orchestrator to generate a complete, validated trip plan in real time.

## 🚀 Live Demo

- **Deployed Application:** https://tripthesis.onrender.com
- **GitHub Repository:** https://github.com/JanviPrajapati0210/Tripthesis

## 🧩 Problem Statement

Most AI travel planners are a single prompt wrapped around a form — one model guessing at flights, hotels, a schedule, and a budget all at once, with no way to check its own work. The output often looks polished but can be geographically unrealistic (places too far apart for one day) or logistically inconsistent (a sunset activity scheduled at 9am), and there's no way to fix a small part of the plan without regenerating the whole thing.

## 💡 Solution Overview

Tripthesis solves this with a true multi-agent architecture instead of one large prompt:

- Six specialist agents each own one narrow responsibility, instead of one model trying to do everything at once
- A dedicated feasibility agent reviews the itinerary agent's output — checking pacing, geographic feasibility, and logical sequencing — before the plan reaches the user
- Independent agents run concurrently via a thread pool, so total generation time is roughly the slowest single agent call, not the sum of all six
- Results stream to the browser live via Server-Sent Events as each agent finishes, instead of one long wait
- Users can request a targeted change ("make Day 2 more relaxed") and only the itinerary agent re-runs — flights, hotels, budget, and culture stay exactly as they were
- A shared base module gives every agent consistent error handling, so one agent failing (rate limit, network issue, malformed response) never crashes the whole request

## ✨ Key Features

| Feature | Description |
|---|---|
| 🗓️ Day-by-Day Itinerary | Structured morning/afternoon/evening plan with specific places per day |
| 🔍 Feasibility Review | A dedicated agent critiques the itinerary for geographic and pacing issues before it reaches the user |
| ✈️ Flight Suggestions | Route, airline, and price-range recommendations |
| 🏨 Hotel Recommendations | Accommodation suggestions matched to budget tier and travel style |
| 💰 Budget Breakdown | Full estimated cost across the trip duration |
| 🍛 Culture & Food Guide | Local etiquette, cuisine, and practical travel tips |
| 🗺️ Live Map | Itinerary places geocoded via OpenStreetMap and pinned on an interactive Leaflet map |
| 💬 Chat-Based Refinement | Ask for a specific change in plain English; only the affected agent re-runs |
| 📄 PDF Export | One-click download of the complete, formatted travel plan |
| ⚡ Real-Time Streaming | Each agent's result appears in the UI the moment it completes, via Server-Sent Events |

## 🛠️ Technologies Used

**Backend**
- Flask — application server and routing
- Python 3.10+
- `concurrent.futures.ThreadPoolExecutor` — parallel agent execution

**AI**
- Groq API (`openai/gpt-oss-120b`) — powers all six agents with JSON object mode
- Custom prompt-per-agent design, with a dedicated agent-reviews-agent (feasibility) pattern

**Maps & Location**
- OpenStreetMap Nominatim — free geocoding, no API key required
- Leaflet.js — interactive map rendering

**Export**
- ReportLab — server-side PDF generation

**Frontend**
- Vanilla JavaScript
- Server-Sent Events (EventSource API) — live streaming updates, no polling

## 🗂️ Project Structure

```
tripthesis/
├── app.py                     # Flask routes, auth, persistence, SSE streaming
├── config.py                  # Environment-based configuration
├── requirements.txt
├── .env.example
├── agents/
│   ├── base.py                 # Shared Groq client + error handling
│   ├── orchestrator.py         # Shared parallel coordination for sync and SSE flows
│   ├── flights_agent.py
│   ├── hotels_agent.py
│   ├── itinerary_agent.py      # Includes refine() for targeted chat-based edits
│   ├── budget_agent.py
│   ├── culture_agent.py
│   ├── feasibility_agent.py    # Reviews the itinerary agent's output
│   └── pdf_generator.py
├── services/
│   ├── database.py             # SQLAlchemy models and user-scoped persistence
│   └── geographic_service.py   # Nominatim, Haversine, and OSRM estimates
├── migrations/                 # Versioned Alembic schema migrations
├── templates/
│   ├── index.html              # Trip input form
│   ├── stream.html             # Live SSE results page + refinement chat box
│   └── result.html             # Non-streaming fallback results page
└── static/
    └── style.css
```

## ⚙️ Running Locally

**Prerequisites:** Python 3.10+, a free [Groq API key](https://console.groq.com)

```bash
# 1. Clone the repository
git clone https://github.com/Ladnil03/YOUR-REPO-NAME.git
cd YOUR-REPO-NAME

# 2. Create a virtual environment and install dependencies
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

# 3. Set up environment variables
cp .env.example .env
# Add your GROQ_API_KEY and generate a FLASK_SECRET_KEY (see below)

# 4. Run the app
python app.py
```

App runs at `http://localhost:5000`.

Generate a Flask secret key:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

| Variable | Required | Description |
|---|---|---|
| `GROQ_API_KEY` | Yes | API key from console.groq.com |
| `FLASK_SECRET_KEY` | Yes | Random key used to sign session cookies |
| `FLASK_DEBUG` | No | Set to `1` for local development only — must stay off in any public deployment |

## 📡 API Reference

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Trip input form |
| `/register` | GET / POST | Create an account |
| `/login` | GET / POST | Sign in |
| `/logout` | POST | Sign out (CSRF protected) |
| `/plan` | POST | Generates a complete plan synchronously (fallback route) |
| `/plan-stream` | POST | Initializes session state, renders the live streaming page |
| `/stream-events` | GET | SSE endpoint — streams each agent's result as it completes |
| `/refine-itinerary` | POST | Re-runs the itinerary agent with feedback, re-validates via the feasibility agent |
| `/save-plan` | POST | Persists a completed plan for the authenticated user |
| `/download-pdf` | POST | Generates and downloads the plan as a PDF |

## ⚠️ Known Limitations

- Flight and hotel prices are LLM-generated estimates based on training data — not live pricing from a real booking API.
- Nominatim's free geocoding tier is rate-limited to 1 request/second, so itineraries with many places take a few extra seconds to map.
- Planning inputs and a small SSE request key use the Flask session; completed trips are persisted in the configured SQL database.

## Geographic Feasibility Estimates

`services/geographic_service.py` geocodes itinerary places with OpenStreetMap Nominatim, caches and deduplicates lookups, computes Haversine straight-line distances, and optionally requests driving distance and duration estimates from OSRM. The orchestrator starts this analysis after itinerary generation and passes the findings to the feasibility reviewer. The same findings supply map pins and geographic summaries in the streaming and result views; PDF export includes a concise estimate summary when available.

Set `OSRM_BASE_URL` to use a compatible OSRM service instead of the public demo endpoint. `GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS` controls the orchestration deadline (bounded to 0.1–60 seconds; defaults to 20). Public Nominatim and OSRM services are shared infrastructure with usage restrictions and no uptime guarantee. Geocoding and routing may be incomplete or unavailable. OSRM durations are driving estimates without live traffic and do not validate exact activity timing or guarantee that an itinerary is practical.

## Database and Trip History

Users and trip records use SQLAlchemy with a portable JSON results column. Each new trip has a foreign-key owner; repository queries always filter by that owner. By default, SQLite is stored at `instance/tripthesis.sqlite3`. Alembic versioned migrations are in `migrations/`; run `python -m flask --app app init-db` (or `alembic upgrade head`) to create or update the schema. Existing Phase 7 trips are preserved with nullable ownership and remain hidden until an operator explicitly assigns them. Do not use `create_all()` as a substitute for existing-database migrations. For PostgreSQL, set `DATABASE_URL` to a URL such as `postgresql+psycopg://user:password@host:5432/tripthesis`. Copy `.env.example` to `.env` for local setup. Do not commit database credentials.

Saved trips are exposed through authenticated `GET /api/trips`, `GET /api/trips/<id>`, and `DELETE /api/trips/<id>`. The browser history page is `/trips`, and saved records open at `/trips/<id>`. Refinement requests include the saved trip ID and update only the current user's record transactionally. Trip IDs are exposed after successful database writes; a database failure leaves the generated plan usable but clearly marks it as unsaved. SSE request keys are hashed with the authenticated user ID before storage and lookup.

Registration normalizes email addresses and stores only Werkzeug password hashes. Login failures use the same message regardless of whether an email exists, sessions are cleared on successful authentication, and login attempts are rate limited. Cookies are HTTP-only, SameSite=Lax, use the existing CSRF checks, and become Secure in production (`APP_ENV=production` or Render runtime) or when `FLASK_COOKIE_SECURE=1`; authenticated sessions expire after 12 hours. The rate limiter is process-local and is not shared across multiple workers.

Phase 7 trips are migrated by adding a nullable `user_id`; old rows remain unowned and hidden. After creating the intended account, an operator may explicitly assign those rows with `python -m flask --app app assign-legacy-trips --email account@example.com`. Registration never claims legacy trips automatically.

Authentication and ownership checks are implemented, but this has not been deployed or penetration tested. Public deployments still need operational protection for secrets, database backups, HTTPS, and shared/distributed rate limiting.

## Tests and workflow coverage

Run the automated suite locally with `python -m pytest -q`. Tests use temporary SQLite databases and mocked planning/geographic providers for orchestration, API, SSE, authentication/ownership, persistence, security, migrations, and PDF behavior. The suite includes an integrated account → SSE plan → trip history → saved result → refinement → PDF workflow. Browser automation is not configured in this repository; responsive and keyboard behavior has not been verified in real desktop/mobile browsers.

## Production and Existing Render Service

The repository includes a `Procfile` for the existing service configuration to use if its current start command is updated. It runs `alembic upgrade head` before `gunicorn` and starts `app:app` on `0.0.0.0:$PORT`, using one worker, eight request threads and a 180-second request timeout. The single worker avoids multiplying the app's process-local rate-limit buckets and keeps the database connection ceiling small. SSE connections occupy a Gunicorn request thread while the orchestrator runs bounded background work.

Before the next push, manually check the existing Render service (this repository change does not access its dashboard):

- Build command installs `requirements.txt`.
- Start command matches the `web` command in `Procfile` (Render service commands are configured in the dashboard; do not assume the file is already in use).
- Root directory is the repository root and the Python runtime is supported by this project.
- `FLASK_SECRET_KEY` is a unique random secret of at least 32 characters; `GROQ_API_KEY` is set if AI planning is expected.
- `DATABASE_URL` points to a durable PostgreSQL database for retained user data. Do not point deployed user data at the app's local SQLite file.
- Health check path is `/health`, if configured.
- Confirm auto-deploy is still connected to the intended branch before the eventual push.

Set `APP_ENV=production`; production requires a strong `FLASK_SECRET_KEY`, `GROQ_API_KEY`, and PostgreSQL `DATABASE_URL`, disables Flask debug mode and forces Secure session cookies. This deliberately prevents a deployed service from treating ephemeral SQLite as durable user storage. `SESSION_COOKIE_HTTPONLY`, `SameSite=Lax`, CSRF checks and the 12-hour session lifetime remain enabled. Useful variables are `DATABASE_URL`, `GROQ_API_KEY`, `FLASK_SECRET_KEY`, `APP_ENV`, `FLASK_DEBUG`, `FLASK_COOKIE_SECURE`, `OSRM_BASE_URL` and `GEOGRAPHIC_ANALYSIS_TIMEOUT_SECONDS`. Agent request timeout/retry policy, thread-pool sizes and OSRM request timeout are currently code-defined rather than environment-configurable. `.env.example` contains placeholders only. The `/health` endpoint checks application/database availability without making external provider requests or exposing connection details.

Local SQLite is suitable for development, but Render's normal service filesystem is ephemeral, so local database files can disappear after restart or deploy. Render documents persistent disks for paid services, while recommending a relational datastore such as Render Postgres for relational data. Free Render Postgres, where available, has a 30-day lifetime and no backups; it is not a durable $0 production database. With a strict ₹0 budget, treat the hosted app as a demonstration and do not promise durable user data. PostgreSQL URL parsing and the included psycopg driver are implemented, but this project has not been tested against a live PostgreSQL instance. See [Render's Flask deployment guide](https://render.com/docs/deploy-flask), [persistent disk documentation](https://render.com/docs/disks), and [free plan limitations](https://render.com/docs/free).

Render can automatically deploy pushes to the linked branch. No deployment is initiated by these local changes. Any eventual push will use the existing service's dashboard settings, so verify its build/start commands and environment variables before pushing.

## 🔮 Roadmap

- Ground flight/hotel pricing with a real fare API (e.g. Amadeus Self-Service)
- Shareable multi-user plan links

## 👤 Author

Janvi Prajapati

## 📄 License

MIT License
