import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import auth_database
from auth_database import (
    ConversationNotFoundError,
    MySQLAuthStore,
    MySQLConversationStore,
    MySQLConfigError,
    check_mysql_connection,
    initialize_mysql_schema,
    load_project_environment,
    mysql_config,
)


class MySQLConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.environment_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.environment_directory.cleanup)
        root = Path(self.environment_directory.name)
        self.env_file_patch = patch.object(auth_database, "ENV_FILE", root / ".env")
        self.env_txt_patch = patch.object(
            auth_database, "ENV_TXT_FILE", root / ".env.txt"
        )
        self.env_file_patch.start()
        self.env_txt_patch.start()
        self.addCleanup(self.env_file_patch.stop)
        self.addCleanup(self.env_txt_patch.stop)

    def test_loads_project_env_independent_of_cwd_without_overriding_process_env(self):
        root = Path(self.environment_directory.name)
        nested_directory = root / "nested"
        nested_directory.mkdir()
        env_file = root / ".env"
        env_file.write_text(
            "DB_HOST=mysql-from-file\n"
            "DB_NAME=researchai_test\n"
            "DB_USER=dotenv-user\n"
            "DB_PASSWORD=test-fixture-only\n",
            encoding="utf-8",
        )
        original_directory = os.getcwd()
        try:
            os.chdir(nested_directory)
            with (
                patch.object(auth_database, "ENV_FILE", env_file),
                patch.dict(os.environ, {"DB_USER": "process-user"}, clear=True),
            ):
                load_project_environment()
                config = mysql_config()
        finally:
            os.chdir(original_directory)

        self.assertEqual(config["host"], "mysql-from-file")
        self.assertEqual(config["database"], "researchai_test")
        self.assertEqual(config["user"], "process-user")
        self.assertEqual(config["password"], "test-fixture-only")

    def test_rejects_env_txt_instead_of_loading_it(self):
        env_txt = Path(self.environment_directory.name) / ".env.txt"
        env_txt.write_text(
            "DB_USER=not-loaded\nDB_PASSWORD=not-loaded\n",
            encoding="utf-8",
        )
        with (
            patch.object(auth_database, "ENV_TXT_FILE", env_txt),
            patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(MySQLConfigError, r"Found \.env\.txt"),
        ):
            mysql_config()

    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    def test_mysql_config_uses_documented_defaults(self):
        config = mysql_config()
        self.assertEqual(config["host"], "localhost")
        self.assertEqual(config["port"], 3306)
        self.assertEqual(config["database"], "researchai_db")
        self.assertEqual(config["user"], "researchai")

    @patch.dict(os.environ, {}, clear=True)
    def test_mysql_config_requires_credentials(self):
        with self.assertRaisesRegex(MySQLConfigError, "DB_USER and DB_PASSWORD"):
            mysql_config()

    @patch.dict(
        os.environ,
        {
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
            "DB_NAME": "researchai_db;DROP TABLE users",
        },
        clear=True,
    )
    def test_mysql_config_rejects_unsafe_database_identifier(self):
        with self.assertRaisesRegex(MySQLConfigError, "DB_NAME"):
            mysql_config()

    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_PORT": "3306",
            "DB_NAME": "researchai_db",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    @patch("auth_database.mysql.connector.connect")
    def test_schema_provisioner_creates_database_and_tables(self, connect):
        server_connection = Mock()
        database_connection = Mock()
        database_connection.cursor.return_value.fetchone.side_effect = [
            ("email", "varchar(255)", "NO", "UNI", None, ""),
            (0,),
            None,
            ("researchai_db", "users", "uq_users_email", "1", "email", "A"),
        ]
        connect.side_effect = [server_connection, database_connection]

        initialize_mysql_schema()

        self.assertNotIn("database", connect.call_args_list[0].kwargs)
        self.assertEqual(
            connect.call_args_list[1].kwargs["database"], "researchai_db"
        )
        database_creation = (
            server_connection.cursor.return_value.execute.call_args.args[0]
        )
        self.assertIn(
            "CREATE DATABASE IF NOT EXISTS `researchai_db`", database_creation
        )
        statements = [
            call.args[0]
            for call in database_connection.cursor.return_value.execute.call_args_list
        ]
        user_table = next(statement for statement in statements if "CREATE TABLE IF NOT EXISTS users" in statement)
        conversation_table = next(
            statement
            for statement in statements
            if "CREATE TABLE IF NOT EXISTS conversations" in statement
        )
        message_table = next(
            statement
            for statement in statements
            if "CREATE TABLE IF NOT EXISTS messages" in statement
        )
        self.assertIn("AUTO_INCREMENT", user_table)
        self.assertIn("app_user_id", user_table)
        self.assertIn("email VARCHAR(255) NOT NULL", user_table)
        self.assertIn("password_hash VARCHAR(255) NOT NULL", user_table)
        self.assertIn("uq_users_email", user_table)
        self.assertIn("FOREIGN KEY (app_user_id) REFERENCES users (app_user_id)", conversation_table)
        self.assertIn("idx_conversations_owner_updated", conversation_table)
        self.assertIn("ENGINE=InnoDB", conversation_table)
        self.assertIn("DEFAULT CHARACTER SET=utf8mb4", conversation_table)
        self.assertIn("FOREIGN KEY (conversation_id) REFERENCES conversations (id)", message_table)
        self.assertIn("idx_messages_conversation_id_id", message_table)
        self.assertIn("ENGINE=InnoDB", message_table)
        self.assertTrue(
            any("CREATE TABLE IF NOT EXISTS auth_attempts" in statement for statement in statements)
        )
        database_connection.commit.assert_called_once()
        server_connection.close.assert_called_once()
        database_connection.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_NAME": "researchai_db",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    @patch("auth_database.mysql.connector.connect")
    def test_existing_email_column_is_made_required_without_dropping_data(self, connect):
        server_connection = Mock()
        database_connection = Mock()
        database_connection.cursor.return_value.fetchone.side_effect = [
            ("email", "varchar(255)", "YES", "", None, ""),
            (0,),
            None,
            ("researchai_db", "users", "uq_users_email", "1", "email", "A"),
        ]
        connect.side_effect = [server_connection, database_connection]

        initialize_mysql_schema()

        statements = [
            call.args[0]
            for call in database_connection.cursor.return_value.execute.call_args_list
        ]
        self.assertIn(
            "ALTER TABLE users MODIFY email VARCHAR(255) NOT NULL",
            statements,
        )

    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_NAME": "researchai_db",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    @patch("auth_database.mysql.connector.connect")
    def test_existing_users_without_email_are_not_modified_if_populated(self, connect):
        server_connection = Mock()
        database_connection = Mock()
        database_connection.cursor.return_value.fetchone.side_effect = [None, (2,)]
        connect.side_effect = [server_connection, database_connection]

        with self.assertRaisesRegex(MySQLConfigError, "have no email values"):
            initialize_mysql_schema()

        statements = [
            call.args[0]
            for call in database_connection.cursor.return_value.execute.call_args_list
        ]
        self.assertNotIn(
            "ALTER TABLE users ADD COLUMN email VARCHAR(255) NOT NULL AFTER username",
            statements,
        )
        database_connection.commit.assert_not_called()
        database_connection.close.assert_called_once()

    @patch("auth_database.connect_mysql")
    def test_mysql_auth_store_uses_parameterized_lookup(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = (
            "1234-user-id",
            "researcher",
            "researcher@example.org",
            "stored-hash",
        )
        connect.return_value = connection

        user = MySQLAuthStore().get_user_by_username("researcher")

        self.assertEqual(user["id"], "1234-user-id")
        self.assertEqual(user["username"], "researcher")
        self.assertEqual(user["email"], "researcher@example.org")
        self.assertEqual(user["password_hash"], "stored-hash")
        self.assertEqual(
            cursor.execute.call_args.args,
            (
                "SELECT app_user_id, username, email, password_hash FROM users "
                "WHERE username = %s",
                ("researcher",),
            ),
        )
        connection.close.assert_called_once()

    @patch("auth_database.connect_mysql")
    def test_conversation_list_is_scoped_to_owner_and_recent_activity(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = [
            ("conversation-id", "Recent question", "created", "updated")
        ]
        connect.return_value = connection

        conversations = MySQLConversationStore().list_conversations("owner-id")

        self.assertEqual(conversations[0]["id"], "conversation-id")
        self.assertEqual(conversations[0]["updated_at"], "updated")
        self.assertEqual(
            cursor.execute.call_args.args,
            (
                "SELECT id, title, created_at, updated_at FROM conversations "
                "WHERE app_user_id = %s ORDER BY updated_at DESC, id DESC",
                ("owner-id",),
            ),
        )

    @patch("auth_database.connect_mysql")
    def test_message_history_joins_and_filters_by_conversation_owner(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = [
            ("assistant", "Grounded response", "[]", "created")
        ]
        connect.return_value = connection

        messages = MySQLConversationStore().get_messages(
            "conversation-id", "owner-id"
        )

        self.assertEqual(messages[0]["content"], "Grounded response")
        query, parameters = cursor.execute.call_args.args
        self.assertIn("JOIN conversations c", query)
        self.assertIn("c.app_user_id = %s", query)
        self.assertEqual(parameters, ("conversation-id", "owner-id"))

    @patch("auth_database.connect_mysql")
    def test_save_exchange_refuses_foreign_conversation(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = None
        connect.return_value = connection

        with self.assertRaises(ConversationNotFoundError):
            MySQLConversationStore().save_exchange(
                "conversation-id", "other-owner", "question", "answer", []
            )

        connection.rollback.assert_called_once()
        self.assertEqual(cursor.execute.call_count, 1)


    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_NAME": "researchai_db",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    @patch("auth_database.connect_mysql")
    def test_connection_check_runs_only_read_only_select(self, connect):
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = (1,)
        connect.return_value = connection

        database = check_mysql_connection()

        self.assertEqual(database, "researchai_db")
        cursor.execute.assert_called_once_with("SELECT 1")
        connection.commit.assert_not_called()
        connection.close.assert_called_once()

    @patch.dict(
        os.environ,
        {
            "DB_HOST": "localhost",
            "DB_NAME": "researchai_db",
            "DB_USER": "researchai",
            "DB_PASSWORD": "test-password",
        },
        clear=True,
    )
    @patch("auth_database.connect_mysql")
    def test_connection_check_hides_connector_error_details(self, connect):
        connection = Mock()
        connection.cursor.return_value.execute.side_effect = (
            auth_database.mysql.connector.Error("private connector details")
        )
        connect.return_value = connection

        with self.assertRaisesRegex(
            auth_database.AuthDatabaseUnavailable,
            "MySQL connection check failed",
        ) as raised:
            check_mysql_connection()

        self.assertNotIn("private connector details", str(raised.exception))
        connection.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
