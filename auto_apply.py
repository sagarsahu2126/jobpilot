import json
import os
import re
from pathlib import Path
from playwright.sync_api import sync_playwright

APPLIED_LOG = Path("applied_jobs.json")
ANSWERS_FILE = Path("saved_answers.txt")
ENV_FILE = Path(".env")
BOT_PROFILE_DIR = Path("chrome_jobpilot_profile").resolve()

# Skip jobs whose minimum required experience exceeds this limit
MAX_REQUIRED_EXP_YEARS = 3

# Comprehensive regex for any button/link that starts or advances a job application
START_APPLY_RE = re.compile(
    r"^(?:"
    r"apply\s*(?:now|for\s+this\s+(?:job|role|position)|manually|with\s+resume|online|here|today|externally|on\s+(?:company|employer)\s+site)?|"
    r"(?:easy|quick|fast|express|one[\s-]?click)\s+apply|"
    r"get\s+started|"
    r"start\s*(?:your\s+)?application|"
    r"begin\s*(?:your\s+)?application|"
    r"proceed\s*(?:to\s+application)?|"
    r"continue\s+to\s+application|"
    r"i['’]?m\s+interested|"
    r"submit\s+(?:your\s+)?resume|"
    r"create\s+application"
    r")$",
    re.I,
)

IGNORE_BUTTON_RE = re.compile(
    r"filter|already\s+applied|applied|save\s+job|bookmark|share|sign\s+out|log\s+out|cancel|back|close|cookie|privacy",
    re.I,
)


def _load_env() -> dict[str, str]:
    """Read key=value pairs from .env without needing external packages."""
    env = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_applied() -> set[str]:
    if APPLIED_LOG.exists():
        return set(json.loads(APPLIED_LOG.read_text()))
    return set()


def save_applied(url: str) -> None:
    applied = load_applied()
    applied.add(url)
    APPLIED_LOG.write_text(json.dumps(sorted(applied), indent=2))


def _normalize_q(text: str) -> str:
    text = text.lower().replace("*", " ")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def load_saved_answers() -> dict[str, str]:
    answers = {}
    if ANSWERS_FILE.exists():
        for line in ANSWERS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            q, a = line.split("=", 1)
            norm_q = _normalize_q(q)
            if norm_q and a.strip():
                answers[norm_q] = a.strip()
    return answers


def save_answer(question: str, answer: str, cache: dict[str, str]) -> None:
    norm_q = _normalize_q(question)
    if not norm_q or not answer.strip():
        return
    cache[norm_q] = answer.strip()
    clean_q = re.sub(r"\s+", " ", question.replace("=", " ").replace("\n", " ")).strip()
    with ANSWERS_FILE.open("a", encoding="utf-8") as f:
        f.write(f"{clean_q} = {answer.strip()}\n")


def find_saved_answer(label: str, saved_answers: dict[str, str]) -> str | None:
    norm = _normalize_q(label)
    if not norm:
        return None
    if norm in saved_answers:
        return saved_answers[norm]

    # Do not fuzzy-match date/month/year fields
    if any(t in norm.split() for t in ("year", "month", "date")):
        return None

    norm_words = set(norm.split())
    if not norm_words:
        return None

    best_ans = None
    best_score = 0.0
    for saved_q, ans in saved_answers.items():
        if len(saved_q) < 10:
            continue
        saved_words = set(saved_q.split())
        if not saved_words:
            continue
        overlap = len(norm_words & saved_words) / max(len(norm_words), len(saved_words))
        if overlap >= 0.65 and overlap > best_score:
            best_score = overlap
            best_ans = ans
    return best_ans


