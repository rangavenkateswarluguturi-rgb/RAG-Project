# ResearchAI

A local-first research assistant. Flask serves the interface and API; MySQL stores accounts and conversations, SQLite stores source and attachment metadata, Ollama generates embeddings and answers, and ChromaDB stores vectors. Index public webpages or upload PDF, DOCX, and TXT files. No external LLM API key is required.

The workspace UI includes Dashboard, AI Research Chat, Document Library, Research History, Settings, and About views, with responsive layouts and persistent light/dark themes. The library and chat attachments support public webpage indexing and PDF, DOCX, and TXT uploads. Chat attachments are indexed through the same asynchronous Nomic/ChromaDB pipeline and are prioritized for that conversation.

## Accounts and private workspaces

ResearchAI requires an account. Create one from the sign-in screen with a username, email address, and password. Passwords must be at least 12 characters and are hashed with Werkzeug before being stored in MySQL. Sessions use HTTP-only, same-site cookies and CSRF tokens, and authentication attempts are rate-limited.

Set a persistent secret of at least 32 characters so sessions survive restarts. Generate one once:

```bat
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Store the generated value as `RESEARCHAI_SECRET_KEY` in the project-root `.env` file or in a persistent process environment. Do not generate a new value at each launch. ResearchAI refuses to start when the key is missing or shorter than 32 characters; it never substitutes a temporary key. For local HTTP use, keep `RESEARCHAI_COOKIE_SECURE` unset. Set `RESEARCHAI_COOKIE_SECURE=true` only when serving the application over HTTPS.

MySQL stores login credentials and the authoritative conversation/message history, keyed by the same `app_user_id` UUID used by authentication. SQLite continues to store sources, settings, and session anchors needed by attachment and ingestion relationships. Existing SQLite conversation/message rows are preserved as a local archive after migration; the application serves chat history from MySQL. ChromaDB vectors are not deleted or re-indexed. Unowned records remain unowned and hidden.

## MySQL authentication database setup

Create `.env` from `.env.example` only if you do not already have a project-root `.env`, then set `DB_PASSWORD` and `RESEARCHAI_SECRET_KEY` locally. The loader resolves that path independently of the current working directory; a file named `.env.txt` is not loaded. Existing process environment variables take precedence. `.env` is ignored by Git; do not commit it or paste secrets into chat. Defaults are `localhost`, `3306`, and `researchai_db`; the example uses the requested local `root` account. For deployments, use a dedicated MySQL account with only the required database privileges rather than `root`.

Stop the Flask app, then run the one-time schema and account migration before starting ResearchAI:

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
# Edit .env locally; do not replace an existing, configured .env.
python auth_database.py --check-connection
python migrate_auth.py
python migrate_conversations.py
python app.py
```

`migrate_auth.py` provisions the MySQL authentication schema, backs up SQLite, copies and verifies account UUIDs/usernames/emails/password hashes, then leaves SQLite's ID-only ownership anchors. Existing Werkzeug password hashes are preserved; legacy plaintext values are hashed before they are copied. Accounts without valid email addresses or with duplicate normalized emails stop migration for manual resolution.

`migrate_conversations.py` creates the MySQL `conversations` and `messages` tables, backs up SQLite, verifies that each conversation owner exists in MySQL, then copies and verifies conversation IDs, titles, timestamps, message content, roles, and citation data. SQLite records are not deleted or rewritten; its session rows remain as anchors for document attachments and ingestion. Unowned conversations stop the migration rather than being assigned to an account. Rerunning the migration verifies identical existing rows and refuses conflicting records. ChromaDB vectors and document data are not re-indexed or moved.

The MySQL schema provisioner can also be run separately with `python auth_database.py` if you manage schema setup through MySQL Workbench. Do not start the app before the authentication and conversation migrations are complete.

## Requirements

- Windows 10/11, Python 3.10+, and Ollama.
- Ollama running locally with `llama3.2:latest` (default), or another supported installed model.
- `nomic-embed-text` in Ollama for indexing and retrieval.
- Python packages from `requirements.txt` for PDF and DOCX text extraction.

