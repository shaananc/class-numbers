#!/usr/bin/env python3
"""Fetch Tufts SIS class-search data into static JSON for the web app.

Establishes a guest session against the SIS portal, pulls the full class
search dump for each active term, then fetches per-section enrollment
details. Writes data/<term>.json and data/index.json.

Stdlib only — safe to run on a bare GitHub Actions runner.
"""

import concurrent.futures
import datetime
import gzip
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PORTAL_URL = "https://sis.it.tufts.edu/psp/paprod/EMPLOYEE/EMPL/h/?tab=TFP_CLASS_SEARCH"
BASE = "https://siscs.it.tufts.edu/psc/csprod/EMPLOYEE/HRMS/s/WEBLIB_CLS_SRCH.ISCRIPT1.FieldFormula."
DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
USER_AGENT = "class-numbers/1.0 (static class search mirror; github.com/shaananc/class-numbers)"
DETAIL_WORKERS = 10

cookies = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
opener.addheaders = [("User-Agent", USER_AGENT), ("Accept-Encoding", "gzip")]


def get(url, timeout=60):
    with opener.open(url, timeout=timeout) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        if text.strip().startswith("Site name is not valid."):
            raise SISResponseError("Tufts SIS returned 'Site name is not valid' (HTTP 200)")
        if text.lstrip().startswith("Java Exception: java.lang.OutOfMemoryError"):
            raise SISCapacityError("Tufts SIS reported a Java heap-space error")
        return text


class SISResponseError(RuntimeError):
    """Unexpected response from the public Tufts SIS service."""


class SISCapacityError(SISResponseError):
    """The upstream SIS could not serialize a full search response."""


def error_summary(error):
    # Do not log upstream HTML, response excerpts, or session details.
    if isinstance(error, SISResponseError):
        return str(error)
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    return type(error).__name__


def jsonp(iscript, params, retries=3):
    qs = urllib.parse.urlencode({**params, "callback": "cb"})
    url = f"{BASE}{iscript}?{qs}"
    last = None
    for attempt in range(retries):
        try:
            text = get(url)
            m = re.search(r"^\s*cb\((.*)\)\s*;?\s*$", text, re.S)
            if m:
                return json.loads(m.group(1))
            last = SISResponseError("expected JSONP but received another response")
        except SISCapacityError:
            raise
        except (OSError, ValueError, SISResponseError) as e:
            last = e
        if attempt + 1 < retries:
            time.sleep(1.5 * (attempt + 1))
            establish_session()
    raise SISResponseError(f"{iscript}: {error_summary(last)}")


def establish_session():
    get(PORTAL_URL)


def term_label(code):
    year = 2000 + int(code[1:3])
    season = {"2": "Spring", "5": "Summer", "8": "Fall"}.get(code[3], "?")
    return f"{season} {year}"


def candidate_terms():
    """Term codes 2<yy><2|5|8> for terms that haven't ended yet (this year + next)."""
    now = datetime.date.today()
    end_month = {"2": 5, "5": 8, "8": 12}  # Spring ends May, Summer Aug, Fall Dec
    cands = []
    for year in (now.year, now.year + 1):
        for season in ("2", "5", "8"):
            if datetime.date(year, end_month[season], 28) >= now:
                cands.append(f"2{year % 100:02d}{season}")
    return cands


def probe_term(code):
    res = jsonp("IScript_getSearchresultsAll3", {
        "term": code, "career": "ALL", "subject": "CS",
        "course": "", "attr": "", "keyword": "", "instructor": "",
    }, retries=1)
    return bool(search_results(res))


def search_results(response):
    if not isinstance(response, dict) or not isinstance(response.get("searchResults"), list):
        raise SISResponseError("course response has no searchResults list")
    return response["searchResults"]


def compact_meeting(m):
    return {
        "days": m.get("days", []),
        "start": m.get("meet_start", ""),
        "end": m.get("meet_end", ""),
        "start_min": m.get("meet_start_min"),
    }


