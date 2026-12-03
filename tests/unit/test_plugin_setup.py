"""BIZ-305: e2e cases declare the Themis capabilities they need; their plugins are enabled before seeding.

Two layers: the pure resolution logic in tests/e2e/plugin_setup.py against a mocked session, and the pytest wiring in
tests/e2e/conftest.py run end to end (in a subprocess) against a fake Themis that gates plugins like the real one.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

pytest_plugins = ["pytester"]

E2E = Path(__file__).parents[1] / "e2e"
_spec = importlib.util.spec_from_file_location("plugin_setup_under_test", E2E / "plugin_setup.py")
ps = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ps            # dataclasses look the module up while building Capability
_spec.loader.exec_module(ps)

BASE = "http://themis"


def reply(status: int, body) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.url = BASE
    return r


def plugin(pid, enabled, loaded=True, error=None):
    return {"id": pid, "enabled": enabled, "loaded": loaded, "error": error}


# ── plugin_setup.setup_plugins ────────────────────────────────────────────────

def test_enables_an_installed_but_disabled_plugin():
    s = Mock()
    s.get.return_value = reply(200, {"plugins": [plugin("mock", False)]})
    s.put.return_value = reply(200, plugin("mock", True))
    assert ps.setup_plugins(s, BASE, {"mock"}) == {"mock": None}
    s.put.assert_called_once_with(f"{BASE}/api/v1/plugins/mock", json={"enabled": True}, timeout=15)


def test_leaves_an_enabled_plugin_alone():
    s = Mock()
    s.get.return_value = reply(200, {"plugins": [plugin("laminus", True)]})
    assert ps.setup_plugins(s, BASE, {"laminus"}) == {"laminus": None}
    s.put.assert_not_called()


def test_touches_only_the_needed_plugins():
    s = Mock()
    s.get.return_value = reply(200, {"plugins": [plugin("mock", False), plugin("laminus", False)]})
    s.put.return_value = reply(200, plugin("mock", True))
    ps.setup_plugins(s, BASE, {"mock"})
    assert [c.args[0] for c in s.put.call_args_list] == [f"{BASE}/api/v1/plugins/mock"]


def test_nothing_needed_makes_no_request():
    s = Mock()
    assert ps.setup_plugins(s, BASE, set()) == {}
    s.get.assert_not_called()


def test_missing_unloaded_and_unenablable_plugins_are_reported():
    s = Mock()
    s.get.return_value = reply(200, {"plugins": [plugin("broken", False, loaded=False, error="import failed"),
                                                 plugin("refuses", False)]})
    s.put.return_value = reply(422, {"detail": "requires inventory.filament"})
    out = ps.setup_plugins(s, BASE, {"absent", "broken", "refuses"})
    assert out["absent"] == "is not installed"
    assert "not loaded" in out["broken"] and "import failed" in out["broken"]
    assert "HTTP 422" in out["refuses"] and "requires inventory.filament" in out["refuses"]


def test_still_disabled_after_put_is_reported():
    s = Mock()
    s.get.return_value = reply(200, {"plugins": [plugin("mock", False)]})
    s.put.return_value = reply(200, plugin("mock", False, error="dependency missing"))
    assert "still disabled" in ps.setup_plugins(s, BASE, {"mock"})["mock"]


def test_themis_without_plugin_api_gates_nothing():
    s = Mock()
    s.get.return_value = reply(404, {"detail": "Not Found"})
    assert ps.setup_plugins(s, BASE, {"mock", "laminus"}) == {"mock": None, "laminus": None}


def test_listing_error_propagates():
    s = Mock()
    s.get.return_value = reply(403, {"detail": "missing scope settings:read"})
    with pytest.raises(requests.HTTPError):
        ps.setup_plugins(s, BASE, {"mock"})


# ── plugin_setup.required / verdict ───────────────────────────────────────────

def test_undeclared_capability_names_itself():
    with pytest.raises(ps.UndeclaredCapability, match="'teleport'"):
        ps.required(("printers", "teleport"), {})


def test_bad_on_missing_is_rejected():
    with pytest.raises(ValueError, match="on_missing"):
        ps.required(("printers",), {"on_missing": "ignore"})


def test_verdict_none_when_every_plugin_usable():
    assert ps.verdict(["printers", "slicing"], None, {"mock": None, "laminus": None}) is None


def test_optional_capability_skips_and_names_capability_and_plugin():
    action, msg = ps.verdict(["slicing"], None, {"laminus": "not installed"})
    assert action == "skip"
    assert "'slicing'" in msg and "'laminus'" in msg and "not installed" in msg


def test_required_capability_fails():
    action, msg = ps.verdict(["printers"], None, {"mock": "could not be enabled: HTTP 422"})
    assert action == "fail" and "'printers'" in msg and "'mock'" in msg


def test_case_overrides_capability_default():
    assert ps.verdict(["slicing"], "fail", {"laminus": "not installed"})[0] == "fail"
    assert ps.verdict(["printers"], "skip", {"mock": "not installed"})[0] == "skip"


def test_any_failing_capability_fails_the_case():
    assert ps.verdict(["printers", "slicing"], None, {"mock": "not installed", "laminus": "not installed"})[0] == "fail"


# ── the pytest wiring, end to end against a fake Themis ───────────────────────

class FakeThemis:
    """Gates plugins like Themis: POST /printers with `printer_type: mock` 422s while the mock plugin is disabled."""

    def __init__(self, plugins: dict[str, bool], refuse: set[str] = frozenset()):
        self.plugins = dict(plugins)          # installed plugin id -> enabled
        self.refuse = set(refuse)             # PUT {"enabled": true} answers 422
        self.log: list[str] = []
        self.printers: list[dict] = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}")

            def do_GET(self):
                fake.log.append(f"GET {self.path}")
                if self.path == "/api/v1/health":
                    return self._send(200, {"ok": True})
                if self.path == "/api/v1/plugins":
                    return self._send(200, {"plugins": [{"id": p, "enabled": e, "loaded": True, "error": None}
                                                        for p, e in fake.plugins.items()]})
                if self.path == "/api/v1/printers":
                    return self._send(200, fake.printers)
                if self.path == "/api/v1/settings/queue":
                    return self._send(200, {"default_group_strategy": "pool"})
                self._send(404, {"detail": "Not Found"})

            def do_PUT(self):
                fake.log.append(f"PUT {self.path}")
                body = self._body()
                pid = self.path.rsplit("/", 1)[-1]
                if self.path.startswith("/api/v1/plugins/") and pid in fake.plugins:
                    if pid in fake.refuse:
                        return self._send(422, {"detail": f"{pid} needs something"})
                    fake.plugins[pid] = bool(body.get("enabled"))
                    return self._send(200, {"id": pid, "enabled": fake.plugins[pid], "error": None})
                if self.path == "/api/v1/settings/queue":
                    return self._send(200, body)
                self._send(404, {"detail": "Not Found"})

            def do_POST(self):
                fake.log.append(f"POST {self.path}")
                body = self._body()
                if self.path == "/api/v1/printers":
                    if body.get("printer_type") == "mock" and not fake.plugins.get("mock"):
                        return self._send(422, {"detail": "Plugin 'mock' is disabled; enable it before adding printers"})
                    fake.printers.append({"id": len(fake.printers) + 1, **body})
                    return self._send(201, fake.printers[-1])
                self._send(404, {"detail": "Not Found"})

            def do_PATCH(self):
                fake.log.append(f"PATCH {self.path}")
                self._body()
                self._send(200, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


CASES = '''
import pytest

@pytest.mark.integration
def test_core_only():
    pass

@pytest.mark.integration
@pytest.mark.requires("printers")
def test_needs_printers():
    pass

@pytest.mark.integration
@pytest.mark.requires("printers", "slicing")
def test_needs_slicing():
    pass

@pytest.mark.integration
@pytest.mark.requires("slicing", on_missing="fail")
def test_must_slice():
    pass
'''


@pytest.fixture
def run_suite(pytester, monkeypatch):
    """Lay out the real conftests/helpers next to CASES and run them against a FakeThemis."""
    shutil.copy(E2E.parent / "conftest.py", pytester.path / "conftest.py")
    e2e = pytester.mkdir("e2e")
    for name in ("conftest.py", "helpers.py", "plugin_setup.py", "seed.py"):
        shutil.copy(E2E / name, e2e / name)
    (e2e / "test_cases.py").write_text(CASES)
    fakes = []

    def run(fake: FakeThemis, *args: str):
        fakes.append(fake)
        monkeypatch.setenv("THEMIS_URL", fake.url)
        monkeypatch.setenv("LAMINUS_URL", "http://127.0.0.1:9")      # unreachable: seed tolerates a missing catalog
        monkeypatch.delenv("DEVELOP_STACK", raising=False)
        return pytester.runpytest_subprocess("--integration", "-v", "-rA", "-p", "no:cacheprovider", *args)

    yield run
    for f in fakes:
        f.close()


def test_clean_stack_enables_mock_then_seeds(run_suite):
    """The BIZ-305 bug: on a clean install (mock disabled) seeding 422'd. Now mock is enabled first, then the seed lands."""
    fake = FakeThemis({"mock": False, "laminus": True})
    result = run_suite(fake)
    result.assert_outcomes(passed=4)
    assert fake.plugins["mock"] is True
    assert "PUT /api/v1/plugins/laminus" not in fake.log                    # already enabled: left alone
    enable = fake.log.index("PUT /api/v1/plugins/mock")
    seed = fake.log.index("POST /api/v1/printers")
    assert enable < seed
    assert [p["printer_type"] for p in fake.printers] == ["mock"]


