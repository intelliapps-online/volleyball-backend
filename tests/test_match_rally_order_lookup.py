"""Spec for GET /api/matches/{match_id}/rallies/{rally_order}.

The handler must load the rally whose match id and order column equal the
path values, and return 404 when no such row exists. These tests fail while
the handler treats the order number as an index into the sorted rally list.

This commit's endpoint modules use parent-package relative imports, and
db/__init__.py imports get_db_session, which db/engine.py does not define.
The loader below only makes those imports resolve so the real app and the
real handler can serve the requests. It does not change the lookup.
"""

import importlib
import importlib.util
import os
import sys
import types
from pathlib import Path

os.environ["MODE"] = "test"
os.environ["TEST_DB_URL"] = "sqlite:////tmp/volleyball-rally-order-lookup.db"
os.environ["DEV_USERNAME"] = "placeholder"
os.environ["DEV_PASSWORD"] = "placeholder"
os.environ["DEV_HOST"] = "localhost"
os.environ["DEV_DB"] = "placeholder"
os.environ["DEV_PORT"] = "5432"
os.environ["DEV_DRIVER"] = "postgresql"

_ROOT = Path(__file__).resolve().parents[1]
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

_PKG = "volleyball_backend"


def _load_application():
    if "app" in sys.modules and hasattr(sys.modules["app"], "app"):
        return

    package = types.ModuleType(_PKG)
    package.__path__ = [str(_ROOT)]
    package.__package__ = _PKG
    sys.modules[_PKG] = package

    db_package = types.ModuleType(f"{_PKG}.db")
    db_package.__path__ = [str(_ROOT / "db")]
    db_package.__package__ = f"{_PKG}.db"
    sys.modules[f"{_PKG}.db"] = db_package

    engine_spec = importlib.util.spec_from_file_location(
        f"{_PKG}.db.engine", _ROOT / "db" / "engine.py"
    )
    engine_module = importlib.util.module_from_spec(engine_spec)
    engine_module.__package__ = f"{_PKG}.db"
    sys.modules[f"{_PKG}.db.engine"] = engine_module
    engine_spec.loader.exec_module(engine_module)
    if not hasattr(engine_module, "get_db_session"):
        def get_db_session():
            raise RuntimeError("db/engine.py does not define get_db_session")

        engine_module.get_db_session = get_db_session

    init_spec = importlib.util.spec_from_file_location(
        f"{_PKG}.db",
        _ROOT / "db" / "__init__.py",
        submodule_search_locations=[str(_ROOT / "db")],
    )
    init_spec.loader.exec_module(db_package)

    for endpoint in (
        "cameras",
        "matches",
        "nations",
        "players",
        "rallies",
        "series",
        "teams",
        "videos",
    ):
        importlib.import_module(f"{_PKG}.api.endpoints.{endpoint}")

    for name in ("api", "db", "models", "schemas", "crud", "core", "enums"):
        real_name = f"{_PKG}.{name}"
        if real_name not in sys.modules:
            importlib.import_module(real_name)
        sys.modules[name] = sys.modules[real_name]
        prefix = real_name + "."
        for loaded_name, loaded_module in list(sys.modules.items()):
            if loaded_name.startswith(prefix):
                sys.modules[name + loaded_name[len(real_name):]] = loaded_module

    app_spec = importlib.util.spec_from_file_location(f"{_PKG}.app", _ROOT / "app.py")
    app_module = importlib.util.module_from_spec(app_spec)
    app_module.__package__ = _PKG
    sys.modules[f"{_PKG}.app"] = app_module
    sys.modules["app"] = app_module
    app_spec.loader.exec_module(app_module)


_load_application()

from fastapi import status
from fastapi.testclient import TestClient

from app import app
from utility import VBTest


_TRACKED_FIELDS = (
    "id",
    "match_id",
    "order",
    "start_frame",
    "end_frame",
    "clip_path",
    "result",
    "team1_positions",
    "team2_positions",
    "ball_positions",
    "rally_states",
)


