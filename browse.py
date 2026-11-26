import argparse
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

from app import jobs as src, regex_parser, matching
from app.auto_apply import apply_to_jobs, search_indeed_jobs
from app.resume_parser import extract_text

PROFILES_FILE = Path("profiles.json")
MAX_EXP_YEARS = 3

# 60+ Direct IT & Tech Company Career Portals (NOT via Glassdoor/Indeed/Naukri)
IT_COMPANIES = {
    "workday": [
        ("Accenture", "accenture", "wd103", "AccentureCareers"),
        ("NVIDIA", "nvidia", "wd5", "NVIDIAExternalCareerSite"),
        ("Adobe", "adobe", "wd5", "external_experienced"),
        ("Salesforce", "salesforce", "wd12", "External_Career_Site"),
        ("Cisco", "cisco", "wd5", "Cisco_Careers"),
        ("Intel", "intel", "wd1", "External"),
        ("PwC", "pwc", "wd3", "Global_Experienced_Careers"),
        ("Citigroup", "citi", "wd5", "2"),
        ("PayPal", "paypal", "wd1", "jobs"),
        ("Mastercard", "mastercard", "wd1", "CorporateCareers"),
        ("Workday", "workday", "wd5", "Workday"),
        ("NetApp", "netapp", "wd1", "External"),
        ("Autodesk", "autodesk", "wd1", "Ext"),
        ("VMware/Broadcom", "broadcom", "wd1", "External_Career"),
        ("Hitachi", "hitachi", "wd1", "hitachi"),
        ("Siemens", "siemens", "wd3", "External"),
        ("Capgemini", "capgemini", "wd3", "Capgemini"),
        ("Target", "target", "wd5", "targetcareers"),
        ("Automation Anywhere", "automationanywhere", "wd5", "AutomationAnywhere"),
    ],
    "smartrecruiters": [
        "Visa", "BoschGroup", "ServiceNow", "PublicisSapient", "Wipro",
        "Sutherland", "Birlasoft", "LTIMindtree", "Eurofins", "Freshworks",
    ],
    "greenhouse": [
        "razorpay", "phonepe", "postman", "browserstack", "swiggy",
        "meesho", "groww", "zepto", "slice", "chargebee",
        "databricks", "cloudflare", "stripe", "figma", "airbnb",
        "gitlab", "datadog", "mongodb", "twilio", "okta",
        "elastic", "confluent", "hashicorp", "rubrik", "nutanix",
        "coinbase", "robinhood", "doordash", "instacart", "dropbox",
        "pinterest", "reddit", "discord", "duolingo", "hubspot",
    ],
    "lever": [
        "cred", "palantir", "atlassian", "zomato", "spotify",
        "netflix", "plaid", "ro", "wealthfront",
    ],
    "ashby": [
        "linear", "ramp", "notion", "openai", "vercel",
        "anthropic", "perplexity", "retool", "supabase", "elevenlabs",
    ],
}

SENIOR_TITLE_RE = re.compile(
    r"\b(senior|sr\.?|staff|principal|lead|manager|director|head of|vp|architect|distinguished|fellow|iii|iv|v|sde[\s\-]?3|l5|l6|e5|e6)\b",
    re.I,
)
INTERN_TITLE_RE = re.compile(r"\b(intern|internship|trainee|apprentice)\b", re.I)

YOE_BEFORE_RE = re.compile(
    r"(?:minimum|at least|requires?|with|having|over|more than)?\s*(\d{1,2})\s*(?:\+|to|-|–)?\s*(?:\d{1,2})?\s*\+?\s*(?:years?|yrs?)(?!\s+(?:old|ago|in business|of age))",
    re.I,
)
YOE_AFTER_RE = re.compile(
    r"(?:experience|exp)\s*(?:required|level|of)?\s*[:\-–]?\s*(\d{1,2})\s*(?:\+|to|-|–)?\s*(?:\d{1,2})?\s*\+?\s*(?:years?|yrs?)?",
    re.I,
)
URL_YOE_RE = re.compile(r"(\d{1,2})-(?:to-)?\d{1,2}-years?", re.I)

