import re

SKILL_VOCAB = [
    "python", "java", "javascript", "typescript", "c++", "c#", "go", "rust", "ruby", "php", "kotlin", "swift", "scala", "sql",
    "react", "next.js", "vue", "angular", "node.js", "express", "django", "flask", "fastapi", "spring", "spring boot", ".net",
    "html", "css", "tailwind", "redux", "graphql", "rest", "grpc",
    "postgresql", "mysql", "mongodb", "redis", "elasticsearch", "kafka", "rabbitmq", "dynamodb", "snowflake", "bigquery",
    "aws", "azure", "gcp", "docker", "kubernetes", "terraform", "ansible", "jenkins", "ci/cd", "github actions", "linux",
    "machine learning", "deep learning", "nlp", "computer vision", "pytorch", "tensorflow", "scikit-learn", "pandas", "numpy",
    "llm", "langchain", "spark", "airflow", "dbt", "tableau", "power bi", "excel", "data analysis", "statistics",
    "android", "ios", "flutter", "react native", "figma", "ui/ux", "selenium", "playwright", "cypress", "pytest", "jest",
    "git", "agile", "scrum", "jira", "microservices", "system design", "devops", "sre", "security", "product management",
    "seo", "salesforce", "sap", "communication", "leadership",
]


def _pattern(skill: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9+#.])" + re.escape(skill) + r"(?![A-Za-z0-9+#])", re.IGNORECASE)


_PATTERNS = {s: _pattern(s) for s in SKILL_VOCAB}


def find_skills(text: str) -> list[str]:
    """Return vocabulary skills that appear in text (word-boundary safe, so 'go' != 'google')."""
    return [s for s, p in _PATTERNS.items() if p.search(text or "")]
