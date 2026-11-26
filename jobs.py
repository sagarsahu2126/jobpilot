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