import io
import json
import os
import sqlite3
import socket
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app as app_module
from app import AppError, app, normalize_url, split_chunks
from docx import Document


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
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()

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
