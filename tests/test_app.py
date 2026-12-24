import io
import hashlib
import json
import os
import sqlite3
import socket
import tempfile
import time
import unittest
import uuid
from unittest.mock import Mock, patch

import app as app_module
from app import AppError, app, normalize_url, split_chunks
from docx import Document
from auth_database import ConversationNotFoundError


class SecretKeyTests(unittest.TestCase):
    def test_persistent_secret_is_required_and_trimmed(self):
        secret = "s" * 40
        self.assertEqual(app_module._require_persistent_secret_key(secret), secret)
        self.assertEqual(
            app_module._require_persistent_secret_key(f"  {secret}  "),
            secret,
        )

    def test_missing_or_short_secret_fails_clearly(self):
        for secret in (None, "", "too-short"):
            with self.subTest(secret_is_set=bool(secret)), self.assertRaisesRegex(
                RuntimeError,
                "RESEARCHAI_SECRET_KEY.*at least 32 characters",
            ):
                app_module._require_persistent_secret_key(secret)


class ChunkingTests(unittest.TestCase):
    def test_chunks_respect_limit_and_overlap(self):
        text = "A " * 1200
        chunks = split_chunks(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 800 for chunk in chunks))
        self.assertTrue(set(chunks[0][-40:].split()) & set(chunks[1][:40].split()))

    def test_chunking_accepts_runtime_size_and_zero_overlap(self):
        chunks = split_chunks("Research content. " * 80, chunk_size=200, chunk_overlap=0)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 200 for chunk in chunks))


class DocumentExtractionTests(unittest.TestCase):
    def test_extracts_txt_and_docx_text(self):
        with tempfile.TemporaryDirectory() as directory:
            txt_path = os.path.join(directory, "notes.txt")
            with open(txt_path, "w", encoding="utf-8") as document_file:
                document_file.write("Plain text research notes.")
            self.assertEqual(
                app_module.extract_document(txt_path, "notes.txt"),
                "Plain text research notes.",
            )

            docx_path = os.path.join(directory, "notes.docx")
            document = Document()
            document.add_paragraph("DOCX research notes.")
            document.save(docx_path)
            self.assertEqual(
                app_module.extract_document(docx_path, "notes.docx"),
                "DOCX research notes.",
            )

    @patch("pypdf.PdfReader")
    def test_extracts_pdf_pages_and_rejects_encrypted_files(self, pdf_reader):
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = os.path.join(directory, "notes.pdf")
            with open(pdf_path, "wb") as document_file:
                document_file.write(b"%PDF-1.4")
            reader = Mock()
            reader.is_encrypted = False
            reader.pages = [Mock(extract_text=Mock(return_value="PDF research notes."))]
            pdf_reader.return_value = reader
            self.assertEqual(
                app_module.extract_document(pdf_path, "notes.pdf"),
                "PDF research notes.",
            )
            reader.is_encrypted = True
            with self.assertRaises(AppError):
                app_module.extract_document(pdf_path, "notes.pdf")


class UrlValidationTests(unittest.TestCase):
    def test_rejects_local_addresses(self):
        for url in ("http://localhost/", "http://127.0.0.1/", "http://[::1]/"):
            with self.subTest(url=url), self.assertRaises(AppError):
                normalize_url(url)

    @patch("app.socket.getaddrinfo")
    def test_accepts_and_normalizes_public_url(self, getaddrinfo):
        getaddrinfo.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ]
        self.assertEqual(
            normalize_url("HTTPS://Example.COM:443/docs#top"),
            "https://example.com/docs",
        )


class Qwen3ResponseTests(unittest.TestCase):
    def test_stream_payload_and_output_hide_thinking(self):
        response = Mock(status_code=200)
        chunks = [
            {"message": {"content": "The answer is "}},
            {"message": {"content": "<thi"}},
            {"message": {"content": "nk>private reasoning"}},
            {"message": {"content": "</think>ORION 42 [S1]"}},
            {"done": True},
        ]
        response.iter_lines.return_value = [
            json.dumps(chunk).encode("utf-8") for chunk in chunks
        ]
        session = Mock()
        session.post.return_value = response

        with patch("app.ollama_http_session", return_value=session):
            output = "".join(
                app_module.ollama_stream({"model": "qwen3:4b", "messages": []})
            )

        request_payload = session.post.call_args.kwargs["json"]
        self.assertFalse(request_payload["think"])
        self.assertTrue(request_payload["stream"])
        self.assertIn("ORION 42 [S1]", output)
        self.assertNotIn("private reasoning", output)
        response.close.assert_called_once()

    def test_thinking_filter_handles_split_stream_tags(self):
        pieces = [
            "The answer is ",
            "<thi",
            "nk>private reasoning",
            "</th",
            "ink>ORION 42 [S1]",
        ]
        visible_parts = []
        pending = ""
        in_thinking = False
        for piece in pieces:
            visible, pending, in_thinking = app_module.filter_qwen3_thinking(
                pending + piece, in_thinking
            )
            visible_parts.append(visible)
        visible, _, _ = app_module.filter_qwen3_thinking(
            pending, in_thinking, final=True
        )
        visible_parts.append(visible)
        answer = "".join(visible_parts)

        self.assertEqual(answer, "The answer is ORION 42 [S1]")
        self.assertNotIn("private reasoning", answer)
        self.assertEqual(
            app_module.strip_qwen3_thinking("A<think>internal</think>B"),
            "AB",
        )


