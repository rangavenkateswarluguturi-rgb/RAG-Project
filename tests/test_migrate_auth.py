import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from werkzeug.security import check_password_hash, generate_password_hash

from migrate_auth import (
    AuthenticationMigrationError,
    _copy_and_verify_users,
    migrate_authentication,
)


class AuthenticationMigrationTests(unittest.TestCase):
    def create_legacy_database(self, directory, password_value=None):
        database_path = os.path.join(directory, "research.sqlite3")
        connection = sqlite3.connect(database_path)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(
            """
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                email TEXT NOT NULL COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE sources (id TEXT PRIMARY KEY);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT REFERENCES users(id)
            );
            CREATE TABLE source_owners (
                user_id TEXT NOT NULL REFERENCES users(id),
                source_id TEXT NOT NULL REFERENCES sources(id),
                PRIMARY KEY (user_id, source_id)
            );
            CREATE TABLE ingestion_jobs (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT REFERENCES users(id)
            );
            INSERT INTO sources VALUES ('source-1');
            """
        )
        password_value = password_value or generate_password_hash(
            "legacy-test-password"
        )
        user_id = "11111111-1111-4111-8111-111111111111"
        connection.execute(
            "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
            (
                user_id,
                "researcher",
                "researcher@example.org",
                password_value,
                "2025-01-02T03:04:05+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?)",
            ("session-1", user_id),
        )
        connection.execute(
            "INSERT INTO source_owners VALUES (?, ?)",
            (user_id, "source-1"),
        )
        connection.execute(
            "INSERT INTO ingestion_jobs VALUES (?, ?)",
            ("job-1", user_id),
        )
        connection.commit()
        connection.close()
        return database_path, password_value

    def test_migration_backs_up_credentials_and_keeps_uuid_foreign_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path, stored_hash = self.create_legacy_database(directory)
            with (
                patch("migrate_auth.sqlite_database_path", return_value=Path(database_path)),
                patch("migrate_auth.initialize_mysql_schema"),
                patch("migrate_auth._copy_and_verify_users") as copy_users,
            ):
                backup_path, migrated_count = migrate_authentication()

            self.assertEqual(migrated_count, 1)
            self.assertTrue(backup_path.is_file())
            copied = copy_users.call_args.args[0]
            self.assertEqual(copied[0]["id"], "11111111-1111-4111-8111-111111111111")
            self.assertEqual(copied[0]["email"], "researcher@example.org")
            self.assertEqual(copied[0]["password_hash"], stored_hash)

            migrated = sqlite3.connect(database_path)
            try:
                self.assertEqual(
                    [row[1] for row in migrated.execute("PRAGMA table_info(users)")],
                    ["id"],
                )
                self.assertEqual(
                    migrated.execute("SELECT id FROM users").fetchone()[0],
                    copied[0]["id"],
                )
                self.assertEqual(
                    migrated.execute(
                        "SELECT owner_user_id FROM sessions WHERE id = 'session-1'"
                    ).fetchone()[0],
                    copied[0]["id"],
                )
                self.assertEqual(
                    migrated.execute(
                        "SELECT user_id FROM source_owners WHERE source_id = 'source-1'"
                    ).fetchone()[0],
                    copied[0]["id"],
                )
                self.assertEqual(
                    migrated.execute(
                        "SELECT owner_user_id FROM ingestion_jobs WHERE id = 'job-1'"
                    ).fetchone()[0],
                    copied[0]["id"],
                )
                self.assertEqual(migrated.execute("PRAGMA foreign_key_check").fetchall(), [])
            finally:
                migrated.close()

            backup = sqlite3.connect(backup_path.as_uri() + "?mode=ro", uri=True)
            try:
                self.assertEqual(
                    backup.execute(
                        "SELECT password_hash FROM users WHERE id = ?",
                        (copied[0]["id"],),
                    ).fetchone()[0],
                    stored_hash,
                )
            finally:
                backup.close()

    def test_plaintext_legacy_password_is_hashed_before_mysql_copy(self):
        plaintext = "legacy-plaintext-test-password"
        with tempfile.TemporaryDirectory() as directory:
            database_path, _ = self.create_legacy_database(directory, plaintext)
            with (
                patch("migrate_auth.sqlite_database_path", return_value=Path(database_path)),
                patch("migrate_auth.initialize_mysql_schema"),
                patch("migrate_auth._copy_and_verify_users") as copy_users,
            ):
                migrate_authentication()

            migrated_hash = copy_users.call_args.args[0][0]["password_hash"]
            self.assertNotEqual(migrated_hash, plaintext)
            self.assertTrue(check_password_hash(migrated_hash, plaintext))

    def test_duplicate_normalized_emails_block_migration_before_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path, _ = self.create_legacy_database(directory)
            connection = sqlite3.connect(database_path)
            connection.execute(
                "INSERT INTO users VALUES (?, ?, ?, ?, ?)",
                (
                    "22222222-2222-4222-8222-222222222222",
                    "another-researcher",
                    "RESEARCHER@example.org",
                    generate_password_hash("another-legacy-password"),
                    "2025-01-03T03:04:05+00:00",
                ),
            )
            connection.commit()
            connection.close()

            with (
                patch("migrate_auth.sqlite_database_path", return_value=Path(database_path)),
                patch("migrate_auth.initialize_mysql_schema") as initialize_schema,
                self.assertRaisesRegex(
                    AuthenticationMigrationError,
                    "duplicate email addresses",
                ),
            ):
                migrate_authentication()

            initialize_schema.assert_not_called()
            self.assertEqual(os.listdir(directory), ["research.sqlite3"])

    @patch("migrate_auth.connect_mysql")
    def test_copy_and_verify_preserves_hash_with_parameterized_insert(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.side_effect = [
            None,
            ("researcher", "researcher@example.org", "werkzeug-hash"),
        ]
        connect.return_value = connection
        users = [{
            "id": "11111111-1111-4111-8111-111111111111",
            "username": "researcher",
            "email": "researcher@example.org",
            "password_hash": "werkzeug-hash",
            "created_at": "2025-01-02T03:04:05+00:00",
        }]

        _copy_and_verify_users(users)

        insert = cursor.execute.call_args_list[1]
        self.assertIn("VALUES (%s, %s, %s, %s, %s)", insert.args[0])
        self.assertEqual(insert.args[1][:4], (
            users[0]["id"],
            users[0]["username"],
            users[0]["email"],
            users[0]["password_hash"],
        ))
        connection.commit.assert_called_once()
        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
