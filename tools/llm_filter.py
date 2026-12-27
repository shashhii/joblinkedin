"""LLM-Powered Job Match Filter & Scoring Gate.

Evaluates job listings against the master candidate profile (career-ops/cv.md)
to determine relevance, calculate compatibility score (0-100), and extract
tailored keyword highlights before applying.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PROJECT_ROOT = HERE.parent
CV_PATH = PROJECT_ROOT / "career-ops" / "cv.md"

# Minimum score required to proceed with an application (0-100)
MIN_MATCH_SCORE = 60

# Regex disqualifiers for senior / multi-year / non-target roles
DISQUALIFY_TITLE_PATTERNS = [
    r"\b(senior|sr\.?|staff|principal|architect|director|vp|vice president|head of|avp)\b",
    r"\b(manager|lead|leader|team lead|tech lead|engineering lead|scrum master)\b",
    r"\b(ic4|ic5|ic6|pmts|smts|dmts)\b",
    r"\b(sde|software engineer|software developer|developer|engineer|scientist|analyst|researcher|sdet|qa)\s*[-–/]?\s*(2|3|4|ii|iii|iv)\b",
    r"\(?\b([3-9]|1\d)\s*\+?\s*(?:[-–to]+\s*\d+\s*)?\)?\s*(?:years?|yrs?|yoe)\b",
    r"\b(human resources|hr\b|recruiter|talent acquisition|sales executive|accountant)\b",
    r"\b(copywriter|video editor|social media|marketing|content writer|graphic design)\b",
    r"\b(customer support|telecaller|bpo|data entry|nursing|medical doctor|legal counsel)\b",
    r"\b(civil engineer|mechanical engineer|electrical engineer|hardware engineer)\b",
    r"\b(marketo|salesforce admin|sap abap|oracle erp|sharepoint)\b",
]
_DISQUALIFY_RE = [re.compile(p, re.IGNORECASE) for p in DISQUALIFY_TITLE_PATTERNS]


def get_master_cv() -> str:
    """Read the master CV markdown file."""
    if CV_PATH.exists():
        return CV_PATH.read_text(encoding="utf-8")
    return """# Shashi Kumar
Mysore, Karnataka, India · shashikumar69440@gmail.com
B.E. Computer Science & Engineering (Dec 2022 - Mar 2026), VTU.
Skills: Python, Java, C++, JavaScript, TypeScript, React.js, Node.js, Next.js, Flutter, Android, SQL, AWS, Azure, GCP, AI/ML, REST APIs, Git.
Experience: Android App Dev using Gen AI (MindMatrixEd), Web Dev Intern (TechnoHacks Solutions).
Projects: COD Object Detection, MERN Ecommerce App, AI Live Currency Converter.
"""


def is_title_disqualified(title: str) -> str | None:
    """Return the matching disqualifier reason if title is senior/non-target."""
    for pat in _DISQUALIFY_RE:
        m = pat.search(title or "")
        if m:
            return m.group(0)
    return None


def fast_heuristic_score(title: str, company: str = "", description: str = "") -> dict:
    """Fast deterministic relevance evaluation when LLM is unavailable or for pre-filtering."""
    t_lower = (title or "").lower()
    d_lower = (description or "").lower()
    full_text = f"{t_lower} {(company or '').lower()} {d_lower}"

    bad = is_title_disqualified(title)
    if bad:
        return {
            "score": 20,
            "verdict": "SKIP",
            "matching_skills": [],
            "reasoning": f"Disqualified by senior/non-tech title match: '{bad}'",
        }

    # Technical skill keywords aligned with candidate CV
    skills = [
        "python", "java", "c++", "javascript", "typescript", "react", "react.js",
        "node", "node.js", "next.js", "flutter", "android", "kotlin", "dart",
        "sql", "mysql", "postgresql", "mongodb", "aws", "gcp", "azure", "docker",
        "ai", "ml", "machine learning", "deep learning", "nlp", "llm", "genai",
        "generative ai", "fastapi", "django", "flask", "spring", "spring boot",
        "html", "css", "tailwind", "git", "rest api", "full stack", "fullstack",
        "backend", "frontend", "mobile", "data analyst", "data engineer",
    ]
    matched = [s for s in skills if s in full_text]

    # Role level scoring
    score = 50
    if any(k in t_lower for k in ("intern", "trainee", "entry", "fresher", "junior", "associate", "graduate", "apprentice")):
        score += 25
    if any(k in t_lower for k in ("software", "developer", "engineer", "sde", "data", "ai", "ml", "full stack", "fullstack", "backend", "frontend", "web", "mobile", "android", "flutter", "qa", "devops", "cloud")):
        score += 15

    score += min(len(matched) * 3, 20)
    score = min(score, 95)

    verdict = "APPLY" if score >= MIN_MATCH_SCORE else "SKIP"
    return {
        "score": score,
        "verdict": verdict,
        "matching_skills": matched[:8],
        "reasoning": f"Matched {len(matched)} core tech skills with relevant role title",
    }


def evaluate_job_match(title: str, company: str = "", description: str = "") -> dict:
    """Evaluate job match score using AI LLM with heuristic fallback."""
    # Always fast-reject clearly disqualified titles before spending an LLM call
    bad = is_title_disqualified(title)
    if bad:
        return {
            "score": 20,
            "verdict": "SKIP",
            "matching_skills": [],
            "reasoning": f"Disqualified by title match: '{bad}'",
        }

    try:
        import ai_assist
        if ai_assist.ai_available():
            cv = get_master_cv()
            prompt = f"""You are an ATS Job Match Evaluator. Compare the Candidate Profile with the Job Posting.

Candidate Profile:
{cv[:1800]}

Job Posting:
Title: {title}
Company: {company}
Description: {description[:1800]}

Evaluate compatibility. Respond ONLY with valid JSON in this exact structure:
{{
  "score": <number 0-100>,
  "verdict": "APPLY" or "SKIP",
  "matching_skills": ["skill1", "skill2"],
  "tailored_summary": "<1-2 sentence professional summary tailored to this job>",
  "reasoning": "<short 1-sentence reason>"
}}
"""
            raw = ai_assist.ask_ai(prompt)
            if raw:
                clean = re.sub(r"^```[a-z]*\s*", "", raw.strip(), flags=re.MULTILINE)
                clean = re.sub(r"```$", "", clean.strip(), flags=re.MULTILINE).strip()
                data = json.loads(clean)
                if "score" in data and "verdict" in data:
                    return data
    except Exception:
        pass

    return fast_heuristic_score(title, company, description)


if __name__ == "__main__":
    samples = [
        ("Junior Full Stack Python Developer", "Tech Innovations"),
        ("Software Development Engineer-2 (Java Backend)", "Papaya Global"),
        ("Software Development Lead", "Virya Electric"),
        ("Python Developer | 7-10 Years | Immediate", "Headway Tek"),
        ("AI & ML Engineer - internship", "Kloth"),
    ]
    for title, comp in samples:
        res = fast_heuristic_score(title, comp)
        print(f"{title} -> {res['verdict']} ({res['score']}): {res['reasoning']}")
