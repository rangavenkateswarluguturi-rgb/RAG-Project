import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import mysql.connector
from werkzeug.security import generate_password_hash

from auth_database import connect_mysql, initialize_mysql_schema


BASE_DIR = Path(__file__).resolve().parent
_SALT_PATTERN = re.compile(r"^[A-Za-z0-9]{8,128}$")
_HEX_DIGEST_PATTERN = re.compile(r"^[0-9a-fA-F]+$")


class AuthenticationMigrationError(RuntimeError):
    pass


def _read_only_sqlite_connection(database_path):
    uri = database_path.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def sqlite_database_path():
    data_dir = Path(
        os.environ.get("RESEARCHAI_DATA_DIR", str(BASE_DIR / "data"))
    )
    return data_dir / "research.sqlite3"


def backup_sqlite_database(database_path):
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = database_path.with_name(
        f"{database_path.name}.pre-mysql-auth-{timestamp}.bak"
    )
    backup_path = base
    suffix = 1
    while backup_path.exists():
        backup_path = base.with_name(f"{base.stem}-{suffix}{base.suffix}")
        suffix += 1

    source = _read_only_sqlite_connection(database_path)
    destination = sqlite3.connect(str(backup_path))
    try:
        source.backup(destination)
    except sqlite3.Error:
        destination.close()
        destination = None
        backup_path.unlink(missing_ok=True)
        raise
    finally:
        if destination is not None:
            destination.close()
        source.close()
    return backup_path


def _read_sqlite_users(database_path):
    connection = _read_only_sqlite_connection(database_path)
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "users" not in tables:
            raise AuthenticationMigrationError(
                "The SQLite database has no users table."
            )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(users)")
        }
        if columns == {"id"}:
            return [], True
        required = {"id", "username", "password_hash", "created_at"}
        if not required.issubset(columns):
            raise AuthenticationMigrationError(
                "The SQLite users table has an unsupported schema."
            )
        has_email = "email" in columns
        selected_columns = "id, username, password_hash, created_at"
        if has_email:
            selected_columns += ", email"
        rows = connection.execute(
            f"SELECT {selected_columns} FROM users"
        ).fetchall()
        if rows and not has_email:
            raise AuthenticationMigrationError(
                "SQLite accounts have no email addresses; add valid emails before migration."
            )
        users = []
        seen_emails = set()
        for row in rows:
            user = dict(row)
            if has_email:
                user["email"] = _normalize_migration_email(user["email"])
                if user["email"] in seen_emails:
                    raise AuthenticationMigrationError(
                        "SQLite accounts contain duplicate email addresses after normalization."
                    )
                seen_emails.add(user["email"])
            users.append(user)
        return users, False
    finally:
        connection.close()


def _read_sqlite_anchor_ids(database_path):
    connection = _read_only_sqlite_connection(database_path)
    try:
        return {
            row[0] for row in connection.execute("SELECT id FROM users")
        }
    finally:
        connection.close()


def _parse_utc_datetime(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError) as exc:
        raise AuthenticationMigrationError(
            "A SQLite account has an invalid created_at value."
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _normalize_migration_email(value):
    if not isinstance(value, str):
        raise AuthenticationMigrationError(
            "A SQLite account is missing its email address."
        )
    email = value.strip().lower()
    if len(email) > 254 or email.count("@") != 1:
        raise AuthenticationMigrationError(
            "A SQLite account has an invalid email address."
        )
    local_part, domain = email.rsplit("@", 1)
    if (
        not local_part
        or len(local_part) > 64
        or local_part.startswith(".")
        or local_part.endswith(".")
        or ".." in local_part
        or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+", local_part)
    ):
        raise AuthenticationMigrationError(
            "A SQLite account has an invalid email address."
        )
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise AuthenticationMigrationError(
            "A SQLite account has an invalid email address."
        ) from exc
    labels = domain.split(".")
    if (
        len(domain) > 253
        or len(labels) < 2
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in labels
        )
    ):
        raise AuthenticationMigrationError(
            "A SQLite account has an invalid email address."
        )
    return f"{local_part}@{domain}"


def _is_secure_werkzeug_hash(value):
    if not isinstance(value, str):
        return False
    parts = value.split("$", 2)
    if len(parts) != 3:
        return False
    method, salt, digest = parts
    if not _SALT_PATTERN.fullmatch(salt) or not _HEX_DIGEST_PATTERN.fullmatch(digest):
        return False

    method_parts = method.split(":")
    try:
        if method_parts[0] == "scrypt" and len(method_parts) == 4:
            n, r, p = (int(part) for part in method_parts[1:])
            return 2**14 <= n <= 2**20 and 1 <= r <= 16 and 1 <= p <= 16 and len(digest) == 128
        if method_parts[0] == "pbkdf2" and len(method_parts) == 3:
            iterations = int(method_parts[2])
            digest_lengths = {"sha256": 64, "sha512": 128}
            return (
                method_parts[1] in digest_lengths
                and 1_000 <= iterations <= 10_000_000
                and len(digest) == digest_lengths[method_parts[1]]
            )
    except ValueError:
        return False
    return False


