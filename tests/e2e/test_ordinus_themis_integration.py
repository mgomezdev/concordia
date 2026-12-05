"""
Integration test: Ordinus -> Themis "send-to-themis" integration.

Verifies:
  1. Sending a layout creates a Themis project with correct source fields
     (source_app, source_layout_id) and stores themisProjectId back in Ordinus
     bomGenerations.
  2. Resending the same layout reuses Themis library file IDs (per-layout dedup).
  3. Two different layouts that share the same bin model reuse the same Themis
     library file IDs -- no duplicate library items are created.
  4. A layout sent to Themis can be queued for slicing on an Elegoo Centauri Carbon
     printer and reaches "sliced" status.

Requirements:
  - Ordinus running at ORDINUS_URL (default http://localhost:3001)
  - Themis  running at THEMIS_URL  (default http://localhost:8001)
  - Admin provisioned with the CI password file (or ORDINUS_E2E_ADMIN_PASSWORD)

Run:
    pytest tests/e2e/test_ordinus_themis_integration.py --integration
    ORDINUS_URL=http://localhost:3001 pytest tests/e2e/test_ordinus_themis_integration.py --integration
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import pytest
import requests
from playwright.sync_api import Page, expect
from helpers import (
    FILAMENT_PROFILE,
    MACHINE_PROFILE,
    ORDINUS_LAMINUS_URL,
    ORDINUS_THEMIS_URL,
    ORDINUS_URL,
    PROCESS_PROFILE,
    THEMIS_API_KEY,
    THEMIS_URL,
    _drain_active_jobs_for_printer,
    _find_centauri_placeholder_id,
    authed_session,
    ordinus_session,
)

# Every test here needs the Ordinus container, which only the `push` compose
# profile starts. Deselected via -m "not ordinus" on the 3-container `core` run.
pytestmark = pytest.mark.ordinus

BOM_TIMEOUT_S    = 120
SLICE_TIMEOUT_S  = 300
POLL_INTERVAL_S  = 5


# -- helpers ------------------------------------------------------------------

def _first_library_item(session: requests.Session) -> tuple[str, dict[str, Any]]:
    """Return (library_id, item) for the first available item."""
    resp = session.get(f"{ORDINUS_URL}/api/v1/libraries", timeout=10)
    resp.raise_for_status()
    lib_id: str = resp.json()["data"][0]["id"]

    resp = session.get(f"{ORDINUS_URL}/api/v1/libraries/{lib_id}/items", timeout=10)
    resp.raise_for_status()
    item: dict[str, Any] = resp.json()["data"][0]
    return lib_id, item


def _create_layout(session: requests.Session, name: str,
                   lib_id: str, item: dict[str, Any], quantity: int) -> int:
    resp = session.post(
        f"{ORDINUS_URL}/api/v1/layouts",
        json={
            "name": name,
            "gridX": 4, "gridY": 2, "widthMm": 168.0, "depthMm": 84.0,
            "placedItems": [{
                "libraryId": lib_id,
                "itemId": item["id"],
                "x": 0, "y": 0,
                "width": item["widthUnits"],
                "height": item["heightUnits"],
                "rotation": 0,
                "quantity": quantity,
            }],
        },
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["data"]["id"]


def _generate_and_wait(session: requests.Session, layout_id: int,
                       lib_id: str, item: dict[str, Any], quantity: int) -> None:
    resp = session.post(
        f"{ORDINUS_URL}/api/v1/bom/generate/{layout_id}",
        json={"bomItems": [{
            "libraryId": lib_id,
            "itemId": item["id"],
            "widthUnits": item["widthUnits"],
            "heightUnits": item["heightUnits"],
            "quantity": quantity,
        }]},
        timeout=10,
    )
    resp.raise_for_status()

    deadline = time.monotonic() + BOM_TIMEOUT_S
    while time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL_S)
        r = session.get(f"{ORDINUS_URL}/api/v1/bom/generation/{layout_id}", timeout=10)
        r.raise_for_status()
        status = r.json()["data"]["status"]
        if status == "ready":
            return
        if status == "error":
            pytest.fail(f"BOM generation failed for layout {layout_id}: "
                        f"{r.json()['data'].get('errorMessage')}")
    pytest.fail(f"BOM generation timed out for layout {layout_id}")


def _send_to_themis(session: requests.Session, layout_id: int) -> int:
    resp = session.post(
        f"{ORDINUS_URL}/api/v1/bom/send-to-themis/{layout_id}",
        timeout=30,
    )
    resp.raise_for_status()
    url: str = resp.json()["data"]["projectUrl"]
    return int(url.rstrip("/").split("/")[-1])


def _themis_project(project_id: int) -> dict[str, Any]:
    resp = authed_session().get(f"{THEMIS_URL}/api/v1/projects/{project_id}", timeout=10)
    resp.raise_for_status()
    return resp.json()


def _themis_project_file_ids(project_id: int) -> list[int]:
    return sorted(item["file_id"] for item in _themis_project(project_id).get("items", []))



# -- fixtures -----------------------------------------------------------------

@pytest.fixture(scope="module")
def ordinus(request: pytest.FixtureRequest) -> requests.Session:
    s = ordinus_session()
    request.addfinalizer(s.close)
    try:
        s.get(f"{ORDINUS_URL}/api/v1/health", timeout=5).raise_for_status()
    except Exception as exc:
        pytest.skip(f"Ordinus not reachable at {ORDINUS_URL}: {exc}")
    # Ordinus takes its Themis and Laminus URLs and its Themis key only from its
    # settings API (no env hooks; BIZ-298): mint a scoped key with the bootstrap key
    # and hand all three over. Laminus is what BOM generation packs its 3MF through.
    minted = authed_session().post(
        f"{THEMIS_URL}/api/v1/api-keys",
        json={
            "name": "e2e-ordinus",
            "scopes": ["files:read", "files:write", "projects:read", "projects:write"],
        },
        timeout=10,
    )
    minted.raise_for_status()
    s.patch(
        f"{ORDINUS_URL}/api/v1/settings",
        json={
            "themis_url": ORDINUS_THEMIS_URL,
            "themis_api_key": minted.json()["key"],
            "laminus_url": ORDINUS_LAMINUS_URL,
        },
        timeout=10,
    ).raise_for_status()
    return s


@pytest.fixture(scope="module")
def themis(request: pytest.FixtureRequest) -> requests.Session:
    s = authed_session()
    try:
        s.get(f"{THEMIS_URL}/api/v1/health", timeout=5).raise_for_status()
    except Exception as exc:
        pytest.skip(f"Themis not reachable at {THEMIS_URL}: {exc}")
    return s


@pytest.fixture(scope="module")
def library_item(ordinus: requests.Session) -> tuple[str, dict[str, Any]]:
    return _first_library_item(ordinus)


# -- tests --------------------------------------------------------------------

@pytest.mark.integration
@pytest.mark.real_stack
def test_ordinus_bom_browser_handoff_to_themis(
    page: Page,
    ordinus: requests.Session,
    themis: requests.Session,
    library_item: tuple[str, dict[str, Any]],
    request: pytest.FixtureRequest,
) -> None:
    """Generate a BOM in the Ordinus UI, send it, and open the resulting Themis project."""
    lib_id, item = library_item
    layout_name = f"E2E Browser Handoff {uuid4().hex[:8]}"
    layout_id = _create_layout(ordinus, layout_name, lib_id, item, quantity=2)
    request.addfinalizer(lambda: ordinus.delete(f"{ORDINUS_URL}/api/v1/layouts/{layout_id}", timeout=10).raise_for_status())
    assert ordinus.cookies, "The real-stack journey requires an authenticated Ordinus admin"
    page.context.add_cookies([
        {"name": cookie.name, "value": cookie.value, "url": ORDINUS_URL}
        for cookie in ordinus.cookies
    ])
    page.add_init_script("localStorage.setItem('gridfinity-walkthrough-seen', 'true');")
    page.goto(f"{ORDINUS_URL}/configs")
    card = page.locator(".saved-config-card").filter(has_text=layout_name)
    card.get_by_role("button", name="Edit", exact=True).click()
    expect(page.locator(".canvas-breadcrumb-current")).to_contain_text(layout_name)
    page.locator(".nav-tab").filter(has_text="BOM").click()
    panel = page.locator(".bom-generation-panel")
    panel.get_by_role("button", name="Generate", exact=True).click()
    expect(panel.get_by_role("button", name="Download 3MF")).to_be_enabled(timeout=BOM_TIMEOUT_S * 1000)
    panel.get_by_role("button", name="Send to Themis").click()
    link = panel.get_by_role("link", name="Open in Themis")
    expect(link).to_be_visible(timeout=30_000)
    target = urlparse(link.get_attribute("href"))
    expected_origin = urlparse(ORDINUS_THEMIS_URL)
    assert (target.scheme, target.netloc) == (expected_origin.scheme, expected_origin.netloc)
    assert target.path.startswith("/projects/")
    project_id = int(target.path.rsplit("/", 1)[-1])
    request.addfinalizer(lambda: themis.delete(f"{THEMIS_URL}/api/v1/projects/{project_id}", timeout=10).raise_for_status())

    project = _themis_project(project_id)
    assert project["source_app"] == "ordinus" and project["source_layout_id"] == layout_id
    assert project["items"], "The transferred project must contain printable parts"
    # Ordinus uses the Docker hostname. Use the same project path on the browser-facing origin.
    themis_page = page.context.new_page()
    if THEMIS_API_KEY:
        themis_page.add_init_script(f"localStorage.setItem('themis.apiKey', {THEMIS_API_KEY!r});")
    themis_page.goto(f"{THEMIS_URL}{target.path}")
    expect(themis_page.get_by_role("heading", name=layout_name, exact=True, level=2)).to_be_visible()


@pytest.mark.integration
def test_send_to_themis_source_fields_and_bidirectional_link(
    ordinus: requests.Session,
    themis: requests.Session,
    library_item: tuple[str, dict[str, Any]],
) -> None:
    """Themis project carries Ordinus source fields; themisProjectId stored back in Ordinus."""
    lib_id, item = library_item

    layout_id = _create_layout(ordinus, "E2E: source fields test", lib_id, item, quantity=2)
    _generate_and_wait(ordinus, layout_id, lib_id, item, quantity=2)
    themis_pid = _send_to_themis(ordinus, layout_id)

    # Bidirectional link: themisProjectId written back to bomGenerations
    gen = ordinus.get(f"{ORDINUS_URL}/api/v1/bom/generation/{layout_id}",
                      timeout=10).json()["data"]
    assert gen["themisProjectId"] == themis_pid, (
        f"Expected themisProjectId={themis_pid}, got {gen['themisProjectId']}"
    )

    # Source fields on Themis project
    proj = _themis_project(themis_pid)
    assert proj["source_app"] == "ordinus"
    assert proj["source_layout_id"] == layout_id


@pytest.mark.integration
def test_resend_same_layout_reuses_file_ids(
    ordinus: requests.Session,
    themis: requests.Session,
    library_item: tuple[str, dict[str, Any]],
) -> None:
    """Resending the same layout resumes the existing Themis project (no duplicate
    project, no duplicate items) -- see themis.controller.ts's resume-on-retry design."""
    lib_id, item = library_item

    layout_id = _create_layout(ordinus, "E2E: resend dedup test", lib_id, item, quantity=1)
    _generate_and_wait(ordinus, layout_id, lib_id, item, quantity=1)

    pid_first = _send_to_themis(ordinus, layout_id)
    file_ids_after_first = _themis_project_file_ids(pid_first)

    pid_second = _send_to_themis(ordinus, layout_id)
    file_ids_after_second = _themis_project_file_ids(pid_second)

    assert pid_first == pid_second, (
        "Resending the same layout should resume the existing Themis project, not create a new one"
    )
    assert file_ids_after_first == file_ids_after_second, (
        "Resending the same layout must not add duplicate items to the Themis project"
    )


