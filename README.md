# Factory Floor Traffic & Bay Interlock System

An Industrial IoT traffic interlock and bay controller for factory corridors. The system demonstrates a framework-independent traffic state machine, priority-based scheduling, safe signal transitions, simulated PLC/controller communication, persistent junction state, idempotent telemetry ingestion, audit history, and a React operator console.

<p align="center">
  <a href="https://factory-interlock-system.vercel.app/"><strong>Live Application</strong></a>
  &nbsp; | &nbsp;
  <a href="https://backend-production-9ea61f6b.up.railway.app/docs"><strong>API Documentation (Swagger)</strong></a>
</p>

> **Assessment scope:** This is a software simulation of a factory traffic interlock system. The controller adapter simulates PLC behaviour; it is not connected to real traffic lights or industrial PLC hardware.

## Live Deployment

- **Main application:** <https://factory-interlock-system.vercel.app/>
- **Backend API base URL:** <https://backend-production-9ea61f6b.up.railway.app>
- **Interactive API documentation:** <https://backend-production-9ea61f6b.up.railway.app/docs>

The frontend is deployed on Vercel and the FastAPI backend is deployed on Railway. The frontend uses `VITE_API_BASE_URL` to connect to the backend API.

## Project Structure

The submission is expected to use this folder structure:

```text
factory-interlock-system/
├── README.md
├── backend/
│   ├── main.py
│   ├── adapter/
│   │   ├── __init__.py
│   │   └── controller.py
│   ├── domain/
│   │   ├── __init__.py
│   │   ├── engine.py
│   │   └── models.py
│   ├── persistence/
│   │   ├── __init__.py
│   │   └── database.py
│   ├── tests/
│   ├── requirements.txt
│   └── pytest.ini
├── frontend/
│   ├── index.html
│   ├── package.json
│   ├── vite.config.js
│   ├── tailwind.config.js
│   ├── postcss.config.js
│   ├── .env.example
│   └── src/
│       ├── App.jsx
│       ├── api.js
│       ├── index.css
│       ├── main.jsx
│       └── components/
│           ├── AuditLog.jsx
│           ├── ControlPanel.jsx
│           └── IntersectionView.jsx
└── API_Documentation/
    └── openapi.json
```

## Quick Start: Local Execution

### Prerequisites

- Python 3.10 or newer
- Node.js 18 or newer and npm
- Windows, macOS, or Linux

### 1. Start the backend

Open a terminal in the project root:

```bash
cd backend
python -m venv .venv
```

Activate the virtual environment.

**Windows PowerShell:**

```powershell
.venv\Scripts\Activate.ps1
```

**macOS or Linux:**

```bash
source .venv/bin/activate
```

Install the backend dependencies and run the tests:

```bash
pip install -r requirements.txt
pytest -v
```

At the time this README was prepared, the backend test suite returned **20 passed** with `pytest -q`.

Start FastAPI with one worker:

```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --workers 1
```

The backend automatically provisions `JUNC-A` on first startup if it does not already exist. Junction state, processed event IDs, and audit records are stored in SQLite. The default database filename is `interlock.db` in the backend working directory. To choose another database path, set `INTERLOCK_DB_PATH` before starting the server.

### 2. Start the frontend

Open a second terminal in the project root:

```bash
cd frontend
npm install
```

Copy `.env.example` to `.env`. For local development, the example value is:

```env
VITE_API_BASE_URL=http://localhost:8000/api
```

Start the Vite development server:

```bash
npm run dev
```

Open the local URL printed by Vite. With the default Vite configuration, this is normally:

```text
http://localhost:5173
```

To check the frontend production bundle locally, run:

```bash
npm run build
npm run preview
```

A production build should be run in the submission environment before delivery. Do not treat source syntax checks as a substitute for a successful Vite build.

## API Documentation and API Collection

FastAPI generates the API specification from the running application. Start the backend, then open:

- Swagger UI: `http://127.0.0.1:8000/docs`
- ReDoc: `http://127.0.0.1:8000/redoc`
- OpenAPI JSON: `http://127.0.0.1:8000/openapi.json`

To save the OpenAPI specification in the submission, create an `API_Documentation` folder in the project root and download the JSON while the backend is running.

**Windows PowerShell:**

```powershell
New-Item -ItemType Directory -Force API_Documentation
Invoke-WebRequest `
  -Uri "http://127.0.0.1:8000/openapi.json" `
  -OutFile ".\API_Documentation\openapi.json"
```

**macOS or Linux:**

```bash
mkdir -p API_Documentation
curl http://127.0.0.1:8000/openapi.json \
  --output API_Documentation/openapi.json
```

The OpenAPI JSON is the machine-readable API documentation. Swagger UI is useful for manually trying the endpoints. An exported Postman collection or `.http` request file may also be included, but neither is required for the OpenAPI export described above.

