"""
Myschool.ng Past Questions Scraper
Scrapes past questions from https://myschool.ng/classroom

The site renders its pages with Nuxt; every page carries its data as JSON in a
<script id="__NUXT_DATA__"> tag, which is what this reads. Only question fields
are kept; nothing about site users is stored. Saved questions are skipped, so
re-running picks up only what is new.

Usage:
    python scraper.py                           # scrapes mathematics (default)
    python scraper.py --subject physics         # scrapes physics
    python scraper.py --subject physics --year 2026
    python scraper.py --subject mathematics --pages 10
    python scraper.py --all                     # all subjects (parallel, 4 workers)
    python scraper.py --all --workers 6         # all subjects with 6 workers
    python scraper.py --list-subjects
    python scraper.py --no-details              # fast mode, no explanations
    python scraper.py --no-images               # skip Cloudinary uploads
"""

import argparse
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import cloudinary
import cloudinary.api
import cloudinary.uploader
import requests
from bs4 import BeautifulSoup, Comment
from dotenv import load_dotenv
from tqdm import tqdm

# ── Credentials ───────────────────────────────────────────────────────────────
load_dotenv()

cloudinary.config(
    cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
    api_key=os.getenv("CLOUDINARY_API_KEY"),
    api_secret=os.getenv("CLOUDINARY_API_SECRET"),
    secure=True,
)

# ── Constants ─────────────────────────────────────────────────────────────────
BASE_URL      = "https://myschool.ng"
CLASSROOM_URL = f"{BASE_URL}/classroom"

HEADERS = {"User-Agent": "msq-scraper/2.0", "Accept": "text/html"}

REQUEST_DELAY = 0.8   # before every page request
IMAGE_DELAY   = 0.5   # between Cloudinary uploads

# ── Subject list ──────────────────────────────────────────────────────────────
SUBJECTS = [
    {"name": "Mathematics",                          "slug": "mathematics"},
    {"name": "English Language",                     "slug": "english-language"},
    {"name": "Chemistry",                            "slug": "chemistry"},
    {"name": "Physics",                              "slug": "physics"},
    {"name": "Biology",                              "slug": "biology"},
    {"name": "Geography",                            "slug": "geography"},
    {"name": "Literature in English",                "slug": "literature-in-english"},
    {"name": "Economics",                            "slug": "economics"},
    {"name": "Commerce",                             "slug": "commerce"},
    {"name": "Accounts - Principles of Accounts",   "slug": "accounts-principles-of-accounts"},
    {"name": "Government",                           "slug": "government"},
    {"name": "Christian Religious Knowledge (CRK)", "slug": "christian-religious-knowledge-crk"},
    {"name": "Agricultural Science",                "slug": "agricultural-science"},
    {"name": "Islamic Religious Knowledge (IRK)",   "slug": "islamic-religious-knowledge-irk"},
    {"name": "History",                              "slug": "history"},
    {"name": "Fine Arts",                            "slug": "fine-arts"},
    {"name": "Music",                                "slug": "music"},
    {"name": "French",                               "slug": "french"},
    {"name": "Animal Husbandry",                    "slug": "animal-husbandry"},
    {"name": "Insurance",                            "slug": "insurance"},
    {"name": "Civic Education",                     "slug": "civic-education"},
    {"name": "Further Mathematics",                 "slug": "further-mathematics"},
    {"name": "Yoruba",                               "slug": "yoruba"},
    {"name": "Igbo",                                 "slug": "igbo"},
    {"name": "Arabic",                               "slug": "arabic"},
    {"name": "Home Economics",                      "slug": "home-economics"},
    {"name": "Hausa",                                "slug": "hausa"},
    {"name": "Book Keeping",                        "slug": "book-keeping"},
    {"name": "Data Processing",                     "slug": "data-processing"},
    {"name": "Catering Craft Practice",             "slug": "catering-craft-practice"},
    {"name": "Computer Studies",                    "slug": "computer-studies"},
    {"name": "Marketing",                            "slug": "marketing"},
    {"name": "Physical Education",                  "slug": "physical-education"},
    {"name": "Office Practice",                     "slug": "office-practice"},
    {"name": "Technical Drawing",                   "slug": "technical-drawing"},
    {"name": "Food and Nutrition",                  "slug": "food-and-nutrition"},
    {"name": "Home Management",                     "slug": "home-management"},
]