def _is_experience_too_high(job, max_years: int = MAX_REQUIRED_EXP_YEARS) -> tuple[bool, str]:
    """Return (True, reason) if the job's minimum required experience exceeds max_years."""
    text_parts = [
        str(getattr(job, "experience", "") or ""),
        str(getattr(job, "title", "") or ""),
        str(getattr(job, "url", "") or ""),
    ]
    combined = " ".join(text_parts).lower()

    patterns = [
        r"(\d+)\s*(?:-|\bto\b)\s*\d+\s*(?:yrs?|years?)",
        r"(\d+)\s*\+\s*(?:yrs?|years?)",
        r"(?:min(?:imum)?|at\s+least)\s*(\d+)\s*(?:yrs?|years?)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, combined):
            min_exp = int(m.group(1))
            if min_exp > max_years:
                return True, f"Requires {min_exp}+ years experience (limit is {max_years} yrs)"
    return False, ""


def _launch_context(p):
    return p.chromium.launch_persistent_context(
        user_data_dir=str(BOT_PROFILE_DIR),
        channel="chrome",
        headless=False,
        ignore_default_args=["--enable-automation"],
        args=["--disable-blink-features=AutomationControlled"],
        viewport={"width": 1280, "height": 850},
    )


def _ensure_live_page(p, context, page):
    """Guarantee a live Chrome context and single active tab before each job."""
    try:
        if context is not None:
            open_pages = [pg for pg in context.pages if not pg.is_closed()]
            if open_pages:
                keep = open_pages[0]
                for extra in open_pages[1:]:
                    try:
                        extra.close()
                    except Exception:
                        pass
                return context, keep
            return context, context.new_page()
    except Exception:
        pass

    print("    -> Chrome window was closed. Relaunching Chrome...")
    context = _launch_context(p)
    page = context.pages[0] if context.pages else context.new_page()
    return context, page


def _get_form_frame(page):
    for frame in page.frames:
        try:
            if frame.locator('input[type="email"], input[name*="first_name" i], input[type="file"], button:has-text("Submit"), button:has-text("Continue")').count() > 0:
                return frame
        except Exception:
            continue
    return page.main_frame


def _click_first_visible(target, selectors: list[str], timeout: int = 1500) -> bool:
    for sel in selectors:
        try:
            loc = target.locator(sel).first
            if loc.is_visible(timeout=timeout):
                loc.scroll_into_view_if_needed()
                loc.click(timeout=4000)
                return True
        except Exception:
            continue
    return False


def _dismiss_popups(page) -> bool:
    """Auto-dismiss popups/modals across main page and all iframes."""
    text_pattern = re.compile(
        r"^(?:"
        r"skip(?:\s+for\s+now|\s+this(?:\s+step)?|\s*&\s*continue)?|"
        r"not\s+now|"
        r"no,?\s*thanks|"
        r"maybe\s+later|"
        r"remind\s+me\s+later|"
        r"i['’]?ll\s+do\s+(?:this|it)\s+later|"
        r"continue\s+without.*|"
        r"dismiss|"
        r"accept\s+all|"
        r"reject\s+all|"
        r"got\s+it|"
        r"close"
        r")$",
        re.I,
    )

    modal_selectors = [
        '[role="dialog"] button:text-is("No")',
        '[role="dialog"] button:text-is("Skip")',
        '[class*="modal" i] button:text-is("No")',
        '[class*="modal" i] button:text-is("Skip")',
        '#onetrust-accept-btn-handler',
        '[role="dialog"] button[aria-label*="close" i]',
        '[class*="modal" i] button[aria-label*="close" i]',
        '[class*="popup" i] [class*="close" i]',
        'button.CloseButton',
        '[data-test="close-modal"]',
        '.crossIcon',
        '.naukri-modal-close',
    ]

    dismissed = False
    for frame in page.frames:
        for sel in modal_selectors:
            try:
                loc = frame.locator(sel).first
                if loc.is_visible(timeout=200):
                    try:
                        loc.click(force=True, timeout=2000)
                    except Exception:
                        loc.evaluate("el => el.click()")
                    print(f"    -> Dismissed popup ({sel})")
                    page.wait_for_timeout(400)
                    dismissed = True
            except Exception:
                continue

        try:
            clickables = frame.locator('button, a, [role="button"], span, div[tabindex]')
            count = min(clickables.count(), 150)
            for i in range(count):
                el = clickables.nth(i)
                try:
                    if not el.is_visible(timeout=100):
                        continue
                    txt = re.sub(r"\s+", " ", (el.inner_text(timeout=150) or "").strip())
                    if not txt or len(txt) > 35:
                        continue
                    if text_pattern.match(txt):
                        try:
                            el.click(force=True, timeout=2000)
                        except Exception:
                            el.evaluate("e => e.click()")
                        print(f"    -> Dismissed popup: '{txt}'")
                        page.wait_for_timeout(400)
                        dismissed = True
                        break
                except Exception:
                    continue
        except Exception:
            continue

    return dismissed


def _safe_click_radio(radio_el, container=None) -> bool:
    """Click a radio/checkbox via its visible <label> or parent so React state updates properly."""
    try:
        rid = radio_el.get_attribute("id")
        if rid and container is not None:
            lbl = container.locator(f'label[for="{rid}"]').first
            if lbl.count() > 0:
                lbl.scroll_into_view_if_needed()
                lbl.click(force=True, timeout=3000)
                if radio_el.is_checked():
                    return True
    except Exception:
        pass

    try:
        parent = radio_el.locator("xpath=..")
        parent.scroll_into_view_if_needed()
        parent.click(force=True, timeout=3000)
        if radio_el.is_checked():
            return True
    except Exception:
        pass

    try:
        rid = radio_el.get_attribute("id")
        if rid and container is not None:
            container.locator(f'label[for="{rid}"]').first.evaluate("el => el.click()")
            if radio_el.is_checked():
                return True
    except Exception:
        pass

    try:
        radio_el.evaluate("el => el.click()")
        return radio_el.is_checked()
    except Exception:
        return False


def _upload_resume(page, frame, resume_path: str) -> bool:
    abs_path = os.path.abspath(resume_path)

    for f in [frame] + [fr for fr in page.frames if fr != frame]:
        try:
            inputs = f.locator('input[type="file"]')
            for i in range(inputs.count()):
                try:
                    inputs.nth(i).set_input_files(abs_path, timeout=4000)
                    print("    -> Resume file attached. Waiting for upload/parsing to finish...")
                    page.wait_for_timeout(4500)
                    return True
                except Exception:
                    continue
        except Exception:
            continue

    for btn_sel in ['button:has-text("Attach")', 'button:has-text("Upload Resume")', 'button:has-text("Upload")']:
        try:
            btn = frame.locator(btn_sel).first
            if btn.is_visible(timeout=1000):
                with page.expect_file_chooser(timeout=4000) as fc_info:
                    btn.click()
                fc_info.value.set_files(abs_path)
                print("    -> Resume file attached via chooser. Waiting for upload/parsing to finish...")
                page.wait_for_timeout(4500)
                return True
        except Exception:
            continue

    return False


def _answer_from_profile(label: str, profile: dict) -> str | None:
    q = label.lower().strip()
    if not q:
        return None

    full_name = profile.get("name", "")
    parts = full_name.split()
    first_name = parts[0] if parts else ""
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    exp = str(profile.get("exp_years", "2"))

    if "preferred" in q and "name" in q:
        return first_name
    if "first name" in q or "given name" in q:
        return first_name
    if "last name" in q or "surname" in q or "family name" in q:
        return last_name
    if "full name" in q or q == "name" or "your name" in q:
        return full_name
    if "email" in q:
        return profile.get("email", "")
    if "phone" in q or "mobile" in q or "contact" in q:
        return profile.get("phone", "")
    if "linkedin" in q:
        return profile.get("linkedin", "") or None
    if "github" in q or "portfolio" in q or "website" in q or "url" in q:
        return profile.get("github", "") or None
    if "country" in q:
        return profile.get("country", "India")
    if "city" in q or "location" in q or "address" in q:
        return profile.get("location", "India")
    if "notice" in q:
        np = str(profile.get("notice_period", "30 days"))
        if "day" in q:
            m = re.search(r"\d+", np)
            return m.group(0) if m else "30"
        return np
    if "current" in q and any(k in q for k in ("ctc", "salary", "compensation", "pay", "package")):
        return str(profile.get("current_ctc", "400000"))
    if "expected" in q and any(k in q for k in ("ctc", "salary", "compensation", "pay", "package")):
        return str(profile.get("expected_ctc", "950000"))
    if "month" in q and ("experience" in q or "exp" in q):
        try:
            return str(int(float(exp) * 12))
        except Exception:
            return "24"
    if ("year" in q or "how many" in q) and ("experience" in q or "exp" in q):
        return exp
    if "skill" in q or "technolog" in q:
        skills = profile.get("skills") or []
        return ", ".join(skills[:12]) if skills else "DevOps, AWS, Kubernetes, Docker, Python"
    if "degree" in q or "education" in q or "qualification" in q:
        return "Bachelor"
    if "18 years" in q or "at least 18" in q:
        return "Yes"
    if "sponsor" in q or "visa" in q or "worked for" in q or "previously employed" in q:
        return "No"
    if "authorized" in q or "legally" in q or "relocat" in q or "commute" in q or "eligible" in q:
        return "Yes"
    if "hear about" in q or "how did you" in q or "source" in q:
        return "Company Website"
    if any(k in q for k in ("gender", "race", "ethnicity", "veteran", "disability", "hispanic", "pronoun")):
        return "Decline"

    exp_list = profile.get("experience") or []
    current_job = exp_list[0] if exp_list else {}
    if current_job:
        if any(k in q for k in ("current company", "company name", "employer", "organization")):
            return current_job.get("company")
        if any(k in q for k in ("current title", "job title", "designation", "current role")):
            return current_job.get("title")
        if "start" in q and "month" in q:
            return current_job.get("start_month")
        if "start" in q and "year" in q:
            return current_job.get("start_year")
        if "start date" in q or "from date" in q:
            return f"{current_job.get('start_month', '')} {current_job.get('start_year', '')}".strip()

    return None


def _get_field_label(frame, el) -> str:
    try:
        el_id = el.get_attribute("id")
        if el_id:
            lbl = frame.locator(f'label[for="{el_id}"]').first
            if lbl.count() > 0:
                txt = lbl.inner_text(timeout=400).strip()
                if txt:
                    return txt

        labelled_by = el.get_attribute("aria-labelledby")
        if labelled_by:
            parts = []
            for lid in labelled_by.split():
                lbl = frame.locator(f'#{lid}').first
                if lbl.count() > 0:
                    t = lbl.inner_text(timeout=300).strip()
                    if t:
                        parts.append(t)
            if parts:
                return " ".join(parts)

        parent_lbl = el.locator("xpath=ancestor::label[1]")
        if parent_lbl.count() > 0:
            txt = parent_lbl.inner_text(timeout=400).strip()
            if txt:
                return txt

        for attr in ("aria-label", "placeholder", "name", "id"):
            val = el.get_attribute(attr)
            if val and val.strip() and not val.strip().startswith("react-select-"):
                return val.strip()

        near_lbl = el.locator("xpath=ancestor::div[contains(@class,'field') or contains(@class,'select')][1]//label").first
        if near_lbl.count() > 0:
            txt = near_lbl.inner_text(timeout=400).strip()
            if txt:
                return txt

        parent_txt = el.locator("xpath=..").inner_text(timeout=400).strip()
        if parent_txt:
            return parent_txt[:150]
    except Exception:
        pass
    return ""


def _is_mandatory(el, label: str) -> bool:
    if "*" in label or "required" in label.lower():
        return True
    try:
        if el.get_attribute("required") is not None:
            return True
        if (el.get_attribute("aria-required") or "").lower() == "true":
            return True
        if (el.get_attribute("aria-invalid") or "").lower() == "true":
            return True
    except Exception:
        pass
    return False


def _prompt_user(label: str, mandatory: bool, options_preview: str = "") -> str:
    tag = "[REQUIRED]" if mandatory else "[optional]"
    opts = f" [{options_preview}]" if options_preview else ""
    hint = "(type 'skip' to force skip)" if mandatory else "(Enter to skip)"

    while True:
        ans = input(f"    [?] {tag} '{label}'{opts} {hint}: ").strip()
        if ans.lower() == "skip":
            return ""
        if ans:
            return ans
        if not mandatory:
            return ""
        print("        -> This field is mandatory! Please enter an answer (or type 'skip' to bypass).")


def _fill_input_element(page, frame, el, label: str, answer: str) -> None:
    role = (el.get_attribute("role") or "").lower()
    aria_auto = (el.get_attribute("aria-autocomplete") or "").lower()
    is_combo = (
        role == "combobox"
        or aria_auto in ("list", "both")
        or "country" in label.lower()
        or "location" in label.lower()
    )

    if is_combo:
        el.click(timeout=4000)
        el.fill("")
        search_text = "India" if ("country" in label.lower() and "india" in answer.lower()) else answer
        el.press_sequentially(search_text, delay=50)
        page.wait_for_timeout(1200)

        opts = frame.locator('[role="option"], [class*="option" i]')
        ans_lower = search_text.strip().lower()
        best_opt = None

        try:
            count = min(opts.count(), 25)
            for i in range(count):
                opt = opts.nth(i)
                if not opt.is_visible(timeout=200):
                    continue
                txt = (opt.inner_text(timeout=200) or "").strip().lower()
                if ans_lower == "india" and "+91" in txt:
                    best_opt = opt
                    break
                if txt == ans_lower or txt.startswith(ans_lower + " ") or txt.startswith(ans_lower + "(") or txt.startswith(ans_lower + "+"):
                    if "british indian" not in txt:
                        best_opt = opt
                        break

            if best_opt is None:
                for i in range(count):
                    opt = opts.nth(i)
                    if not opt.is_visible(timeout=200):
                        continue
                    txt = (opt.inner_text(timeout=200) or "").strip().lower()
                    if ans_lower == "india" and "british" in txt:
                        continue
                    best_opt = opt
                    break

            if best_opt is not None:
                best_opt.scroll_into_view_if_needed()
                best_opt.click(timeout=3000)
                return
        except Exception:
            pass

        el.press("ArrowDown")
        page.wait_for_timeout(200)
        el.press("Enter")
    else:
        el.click(timeout=4000)
        el.fill("")
        el.fill(answer)


def _fill_work_experience(page, frame, profile: dict) -> int:
    exp_list = profile.get("experience") or []
    if not exp_list:
        return 0

    if frame.locator('input[name*="company" i], input[id*="company" i], input[aria-label*="Company" i]').count() == 0:
        return 0

    filled = 0
    for idx, job in enumerate(exp_list):
        if idx > 0:
            added = _click_first_visible(frame, [
                'button:has-text("Add Experience")',
                'button:has-text("Add Work Experience")',
                'button:has-text("Add another")',
                'button:has-text("Add Employment")',
                'a:has-text("Add another")',
            ], timeout=1500)
            if not added:
                break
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

        _fill_nth('input[name*="company" i], input[id*="company" i], input[aria-label*="Company" i]', job.get("company", ""))
        _fill_nth('input[name*="title" i], input[id*="title" i], input[aria-label*="Title" i]', job.get("title", ""))

        _fill_nth('input[name*="start_month" i], input[aria-label*="Start" i][aria-label*="Month" i]', job.get("start_month", ""))
        _fill_nth('input[name*="start_year" i], input[aria-label*="Start" i][aria-label*="Year" i]', job.get("start_year", ""))
        start_combined = f"{job.get('start_month', '')} {job.get('start_year', '')}".strip()
        _fill_nth(
            'input[name*="start_date" i]:not([name*="year" i]):not([name*="month" i]), '
            'input[aria-label*="Start Date" i]:not([aria-label*="Year" i]):not([aria-label*="Month" i])',
            start_combined,
        )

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
            _fill_nth('input[name*="end_month" i], input[aria-label*="End" i][aria-label*="Month" i]', job.get("end_month", ""))
            _fill_nth('input[name*="end_year" i], input[aria-label*="End" i][aria-label*="Year" i]', job.get("end_year", ""))
            end_combined = f"{job.get('end_month', '')} {job.get('end_year', '')}".strip()
            _fill_nth(
                'input[name*="end_date" i]:not([name*="year" i]):not([name*="month" i]), '
                'input[aria-label*="End Date" i]:not([aria-label*="Year" i]):not([aria-label*="Month" i])',
                end_combined,
            )

    return filled


def _handle_radios(frame, profile: dict, saved_answers: dict[str, str], ask_missing: bool = False) -> int:
    filled = 0
    radios = frame.locator('input[type="radio"]')
    seen_names = set()

    for i in range(radios.count()):
        r = radios.nth(i)
        try:
            name = r.get_attribute("name")
            if not name or name in seen_names:
                continue
            seen_names.add(name)

            group = frame.locator(f'input[type="radio"][name="{name}"]')
            if any(group.nth(j).is_checked() for j in range(group.count())):
                continue

            q_label = ""
            try:
                legend = r.locator("xpath=ancestor::fieldset[1]//legend").first
                if legend.count() > 0:
                    q_label = legend.inner_text(timeout=400).strip()
            except Exception:
                pass
            if not q_label:
                q_label = name

            options = []
            for j in range(group.count()):
                opt_lbl = _get_field_label(frame, group.nth(j)) or (group.nth(j).get_attribute("value") or "")
                options.append((group.nth(j), opt_lbl))

            answer = find_saved_answer(q_label, saved_answers) or _answer_from_profile(q_label, profile)
            if not answer and ask_missing:
                if not _is_mandatory(r, q_label):
                    continue
                opts_str = ", ".join(lbl for _, lbl in options if lbl)
                user_ans = _prompt_user(q_label, True, opts_str)
                if user_ans:
                    save_answer(q_label, user_ans, saved_answers)
                    answer = user_ans

            if answer:
                for radio_el, opt_lbl in options:
                    if answer.lower() in opt_lbl.lower():
                        _safe_click_radio(radio_el, frame)
                        filled += 1
                        break
        except Exception:
            continue

    return filled


def _handle_checkboxes(frame, profile: dict, saved_answers: dict[str, str], ask_missing: bool = False) -> int:
    checked_count = 0
    exp_list = profile.get("experience") or []
    is_currently_working = bool(exp_list and exp_list[0].get("is_current"))

    auto_tick_keywords = (
        "privacy", "policy", "terms", "consent", "agree",
        "acknowledge", "certify", "confirm", "gdpr", "data",
    )
    if is_currently_working:
        auto_tick_keywords += ("currently work", "current role", "currently employed", "present")

    checkboxes = frame.locator('input[type="checkbox"]')
    for i in range(checkboxes.count()):
        cb = checkboxes.nth(i)
        try:
            if not cb.is_visible(timeout=300):
                continue
            if cb.is_checked():
                continue

            label = _get_field_label(frame, cb) or f"Checkbox #{i + 1}"
            q_lower = label.lower()

            saved = find_saved_answer(label, saved_answers)
            if saved is not None:
                if saved.lower() in ("y", "yes", "true", "1", "check"):
                    cb.check(force=True)
                    checked_count += 1
                continue

            if any(kw in q_lower for kw in auto_tick_keywords):
                cb.check(force=True)
                checked_count += 1
                continue

            if ask_missing:
                mandatory = _is_mandatory(cb, label)
                if not mandatory:
                    continue
                ans = input(f"    [?] [REQUIRED CHECKBOX] Tick '{label}'? (y/n) [y]: ").strip().lower()
                if ans in ("", "y", "yes"):
                    cb.check(force=True)
                    save_answer(label, "yes", saved_answers)
                    checked_count += 1
                else:
                    save_answer(label, "no", saved_answers)
        except Exception:
            continue

    return checked_count


def fill_all_questions(page, frame, profile: dict, saved_answers: dict[str, str], ask_missing: bool = False, force_ask_empty: bool = False) -> int:
    filled_count = 0
    exp_list = profile.get("experience") or []
    skip_end_date = bool(exp_list and exp_list[0].get("is_current"))

    fields = frame.locator(
        'input:not([type="hidden"]):not([type="file"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]):not([type="radio"]), textarea'
    )
    for i in range(fields.count()):
        el = fields.nth(i)
        try:
            if not el.is_visible(timeout=300):
                continue
            current_val = (el.input_value(timeout=300) or "").strip()
            is_invalid = (el.get_attribute("aria-invalid") or "").lower() == "true"

            if not current_val and (el.get_attribute("role") or "").lower() == "combobox":
                try:
                    has_selected = el.locator(
                        "xpath=ancestor::div[contains(@class,'control') or contains(@class,'select')][1]//*[contains(@class,'singleValue') or contains(@class,'multiValue')]"
                    ).count() > 0
                    if has_selected and not is_invalid:
                        continue
                except Exception:
                    pass

            if current_val and not is_invalid:
                continue

            label = _get_field_label(frame, el)
            if not label:
                continue

            if skip_end_date and any(k in label.lower() for k in ("end date", "end month", "end year", "to date", "date to")):
                continue

            answer = find_saved_answer(label, saved_answers) or _answer_from_profile(label, profile)

            if ask_missing and (not answer or is_invalid or force_ask_empty):
                mandatory = _is_mandatory(el, label)
                if not mandatory and not is_invalid:
                    continue
                user_ans = _prompt_user(label, mandatory)
                if user_ans:
                    save_answer(label, user_ans, saved_answers)
                    answer = user_ans
                else:
                    answer = None

            if answer:
                _fill_input_element(page, frame, el, label, answer)
                filled_count += 1
        except Exception:
            continue

    selects = frame.locator("select")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            if not sel.is_visible(timeout=300):
                continue
            current_val = (sel.input_value(timeout=300) or "").strip()
            is_invalid = (sel.get_attribute("aria-invalid") or "").lower() == "true"
            if current_val and not is_invalid:
                continue

            label = _get_field_label(frame, sel)
            if not label:
                continue

            if skip_end_date and any(k in label.lower() for k in ("end date", "end month", "end year", "to date", "date to")):
                continue

            options = [o.strip() for o in sel.locator("option").all_inner_texts() if o.strip()]
            answer = find_saved_answer(label, saved_answers) or _answer_from_profile(label, profile)

            if ask_missing and (not answer or is_invalid or force_ask_empty):
                mandatory = _is_mandatory(sel, label)
                if not mandatory and not is_invalid:
                    continue
                user_ans = _prompt_user(label, mandatory, ", ".join(options[:8]))
                if user_ans:
                    save_answer(label, user_ans, saved_answers)
                    answer = user_ans
                else:
                    answer = None

            if answer:
                for opt in options:
                    if answer.lower() in opt.lower():
                        sel.select_option(label=opt)
                        filled_count += 1
                        break
        except Exception:
            continue

    filled_count += _handle_radios(frame, profile, saved_answers, ask_missing=ask_missing)
    filled_count += _handle_checkboxes(frame, profile, saved_answers, ask_missing=ask_missing)

    return filled_count


def _get_validation_errors(frame) -> list[str]:
    errors = []
    for sel in [
        '[aria-invalid="true"]',
        '[role="alert"]',
        '[class*="error" i]:not(script):not(style)',
    ]:
        try:
            locs = frame.locator(sel)
            for i in range(min(locs.count(), 5)):
                if locs.nth(i).is_visible(timeout=200):
                    txt = locs.nth(i).inner_text(timeout=200).strip()
                    if txt and len(txt) < 120 and txt not in errors:
                        errors.append(txt)
        except Exception:
            continue
    return errors


def _submit_and_verify(page, frame) -> tuple[bool, str, bool]:
    submit_selectors = [
        'button:has-text("Submit your application")',
        'button:has-text("Submit Application")',
        'button:has-text("Submit application")',
        'button[type="submit"]:has-text("Submit")',
        'button[data-testid*="submit" i]',
        'input[type="submit"][value*="Submit" i]',
        'button[type="submit"]:has-text("Apply")',
    ]

    url_before = page.url
    clicked_sel = None
    clicked_target = frame
    targets = [frame] if frame == page.main_frame else [frame, page.main_frame]

    for tgt in targets:
        for sel in submit_selectors:
            try:
                btn = tgt.locator(sel).first
                if btn.is_visible(timeout=1500) and not btn.is_disabled():
                    btn.scroll_into_view_if_needed()
                    btn.click(timeout=4000)
                    clicked_sel = sel
                    clicked_target = tgt
                    break
            except Exception:
                continue
        if clicked_sel:
            break

    if not clicked_sel:
        return False, "Submit/Apply button was not found on page", False

    page.wait_for_timeout(3500)
    _dismiss_popups(page)

    errs = _get_validation_errors(frame)
    if errs:
        return False, f"Validation errors on page: {' | '.join(errs[:3])}", True

    if page.url != url_before:
        return True, f"Application submitted (redirected to {page.url})", False

    try:
        still_visible = clicked_target.locator(clicked_sel).first.is_visible(timeout=1000)
    except Exception:
        still_visible = False

    if not still_visible:
        return True, "Application submitted (form closed/confirmed)", False

    return False, "Submit button is still visible (likely CAPTCHA or custom widget)", False


def _naukri_login_with_google(context, page, email: str) -> bool:
    env = _load_env()
    google_email = env.get("GOOGLE_EMAIL") or email or "tanishgaur100@gmail.com"
    google_password = env.get("GOOGLE_PASSWORD") or os.environ.get("GOOGLE_PASSWORD", "")

    print(f"    -> Naukri requires login. Clicking 'Login to apply' -> 'Continue with Google' ({google_email})...")
    _click_first_visible(page, [
        'button:has-text("Login to apply")',
        'a:has-text("Login")',
        '#login_Layer',
    ], timeout=2500)
    page.wait_for_timeout(2000)

    google_selectors = [
        'button:has-text("Continue with Google")',
        'button:has-text("Sign in with Google")',
        'span:has-text("Continue with Google")',
        'span:has-text("Sign in with Google")',
        '.google-text',
        '[class*="google" i]',
    ]

    popup = None
    for sel in google_selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1500):
                try:
                    with context.expect_page(timeout=6000) as popup_info:
                        btn.click()
                    popup = popup_info.value
                except Exception:
                    pass
                break
        except Exception:
            continue

    if popup:
        try:
            popup.wait_for_load_state("domcontentloaded", timeout=15000)
            popup.wait_for_timeout(2000)

            acct = popup.locator(f'text="{google_email}"').first
            if acct.is_visible(timeout=2500):
                acct.click()
                popup.wait_for_timeout(2500)
            else:
                email_input = popup.locator('input[type="email"]').first
                if email_input.is_visible(timeout=3000):
                    email_input.fill(google_email)
                    popup.locator('#identifierNext, button:has-text("Next")').first.click()
                    popup.wait_for_timeout(3000)

            if not popup.is_closed() and google_password:
                pwd_input = popup.locator('input[type="password"]').first
                try:
                    if pwd_input.is_visible(timeout=5000):
                        pwd_input.fill(google_password)
                        popup.locator('#passwordNext, button:has-text("Next")').first.click()
                        print("    -> Entered Google password from .env. Waiting for sign-in to complete...")
                        popup.wait_for_timeout(3000)
                except Exception:
                    pass
            elif not google_password:
                print("    -> GOOGLE_PASSWORD not set in .env. Please enter password in Chrome.")

            for _ in range(45):
                if popup.is_closed():
                    break
                page.wait_for_timeout(2000)
        except Exception as e:
            print(f"    -> Google Sign-In note: {e}")

    page.wait_for_timeout(3000)
    return not page.locator('button:has-text("Login to apply")').first.is_visible(timeout=1500)


