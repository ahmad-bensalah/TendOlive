# Testing the application

This guide covers the quickest way to verify the complete OliveSoft RFP Intelligence
application locally. Run commands from the repository root.

## 1. Start the application

Create `.env` from `.env.example` and configure the required keys:

```bash
cp .env.example .env
```

At minimum, set:

```env
STUDIO_API_KEY=<random-secret>
AGENTS_WEBHOOK_KEY=<different-random-secret>
LLM_PROVIDER=groq
GROQ_API_KEY=<your-groq-api-key>
```

For a predictable first test using the built-in tenders:

```env
PIPELINE_DEMO_MODE=true
PIPELINE_PRESET=test
```

Start the services:

```bash
docker compose up -d --build
```

Wait until the services are healthy:

```bash
docker compose ps
```

The expected application services are:

| Service | URL |
|---|---|
| Web application | <http://localhost:5173> |
| n8n | <http://localhost:5679> |
| Proposal studio | <http://localhost:8091> |
| RAG API documentation | <http://localhost:8001/docs> |
| Demo tender feed | <http://localhost:8004/tenders> |

Use `http://localhost:5173` exactly for the web application. The configured CORS
and refinement webhook allow this origin.

If a service is restarting, inspect its logs:

```bash
docker compose logs --tail=100 <service>
```

## 2. Run the browser smoke test

1. Open <http://localhost:5173>.
2. Open **Tenders** and click **New analysis**.
3. Enter a title and at least one requirement, with one requirement per line.
4. Choose **Company CVs and records** and click **Analyse the requirements**.
5. Open the resulting tender and check:
   - fit score and coverage status;
   - evidence and quoted source lines;
   - proposed team and knowledge gaps.
6. Open **Knowledge** and confirm the company records load.
7. Open **Quality** and confirm the benchmark and test results page loads.
8. Open <http://localhost:5679> and create the n8n owner account if prompted.
9. Open the **RFP - Main** workflow and click **Execute workflow**.
10. Return to **Tenders** and confirm that the pipeline-created tenders appear.
11. Open the generated proposal in the studio at <http://localhost:8091>.
12. If a deck is generated, try **Refine with AI** on one slide and verify that the
    change is saved.

The demo pipeline may take several minutes because cloud LLM calls are rate-limited.

## 3. Check the service endpoints

```bash
curl -f http://localhost:8001/health
curl -f http://localhost:8004/tenders
curl -f http://localhost:8091/api/config
curl -f http://localhost:5679/healthz/readiness
```

Each command should exit successfully. A connection error usually means the
service is still starting or is restarting; check its logs.

## 4. Run automated tests

### Pipeline edge cases

```bash
docker run --rm -v "${PWD}/n8n:/w" -w /w node:20-alpine \
  node test/edge_cases.js
```

### Studio adapter

```bash
docker run --rm \
  -v "${PWD}/n8n:/w/n8n" \
  -v "${PWD}/services/proposal-studio:/w/studio:ro" \
  -w /w/n8n \
  -e STUDIO_DIR=/w/studio \
  node:20-alpine node test/studio_adapter.test.js
```

### RAG application tests

```bash
docker compose run --rm --no-deps rag python -m pytest \
  --deselect tests/test_review_fixes.py::test_tender_inbox_is_ignored_by_git
```

The deselection is needed because that test expects a repository layout from the
original development environment.

### Web build and type check

```bash
docker compose build web
```

### Proposal studio tests

Fast Python tests, excluding slow browser tests:

```bash
docker compose run --rm --no-deps -e RFP_FAST=1 proposal-studio \
  python -m unittest discover tests
```

Agent tests:

```bash
docker compose run --rm --no-deps proposal-studio \
  node --test agents/tests/
```

For the complete test inventory, see [tests/README.md](tests/README.md).

## 5. Reset test data

To stop the application without deleting persistent data:

```bash
docker compose down
```

To reset all application volumes, including tenders, decks, templates, and the
n8n database:

```bash
docker compose down -v
```

Use `down -v` only when a clean test environment is required.
