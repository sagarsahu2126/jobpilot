# JobPilot (MVP backend)

Resume -> skills -> matched jobs -> tailored resume/cover letter -> application tracker.

## Run
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # add ANTHROPIC_API_KEY
uvicorn app.main:app --reload
```
Open http://localhost:8000/docs for the interactive API.

## Try it (in order)
1. `POST /users` {"email": "me@x.com"}
2. `POST /users/1/resume` (upload PDF/DOCX)  -> parsed resume + skills
3. `PUT /users/1/skills` (fix/add skills) and `PUT /users/1/preferences`
4. `POST /jobs/ingest` {"greenhouse_boards": ["airbnb"], "lever_companies": ["palantir"], "remoteok": true}
5. `GET /users/1/matches`
6. `POST /users/1/tailor/{job_id}` -> tailored summary, bullets, cover letter, skill gaps
7. `PATCH /applications/{id}` {"status": "applied"}

## Design rules
- Review mode first: the user approves every application. Auto-apply comes later, with caps.
- The tailoring prompt forbids inventing experience.
- Only official/public job sources. No LinkedIn/Naukri scraping.

## Next steps
Auth, React frontend, Postgres + pgvector embeddings, Stripe monthly plan, Greenhouse/Lever apply, email tracking.
