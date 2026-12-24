# ResearchAI

A local-first research assistant. Flask serves the interface and API; Ollama generates embeddings and answers, ChromaDB stores vectors, and SQLite stores source/session metadata. Index public webpages or upload PDF, DOCX, and TXT files. No external LLM API key is required.

The workspace UI includes Dashboard, AI Research Chat, Document Library, Research History, Settings, and About views, with responsive layouts and persistent light/dark themes. The library supports public webpage indexing and PDF, DOCX, and TXT uploads.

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

- `GET /api/health`, `GET /api/dashboard`, `GET /api/models`
- `GET /api/settings`, `PUT /api/settings` to persist chunk size/overlap and retrieval count
- `GET|POST /api/sources`, `DELETE /api/sources/<id>`, `POST /api/sources/<id>/reindex`
- `POST /api/documents` multipart form upload with field `file`; returns a processing job ID
- `GET /api/jobs/active`, `GET /api/jobs/<job_id>`
- `POST /api/chat` with `question`, optional `model`, `session_id`, and `source_ids`; set `stream: true` for Server-Sent Events, otherwise the existing JSON response is returned
- `GET|POST /api/sessions`, `GET|DELETE /api/sessions/<id>`

## Performance and local data

The backend lazily initializes ChromaDB on the first vector operation, reuses Ollama HTTP connections per worker thread, caches model-list checks briefly, closes SQLite connections after each operation, and creates history/recent-item indexes without removing existing records. Startup, ChromaDB initialization, Ollama request, website fetch/chunking, vector retrieval, and total chat timings are written to the Flask application log; no question or source text is logged by these timing entries.

Chat request example:

```json
{
  "question": "What is Flask?",
  "model": "llama3.2:latest",
  "source_ids": []
}
```

## Safety and known limitations

Website ingestion accepts only public HTTP(S) pages, rejects private/reserved destinations, rechecks redirect targets, caps fetches to 2 MB, and accepts HTML pages. File uploads accept PDF, DOCX, and UTF-8 TXT up to 20 MB; extracted text and chunk counts are bounded. Uploaded originals are stored under `data\uploads\` for re-indexing and removed when their source is deleted. JavaScript-rendered websites may not expose readable content. The app is intended for personal/controlled use; do not expose it to untrusted networks without additional authentication and hardening. Answers can be wrong: verify claims using the returned source passages. Ollama and its embedding model must be installed separately; the app does not download models.
