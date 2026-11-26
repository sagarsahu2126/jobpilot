import json
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

APPLIED_LOG = Path("applied_jobs.json")
PROFILE_DIR = Path("browser_profile")


def load_applied() -> set[str]:
    if APPLIED_LOG.exists():
        return set(json.loads(APPLIED_LOG.read_text()))
    return set()


def save_applied(url: str) -> None:
    applied = load_applied()
    applied.add(url)
    APPLIED_LOG.write_text(json.dumps(sorted(applied), indent=2))


def _fill_first_match(page, selectors: list[str], value: str) -> bool:
    if not value:
        return False
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=800):
                loc.fill(value)
                return True
        except Exception:
            continue
    return False

def _fill_work_experience(page, frame, profile: dict) -> int:
    """Fill one or multiple work experience blocks (e.g., TCS + Chakravue)."""
    exp_list = profile.get("experience") or []
    if not exp_list:
        return 0

    # Only run if the page actually has a company/employer input
    if frame.locator('input[name*="company" i], input[id*="company" i], input[aria-label*="Company" i]').count() == 0:
        return 0

    filled = 0
    for idx, job in enumerate(exp_list):
        # For the 2nd+ experience, click "Add Experience" / "Add another" if available
        if idx > 0:
            added = _click_first_visible(frame, [
                'button:has-text("Add Experience")',
                'button:has-text("Add Work Experience")',
                'button:has-text("Add another")',
                'button:has-text("Add Employment")',
                'a:has-text("Add another")',
            ], timeout=1500)
            if not added:
                break  # Portal only supports a single experience block
            page.wait_for_timeout(1200)

        def _fill_nth(selector: str, value: str):
            nonlocal filled
            if not value:
                return
            locs = frame.locator(selector)
            if locs.count() > idx:
                el = locs.nth(idx)
                try:
                    if el.is_visible(timeout=500) and not (el.input_value(timeout=300) or "").strip():
                        _fill_input_element(page, frame, el, selector, value)
                        filled += 1
                except Exception:
                    pass

        # 1. Company & Title
        _fill_nth('input[name*="company" i], input[id*="company" i], input[aria-label*="Company" i]', job.get("company", ""))
        _fill_nth('input[name*="title" i], input[id*="title" i], input[aria-label*="Title" i]', job.get("title", ""))

        # 2. Start Date
        _fill_nth('input[name*="start_month" i], input[aria-label*="Start Month" i]', job.get("start_month", ""))
        _fill_nth('input[name*="start_year" i], input[aria-label*="Start Year" i]', job.get("start_year", ""))
        start_combined = f"{job.get('start_month', '')} {job.get('start_year', '')}".strip()
        _fill_nth('input[name*="start_date" i], input[aria-label*="Start Date" i], input[aria-label*="From" i]', start_combined)

        # 3. Current Job Checkbox vs. End Date
        if job.get("is_current"):
            cbs = frame.locator('input[type="checkbox"]')
            for i in range(cbs.count()):
                cb = cbs.nth(i)
                try:
                    lbl = _get_field_label(frame, cb).lower()
                    if any(k in lbl for k in ("currently work", "current role", "currently employed", "present")):
                        if cb.is_visible(timeout=300) and not cb.is_checked():
                            cb.check(force=True)
                            filled += 1
                            break
                except Exception:
                    continue
        else:
            _fill_nth('input[name*="end_month" i], input[aria-label*="End Month" i]', job.get("end_month", ""))
            _fill_nth('input[name*="end_year" i], input[aria-label*="End Year" i]', job.get("end_year", ""))
            end_combined = f"{job.get('end_month', '')} {job.get('end_year', '')}".strip()
            _fill_nth('input[name*="end_date" i], input[aria-label*="End Date" i], input[aria-label*="To" i]', end_combined)

    return filled


def _upload_resume(page, resume_path: str) -> bool:
    abs_path = os.path.abspath(resume_path)
    try:
        file_inputs = page.locator('input[type="file"]')
        count = file_inputs.count()
        for i in range(count):
            try:
                file_inputs.nth(i).set_input_files(abs_path, timeout=2000)
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def autofill_page(page, profile: dict, resume_path: str) -> None:
    """Attempt to auto-fill standard ATS fields (Greenhouse, Lever, Ashby, generic)."""
    full_name = profile.get("name", "")
    parts = full_name.split()
    first_name = parts[0] if parts else ""
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

    # Click 'Apply' button if we landed on a job description page
    for btn_text in ["Apply for this job", "Apply Now", "Apply"]:
        try:
            btn = page.get_by_role("button", name=btn_text).first
            if btn.is_visible(timeout=1000):
                btn.click()
                page.wait_for_timeout(1500)
                break
            link = page.get_by_role("link", name=btn_text).first
            if link.is_visible(timeout=1000):
                link.click()
                page.wait_for_timeout(1500)
                break
        except Exception:
            continue

    # Name fields
    _fill_first_match(page, [
        'input[name*="first_name" i]', 'input[id*="first_name" i]', 'input[placeholder*="First Name" i]'
    ], first_name)
    _fill_first_match(page, [
        'input[name*="last_name" i]', 'input[id*="last_name" i]', 'input[placeholder*="Last Name" i]'
    ], last_name)
    _fill_first_match(page, [
        'input[name="name" i]', 'input[id="name" i]', 'input[placeholder*="Full Name" i]'
    ], full_name)

    # Contact fields
    _fill_first_match(page, [
        'input[type="email"]', 'input[name*="email" i]', 'input[id*="email" i]'
    ], profile.get("email", ""))
    _fill_first_match(page, [
        'input[type="tel"]', 'input[name*="phone" i]', 'input[id*="phone" i]'
    ], profile.get("phone", ""))

    # Optional links
    if profile.get("linkedin"):
        _fill_first_match(page, ['input[name*="linkedin" i]', 'input[placeholder*="LinkedIn" i]'], profile["linkedin"])
    if profile.get("github"):
        _fill_first_match(page, ['input[name*="github" i]', 'input[placeholder*="GitHub" i]'], profile["github"])

    # Resume upload
    uploaded = _upload_resume(page, resume_path)
    print(f"    -> Auto-fill complete (resume uploaded: {'yes' if uploaded else 'no, upload manually'})")


def apply_to_jobs(jobs: list, profile: dict, resume_path: str) -> None:
    """Open selected jobs in a persistent Chromium browser, auto-fill, and pause for review/submit."""
    applied = load_applied()
    PROFILE_DIR.mkdir(exist_ok=True)

    with sync_playwright() as p:
        # Persistent context keeps you logged in to Naukri, Indeed, Workday, etc.
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            viewport={"width": 1280, "height": 850},
        )
        page = context.new_page()

        for idx, job in enumerate(jobs, 1):
            url = getattr(job, "url", "")
            if not url:
                continue
            if url in applied:
                print(f"  [{idx}/{len(jobs)}] Skipping (already applied): {job.title} @ {job.company}")
                continue

            print(f"\n  [{idx}/{len(jobs)}] Opening: {job.title} @ {job.company}")
            print(f"    URL: {url}")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2000)
                autofill_page(page, profile, resume_path)
            except Exception as e:
                print(f"    -> Could not auto-fill ({e}). You can still fill manually in the browser.")

            ans = input("    Review & click Submit in the browser. Mark as applied? (y/n/q to quit) [y]: ").strip().lower()
            if ans == "q":
                break
            if ans in ("", "y", "yes"):
                save_applied(url)
                print("    -> Saved to applied_jobs.json")

        context.close()