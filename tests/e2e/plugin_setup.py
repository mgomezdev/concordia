"""Which Themis plugins an e2e case needs, and enabling them before seeding (BIZ-305).

No plugin can be assumed present or enabled on the target Themis: `mock` ships disabled, and slicing (`laminus`) is optional
because some installs only handle G-code. So a case declares the capabilities its path needs with
``@pytest.mark.requires("printers", "slicing")``; a case that declares nothing needs only Themis core and runs on any stack.

Before the first test runs, the plugins behind every capability the *selected* cases declare are resolved against
``GET /api/v1/plugins``: an installed-but-disabled one is enabled (``PUT /api/v1/plugins/{id}`` ``{"enabled": true}``), an
enabled one is left alone. A case whose plugin is missing or cannot be enabled is skipped or failed (per capability, or per
case with ``on_missing=``) with a message naming the capability and the plugin.
"""
from __future__ import annotations

from dataclasses import dataclass

import requests


@dataclass(frozen=True)
class Capability:
    plugin: str          # the Themis plugin id that provides it
    what: str            # shown in skip/fail messages
    on_missing: str      # "skip" (optional on a real install) or "fail" (the suite can't do without it)


CAPABILITIES: dict[str, Capability] = {
    "printers": Capability("mock", "seeded `printer_type: mock` printers", "fail"),
    "slicing": Capability("laminus", "slicing and the slicer profile catalog", "skip"),
    "packing": Capability("laminus", "plate packing (project generate)", "skip"),
}

MARKER = "requires"
ON_MISSING = ("skip", "fail")


class UndeclaredCapability(ValueError):
    pass


def required(marker_args: tuple, marker_kwargs: dict) -> tuple[list[str], str | None]:
    """The capabilities a ``requires`` marker names (validated) and its ``on_missing`` override, if any."""
    unknown = [c for c in marker_args if c not in CAPABILITIES]
    if unknown:
        raise UndeclaredCapability(
            f"@pytest.mark.{MARKER} names undeclared capability {', '.join(map(repr, unknown))}; "
            f"declare it (and the Themis plugin that provides it) in tests/e2e/plugin_setup.py CAPABILITIES "
            f"(known: {', '.join(sorted(CAPABILITIES))})")
    on_missing = marker_kwargs.get("on_missing")
    if on_missing is not None and on_missing not in ON_MISSING:
        raise ValueError(f"@pytest.mark.{MARKER}(on_missing={on_missing!r}): expected one of {ON_MISSING}")
    return list(marker_args), on_missing


def setup_plugins(session: requests.Session, base_url: str, plugin_ids: set[str]) -> dict[str, str | None]:
    """Make each plugin in ``plugin_ids`` enabled on the Themis at ``base_url``.

    Returns plugin id -> None when it is usable, else the reason it is not. A Themis without the plugins API (404: it
    predates plugin gating) gates nothing, so every plugin counts as usable there.
    """
    if not plugin_ids:
        return {}
    resp = session.get(f"{base_url}/api/v1/plugins", timeout=10)
    if resp.status_code == 404:
        return {p: None for p in plugin_ids}
    resp.raise_for_status()
    listed = {p["id"]: p for p in resp.json()["plugins"]}
    out: dict[str, str | None] = {}
    for pid in sorted(plugin_ids):
        p = listed.get(pid)
        if p is None:
            out[pid] = "is not installed"
        elif not p.get("loaded", True):
            out[pid] = f"is installed but not loaded ({p.get('error') or 'no error reported'})"
        elif p.get("enabled"):
            out[pid] = None
        else:
            put = session.put(f"{base_url}/api/v1/plugins/{pid}", json={"enabled": True}, timeout=15)
            if not put.ok:
                out[pid] = f"could not be enabled: HTTP {put.status_code} {_detail(put)}"
            elif not put.json().get("enabled"):
                out[pid] = f"is still disabled after enabling ({put.json().get('error') or 'no error reported'})"
            else:
                out[pid] = None
    return out


def _detail(resp: requests.Response) -> str:
    try:
        return str(resp.json().get("detail", resp.text))
    except ValueError:
        return resp.text


def verdict(capabilities: list[str], on_missing: str | None, status: dict[str, str | None]) -> tuple[str, str] | None:
    """("skip" | "fail", message) when a case can't run because a capability's plugin is unusable, else None."""
    problems = []
    action = "skip"
    for cap in capabilities:
        c = CAPABILITIES[cap]
        reason = status.get(c.plugin, f"was not set up (capability {cap!r} was not collected)")
        if reason is None:
            continue
        problems.append(f"capability {cap!r} ({c.what}) needs Themis plugin {c.plugin!r}, which {reason}")
        if (on_missing or c.on_missing) == "fail":
            action = "fail"
    if not problems:
        return None
    return action, "; ".join(problems)