def _is_naukri_already_applied(page) -> bool:
    applied_selectors = [
        '#already-applied',
        '.already-applied',
        'button:text-is("Applied")',
        'span:text-is("Applied")',
        'text=/already applied|applied on|you have successfully applied|successfully applied|application sent/i',
    ]
    for sel in applied_selectors:
        try:
            if page.locator(sel).first.is_visible(timeout=500):
                return True
        except Exception:
            continue
    return False


def _find_naukri_question_drawer(page):
    drawer_selectors = [
        '.chatbot_Drawer',
        '[class*="chatbot_Drawer" i]',
        '[class*="chatbot" i]',
        '[class*="drawer" i]:has(.botMsg, [contenteditable="true"], input[type="radio"], input[type="checkbox"], button:has-text("Save"))',
        '[class*="questionnaire" i]',
        '[role="dialog"]:has(input, textarea, [contenteditable="true"], button:has-text("Save"))',
        'div:has(.sendMsg)',
    ]
    for frame in page.frames:
        for sel in drawer_selectors:
            try:
                loc = frame.locator(sel).first
                if loc.is_visible(timeout=400):
                    return loc
            except Exception:
                continue
    return None


def _extract_naukri_bot_question(drawer, option_labels: list[str]) -> str:
    try:
        for sel in ['.botMsg', '[class*="botMsg" i]', '[class*="botItem" i]', 'li.botItem', '[class*="bot-message" i]', '[class*="question" i]']:
            msgs = drawer.locator(sel)
            cnt = msgs.count()
            if cnt > 0:
                for idx in range(cnt - 1, -1, -1):
                    txt = msgs.nth(idx).inner_text(timeout=400).strip()
                    if txt and len(txt) > 3:
                        return txt

        ignore = {lbl.lower().strip() for lbl in option_labels} | {"save", "send", "submit", "skip", "close", "type message"}
        texts = drawer.evaluate("""(el) => {
            const nodes = el.querySelectorAll('li, p, span, div, label');
            const out = [];
            for (const n of nodes) {
                if (n.children.length === 0) {
                    const t = (n.innerText || '').trim();
                    if (t.length > 4) out.push(t);
                }
            }
            return out;
        }""")
        for t in reversed(texts):
            if t.lower().strip() not in ignore:
                return t
    except Exception:
        pass
    return ""