# ── Page data ──────────────────────────────────────────────────────────────────

class ScrapeError(Exception):
    """A page could not be fetched or no longer has the expected data."""


def revive(flat: list):
    """Decode Nuxt's payload: a flat list whose values refer to each other by index."""
    memo = {}

    def go(i):
        if i < 0:
            return None
        if i in memo:
            return memo[i]
        v = flat[i]
        if isinstance(v, dict):
            out = memo[i] = {}
            for k, j in v.items():
                out[k] = go(j)
        elif isinstance(v, list) and v and isinstance(v[0], str):
            # Wrapper such as ["ShallowReactive", 3]
            memo[i] = None
            out = memo[i] = go(v[1]) if len(v) > 1 and isinstance(v[1], int) else None
        elif isinstance(v, list):
            out = memo[i] = []
            out.extend(go(j) for j in v)
        else:
            out = memo[i] = v
        return out

    return go(0)


def get_page_data(url: str, key: str, retries: int = 4) -> dict:
    """Fetch a page and return the entry `key` from its embedded data."""
    problem = ""
    for attempt in range(retries):
        time.sleep(REQUEST_DELAY)
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
        except requests.RequestException as e:
            problem = str(e)
        else:
            if resp.status_code == 200:
                resp.encoding = "utf-8"
                tag = BeautifulSoup(resp.text, "lxml").find("script", id="__NUXT_DATA__")
                if tag:
                    found = (revive(json.loads(tag.string)).get("data") or {}).get(key)
                    if found:
                        return found
                problem = "page has no question data (has the site changed?)"
            else:
                problem = f"HTTP {resp.status_code}"
                if resp.status_code in (403, 404):
                    break
        if attempt < retries - 1:
            wait = 10 * (attempt + 1)
            print(f"  {problem} for {url} - retrying in {wait}s")
            time.sleep(wait)
    raise ScrapeError(f"{problem}: {url}")


# ── HTML → clean text/LaTeX ────────────────────────────────────────────────────

def to_text(html) -> str:
    """HTML to plain text, keeping LaTeX, superscripts and subscripts."""
    if not html:
        return ""
    soup = BeautifulSoup(str(html), "lxml")
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for t in soup(["script", "style"]):
        t.decompose()
    for tag, mark in (("sup", "^"), ("sub", "_")):
        for t in soup.find_all(tag):
            inner = t.get_text().strip()
            t.replace_with(f"\\({mark}{{{inner}}}\\)" if inner else "")
    # Source line breaks are only spacing; real breaks come from the tags.
    for s in soup.find_all(string=True):
        s.replace_with(re.sub(r"\s+", " ", s))
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for t in soup.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"]):
        t.append("\n")
    for t in soup.find_all(["td", "th"]):
        t.append(" ")
    lines = (re.sub(r"[ \t\xa0]+", " ", x).strip() for x in soup.get_text().split("\n"))
    return "\n".join(x for x in lines if x)


def image_link(name: str) -> str:
    """Turn the site's image field (usually a bare file name) into a full URL."""
    if not name:
        return ""
    if name.startswith("http"):
        return name
    if name.startswith("/"):
        return BASE_URL + name
    return f"{BASE_URL}/storage/classroom/{name}"


def first_image(html) -> str:
    m = re.search(r"<img[^>]+src=[\"']([^\"']+)", str(html or ""))
    if m and not m.group(1).startswith("data:"):
        return image_link(m.group(1))
    return ""


def is_garbage_text(text: str) -> bool:
    """Detect junk such as repeated single characters ('o\\no\\no')."""
    lines = [x.strip() for x in text.split("\n") if x.strip()]
    if len(lines) > 3 and len(set(lines)) == 1 and len(lines[0]) == 1:
        return True
    return bool(re.fullmatch(r"[o°\s]+", text))


