"""Pure-regex resume parser. No API key, no ML. Good enough for skills, contact info, experience and role guesses."""
import re
from datetime import date
from .skills import find_skills

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE_RE = re.compile(r"(?<![\w/])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{2,5}[\s.-]?\d{3,5}[\s.-]?\d{3,5}(?![\w/])")
LINKEDIN_RE = re.compile(r"(?:https?://)?(?:www\.)?linkedin\.com/in/[\w-]+/?", re.I)
GITHUB_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/[\w-]+/?", re.I)

MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
DATE_PART = rf"(?:{MON}\s+\d{{4}}|\d{{1,2}}/\d{{4}}|\d{{4}})"
RANGE_RE = re.compile(rf"(?P<s>{DATE_PART})\s*(?:-|–|—|to)\s*(?P<e>present|current|now|till date|{DATE_PART})", re.I)
YEARS_RE = re.compile(r"(\d{1,2}(?:\.\d)?)\+?\s*(?:years?|yrs?)(?:\s+of)?\s+(?:professional\s+|total\s+|relevant\s+)?experience", re.I)

HEADING_RE = re.compile(
    r"^\s*(summary|profile|objective|experience|work experience|professional experience|employment history|employment|"
    r"education|academic background|skills|technical skills|key skills|core competencies|projects|personal projects|"
    r"certifications|achievements|awards)\s*:?\s*$", re.I | re.M)

ROLES = [
    "software engineer", "backend engineer", "frontend engineer", "full stack engineer", "fullstack engineer",
    "web developer", "mobile engineer", "android developer", "ios developer", "devops engineer", "site reliability engineer",
    "cloud engineer", "data engineer", "data scientist", "data analyst", "business analyst", "machine learning engineer",
    "ml engineer", "ai engineer", "qa engineer", "test engineer", "automation engineer", "security engineer",
    "product manager", "project manager", "ui/ux designer", "product designer", "engineering manager", "technical lead",
]
ROLE_PATTERNS = {r: re.compile(r"\b" + re.escape(r).replace(r"\ ", r"[\s-]?") + r"s?\b", re.I) for r in ROLES}


def _to_month_index(s: str, end: bool = False):
    s = s.strip().lower()
    if s in ("present", "current", "now", "till date"):
        t = date.today()
        return t.year * 12 + t.month
    m = re.match(rf"({MON})\s+(\d{{4}})", s)
    if m:
        return int(m.group(2)) * 12 + MONTHS[m.group(1)[:3]]
    m = re.match(r"(\d{1,2})/(\d{4})", s)
    if m:
        return int(m.group(2)) * 12 + int(m.group(1))
    m = re.match(r"(\d{4})$", s)
    if m:  # year only: start -> January, end -> December
        return int(m.group(1)) * 12 + (12 if end else 1)
    return None


def split_sections(text: str) -> dict[str, str]:
    sections, matches = {}, list(HEADING_RE.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        key = m.group(1).lower()
        sections[key] = (sections.get(key, "") + "\n" + text[m.end():end]).strip()
    return sections


def extract_contact(text: str) -> dict:
    email = EMAIL_RE.search(text)
    phone = next((p.group().strip() for p in PHONE_RE.finditer(text) if 10 <= len(re.sub(r"\D", "", p.group())) <= 14), "")
    li, gh = LINKEDIN_RE.search(text), GITHUB_RE.search(text)
    name = ""
    for line in [l.strip() for l in text.splitlines() if l.strip()][:6]:
        if "@" in line or re.search(r"\d", line) or HEADING_RE.match(line):
            continue
        if 2 <= len(line.split()) <= 4 and re.fullmatch(r"[A-Za-z.' -]+", line):
            name = line.title() if line.isupper() else line
            break
    return {"name": name, "email": email.group() if email else "", "phone": phone,
            "linkedin": li.group() if li else "", "github": gh.group() if gh else ""}


def estimate_years(text: str, experience_text: str = "") -> float:
    """Union of all date ranges in the experience section (falls back to whole text), so overlaps aren't double counted."""
    src = experience_text or text
    spans = []
    for m in RANGE_RE.finditer(src):
        s, e = _to_month_index(m.group("s")), _to_month_index(m.group("e"), end=True)
        if s and e and e >= s and (e - s) < 12 * 45:
            spans.append((s, e))
    spans.sort()
    total, cur_s, cur_e = 0, None, None
    for s, e in spans:
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    computed = round(total / 12, 1)
    stated = [float(x) for x in YEARS_RE.findall(text)]
    return max([computed] + stated) if (computed or stated) else 0.0


def seniority(years: float) -> str:
    return "intern/fresher" if years < 1 else "junior" if years < 3 else "mid" if years < 6 else "senior"


def extract_skills(text: str, skills_section: str = "") -> list[str]:
    found = list(find_skills(text))
    extra = []
    for tok in re.split(r"[,\n|•·●▪;/]+|\s{2,}", skills_section):
        tok = re.sub(r"^[\w &]{2,25}:\s*", "", tok.strip(" -–—*\t:"))  # drop "Languages: " style prefixes
        if 1 < len(tok) <= 25 and len(tok.split()) <= 3 and tok.lower() not in {s.lower() for s in found}:
            extra.append(tok)
    return found + [e for e in dict.fromkeys(extra)]


def suggest_roles(text: str, top: int = 3) -> list[str]:
    scored = []
    for role, pat in ROLE_PATTERNS.items():
        hits = pat.findall(text)
        if hits:
            first = pat.search(text).start()
            scored.append((-len(hits), first, role))
    roles = [r for _, _, r in sorted(scored)][:top]
    if not roles:  # infer from skills
        sk = {s.lower() for s in find_skills(text)}
        if sk & {"react", "angular", "vue", "html", "css"}: roles.append("frontend engineer")
        if sk & {"django", "flask", "fastapi", "spring", "node.js"}: roles.append("backend engineer")
        if sk & {"pandas", "machine learning", "tensorflow", "pytorch"}: roles.append("data scientist")
        if sk & {"docker", "kubernetes", "terraform", "aws"}: roles.append("devops engineer")
    return roles


def parse(text: str) -> dict:
    sections = split_sections(text)
    exp_text = sections.get("experience") or sections.get("work experience") or sections.get("professional experience") \
        or sections.get("employment history") or sections.get("employment") or ""
    skills_text = sections.get("skills") or sections.get("technical skills") or sections.get("key skills") \
        or sections.get("core competencies") or ""
    years = estimate_years(text, exp_text)
    return {**extract_contact(text), "years_experience": years, "seniority": seniority(years),
            "skills": extract_skills(text, skills_text), "suggested_roles": suggest_roles(text),
            "sections_found": sorted(sections.keys()), "parser": "regex"}
