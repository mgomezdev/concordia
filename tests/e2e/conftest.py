from __future__ import annotations

import uuid

import pytest
import requests

import plugin_setup
from helpers import LAMINUS_URL, THEMIS_URL, _fetch_known_profile, authed_session


# ── plugin setup (BIZ-305) ────────────────────────────────────────────────────
# Cases declare what their path needs with @pytest.mark.requires(...) (see plugin_setup.py). The plugins behind the
# selected cases' capabilities are enabled once, before seeding; a case whose plugin is unusable is skipped or failed.

_NEEDED = pytest.StashKey[set]()       # plugin ids the selected cases need
_STATUS = pytest.StashKey[object]()    # what _plugin_status found


def _requirements(item: pytest.Item) -> tuple[list[str], str | None]:
    caps: list[str] = []
    override = None
    for m in item.iter_markers(plugin_setup.MARKER):
        c, o = plugin_setup.required(m.args, m.kwargs)
        caps += c
        override = override or o
    return caps, override


def pytest_collection_finish(session: pytest.Session) -> None:
    """Record which plugins the selected (not already skipped) cases need."""
    needed: set[str] = set()
    for item in session.items:
        if item.get_closest_marker("skip"):
            continue
        try:
            caps, _ = _requirements(item)
        except ValueError:
            continue                  # reported against the case itself in pytest_runtest_setup
        needed.update(plugin_setup.CAPABILITIES[c].plugin for c in caps)
    session.config.stash[_NEEDED] = needed


def _plugin_status(config: pytest.Config) -> dict[str, str | None] | Exception:
    """Enable the needed plugins once per session; plugin id -> None (usable) or why not, or the error reaching Themis."""
    if _STATUS not in config.stash:
        try:
            config.stash[_STATUS] = plugin_setup.setup_plugins(authed_session(), THEMIS_URL, config.stash.get(_NEEDED, set()))
        except requests.RequestException as exc:
            config.stash[_STATUS] = exc
    return config.stash[_STATUS]


def pytest_runtest_setup(item: pytest.Item) -> None:
    if not item.config.getoption("--integration", default=False):
        return
    caps, override = _requirements(item)      # an undeclared capability raises here, failing this case by name
    if not caps:
        return
    status = _plugin_status(item.config)
    if isinstance(status, (requests.ConnectionError, requests.Timeout)):
        pytest.skip(f"Themis not reachable at {THEMIS_URL} to set up plugins for {caps}: {status}")
    if isinstance(status, Exception):
        pytest.fail(f"Could not set up Themis plugins for {caps}: {status}", pytrace=False)
    outcome = plugin_setup.verdict(caps, override, status)
    if outcome is None:
        return
    action, message = outcome
    if action == "fail":
        pytest.fail(message, pytrace=False)
    pytest.skip(message)


@pytest.fixture(scope="session")
def http(request) -> requests.Session:
    s = authed_session()
    try:
        s.get(f"{THEMIS_URL}/api/v1/health", timeout=5).raise_for_status()
    except Exception as exc:
        pytest.skip(f"Themis not reachable at {THEMIS_URL}: {exc}")
    return s


@pytest.fixture(scope="session", autouse=True)
def seed_test_data(request) -> None:
    """Seed Themis with known printers before any test runs. No-op without --integration.

    Runs only after plugin setup, and only when a selected case needs the `printers` capability and its plugin is usable:
    a run of core-only (or G-code-only) cases neither needs nor enables the mock printer plugin.
    """
    if not request.config.getoption("--integration", default=False):
        return
    status = _plugin_status(request.config)
    printers_plugin = plugin_setup.CAPABILITIES["printers"].plugin
    if not isinstance(status, dict) or status.get(printers_plugin, "not needed") is not None:
        return

    from seed import PRINTERS

    s = authed_session()
    try:
        s.get(f"{THEMIS_URL}/api/v1/health", timeout=5).raise_for_status()
    except Exception as exc:
        pytest.skip(f"Themis not reachable for seeding: {exc}")

    resp = s.get(f"{THEMIS_URL}/api/v1/printers", timeout=10)
    resp.raise_for_status()
    existing = {p["name"]: p["id"] for p in resp.json()}

    for pdef in PRINTERS:
        if pdef["name"] in existing:
            printer_id = existing[pdef["name"]]
        else:
            payload = {k: v for k, v in pdef.items() if not k.startswith("_")}
            if pdef.get("_inject_laminus_profiles"):
                try:
                    known_profile = _fetch_known_profile(LAMINUS_URL, pdef.get("_known_machine_name"))
                except Exception:
                    known_profile = {}
                if known_profile.get("machine_name"):
                    payload["orca_printer_profiles"] = [known_profile["machine_name"]]
                    payload["current_orca_printer_profile"] = known_profile["machine_name"]
            resp = s.post(f"{THEMIS_URL}/api/v1/printers", json=payload, timeout=10)
            resp.raise_for_status()
            printer_id = resp.json()["id"]
        if pdef.get("_queue_on") is False:
            s.patch(
                f"{THEMIS_URL}/api/v1/printers/{printer_id}",
                json={"queue_on": False},
                timeout=10,
            ).raise_for_status()


@pytest.fixture
def project_id(http: requests.Session):
    resp = http.post(
        f"{THEMIS_URL}/api/v1/projects",
        json={"name": f"E2E Test {uuid.uuid4().hex[:6]}", "order_type": "internal"},
        timeout=10,
    )
    resp.raise_for_status()
    pid = resp.json()["id"]
    yield pid
    try:
        http.delete(f"{THEMIS_URL}/api/v1/projects/{pid}", timeout=10)
    except Exception:
        pass


@pytest.fixture
def fixed_project_id(http: requests.Session, project_id: int) -> int:
    """Use immediate packing for tests that expect generate to create jobs or files."""
    response = http.get(f"{THEMIS_URL}/api/v1/projects/{project_id}/groups", timeout=10)
    if response.status_code == 404 or "json" not in response.headers.get("content-type", ""):
        # Releases before print groups always pack immediately. Their unknown routes fall through
        # to the SPA (200 text/html), not a 404, so the content type is the signal too.
        return project_id
    response.raise_for_status()
    group_id = next(group["id"] for group in response.json() if group["is_default"])
    http.patch(
        f"{THEMIS_URL}/api/v1/projects/{project_id}/groups/{group_id}",
        json={"strategy": "fixed"},
        timeout=10,
    ).raise_for_status()
    return project_id