def _click_naukri_save(active_drawer) -> bool:
    """Click Naukri's Save / Send / Submit button in the chatbot drawer."""
    clicked = _click_first_visible(active_drawer, [
        '.sendMsg',
        'div.sendMsg',
        'button:has-text("Save")',
        'button:has-text("Send")',
        'button:has-text("Submit")',
    ], timeout=2000)
    if not clicked:
        try:
            active_drawer.locator('.sendMsg, div.sendMsg, button:has-text("Save")').first.evaluate("el => el.click()")
            clicked = True
        except Exception:
            pass
    return clicked


def _handle_naukri_chatbot(page, drawer, profile: dict, saved_answers: dict[str, str]) -> tuple[bool, str]:
    print("    -> Naukri screening questions detected! Reading questions...")
    empty_ticks = 0

    for _ in range(25):
        page.wait_for_timeout(1500)

        if _is_naukri_already_applied(page):
            return True, "Confirmed: Applied on Naukri (chatbot completed)"

        active_drawer = _find_naukri_question_drawer(page) or drawer
        try:
            if not active_drawer.is_visible(timeout=1000):
                break
        except Exception:
            break

        # 1. Collect radio options
        radios = active_drawer.locator('input[type="radio"]')
        options = []
        for i in range(radios.count()):
            r = radios.nth(i)
            try:
                if r.is_disabled():
                    continue
                lbl = ""
                rid = r.get_attribute("id")
                if rid:
                    lbl_loc = active_drawer.locator(f'label[for="{rid}"]').first
                    if lbl_loc.count() > 0:
                        lbl = lbl_loc.inner_text(timeout=300).strip()
                if not lbl:
                    lbl = r.locator("xpath=..").inner_text(timeout=300).strip()
                if lbl:
                    options.append((r, lbl))
            except Exception:
                continue

        # 2. Collect checkbox options
        checkboxes = active_drawer.locator('input[type="checkbox"]')
        cb_options = []
        for i in range(checkboxes.count()):
            cb = checkboxes.nth(i)
            try:
                if cb.is_disabled():
                    continue
                lbl = ""
                cid = cb.get_attribute("id")
                if cid:
                    lbl_loc = active_drawer.locator(f'label[for="{cid}"]').first
                    if lbl_loc.count() > 0:
                        lbl = lbl_loc.inner_text(timeout=300).strip()
                if not lbl:
                    lbl = cb.locator("xpath=..").inner_text(timeout=300).strip()
                if lbl:
                    cb_options.append((cb, lbl))
            except Exception:
                continue

        # 3. Collect custom clickable chip/option elements (if no native radios/checkboxes found)
        chip_options = []
        if not options and not cb_options:
            chips = active_drawer.locator(
                '[role="checkbox"], [role="radio"], [class*="chip" i], [class*="multicheck" i] label, [class*="option" i]'
            )
            seen_chip_txt = set()
            ignore_chips = {"save", "send", "submit", "skip", "close", "type message", "clear"}
            for i in range(min(chips.count(), 30)):
                ch = chips.nth(i)
                try:
                    if not ch.is_visible(timeout=150):
                        continue
                    txt = (ch.inner_text(timeout=200) or "").strip()
                    if not txt or len(txt) > 60 or txt.lower() in ignore_chips or txt.lower() in seen_chip_txt:
                        continue
                    seen_chip_txt.add(txt.lower())
                    chip_options.append((ch, txt))
                except Exception:
                    continue

        # 4. Find visible text/number/contenteditable input
        text_input = None
        all_inputs = active_drawer.locator(
            '.textArea[contenteditable="true"], div[contenteditable="true"], input[type="text"], input[type="number"], textarea'
        )
        for i in range(all_inputs.count()):
            cand = all_inputs.nth(i)
            try:
                if cand.is_visible(timeout=250):
                    text_input = cand
                    break
            except Exception:
                continue

        if not options and not cb_options and not chip_options and text_input is None:
            empty_ticks += 1
            if empty_ticks >= 3:
                break
            continue

        empty_ticks = 0
        all_opt_labels = [lbl for _, lbl in options] + [lbl for _, lbl in cb_options] + [lbl for _, lbl in chip_options]
        question = _extract_naukri_bot_question(active_drawer, all_opt_labels)
        display_q = question or "Naukri screening question (check Chrome)"
        print(f"\n    [Naukri Question] {display_q}")

        # Case A: Radio buttons -> Always ask user in CMD
        if options:
            for idx_opt, (_, lbl) in enumerate(options, 1):
                print(f"       {idx_opt}. {lbl}")

            chosen_el, chosen_lbl = None, ""
            while True:
                pick = input("    [?] Select radio option number (or 'skip'): ").strip()
                if pick.lower() == "skip":
                    break
                if pick.isdigit() and 1 <= int(pick) <= len(options):
                    chosen_el, chosen_lbl = options[int(pick) - 1]
                    break
                for r_el, lbl in options:
                    if pick.lower() in lbl.lower():
                        chosen_el, chosen_lbl = r_el, lbl
                        break
                if chosen_el:
                    break
                print("        -> Invalid choice. Enter the option number.")

            if chosen_el:
                _safe_click_radio(chosen_el, active_drawer)
                page.wait_for_timeout(600)
                _click_naukri_save(active_drawer)
                page.wait_for_timeout(1200)
                continue

        # Case B: Checkboxes -> Always ask user in CMD
        if cb_options:
            for idx_opt, (_, lbl) in enumerate(cb_options, 1):
                print(f"       {idx_opt}. {lbl}")

            while True:
                picks = input("    [?] Select checkbox number(s) separated by comma (e.g. 1,2) or 'skip': ").strip()
                if picks.lower() == "skip":
                    break
                selected_any = False
                for tok in picks.split(","):
                    tok = tok.strip()
                    if tok.isdigit() and 1 <= int(tok) <= len(cb_options):
                        _safe_click_radio(cb_options[int(tok) - 1][0], active_drawer)
                        selected_any = True
                if selected_any:
                    page.wait_for_timeout(600)
                    _click_naukri_save(active_drawer)
                    page.wait_for_timeout(1200)
                    break
                print("        -> Invalid choice. Enter option number(s) like 1 or 1,2.")
            continue

        # Case C: Custom clickable chips/options -> Always ask user in CMD
        if chip_options:
            for idx_opt, (_, lbl) in enumerate(chip_options, 1):
                print(f"       {idx_opt}. {lbl}")

            while True:
                picks = input("    [?] Select option number(s) separated by comma (e.g. 1 or 1,2) or 'skip': ").strip()
                if picks.lower() == "skip":
                    break
                selected_any = False
                for tok in picks.split(","):
                    tok = tok.strip()
                    if tok.isdigit() and 1 <= int(tok) <= len(chip_options):
                        el = chip_options[int(tok) - 1][0]
                        try:
                            el.scroll_into_view_if_needed()
                            el.click(force=True, timeout=3000)
                        except Exception:
                            el.evaluate("e => e.click()")
                        selected_any = True
                if selected_any:
                    page.wait_for_timeout(600)
                    _click_naukri_save(active_drawer)
                    page.wait_for_timeout(1200)
                    break
                print("        -> Invalid choice. Enter option number(s) like 1 or 1,2.")
            continue

        # Case D: Text / Number / Contenteditable input
        if text_input is not None:
            answer = (find_saved_answer(question, saved_answers) or _answer_from_profile(question, profile)) if question else None
            if answer:
                print(f"    -> Auto-answering from saved/profile: '{answer}'")
            else:
                answer = _prompt_user(display_q, True)
                if answer and question:
                    save_answer(question, answer, saved_answers)

            if answer:
                text_input.click(timeout=3000)
                try:
                    text_input.fill(answer)
                except Exception:
                    text_input.press_sequentially(answer, delay=30)

                if not _click_naukri_save(active_drawer):
                    text_input.press("Enter")
                continue

        break

    for _ in range(4):
        page.wait_for_timeout(1000)
        if _is_naukri_already_applied(page):
            return True, "Confirmed: Applied on Naukri (chatbot completed)"

    return False, "Naukri chatbot closed, but 'Applied' confirmation was NOT detected"


