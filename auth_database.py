import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv


DEFAULT_DB_NAME = "researchai_db"
PROJECT_ROOT = Path(__file__).resolve().parent
ENV_FILE = PROJECT_ROOT / ".env"
ENV_TXT_FILE = PROJECT_ROOT / ".env.txt"


def load_project_environment():
    if ENV_FILE.exists() and not ENV_FILE.is_file():
        raise MySQLConfigError(f"The project environment path is not a file: {ENV_FILE}")
    load_dotenv(dotenv_path=ENV_FILE, override=False)


class MySQLConfigError(ValueError):
    pass


class AuthDatabaseUnavailable(RuntimeError):
    pass


class DuplicateAccountError(ValueError):
    def __init__(self, field):
        self.field = field
        super().__init__(f"Duplicate account {field}.")


class ConversationNotFoundError(LookupError):
    pass


def mysql_config():
    load_project_environment()
    host = os.environ.get("DB_HOST", "localhost").strip()
    user = os.environ.get("DB_USER", "").strip()
    password = os.environ.get("DB_PASSWORD", "")
    database = os.environ.get("DB_NAME", DEFAULT_DB_NAME).strip()
    port_value = os.environ.get("DB_PORT", "3306")

    if not host:
        raise MySQLConfigError("DB_HOST must not be empty.")
    if not user or not password:
        if not ENV_FILE.is_file() and ENV_TXT_FILE.is_file():
            raise MySQLConfigError(
                f"Found {ENV_TXT_FILE.name}; rename it to {ENV_FILE.name}."
            )
        raise MySQLConfigError(
            f"Set DB_USER and DB_PASSWORD in the project-root file {ENV_FILE} "
            "or in the process environment."
        )
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise MySQLConfigError("DB_NAME may contain only letters, numbers, and underscores.")
    try:
        port = int(port_value)
    except ValueError:
        raise MySQLConfigError("DB_PORT must be an integer between 1 and 65535.")
    if not 1 <= port <= 65535:
        raise MySQLConfigError("DB_PORT must be an integer between 1 and 65535.")

    return {
        "host": host,
        "port": port,
        "database": database,
        "user": user,
        "password": password,
        "connection_timeout": 5,
    }


def connect_mysql(include_database=True):
    options = mysql_config()
    if not include_database:
        options.pop("database")
    return mysql.connector.connect(**options)


def check_mysql_connection():
    config = mysql_config()
    connection = connect_mysql()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        result = cursor.fetchone()
        if not result or result[0] != 1:
            raise AuthDatabaseUnavailable("MySQL connection check returned an unexpected result.")
        return config["database"]
    except mysql.connector.Error as exc:
        raise AuthDatabaseUnavailable("MySQL connection check failed.") from exc
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def _auth_connection():
    try:
        return connect_mysql()
    except (MySQLConfigError, mysql.connector.Error) as exc:
        raise AuthDatabaseUnavailable("Could not connect to the MySQL authentication database.") from exc


def _user_from_row(row):
    if row is None:
        return None
    return {
        "id": row[0],
        "username": row[1],
        "email": row[2],
        "password_hash": row[3],
    }


class MySQLAuthStore:
    def get_user_by_id(self, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT app_user_id, username, email, password_hash FROM users "
                "WHERE app_user_id = %s",
                (app_user_id,),
            )
            return _user_from_row(cursor.fetchone())
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable("Could not read the MySQL authentication database.") from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def get_user_by_username(self, username):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT app_user_id, username, email, password_hash FROM users "
                "WHERE username = %s",
                (username,),
            )
            return _user_from_row(cursor.fetchone())
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable("Could not read the MySQL authentication database.") from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def create_user(self, app_user_id, username, email, password_hash):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "INSERT INTO users (app_user_id, username, email, password_hash) "
                "VALUES (%s, %s, %s, %s)",
                (app_user_id, username, email, password_hash),
            )
            connection.commit()
        except mysql.connector.IntegrityError as exc:
            connection.rollback()
            message = getattr(exc, "msg", "").lower()
            if "uq_users_email" in message:
                field = "email"
            elif "uq_users_username" in message:
                field = "username"
            else:
                field = "username or email"
            raise DuplicateAccountError(field) from exc
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable("Could not create the MySQL account.") from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def delete_user(self, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM users WHERE app_user_id = %s",
                (app_user_id,),
            )
            connection.commit()
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable("Could not roll back the MySQL account.") from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def record_auth_attempt(self, action, client_key, limit, window_seconds):
        connection = _auth_connection()
        cursor = None
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM auth_attempts WHERE attempted_at < %s",
                (now - timedelta(days=1),),
            )
            cursor.execute(
                "SELECT COUNT(*) FROM auth_attempts "
                "WHERE action = %s AND client_key = %s AND attempted_at >= %s",
                (action, client_key, now - timedelta(seconds=window_seconds)),
            )
            if cursor.fetchone()[0] >= limit:
                connection.commit()
                return False
            cursor.execute(
                "INSERT INTO auth_attempts (action, client_key, attempted_at) "
                "VALUES (%s, %s, %s)",
                (action, client_key, now),
            )
            connection.commit()
            return True
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable("Could not update MySQL authentication rate limits.") from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()


