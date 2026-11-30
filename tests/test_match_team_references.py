"""Match saves must not keep team ids that do not name an existing team.

Create and update currently copy team1_id and team2_id from the request into
the match row. These tests drive that path through the HTTP API. They fail
while a missing team id is committed, including when the team row disappears
after a lookup and before commit. They pass once those writes are rejected
and nothing is left behind.
"""

import importlib
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_db_file = tempfile.NamedTemporaryFile(prefix="match-team-fk-", suffix=".db", delete=False)
_db_file.close()
os.environ.setdefault("MODE", "test")
os.environ.setdefault("TEST_DB_URL", "sqlite:///" + _db_file.name)
os.environ.setdefault("DEV_USERNAME", "placeholder")
os.environ.setdefault("DEV_PASSWORD", "placeholder")
os.environ.setdefault("DEV_HOST", "localhost")
os.environ.setdefault("DEV_DB", "volleyball")
os.environ.setdefault("DEV_PORT", "5432")
os.environ.setdefault("DEV_DRIVER", "postgresql")


def _ensure_package(name, path):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    module.__path__ = [str(path)]
    module.__package__ = name
    init = Path(path) / "__init__.py"
    module.__file__ = str(init) if init.exists() else None
    if "." in name:
        parent_name, _, child = name.rpartition(".")
        setattr(sys.modules[parent_name], child, module)
    return module


