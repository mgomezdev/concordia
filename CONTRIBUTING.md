# Concordia — Contributor Reference

Concordia (this repo, `concordia` on disk) is the orchestration layer for the full 3D printing stack. It owns `docker-compose.yml` and the cross-service E2E test suite. It contains no application code.

> **About this project.** This suite (Concordia, Themis, Laminus, Ordinus) is being built as an exercise in full agent-driven coding under human oversight — the goal is both a genuinely useful tool and a practical, working example of emerging techniques in prompt design, multi-agent workflows, and harnessing.

> 📖 **Setting the stack up, or just using it?** See the [user wiki](docs/wiki/Home.md) — install
> walkthrough, screen-by-screen guides, integrations, and troubleshooting. This file is the
> contributor reference; the wiki is the user-facing one.

---

## What's in This Repo

```
concordia/
├── docker-compose.yml          # Production: pull images from Docker Hub
├── docker-compose.local.yml    # Dev override: build from local sibling repos
├── docker-compose.test.yml     # CI test stack: mock-laminus + Themis + Ordinus + mock-spoolman
├── .env                        # Active env overrides (not committed)
├── .env.example                # Reference env vars
├── CLAUDE.md                   # Claude Code project instructions
├── CONTRIBUTING.md             # This file
├── docs/
│   ├── slicing-flow.md         # Full slicing pipeline (Mermaid diagrams)
│   └── superpowers/specs/      # Feature design documents
└── tests/
    └── e2e/
        ├── conftest.py          # Session-scoped seed_test_data fixture (printers, profiles)
        ├── helpers.py           # THEMIS_URL, LAMINUS_URL, ORDINUS_URL; shared helpers
        ├── seed.py              # Declarative test data (PRINTERS list)
        ├── test_centauri_slice.py
        ├── test_ordinus_themis_integration.py
        ├── test_project_jobs.py
        └── test_ui.py           # Playwright UI tests
```

---

## The Stack

Three services, all managed by Docker Compose:

| Service | Repo | Role | Port |
|---|---|---|---|
| `laminus` | `../laminus` | OrcaSlicer sidecar — profile catalog, slicing, 3MF packing | Internal :5000 only |
| `themis` | `../themis` | Print queue, job lifecycle, printer management, REST API + React frontend | `HOST_PORT` (default 8001) |
| `ordinus` | `../ordinus` | Gridfinity bin layout tool, BOM generation, Themis integration | `ORDINUS_PORT` (default 3002) |

### Dependency chain

```
laminus (healthcheck: GET /api/v1/health)
  └─ themis (depends_on: laminus healthy) (healthcheck: GET /api/v1/health)
       └─ ordinus (depends_on: themis healthy)
```

Laminus must pass its healthcheck before Themis starts. Themis must pass its healthcheck before Ordinus starts. This ordering ensures the profile catalog is warm and Themis is ready before either downstream service tries to reach them.

---

## Running the Stack

### Docker Hub images (production / quick start)

```bash
cp .env.example .env
# Edit .env if you need different ports
docker compose up
```

Themis: `http://localhost:8001`
Ordinus: `http://localhost:3002`

### Local source builds (development)

The `docker-compose.local.yml` file overrides the image pulls with local builds from sibling repos. The sibling repos must exist at the same directory level:

```
parent-dir/
├── concordia/        ← this repo (Concordia)
├── themis/
├── orca/             ← Laminus source (note: dir is named "orca")
└── ordinus/              ← Ordinus source
```

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build
```

To rebuild a single service after code changes:
```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up --build themis
```

---

## Environment Variables

Defined in `.env` (copy from `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `HOST_PORT` | `8001` | Host port for Themis |
| `ORDINUS_PORT` | `3002` | Host port for Ordinus |
| `ORCA_VERSION` | `2.4.1` | OrcaSlicer AppImage version for Laminus |

Laminus passes `ORCA_VERSION` to its entrypoint script, which downloads the matching AppImage if not already in the `laminus-slicer` named volume.

---

## Named Volumes

| Volume | Mounted in | Purpose |
|---|---|---|
| `themis-data` | `/data` in themis | Themis DB, library files, gcode cache |
| `laminus-config` | `/config` in laminus | User OrcaSlicer profiles |
| `laminus-data` | `/data` in laminus | Catalog cache, job temp files |
| `laminus-slicer` | `/opt/orcaslicer` in laminus | Extracted OrcaSlicer AppImage (downloaded once) |
| `ordinus-config` | `/config` in ordinus | Ordinus SQLite DB |
| `ordinus-data` | `/data` in ordinus | Generated STLs, images, thumbnails |

---

## E2E Tests

E2E tests target a running stack. The `conftest.py` session fixture seeds known test data (placeholder printers, profiles) before any test runs.

```bash
# Stack must be running first (docker compose up or docker-compose.test.yml for CI)
pytest tests/e2e/test_centauri_slice.py --integration
pytest tests/e2e/test_ordinus_themis_integration.py --integration

# Run the integration suite
pytest tests/e2e/ --integration

# Include the real-only journeys on a disposable full stack.
CONCORDIA_REAL_STACK=1 ORDINUS_LAMINUS_URL=http://laminus:5000 pytest tests/e2e/ --integration

# Override service URLs (defaults match .env):
THEMIS_URL=http://localhost:8001 ORDINUS_URL=http://localhost:3002 pytest tests/e2e/ --integration
```