def apply_naukri(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str]) -> tuple[bool, str]:
    try:
        page.wait_for_selector(
            '#apply-button, #already-applied, button:has-text("Apply"), button:text-is("Applied"), button:has-text("Login to apply"), text=/already applied|expired/i',
            timeout=8000,
        )
    except Exception:
        page.wait_for_timeout(3000)

    _dismiss_popups(page)

    if _is_naukri_already_applied(page):
        return True, "Already applied on Naukri (auto-skipped)"

    if page.locator('text=/job you are looking for is expired|no longer accepting|job expired/i').first.is_visible(timeout=800):
        return True, "Naukri job listing expired (auto-skipped)"

    if page.locator('button:has-text("Login to apply")').first.is_visible(timeout=1500):
        logged_in = _naukri_login_with_google(context, page, profile.get("email", "tanishgaur100@gmail.com"))
        if not logged_in:
            return False, "Google Sign-In on Naukri did not complete"
        if _is_naukri_already_applied(page):
            return True, "Already applied on Naukri (auto-skipped)"

    pages_before = len(context.pages)

    if page.locator('button:has-text("Apply on company site")').first.is_visible(timeout=1500):
        print("    -> Clicking 'Apply on company site'...")
        page.locator('button:has-text("Apply on company site")').first.click()
        page.wait_for_timeout(3000)
        if len(context.pages) > pages_before:
            new_tab = context.pages[-1]
            new_tab.wait_for_load_state("domcontentloaded", timeout=20000)
            return apply_ats(context, new_tab, profile, resume_path, saved_answers)

    clicked = _click_first_visible(page, [
        "#apply-button",
        'button.apply-button',
        'button[id*="apply" i]',
        'button:text-is("Apply")',
    ], timeout=3000)

    if not clicked:
        return False, "Could not find or click Naukri Apply button"

    for _ in range(10):
        page.wait_for_timeout(1000)

        if len(context.pages) > pages_before:
            new_tab = context.pages[-1]
            new_tab.wait_for_load_state("domcontentloaded", timeout=20000)
            return apply_ats(context, new_tab, profile, resume_path, saved_answers)

        drawer = _find_naukri_question_drawer(page)
        if drawer is not None:
            return _handle_naukri_chatbot(page, drawer, profile, saved_answers)

        if _is_naukri_already_applied(page):
            return True, "Confirmed: Applied automatically on Naukri"

    return False, "Clicked Apply on Naukri, but no confirmation or question drawer appeared"


