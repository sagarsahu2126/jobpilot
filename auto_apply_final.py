import json
import os
import re
from pathlib import Path
from playwright.sync_api import sync_playwright

APPLIED_LOG = Path("applied_jobs.json")
ANSWERS_FILE = Path("saved_answers.txt")
ENV_FILE = Path(".env")
BOT_PROFILE_DIR = Path("chrome_jobpilot_profile").resolve()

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


def _safe_click_radio(radio_el, container=None) -> bool:
    """Click a radio button safely even if it is styled off-screen (e.g. Naukri .ssrc__radio)."""
    try:
        rid = radio_el.get_attribute("id")
        if rid and container is not None:
            lbl = container.locator(f'label[for="{rid}"]').first
            if lbl.count() > 0:
                lbl.scroll_into_view_if_needed()
                lbl.click(force=True, timeout=3000)
                return True
    except Exception:
        pass
    try:
        radio_el.evaluate("el => { el.scrollIntoView({block: 'center'}); el.click(); }")
        return True
    except Exception:
        pass
    try:
        radio_el.check(force=True, timeout=3000)
        return True
    except Exception:
        return False


def _upload_resume(page, frame, resume_path: str) -> bool:
    abs_path = os.path.abspath(resume_path)

    for f in [frame] + [fr for fr in page.frames if fr != frame]:
        try:
            inputs = f.locator('input[type="file"]')
            for i in range(inputs.count()):
                try:
                    inputs.nth(i).set_input_files(abs_path, timeout=3000)
                    page.wait_for_timeout(1200)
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
                page.wait_for_timeout(1500)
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
        return profile.get("location", "Bengaluru, India")
    if "notice" in q:
        return profile.get("notice_period", "30 days")
    if "current" in q and ("ctc" in q or "salary" in q or "compensation" in q):
        return profile.get("current_ctc", "400000")
    if "expected" in q and ("ctc" in q or "salary" in q or "compensation" in q):
        return profile.get("expected_ctc", "950000")
    if ("year" in q or "how many" in q) and ("experience" in q or "exp" in q):
        return exp
    if "skill" in q or "technolog" in q:
        return ", ".join(profile.get("skills", [])[:12])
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
        el.press_sequentially(answer, delay=40)
        page.wait_for_timeout(1200)

        opts = frame.locator('[role="option"], [class*="option" i]')
        ans_lower = answer.strip().lower()
        best_opt = None

        try:
            count = min(opts.count(), 15)
            for i in range(count):
                opt = opts.nth(i)
                if not opt.is_visible(timeout=200):
                    continue
                txt = (opt.inner_text(timeout=200) or "").strip().lower()
                if txt == ans_lower or txt.startswith(ans_lower + " ") or txt.startswith(ans_lower + "("):
                    best_opt = opt
                    break
            if best_opt is None and count > 0 and opts.first.is_visible(timeout=300):
                best_opt = opts.first

            if best_opt is not None:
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
                tag = "[REQUIRED CHECKBOX]" if mandatory else "[checkbox]"
                ans = input(f"    [?] {tag} Tick '{label}'? (y/n) [y]: ").strip().lower()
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
        'button[type="submit"]:has-text("Submit")',
        'button:has-text("Submit Application")',
        'button:has-text("Submit application")',
        'input[type="submit"][value*="Submit" i]',
        'button[type="submit"]:has-text("Apply")',
    ]

    url_before = page.url
    clicked_sel = None
    for sel in submit_selectors:
        try:
            btn = frame.locator(sel).first
            if btn.is_visible(timeout=1500):
                btn.scroll_into_view_if_needed()
                btn.click(timeout=4000)
                clicked_sel = sel
                break
        except Exception:
            continue

    if not clicked_sel:
        return False, "Submit/Apply button was not found on page", False

    page.wait_for_timeout(3500)

    errs = _get_validation_errors(frame)
    if errs:
        return False, f"Validation errors on page: {' | '.join(errs[:3])}", True

    if page.url != url_before:
        return True, f"Application submitted (redirected to {page.url})", False

    try:
        still_visible = frame.locator(clicked_sel).first.is_visible(timeout=1000)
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
        '[class*="drawer" i]:has(.botMsg, [contenteditable="true"], input[type="radio"], button:has-text("Save"))',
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


