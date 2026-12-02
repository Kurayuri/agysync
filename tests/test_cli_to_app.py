import json
import os
import runpy
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4


IMPORTER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "agysync-cli-to-app.py"))
RUN = IMPORTER["run"]
FIELD = IMPORTER["bytes_field"]


def write_project(root, project_id, name, uri):
    path = root / "config" / "projects" / f"{project_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "id": project_id,
        "name": name,
        "projectResources": {"resources": [{"folderUri": uri}]},
    }), encoding="utf-8")


def make_store(root, store, conversation_id, project_id, summary):
    directory = root / store
    (directory / "conversations").mkdir(parents=True)
    with closing(sqlite3.connect(directory / "conversation_summaries.db")) as db, db:
        db.executescript("""
            CREATE TABLE search_schema_version(version INTEGER);
            INSERT INTO search_schema_version VALUES (3);
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT, source TEXT,
                raw_summary BLOB, project_id TEXT, app_data_dir TEXT,
                parent_conversation_id TEXT DEFAULT '', group_id TEXT DEFAULT '', battle_id TEXT DEFAULT ''
            );
            CREATE VIRTUAL TABLE conversations_fts USING fts5(
                conversation_id UNINDEXED, chunk_index UNINDEXED, chunk_first_step UNINDEXED,
                project, user_body, agent_body
            );
        """)
        db.execute(
            "INSERT INTO conversation_summaries (conversation_id,title,preview,source,raw_summary,project_id,app_data_dir) "
            "VALUES (?,?,?,?,?,?,?)",
            (conversation_id, "Test chat", "Original prompt", "", summary, project_id, store),
        )
        db.execute(
            "INSERT INTO conversations_fts (conversation_id,chunk_index,project,user_body) VALUES (?,?,?,?)",
            (conversation_id, -1, "Shared", "searchword"),
        )
    return directory


class ImportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cli_project, self.app_project, self.sid, self.tid = (str(uuid4()) for _ in range(4))
        write_project(self.root, self.cli_project, "Shared", "file:///c%3A/Work/Project%20Dir/")
        write_project(self.root, self.app_project, "Shared", "file:///C:/work/Project%20Dir")
        metadata = FIELD(6, self.sid.encode()) + FIELD(18, self.cli_project.encode())
        source_summary = FIELD(4, self.tid.encode()) + FIELD(17, metadata)
        self.cli = make_store(self.root, "antigravity-cli", self.sid, self.cli_project, source_summary)
        self.app = make_store(self.root, "antigravity", str(uuid4()), self.app_project, FIELD(1, b"App chat"))
        self.source = self.cli / "conversations" / f"{self.sid}.db"
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
                CREATE TABLE trajectory_meta(trajectory_id,cascade_id,source);
                CREATE TABLE trajectory_metadata_blob(id,data);
                CREATE TABLE steps(metadata,step_payload);
                CREATE TABLE gen_metadata(data);
            """)
            db.execute("INSERT INTO trajectory_meta VALUES (?,?,17)", (self.tid, self.sid))
            db.execute("INSERT INTO trajectory_metadata_blob VALUES ('main',?)", (metadata,))
            db.execute("INSERT INTO steps VALUES (?,?)", (b"", FIELD(6, b"Original prompt")))
        (self.cli / "annotations").mkdir()
        (self.cli / "annotations" / f"{self.sid}.pbtxt").write_text('title: "Test chat"', encoding="utf-8")
        app_id = IMPORTER["app_id"]
        self.did = app_id("conversation", self.sid)
        self.destination = self.app / "conversations" / f"{self.did}.db"

    def test_matching_project_persists_in_every_store(self):
        original = self.source.read_bytes()
        self.assertEqual(RUN(self.root, False), 0)
        self.assertFalse(self.destination.exists())
        self.assertEqual(RUN(self.root, True), 0)
        with closing(sqlite3.connect(self.app / "conversation_summaries.db")) as db:
            project, raw = db.execute(
                "SELECT project_id,raw_summary FROM conversation_summaries WHERE conversation_id=?", (self.did,)
            ).fetchone()
            self.assertEqual(project, self.app_project)
            self.assertIn(FIELD(18, self.app_project.encode()), raw)
            self.assertEqual(db.execute(
                "SELECT conversation_id FROM conversations_fts WHERE conversations_fts MATCH 'searchword' "
                "AND conversation_id=?", (self.did,)
            ).fetchone(), (self.did,))
        with closing(sqlite3.connect(self.destination)) as db:
            self.assertEqual(db.execute("SELECT cascade_id,source FROM trajectory_meta").fetchone(), (self.did, 1))
            self.assertIn(FIELD(18, self.app_project.encode()), db.execute(
                "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
            ).fetchone()[0])
            self.assertEqual(db.execute("SELECT step_payload FROM steps").fetchone(), (FIELD(6, b"Original prompt"),))
        self.assertIn(raw, (self.app / "agyhub_summaries_proto.pb").read_bytes())
        self.assertEqual(self.source.read_bytes(), original)
        self.assertFalse((self.root / "agysync_backups").exists())
        self.assertEqual(RUN(self.root, True), 0)
        self.assertEqual(list((self.app / "conversations").glob("*.db")), [self.destination])

    def test_failed_file_publication_rolls_back(self):
        link = os.link

        def fail_annotation(source, destination):
            if destination.suffix == ".pbtxt":
                raise OSError("simulated annotation failure")
            return link(source, destination)

        with patch.object(os, "link", fail_annotation), self.assertRaisesRegex(OSError, "simulated"):
            RUN(self.root, True)
        self.assertFalse(self.destination.exists())
        self.assertFalse((self.app / "agyhub_summaries_proto.pb").exists())
        with closing(sqlite3.connect(self.app / "conversation_summaries.db")) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM conversation_summaries WHERE conversation_id=?", (self.did,)
            ).fetchone())

    def test_project_resolution_requires_both_name_and_path(self):
        resolve = IMPORTER["resolve_project"]
        projects = {
            "cli": ("Shared", frozenset({"a"})),
            "same_name": ("Shared", frozenset({"b"})),
            "same_path": ("Different", frozenset({"a"})),
        }
        self.assertEqual(resolve("cli", projects, {"same_name", "same_path"}), "cli")
        projects.update({"app1": projects["cli"], "app2": projects["cli"]})
        with self.assertRaisesRegex(ValueError, "Multiple App projects"):
            resolve("cli", projects, {"app1", "app2"})


if __name__ == "__main__":
    unittest.main()