def apply_glassdoor(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str]) -> tuple[bool, str]:
    """Handle Glassdoor Easy Apply (Indeed SmartApply) and 'Apply on employer site' redirects."""
    page.wait_for_timeout(2000)
    _dismiss_popups(page)

    apply_selectors = [
        '[data-test="applyButton"]',
        '[data-test="easy-apply-button"]',
        'button:has-text("Easy Apply")',
        'a:has-text("Easy Apply")',
        'button:has-text("Apply on employer site")',
        'a:has-text("Apply on employer site")',
        'button:has-text("Apply Now")',
        'a:has-text("Apply Now")',
        'button:has-text("Apply")',
    ]

    try:
        page.wait_for_selector(", ".join(apply_selectors), timeout=8000)
    except Exception:
        page.wait_for_timeout(2500)

    if page.locator('text=/already applied|you applied|application submitted/i').first.is_visible(timeout=800):
        return True, "Already applied on Glassdoor (auto-skipped)"

    if page.locator('text=/job is no longer available|expired|not accepting applications/i').first.is_visible(timeout=800):
        return True, "Glassdoor job expired (auto-skipped)"

    btn = None
    btn_text = ""
    for sel in apply_selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1200):
                btn = loc
                btn_text = (loc.inner_text(timeout=400) or "").strip()
                break
        except Exception:
            continue

    if btn is None:
        return False, "Could not find Glassdoor Apply button (may be expired or login-walled)"

    print(f"    -> Clicking Glassdoor button: '{btn_text}'")
    pages_before = set(context.pages)
    url_before = page.url

    target_page = None
    try:
        with context.expect_page(timeout=8000) as new_page_info:
            btn.scroll_into_view_if_needed()
            btn.click(timeout=4000)
        target_page = new_page_info.value
    except Exception:
        new_tabs = [pg for pg in context.pages if pg not in pages_before and not pg.is_closed()]
        target_page = new_tabs[-1] if new_tabs else page

    for _ in range(15):
        if target_page.is_closed():
            open_tabs = [pg for pg in context.pages if not pg.is_closed()]
            if not open_tabs:
                return False, "Glassdoor tab closed unexpectedly"
            target_page = open_tabs[-1]

        cur_url = (target_page.url or "").lower()
        is_tracking = (
            not cur_url.startswith("http")
            or ("glassdoor." in cur_url and "/partner/" in cur_url)
            or (cur_url == url_before.lower() and "easy apply" not in btn_text.lower())
        )
        if not is_tracking and cur_url != "about:blank":
            break
        target_page.wait_for_timeout(1000)

    cur_url = (target_page.url or "").lower()
    if not cur_url.startswith("http") or "glassdoor." in cur_url:
        for pg in reversed(context.pages):
            if pg.is_closed():
                continue
            u = (pg.url or "").lower()
            if u.startswith("http") and "glassdoor." not in u:
                target_page = pg
                break

    try:
        target_page.bring_to_front()
        target_page.wait_for_load_state("domcontentloaded", timeout=15000)
        target_page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass

    target_page.wait_for_timeout(2000)
    _dismiss_popups(target_page)
    final_url = target_page.url or ""
    print(f"    -> Glassdoor opened: {final_url}")

    if not final_url.lower().startswith("http"):
        return False, f"Glassdoor tab stayed on {final_url}"

    is_smartapply = any(d in final_url.lower() for d in ("smartapply.indeed.com", "indeed.com/apply"))
    return apply_ats(
        context,
        target_page,
        profile,
        resume_path,
        saved_answers,
        skip_initial_apply_click=is_smartapply,
    )