@pytest.mark.integration
def test_shared_bin_model_across_layouts_reuses_file_ids(
    ordinus: requests.Session,
    themis: requests.Session,
    library_item: tuple[str, dict[str, Any]],
) -> None:
    """Two layouts containing the same bin model share Themis library file IDs.

    Layout A and layout B both contain bin-1x1 (same STL content).  Sending
    each layout to Themis must not create duplicate library items -- the file
    uploaded for layout A must be reused when layout B is sent.
    """
    lib_id, item = library_item

    layout_a = _create_layout(ordinus, "E2E: shared bin A", lib_id, item, quantity=2)
    layout_b = _create_layout(ordinus, "E2E: shared bin B", lib_id, item, quantity=3)

    _generate_and_wait(ordinus, layout_a, lib_id, item, quantity=2)
    _generate_and_wait(ordinus, layout_b, lib_id, item, quantity=3)

    pid_a = _send_to_themis(ordinus, layout_a)
    pid_b = _send_to_themis(ordinus, layout_b)

    file_ids_a = _themis_project_file_ids(pid_a)
    file_ids_b = _themis_project_file_ids(pid_b)

    assert file_ids_a, "Project A should have at least one item"
    assert file_ids_a == file_ids_b, (
        f"Both layouts use the same bin model but got different Themis file IDs.\n"
        f"  Layout A (project {pid_a}) file_ids: {file_ids_a}\n"
        f"  Layout B (project {pid_b}) file_ids: {file_ids_b}\n"
        "The dedup check must match by content hash within the target folder."
    )