def _upgrade_sqlite_password_hashes(database_path, users):
    upgraded_users = []
    updates = []
    for user in users:
        password_value = user["password_hash"]
        if not isinstance(password_value, str):
            raise AuthenticationMigrationError(
                "A SQLite account has an unsupported password value."
            )
        password_hash = (
            password_value
            if _is_secure_werkzeug_hash(password_value)
            else generate_password_hash(password_value)
        )
        upgraded = dict(user)
        upgraded["password_hash"] = password_hash
        upgraded_users.append(upgraded)
        if password_hash != password_value:
            updates.append((password_hash, user["id"]))

    if updates:
        connection = sqlite3.connect(str(database_path))
        try:
            connection.executemany(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                updates,
            )
            connection.commit()
        except sqlite3.Error as exc:
            connection.rollback()
            raise AuthenticationMigrationError(
                "Could not securely hash legacy SQLite passwords."
            ) from exc
        finally:
            connection.close()
    return upgraded_users


def _copy_and_verify_users(users):
    connection = connect_mysql()
    cursor = None
    try:
        cursor = connection.cursor()
        for user in users:
            cursor.execute(
                "SELECT username, email, password_hash FROM users "
                "WHERE app_user_id = %s",
                (user["id"],),
            )
            existing = cursor.fetchone()
            if existing:
                if (
                    existing[0] != user["username"]
                    or existing[1] != user["email"]
                    or existing[2] != user["password_hash"]
                ):
                    raise AuthenticationMigrationError(
                        "A MySQL account UUID already exists with different credentials."
                    )
                continue
            cursor.execute(
                "INSERT INTO users "
                "(app_user_id, username, email, password_hash, created_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    user["id"],
                    user["username"],
                    user["email"],
                    user["password_hash"],
                    _parse_utc_datetime(user["created_at"]),
                ),
            )
        connection.commit()

        for user in users:
            cursor.execute(
                "SELECT username, email, password_hash FROM users "
                "WHERE app_user_id = %s",
                (user["id"],),
            )
            copied = cursor.fetchone()
            if (
                not copied
                or copied[0] != user["username"]
                or copied[1] != user["email"]
                or copied[2] != user["password_hash"]
            ):
                raise AuthenticationMigrationError(
                    "MySQL account verification did not match the SQLite record."
                )
    except mysql.connector.Error as exc:
        connection.rollback()
        raise AuthenticationMigrationError(
            "MySQL account migration failed; the SQLite database was not changed."
        ) from exc
    except AuthenticationMigrationError:
        connection.rollback()
        raise
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


def _replace_users_with_identity_anchors(database_path):
    connection = sqlite3.connect(str(database_path))
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "CREATE TABLE users_identity_new (id TEXT PRIMARY KEY)"
        )
        connection.execute(
            "INSERT INTO users_identity_new (id) SELECT id FROM users"
        )
        connection.execute("DROP TABLE users")
        connection.execute(
            "ALTER TABLE users_identity_new RENAME TO users"
        )
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise AuthenticationMigrationError(
                "SQLite foreign-key verification failed; the transaction was rolled back."
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.close()


def migrate_authentication():
    database_path = sqlite_database_path()
    if not database_path.is_file():
        raise AuthenticationMigrationError(
            f"SQLite database not found: {database_path}"
        )

    users, already_migrated = _read_sqlite_users(database_path)
    if already_migrated:
        initialize_mysql_schema()
        sqlite_ids = _read_sqlite_anchor_ids(database_path)
        mysql_ids = _read_mysql_user_ids()
        if sqlite_ids != mysql_ids:
            raise AuthenticationMigrationError(
                "SQLite identity anchors do not match the MySQL account UUIDs."
            )
        return None, len(sqlite_ids)

    backup_path = backup_sqlite_database(database_path)
    users = _upgrade_sqlite_password_hashes(database_path, users)
    initialize_mysql_schema()
    _copy_and_verify_users(users)
    _replace_users_with_identity_anchors(database_path)
    return backup_path, len(users)


def _read_mysql_user_ids():
    connection = connect_mysql()
    cursor = None
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT app_user_id FROM users")
        return {row[0] for row in cursor.fetchall()}
    finally:
        if cursor is not None:
            cursor.close()
        connection.close()


if __name__ == "__main__":
    try:
        backup_path, count = migrate_authentication()
    except (
        AuthenticationMigrationError,
        mysql.connector.Error,
        ValueError,
    ) as exc:
        print(f"Authentication migration failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if backup_path:
        print(f"SQLite backup created: {backup_path}")
    print(f"Verified {count} account(s); SQLite retains UUID identity anchors.")