The real-only journeys exercise an Ordinus browser handoff to Themis. It
uses `ORDINUS_THEMIS_URL` inside Docker and `THEMIS_URL` for browser access.

To include the physical Elegoo Centauri Carbon scan and camera journey, set
`CONCORDIA_CAMERA_PRINTER_IP` to one printer reachable from the isolated Themis
container and run it first on a fresh test stack with an empty queue. The test
adds a temporary registration, disables its queue assignment, and removes it
after checking a camera snapshot. It does not start a print. CI runs without a
physical printer by default.

### Plugins a case needs

No Themis plugin is assumed present or enabled: `mock` ships disabled, and slicing (`laminus`) is optional on a real install.
A case declares the capabilities its path needs, and a case that declares none needs only Themis core:

```python
@pytest.mark.requires("printers", "slicing")   # optional: on_missing="skip" | "fail"
def test_something(...): ...
```

Capabilities and the plugin behind each live in `tests/e2e/plugin_setup.py` (`CAPABILITIES`): `printers` → `mock`,
`slicing` / `packing` → `laminus`. Before the first test, the plugins behind the *selected* cases' capabilities are resolved
against `GET /api/v1/plugins`; a disabled one is enabled (`PUT /api/v1/plugins/{id}`), an enabled one is left alone. A case
whose plugin is not installed or cannot be enabled is skipped (`slicing`, `packing`) or errors (`printers`) with a message
naming the capability and plugin; an undeclared capability errors that case. Selection (`-k` / `-m`) decides what gets
enabled: a run that selects no `slicing`/`packing` case leaves a disabled `laminus` disabled, and with `laminus` absent those
cases skip while the rest run.

### Test data seeding

`conftest.py` runs a session-scoped `seed_test_data` fixture before any test, after plugin setup and only when a selected case
needs `printers` (whose `mock` plugin is then enabled). It:
- Creates the `Elegoo Centauri Carbon (placeholder)` mock printer in Themis (with `queue_on=False` so the queue engine never auto-processes its jobs — keeps them in "queued" for UI tests)
- Injects the Elegoo Centauri Carbon OrcaSlicer profiles from Laminus into the printer record

`seed.py` declares the canonical test printer list (`PRINTERS`). Edit it to add fixtures needed by new tests.

### test_centauri_slice.py

Tests the Themis slicing pipeline end-to-end:
1. Upload a minimal binary STL to Themis files
2. Find the placeholder Elegoo Centauri Carbon printer
3. Confirm profile catalog is populated
4. Create a job with Elegoo process + filament profiles
5. Call `POST /api/v1/jobs/{id}/verify-slice`
6. Assert `ok=true`

Profiles used: `Elegoo Centauri Carbon 0.4 nozzle`, `0.16mm Optimal @Elegoo CC 0.4 nozzle`, `Elegoo PLA @ECC`

### test_ordinus_themis_integration.py

Tests the Ordinus → Themis bidirectional integration:
1. **Send layout** — sends a gridfinity layout to Themis; asserts `source_app=ordinus` and `source_layout_id` on the created project; asserts `themisProjectId` written back to Ordinus BOM generation row
2. **Resend dedup** — resending the same layout creates a new project but reuses the same Themis file IDs (per-layout content-hash dedup)
3. **Cross-layout dedup** — two layouts sharing the same bin model get the same Themis file IDs
4. **Full pipeline** — Ordinus BOM → send to Themis → verify-slice on Elegoo Centauri Carbon → `ok=true`

### test_project_jobs.py / test_ui.py

Additional Themis tests: job lifecycle via API, and Playwright-driven UI interaction tests.

### Live journeys

Run the mixed-file project journeys against disposable Themis and Laminus
instances with real OrcaSlicer. Set `THEMIS_URL`, `LAMINUS_URL` and the test
stack's `THEMIS_BOOTSTRAP_KEY` in the environment before running.

```bash
pytest tests/e2e/live/ --integration --live -v
```

The mixed-file cases exercise fixed and pooled groups, STL and 3MF models, and
pre-sliced G-code in both formats. They use offline printer records. The CI
workflows omit `--live`, which deselects these journeys even when CI uses real
services.

---

## Adding a New Service

1. Add the service to `docker-compose.yml` with:
   - A `healthcheck` (other services that depend on it need this)
   - `depends_on` referencing upstream services with `condition: service_healthy`
   - Named volumes for persistent data

2. Add a local build override in `docker-compose.local.yml`:
```yaml
services:
  myservice:
    build: ../my-repo
    image: ""
```

3. Add E2E tests in `tests/e2e/test_myservice_integration.py`.

---

## Docs

`docs/slicing-flow.md` — authoritative Mermaid diagram sequence for the full slicing pipeline (Laminus startup, profile discovery, job lifecycle, error paths). Update this when changing the slicing architecture.

`docs/superpowers/specs/` — feature design documents. Create a new file here when designing a non-trivial feature before implementing it.
