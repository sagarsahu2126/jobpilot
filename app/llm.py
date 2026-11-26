import json
import os
import re
from dotenv import load_dotenv
from . import regex_parser

load_dotenv()
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
_client = None


def _get_client():
    global _client
    if _client is None and os.getenv("ANTHROPIC_API_KEY"):
        import anthropic
        _client = anthropic.Anthropic()
    return _client


def _ask_json(system: str, user: str, max_tokens: int = 2000) -> dict:
    client = _get_client()
    msg = client.messages.create(
        model=MODEL, max_tokens=max_tokens, system=system,
        messages=[{"role": "user", "content": user}],
    )
    text = "".join(b.text for b in msg.content if b.type == "text")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    return json.loads(text)


PARSE_SYSTEM = (
    "You extract structured data from resumes. Respond with ONLY valid JSON, no prose, no markdown. "
    'Schema: {"name": str, "email": str, "headline": str, "years_experience": number, "seniority": "intern|junior|mid|senior|lead", '
    '"skills": [str], "experience": [{"title": str, "company": str, "dates": str, "bullets": [str]}], '
    '"education": [{"degree": str, "school": str, "year": str}], "projects": [{"name": str, "description": str}]}. '
    "Only include information actually present in the resume."
)


def parse_resume(text: str) -> dict:
    if _get_client():
        try:
            return _ask_json(PARSE_SYSTEM, text[:15000])
        except Exception:
            pass  # fall back to keyword extraction
    return regex_parser.parse(text)


TAILOR_SYSTEM = (
    "You tailor resumes to job descriptions. STRICT RULES: never invent employers, titles, dates, degrees, skills, "
    "metrics or achievements. Only reorder, emphasize and rephrase what is in the candidate's resume. "
    "If the candidate lacks a required skill, do not claim it; list it under gaps. "
    'Respond with ONLY valid JSON: {"summary": str, "highlighted_skills": [str], "rewritten_bullets": [{"original": str, "rewritten": str}], '
    '"cover_letter": str, "gaps": [str]}. Cover letter: under 200 words, specific to the company, no cliches.'
)


def tailor(resume_text: str, skills: list[str], job: dict) -> dict:
    if not _get_client():
        raise RuntimeError("ANTHROPIC_API_KEY is not set; tailoring needs the LLM.")
    prompt = (
        f"CANDIDATE RESUME:\n{resume_text[:12000]}\n\nCANDIDATE SKILLS: {', '.join(skills)}\n\n"
        f"JOB: {job['title']} at {job['company']}\n{job['description'][:8000]}"
    )
    return _ask_json(TAILOR_SYSTEM, prompt, max_tokens=3000)