def build_question(subject_slug: str, listed: dict, detail: dict | None) -> dict:
    """Make one saved question from the listing entry and (optionally) its own page."""
    q = detail or listed
    options, correct = {}, []
    for o in q.get("options") or []:
        key = str(o.get("tag", "")).strip().upper()
        value = to_text(o.get("description")) or first_image(o.get("description"))
        if key and value:
            options[key] = value
            if o.get("is_correct") in (1, True, "1"):
                correct.append(key)

    ref = q.get("ref") or listed.get("ref") or {}
    novel = q.get("novel") or listed.get("novel") or {}
    collection = listed.get("collection") or {}
    explanation = to_text(q.get("explanation"))

    return {
        "id": listed["id"],
        "subject": subject_slug,
        "exam_type": str(collection.get("exam_type") or "").upper(),
        "exam_year": str(collection.get("exam_year") or ""),
        "question": to_text(q.get("question")),
        "options": options,
        "image_url": image_link(q.get("image")) or first_image(q.get("question")),
        "image_cloudinary": "",
        "correct_answer": correct[0] if len(correct) == 1 else "",
        "explanation": "" if is_garbage_text(explanation) else explanation,
        "explanation_image_url": image_link(q.get("answer_image")) or first_image(q.get("explanation")),
        "explanation_image_cloudinary": "",
        "url": f"{CLASSROOM_URL}/{subject_slug}/{listed['id']}",
        "passage": to_text(ref.get("description")) or to_text(novel.get("title")),
    }


# ── Cloudinary upload ─────────────────────────────────────────────────────────

_upload_cache: dict[str, str] = {}   # src_url → cloudinary_url


def upload_to_cloudinary(src_url: str, subject_slug: str, retries: int = 3) -> str:
    """
    Upload image from src_url directly to Cloudinary.
    Returns the CDN secure_url, or "" on failure.
    Skips images that return non-200 (broken/missing).
    """
    # Convert relative URLs to absolute URLs
    original_url = src_url
    if src_url.startswith("/"):
        src_url = f"{BASE_URL}{src_url}"
        print(f"    [CDN] Converted relative to absolute: {original_url} -> {src_url}")
    
    if src_url in _upload_cache:
        print(f"    [CDN] Using cached URL for: {original_url}")
        return _upload_cache[src_url]

    # Quick HEAD check — skip broken images immediately
    try:
        head = requests.head(src_url, headers=HEADERS, timeout=10)
        if head.status_code != 200:
            print(f"    [SKIP] Image not available (HTTP {head.status_code}): {src_url}")
            _upload_cache[src_url] = ""
            return ""
        print(f"    [CDN] HEAD check passed: {src_url}")
    except requests.RequestException as e:
        print(f"    [SKIP] Image HEAD request failed: {e}")
        _upload_cache[src_url] = ""
        return ""

    filename  = src_url.split("/")[-1]
    # Clean filename for Cloudinary public_id (remove URL encoding)
    clean_filename = filename.replace("%20", "_").replace("%28", "(").replace("%29", ")")
    public_id = f"myschool/{subject_slug}/{os.path.splitext(clean_filename)[0]}"

    # Check if image already exists on Cloudinary
    try:
        existing = cloudinary.api.resource(public_id, resource_type="image")
        if existing:
            cdn_url = existing.get("secure_url", "")
            if cdn_url:
                _upload_cache[src_url] = cdn_url
                print(f"    [CDN] Already exists on Cloudinary: {filename}")
                return cdn_url
    except Exception:
        # Resource doesn't exist or API error, proceed with upload
        pass

    for attempt in range(retries):
        try:
            print(f"    [CDN] Attempting upload ({attempt + 1}/{retries}): {src_url}")
            result = cloudinary.uploader.upload(
                src_url,
                public_id=public_id,
                overwrite=False,
                resource_type="image",
            )
            cdn_url = result["secure_url"]
            _upload_cache[src_url] = cdn_url
            print(f"    [CDN] Uploaded: {filename}")
            return cdn_url
        except Exception as e:
            err = str(e)
            # If the image itself is invalid/corrupt, don't retry
            if "Invalid image" in err or "not a valid" in err.lower():
                print(f"    [SKIP] Invalid image: {filename}")
                _upload_cache[src_url] = ""
                return ""
            print(f"    [CDN] Upload error ({attempt + 1}/{retries}): {e}")
            time.sleep(3)

    print(f"    [CDN] Failed after {retries} retries: {filename}")
    _upload_cache[src_url] = ""
    return ""


# ── Skipped questions tracking ─────────────────────────────────────────────────────

SKIPPED_QUESTIONS_FILE = "skipped_questions.json"


