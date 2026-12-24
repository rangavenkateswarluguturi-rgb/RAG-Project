import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from migrate_conversations import (
    ConversationMigrationError,
    _copy_and_verify,
    _read_sqlite_history,
    migrate_conversations,
)


OWNER_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"
CREATED_AT = "2026-01-02T03:04:05+00:00"


class ConversationMigrationTests(unittest.TestCase):
    def create_database(self, directory, owner_id=OWNER_ID):
        database_path = Path(directory) / "research.sqlite3"
        connection = sqlite3.connect(database_path)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(
            """
            CREATE TABLE users (id TEXT PRIMARY KEY);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                owner_user_id TEXT REFERENCES users(id)
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                sources TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            """
        )
        if owner_id:
            connection.execute("INSERT INTO users (id) VALUES (?)", (owner_id,))
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?)",
            (CONVERSATION_ID, "Python Learning", CREATED_AT, owner_id),
        )
        connection.execute(
            "INSERT INTO messages (session_id, role, content, sources, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                CONVERSATION_ID,
                "user",
                "How does Python work?",
                "[]",
                CREATED_AT,
            ),
        )
        connection.execute(
            "INSERT INTO messages (session_id, role, content, sources, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                CONVERSATION_ID,
                "assistant",
                "Grounded answer",
                json.dumps([{"citation": "S1", "text": "source excerpt"}]),
                CREATED_AT,
            ),
        )
        connection.commit()
        connection.close()
        return database_path

    def test_reads_owner_messages_citations_and_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = self.create_database(directory)

            conversations, messages, owners = _read_sqlite_history(database_path)

        self.assertEqual(len(conversations), 1)
        self.assertEqual(conversations[0]["app_user_id"], OWNER_ID)
        self.assertEqual(conversations[0]["title"], "Python Learning")
        self.assertEqual(conversations[0]["created_at"], datetime(2026, 1, 2, 3, 4, 5))
        self.assertEqual(owners, {OWNER_ID})
        self.assertEqual([message["role"] for message in messages], ["user", "assistant"])
        self.assertEqual(messages[1]["sources"][0]["citation"], "S1")

    def test_unowned_history_is_not_assigned_during_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = self.create_database(directory, owner_id=None)
            with (
                patch(
                    "migrate_conversations.sqlite_database_path",
                    return_value=database_path,
                ),
                patch("migrate_conversations._backup_sqlite_database") as backup,
                patch("migrate_conversations.initialize_mysql_schema") as initialize,
                self.assertRaisesRegex(ConversationMigrationError, "has no owner"),
            ):
                migrate_conversations()

            backup.assert_not_called()
            initialize.assert_not_called()
            self.assertTrue(database_path.is_file())

    @patch("migrate_conversations.connect_mysql")
    def test_owner_must_exist_in_mysql_before_backup(self, connect):
        with tempfile.TemporaryDirectory() as directory:
            database_path = self.create_database(directory)
            connection = Mock()
            connection.cursor.return_value.fetchone.return_value = None
            connect.return_value = connection

            with (
                patch(
                    "migrate_conversations.sqlite_database_path",
                    return_value=database_path,
                ),
                patch("migrate_conversations._backup_sqlite_database") as backup,
                self.assertRaisesRegex(ConversationMigrationError, "no matching MySQL account"),
            ):
                migrate_conversations()

            backup.assert_not_called()
            connection.close.assert_called_once()

    @patch("migrate_conversations.connect_mysql")
    def test_copy_and_verify_preserves_messages_and_sources(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        conversations = [{
            "id": CONVERSATION_ID,
            "app_user_id": OWNER_ID,
            "title": "Python Learning",
            "created_at": datetime(2026, 1, 2, 3, 4, 5),
            "updated_at": datetime(2026, 1, 2, 3, 4, 5),
        }]
        messages = [
            {
                "id": 1,
                "conversation_id": CONVERSATION_ID,
                "role": "user",
                "content": "How does Python work?",
                "sources": [],
                "created_at": datetime(2026, 1, 2, 3, 4, 5),
            },
            {
                "id": 2,
                "conversation_id": CONVERSATION_ID,
                "role": "assistant",
                "content": "Grounded answer",
                "sources": [{"citation": "S1", "text": "source excerpt"}],
                "created_at": datetime(2026, 1, 2, 3, 4, 5),
            },
        ]
        cursor.fetchone.side_effect = [
            None,
            None,
            None,
            (OWNER_ID, "Python Learning", datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 3, 4, 5)),
            (CONVERSATION_ID, "user", "How does Python work?", "[]", datetime(2026, 1, 2, 3, 4, 5)),
            (CONVERSATION_ID, "assistant", "Grounded answer", json.dumps(messages[1]["sources"]), datetime(2026, 1, 2, 3, 4, 5)),
        ]
        connect.return_value = connection

        _copy_and_verify(conversations, messages)

        inserts = [
            call
            for call in cursor.execute.call_args_list
            if call.args[0].startswith("INSERT INTO")
        ]
        self.assertEqual(len(inserts), 3)
        self.assertEqual(inserts[1].args[1][0:3], (1, CONVERSATION_ID, "user"))
        self.assertEqual(inserts[2].args[1][0:3], (2, CONVERSATION_ID, "assistant"))
        connection.start_transaction.assert_called_once()
        connection.commit.assert_called_once()
        connection.close.assert_called_once()

    def test_migration_backs_up_and_leaves_sqlite_records_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = self.create_database(directory)
            connection = Mock()
            connection.cursor.return_value.fetchone.return_value = (OWNER_ID,)
            with (
                patch(
                    "migrate_conversations.sqlite_database_path",
                    return_value=database_path,
                ),
                patch("migrate_conversations.connect_mysql", return_value=connection),
                patch("migrate_conversations.initialize_mysql_schema"),
                patch("migrate_conversations._copy_and_verify"),
            ):
                backup_path, conversation_count, message_count = migrate_conversations()

            self.assertTrue(backup_path.is_file())
            self.assertEqual(conversation_count, 1)
            self.assertEqual(message_count, 2)
            sqlite_connection = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    sqlite_connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
                    1,
                )
                self.assertEqual(
                    sqlite_connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                    2,
                )
            finally:
                sqlite_connection.close()


if __name__ == "__main__":
    unittest.main()