### API endpoints

| Method | Endpoint                                | Purpose                                                                      |
| ------ | --------------------------------------- | ---------------------------------------------------------------------------- |
| `GET`  | `/api/health`                           | Backend health and junction count                                            |
| `GET`  | `/api/junctions`                        | List configured junctions                                                    |
| `POST` | `/api/junctions`                        | Create a junction dynamically                                                |
| `GET`  | `/api/junctions/{junction_id}`          | Read one junction's current state                                            |
| `POST` | `/api/telemetry/events`                 | Ingest vehicle arrival or clearance telemetry                                |
| `POST` | `/api/junctions/{junction_id}/commands` | Submit manual or recovery intents                                            |
| `POST` | `/api/controller/ack`                   | Simulate controller ACK, NACK, OFFLINE, DELAYED_ACK, or MANUAL_ACK behaviour |
| `GET`  | `/api/junctions/{junction_id}/history`  | Read filterable audit history                                                |

The history endpoint supports `event_type`, `direction`, `mode`, and `limit` query parameters. The maximum supported history limit is 500 records per request.

## 1. Architecture & Concurrency Strategy

- **API:** `backend/main.py` provides the FastAPI endpoints.
- **Domain:** `backend/domain/` contains the state machine, scheduler, models, and safety checks.
- **Controller adapter:** `backend/adapter/` simulates PLC commands and responses.
- **Persistence:** `backend/persistence/` stores junction state, processed event IDs, and audit records in SQLite.
- **Frontend:** `frontend/` contains the React operator console.

A process-local `asyncio.Lock` serializes operations for each junction. The application should run with one Uvicorn worker (`--workers 1`); multiple workers or instances require shared locking. Timers run in the background, not through blocking sleeps in HTTP handlers.

## 2. Scheduling & State Machine

The automatic scheduler scores each axis using:

```text
Score = (Queue Size × 10) + Sum of Vehicle Priority
      + (Maximum Wait Seconds × 1.5) + Starvation Bonus
```

Vehicle priorities are `EMERGENCY = 1000`, `TRUCK = 30`, `FORKLIFT = 15`, and `EMPLOYEE_VEHICLE = 5`. An axis with waiting vehicles receives a 500-point starvation bonus after its oldest vehicle has waited 25 seconds. Ties go to the axis served least recently.

The signal phases are `ALL_RED`, `NS_GREEN`, `NS_YELLOW`, `EW_GREEN`, and `EW_YELLOW`. A change between opposing green phases must follow **5 seconds of YELLOW** and **2 seconds of ALL_RED**. The backend tracks requested (`desired`) and controller-confirmed (`actual`) phases separately. Emergency traffic takes priority over manual and automatic operation; manual requests expire after their configured duration. Controller failures and ACK timeouts place the junction in `DEGRADED` mode.

## 3. Crash Recovery Protocol

The application saves junction state, active vehicle queues, sequence-number watermarks, processed event IDs, and audit records in SQLite. After a restart, it restores the saved state, clears stale pending-command metadata, and uses a conservative `DEGRADED` recovery process rather than immediately resuming normal scheduling.

Because the controller is simulated, this recovery cannot verify a physical signal. A real installation must read back the PLC state and confirm the junction is safe before returning to normal operation.

## 4. Assumptions / Questions / Requirement Issues

- Telemetry may include `junction_id`; when omitted, the API uses `JUNC-A`.
- Arrival events require a direction. Clearance events can use the direction already stored for that vehicle.
- Events are deduplicated by `event_id`; sequence numbers are tracked per vehicle.
- Server receipt time is used to calculate queue waiting time.
- SQLite and process-local locks are used for this single-worker assessment implementation.
- Audit records are append-only through the application API; direct database edits are not prevented.
- PLC responses are simulated. Authentication, role-based access, and real PLC integration are outside the current implementation.

## 5. Implementation Status & Next Steps

**Implemented:** Junction state machine and safety checks; telemetry ingestion and deduplication; priority scheduling; emergency preemption and manual override; simulated PLC responses; SQLite persistence and recovery; REST API; React operator console; audit history; and concurrent stress-test controls.

**Before submission:** Run `pytest -v` in `backend/` and `npm run build` in `frontend/`. Include the exported OpenAPI JSON file in `API_Documentation/`.

**Possible future work:** MQTT support, SSE/WebSockets, shared locking for multiple workers, operator authentication, and verified physical PLC readback.

## 6. AI / Tool Usage

- **Gemini:** Used for initial scaffolding, brainstorming edge cases, and drafting initial test ideas.
- **ChatGPT:** Used for code review, debugging discussions, frontend refinements, and documentation support.