def write_json_with_retry(filepath: str, data, retries: int = 3):
    """Write JSON via a temp file, so a stopped run never leaves half a file."""
    temp = f"{filepath}.tmp"
    for attempt in range(retries):
        try:
            with open(temp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(temp, filepath)
            return
        except OSError:
            if attempt == retries - 1:
                raise
            time.sleep(attempt + 1)  # Windows file locking


# ── Main scraper ───────────────────────────────────────────────────────────────

def validate_question(question: dict) -> tuple[bool, str]:
    """Validate a question has required fields. Returns (is_valid, reason)."""
    q_text = str(question.get("question", "")).strip()
    has_image = bool(question.get("image_url"))
    if not q_text:
        return False, "Question text is empty or too short"
    if len(q_text) < 5 and not has_image:
        return False, "Question text is empty or too short"
    if is_garbage_text(q_text):
        return False, "Question text appears to be garbage"

    # Theory questions list parts (a), (b)... and come without options
    options = question.get("options", {})
    if not isinstance(options, dict) or len(options) < 2:
        if len(re.findall(r"\([a-z]\)\s+", q_text, re.IGNORECASE)) >= 2:
            return False, "Essay-type question with multiple parts"
        return False, "Question has fewer than 2 options"

    for key, value in options.items():
        if not str(value).strip():
            return False, f"Option {key} is empty"

    return True, ""


_skipped_lock = threading.Lock()


def add_skipped_question(question: dict, reason: str):
    """Record a skipped question in skipped_questions.json (once per question)."""
    with _skipped_lock:
        skipped = []
        if os.path.exists(SKIPPED_QUESTIONS_FILE):
            try:
                with open(SKIPPED_QUESTIONS_FILE, "r", encoding="utf-8") as f:
                    skipped = json.load(f)
            except (json.JSONDecodeError, IOError):
                skipped = []
        if any(s.get("id") == question.get("id") for s in skipped):
            return
        skipped.append({
            "id": question.get("id"),
            "subject": question.get("subject"),
            "url": question.get("url"),
            "reason": reason,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        })
        write_json_with_retry(SKIPPED_QUESTIONS_FILE, skipped)


def scrape_subject(
    subject_slug: str,
    max_pages: int | None = None,
    output_dir: str = "questions",
    fetch_details: bool = True,
    upload_images: bool = True,
    year: int | None = None,
) -> list[dict]:
    """
    Scrape past questions for a subject and save to {output_dir}/{subject_slug}.json

    JSON schema per question:
    {
        "id": 26348,
        "subject": "mathematics",
        "exam_type": "WAEC",
        "exam_year": "1998",
        "question": "In PQR...",
        "options": {"A": "...", "B": "..."},
        "image_url": "https://myschool.ng/...", // original
        "image_cloudinary": "https://res.cloudinary.com/...",
        "correct_answer": "B",
        "explanation": "Full multi-paragraph explanation...",
        "explanation_image_url": "",
        "explanation_image_cloudinary": "",
        "url": "https://myschool.ng/classroom/mathematics/26348",
        "passage": ""                           // reading passage if any
    }

    Raises ScrapeError if the subject's first page cannot be read.
    """
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    output_file = os.path.join(output_dir, f"{subject_slug}.json")

    all_questions: list[dict] = []
    if os.path.exists(output_file):
        with open(output_file, "r", encoding="utf-8") as f:
            all_questions = json.load(f)
    existing_ids = {q["id"] for q in all_questions}

    print(f"\n{'='*60}")
    print(f"  Subject    : {subject_slug}" + (f" ({year})" if year else ""))
    print(f"  Saved      : {len(existing_ids)} questions")
    print(f"  Details    : {fetch_details} | Cloudinary: {upload_images}")
    print(f"{'='*60}")

    key = f"classroom-question-data-{subject_slug}"
    added = skipped = failed = 0
    page, last_page = 1, 1

    while page <= last_page:
        params = ([f"exam_year={year}"] if year else []) + ([f"page={page}"] if page > 1 else [])
        url = f"{CLASSROOM_URL}/{subject_slug}" + ("?" + "&".join(params) if params else "")
        try:
            listing = get_page_data(url, key)["practice_questions"]
        except (ScrapeError, KeyError) as e:
            if page == 1:
                raise ScrapeError(str(e)) from e
            print(f"  Page {page}: failed, skipping. {e}")
            failed += 1
            page += 1
            continue

        last_page = listing["last_page"]
        if max_pages:
            last_page = min(last_page, max_pages)

        entries = listing["data"]
        if year:
            entries = [q for q in entries if (q.get("collection") or {}).get("exam_year") == year]
            # With nothing for that year, the site ignores the filter.
            if page == 1 and not entries:
                print(f"  No {year} questions.")
                break

        new = [q for q in entries if q["id"] not in existing_ids]
        print(f"  {subject_slug} page {page:>4}/{last_page} | {len(entries)} q | {len(new)} new")

        for listed in new:
            detail = None
            if fetch_details:
                try:
                    detail = get_page_data(
                        f"{CLASSROOM_URL}/{subject_slug}/{listed['id']}", f"{key}-{listed['id']}"
                    )["question"]
                except (ScrapeError, KeyError) as e:
                    print(f"    [LATER] Q#{listed['id']}: {e}")
                    failed += 1
                    continue  # not saved, so the next run tries again

            question = build_question(subject_slug, listed, detail)
            is_valid, reason = validate_question(question)
            if not is_valid:
                print(f"    [SKIP] Q#{question['id']}: {reason}")
                add_skipped_question(question, reason)
                skipped += 1
                continue

            if upload_images:
                for src_field, cdn_field in [
                    ("image_url",             "image_cloudinary"),
                    ("explanation_image_url", "explanation_image_cloudinary"),
                ]:
                    if question[src_field]:
                        time.sleep(IMAGE_DELAY)
                        question[cdn_field] = upload_to_cloudinary(question[src_field], subject_slug)

            all_questions.append(question)
            existing_ids.add(question["id"])
            added += 1
            print(f"    Q#{question['id']:<6} {question['exam_type']:<5} "
                  f"{question['exam_year']} ans={question['correct_answer'] or '?'}")

        if new:
            write_json_with_retry(output_file, all_questions)  # save after every page
        page += 1

    print(f"\n  Done {subject_slug}: {added} added, {skipped} skipped, {failed} failed "
          f"({len(all_questions)} total)")
    return all_questions


# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Scrape past questions from myschool.ng/classroom",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scraper.py                                    # mathematics, all pages
  python scraper.py --subject physics                  # physics, all pages
  python scraper.py --subject physics --year 2026      # one exam year only
  python scraper.py --subject mathematics --pages 5    # first 5 pages
  python scraper.py --all                              # every subject
  python scraper.py --subject biology --no-images      # skip Cloudinary
  python scraper.py --subject biology --no-details     # fast, no explanations
  python scraper.py --list-subjects                    # show all slugs
        """,
    )
    parser.add_argument("--subject",  default="mathematics", metavar="SLUG")
    parser.add_argument("--year",     type=int, default=None, metavar="YYYY")
    parser.add_argument("--pages",    type=int, default=None, metavar="N")
    parser.add_argument("--output",   default="questions",   metavar="DIR")
    parser.add_argument("--no-details",    action="store_true")
    parser.add_argument("--no-images",     action="store_true")
    parser.add_argument("--list-subjects", action="store_true")
    parser.add_argument("--all",           action="store_true")
    parser.add_argument("--workers",       type=int, default=4, metavar="N", help="Parallel workers (default: 4)")

    args = parser.parse_args()

    if args.list_subjects:
        print(f"\n{'#':>3}  {'Name':<45} Slug")
        print("-" * 75)
        for i, s in enumerate(SUBJECTS, 1):
            print(f"{i:>3}. {s['name']:<45} {s['slug']}")
        return

    upload_images = not args.no_images
    if upload_images and not cloudinary.config().api_secret:
        print("No Cloudinary credentials found: keeping the original image links.")
        upload_images = False

    def run(slug):
        scrape_subject(slug, args.pages, args.output, not args.no_details, upload_images, args.year)

    if args.all:
        print(f"\nScraping {len(SUBJECTS)} subjects with {args.workers} workers...\n")
        broken = []
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {executor.submit(run, s["slug"]): s for s in SUBJECTS}
            for future in tqdm(as_completed(futures), total=len(futures), unit="subject"):
                try:
                    future.result()
                except Exception as e:
                    broken.append(futures[future]["slug"])
                    print(f"  ERROR scraping {futures[future]['name']}: {e}")
        if broken:
            sys.exit(f"Failed subjects: {', '.join(broken)}")
        print("\nAll subjects done!")
        return

    if args.subject not in {s["slug"] for s in SUBJECTS}:
        sys.exit(f"Unknown slug: '{args.subject}'. Run --list-subjects.")

    try:
        run(args.subject)
    except ScrapeError as e:
        sys.exit(f"ERROR: {e}")


if __name__ == "__main__":
    main()