@pytest.mark.integration
@pytest.mark.requires("printers", "slicing")
def test_ordinus_layout_slices_on_elegoo_centauri(
    ordinus: requests.Session,
    themis: requests.Session,
    library_item: tuple[str, dict[str, Any]],
) -> None:
    """End-to-end: Ordinus layout -> Themis project -> slice on Elegoo Centauri Carbon.

    Verifies the full print-prep pipeline:
      1. BOM generation produces STLs for the layout
      2. send-to-themis uploads those STLs to the Themis library
      3. The Themis library file can be used as the source for a print job
      4. The Laminus sidecar slices the gridfinity STL with Elegoo Centauri Carbon
         profiles and the job reaches "sliced" status
    """
    lib_id, item = library_item

    # Build a fresh layout and send it to Themis
    layout_id = _create_layout(ordinus, "E2E: Elegoo Centauri slice test",
                               lib_id, item, quantity=1)
    _generate_and_wait(ordinus, layout_id, lib_id, item, quantity=1)
    themis_pid = _send_to_themis(ordinus, layout_id)

    # Use the first STL file uploaded to Themis as our print job source
    file_ids = _themis_project_file_ids(themis_pid)
    assert file_ids, (
        f"Themis project {themis_pid} has no files after send-to-themis "
        f"for layout {layout_id}"
    )
    uploaded_file_id = file_ids[0]

    # Find the Elegoo Centauri Carbon placeholder printer in Themis
    printer_id = _find_centauri_placeholder_id(themis)
    if printer_id is None:
        pytest.skip("Placeholder Elegoo Centauri Carbon printer not found in Themis -- is it seeded?")

    # Clear any leftover active jobs so the queue engine can slice our new job
    _drain_active_jobs_for_printer(themis, printer_id)

    # Confirm Laminus serves the Centauri Carbon profiles for this printer
    resp = themis.get(f"{THEMIS_URL}/api/v1/printers/{printer_id}/profiles", timeout=15)
    resp.raise_for_status()
    profiles = resp.json()
    assert PROCESS_PROFILE in profiles["print_profiles"], (
        f"{PROCESS_PROFILE!r} not available for printer {printer_id}. "
        f"Available: {profiles['print_profiles']}"
    )
    assert FILAMENT_PROFILE in profiles["filament_profiles"], (
        f"{FILAMENT_PROFILE!r} not available for printer {printer_id}. "
        f"Available: {profiles['filament_profiles']}"
    )

    # Create job targeting the Elegoo Centauri Carbon placeholder
    resp = themis.post(
        f"{THEMIS_URL}/api/v1/jobs",
        json={
            "uploaded_file_id": uploaded_file_id,
            "plate_number": 1,
            "printer_configs": [
                {
                    "printer_id": printer_id,
                    "print_profile": PROCESS_PROFILE,
                    "filament_profile": FILAMENT_PROFILE,
                    "filament_type": "any",
                    "filament_color": "any",
                }
            ],
        },
        timeout=15,
    )
    resp.raise_for_status()
    job_id = resp.json()["id"]

    # Printers are not queue-eligible — use verify-slice to trigger slicing directly.
    try:
        resp = themis.post(
            f"{THEMIS_URL}/api/v1/jobs/{job_id}/verify-slice",
            json={"printer_id": printer_id},
            timeout=SLICE_TIMEOUT_S,
        )
        result = resp.json()
    finally:
        try:
            themis.post(f"{THEMIS_URL}/api/v1/jobs/{job_id}/cancel", timeout=10)
        except Exception:
            pass

    assert result.get("ok") is True, (
        f"verify-slice failed for job {job_id}: {result.get('error')!r}\n"
        f"  Ordinus layout: {layout_id}, Themis project: {themis_pid}, "
        f"file_id: {uploaded_file_id}\n"
        "Check logs: docker compose logs laminus | tail -50"
    )