class TestMatchRallyOrderLookup(VBTest):
    def setUp(self):
        super().setUp()
        # Unhandled indexing errors must surface as a response, not an abort,
        # so a wrong status fails the assertion instead of skipping it.
        self.client = TestClient(app, raise_server_exceptions=False)

    def create_rally_row(self, match, order, start_frame, result):
        payload = {
            "match_id": match.id,
            "start_frame": start_frame,
            "end_frame": start_frame + 30,
            "order": order,
            "clip_path": f"/mnt/clips/order-{order}.mp4",
            "result": result,
            "team1_positions": {"marker": f"team1-order-{order}"},
            "team2_positions": {"marker": f"team2-order-{order}"},
            "ball_positions": {str(order): [[order, start_frame]]},
            "rally_states": f"state-order-{order}",
            "sets": {},
            "spikes": {},
            "blocks": {},
            "receives": {},
            "service": {},
        }
        response = self.client.post("/api/rallies/", json=payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.text)
        body = response.json()
        self.assertEqual(body["order"], order)
        self.assertEqual(body["result"], result)
        return body

    def request_order(self, match_id, order):
        return self.client.get(f"/api/matches/{match_id}/rallies/{order}")

    def assert_same_rally(self, response, created):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.text)
        body = response.json()
        for field in _TRACKED_FIELDS:
            self.assertEqual(body[field], created[field], field)
        return body

    def assert_order_missing(self, response):
        self.assertEqual(
            response.status_code, status.HTTP_404_NOT_FOUND, response.text
        )
        body = response.json()
        self.assertNotIn("result", body)
        self.assertNotIn("ball_positions", body)
        self.assertNotIn("team1_positions", body)
        self.assertNotIn("team2_positions", body)

    def test_rally_can_be_read_by_its_id(self):
        match = self.create_match()
        created = self.create_rally_row(
            match, order=1, start_frame=10, result={"score": "1-0"}
        )
        response = self.client.get(f"/api/rallies/{created['id']}")
        self.assert_same_rally(response, created)

    def test_order_one_returns_the_rally_with_order_one(self):
        match = self.create_match()
        # Insert the higher order first. Sorting, not insert order, decides
        # which row a list index would select.
        second = self.create_rally_row(
            match, order=2, start_frame=80, result={"score": "attacker-2"}
        )
        first = self.create_rally_row(
            match, order=1, start_frame=15, result={"score": "recorded-1"}
        )

        response = self.request_order(match.id, 1)
        body = self.assert_same_rally(response, first)
        self.assertNotEqual(body["id"], second["id"])
        self.assertNotEqual(body["result"], second["result"])
        self.assertNotEqual(body["ball_positions"], second["ball_positions"])

    def test_order_equal_to_the_rally_count_returns_that_rally(self):
        match = self.create_match()
        self.create_rally_row(
            match, order=1, start_frame=15, result={"score": "recorded-1"}
        )
        second = self.create_rally_row(
            match, order=2, start_frame=80, result={"score": "recorded-2"}
        )

        response = self.request_order(match.id, 2)
        self.assert_same_rally(response, second)

    def test_negative_order_does_not_return_the_last_rally(self):
        match = self.create_match()
        self.create_rally_row(
            match, order=1, start_frame=15, result={"score": "recorded-1"}
        )
        last = self.create_rally_row(
            match, order=2, start_frame=80, result={"score": "last-rally"}
        )

        response = self.request_order(match.id, -1)
        self.assert_order_missing(response)
        self.assertNotIn(str(last["id"]), response.text)
        self.assertNotIn("last-rally", response.text)

    def test_noncontiguous_orders_are_not_list_positions(self):
        match = self.create_match()
        low = self.create_rally_row(
            match, order=2, start_frame=20, result={"score": "order-2"}
        )
        high = self.create_rally_row(
            match, order=5, start_frame=90, result={"score": "order-5"}
        )

        self.assert_same_rally(self.request_order(match.id, 2), low)
        self.assert_same_rally(self.request_order(match.id, 5), high)
        # 1 is a valid index into a two-item list and is not a stored order.
        missing = self.request_order(match.id, 1)
        self.assert_order_missing(missing)
        self.assertNotIn("order-5", missing.text)
        self.assertNotIn("order-2", missing.text)
        # 0 is allowed by the rally schema and is the first list slot.
        self.assert_order_missing(self.request_order(match.id, 0))

    def test_stored_order_zero_is_that_row_not_the_first_slot(self):
        match = self.create_match()
        zero = self.create_rally_row(
            match, order=0, start_frame=5, result={"score": "order-0"}
        )
        later = self.create_rally_row(
            match, order=4, start_frame=40, result={"score": "order-4"}
        )

        self.assert_same_rally(self.request_order(match.id, 0), zero)
        self.assert_same_rally(self.request_order(match.id, 4), later)
        missing = self.request_order(match.id, 1)
        self.assert_order_missing(missing)
        self.assertNotIn("order-4", missing.text)

    def test_order_lookup_is_limited_to_the_requested_match(self):
        first_match = self.create_match()
        second_match = self.create_match()
        first_rally = self.create_rally_row(
            first_match, order=1, start_frame=11, result={"score": "match-a"}
        )
        second_rally = self.create_rally_row(
            second_match, order=2, start_frame=22, result={"score": "match-b"}
        )

        self.assert_same_rally(self.request_order(first_match.id, 1), first_rally)
        self.assert_same_rally(self.request_order(second_match.id, 2), second_rally)

        leaked = self.request_order(first_match.id, 2)
        self.assert_order_missing(leaked)
        self.assertNotIn("match-b", leaked.text)
        self.assertNotEqual(leaked.json().get("id"), second_rally["id"])
