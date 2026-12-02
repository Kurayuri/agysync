"""Import local Antigravity CLI conversations into the Antigravity 2.37 App."""

import argparse
import json
import ntpath
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5


CLI_STORE = "antigravity-cli"
APP_STORE = "antigravity"
CLI_MARKER = "CORTEX_TRAJECTORY_SOURCE_CLI"
SUMMARY = "conversation_summaries"
SEARCH = "conversations_fts"


@dataclass
class Conversation:
    cli_id: str
    app_id: str
    cli_trajectory: str
    app_trajectory: str
    cli_project: str
    summary: dict
    copy_database: bool


def varint_bytes(value):
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def read_varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("Invalid Protobuf varint")


def fields(data):
    offset = 0
    while offset < len(data):
        start = offset
        tag, offset = read_varint(data, offset)
        number, wire = divmod(tag, 8)
        if number == 0:
            raise ValueError("Invalid Protobuf field number")
        if wire == 0:
            value, offset = read_varint(data, offset)
        elif wire == 2:
            size, offset = read_varint(data, offset)
            value = data[offset : offset + size]
            offset += size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value = data[offset : offset + size]
            offset += size
        else:
            raise ValueError(f"Unsupported Protobuf wire type {wire}")
        if offset > len(data):
            raise ValueError("Truncated Protobuf field")
        yield number, wire, value, data[start:offset]


def bytes_field(number, value):
    return varint_bytes(number * 8 + 2) + varint_bytes(len(value)) + value


def set_message_field(data, field, transform):
    parts = []
    previous = b""
    for number, wire, value, raw in fields(data):
        if (number, wire) == (field, 2):
            previous = value
        else:
            parts.append(raw)
    parts.append(bytes_field(field, transform(previous)))
    return b"".join(parts)


def app_id(kind, original):
    return str(uuid5(NAMESPACE_URL, f"agysync-cli-to-app/{kind}/{original}"))


def rewrite_references(data, paths, ids, prefix=(), hide_cli_marker=False):
    parts = []
    for number, wire, value, raw in fields(data):
        if hide_cli_marker and (number, wire, value) == (20, 0, 17):
            continue
        path = (*prefix, number)
        if wire == 2:
            if path in paths and value in ids:
                raw = bytes_field(number, ids[value])
            elif any(p[:len(path)] == path and len(p) > len(path) for p in paths):
                raw = bytes_field(number, rewrite_references(value, paths, ids, path))
        parts.append(raw)
    return b"".join(parts)


def summary_entry(conversation_id, summary):
    return bytes_field(1, bytes_field(1, conversation_id.encode()) + bytes_field(2, summary))


def update_cache(original, replacements):
    """Replace only matching map entries and retain other wire fields verbatim."""
    pending = replacements.copy()
    parts = []
    seen = set()
    for number, wire, value, raw in fields(original):
        if (number, wire) == (1, 2):
            entry = {key: value for key, kind, value, _ in fields(value) if kind == 2}
            if 1 not in entry or 2 not in entry:
                raise ValueError("Invalid summary cache entry")
            conversation_id = entry[1].decode()
            if conversation_id in seen:
                raise ValueError(f"Duplicate conversation in summary cache: {conversation_id}")
            seen.add(conversation_id)
            if conversation_id in pending:
                raw = summary_entry(conversation_id, pending.pop(conversation_id))
        parts.append(raw)
    parts.extend(summary_entry(id, summary) for id, summary in pending.items())
    return b"".join(parts), seen


