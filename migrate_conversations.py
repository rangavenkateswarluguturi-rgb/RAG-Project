import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import mysql.connector

from auth_database import (
    AuthDatabaseUnavailable,
    MySQLConfigError,
    connect_mysql,
    initialize_mysql_schema,
)
from migrate_auth import sqlite_database_path


class ConversationMigrationError(RuntimeError):
    pass


def _read_only_connection(database_path):
    uri = database_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _to_utc_datetime(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise ConversationMigrationError(
            "A SQLite conversation contains an invalid timestamp."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _read_sqlite_history(database_path):
    connection = _read_only_connection(database_path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not {"sessions", "messages"}.issubset(tables):
            raise ConversationMigrationError(
                "The SQLite database is missing its existing chat tables."
            )
        session_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(sessions)")
        }
        message_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(messages)")
        }
        if not {"id", "title", "created_at", "owner_user_id"}.issubset(
            session_columns
        ) or not {"id", "session_id", "role", "content", "created_at"}.issubset(
            message_columns
        ):
            raise ConversationMigrationError(
                "The SQLite chat tables have an unsupported schema."
            )
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise ConversationMigrationError(
                "The SQLite database contains foreign-key violations; resolve them before migration."
            )

        session_rows = connection.execute(
            "SELECT id, title, created_at, owner_user_id FROM sessions"
        ).fetchall()
        conversations = []
        conversation_ids = set()
        owner_ids = set()
        for row in session_rows:
            if not row["owner_user_id"]:
                raise ConversationMigrationError(
                    "A SQLite conversation has no owner; migration stopped without assigning it to an account."
                )
            try:
                conversation_id = str(uuid.UUID(row["id"]))
                owner_id = str(uuid.UUID(row["owner_user_id"]))
            except (TypeError, ValueError, AttributeError) as exc:
                raise ConversationMigrationError(
                    "A SQLite conversation has an invalid ID or owner ID."
                ) from exc
            if conversation_id != row["id"] or owner_id != row["owner_user_id"]:
                raise ConversationMigrationError(
                    "SQLite conversation IDs and owner IDs must use canonical UUID format."
                )
            title = row["title"]
            if not isinstance(title, str) or not title or len(title) > 255:
                raise ConversationMigrationError(
                    "A SQLite conversation has an invalid title."
                )
            conversations.append({
                "id": conversation_id,
                "app_user_id": owner_id,
                "title": title,
                "created_at": _to_utc_datetime(row["created_at"]),
                "updated_at": _to_utc_datetime(row["created_at"]),
            })
            conversation_ids.add(conversation_id)
            owner_ids.add(owner_id)

        source_column = "sources" if "sources" in message_columns else None
        selected = "id, session_id, role, content, created_at"
        if source_column:
            selected += ", sources"
        message_rows = connection.execute(
            f"SELECT {selected} FROM messages ORDER BY id"
        ).fetchall()
        messages = []
        for row in message_rows:
            if row["session_id"] not in conversation_ids:
                raise ConversationMigrationError(
                    "A SQLite message does not belong to a migratable conversation."
                )
            if row["role"] not in {"user", "assistant"}:
                raise ConversationMigrationError(
                    "A SQLite message has an unsupported role."
                )
            if not isinstance(row["content"], str):
                raise ConversationMigrationError(
                    "A SQLite message has invalid content."
                )
            try:
                sources = json.loads(row["sources"]) if source_column else []
            except (TypeError, ValueError) as exc:
                raise ConversationMigrationError(
                    "A SQLite message contains invalid citation data."
                ) from exc
            if not isinstance(sources, list):
                raise ConversationMigrationError(
                    "A SQLite message contains invalid citation data."
                )
            message_id = int(row["id"])
            if message_id < 1:
                raise ConversationMigrationError(
                    "A SQLite message has an invalid ID."
                )
            messages.append({
                "id": message_id,
                "conversation_id": row["session_id"],
                "role": row["role"],
                "content": row["content"],
                "sources": sources,
                "created_at": _to_utc_datetime(row["created_at"]),
            })
        return conversations, messages, owner_ids
    except sqlite3.Error as exc:
        raise ConversationMigrationError(
            "Could not read the SQLite chat history."
        ) from exc
    finally:
        connection.close()


def _backup_sqlite_database(database_path):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = database_path.with_name(
        f"{database_path.name}.pre-mysql-conversations-{stamp}.bak"
    )
    backup_path = base
    suffix = 1
    while backup_path.exists():
        backup_path = base.with_name(f"{base.stem}-{suffix}{base.suffix}")
        suffix += 1

    source = _read_only_connection(database_path)
    destination = sqlite3.connect(str(backup_path))
    try:
        source.backup(destination)
    except sqlite3.Error as exc:
        destination.close()
        destination = None
        backup_path.unlink(missing_ok=True)
        raise ConversationMigrationError(
            "Could not create the SQLite chat-history backup."
        ) from exc
    finally:
        if destination is not None:
            destination.close()
        source.close()
    return backup_path


def _json_value(value):
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    return json.loads(value) if isinstance(value, str) else value


def _verify_existing_conversation(existing, conversation):
    if (
        existing[0] != conversation["app_user_id"]
        or existing[1] != conversation["title"]
        or existing[2] != conversation["created_at"]
        or existing[3] != conversation["updated_at"]
    ):
        raise ConversationMigrationError(
            "A MySQL conversation ID already exists with different content."
        )


def _verify_existing_message(existing, message):
    if (
        existing[0] != message["conversation_id"]
        or existing[1] != message["role"]
        or existing[2] != message["content"]
        or _json_value(existing[3]) != message["sources"]
        or existing[4] != message["created_at"]
    ):
        raise ConversationMigrationError(
            "A MySQL message ID already exists with different content."
        )


def _copy_and_verify(conversations, messages):
    connection = connect_mysql()
    cursor = None
    try:
        cursor = connection.cursor()
        connection.start_transaction()
        for conversation in conversations:
            cursor.execute(
                "SELECT app_user_id, title, created_at, updated_at "
                "FROM conversations WHERE id = %s",
                (conversation["id"],),
            )
            existing = cursor.fetchone()
            if existing:
                _verify_existing_conversation(existing, conversation)
                continue
            cursor.execute(
                "INSERT INTO conversations "
                "(id, app_user_id, title, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    conversation["id"],
                    conversation["app_user_id"],
                    conversation["title"],
                    conversation["created_at"],
                    conversation["updated_at"],
                ),
            )

        for message in messages:
            cursor.execute(
                "SELECT conversation_id, role, content, sources, created_at "
                "FROM messages WHERE id = %s",
                (message["id"],),
            )
            existing = cursor.fetchone()
            if existing:
                _verify_existing_message(existing, message)
                continue
            cursor.execute(
                "INSERT INTO messages "
                "(id, conversation_id, role, content, sources, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (
                    message["id"],
                    message["conversation_id"],
                    message["role"],
                    message["content"],
                    json.dumps(message["sources"], ensure_ascii=False),
                    message["created_at"],
                ),
            )

        for conversation in conversations:
            cursor.execute(
                "SELECT app_user_id, title, created_at, updated_at "
                "FROM conversations WHERE id = %s",
                (conversation["id"],),
            )
            existing = cursor.fetchone()
            if not existing:
                raise ConversationMigrationError(
                    "MySQL conversation verification failed."
                )
            _verify_existing_conversation(existing, conversation)
        for message in messages:
            cursor.execute(
                "SELECT conversation_id, role, content, sources, created_at "
                "FROM messages WHERE id = %s",
                (message["id"],),
            )
            existing = cursor.fetchone()
            if not existing:
                raise ConversationMigrationError(
                    "MySQL message verification failed."
                )
            _verify_existing_message(existing, message)
        connection.commit()
    except ConversationMigrationError:
        connection.rollback()
        raise
    except mysql.connector.Error as exc:
        connection.rollback()
        raise ConversationMigrationError(
            "MySQL conversation migration failed; the SQLite history was not changed."
        ) from exc
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def migrate_conversations():
    database_path = sqlite_database_path()
    if not database_path.is_file():
        raise ConversationMigrationError("The SQLite research database was not found.")
    conversations, messages, owner_ids = _read_sqlite_history(database_path)

    connection = connect_mysql()
    cursor = None
    try:
        cursor = connection.cursor()
        for owner_id in owner_ids:
            cursor.execute(
                "SELECT app_user_id FROM users WHERE app_user_id = %s",
                (owner_id,),
            )
            if not cursor.fetchone():
                raise ConversationMigrationError(
                    "A SQLite conversation owner has no matching MySQL account."
                )
    except mysql.connector.Error as exc:
        raise ConversationMigrationError(
            "Could not verify SQLite conversation owners in MySQL."
        ) from exc
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()

    backup_path = _backup_sqlite_database(database_path)
    initialize_mysql_schema()
    _copy_and_verify(conversations, messages)
    return backup_path, len(conversations), len(messages)


if __name__ == "__main__":
    try:
        backup_path, conversation_count, message_count = migrate_conversations()
    except (
        AuthDatabaseUnavailable,
        ConversationMigrationError,
        MySQLConfigError,
        mysql.connector.Error,
        sqlite3.Error,
    ) as exc:
        print(f"Conversation migration failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(f"SQLite backup created: {backup_path}")
    print(
        f"Verified {conversation_count} conversation(s) and "
        f"{message_count} message(s); SQLite source records were preserved."
    )