def _handle_naukri_chatbot(page, drawer, profile: dict, saved_answers: dict[str, str]) -> tuple[bool, str]:
    print("    -> Naukri screening questions detected! Reading questions...")

    for _ in range(20):
        page.wait_for_timeout(1500)

        if _is_naukri_already_applied(page):
            return True, "Confirmed: Applied on Naukri (chatbot completed)"

        active_drawer = _find_naukri_question_drawer(page) or drawer
        try:
            if not active_drawer.is_visible(timeout=1000):
                break
        except Exception:
            break

        radios = active_drawer.locator('input[type="radio"]')
        options = []
        for i in range(radios.count()):
            r = radios.nth(i)
            try:
                lbl = ""
                rid = r.get_attribute("id")
                if rid:
                    lbl = active_drawer.locator(f'label[for="{rid}"]').first.inner_text(timeout=300).strip()
                if not lbl:
                    lbl = r.locator("xpath=..").inner_text(timeout=300).strip()
                if lbl:
                    options.append((r, lbl))
            except Exception:
                continue

        question = _extract_naukri_bot_question(active_drawer, [lbl for _, lbl in options])
        display_q = question or "Naukri screening question (check Chrome)"

        print(f"\n    [Naukri Question] {display_q}")

        if options:
            auto_ans = (find_saved_answer(question, saved_answers) or _answer_from_profile(question, profile)) if question else None
            chosen_el = None
            chosen_lbl = ""

            if auto_ans:
                for r_el, lbl in options:
                    if auto_ans.lower() in lbl.lower() or lbl.lower() in auto_ans.lower():
                        chosen_el, chosen_lbl = r_el, lbl
                        print(f"    -> Auto-selected from saved/profile: '{chosen_lbl}'")
                        break

            if not chosen_el:
                for idx_opt, (_, lbl) in enumerate(options, 1):
                    print(f"       {idx_opt}. {lbl}")
                while True:
                    pick = input("    [?] Choose option number or type exact option (or 'skip'): ").strip()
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

                if chosen_el and question:
                    save_answer(question, chosen_lbl, saved_answers)

            if chosen_el:
                _safe_click_radio(chosen_el, active_drawer)
                page.wait_for_timeout(400)
                _click_first_visible(active_drawer, [
                    '.sendMsg',
                    'div.sendMsg',
                    'button:has-text("Save")',
                    'button:has-text("Send")',
                    'button:has-text("Submit")',
                ], timeout=1500)
                continue

        text_input = active_drawer.locator(
            '.textArea[contenteditable="true"], div[contenteditable="true"], input[type="text"], input[type="number"], textarea'
        ).first
        try:
            if text_input.is_visible(timeout=800):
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

                    clicked_send = _click_first_visible(active_drawer, [
                        '.sendMsg',
                        'div.sendMsg',
                        'button:has-text("Save")',
                        'button:has-text("Send")',
                        'button:has-text("Submit")',
                    ], timeout=1500)
                    if not clicked_send:
                        text_input.press("Enter")
                    continue
        except Exception:
            pass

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

    for _ in range(6):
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


#def apply_glassdoor(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str]) -> tuple[bool, str]:
    """Handle Glassdoor Easy Apply (Indeed SmartApply) and 'Apply on employer site' redirects."""
    try:
        page.wait_for_selector(
            'button:has-text("Easy Apply"), button:has-text("Apply on employer site"), a:has-text("Apply on employer site"), button:has-text("Apply Now"), button:has-text("Apply"), [data-test="applyButton"]',
            timeout=8000,
        )
    except Exception:
        page.wait_for_timeout(3000)

    if page.locator('text=/already applied|you applied|application submitted/i').first.is_visible(timeout=800):
        return True, "Already applied on Glassdoor (auto-skipped)"

    apply_selectors = [
        '[data-test="applyButton"]',
        'button:has-text("Easy Apply")',
        'button:has-text("Apply on employer site")',
        'a:has-text("Apply on employer site")',
        'button:has-text("Apply Now")',
        'button:has-text("Apply")',
    ]

    btn = None
    for sel in apply_selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1500):
                btn = loc
                break
        except Exception:
            continue

    if btn is None:
        return False, "Could not find Glassdoor Apply button (may be expired or login-walled)"

    # Click and explicitly capture any popup/new tab opened by Glassdoor
    target_page = None
    try:
        with context.expect_page(timeout=8000) as new_page_info:
            btn.scroll_into_view_if_needed()
            btn.click(timeout=4000)
        target_page = new_page_info.value
    except Exception:
        # No new tab opened (e.g. same-tab redirect or Easy Apply modal)
        target_page = page

    # Wait for the captured tab to leave about:blank and glassdoor tracking redirects
    try:
        target_page.bring_to_front()
        target_page.wait_for_url(
            lambda u: u.lower().startswith("http") and "glassdoor." not in u.lower(),
            timeout=15000,
        )
    except Exception:
        # Fallback: scan ALL open tabs in case Glassdoor opened a second tab for the real employer URL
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
    final_url = target_page.url or ""
    print(f"    -> Glassdoor redirected to: {final_url}")

    if not final_url.lower().startswith("http"):
        return False, f"Glassdoor tab stayed on {final_url}"

    is_smartapply = any(d in final_url.lower() for d in ("glassdoor.", "smartapply.indeed.com"))
    return apply_ats(context, target_page, profile, resume_path, saved_answers, skip_initial_apply_click=is_smartapply)