auth_store = MySQLAuthStore()


class MySQLConversationStore:
    def create_conversation(self, conversation_id, app_user_id):
        connection = _auth_connection()
        cursor = None
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            cursor = connection.cursor()
            cursor.execute(
                "INSERT INTO conversations "
                "(id, app_user_id, title, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (conversation_id, app_user_id, "New Chat", now, now),
            )
            connection.commit()
            return {
                "id": conversation_id,
                "app_user_id": app_user_id,
                "title": "New Chat",
                "created_at": now,
                "updated_at": now,
            }
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable(
                "Could not create the MySQL conversation."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def get_conversation(self, conversation_id, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id, app_user_id, title, created_at, updated_at "
                "FROM conversations WHERE id = %s AND app_user_id = %s",
                (conversation_id, app_user_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return {
                "id": row[0],
                "app_user_id": row[1],
                "title": row[2],
                "created_at": row[3],
                "updated_at": row[4],
            }
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable(
                "Could not read the MySQL conversation database."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def list_conversations(self, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id, title, created_at, updated_at FROM conversations "
                "WHERE app_user_id = %s ORDER BY updated_at DESC, id DESC",
                (app_user_id,),
            )
            return [
                {
                    "id": row[0],
                    "title": row[1],
                    "created_at": row[2],
                    "updated_at": row[3],
                }
                for row in cursor.fetchall()
            ]
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable(
                "Could not list MySQL conversations."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def get_messages(self, conversation_id, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT m.role, m.content, m.sources, m.created_at "
                "FROM messages m JOIN conversations c "
                "ON c.id = m.conversation_id "
                "WHERE c.id = %s AND c.app_user_id = %s ORDER BY m.id",
                (conversation_id, app_user_id),
            )
            result = []
            for row in cursor.fetchall():
                sources = row[2]
                if isinstance(sources, (bytes, bytearray)):
                    sources = sources.decode("utf-8")
                if isinstance(sources, str):
                    sources = json.loads(sources)
                result.append({
                    "role": row[0],
                    "content": row[1],
                    "sources": sources,
                    "created_at": row[3],
                })
            return result
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable(
                "Could not read MySQL conversation messages."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def save_exchange(self, conversation_id, app_user_id, question, answer, sources):
        connection = _auth_connection()
        cursor = None
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT title FROM conversations "
                "WHERE id = %s AND app_user_id = %s FOR UPDATE",
                (conversation_id, app_user_id),
            )
            conversation = cursor.fetchone()
            if conversation is None:
                raise ConversationNotFoundError()
            title = conversation[0]
            if title in {"New Chat", "New research"}:
                title = question[:60]
            cursor.execute(
                "INSERT INTO messages "
                "(conversation_id, role, content, sources, created_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (conversation_id, "user", question, "[]", now),
            )
            cursor.execute(
                "INSERT INTO messages "
                "(conversation_id, role, content, sources, created_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    conversation_id,
                    "assistant",
                    answer,
                    json.dumps(sources, ensure_ascii=False),
                    now,
                ),
            )
            cursor.execute(
                "UPDATE conversations SET title = %s, updated_at = %s "
                "WHERE id = %s AND app_user_id = %s",
                (title, now, conversation_id, app_user_id),
            )
            connection.commit()
        except ConversationNotFoundError:
            connection.rollback()
            raise
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable(
                "Could not save the MySQL conversation."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def delete_conversation(self, conversation_id, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "DELETE FROM conversations WHERE id = %s AND app_user_id = %s",
                (conversation_id, app_user_id),
            )
            deleted = cursor.rowcount > 0
            connection.commit()
            return deleted
        except mysql.connector.Error as exc:
            connection.rollback()
            raise AuthDatabaseUnavailable(
                "Could not delete the MySQL conversation."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def count_user_questions(self, app_user_id):
        connection = _auth_connection()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT COUNT(*) FROM messages m "
                "JOIN conversations c ON c.id = m.conversation_id "
                "WHERE c.app_user_id = %s AND m.role = 'user'",
                (app_user_id,),
            )
            return cursor.fetchone()[0]
        except mysql.connector.Error as exc:
            raise AuthDatabaseUnavailable(
                "Could not count MySQL conversation messages."
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()


conversation_store = MySQLConversationStore()


def initialize_mysql_schema():
    config = mysql_config()
    server_connection = connect_mysql(include_database=False)
    try:
        server_cursor = server_connection.cursor()
        try:
            server_cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{config['database']}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        finally:
            server_cursor.close()
    finally:
        server_connection.close()

    database_connection = connect_mysql()
    try:
        database_cursor = database_connection.cursor()
        try:
            database_cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INT NOT NULL AUTO_INCREMENT,
                    app_user_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    username VARCHAR(100) NOT NULL,
                    email VARCHAR(255) NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (id),
                    UNIQUE KEY uq_users_app_user_id (app_user_id),
                    UNIQUE KEY uq_users_username (username),
                    UNIQUE KEY uq_users_email (email)
                ) ENGINE=InnoDB
                  DEFAULT CHARACTER SET=utf8mb4
                  COLLATE=utf8mb4_unicode_ci
                """
            )
            database_cursor.execute("SHOW COLUMNS FROM users LIKE %s", ("email",))
            email_column = database_cursor.fetchone()
            if not email_column:
                database_cursor.execute("SELECT COUNT(*) FROM users")
                if database_cursor.fetchone()[0]:
                    raise MySQLConfigError(
                        "Existing MySQL users have no email values; provide them before enabling email registration."
                    )
                database_cursor.execute(
                    "ALTER TABLE users "
                    "ADD COLUMN email VARCHAR(255) NOT NULL AFTER username"
                )
                database_cursor.execute(
                    "ALTER TABLE users ADD UNIQUE KEY uq_users_email (email)"
                )
            else:
                database_cursor.execute(
                    "SELECT COUNT(*) FROM users "
                    "WHERE email IS NULL OR TRIM(email) = ''"
                )
                if database_cursor.fetchone()[0]:
                    raise MySQLConfigError(
                        "Existing MySQL users need email values before enabling email registration."
                    )
                database_cursor.execute(
                    "SELECT email FROM users GROUP BY email "
                    "HAVING COUNT(*) > 1 LIMIT 1"
                )
                if database_cursor.fetchone():
                    raise MySQLConfigError(
                        "Existing MySQL users contain duplicate emails; resolve them before migration."
                    )
                if email_column[2] == "YES":
                    database_cursor.execute(
                        "ALTER TABLE users MODIFY email VARCHAR(255) NOT NULL"
                    )
                database_cursor.execute(
                    "SHOW INDEX FROM users WHERE Key_name = %s",
                    ("uq_users_email",),
                )
                if not database_cursor.fetchone():
                    database_cursor.execute(
                        "ALTER TABLE users ADD UNIQUE KEY uq_users_email (email)"
                    )
            database_cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_attempts (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    action VARCHAR(32) CHARACTER SET ascii NOT NULL,
                    client_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    attempted_at DATETIME(6) NOT NULL,
                    PRIMARY KEY (id),
                    KEY idx_auth_attempts_window (action, client_key, attempted_at)
                ) ENGINE=InnoDB
                  DEFAULT CHARACTER SET=utf8mb4
                  COLLATE=utf8mb4_unicode_ci
                """
            )
            database_cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
                    app_user_id CHAR(36) CHARACTER SET ascii
                        COLLATE ascii_bin NOT NULL,
                    title VARCHAR(255) NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    updated_at DATETIME(6) NOT NULL,
                    PRIMARY KEY (id),
                    KEY idx_conversations_owner_updated
                        (app_user_id, updated_at, id),
                    CONSTRAINT fk_conversations_app_user
                        FOREIGN KEY (app_user_id) REFERENCES users (app_user_id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                  DEFAULT CHARACTER SET=utf8mb4
                  COLLATE=utf8mb4_unicode_ci
                """
            )
            database_cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    conversation_id CHAR(36) CHARACTER SET ascii
                        COLLATE ascii_bin NOT NULL,
                    role VARCHAR(16) NOT NULL,
                    content LONGTEXT NOT NULL,
                    sources JSON NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    PRIMARY KEY (id),
                    KEY idx_messages_conversation_id_id
                        (conversation_id, id),
                    CONSTRAINT fk_messages_conversation
                        FOREIGN KEY (conversation_id) REFERENCES conversations (id)
                        ON DELETE CASCADE
                ) ENGINE=InnoDB
                  DEFAULT CHARACTER SET=utf8mb4
                  COLLATE=utf8mb4_unicode_ci
                """
            )
            database_connection.commit()
        finally:
            database_cursor.close()
    finally:
        database_connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Configure or check ResearchAI MySQL.")
    parser.add_argument(
        "--check-connection",
        action="store_true",
        help="Run a read-only MySQL connection check without creating tables.",
    )
    arguments = parser.parse_args()
    try:
        if arguments.check_connection:
            database = check_mysql_connection()
            print(f"MySQL connection verified for database {database}.")
        else:
            initialize_mysql_schema()
            print(f"MySQL schema initialized in {mysql_config()['database']}.")
    except MySQLConfigError as exc:
        print(f"MySQL configuration error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    except (AuthDatabaseUnavailable, mysql.connector.Error) as exc:
        if isinstance(exc, mysql.connector.Error):
            details = f"error number {exc.errno}, SQL state {exc.sqlstate}"
        else:
            details = str(exc)
        print(f"MySQL operation failed ({details}).", file=sys.stderr)
        raise SystemExit(1) from exc