def database(path, write=False):
    if write:
        options = "mode=rw"
    else:
        # Immutable SQLite reads never create WAL or SHM files.
        wal = path.with_name(path.name + "-wal")
        if wal.exists() and wal.stat().st_size > 32:
            raise ValueError(f"Uncheckpointed WAL for {path}. Fully quit Antigravity and agy.")
        options = "mode=ro&immutable=1"
    connection = sqlite3.connect(f"{path.as_uri()}?{options}", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def require_closed_apps():
    if os.name != "nt":
        raise ValueError("This importer supports Windows.")
    result = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-Process -Name Antigravity,agy -ErrorAction SilentlyContinue "
            "| Select-Object -ExpandProperty ProcessName -Unique",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.stdout.strip():
        raise ValueError("Fully quit Antigravity and agy before applying (including the App tray icon).")
    if result.returncode not in (0, 1) or result.stderr.strip():
        raise ValueError("Could not check whether Antigravity and agy have exited.")


def check_schema(source, target):
    for connection in (source, target):
        version = connection.execute("SELECT version FROM search_schema_version").fetchall()
        if [row[0] for row in version] != [3]:
            raise ValueError("Expected Antigravity search schema version 3.")
    for table, required in (
        (SUMMARY, {
            "conversation_id", "title", "preview", "source", "raw_summary", "project_id", "app_data_dir",
            "parent_conversation_id", "group_id", "battle_id",
        }),
        (SEARCH, {"conversation_id", "chunk_index", "chunk_first_step", "user_body", "agent_body"}),
    ):
        source_cols = [row[1] for row in source.execute(f"PRAGMA table_info({table})")]
        target_cols = [row[1] for row in target.execute(f"PRAGMA table_info({table})")]
        if source_cols != target_cols or not required.issubset(source_cols):
            raise ValueError(f"Unsupported or mismatched {table} schema.")


def find_summary(connection, conversation_id):
    return connection.execute(
        f"SELECT * FROM {SUMMARY} WHERE conversation_id = ?", (conversation_id,)
    ).fetchone()


def trajectory(path):
    with closing(database(path)) as connection:
        rows = connection.execute("SELECT trajectory_id, cascade_id, source FROM trajectory_meta").fetchall()
    if len(rows) != 1:
        raise ValueError(f"Expected one trajectory in {path.name}.")
    return tuple(rows[0])


def project_signature(config):
    name = config.get("name")
    resources = (config.get("projectResources") or {}).get("resources") or []
    if not isinstance(name, str) or not name or not resources:
        return None
    paths = set()
    for resource in resources:
        uri = resource.get("folderUri") or (resource.get("gitFolder") or {}).get("folderUri")
        if not isinstance(uri, str):
            return None
        parsed = urlsplit(uri)
        if parsed.scheme != "file" or parsed.query or parsed.fragment:
            return None
        path = unquote(parsed.path)
        host = unquote(parsed.netloc)
        if len(host) == 2 and host[0].isascii() and host[0].isalpha() and host[1] == ":":
            path = host + path
        elif host and host.lower() != "localhost":
            path = "//" + host + path
        elif len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        drive, tail = ntpath.splitdrive(path)
        if not drive or not tail.startswith(("/", "\\")):
            return None
        paths.add(ntpath.normcase(ntpath.normpath(path)))
    return name, frozenset(paths)


def load_projects(root, target):
    projects = {}
    for path in sorted((root / "config" / "projects").glob("*.json")):
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            if config.get("id") == path.stem:
                projects[path.stem] = project_signature(config)
        except (ValueError, AttributeError):
            continue

    desktop_ids = {row[0] for row in target.execute(
        f"SELECT DISTINCT project_id FROM {SUMMARY} WHERE app_data_dir=? AND source!=?",
        (APP_STORE, CLI_MARKER),
    )}
    # Both clients share config/projects. Desktop state also identifies App
    # projects that have not produced a conversation summary yet.
    appdata = os.environ.get("APPDATA")
    if appdata and root == (Path.home() / ".gemini").resolve():
        storage = Path(appdata) / "Antigravity" / "app_storage.json"
        if storage.is_file():
            try:
                preferences = json.loads(storage.read_text(encoding="utf-8-sig"))
                ordered = preferences.get("projectsOrder", [])
                if isinstance(ordered, str):
                    ordered = json.loads(ordered)
                if isinstance(ordered, list):
                    desktop_ids.update(id for id in ordered if isinstance(id, str))
                for key in ("lastCreatedProjectId", "new-convo-last-selected-project"):
                    if isinstance(preferences.get(key), str):
                        desktop_ids.add(preferences[key])
            except (ValueError, AttributeError):
                pass
    return projects, desktop_ids


def resolve_project(project, projects, desktop_ids):
    if project in ("", "outside-of-project"):
        return project
    if project not in projects:
        raise ValueError(f"The project definition for {project!r} is missing.")
    signature = projects[project]
    if signature is None:
        return project
    matches = sorted(id for id in desktop_ids if projects.get(id) == signature)
    if len(matches) > 1:
        raise ValueError(f"Multiple App projects named {signature[0]!r} share that path: {', '.join(matches)}.")
    return matches[0] if matches else project


def plan(root, source, target, cached):
    candidates = []
    conflicts = 0
    projects, desktop_ids = load_projects(root, target)
    for path in sorted((root / CLI_STORE / "conversations").glob("*.db")):
        conversation_id = path.stem
        try:
            valid_id = str(UUID(conversation_id)) == conversation_id
        except ValueError:
            valid_id = False
        if not valid_id:
            print(f"Skipped {path.name!r}. Expected a conversation UUID.")
            conflicts += 1
            continue

        try:
            cli = find_summary(source, conversation_id)
            if not cli or cli["app_data_dir"] != CLI_STORE or not cli["raw_summary"]:
                raise ValueError("There is no native CLI summary.")
            old_trajectory, cascade, origin = trajectory(path)
            if cascade != conversation_id or origin != 17 or str(UUID(old_trajectory)) != old_trajectory:
                raise ValueError("The database does not have a supported CLI trajectory.")

            if cli["parent_conversation_id"] or cli["group_id"] or cli["battle_id"]:
                raise ValueError("Nested, grouped, or battle-mode conversations are not supported.")

            new_id = app_id("conversation", conversation_id)
            new_trajectory = app_id("trajectory", old_trajectory)
            destination = root / APP_STORE / "conversations" / f"{new_id}.db"
            exists = destination.is_file()
            app = find_summary(target, new_id)
            if exists and trajectory(destination) != (new_trajectory, new_id, 1):
                raise ValueError(f"A different App conversation already occupies {new_id}.")
            if app and (not exists or app["app_data_dir"] != APP_STORE or app["source"] == CLI_MARKER):
                raise ValueError(f"Conflicting App summary for {new_id}.")
            if app and new_id in cached:
                print(f"Already in App  {new_id}  {app['title']!r}")
                continue

            if app:
                # Rebuild a missing cache entry with the App's current summary.
                summary = dict(app)
            else:
                project = resolve_project(cli["project_id"], projects, desktop_ids)
                summary = dict(cli)
                summary["conversation_id"] = new_id
                summary["source"] = ""
                summary["app_data_dir"] = APP_STORE
                summary["project_id"] = project
                summary["raw_summary"] = rewrite_references(
                    cli["raw_summary"], {(4,), (17, 6)},
                    {old_trajectory.encode(): new_trajectory.encode(), conversation_id.encode(): new_id.encode()},
                    hide_cli_marker=True,
                )
                if project != cli["project_id"]:
                    summary["raw_summary"] = set_message_field(
                        summary["raw_summary"], 17,
                        lambda metadata: set_message_field(metadata, 18, lambda _: project.encode()),
                    )
                    if exists:
                        with closing(database(destination)) as imported:
                            metadata = imported.execute(
                                "SELECT data FROM trajectory_metadata_blob WHERE id='main'"
                            ).fetchone()
                        if not metadata or not any(
                            (number, wire, value) == (18, 2, project.encode())
                            for number, wire, value, _ in fields(metadata[0])
                        ):
                            raise ValueError(f"Existing App database {new_id} belongs to a different project.")
                    print(f"Matched App project {projects[project][0]!r}: {cli['project_id']} -> {project}")
            if not summary["raw_summary"]:
                raise ValueError("The conversation summary lacks a Protobuf payload.")
            candidates.append(Conversation(
                conversation_id, new_id, old_trajectory, new_trajectory, cli["project_id"], summary, not exists,
            ))
            print(f"Ready to import {conversation_id} -> {new_id}  {cli['title']!r}")
        except (ValueError, sqlite3.Error) as error:
            print(f"Skipped {conversation_id}. {error}")
            conflicts += 1
    return candidates, conflicts


def write_summary(connection, summary):
    columns = ", ".join('"' + name.replace('"', '""') + '"' for name in summary)
    values = ", ".join("?" for _ in summary)
    connection.execute(
        f"INSERT INTO {SUMMARY} ({columns}) VALUES ({values})",
        tuple(summary.values()),
    )


def prepare_database(source_path, staged_path, item):
    with closing(database(source_path)) as source:
        if source.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError(f"Invalid CLI conversation database: {source_path.name}")
    shutil.copyfile(source_path, staged_path)
    ids = {
        item.cli_id.encode(): item.app_id.encode(),
        item.cli_trajectory.encode(): item.app_trajectory.encode(),
    }
    with closing(sqlite3.connect(staged_path)) as staged, staged:
        if staged.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise ValueError("Could not prepare the conversation without a WAL.")
        modified = staged.execute(
            "UPDATE trajectory_meta SET trajectory_id=?, cascade_id=?, source=1 "
            "WHERE trajectory_id=? AND cascade_id=? AND source=17",
            (item.app_trajectory, item.app_id, item.cli_trajectory, item.cli_id),
        ).rowcount
        if modified != 1:
            raise ValueError("The CLI trajectory changed during import.")
        # Rewrite identity fields in the persisted Protobuf messages without
        # replacing arbitrary matching text in prompts, replies, or artifacts.
        for table, column, paths in (
            ("trajectory_metadata_blob", "data", {(6,)}),
            ("steps", "metadata", {(20, 1), (20, 4)}),
            ("steps", "step_payload", {(5, 20, 1), (5, 20, 4)}),
            ("gen_metadata", "data", {(1, 20, 2)}),
        ):
            rows = staged.execute(f"SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
            for rowid, blob in rows:
                if not any(key in blob for key in ids):
                    continue
                rewritten = rewrite_references(blob, paths, ids)
                if rewritten != blob:
                    staged.execute(f"UPDATE {table} SET {column}=? WHERE rowid=?", (rewritten, rowid))
        project = item.summary["project_id"]
        if project != item.cli_project:
            metadata = staged.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main'").fetchone()
            if not metadata or not isinstance(metadata[0], bytes):
                raise ValueError("The CLI conversation has no main trajectory metadata.")
            rewritten = set_message_field(metadata[0], 18, lambda _: project.encode())
            staged.execute("UPDATE trajectory_metadata_blob SET data=? WHERE id='main'", (rewritten,))
        if staged.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError(f"Invalid App conversation database: {item.app_id}.")


def apply(root, source, target, items, cache, original):
    cli_root, app_root = root / CLI_STORE, root / APP_STORE
    replacements = {item.app_id: item.summary["raw_summary"] for item in items}
    if original is None:
        # A newly initialized App may have a SQLite index before its first cache write.
        existing = target.execute(f"SELECT conversation_id, raw_summary FROM {SUMMARY} WHERE raw_summary IS NOT NULL")
        original_for_update = b"".join(summary_entry(id, raw) for id, raw in existing if raw)
    else:
        original_for_update = original
    updated, _ = update_cache(original_for_update, replacements)

    with TemporaryDirectory(dir=app_root, prefix=".cli-import-") as directory:
        stage = Path(directory)
        prepared = []
        for item in items:
            if item.copy_database:
                staged = stage / f"{item.app_id}.db"
                prepare_database(cli_root / "conversations" / f"{item.cli_id}.db", staged, item)
                prepared.append((staged, app_root / "conversations" / staged.name))
            annotation = cli_root / "annotations" / f"{item.cli_id}.pbtxt"
            destination = app_root / "annotations" / f"{item.app_id}.pbtxt"
            if annotation.is_file() and not destination.exists():
                staged = stage / destination.name
                shutil.copyfile(annotation, staged)
                prepared.append((staged, destination))

        staged_cache = stage / "summary.pb"
        staged_cache.write_bytes(updated)
        installed = []
        cache_installed = False
        try:
            for item in items:
                if find_summary(target, item.app_id):
                    continue
                write_summary(target, item.summary)
                rows = source.execute(
                    f"SELECT * FROM {SEARCH} WHERE conversation_id = ? ORDER BY chunk_index", (item.cli_id,)
                ).fetchall()
                if rows:
                    target.execute(f"DELETE FROM {SEARCH} WHERE conversation_id = ?", (item.app_id,))
                    placeholders = ", ".join("?" for _ in rows[0])
                    # FTS column order is the same in the two v3 schemas.
                    search_rows = (
                        [item.app_id if column == "conversation_id" else row[column] for column in row.keys()]
                        for row in rows
                    )
                    target.executemany(f"INSERT INTO {SEARCH} VALUES ({placeholders})", search_rows)

            for staged, destination in prepared:
                destination.parent.mkdir(exist_ok=True)
                # An atomic publication on the same volume that fails if the name exists.
                os.link(staged, destination)
                installed.append(destination)
            if (cache.read_bytes() if cache.exists() else None) != original:
                raise ValueError("The App summary cache changed during import.")
            staged_cache.replace(cache)
            cache_installed = True
            target.commit()
        except BaseException:
            target.rollback()
            if cache_installed:
                if original is None:
                    cache.unlink()
                else:
                    staged_cache.write_bytes(original)
                    staged_cache.replace(cache)
            for path in reversed(installed):
                path.unlink()
            raise


def run(root, perform_import):
    cli, app = root / CLI_STORE, root / APP_STORE
    if not (cli / "conversations").is_dir() or not (app / "conversations").is_dir():
        raise ValueError(f"Expected initialized App and CLI stores in {root}.")
    cache = app / "agyhub_summaries_proto.pb"
    with closing(database(cli / "conversation_summaries.db")) as source, closing(
        database(app / "conversation_summaries.db", write=perform_import)
    ) as target:
        if perform_import:
            target.execute("BEGIN IMMEDIATE")
        check_schema(source, target)
        original = cache.read_bytes() if cache.exists() else None
        _, cached = update_cache(original or b"", {})
        candidates, conflicts = plan(root, source, target, cached)
        if perform_import and candidates:
            apply(root, source, target, candidates, cache, original)
            print(f"Imported {len(candidates)} conversation(s). Reopen Antigravity to view them.")
        else:
            print(f"{len(candidates)} conversation(s) to import.")
        if conflicts:
            print(f"{conflicts} conversation(s) skipped. See the reasons above.")
        return int(bool(conflicts))


def main():
    parser = argparse.ArgumentParser(
        description="Import local CLI conversations into the Antigravity 2.37 Windows App.",
        epilog="The default is a read-only preview. Close both apps fully before using --apply.",
    )
    parser.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini", help="Gemini data directory")
    parser.add_argument("--apply", action="store_true", help="Apply the local import with no backup")
    args = parser.parse_args()
    try:
        if args.apply:
            require_closed_apps()
        return run(args.gemini_dir.expanduser().resolve(), args.apply)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Import stopped. {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