def apply_glassdoor(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str]) -> tuple[bool, str]:
    """Handle Glassdoor Easy Apply (Indeed SmartApply) and 'Apply on employer site' redirects."""
    try:
        page.wait_for_selector(
            'button:has-text("Easy Apply"), button:has-text("Apply on employer site"), a:has-text("Apply on employer site"), button:has-text("Apply Now"), button:has-text("Apply"), [data-test="applyButton"]',
            timeout=8000,
        )
    except Exception:
        page.wait_for_timeout(3000)

    if page.locator('text=/already applied|you applied|application submitted/i').first.is_visible(timeout=800):
        return True, "Already applied on Glassdoor (auto-skipped)"

    apply_selectors = [
        '[data-test="applyButton"]',
        'button:has-text("Easy Apply")',
        'button:has-text("Apply on employer site")',
        'a:has-text("Apply on employer site")',
        'button:has-text("Apply Now")',
        'button:has-text("Apply")',
    ]

    btn = None
    for sel in apply_selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible(timeout=1500):
                btn = loc
                break
        except Exception:
            continue

    if btn is None:
        return False, "Could not find Glassdoor Apply button (may be expired or login-walled)"

    # Capture the new tab opened by Glassdoor
    target_page = None
    try:
        with context.expect_page(timeout=8000) as new_page_info:
            btn.scroll_into_view_if_needed()
            btn.click(timeout=4000)
        target_page = new_page_info.value
    except Exception:
        target_page = page

    # Wait up to 15s for the tab to leave about:blank and glassdoor tracking URLs
    try:
        target_page.bring_to_front()
        target_page.wait_for_url(
            lambda u: u.lower().startswith("http") and "glassdoor." not in u.lower(),
            timeout=15000,
        )
    except Exception:
        # Fallback: scan ALL open tabs in case Glassdoor spawned a second tab for the real employer URL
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
    final_url = target_page.url or ""
    print(f"    -> Glassdoor redirected to: {final_url}")

    if not final_url.lower().startswith("http"):
        return False, f"Glassdoor tab stayed on {final_url}"

    is_smartapply = any(d in final_url.lower() for d in ("glassdoor.", "smartapply.indeed.com"))
    return apply_ats(context, target_page, profile, resume_path, saved_answers, skip_initial_apply_click=is_smartapply)

def _crawl_and_click_start_button(context, page, frame):
    """Crawl buttons, links, and role=button elements for any Apply / Get Started / Start / Proceed trigger."""
    existing_pages = set(context.pages)
    clicked = False

    # Scan both the active frame and main page for any matching clickable element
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


def apply_ats(context, page, profile: dict, resume_path: str, saved_answers: dict[str, str], skip_initial_apply_click: bool = False) -> tuple[bool, str]:
    page.wait_for_timeout(2500)

    if not skip_initial_apply_click:
        _, page = _crawl_and_click_start_button(context, page, page.main_frame)

    for step in range(1, 8):
        frame = _get_form_frame(page)

        exp_filled = _fill_work_experience(page, frame, profile)
        auto_filled = exp_filled + fill_all_questions(page, frame, profile, saved_answers, ask_missing=False)
        uploaded = _upload_resume(page, frame, resume_path)
        if step == 1 or auto_filled > 0 or uploaded:
            print(f"    -> [Step {step}] Auto-filled {auto_filled} fields/radios/checkboxes | Resume uploaded: {'yes' if uploaded else 'NO'}")

        asked_filled = fill_all_questions(page, frame, profile, saved_answers, ask_missing=True, force_ask_empty=True)
        if asked_filled > 0:
            print(f"    -> [Step {step}] Filled {asked_filled} newly answered fields (saved to {ANSWERS_FILE})")

        has_submit = False
        for sel in [
            'button:has-text("Submit your application")',
            'button[type="submit"]:has-text("Submit")',
            'button:has-text("Submit Application")',
            'button:has-text("Submit application")',
            'input[type="submit"][value*="Submit" i]',
        ]:
            try:
                if frame.locator(sel).first.is_visible(timeout=500):
                    has_submit = True
                    break
            except Exception:
                continue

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

        advanced = _click_first_visible(frame, [
            'button:has-text("Continue")',
            'button:has-text("Next")',
            'button:has-text("Review your application")',
            'button:has-text("Review")',
            'button:has-text("Save and Continue")',
            'button:has-text("Proceed")',
            'button:has-text("Get Started")',
            'button:has-text("Start Application")',
            'button:has-text("Begin")',
        ], timeout=1200)

        if advanced:
            page.wait_for_timeout(2500)
            if page.locator('text=/application submitted|your application has been submitted|thank you for applying/i').first.is_visible(timeout=1000):
                return True, "Application submitted successfully"
            continue

        # Before giving up, crawl for any start/apply button that might reveal the form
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
