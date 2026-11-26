"""Job ingestion from sources that officially publish public job data (no scraping of LinkedIn/Naukri)."""
import html
import re
import httpx

TIMEOUT = 20


def _strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(s or ""))).strip()


def _is_remote(*parts: str) -> bool:
    return "remote" in " ".join(parts).lower()


def fetch_greenhouse(board: str) -> list[dict]:
    r = httpx.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true", timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        loc = (j.get("location") or {}).get("name", "")
        desc = _strip_html(j.get("content", ""))
        out.append(dict(source=f"greenhouse:{board}", external_id=str(j["id"]), title=j["title"], company=board,
                        location=loc, remote=_is_remote(loc, j["title"]), url=j["absolute_url"], description=desc))
    return out


def fetch_lever(company: str) -> list[dict]:
    r = httpx.get(f"https://api.lever.co/v0/postings/{company}?mode=json", timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json():
        loc = (j.get("categories") or {}).get("location", "") or ""
        out.append(dict(source=f"lever:{company}", external_id=j["id"], title=j["text"], company=company,
                        location=loc, remote=_is_remote(loc, j.get("workplaceType", "")), url=j["hostedUrl"],
                        description=j.get("descriptionPlain", "")))
    return out


def fetch_remoteok() -> list[dict]:
    # RemoteOK's terms require linking back to the job URL and crediting RemoteOK as the source.
    r = httpx.get("https://remoteok.com/api", timeout=TIMEOUT, headers={"User-Agent": "JobPilot/0.1"})
    r.raise_for_status()
    out = []
    for j in r.json():
        if not isinstance(j, dict) or "id" not in j:
            continue
        out.append(dict(source="remoteok", external_id=str(j["id"]), title=j.get("position", ""), company=j.get("company", ""),
                        location=j.get("location", "") or "Remote", remote=True, url=j.get("url", ""),
                        description=_strip_html(j.get("description", "")) + " " + " ".join(j.get("tags", []))))
    return out


def fetch_jobspy(
    search_term: str,
    locations: list[str] | None = None,
    sites: list[str] | None = None,
    country: str = "India",
    results_wanted: int = 25,
    remote_only: bool = False,
) -> list[dict]:
    from jobspy import scrape_jobs
    sites = sites or ["indeed", "linkedin", "naukri", "glassdoor", "google"]
    location = locations[0] if locations else ""
    df = scrape_jobs(
        site_name=sites,
        search_term=search_term,
        location=location,
        results_wanted=results_wanted,
        hours_old=72,
        country_indeed=country,
        is_remote=remote_only,
        linkedin_fetch_description=True,
    )
    jobs = []
    for _, row in df.iterrows():
        jobs.append({
            "title": str(row.get("title") or ""),
            "company": str(row.get("company") or ""),
            "location": str(row.get("location") or ""),
            "url": str(row.get("job_url") or ""),
            "description": str(row.get("description") or ""),
            "source": str(row.get("site") or "jobspy"),
        })
    return jobs


def fetch_ashby(company: str) -> list[dict]:
    import requests
    r = requests.get(
        f"https://api.ashbyhq.com/posting-api/job-board/{company}?includeCompensation=true",
        timeout=15,
    )
    r.raise_for_status()
    return [
        {
            "title": j.get("title", ""),
            "company": company,
            "location": j.get("location", ""),
            "url": j.get("jobUrl", ""),
            "description": j.get("descriptionPlain", ""),
            "source": f"ashby:{company}",
        }
        for j in r.json().get("jobs", [])
    ]


def fetch_remotive(search: str = "") -> list[dict]:
    import requests
    params = {"search": search} if search else {}
    r = requests.get("https://remotive.com/api/remote-jobs", params=params, timeout=15)
    r.raise_for_status()
    return [
        {
            "title": j.get("title", ""),
            "company": j.get("company_name", ""),
            "location": j.get("candidate_required_location", "Remote"),
            "url": j.get("url", ""),
            "description": j.get("description", ""),
            "source": "remotive",
        }
        for j in r.json().get("jobs", [])
    ]


def fetch_arbeitnow() -> list[dict]:
    import requests
    r = requests.get("https://www.arbeitnow.com/api/job-board-api", timeout=15)
    r.raise_for_status()
    return [
        {
            "title": j.get("title", ""),
            "company": j.get("company_name", ""),
            "location": j.get("location", ""),
            "url": j.get("url", ""),
            "description": j.get("description", ""),
            "source": "arbeitnow",
        }
        for j in r.json().get("data", [])
    ]


def fetch_jobicy(count: int = 50) -> list[dict]:
    import requests
    r = requests.get(f"https://jobicy.com/api/v2/remote-jobs?count={count}", timeout=15)
    r.raise_for_status()
    return [
        {
            "title": j.get("jobTitle", ""),
            "company": j.get("companyName", ""),
            "location": j.get("jobGeo", "Remote"),
            "url": j.get("url", ""),
            "description": j.get("jobDescription", ""),
            "source": "jobicy",
        }
        for j in r.json().get("jobs", [])
    ]


def fetch_jobspy(
    search_term: str,
    location: str = "",
    sites: list[str] | None = None,
    country: str = "India",
    results_wanted: int = 15,
    remote_only: bool = False,
    hours_old: int | None = 72,
) -> list[dict]:
    from jobspy import scrape_jobs

    sites = sites or ["indeed", "naukri", "glassdoor"]

    kwargs = {
        "site_name": sites,
        "search_term": search_term,
        "location": location,
        "results_wanted": results_wanted,
        "country_indeed": country,
        "is_remote": remote_only,
        "verbose": 1,
    }
    if hours_old is not None:
        kwargs["hours_old"] = hours_old

    df = scrape_jobs(**kwargs)

    jobs = []
    for _, row in df.iterrows():
        jobs.append({
            "title": str(row.get("title") or ""),
            "company": str(row.get("company") or ""),
            "location": str(row.get("location") or ""),
            "url": str(row.get("job_url") or ""),
            "description": str(row.get("description") or ""),
            "source": str(row.get("site") or "jobspy"),
            "date_posted": str(row.get("date_posted") or ""),
        })
    return jobs


def fetch_smartrecruiters(company: str, query: str = "") -> list[dict]:
    """Free public ATS API used by Visa, Bosch, ServiceNow, Publicis Sapient, etc."""
    import requests
    params = {"limit": 100}
    if query:
        params["q"] = query
    r = requests.get(
        f"https://api.smartrecruiters.com/v1/companies/{company}/postings",
        params=params,
        timeout=15,
    )
    r.raise_for_status()
    jobs = []
    for j in r.json().get("content", []):
        loc = j.get("location") or {}
        loc_str = ", ".join(filter(None, [loc.get("city"), loc.get("region"), loc.get("country")]))
        jobs.append({
            "title": j.get("name", ""),
            "company": (j.get("company") or {}).get("name", company),
            "location": loc_str,
            "remote": bool(loc.get("remote")),
            "url": f"https://jobs.smartrecruiters.com/{company}/{j.get('id', '')}",
            "description": j.get("name", ""),
            "source": f"smartrecruiters:{company}",
            "date_posted": str(j.get("releasedDate") or "")[:10],
        })
    return jobs


def fetch_hiringcafe(search_term: str, max_yoe: int = 3, country: str = "India") -> list[dict]:
    """Fetch from Hiring.cafe's JSON search endpoint."""
    import requests
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://hiring.cafe",
        "Referer": "https://hiring.cafe/",
    }
    payload = {
        "size": 50,
        "page": 0,
        "searchState": {
            "searchQuery": search_term,
            "roleYoeRange": [0, max_yoe],
            "workplaceTypes": ["Remote", "Hybrid", "Onsite"],
            "commitmentTypes": ["Full Time"],
            "seniorityLevel": ["No Prior Experience Required", "Entry Level", "Mid Level"],
        },
    }
    r = requests.post("https://hiring.cafe/api/search-jobs", json=payload, headers=headers, timeout=20)
    r.raise_for_status()
    results = r.json().get("results", [])
    jobs = []
    for item in results:
        info = item.get("job_information") or {}
        v5 = item.get("v5_processed_job_data") or {}
        loc = v5.get("formatted_workplace_location") or ""
        if country and country.lower() not in loc.lower() and "remote" not in loc.lower():
            continue
        jobs.append({
            "title": info.get("title") or v5.get("core_job_title") or "",
            "company": (item.get("v5_processed_company_data") or {}).get("name") or "",
            "location": loc,
            "remote": v5.get("workplace_type") == "Remote",
            "url": item.get("apply_url") or f"https://hiring.cafe/job/{item.get('id', '')}",
            "description": info.get("description") or "",
            "source": "hiringcafe",
            "date_posted": str(v5.get("estimated_publish_date") or "")[:10],
        })
    return jobs


def fetch_himalayas(limit: int = 50) -> list[dict]:
    """Free public API for remote tech jobs."""
    import requests
    r = requests.get(f"https://himalayas.app/jobs/api?limit={limit}", timeout=15)
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        locs = j.get("locationRestrictions") or ["Remote"]
        jobs.append({
            "title": j.get("title", ""),
            "company": j.get("companyName", ""),
            "location": ", ".join(locs) if isinstance(locs, list) else str(locs),
            "remote": True,
            "url": j.get("applicationLink") or j.get("guid") or "",
            "description": j.get("description", ""),
            "source": "himalayas",
            "date_posted": "",
        })
    return jobs