class ApiTests(unittest.TestCase):
    class FakeAuthStore:
        def __init__(self):
            self.users = {}
            self.attempts = []

        def get_user_by_id(self, app_user_id):
            return self.users.get(app_user_id)

        def get_user_by_username(self, username):
            return next(
                (user for user in self.users.values() if user["username"] == username),
                None,
            )

        def create_user(self, app_user_id, username, email, password_hash):
            if self.get_user_by_username(username):
                raise app_module.DuplicateAccountError("username")
            if any(user["email"] == email for user in self.users.values()):
                raise app_module.DuplicateAccountError("email")
            self.users[app_user_id] = {
                "id": app_user_id,
                "username": username,
                "email": email,
                "password_hash": password_hash,
            }

        def delete_user(self, app_user_id):
            self.users.pop(app_user_id, None)

        def record_auth_attempt(self, action, client_key, limit, window_seconds):
            now = time.time()
            cutoff = now - window_seconds
            self.attempts = [
                attempt for attempt in self.attempts if attempt[2] >= now - 86400
            ]
            count = sum(
                1 for attempt in self.attempts
                if attempt[0] == action
                and attempt[1] == client_key
                and attempt[2] >= cutoff
            )
            if count >= limit:
                return False
            self.attempts.append((action, client_key, now))
            return True

    class FakeConversationStore:
        def __init__(self):
            self.conversations = {}
            self.messages = {}

        def create_conversation(self, conversation_id, app_user_id):
            now = app_module.datetime.now(app_module.timezone.utc).isoformat()
            self.conversations[conversation_id] = {
                "id": conversation_id,
                "app_user_id": app_user_id,
                "title": "New Chat",
                "created_at": now,
                "updated_at": now,
            }
            self.messages[conversation_id] = []
            return dict(self.conversations[conversation_id])

        def get_conversation(self, conversation_id, app_user_id):
            conversation = self.conversations.get(conversation_id)
            if conversation and conversation["app_user_id"] == app_user_id:
                return dict(conversation)
            return None

        def list_conversations(self, app_user_id):
            return sorted(
                [
                    {
                        key: value
                        for key, value in conversation.items()
                        if key != "app_user_id"
                    }
                    for conversation in self.conversations.values()
                    if conversation["app_user_id"] == app_user_id
                ],
                key=lambda conversation: (
                    conversation["updated_at"],
                    conversation["id"],
                ),
                reverse=True,
            )

        def get_messages(self, conversation_id, app_user_id):
            if not self.get_conversation(conversation_id, app_user_id):
                return []
            return [dict(message) for message in self.messages[conversation_id]]

        def save_exchange(self, conversation_id, app_user_id, question, answer, sources):
            conversation = self.get_conversation(conversation_id, app_user_id)
            if not conversation:
                raise ConversationNotFoundError()
            now = app_module.datetime.now(app_module.timezone.utc).isoformat()
            stored = self.conversations[conversation_id]
            if stored["title"] in {"New Chat", "New research"}:
                stored["title"] = question[:60]
            stored["updated_at"] = now
            self.messages[conversation_id].extend([
                {
                    "role": "user",
                    "content": question,
                    "sources": [],
                    "created_at": now,
                },
                {
                    "role": "assistant",
                    "content": answer,
                    "sources": sources,
                    "created_at": now,
                },
            ])

        def delete_conversation(self, conversation_id, app_user_id):
            if not self.get_conversation(conversation_id, app_user_id):
                return False
            del self.conversations[conversation_id]
            del self.messages[conversation_id]
            return True

        def count_user_questions(self, app_user_id):
            return sum(
                1
                for conversation in self.conversations.values()
                if conversation["app_user_id"] == app_user_id
                for message in self.messages[conversation["id"]]
                if message["role"] == "user"
            )

    def setUp(self):
        app.config["TESTING"] = True
        self.original_auth_store = app_module.auth_store
        self.original_conversation_store = app_module.conversation_store
        self.auth_store = self.FakeAuthStore()
        self.conversation_store = self.FakeConversationStore()
        app_module.auth_store = self.auth_store
        app_module.conversation_store = self.conversation_store
        self.addCleanup(
            setattr, app_module, "auth_store", self.original_auth_store
        )
        self.addCleanup(
            setattr,
            app_module,
            "conversation_store",
            self.original_conversation_store,
        )
        self.client = app.test_client()
        state = self.client.get("/api/auth/me")
        username = f"tester_{uuid.uuid4().hex[:12]}"
        email = f"{username}@example.org"
        registered = self.client.post(
            "/api/auth/register",
            json={
                "username": username,
                "email": email,
                "password": "research-test-password",
            },
            headers={"X-CSRF-Token": state.json["csrf_token"]},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(registered.status_code, 201)
        self.username = username
        self.email = email
        self.user_id = registered.json["user"]["id"]
        self.client.environ_base["HTTP_X_CSRF_TOKEN"] = registered.json["csrf_token"]

    def register_client(self):
        client = app.test_client()
        state = client.get("/api/auth/me")
        username = f"tester_{uuid.uuid4().hex[:12]}"
        registered = client.post(
            "/api/auth/register",
            json={
                "username": username,
                "email": f"{username}@example.org",
                "password": "research-test-password",
            },
            headers={"X-CSRF-Token": state.json["csrf_token"]},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(registered.status_code, 201)
        client.environ_base["HTTP_X_CSRF_TOKEN"] = registered.json["csrf_token"]
        return client, registered.json["user"]

    def add_owned_source(self, title="Private research", source_id=None):
        source_id = source_id or str(uuid.uuid4())
        with app_module.db() as connection:
            connection.execute(
                """INSERT INTO sources
                   (id, url, title, domain, chunk_count, content_hash, indexed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    source_id, f"https://{source_id}.example.org/",
                    title, "example.org", 1, source_id,
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            app_module._link_source_owner(connection, self.user_id, source_id, title)
        return source_id

    def wait_for_job(self, job_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/jobs/{job_id}")
            self.assertEqual(response.status_code, 200)
            if response.json["status"] in {"completed", "failed"}:
                return response.json
            time.sleep(0.01)
        self.fail("Document processing did not finish within five seconds.")

    def test_homepage_selects_configured_default_model(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'<option value="{app_module.DEFAULT_MODEL}" selected>',
            response.get_data(as_text=True),
        )

    @patch("app.available_models", return_value=["llama3.2:latest"])
    def test_health_reports_local_ollama_models(self, _available_models):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ollama"])
        self.assertIn("llama3.2:latest", response.json["models"])

    def test_public_website_ingestion_indexes_and_rejects_duplicate_content(self):
        page_text = "A public research page containing verified archival evidence."
        with (
            patch(
                "app.normalize_url",
                side_effect=[
                    "https://example.org/research",
                    "https://example.net/research",
                ],
            ),
            patch(
                "app.fetch_page",
                return_value=("https://example.org/research", "Research page", page_text),
            ),
            patch("app.embeddings", return_value=[[0.1, 0.2]]) as make_embeddings,
            patch("app.get_collection") as get_collection,
        ):
            indexed = self.client.post(
                "/api/sources", json={"url": "https://example.org/research"}
            )
            duplicate = self.client.post(
                "/api/sources", json={"url": "https://example.net/research"}
            )

        self.assertEqual(indexed.status_code, 201)
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(
            self.client.get("/api/sources").json[0]["kind"], "website"
        )
        make_embeddings.assert_called_once()
        get_collection.return_value.add.assert_called_once()

    def test_chat_rejects_empty_question(self):
        response = self.client.post("/api/chat", json={"question": " "})
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json)

    def test_authentication_csrf_and_legacy_data_isolation(self):
        anonymous = app.test_client()
        self.assertEqual(anonymous.get("/api/sources").status_code, 401)
        csrf = anonymous.get("/api/auth/me").json["csrf_token"]
        missing_csrf = anonymous.post(
            "/api/auth/register",
            json={"username": "no_csrf_user", "password": "research-test-password"},
        )
        self.assertEqual(missing_csrf.status_code, 403)

        private_source = self.add_owned_source()
        private_session = self.client.post("/api/sessions").json["id"]
        legacy_source = str(uuid.uuid4())
        legacy_session = str(uuid.uuid4())
        with app_module.db() as connection:
            connection.execute(
                """INSERT INTO sources
                   (id, url, title, domain, chunk_count, content_hash, indexed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    legacy_source, f"https://{legacy_source}.example.org/",
                    "Unassigned legacy source", "example.org", 1, legacy_source,
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            connection.execute(
                "INSERT INTO sessions (id, title, created_at) VALUES (?, ?, ?)",
                (legacy_session, "Unassigned legacy session", "2025-01-01T00:00:00+00:00"),
            )

        other_client, _other_user = self.register_client()
        self.assertEqual(other_client.get("/api/sources").json, [])
        self.assertEqual(other_client.get("/api/sessions").json, [])
        self.assertEqual(other_client.get(f"/api/sessions/{private_session}").status_code, 404)
        self.assertEqual(other_client.get(f"/api/sessions/{legacy_session}").status_code, 404)
        with patch("app.available_models", return_value=["llama3.2:latest"]):
            foreign_retrieval = other_client.post(
                "/api/chat",
                json={
                    "question": "What is in this source?",
                    "source_ids": [private_source, legacy_source],
                },
            )
        self.assertEqual(foreign_retrieval.status_code, 404)
        self.assertEqual(other_client.get("/api/dashboard").json["total_documents"], 0)
        with (
            patch("app.available_models", return_value=["llama3.2:latest"]),
            patch("app.get_collection", side_effect=AssertionError("Unowned vectors queried")),
            patch("app.embeddings", side_effect=AssertionError("Unexpected embedding call")),
        ):
            no_sources = other_client.post(
                "/api/chat", json={"question": "Can you find evidence?", "model": "llama3.2:latest"}
            )
        self.assertEqual(no_sources.status_code, 200)
        self.assertIn("could not find supporting passages", no_sources.json["answer"].lower())

    def test_conversations_are_owner_scoped_for_history_chat_and_delete(self):
        created = [
            self.client.post("/api/sessions").json["id"]
            for _ in range(3)
        ]
        self.conversation_store.save_exchange(
            created[0],
            self.user_id,
            "Python Learning",
            "A private answer",
            [],
        )
        other_client, other_user = self.register_client()
        other_created = [
            other_client.post("/api/sessions").json["id"]
            for _ in range(2)
        ]

        self.assertEqual(len(self.client.get("/api/sessions").json), 3)
        self.assertEqual(len(other_client.get("/api/sessions").json), 2)
        self.assertEqual(
            other_client.get(f"/api/sessions/{created[0]}").status_code,
            404,
        )
        self.assertEqual(
            other_client.delete(f"/api/sessions/{created[0]}").status_code,
            404,
        )
        with patch("app.available_models", return_value=["llama3.2:latest"]):
            foreign_chat = other_client.post(
                "/api/chat",
                json={
                    "question": "Can I continue another account's chat?",
                    "session_id": created[0],
                },
            )
        self.assertEqual(foreign_chat.status_code, 404)

        history = self.client.get(f"/api/sessions/{created[0]}")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json["messages"][0]["content"], "Python Learning")
        deleted = self.client.delete(f"/api/sessions/{created[1]}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(
            {item["id"] for item in self.client.get("/api/sessions").json},
            {created[0], created[2]},
        )
        self.assertEqual(
            {item["id"] for item in other_client.get("/api/sessions").json},
            set(other_created),
        )
        self.assertNotEqual(other_user["id"], self.user_id)

    def test_conversation_routes_reject_malformed_ids(self):
        self.assertEqual(self.client.get("/api/sessions/not-a-uuid").status_code, 404)
        self.assertEqual(
            self.client.delete("/api/sessions/not-a-uuid").status_code,
            404,
        )
        with patch("app.available_models", return_value=["llama3.2:latest"]):
            response = self.client.post(
                "/api/chat",
                json={
                    "question": "Try an invalid ID",
                    "session_id": "not-a-uuid",
                },
            )
        self.assertEqual(response.status_code, 404)

    def test_login_authenticates_registered_account_and_requires_csrf(self):
        client = app.test_client()
        state = client.get("/api/auth/me")
        unauthorized = client.get("/api/sources")
        self.assertEqual(unauthorized.status_code, 401)
        missing_token = client.post(
            "/api/auth/login",
            json={"username": self.username, "password": "research-test-password"},
        )
        self.assertEqual(missing_token.status_code, 403)
        signed_in = client.post(
            "/api/auth/login",
            json={"username": self.username, "password": "research-test-password"},
            headers={"X-CSRF-Token": state.json["csrf_token"]},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(signed_in.status_code, 200)
        client.environ_base["HTTP_X_CSRF_TOKEN"] = signed_in.json["csrf_token"]
        self.assertEqual(client.get("/api/sources").status_code, 200)
        self.assertEqual(signed_in.json["user"]["username"], self.username)

    def test_registration_hashes_password_and_rejects_duplicate_username(self):
        stored_user = self.auth_store.get_user_by_username(self.username)
        self.assertNotEqual(stored_user["password_hash"], "research-test-password")
        self.assertTrue(
            app_module.check_password_hash(
                stored_user["password_hash"], "research-test-password"
            )
        )

        another_client = app.test_client()
        csrf = another_client.get("/api/auth/me").json["csrf_token"]
        duplicate = another_client.post(
            "/api/auth/register",
            json={
                "username": self.username.upper(),
                "email": f"other-{self.username}@example.org",
                "password": "another-research-password",
            },
            headers={"X-CSRF-Token": csrf},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(duplicate.status_code, 409)

    def test_registration_rejects_duplicate_email_and_malformed_email(self):
        client = app.test_client()
        state = client.get("/api/auth/me")
        duplicate_email = client.post(
            "/api/auth/register",
            json={
                "username": f"other_{uuid.uuid4().hex[:10]}",
                "email": self.email.upper(),
                "password": "another-research-password",
            },
            headers={"X-CSRF-Token": state.json["csrf_token"]},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(duplicate_email.status_code, 409)

        invalid_email = client.post(
            "/api/auth/register",
            json={
                "username": f"other_{uuid.uuid4().hex[:10]}",
                "email": "not-an-email",
                "password": "another-research-password",
            },
            headers={"X-CSRF-Token": state.json["csrf_token"]},
            environ_overrides={"REMOTE_ADDR": f"test-{uuid.uuid4().hex}"},
        )
        self.assertEqual(invalid_email.status_code, 400)

    def test_sqlite_users_table_is_only_a_uuid_identity_anchor(self):
        with app_module.db() as connection:
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(users)")
            }
        self.assertEqual(columns, {"id"})

    def test_registration_reports_mysql_unavailable_without_sqlite_fallback(self):
        client = app.test_client()
        state = client.get("/api/auth/me")
        with patch.object(
            self.auth_store,
            "record_auth_attempt",
            side_effect=app_module.AuthDatabaseUnavailable("connection unavailable"),
        ):
            response = client.post(
                "/api/auth/register",
                json={
                    "username": "mysql_unavailable",
                    "password": "research-test-password",
                },
                headers={"X-CSRF-Token": state.json["csrf_token"]},
            )
        self.assertEqual(response.status_code, 503)
        self.assertIn("temporarily unavailable", response.json["error"])

    def test_existing_database_migration_preserves_unowned_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = os.path.join(directory, "research.sqlite3")
            connection = sqlite3.connect(db_path)
            connection.executescript(
                """
                CREATE TABLE sources (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                    domain TEXT NOT NULL, chunk_count INTEGER NOT NULL,
                    content_hash TEXT NOT NULL, indexed_at TEXT NOT NULL
                );
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    role TEXT NOT NULL, content TEXT NOT NULL,
                    sources TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL
                );
                CREATE TABLE ingestion_jobs (
                    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, filename TEXT NOT NULL,
                    file_hash TEXT NOT NULL, status TEXT NOT NULL, stage TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0, error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                INSERT INTO sources VALUES (
                    'legacy-source', 'https://legacy.example.org/', 'Legacy',
                    'legacy.example.org', 1, 'legacy-hash', '2025-01-01T00:00:00+00:00'
                );
                INSERT INTO sessions VALUES (
                    'legacy-session', 'Legacy session', '2025-01-01T00:00:00+00:00'
                );
                """
            )
            connection.close()

            original_data_dir = app_module.DATA_DIR
            try:
                app_module.DATA_DIR = directory
                app_module.init_db()
                with app_module.db() as migrated:
                    source = migrated.execute(
                        "SELECT id, title FROM sources WHERE id = 'legacy-source'"
                    ).fetchone()
                    session = migrated.execute(
                        "SELECT id, owner_user_id FROM sessions WHERE id = 'legacy-session'"
                    ).fetchone()
                    owner_count = migrated.execute(
                        "SELECT COUNT(*) FROM source_owners"
                    ).fetchone()[0]
                self.assertEqual(source["title"], "Legacy")
                self.assertIsNone(session["owner_user_id"])
                self.assertEqual(owner_count, 0)
            finally:
                app_module.DATA_DIR = original_data_dir

    def test_attachment_upload_duplicate_and_session_scoped_citations(self):
        session_id = self.client.post("/api/sessions").json["id"]
        content = b"Attachment evidence: the archive was established in 1924."
        collection_mock = Mock()
        with (
            patch("app.extract_document", return_value=content.decode("utf-8")),
            patch("app.embeddings", return_value=[[0.1, 0.2]]) as make_embeddings,
            patch("app.get_collection", return_value=collection_mock),
        ):
            uploaded = self.client.post(
                "/api/documents",
                data={
                    "file": (io.BytesIO(content), "archive-notes.txt"),
                    "session_id": session_id,
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(uploaded.status_code, 202)
            job = self.wait_for_job(uploaded.json["job_id"])
            self.assertEqual(job["status"], "completed")

            duplicate = self.client.post(
                "/api/documents",
                data={
                    "file": (io.BytesIO(content), "same-notes.txt"),
                    "session_id": session_id,
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(duplicate.status_code, 200)
            self.assertTrue(duplicate.json["duplicate"])
            self.assertEqual(duplicate.json["source_id"], uploaded.json["source_id"])
            make_embeddings.assert_called_once()

            second_content = b"A second attached source has independent evidence."
            second_upload = self.client.post(
                "/api/documents",
                data={
                    "file": (io.BytesIO(second_content), "second-notes.txt"),
                    "session_id": session_id,
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(second_upload.status_code, 202)
            self.assertEqual(
                self.wait_for_job(second_upload.json["job_id"])["status"], "completed"
            )
            self.assertEqual(make_embeddings.call_count, 2)

            selected_source = self.add_owned_source("Selected library source")
            attached_result = {
                "documents": [["The archive was established in 1924."]],
                "metadatas": [[{
                    "source_id": uploaded.json["source_id"],
                    "title": "archive-notes.txt",
                    "url": f"researchai://documents/{uploaded.json['source_id']}",
                }]],
                "distances": [[0.1]],
            }
            selected_result = {
                "documents": [["A separately selected passage."]],
                "metadatas": [[{
                    "source_id": selected_source,
                    "title": "Selected library source",
                    "url": f"https://{selected_source}.example.org/",
                }]],
                "distances": [[0.2]],
            }
            collection_mock.query.side_effect = [attached_result, selected_result]
            with (
                patch("app.available_models", return_value=["llama3.2:latest"]),
                patch(
                    "app.ollama_post",
                    return_value={"message": {"content": "It was established in 1924 [S1]."}},
                ),
            ):
                answer = self.client.post(
                    "/api/chat",
                    json={
                        "question": "When was the archive established?",
                        "session_id": session_id,
                        "model": "llama3.2:latest",
                        "source_ids": [selected_source],
                    },
                )
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(answer.json["sources"][0]["citation"], "S1")
        self.assertEqual(answer.json["sources"][1]["citation"], "S2")
        query_filters = [
            call.kwargs["where"] for call in collection_mock.query.call_args_list
        ]
        self.assertCountEqual(
            query_filters[0]["source_id"]["$in"],
            [uploaded.json["source_id"], second_upload.json["source_id"]],
        )
        self.assertEqual(query_filters[1]["source_id"]["$in"], [selected_source])
        history = self.client.get(f"/api/sessions/{session_id}")
        self.assertEqual(len(history.json["attachments"]), 2)

    def test_upload_rejects_invalid_file_contents(self):
        response = self.client.post(
            "/api/documents",
            data={"file": (io.BytesIO(b"not a pdf"), "spoofed.pdf")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 415)
        self.assertIn("not a valid PDF", response.json["error"])

    def test_upload_accepts_pdf_docx_and_text_files(self):
        document = Document()
        document.add_paragraph("Valid DOCX container.")
        docx_content = io.BytesIO()
        document.save(docx_content)
        uploads = [
            (b"%PDF-1.4 test container", "paper.pdf"),
            (docx_content.getvalue(), "notes.docx"),
            (b"UTF-8 research notes", "notes.txt"),
        ]
        collection_mock = Mock()
        with (
            patch("app.extract_document", return_value="Extracted research content."),
            patch("app.embeddings", return_value=[[0.1, 0.2]]),
            patch("app.get_collection", return_value=collection_mock),
        ):
            for content, filename in uploads:
                response = self.client.post(
                    "/api/documents",
                    data={"file": (io.BytesIO(content), filename)},
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(self.wait_for_job(response.json["job_id"])["status"], "completed")
        self.assertEqual(collection_mock.add.call_count, 3)

    def test_reupload_of_unowned_legacy_document_does_not_claim_or_delete_it(self):
        content = b"Unowned legacy document content."
        legacy_id = str(uuid.uuid4())
        with app_module.db() as connection:
            connection.execute(
                """INSERT INTO sources
                   (id, url, title, domain, chunk_count, content_hash, indexed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    legacy_id, f"{app_module.DOCUMENT_URL_PREFIX}{legacy_id}",
                    "legacy.txt", "Local document", 1,
                    hashlib.sha256(content).hexdigest(),
                    "2025-01-01T00:00:00+00:00",
                ),
            )
        session_id = self.client.post("/api/sessions").json["id"]
        collection_mock = Mock()
        with (
            patch("app.extract_document", return_value=content.decode("utf-8")),
            patch("app.embeddings", return_value=[[0.1, 0.2]]),
            patch("app.get_collection", return_value=collection_mock),
        ):
            uploaded = self.client.post(
                "/api/documents",
                data={
                    "file": (io.BytesIO(content), "legacy.txt"),
                    "session_id": session_id,
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(uploaded.status_code, 202)
            self.assertNotEqual(uploaded.json["source_id"], legacy_id)
            self.assertEqual(self.wait_for_job(uploaded.json["job_id"])["status"], "completed")
            removed = self.client.delete(
                f"/api/sources/{uploaded.json['source_id']}"
            )
        self.assertEqual(removed.status_code, 200)
        with app_module.db() as connection:
            legacy = connection.execute(
                "SELECT id FROM sources WHERE id = ?", (legacy_id,)
            ).fetchone()
            legacy_owners = connection.execute(
                "SELECT COUNT(*) FROM source_owners WHERE source_id = ?", (legacy_id,)
            ).fetchone()[0]
        self.assertIsNotNone(legacy)
        self.assertEqual(legacy_owners, 0)

    @patch(
        "app.ollama_post",
        return_value={
            "message": {
                "content": "<think>private reasoning</think>Answer [S1]"
            }
        },
    )
    @patch("app.get_collection")
    @patch("app.embeddings", return_value=[[0.1, 0.2]])
    @patch("app.available_models", return_value=["qwen3:4b", "llama3.2:latest"])
    def test_chat_keeps_retrieval_citations_and_history(
        self, _available_models, _embeddings, get_collection, _ollama_post
    ):
        self.add_owned_source()
        get_collection.return_value.query.return_value = {
            "documents": [["Relevant evidence"]],
            "metadatas": [[{
                "title": "Research source",
                "url": "https://example.com/research",
            }]],
            "distances": [[0.1]],
        }
        response = self.client.post(
            "/api/chat",
            json={"question": "What does the source say?", "model": "qwen3:4b"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["answer"], "Answer [S1]")
        self.assertEqual(response.json["sources"][0]["citation"], "S1")
        generation_payload = _ollama_post.call_args.args[1]
        self.assertEqual(generation_payload["model"], "qwen3:4b")
        self.assertFalse(generation_payload["stream"])
        self.assertEqual(generation_payload["keep_alive"], app_module.LLM_KEEP_ALIVE)
        self.assertEqual(generation_payload["options"]["num_ctx"], app_module.LLM_NUM_CTX)
        self.assertEqual(
            generation_payload["options"]["num_predict"], app_module.LLM_NUM_PREDICT
        )
        self.assertFalse(generation_payload["think"])
        self.assertIn(
            "Every factual sentence must end with its exact source label(s)",
            generation_payload["messages"][1]["content"],
        )
        history = self.client.get(f"/api/sessions/{response.json['session_id']}")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json["messages"][-1]["sources"][0]["citation"], "S1")

    @patch("app.available_models", return_value=["qwen3:4b", "llama3.2:latest"])
    def test_models_endpoint_includes_qwen3_when_installed(self, _available_models):
        response = self.client.get("/api/models")
        self.assertEqual(response.status_code, 200)
        self.assertIn("qwen3:4b", response.json["models"])
        self.assertIn("qwen3:4b", response.json["supported"])

    @patch("app.ollama_stream", return_value=iter(["Grounded [S", "1] answer [S9]"]))
    @patch("app.get_collection")
    @patch("app.embeddings", return_value=[[0.1, 0.2]])
    @patch("app.available_models", return_value=["llama3.2:latest"])
    def test_streaming_chat_sanitizes_citations_and_saves_answer(
        self, _available_models, _embeddings, get_collection, _ollama_stream
    ):
        self.add_owned_source()
        get_collection.return_value.query.return_value = {
            "documents": [["Relevant evidence"]],
            "metadatas": [[{
                "title": "Research source",
                "url": "https://example.com/research",
            }]],
            "distances": [[0.1]],
        }
        response = self.client.post(
            "/api/chat",
            json={
                "question": "What does the source say?",
                "model": "llama3.2:latest",
                "stream": True,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype.startswith("text/event-stream"))
        body = response.get_data(as_text=True)
        self.assertIn("Grounded [S1] answer", body)
        self.assertNotIn("[S9]", body)
        done_event = body.split("event: done\ndata: ", 1)[1].split("\n\n", 1)[0]
        result = json.loads(done_event)
        history = self.client.get(f"/api/sessions/{result['session_id']}")
        self.assertEqual(history.json["messages"][-1]["content"], "Grounded [S1] answer")

    def test_dashboard_returns_summary_metrics_and_configuration(self):
        response = self.client.get("/api/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            response.json["processed_documents"], response.json["total_documents"]
        )
        self.assertIn("total_questions", response.json)
        self.assertLessEqual(len(response.json["recent_sessions"]), 5)
        self.assertIn("current_model", response.json)
        self.assertIn("embedding_model", response.json)

    def test_rag_settings_validate_and_persist(self):
        response = self.client.put(
            "/api/settings",
            json={"chunk_size": 900, "chunk_overlap": 100, "retrieval_count": 7},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["retrieval_count"], 7)
        app_module.load_rag_settings()
        self.assertEqual(app_module.current_rag_settings()["chunk_size"], 900)

        invalid = self.client.put(
            "/api/settings",
            json={"chunk_size": 200, "chunk_overlap": 150, "retrieval_count": 7},
        )
        self.assertEqual(invalid.status_code, 400)
        self.client.put(
            "/api/settings",
            json={"chunk_size": 800, "chunk_overlap": 150, "retrieval_count": 5},
        )

    @patch("app.get_collection", side_effect=AssertionError("Vector store initialized"))
    def test_dashboard_does_not_initialize_vector_store(self, _get_collection):
        response = self.client.get("/api/dashboard")
        self.assertEqual(response.status_code, 200)

    def test_database_connections_close_after_scope(self):
        with app_module.db() as connection:
            pass
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    def test_history_indexes_exist(self):
        with app_module.db() as connection:
            indexes = {
                row["name"] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                )
            }
        self.assertIn("idx_messages_session_id_id", indexes)
        self.assertIn("idx_sessions_created_at", indexes)

    @patch("app.ollama_http_session")
    def test_available_models_reuses_recent_model_list(self, session_factory):
        response = Mock()
        response.json.return_value = {"models": [{"name": "llama3.2:latest"}]}
        session_factory.return_value.get.return_value = response
        with patch("app._model_cache_value", None), patch("app._model_cache_expires", 0):
            first = app_module.available_models()
            second = app_module.available_models()
        self.assertEqual(first, ["llama3.2:latest"])
        self.assertEqual(second, first)
        session_factory.return_value.get.assert_called_once()

    @patch("app.get_collection")
    @patch("app.embeddings", return_value=[[0.1, 0.2]])
    def test_document_upload_duplicate_reindex_and_delete(self, _embeddings, get_collection):
        file_content = b"Research text stored locally for indexing."
        response = self.client.post(
            "/api/documents",
            data={"file": (io.BytesIO(file_content), "research-notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 202)
        source_id = response.json["source_id"]
        job = self.wait_for_job(response.json["job_id"])
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["progress"], 100)
        self.assertTrue(os.path.isfile(app_module._upload_path(source_id, "research-notes.txt")))

        duplicate = self.client.post(
            "/api/documents",
            data={"file": (io.BytesIO(file_content), "duplicate.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(duplicate.status_code, 409)

        sources = self.client.get("/api/sources")
        self.assertEqual(sources.json[0]["kind"], "document")
        reindex = self.client.post(f"/api/sources/{source_id}/reindex")
        self.assertEqual(reindex.status_code, 202)
        self.assertEqual(self.wait_for_job(reindex.json["job_id"])["status"], "completed")
        get_collection.return_value.upsert.assert_called_once()

        deleted = self.client.delete(f"/api/sources/{source_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(os.path.exists(app_module._upload_path(source_id, "research-notes.txt")))

    def test_research_session_can_be_reopened_and_removed(self):
        created = self.client.post("/api/sessions")
        self.assertEqual(created.status_code, 201)
        session_id = created.json["id"]
        reopened = self.client.get(f"/api/sessions/{session_id}")
        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(reopened.json["messages"], [])
        removed = self.client.delete(f"/api/sessions/{session_id}")
        self.assertEqual(removed.status_code, 200)


if __name__ == "__main__":
    unittest.main()