def _load_source(fullname, file_path):
    spec = importlib.util.spec_from_file_location(fullname, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[fullname] = module
    parent_name, _, child = fullname.rpartition(".")
    setattr(sys.modules[parent_name], child, module)
    spec.loader.exec_module(module)
    return module


def _load_application():
    """Import this commit's modules.

    Endpoint modules use parent-package imports, while app.py imports api and
    db as top-level packages. db/__init__.py also imports get_db_session, which
    engine.py does not define. Loading under volleyball_backend, skipping that
    broken re-export, and aliasing the same module objects lets the real app
    and route functions execute without changing them.
    """
    _ensure_package("volleyball_backend", _REPO_ROOT)
    _ensure_package("volleyball_backend.db", _REPO_ROOT / "db")
    importlib.import_module("volleyball_backend.core")
    engine_mod = _load_source(
        "volleyball_backend.db.engine", _REPO_ROOT / "db" / "engine.py"
    )
    sys.modules["db"] = sys.modules["volleyball_backend.db"]
    sys.modules["db.engine"] = engine_mod

    def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        if engine_mod.engine.dialect.name != "sqlite":
            return
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from sqlalchemy import event as _sa_event

    _sa_event.listen(engine_mod.engine, "connect", _enable_sqlite_foreign_keys)
    endpoint_names = [
        "cameras",
        "matches",
        "nations",
        "players",
        "rallies",
        "series",
        "teams",
        "videos",
    ]
    for name in endpoint_names:
        importlib.import_module(f"volleyball_backend.api.endpoints.{name}")
    api_pkg = importlib.import_module("volleyball_backend.api")
    endpoints_pkg = importlib.import_module("volleyball_backend.api.endpoints")
    sys.modules["api"] = api_pkg
    sys.modules["api.endpoints"] = endpoints_pkg
    for name in endpoint_names:
        module = sys.modules[f"volleyball_backend.api.endpoints.{name}"]
        sys.modules[f"api.endpoints.{name}"] = module
        setattr(endpoints_pkg, name, module)
    app_mod = _load_source("volleyball_backend.app", _REPO_ROOT / "app.py")
    sys.modules["app"] = app_mod
    models = importlib.import_module("volleyball_backend.models.models")
    return app_mod.app, engine_mod, models


from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

app, _engine_mod, _models = _load_application()
engine = _engine_mod.engine
Base = _engine_mod.Base
get_db = _engine_mod.get_db
Match = _models.Match
Team = _models.Team

_REJECTED = (400, 404, 409, 422)


class TestMatchTeamReferences(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        app.dependency_overrides[get_db] = get_db
        self.client = TestClient(app, raise_server_exceptions=False)
        self._flush_guards = []

    def tearDown(self):
        for guard in self._flush_guards:
            event.remove(Session, "before_flush", guard)
        self._flush_guards.clear()
        self.client.close()
        app.dependency_overrides.pop(get_db, None)
        Base.metadata.drop_all(bind=engine)

    def _parents(self):
        camera = self.client.post("/api/cameras/", json={"angle_name": "behind_1"})
        self.assertEqual(camera.status_code, 201, camera.text)
        start = datetime.now(timezone.utc) - timedelta(days=1)
        end = datetime.now(timezone.utc)
        series = self.client.post(
            "/api/series/",
            json={
                "host": "netherlands",
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
            },
        )
        self.assertEqual(series.status_code, 201, series.text)
        video = self.client.post(
            "/api/videos/",
            json={"camera_type_id": camera.json()["id"], "path": "match.mp4"},
        )
        self.assertEqual(video.status_code, 201, video.text)
        return series.json()["id"], video.json()["id"]

    def _team(self, name):
        response = self.client.post(
            "/api/teams/", json={"name": name, "is_national_team": True}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _body(self, series_id, video_id, team1_id, team2_id):
        return {
            "series_id": series_id,
            "video_id": video_id,
            "team1_id": team1_id,
            "team2_id": team2_id,
        }

    def _stored_matches(self):
        with Session(engine) as session:
            rows = session.query(Match).order_by(Match.id).all()
            return [
                {"id": row.id, "team1_id": row.team1_id, "team2_id": row.team2_id}
                for row in rows
            ]

    def _assert_rejected(self, response):
        self.assertIn(response.status_code, _REJECTED, response.text)

    def _drop_team_when_match_is_written(self, team_id):
        def before_flush(session, flush_context, instances):
            writes_match = False
            for obj in list(session.new) + list(session.dirty):
                if isinstance(obj, Match) and team_id in (obj.team1_id, obj.team2_id):
                    writes_match = True
                    break
            if not writes_match:
                return
            team = session.get(Team, team_id)
            if team is not None and team not in session.deleted:
                session.delete(team)

        event.listen(Session, "before_flush", before_flush)
        self._flush_guards.append(before_flush)

    def test_create_with_two_distinct_teams_is_stored(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        team2 = self._team("canada")
        created = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(
            self._stored_matches(),
            [
                {
                    "id": created.json()["id"],
                    "team1_id": team1["id"],
                    "team2_id": team2["id"],
                }
            ],
        )

        swapped = self.client.put(
            f"/api/matches/{created.json()['id']}",
            json=self._body(series_id, video_id, team2["id"], team1["id"]),
        )
        self.assertEqual(swapped.status_code, 202, swapped.text)
        self.assertEqual(
            self._stored_matches(),
            [
                {
                    "id": created.json()["id"],
                    "team1_id": team2["id"],
                    "team2_id": team1["id"],
                }
            ],
        )

    def test_create_rejects_missing_team1_and_stores_nothing(self):
        series_id, video_id = self._parents()
        team2 = self._team("canada")
        response = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team2["id"] + 1000, team2["id"]),
        )
        self._assert_rejected(response)
        self.assertEqual(self._stored_matches(), [])

    def test_create_rejects_missing_team2_and_stores_nothing(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        response = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team1["id"] + 1000),
        )
        self._assert_rejected(response)
        self.assertEqual(self._stored_matches(), [])

    def test_later_team_does_not_inherit_a_match_saved_with_its_future_id(self):
        series_id, video_id = self._parents()
        current = self._team("usa")
        future_team_id = current["id"] + 1
        saved = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, current["id"], future_team_id),
        )
        self._assert_rejected(saved)
        self.assertEqual(self._stored_matches(), [])

        later = self._team("canada")
        self.assertEqual(later["id"], future_team_id)
        for match in self._stored_matches():
            self.assertNotIn(later["id"], (match["team1_id"], match["team2_id"]))

    def test_create_rejects_when_referenced_team_is_removed_before_commit(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        team2 = self._team("canada")
        self._drop_team_when_match_is_written(team2["id"])
        response = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self._assert_rejected(response)
        self.assertEqual(self._stored_matches(), [])
        still_there = self.client.get(f"/api/teams/{team2['id']}")
        self.assertEqual(still_there.status_code, 200, still_there.text)
        self.assertEqual(still_there.json()["id"], team2["id"])

    def test_update_rejects_missing_team_and_keeps_the_original_row(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        team2 = self._team("canada")
        created = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self.assertEqual(created.status_code, 201, created.text)
        match_id = created.json()["id"]
        original = self._stored_matches()

        missing_team1 = self.client.put(
            f"/api/matches/{match_id}",
            json=self._body(series_id, video_id, team2["id"] + 1000, team2["id"]),
        )
        self._assert_rejected(missing_team1)
        self.assertEqual(self._stored_matches(), original)

        missing_team2 = self.client.put(
            f"/api/matches/{match_id}",
            json=self._body(series_id, video_id, team1["id"], team1["id"] + 1000),
        )
        self._assert_rejected(missing_team2)
        self.assertEqual(self._stored_matches(), original)

    def test_update_does_not_retarget_a_match_onto_a_team_created_later(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        team2 = self._team("canada")
        created = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self.assertEqual(created.status_code, 201, created.text)
        match_id = created.json()["id"]
        future_team_id = team2["id"] + 1
        retargeted = self.client.put(
            f"/api/matches/{match_id}",
            json=self._body(series_id, video_id, team1["id"], future_team_id),
        )
        self._assert_rejected(retargeted)
        self.assertEqual(
            self._stored_matches(),
            [{"id": match_id, "team1_id": team1["id"], "team2_id": team2["id"]}],
        )

        later = self._team("japan")
        self.assertEqual(later["id"], future_team_id)
        fetched = self.client.get(f"/api/matches/{match_id}")
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json()["team1_id"], team1["id"])
        self.assertEqual(fetched.json()["team2_id"], team2["id"])
        self.assertNotEqual(fetched.json()["team2_id"], later["id"])

    def test_update_rejects_when_referenced_team_is_removed_before_commit(self):
        series_id, video_id = self._parents()
        team1 = self._team("usa")
        team2 = self._team("canada")
        created = self.client.post(
            "/api/matches/",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self.assertEqual(created.status_code, 201, created.text)
        match_id = created.json()["id"]
        original = self._stored_matches()
        self._drop_team_when_match_is_written(team1["id"])
        response = self.client.put(
            f"/api/matches/{match_id}",
            json=self._body(series_id, video_id, team1["id"], team2["id"]),
        )
        self._assert_rejected(response)
        self.assertEqual(self._stored_matches(), original)
        still_there = self.client.get(f"/api/teams/{team1['id']}")
        self.assertEqual(still_there.status_code, 200, still_there.text)
        self.assertEqual(still_there.json()["name"], "usa")