def test_slicing_absent_runs_slicing_free_paths(run_suite):
    fake = FakeThemis({"mock": False})                                      # laminus not installed
    result = run_suite(fake)
    result.assert_outcomes(passed=2, skipped=1, errors=1)          # a setup failure reports as an error
    result.stdout.fnmatch_lines([
        "*test_needs_slicing SKIPPED (capability 'slicing'*",
        "*ERROR at setup of test_must_slice*",
        "capability 'slicing'*plugin 'laminus', which is not installed",
        "SKIPPED [[]1[]] *capability 'slicing'*plugin 'laminus', which is not installed",
    ])


def test_selection_decides_what_is_enabled_and_seeded(run_suite):
    """Selecting only core cases enables nothing and seeds nothing."""
    fake = FakeThemis({"mock": False, "laminus": False})
    result = run_suite(fake, "-k", "core_only")
    result.assert_outcomes(passed=1)
    assert not any(line.startswith("PUT /api/v1/plugins") for line in fake.log)
    assert fake.printers == []


def test_plugin_that_cannot_be_enabled_fails_cases_by_name_and_skips_seed(run_suite):
    fake = FakeThemis({"mock": False, "laminus": True}, refuse={"mock"})
    result = run_suite(fake, "-k", "core_only or needs_printers")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*ERROR at setup of test_needs_printers*",
                                 "capability 'printers'*plugin 'mock', which could not be enabled: HTTP 422*"])
    assert "POST /api/v1/printers" not in fake.log


def test_undeclared_capability_fails_that_case(run_suite, pytester):
    (pytester.path / "e2e" / "test_cases.py").write_text(
        "import pytest\n\n@pytest.mark.integration\n@pytest.mark.requires('teleport')\ndef test_x():\n    pass\n")
    result = run_suite(FakeThemis({"mock": True}))
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*undeclared capability 'teleport'*"])