TIMEFRAMES = {
    "1": ("Last 1 hour", 1),
    "2": ("Last 24 hours", 24),
    "3": ("Last 3 days (72 hours)", 72),
    "4": ("Last 7 days", 168),
    "5": ("Last 30 days", 720),
    "6": ("Any time", None),
}


def ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{prompt}{suffix}: ").strip()
    return val if val else default


def load_profiles() -> dict:
    if PROFILES_FILE.exists():
        try:
            return json.loads(PROFILES_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_profile(name: str, data: dict) -> None:
    profiles = load_profiles()
    profiles[name] = data
    PROFILES_FILE.write_text(json.dumps(profiles, indent=2), encoding="utf-8")


def matches_experience(job, exp_years: float, tolerance: int = 1) -> bool:
    title = getattr(job, "title", "") or ""
    url = getattr(job, "url", "") or ""
    desc = re.sub(r"<[^>]+>", " ", getattr(job, "description", "") or "")
    desc = re.sub(r"\s+", " ", desc)

    max_allowed = min(exp_years + tolerance, MAX_EXP_YEARS) if exp_years <= MAX_EXP_YEARS else exp_years + tolerance

    if exp_years <= MAX_EXP_YEARS and SENIOR_TITLE_RE.search(title):
        return False
    if exp_years >= 1 and INTERN_TITLE_RE.search(title):
        return False

    # Check Naukri/URL experience patterns like "6-to-12-years"
    for m in URL_YOE_RE.finditer(url):
        if int(m.group(1)) > max_allowed:
            return False

    found_mins = []
    for regex in (YOE_BEFORE_RE, YOE_AFTER_RE):
        for m in regex.finditer(desc):
            yrs = int(m.group(1))
            if 1 <= yrs <= 20:
                found_mins.append(yrs)

    if found_mins and max(found_mins) > max_allowed:
        return False

    return True


def run_task(name: str, fn):
    try:
        got = fn()
        return name, got, None
    except Exception as e:
        return name, [], str(e)


def _fetch_indeed_as_dicts(role: str, location: str = "India", max_jobs: int = 20) -> list[dict]:
    """Run Playwright Indeed search and convert results to dicts compatible with browse.py."""
    raw_jobs = search_indeed_jobs(query=role, location=location, max_jobs=max_jobs)
    results = []
    for item in raw_jobs:
        if isinstance(item, dict):
            title = item.get("title", "")
            company = item.get("company", "Unknown")
            url = item.get("url", "")
            desc = item.get("description", "")
            loc = item.get("location", location)
        else:
            title = getattr(item, "title", "")
            company = getattr(item, "company", "Unknown")
            url = getattr(item, "url", "")
            desc = getattr(item, "description", "")
            loc = getattr(item, "location", location)

        if not title or not url:
            continue

        results.append({
            "title": title,
            "company": company,
            "location": loc or location,
            "url": url,
            "description": desc or f"{title} at {company} - {role}",
            "source": "indeed",
            "date_posted": "",
            "remote": "remote" in (loc or "").lower() or "remote" in title.lower(),
        })
    return results


def collect_interactive_config() -> tuple[dict, str, dict]:
    while True:
        resume_path = ask("Resume file path", "resume.pdf")
        if os.path.isfile(resume_path):
            break
        print(f"  File not found: {resume_path}. Please try again.")

    with open(resume_path, "rb") as f:
        text = extract_text(resume_path, f.read())
    p = regex_parser.parse(text)

    detected_exp = float(p["years_experience"] or 0)
    detected_roles = p["suggested_roles"] or []

    print(f"\nParsed Resume: {p['name'] or 'Unknown name'} | {p['email']} | {p['phone']}")
    print(f"Detected Experience: ~{detected_exp} yrs ({p['seniority']})")
    print(f"Detected Roles: {', '.join(detected_roles) or '(none)'}\n")

    exp_input = ask("Years of experience", str(int(detected_exp) if detected_exp.is_integer() else detected_exp))
    try:
        exp_years = float(exp_input)
    except ValueError:
        exp_years = detected_exp

    loc_input = ask("Locations (comma-separated, e.g. India, Bengaluru, Pune)", "India")
    locations = [loc.strip() for loc in loc_input.split(",") if loc.strip()]

    country = ask("Country (e.g. India, USA)", "India")
    remote_only = ask("Remote jobs only? (y/n)", "n").lower().startswith("y")

    roles_default = ", ".join(detected_roles[:2])
    roles_input = ask("Roles to search (comma-separated)", roles_default)
    roles = [r.strip() for r in roles_input.split(",") if r.strip()]

    print("\nJob posted timeframe:")
    for k, (label, _) in TIMEFRAMES.items():
        print(f"  {k}. {label}")
    tf_choice = ask("Choose timeframe (1-6)", "3")

    print("\nSelect sources to search:")
    use_it_portals = ask("  1. Direct IT Company Career Portals (60+ MNCs & Product Companies)? (y/n)", "y").lower().startswith("y")
    use_aggregators = ask("  2. Job Portals (Indeed, Naukri, Glassdoor, Google Jobs, Hiring.cafe)? (y/n)", "y").lower().startswith("y")
    use_remote_boards = ask("  3. Free Remote Boards (RemoteOK, Remotive, Arbeitnow, Jobicy, Himalayas)? (y/n)", "n").lower().startswith("y")

    top_n = int(ask("\nHow many top matches to show?", "25"))
    min_score = int(ask("Minimum match score %?", "30"))

    cfg = {
        "resume_path": resume_path,
        "name": p["name"] or "",
        "email": p["email"] or "",
        "phone": p["phone"] or "",
        "exp_years": int(exp_years) if exp_years.is_integer() else exp_years,
        "locations": locations,
        "country": country,
        "remote_only": remote_only,
        "roles": roles,
        "timeframe": tf_choice,
        "use_it_portals": use_it_portals,
        "use_aggregators": use_aggregators,
        "use_remote_boards": use_remote_boards,
        "top_n": top_n,
        "min_score": min_score,
        "notice_period": ask("Notice period", "30 days"),
        "current_ctc": ask("Current CTC", "400000"),
        "expected_ctc": ask("Expected CTC", "950000"),
        "linkedin": ask("LinkedIn URL (optional)", ""),
        "github": ask("GitHub URL (optional)", ""),
        "experience": [],
    }

    save_name = ask("\nSave these settings as a profile? Enter profile name (or press Enter to skip)", "")
    if save_name:
        save_profile(save_name.lower(), cfg)
        print(f"  -> Saved profile '{save_name.lower()}' to {PROFILES_FILE} (run with: python3 browse.py -p {save_name.lower()})\n")

    return cfg, text, p


def main():
    ap = argparse.ArgumentParser(description="JobPilot - Resume-based job finder & auto-applier")
    ap.add_argument("-p", "--profile", help="Profile name from profiles.json (e.g. --profile tanish)")
    ap.add_argument("--list-profiles", action="store_true", help="List saved profiles and exit")
    ap.add_argument("--auto-apply", help="Skip apply prompt and apply directly (e.g. 'all' or '1,2,3')")
    args = ap.parse_args()

    profiles = load_profiles()

    if args.list_profiles:
        if not profiles:
            print(f"No profiles found in {PROFILES_FILE}.")
        else:
            print("Saved profiles:")
            for name, cfg in profiles.items():
                print(f"  - {name}: {', '.join(cfg.get('roles', []))} | {cfg.get('exp_years')} yrs | {', '.join(cfg.get('locations', []))}")
        return

    print("\n=== JobPilot ===\n")

    selected_profile = args.profile.lower() if args.profile else None

    if not selected_profile and profiles:
        print(f"Saved profiles: {', '.join(profiles.keys())}")
        pick = ask("Enter profile name to load (or press Enter for manual setup)", list(profiles.keys())[0]).lower()
        if pick in profiles:
            selected_profile = pick

    if selected_profile:
        if selected_profile not in profiles:
            print(f"Profile '{selected_profile}' not found in {PROFILES_FILE}. Available: {', '.join(profiles.keys()) or 'none'}")
            return
        cfg = profiles[selected_profile]
        resume_path = cfg["resume_path"]
        if not os.path.isfile(resume_path):
            print(f"Resume file not found: {resume_path}")
            return
        with open(resume_path, "rb") as f:
            text = extract_text(resume_path, f.read())
        p = regex_parser.parse(text)
        print(f"Loaded profile '{selected_profile}' ({cfg.get('name') or p['name']} | {cfg.get('email') or p['email']})")
    else:
        cfg, text, p = collect_interactive_config()
        resume_path = cfg["resume_path"]

    exp_years = float(cfg.get("exp_years", p["years_experience"] or 0))
    country = cfg.get("country", "India")
    # Search across all of India instead of restricting to a single city
    locations = ["India"] if country.lower() == "india" else (cfg.get("locations") or [])
    remote_only = bool(cfg.get("remote_only", False))
    roles = cfg.get("roles") or p["suggested_roles"] or []
    tf_choice = str(cfg.get("timeframe", "3"))
    tf_label, hours_old = TIMEFRAMES.get(tf_choice, TIMEFRAMES["3"])
    use_it_portals = bool(cfg.get("use_it_portals", True))
    use_aggregators = bool(cfg.get("use_aggregators", True))
    use_remote_boards = bool(cfg.get("use_remote_boards", False))
    top_n = int(cfg.get("top_n", 25))
    min_score = int(cfg.get("min_score", 30))

    max_yoe_display = int(min(exp_years + 1, MAX_EXP_YEARS)) if exp_years <= MAX_EXP_YEARS else int(exp_years + 1)
    print(
        f"\nSearching for {', '.join(roles) or 'skill matches'} | "
        f"Exp: {exp_years} yrs (max {max_yoe_display} yrs) | "
        f"Locations: {', '.join(locations) or 'Any'} | Timeframe: {tf_label}\n"
    )

    fetched = []
    parallel_tasks = []
    sequential_tasks = []
    primary_role = roles[0] if roles else ""
    country_code = "IND" if country.lower() == "india" else "USA"

    if use_it_portals:
        parallel_tasks.append((f"portal:amazon ({primary_role})", lambda q=primary_role, cc=country_code: src.fetch_amazon(q, cc)))
        for name, tenant, wd, site in IT_COMPANIES["workday"]:
            parallel_tasks.append((
                f"portal:{name.lower()}",
                lambda n=name, t=tenant, w=wd, s=site, q=primary_role: src.fetch_workday(n, t, w, s, q),
            ))
        for c in IT_COMPANIES["smartrecruiters"]:
            parallel_tasks.append((f"portal:{c.lower()}", lambda c=c, q=primary_role: src.fetch_smartrecruiters(c, q)))
        for b in IT_COMPANIES["greenhouse"]:
            parallel_tasks.append((f"portal:{b}", lambda b=b: src.fetch_greenhouse(b)))
        for c in IT_COMPANIES["lever"]:
            parallel_tasks.append((f"portal:{c}", lambda c=c: src.fetch_lever(c)))
        for c in IT_COMPANIES["ashby"]:
            parallel_tasks.append((f"portal:{c}", lambda c=c: src.fetch_ashby(c)))

    if use_remote_boards:
        parallel_tasks.append(("remoteok", src.fetch_remoteok))
        parallel_tasks.append(("remotive", lambda q=primary_role: src.fetch_remotive(q)))
        parallel_tasks.append(("arbeitnow", src.fetch_arbeitnow))
        parallel_tasks.append(("jobicy", src.fetch_jobicy))
        parallel_tasks.append(("himalayas", src.fetch_himalayas))

    if use_aggregators and roles:
        for role in roles[:2]:
            parallel_tasks.append((
                f"hiringcafe:{role}",
                lambda r=role: src.fetch_hiringcafe(r, max_yoe=max_yoe_display, country=country),
            ))

        # Direct Playwright Indeed India search (runs sequentially with persistent Chrome profile)
        for role in roles[:2]:
            sequential_tasks.append((
                f"indeed_playwright:{role}@India",
                lambda r=role: _fetch_indeed_as_dicts(r, location="India", max_jobs=20),
            ))

        jobspy_sites = ["naukri", "glassdoor", "google"]
        search_locs = locations if locations else [""]
        call_idx = 0
        for role in roles[:2]:
            for loc in search_locs:
                delay = call_idx > 0
                call_idx += 1

                def run_jobspy(r=role, l=loc, d=delay):
                    if d:
                        time.sleep(2)
                    return src.fetch_jobspy(
                        search_term=r,
                        location=l,
                        sites=jobspy_sites,
                        country=country,
                        remote_only=remote_only,
                        hours_old=hours_old,
                    )

                loc_tag = loc or "Any"
                sequential_tasks.append((f"jobspy({','.join(jobspy_sites)}):{role}@{loc_tag}", run_jobspy))

    if parallel_tasks:
        print(f"Querying {len(parallel_tasks)} direct portals/APIs in parallel...")
        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(run_task, name, fn) for name, fn in parallel_tasks]
            for fut in as_completed(futures):
                name, got, err = fut.result()
                if err:
                    print(f"  skipped {name}: {err}")
                elif got:
                    fetched += got
                    print(f"  fetched {len(got):>4} jobs from {name}")

    for name, fn in sequential_tasks:
        name, got, err = run_task(name, fn)
        if err:
            print(f"  skipped {name}: {err}")
        else:
            fetched += got
            print(f"  fetched {len(got):>4} jobs from {name}")

    seen = set()
    unique_jobs = []
    for j in fetched:
        title = str(j.get("title") or "")
        company = str(j.get("company") or "")
        location = str(j.get("location") or "")
        key = (title.lower().strip(), company.lower().strip())
        if key not in seen:
            seen.add(key)
            if "remote" not in j:
                j["remote"] = "remote" in location.lower() or j.get("source") in ("remotive", "jobicy", "remoteok", "himalayas")
            j["location"] = location
            job_obj = SimpleNamespace(**j)
            if matches_experience(job_obj, exp_years):
                unique_jobs.append(job_obj)

    prefs = {"roles": roles, "locations": locations, "remote_only": remote_only}
    ranked = [r for r in matching.score_jobs(text, p["skills"], prefs, unique_jobs) if r["score"] >= min_score][:top_n]

    print(f"\nTop {len(ranked)} matches (from {len(unique_jobs)} experience-matched jobs)\n" + "-" * 90)
    for i, r in enumerate(ranked, 1):
        j = r["job"]
        posted = f" | posted: {j.date_posted}" if getattr(j, "date_posted", "") else ""
        src_tag = f" [{j.source}]" if getattr(j, "source", "") else ""
        print(f"{i:>2}. [{r['score']:>3}%] {j.title} @ {j.company} ({j.location or 'n/a'}{posted}){src_tag}")
        print(f"      matched: {', '.join(r['matched_skills'][:8]) or '-'} | missing: {', '.join(r['missing_skills'][:5]) or '-'}")
        print(f"      {j.url}")

    if ranked:
        choice = args.auto_apply.lower() if args.auto_apply else ask("\nAuto-fill & apply to jobs? Enter numbers (e.g. 1,2,5), 'all', or 'n'", "n").lower()
        if choice != "n":
            if choice == "all":
                selected = [r["job"] for r in ranked]
            else:
                idxs = [int(x.strip()) - 1 for x in choice.split(",") if x.strip().isdigit()]
                selected = [ranked[i]["job"] for i in idxs if 0 <= i < len(ranked)]

            if selected:
                profile = {
                    "name": cfg.get("name") or p["name"] or "Tanish Kumar Gaur",
                    "email": cfg.get("email") or p["email"] or "tanishgaur100@gmail.com",
                    "phone": cfg.get("phone") or p["phone"] or "",
                    "country": country,
                    "location": f"{locations[0]}, {country}" if locations and locations[0].lower() != country.lower() else country,
                    "exp_years": int(exp_years) if exp_years.is_integer() else exp_years,
                    "skills": p["skills"],
                    "notice_period": cfg.get("notice_period", "30 days"),
                    "current_ctc": cfg.get("current_ctc", "400000"),
                    "expected_ctc": cfg.get("expected_ctc", "950000"),
                    "linkedin": cfg.get("linkedin", ""),
                    "github": cfg.get("github", ""),
                    "experience": cfg.get("experience", []),
                }
                apply_to_jobs(selected, profile, resume_path)


if __name__ == "__main__":
    main()