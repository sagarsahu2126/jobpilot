from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import select

from . import jobs as job_sources, llm, matching
from .db import init_db, get_db, User, Resume, Job, Application
from .resume_parser import extract_text

VALID_STATUS = {"prepared", "applied", "interview", "rejected", "offer"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="JobPilot API", version="0.1", lifespan=lifespan)


class UserIn(BaseModel):
    email: str


class Preferences(BaseModel):
    roles: list[str] = []
    locations: list[str] = []
    remote_only: bool = False
    blacklist_companies: list[str] = []
    min_score: int = 40


class IngestIn(BaseModel):
    greenhouse_boards: list[str] = []
    lever_companies: list[str] = []
    remoteok: bool = False


class StatusIn(BaseModel):
    status: str


def get_user(user_id: int, db: Session) -> User:
    u = db.get(User, user_id)
    if not u:
        raise HTTPException(404, "User not found")
    return u


def latest_resume(user_id: int, db: Session) -> Resume:
    r = db.scalars(select(Resume).where(Resume.user_id == user_id).order_by(Resume.id.desc())).first()
    if not r:
        raise HTTPException(400, "Upload a resume first")
    return r


# NOTE: no authentication yet. Add auth (Clerk/Supabase/JWT) before exposing publicly.
@app.post("/users")
def create_user(body: UserIn, db: Session = Depends(get_db)):
    if db.scalars(select(User).where(User.email == body.email)).first():
        raise HTTPException(409, "Email already registered")
    u = User(email=body.email)
    db.add(u); db.commit()
    return {"id": u.id, "email": u.email}


@app.post("/users/{user_id}/resume")
async def upload_resume(user_id: int, file: UploadFile = File(...), db: Session = Depends(get_db)):
    user = get_user(user_id, db)
    data = await file.read()
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(413, "File too large (max 5MB)")
    try:
        text = extract_text(file.filename or "", data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    parsed = llm.parse_resume(text)
    db.add(Resume(user_id=user_id, raw_text=text, parsed=parsed))
    user.skills = parsed.get("skills", [])
    if not (user.preferences or {}).get("roles"):
        user.preferences = {**(user.preferences or {}), "roles": parsed.get("suggested_roles", [])}
    db.commit()
    return {"parsed": parsed, "skills": user.skills}


@app.put("/users/{user_id}/skills")
def set_skills(user_id: int, skills: list[str], db: Session = Depends(get_db)):
    user = get_user(user_id, db)
    user.skills = sorted({s.strip() for s in skills if s.strip()})
    db.commit()
    return {"skills": user.skills}


@app.put("/users/{user_id}/preferences")
def set_preferences(user_id: int, prefs: Preferences, db: Session = Depends(get_db)):
    user = get_user(user_id, db)
    user.preferences = prefs.model_dump()
    db.commit()
    return user.preferences


@app.post("/jobs/ingest")
def ingest(body: IngestIn, db: Session = Depends(get_db)):
    fetched, errors = [], []
    tasks = [(f"greenhouse:{b}", lambda b=b: job_sources.fetch_greenhouse(b)) for b in body.greenhouse_boards]
    tasks += [(f"lever:{c}", lambda c=c: job_sources.fetch_lever(c)) for c in body.lever_companies]
    if body.remoteok:
        tasks.append(("remoteok", job_sources.fetch_remoteok))
    for name, fn in tasks:
        try:
            fetched += fn()
        except Exception as e:
            errors.append(f"{name}: {e}")
    new = 0
    for j in fetched:
        exists = db.scalars(select(Job).where(Job.source == j["source"], Job.external_id == j["external_id"])).first()
        if not exists:
            db.add(Job(**j)); new += 1
    db.commit()
    return {"fetched": len(fetched), "new": new, "errors": errors}


@app.get("/users/{user_id}/matches")
def matches(user_id: int, limit: int = 25, db: Session = Depends(get_db)):
    user = get_user(user_id, db)
    resume = latest_resume(user_id, db)
    prefs = user.preferences or {}
    all_jobs = db.scalars(select(Job)).all()
    ranked = matching.score_jobs(resume.raw_text, user.skills, prefs, all_jobs)
    ranked = [r for r in ranked if r["score"] >= prefs.get("min_score", 40)][:limit]
    return [{"job_id": r["job"].id, "title": r["job"].title, "company": r["job"].company, "location": r["job"].location,
             "remote": r["job"].remote, "url": r["job"].url, "score": r["score"],
             "matched_skills": r["matched_skills"], "missing_skills": r["missing_skills"]} for r in ranked]


@app.post("/users/{user_id}/tailor/{job_id}")
def tailor(user_id: int, job_id: int, db: Session = Depends(get_db)):
    user = get_user(user_id, db)
    resume = latest_resume(user_id, db)
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    try:
        result = llm.tailor(resume.raw_text, user.skills,
                            {"title": job.title, "company": job.company, "description": job.description})
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    app_row = db.scalars(select(Application).where(Application.user_id == user_id, Application.job_id == job_id)).first()
    if not app_row:
        app_row = Application(user_id=user_id, job_id=job_id)
        db.add(app_row)
    app_row.tailored = result
    db.commit()
    return {"application_id": app_row.id, "apply_url": job.url, "tailored": result}


@app.get("/users/{user_id}/applications")
def list_applications(user_id: int, db: Session = Depends(get_db)):
    get_user(user_id, db)
    rows = db.execute(select(Application, Job).join(Job, Job.id == Application.job_id)
                      .where(Application.user_id == user_id).order_by(Application.id.desc())).all()
    return [{"id": a.id, "status": a.status, "title": j.title, "company": j.company, "url": j.url,
             "updated_at": a.updated_at} for a, j in rows]


@app.patch("/applications/{app_id}")
def update_status(app_id: int, body: StatusIn, db: Session = Depends(get_db)):
    if body.status not in VALID_STATUS:
        raise HTTPException(400, f"Status must be one of {sorted(VALID_STATUS)}")
    a = db.get(Application, app_id)
    if not a:
        raise HTTPException(404, "Application not found")
    a.status = body.status
    db.commit()
    return {"id": a.id, "status": a.status}
