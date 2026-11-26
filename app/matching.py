from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity
from .skills import find_skills


def score_jobs(resume_text: str, user_skills: list[str], prefs: dict, jobs: list) -> list[dict]:
    """
    Score = 55% skill overlap + 30% text similarity (TF-IDF) + 15% title match.
    Hard filters first: blacklist, remote/location. Upgrade path: swap TF-IDF for embeddings + pgvector.
    """
    norm = lambda t: t.lower().replace("developer", "engineer").replace("fullstack", "full stack")
    roles = [norm(r) for r in prefs.get("roles", [])]
    blacklist = {c.lower() for c in prefs.get("blacklist_companies", [])}
    locations = [l.lower() for l in prefs.get("locations", [])]
    remote_only = prefs.get("remote_only", False)
    have = {s.lower() for s in user_skills}

    candidates = []
    for j in jobs:
        if j.company.lower() in blacklist:
            continue
        if remote_only and not j.remote:
            continue
        if locations and not j.remote and not any(l in j.location.lower() for l in locations):
            continue
        candidates.append(j)
    if not candidates:
        return []

    vec = TfidfVectorizer(stop_words="english", max_features=20000)
    mat = vec.fit_transform([resume_text] + [f"{j.title} {j.description}" for j in candidates])
    sims = cosine_similarity(mat[0:1], mat[1:])[0]

    results = []
    for j, sim in zip(candidates, sims):
        required = {s.lower() for s in find_skills(f"{j.title} {j.description}")}
        overlap = (len(required & have) / len(required)) if required else 0.5
        title_hit = 1.0 if any(r in norm(j.title) for r in roles) else (0.0 if roles else 0.5)
        score = 0.55 * overlap + 0.30 * min(sim * 3, 1.0) + 0.15 * title_hit
        results.append(dict(job=j, score=round(score * 100), matched_skills=sorted(required & have),
                            missing_skills=sorted(required - have)))
    return sorted(results, key=lambda r: r["score"], reverse=True)