def fetch_details(term, class_num):
    d = jsonp("IScript_getResultsDetails", {"term": term, "class_num": class_num})
    out = {}
    for row in d.get("reserved_cap", []):
        if row.get("cap_type") == "Enrollment":
            out["enrolled"] = int(row.get("total") or 0)
            out["cap"] = int(row.get("cap") or 0)
        elif row.get("cap_type") == "Wait List":
            out["wait"] = int(row.get("total") or 0)
            out["wait_cap"] = int(row.get("cap") or 0)
    if "enrolled" not in out:
        out["enrolled"] = int(d.get("enroll_tot") or 0)
        out["cap"] = int(d.get("enroll_cap") or 0)
    if "wait" not in out:
        out["wait"] = int(d.get("wait_tot") or 0)
        out["wait_cap"] = int(d.get("wait_cap") or 0)
    for src, dst in (("note", "note"), ("req", "req"), ("Instruction_mode", "mode"),
                     ("start_date", "start_date"), ("end_date", "end_date"),
                     ("career", "career_desc"), ("addcons_desc", "consent"),
                     ("gradebase_desc", "grading")):
        val = d.get(src)
        if val:
            out[dst] = val
    return out


def fetch_search_rows(term):
    params = {"term": term, "career": "ALL", "subject": "",
              "course": "", "attr": "", "keyword": "", "instructor": ""}
    try:
        return search_results(jsonp("IScript_getSearchresultsAll3", params))
    except SISCapacityError:
        print(f"[{term}] SIS bulk search exhausted its heap; fetching one subject at a time",
              flush=True)

    subjects = jsonp("IScript_getSubjects", {"term": term, "career": "ALL"})
    if not isinstance(subjects, list) or not all(isinstance(row, dict) for row in subjects):
        raise SISResponseError("subject list has an unexpected format")
    codes = sorted({row["value"].strip() for row in subjects
                    if isinstance(row.get("value"), str) and row["value"].strip()})
    if not codes:
        raise SISResponseError("subject list is empty; can't safely replace the catalog")
    rows = []
    seen = set()
    for i, subject in enumerate(codes, 1):
        try:
            batch = search_results(jsonp("IScript_getSearchresultsAll3",
                                         {**params, "subject": subject}))
        except (OSError, ValueError, SISResponseError) as e:
            raise SISResponseError(f"subject {subject}: {error_summary(e)}") from e
        for row in batch:
            key = json.dumps(row, sort_keys=True, separators=(",", ":"))
            if key not in seen:
                seen.add(key)
                rows.append(row)
        if i % 25 == 0 or i == len(codes):
            print(f"[{term}] subject batches {i}/{len(codes)}", flush=True)
    return rows