def _indeed_login_with_google(context, page, email: str = "tanishgaur100@gmail.com") -> bool:
    """Sign in to Indeed using 'Continue with Google'."""
    env = _load_env()
    google_email = env.get("GOOGLE_EMAIL") or email or "tanishgaur100@gmail.com"
    google_password = env.get("GOOGLE_PASSWORD") or os.environ.get("GOOGLE_PASSWORD", "")

    print(f"    -> Indeed requires login. Signing in with Google ({google_email})...")

    if "secure.indeed.com" not in (page.url or "").lower():
        _click_first_visible(page, [
            'a:has-text("Sign in")',
            'button:has-text("Sign in")',
            '[data-gnav-element-name="SignIn"]',
        ], timeout=2500)
        page.wait_for_timeout(2000)

    google_selectors = [
        '#login-google-button',
        'button:has-text("Continue with Google")',
        'button:has-text("Sign in with Google")',
        'span:has-text("Continue with Google")',
    ]

    popup = None
    for sel in google_selectors:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=2000):
                try:
                    with context.expect_page(timeout=6000) as popup_info:
                        btn.click()
                    popup = popup_info.value
                except Exception:
                    btn.click()
                break
        except Exception:
            continue

    target = popup or page
    try:
        target.wait_for_load_state("domcontentloaded", timeout=15000)
        target.wait_for_timeout(2000)

        acct = target.locator(f'text="{google_email}"').first
        if acct.is_visible(timeout=2500):
            acct.click()
            target.wait_for_timeout(2500)
        else:
            email_input = target.locator('input[type="email"]').first
            if email_input.is_visible(timeout=3000):
                email_input.fill(google_email)
                target.locator('#identifierNext, button:has-text("Next")').first.click()
                target.wait_for_timeout(3000)

        if not target.is_closed() and google_password:
            pwd_input = target.locator('input[type="password"]').first
            try:
                if pwd_input.is_visible(timeout=5000):
                    pwd_input.fill(google_password)
                    target.locator('#passwordNext, button:has-text("Next")').first.click()
                    print("    -> Entered Google password from .env. Waiting for sign-in...")
                    target.wait_for_timeout(3000)
            except Exception:
                pass
        elif not google_password:
            print("    -> GOOGLE_PASSWORD not set in .env. Complete sign-in in Chrome if prompted.")

        if popup:
            for _ in range(45):
                if popup.is_closed():
                    break
                page.wait_for_timeout(2000)
    except Exception as e:
        print(f"    -> Indeed Google Sign-In note: {e}")

    page.wait_for_timeout(3000)
    return "secure.indeed.com" not in (page.url or "").lower()


def apply_indeed(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str]) -> tuple[bool, str]:
    """Handle Indeed Apply (SmartApply) and 'Apply on company site' redirects."""
    page.wait_for_timeout(2000)
    _dismiss_popups(page)

    if page.locator('text=/verify you are human|just a moment|cloudflare/i').first.is_visible(timeout=800):
        input("    [!] Indeed verification detected in Chrome. Complete it and press Enter...")
        page.wait_for_timeout(2000)

    if "secure.indeed.com" in (page.url or "").lower():
        if not _indeed_login_with_google(context, page, profile.get("email", "tanishgaur100@gmail.com")):
            return False, "Google Sign-In on Indeed did not complete"

    if page.locator('text=/you have applied|already applied|application submitted/i').first.is_visible(timeout=800):
        return True, "Already applied on Indeed (auto-skipped)"

    if page.locator('text=/this job has expired|no longer accepting applications/i').first.is_visible(timeout=800):
        return True, "Indeed job expired (auto-skipped)"

    apply_selectors = [
        '#indeedApplyButton',
        'button[id*="indeedApply" i]',
        'button:has-text("Apply now")',
        'a:has-text("Apply now")',
        'button:has-text("Apply on company site")',
        'a:has-text("Apply on company site")',
        '[data-testid="indeedApplyButton-test"]',
    ]

    try:
        page.wait_for_selector(", ".join(apply_selectors), timeout=8000)
    except Exception:
        page.wait_for_timeout(2000)

    btn = None
    btn_text = ""
    for sel in apply_selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1200):
                btn = loc
                btn_text = (loc.inner_text(timeout=400) or "").strip()
                break
        except Exception:
            continue

    if btn is None:
        return False, "Could not find Indeed Apply button (may be expired or require verification)"

    print(f"    -> Clicking Indeed button: '{btn_text}'")
    pages_before = set(context.pages)

    target_page = None
    try:
        with context.expect_page(timeout=8000) as new_page_info:
            btn.scroll_into_view_if_needed()
            btn.click(timeout=4000)
        target_page = new_page_info.value
    except Exception:
        new_tabs = [pg for pg in context.pages if pg not in pages_before and not pg.is_closed()]
        target_page = new_tabs[-1] if new_tabs else page

    try:
        target_page.bring_to_front()
        target_page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass

    target_page.wait_for_timeout(2500)

    if "secure.indeed.com" in (target_page.url or "").lower():
        if not _indeed_login_with_google(context, target_page, profile.get("email", "tanishgaur100@gmail.com")):
            return False, "Google Sign-In on Indeed did not complete"
        target_page.wait_for_timeout(2500)

    _dismiss_popups(target_page)
    final_url = target_page.url or ""
    print(f"    -> Indeed opened: {final_url}")

    is_smartapply = any(d in final_url.lower() for d in ("smartapply.indeed.com", "indeed.com/apply"))
    return apply_ats(
        context,
        target_page,
        profile,
        resume_path,
        saved_answers,
        skip_initial_apply_click=is_smartapply,
    )


def search_indeed_jobs(query: str = "DevOps Engineer", location: str = "India", max_jobs: int = 20) -> list:
    """Search Indeed India using the persistent Chrome profile and return a list of job objects."""
    from types import SimpleNamespace
    from urllib.parse import quote_plus

    BOT_PROFILE_DIR.mkdir(exist_ok=True)
    jobs = []
    search_url = f"https://in.indeed.com/jobs?q={quote_plus(query)}&l={quote_plus(location)}&fromage=7"

    with sync_playwright() as p:
        context = _launch_context(p)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(3000)
        _dismiss_popups(page)

        if page.locator('text=/verify you are human|just a moment|cloudflare/i').first.is_visible(timeout=800):
            input("    [!] Indeed verification detected. Solve it in Chrome and press Enter...")
            page.wait_for_timeout(2000)

        cards = page.locator('div.job_seen_beacon, td.resultContent')
        for i in range(min(cards.count(), max_jobs)):
            card = cards.nth(i)
            try:
                link = card.locator('a.jcs-JobTitle, h2.jobTitle a').first
                title = (link.inner_text(timeout=400) or "").strip()
                href = link.get_attribute("href") or ""
                if not title or not href:
                    continue
                url = href if href.startswith("http") else f"https://in.indeed.com{href}"
                comp_loc = card.locator('[data-testid="company-name"], .companyName').first
                company = (comp_loc.inner_text(timeout=300) or "Unknown").strip() if comp_loc.count() > 0 else "Unknown"
                jobs.append(SimpleNamespace(title=title, company=company, url=url, experience=""))
            except Exception:
                continue

        try:
            context.close()
        except Exception:
            pass

    print(f"Found {len(jobs)} Indeed jobs for '{query}' in '{location}'.")
    return jobs


def _crawl_and_click_start_button(context, page, frame):
    """Crawl buttons, links, and role=button elements for any Apply / Get Started / Start / Proceed trigger."""
    existing_pages = set(context.pages)
    clicked = False

    targets = [frame] if frame == page.main_frame else [frame, page.main_frame]
    for tgt in targets:
        try:
            clickables = tgt.locator('button, a, [role="button"], input[type="button"], input[type="submit"]')
            count = min(clickables.count(), 120)
            for i in range(count):
                el = clickables.nth(i)
                try:
                    if not el.is_visible(timeout=150):
                        continue
                    txt = (el.inner_text(timeout=200) or el.get_attribute("value") or el.get_attribute("aria-label") or "").strip()
                    txt = re.sub(r"\s+", " ", txt)
                    if not txt or len(txt) > 45 or IGNORE_BUTTON_RE.search(txt):
                        continue
                    if START_APPLY_RE.match(txt):
                        print(f"    -> Clicking entry button: '{txt}'")
                        el.scroll_into_view_if_needed()
                        el.click(timeout=4000)
                        clicked = True
                        break
                except Exception:
                    continue
        except Exception:
            continue
        if clicked:
            break

    if clicked:
        page.wait_for_timeout(2500)
        new_pages = [pg for pg in context.pages if pg not in existing_pages and not pg.is_closed()]
        if new_pages:
            page = new_pages[-1]
            try:
                page.bring_to_front()
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:
                pass
            page.wait_for_timeout(2000)
    return clicked, page