The app uses the installed Llama 3.2 model by default for faster responses on this CPU. Qwen 3 4B and Qwen 2.5 remain selectable when installed. ResearchAI does not download Ollama models.

## Run on Windows

In Command Prompt, from the project folder:

```bat
py -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
ollama list
```

Check which models are already installed:

```bat
ollama list
```

The default Ollama endpoint is `http://localhost:11434`. Optional environment settings:

```bat
set OLLAMA_URL=http://localhost:11434
set LLM_MODEL=llama3.2:latest
set LLM_KEEP_ALIVE=10m
set LLM_NUM_CTX=4096
set LLM_NUM_PREDICT=512
set LLM_TEMPERATURE=0.2
set OLLAMA_EMBED_MODEL=nomic-embed-text
```

`OLLAMA_MODEL` remains supported as a fallback for existing local configuration. The app uses a 4096-token context, a 512-token generation ceiling, and a 10-minute model keep-alive by default. On the tested Ollama 0.40.25 setup, Qwen 3 still generated thinking text despite `think: false`; prefer Llama 3.2 for responsive CPU-based chat. Adjust generation limits through the `LLM_*` settings above.

Start the app and open `http://127.0.0.1:5000`:

```bat
python app.py
```

Add a public documentation URL, wait for indexing, then ask a question. Indexed vectors and research sessions persist under `data\`. Set `RESEARCHAI_DATA_DIR` to store them elsewhere.

## API

All `/api/` endpoints except `GET /api/auth/me`, `POST /api/auth/register`, and `POST /api/auth/login` require a signed-in account. Mutating requests require the `X-CSRF-Token` returned by `/api/auth/me`.

- `GET /api/auth/me`, `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/logout`
- `GET /api/health`, `GET /api/dashboard`, `GET /api/models`
- `GET /api/settings`, `PUT /api/settings` to persist chunk size/overlap and retrieval count
- `GET|POST /api/sources`, `DELETE /api/sources/<id>`, `POST /api/sources/<id>/reindex`
- `POST /api/documents` multipart form upload with field `file`; returns a processing job ID
- `GET /api/jobs/active`, `GET /api/jobs/<job_id>`
- `POST /api/chat` with `question`, optional `model`, `session_id`, and `source_ids`; set `stream: true` for Server-Sent Events, otherwise the existing JSON response is returned
- `GET|POST /api/sessions`, `GET|DELETE /api/sessions/<id>`

## Performance and local data

The backend lazily initializes ChromaDB on the first vector operation, reuses Ollama HTTP connections per worker thread, caches model-list checks briefly, closes database connections after each operation, and uses owner/time and conversation/message indexes for history retrieval. MySQL owns conversation/message privacy; SQLite source and session-attachment relationships remain owner-scoped. Startup, ChromaDB initialization, Ollama request, website fetch/chunking, vector retrieval, and total chat timings are written to the Flask application log; no question or source text is logged by these timing entries.

Chat request example:

```json
{
  "question": "What is Flask?",
  "model": "llama3.2:latest",
  "source_ids": []
}
```

## Safety and known limitations

Website ingestion accepts only public HTTP(S) pages, rejects private/reserved destinations, rechecks redirect targets, caps fetches to 2 MB, and accepts HTML pages. File uploads accept PDF, DOCX, and UTF-8 TXT up to 20 MB; extensions and basic file signatures/container structure are validated, and extracted text and chunk counts are bounded. Uploaded originals are stored under `data\uploads\` for re-indexing and removed when their final owner deletes the source. JavaScript-rendered websites may not expose readable content. Do not expose Flask's development server directly to untrusted networks; remote deployment requires HTTPS, a persistent secret, and a production WSGI server behind a properly configured reverse proxy. Answers can be wrong: verify claims using the returned source passages. Ollama and its embedding model must be installed separately; the app does not download models.
