"""``LAND_WAIT_FOR_GROUND=1``: ``land`` blocks until the autopilot reports touchdown.

Off by default (the benchmarked tool is unchanged); on, it is a disclosed
change for small onboard models that stop mid-descent. Telemetry is scripted,
so these run with no drone and no simulator.
"""

from __future__ import annotations

import types

import pytest

from droneserver.tools import action

land = action.land.__wrapped__


class _Action:
    def __init__(self):
        self.landings = 0

    async def land(self):
        self.landings += 1


class _Connector:
    def __init__(self):
        self.drone = types.SimpleNamespace(action=_Action())
        self.pending_destination = None
        self.landing_in_progress = False
        self.was_airborne = False
        self.last_movement = None
        self.session_launch = None


def _ctx(connector):
    return types.SimpleNamespace(request_context=types.SimpleNamespace(lifespan_context=connector))


def _script(monkeypatch, ground_topics, armed_states):
    """Feed land a sequence of (landed_state, in_air) and armed readings.

    The first armed reading is consumed by land's own "already parked?" check.
    The last item of each list repeats once the list runs out.
    """
    topics, armed = list(ground_topics), list(armed_states)

    async def read_ground_topics(_drone, _timeout):
        return topics.pop(0) if len(topics) > 1 else topics[0]

    async def read_ground_state(_drone):
        a = armed.pop(0) if len(armed) > 1 else armed[0]
        return a, True

    monkeypatch.setattr(action, "read_ground_topics", read_ground_topics)
    monkeypatch.setattr(action, "_read_ground_state", read_ground_state)


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    async def ok(_connector, timeout=30.0):
        return True

    monkeypatch.setattr(action, "ensure_connection", ok)
    monkeypatch.setattr(action, "_LAND_POLL_S", 0.0)
    monkeypatch.setattr(action, "_LAND_DISARM_GRACE_S", 0.05)


async def test_off_by_default_land_returns_at_once(monkeypatch):
    monkeypatch.delenv("LAND_WAIT_FOR_GROUND", raising=False)
    _script(monkeypatch, [("LANDING", True)], [True])
    result = await land(_ctx(_Connector()))
    assert result == {
        "status": "success",
        "message": "Landing initiated",
        "next_step": "Call monitor_flight() until mission_complete is true",
    }


async def test_waits_through_descent_then_reports_autopilot_disarm(monkeypatch):
    monkeypatch.setenv("LAND_WAIT_FOR_GROUND", "1")
    _script(
        monkeypatch,
        [("LANDING", True), ("LANDING", True), ("ON_GROUND", False)],
        [True, True, False],
    )
    connector = _Connector()
    result = await land(_ctx(connector))
    assert connector.drone.action.landings == 1
    assert result["status"] == "success"
    assert result["touched_down"] is True
    assert result["armed"] is False
    assert "No disarm_drone call is needed" in result["next_step"]
    assert "monitor_flight" not in str(result)


async def test_on_the_ground_but_still_armed_says_to_disarm(monkeypatch):
    monkeypatch.setenv("LAND_WAIT_FOR_GROUND", "1")
    _script(monkeypatch, [("ON_GROUND", False)], [True])
    result = await land(_ctx(_Connector()))
    assert result["touched_down"] is True
    assert result["armed"] is True
    assert "disarm_drone()" in result["next_step"]


async def test_unknown_state_is_never_reported_as_landed(monkeypatch):
    monkeypatch.setenv("LAND_WAIT_FOR_GROUND", "1")
    monkeypatch.setenv("LAND_WAIT_TIMEOUT_S", "0.05")
    _script(monkeypatch, [(None, None)], [True])
    result = await land(_ctx(_Connector()))
    assert result["status"] == "in_progress"
    assert result["touched_down"] is False
    assert "get_landed_state" in result["next_step"]


async def test_timeout_while_still_descending(monkeypatch):
    monkeypatch.setenv("LAND_WAIT_FOR_GROUND", "1")
    monkeypatch.setenv("LAND_WAIT_TIMEOUT_S", "0.05")
    _script(monkeypatch, [("LANDING", True)], [True])
    result = await land(_ctx(_Connector()))
    assert result["status"] == "in_progress"
    assert result["landed_state"] == "LANDING"