def _click_enabled_button(page, frame, selectors: list[str], wait_ms: int = 8000) -> str:
    """Wait for any matching Continue/Next button to be visible & enabled across all frames, then click it."""
    deadline = max(1, wait_ms // 500)
    frames = [frame] + [fr for fr in page.frames if fr != frame]

    for _ in range(deadline):
        for tgt in frames:
            for sel in selectors:
                try:
                    loc = tgt.locator(sel).first
                    if not loc.is_visible(timeout=200):
                        continue
                    if loc.is_disabled() or (loc.get_attribute("aria-disabled") or "").lower() == "true":
                        continue

                    btn_txt = (loc.inner_text(timeout=200) or loc.get_attribute("value") or sel).strip()
                    loc.scroll_into_view_if_needed()

                    clicked = False
                    for mode in ("normal", "force", "js"):
                        try:
                            if mode == "normal":
                                loc.click(timeout=3000)
                            elif mode == "force":
                                loc.click(force=True, timeout=3000)
                            else:
                                loc.evaluate("el => el.click()")
                            clicked = True
                            break
                        except Exception:
                            continue

                    if clicked:
                        return btn_txt
                except Exception:
                    continue
        page.wait_for_timeout(500)
    return ""


def apply_ats(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str], skip_initial_apply_click: bool = False) -> tuple[bool, str]:
    page.wait_for_timeout(2500)
    _dismiss_popups(page)

    if not skip_initial_apply_click:
        _, page = _crawl_and_click_start_button(context, page, page.main_frame)

    submit_selectors = [
        'button:has-text("Submit your application")',
        'button:has-text("Submit Application")',
        'button:has-text("Submit application")',
        'button[type="submit"]:has-text("Submit")',
        'button[data-testid*="submit" i]',
        'input[type="submit"][value*="Submit" i]',
    ]

    continue_selectors = [
        'button.ia-continueButton',
        'button[data-testid*="continue" i]',
        'button:has-text("Continue to application")',
        'button:has-text("Continue")',
        'a:has-text("Continue")',
        '[role="button"]:has-text("Continue")',
        'input[type="submit"][value*="Continue" i]',
        'button:has-text("Review your application")',
        'button:has-text("Review")',
        'button:has-text("Save and Continue")',
        'button:has-text("Next")',
        'a:has-text("Next")',
        'button:has-text("Proceed")',
        'button:has-text("Get Started")',
        'button:has-text("Start Application")',
        'button:has-text("Begin")',
    ]

    resume_uploaded_once = False

    for step in range(1, 15):
        _dismiss_popups(page)
        frame = _get_form_frame(page)

        exp_filled = _fill_work_experience(page, frame, profile)
        auto_filled = exp_filled + fill_all_questions(page, frame, profile, saved_answers, ask_missing=False)

        uploaded = False
        if not resume_uploaded_once:
            uploaded = _upload_resume(page, frame, resume_path)
            if uploaded:
                resume_uploaded_once = True

        if step == 1 or auto_filled > 0 or uploaded:
            print(f"    -> [Step {step}] Auto-filled {auto_filled} fields/radios/checkboxes | Resume uploaded: {'yes' if uploaded else 'NO'}")

        asked_filled = fill_all_questions(page, frame, profile, saved_answers, ask_missing=True, force_ask_empty=True)
        if asked_filled > 0:
            print(f"    -> [Step {step}] Filled {asked_filled} newly answered fields (saved to {ANSWERS_FILE})")

        # 1. Check if Submit button is visible
        has_submit = False
        for tgt in ([frame] + [fr for fr in page.frames if fr != frame]):
            for sel in submit_selectors:
                try:
                    if tgt.locator(sel).first.is_visible(timeout=400):
                        has_submit = True
                        break
                except Exception:
                    continue
            if has_submit:
                break

        if has_submit:
            msg = ""
            for attempt in range(1, 4):
                ok, msg, has_val_err = _submit_and_verify(page, frame)
                if ok:
                    return True, msg
                if not has_val_err:
                    return False, msg
                if attempt < 3:
                    print(f"    -> {msg} (attempt {attempt}/3). Re-scanning...")
                    fill_all_questions(page, frame, profile, saved_answers, ask_missing=True, force_ask_empty=True)
            return False, f"Submit failed after 3 attempts ({msg})"

        # 2. Click Continue / Next / Review (waits up to 8s if resume was just uploaded, 5s otherwise)
        wait_time = 8000 if uploaded else 5000
        clicked_label = _click_enabled_button(page, frame, continue_selectors, wait_ms=wait_time)

        if clicked_label:
            print(f"    -> [Step {step}] Clicked '{clicked_label}' -> waiting for next step...")
            page.wait_for_timeout(3500)
            _dismiss_popups(page)

            if page.locator('text=/application submitted|your application has been submitted|thank you for applying/i').first.is_visible(timeout=1200):
                return True, "Application submitted successfully"

            errs = _get_validation_errors(frame)
            if errs:
                print(f"    -> Validation error after '{clicked_label}': {' | '.join(errs[:2])}. Re-scanning...")
                fill_all_questions(page, frame, profile, saved_answers, ask_missing=True, force_ask_empty=True)
            continue

        if step <= 2 and auto_filled == 0 and not uploaded:
            started, page = _crawl_and_click_start_button(context, page, frame)
            if started:
                continue
            return False, "No application form fields found (site may require login/account creation)"
        break

    return False, "Could not find Submit or Continue button to complete application"


def apply_to_jobs(jobs: list, profile: dict, resume_path: str) -> None:
    applied = load_applied()
    saved_answers = load_saved_answers()
    BOT_PROFILE_DIR.mkdir(exist_ok=True)

    print(f"\nLoaded {len(saved_answers)} saved Q&A pairs from {ANSWERS_FILE}")
    print(f"Launching Google Chrome ({BOT_PROFILE_DIR})...\n")

    succeeded = 0
    failed = 0
    failed_list = []

    with sync_playwright() as p:
        context = _launch_context(p)
        page = context.pages[0] if context.pages else context.new_page()

        for idx, job in enumerate(jobs, 1):
            url = getattr(job, "url", "")
            if not url:
                print(f"  [{idx}/{len(jobs)}] [ERROR] Missing URL for {job.title} @ {job.company}")
                continue
            if url in applied:
                print(f"  [{idx}/{len(jobs)}] Skipping (already applied): {job.title} @ {job.company}")
                continue

            too_high, exp_reason = _is_experience_too_high(job, MAX_REQUIRED_EXP_YEARS)
            if too_high:
                print(f"  [{idx}/{len(jobs)}] Skipping ({exp_reason}): {job.title} @ {job.company}")
                continue

            print(f"\n  [{idx}/{len(jobs)}] Applying: {job.title} @ {job.company}")
            print(f"    URL: {url}")

            try:
                context, page = _ensure_live_page(p, context, page)
                page.goto(url, wait_until="domcontentloaded", timeout=25000)

                url_lower = url.lower()
                if "naukri.com" in url_lower:
                    ok, msg = apply_naukri(context, page, profile, resume_path, saved_answers)
                elif "glassdoor." in url_lower:
                    ok, msg = apply_glassdoor(context, page, profile, resume_path, saved_answers)
                elif "indeed." in url_lower:
                    ok, msg = apply_indeed(context, page, profile, resume_path, saved_answers)
                else:
                    ok, msg = apply_ats(context, page, profile, resume_path, saved_answers)

                if ok:
                    save_applied(url)
                    succeeded += 1
                    print(f"    [SUCCESS] {msg} -> Moving to next job...")
                else:
                    failed += 1
                    failed_list.append((job.title, job.company, msg, url))
                    print(f"    [SKIPPED] {msg} -> Moving to next job...")
            except Exception as e:
                failed += 1
                failed_list.append((job.title, job.company, str(e), url))
                print(f"    [ERROR] Exception while applying: {e} -> Moving to next job...")

        print(f"\n=== Batch Complete: {succeeded} succeeded | {failed} skipped/failed ===")
        if failed_list:
            print("\n--- Why jobs were skipped/failed ---")
            for title, company, reason, url in failed_list:
                print(f"  - {title} @ {company}: {reason}")
                print(f"    {url}")

        input("\nPress Enter to close Chrome and exit...")
        try:
            context.close()
        except Exception:
            pass