def build_term(term):
    print(f"[{term}] fetching search dump…", flush=True)
    results = fetch_search_rows(term)
    courses = []
    class_nums = []
    for c in results:
        if c.get("showCourse") == "N":
            continue
        course = {
            "num": c.get("course_num", ""),
            "title": c.get("course_title", ""),
            "career": c.get("acad_career", ""),
            "desc": c.get("desc_long", ""),
            "sections": [],
        }
        for sec in c.get("sections", []):
            for comp in sec.get("components", []):
                if comp.get("showClass") == "N":
                    continue
                instructors, meetings, rooms = [], [], []
                for loc in comp.get("locations", []):
                    name = (loc.get("instructor") or "").strip()
                    if name and name not in instructors:
                        instructors.append(name)
                    room = (loc.get("class_loc") or "").strip()
                    if room and room not in rooms:
                        rooms.append(room)
                    for m in loc.get("meetings", []):
                        cm = compact_meeting(m)
                        if cm not in meetings:
                            meetings.append(cm)
                section = {
                    "sec": comp.get("section_num", ""),
                    "class_num": comp.get("class_num", ""),
                    "component": comp.get("component", ""),
                    "status": comp.get("status", ""),
                    "campus": comp.get("campus", ""),
                    "session": comp.get("session_desc", ""),
                    "units_min": comp.get("unit_min"),
                    "units_max": comp.get("unit_max"),
                    "attrs": comp.get("class_attr", ""),
                    "instructors": instructors,
                    "rooms": rooms,
                    "meetings": meetings,
                }
                course["sections"].append(section)
                if section["class_num"]:
                    class_nums.append(section["class_num"])
        if course["sections"]:
            courses.append(course)

    if not courses:
        raise SISResponseError("full course search returned no publishable courses")
    print(f"[{term}] {len(courses)} courses, {len(class_nums)} sections; "
          f"fetching enrollment details…", flush=True)
    class_nums = list(dict.fromkeys(class_nums))
    details = {}
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as pool:
        futures = {pool.submit(fetch_details, term, n): n for n in class_nums}
        for i, fut in enumerate(concurrent.futures.as_completed(futures)):
            num = futures[fut]
            try:
                details[num] = fut.result()
            except Exception as e:  # noqa: BLE001 - one bad section shouldn't kill the run
                failed += 1
                if failed <= 5:
                    print(f"[{term}] detail fetch failed for {num}: {e}", flush=True)
            if (i + 1) % 500 == 0:
                print(f"[{term}] details {i + 1}/{len(class_nums)}", flush=True)
    if failed:
        print(f"[{term}] {failed} detail fetches failed", flush=True)
    if failed > len(class_nums) // 4:
        raise RuntimeError(f"[{term}] too many detail failures ({failed}); aborting term")

    for course in courses:
        for section in course["sections"]:
            section.update(details.get(section["class_num"], {}))

    return {
        "term": term,
        "label": term_label(term),
        "generated": datetime.datetime.now(datetime.timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "courses": courses,
    }


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    stage = "guest session"
    try:
        establish_session()
        terms = []
        for term in candidate_terms():
            stage = f"term {term} discovery"
            if probe_term(term):
                terms.append(term)
    except (OSError, ValueError, SISResponseError) as e:
        print(f"SIS upstream failure ({stage}): {error_summary(e)}; keeping existing data",
              file=sys.stderr)
        sys.exit(1)
    if not terms:
        print("SIS returned empty search results for all candidate terms; keeping existing data",
              file=sys.stderr)
        sys.exit(1)
    print(f"active terms: {', '.join(terms)}", flush=True)

    # first_seen drives the site's "new semester" banner, so carry it forward;
    # a term already in the index without one predates tracking and isn't "new"
    old_index = {}
    try:
        with open(os.path.join(DATA_DIR, "index.json")) as f:
            old_index = {t["term"]: t for t in json.load(f)}
    except (OSError, ValueError):
        pass
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def first_seen(term):
        if term in old_index:
            return old_index[term].get("first_seen")
        return now

    index = []
    failed_terms = []
    for term in terms:
        try:
            data = build_term(term)
        except Exception as e:  # noqa: BLE001 - keep previous data for a term that fails
            print(f"[{term}] FAILED: {e}", file=sys.stderr)
            failed_terms.append(term)
            continue
        with open(os.path.join(DATA_DIR, f"{term}.json"), "w") as f:
            json.dump(data, f, separators=(",", ":"))
        index.append({"term": term, "label": data["label"],
                      "generated": data["generated"],
                      "first_seen": first_seen(term),
                      "courses": len(data["courses"])})

    if failed_terms:
        print(f"Failed terms: {', '.join(failed_terms)}; not publishing partial data",
              file=sys.stderr)
        sys.exit(1)

    # subject code -> full name, for the subject dropdown; best effort, since the
    # site falls back to bare codes if this file is missing or stale
    subjects = {}
    for term in terms:
        try:
            for s in jsonp("IScript_getSubjects", {"term": term, "career": "ALL"}):
                code, desc = s.get("value", ""), s.get("desc", "")
                name = desc.split(" - ", 1)[1] if " - " in desc else desc
                if code and name:
                    subjects[code] = name
        except Exception as e:  # noqa: BLE001
            print(f"[{term}] subject names unavailable: {e}", file=sys.stderr)
    if subjects:
        with open(os.path.join(DATA_DIR, "subjects.json"), "w") as f:
            json.dump(dict(sorted(subjects.items())), f, separators=(",", ":"))
    with open(os.path.join(DATA_DIR, "index.json"), "w") as f:
        json.dump(index, f, separators=(",", ":"))
    print("done", flush=True)


if __name__ == "__main__":
    main()
