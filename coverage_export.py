"""Screens in Schools — coverage pipeline: survey responses → matched schools → status, KPIs, lists, dashboard JSON.

    # from Qualtrics (daily job):   env QUALTRICS_CLIENT_ID, QUALTRICS_CLIENT_SECRET (OAuth client, scope read:survey_responses),
    #                               QUALTRICS_DATACENTER; QUALTRICS_TOKEN (legacy API token) is used only when no client is set
    python3 coverage_export.py --from-qualtrics [--include-in-progress] --out out

    # from CSV exports (numeric values, 3 header rows) or the synthetic sample:
    python3 coverage_export.py --from-csv student=sample/exports/student.csv --from-csv educator=... --from-csv librarian=... \
        --config sample/config.json --partners sample/partners.csv --out out

Reads   data/schools.csv, data/state_codes.csv (build_schools.py), inputs/channels.csv, inputs/manual_matches.csv,
        inputs/test_responses.txt, partners.csv
Writes  out/coverage-data.json   everything the dashboard shows
        out/schools.csv          canonical table + run-time columns (status, counts, dates, sources)
        out/responses.csv        one row per response: match, channel, validity, coverage_rank (hashes only, no PII)
        out/lists/*.csv          actionable school lists;  out/queue/unmatched.csv  manual-match queue
        out/reports/week-<ISO>.md  the Monday report
Definitions: COVERAGE-DESIGN.md. Only whitelisted fields are requested from Qualtrics; email addresses and IP addresses are never requested.
"""
import argparse
import collections
import csv
import io
import json
import os
import re
import statistics
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

# Days and weeks on the dashboard turn over at midnight Eastern, not UTC (Sadie, Dec 8, 2026): the evening's reports were landing on
# "tomorrow" from 7 pm ET. Response times and "now" are converted to Eastern as they come in, so every .date() below is an Eastern
# calendar date. Timestamps written to the data file stay UTC (iso()); as_of carries the Eastern date.
ET = ZoneInfo("America/New_York")
def et(d):
    return d.astimezone(ET) if d else None

from common import HERE, load_config, load_state_codes, norm_state, parse_dt, iso, read_csv, write_csv, to_int, truthy, glob_match

LEVELS = ["elementary", "middle", "high", "other", "unknown"]
NCES_MSHS = {"Middle", "High", "Secondary"}   # NCES's own level values that count as MS/HS for the hero toggle
EMBEDDED = ["utm_source", "utm_medium", "utm_campaign", "src", "Referer", "Q_URL"]            # names read from a row
EMBEDDED_BY_SURVEY = {"student": ["utm_source", "utm_medium", "utm_campaign", "src", "Referer", "Q_URL"], "educator": ["utm_source", "utm_medium", "utm_campaign", "Referer", "Q_URL"],
                      "librarian": ["utm_source", "utm_medium", "utm_campaign", "Referer", "Q_URL"]}   # names each survey defines
METADATA = ["_recordId", "startDate", "recordedDate", "finished", "progress", "duration", "distributionChannel"]   # never ipAddress; _recordId = the R_ response id

# logical field -> (QID for the API json export, export tag for CSV exports)
FIELDS = {
    "student": {
        "consent": ("QID1", "s_consent"), "grade": ("QID5", "s_grade"), "state": ("QID6", "s_school_state"),
        "nces1": ("QID7", "s_school_name_nces1"), "nces2": ("QID64", "s_school_name_nces2"), "in_nces": ("QID8", "s_school_in_nces"),
        "typed": ("QID10", "s_school_name_typed"), "zip": ("QID11", "s_school_zip"),
        "pol_when": ("QID13", "s_policy_when"), "pol_where": ("QID14", "s_policy_where"),   # the school's phone policy
    },
    "educator": {
        "role_type": ("QID4", "e_role_type"), "state": ("QID7", "e_school_state"), "nces1": ("QID8", "e_school_name_nces1"),
        "nces2": ("QID14", "e_school_name_nces2"), "in_nces": ("QID9", "e_school_in_nces"), "typed": ("QID11", "e_school_name_typed"),
        "zip": ("QID12", "e_school_zip"), "level": ("QID44", "e_role_level"),
        "pol_when": ("QID58", "e_policy_when"), "pol_where": ("QID59", "e_policy_where"),   # middle/high policy
        "pol_tech": ("QID20", "e_tech_access"),                                              # elementary: device access (its policy block)
    },
    "librarian": {
        "role_level": ("QID258", "l_role_level"), "state": ("QID279", "l_school_state"), "nces1": ("QID281", "l_school_name_nces1"),
        "nces2": ("QID286", "l_school_name_nces2"), "in_nces": ("QID282", "l_school_in_nces"), "typed": ("QID284", "l_school_name_typed"),
        "zip": ("QID285", "l_school_zip"), "serves": ("QID411", "l_serves"), "dist_state": ("QID259", "l_dist_state"),
        "pol_when": ("QID295", "l_policy_when"), "pol_where": ("QID296", "l_policy_where"),  # middle/high school librarians only
        # elementary-only librarians skip the phone-policy block and get the "Your View" device questions instead (QSF v28):
        "pol_view_screentime": ("QID414", "l_view_screentime"), "pol_view_hardcopy": ("QID416", "l_view_hardcopy"),
        "pol_view_ban_hw": ("QID417", "l_view_ban_hw"), "pol_view_ban_laptops": ("QID418", "l_view_ban_laptops"),
    },
}
# Marker-only fields: pulled so a "tktk" typed there marks a team test, then discarded. Never written to any output.
MARKER_FIELDS = {
    "student": {"mk_mascot": ("QID31", "s_school_mascot"), "mk_colors": ("QID32", "s_school_colors")},
    "educator": {"mk_policy_text": ("QID57", "e_policy_text")},
    "librarian": {"mk_policy_text": ("QID1", "l_policy_text"), "mk_dist_typed": ("QID264", "l_dist_name_typed"), "mk_dist_nces": ("QID261", "l_dist_name_nces")},
}
def pulled_fields(survey):
    return {**FIELDS[survey], **MARKER_FIELDS.get(survey, {})}
FIELDS["summer"] = {
    "role_type": ("QID1", "Q1role"), "lib_type": ("QID240", "Q240LibType"), "state": ("QID2", "Q2StateSummer"),
    "nces1": ("QID3", "Q3NameNCESSummer"), "in_nces": ("QID4", "Q4InNCESSummer"), "typed": ("QID6", "Q6NameTypedSummer"),
    "zip": ("QID7", "Q7ZipCodeSummer"), "dist_state": ("QID259", "Q259DistrictState"),
    # any of these answered = the respondent gave phone-policy data (librarians on the district path never do)
    "pol_a": ("QID20", "Q20New25When"), "pol_b": ("QID24", "Q24New26When"), "pol_c": ("QID13", "Q13AgreewithModal"),
    "pol_d": ("QID14", "Q14Known25When"), "pol_e": ("QID17", "Q17Known26When"), "pol_f": ("QID41", "Q41NewSchl25Policy"),
    "pol_g": ("QID22", "Q22Writein25Policy"), "pol_h": ("QID44", "Q44Known25Policy"), "pol_i": ("QID16", "Q16Known26Policy"),
}
INVALID_ORDER = ["preview", "before_cycle", "redirected", "unfinished", "test", "ineligible_role", "district_only", "no_policy_data", "no_school",
                 "unmatched", "ambiguous", "speeder"]
API_ROW_KEYS = {}
RESPONSE_COLUMNS = ["response_id", "survey", "start_at", "recorded_at", "finished", "finished_qualtrics", "progress", "duration_s",
                    "distribution_channel", "role", "respondent_level", "state_code", "state_name", "school_string",
                    "school_found", "typed_name_present", "zip_present", "match_status", "ncessch", "match_method",
                    "candidates", "utm_source", "utm_medium", "utm_campaign", "src", "referer_host", "channel", "partner",
                    "valid", "invalid_reason", "flags", "coverage_rank", "week"]
SCHOOL_RUN_COLUMNS = ["cur_valid_reports", "carried_reports_2025", "past_reports_uncounted", "total_reports", "cur_reports_by_role",
                      "first_report_at", "second_report_at", "last_report_at", "newly_represented_at", "reached_two_at",
                      "first_report_channel", "first_report_partner", "second_report_channel", "second_report_partner",
                      "status", "needs_refresh", "pending_ambiguous", "flags"]



def get(values, key):
    """Qualtrics puts text-entry answers under KEY, KEY_TEXT or KEY_1 depending on export type."""
    for k in (key, key + "_TEXT", key + "_1"):
        v = values.get(k)
        if v not in (None, "", []):
            return v
    return ""


def host(url):
    url = (url or "").strip()
    if "://" in url:
        url = url.split("://", 1)[1]
    return url.split("/", 1)[0].lower()


# ----------------------------------------------------------------------------- readers
def read_qualtrics_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rd = csv.reader(fh)
        header = [h.replace("\xa0", " ") for h in next(rd)]
        row2 = next(rd)
        row3 = next(rd)
        rows = []
        if not (row3 and row3[0].startswith("{")):   # not a 3-row Qualtrics header: treat rows 2-3 as data
            rows.extend(dict(zip(header, r)) for r in (row2, row3))
        rows.extend(dict(zip(header, r)) for r in rd)
    return rows


def normalize_csv(survey, rows):
    tags = {k: t for k, (q, t) in pulled_fields(survey).items()}
    out = []
    for r in rows:
        meta = {
            "response_id": r.get("ResponseId", ""), "start_at": et(parse_dt(r.get("StartDate"))),
            "recorded_at": et(parse_dt(r.get("RecordedDate")) or parse_dt(r.get("EndDate")) or parse_dt(r.get("StartDate"))),
            "finished": truthy(r.get("Finished")), "progress": to_int(r.get("Progress")),
            "duration_s": to_int(r.get("Duration (in seconds)", r.get("Duration"))),
            "distribution_channel": (r.get("DistributionChannel") or "").lower() or ("preview" if r.get("Status") == "Survey Preview" else ""),
        }
        ans = {k: get(r, t) for k, t in tags.items()}
        emb = {k: r.get(k, "") for k in EMBEDDED}
        out.append(build(survey, meta, ans, emb))
    return out


def normalize_api(survey, responses):
    out = []
    global API_ROW_KEYS
    if responses:
        API_ROW_KEYS = {"top": sorted(responses[0].keys()), "values_id_like": sorted(k for k in (responses[0].get("values") or {}) if "id" in k.lower())}
    for x in responses:
        v = x.get("values", {})
        meta = {
            # the JSON export carries the R_ id in values._recordId (top-level responseId is absent when fields are whitelisted)
            "response_id": (x.get("responseId") or v.get("_recordId") or x.get("_recordId") or "").strip(), "start_at": et(parse_dt(v.get("startDate"))),
            "recorded_at": et(parse_dt(v.get("recordedDate")) or parse_dt(v.get("endDate")) or parse_dt(v.get("startDate"))),
            "finished": truthy(v.get("finished")), "progress": to_int(v.get("progress")), "duration_s": to_int(v.get("duration")),
            "distribution_channel": (v.get("distributionChannel") or "").lower(),
        }
        ans = {k: get(v, q) for k, (q, t) in pulled_fields(survey).items()}
        emb = {k: v.get(k, "") for k in EMBEDDED}
        out.append(build(survey, meta, ans, emb))
    return out


def build(survey, meta, ans, emb):
    lvl = "unknown"
    role = survey
    if survey == "educator":
        lvl = {1: "elementary", 4: "middle", 5: "high"}.get(to_int(ans.get("level")), "unknown")
    elif survey == "student":
        g = to_int(ans.get("grade"))
        lvl = "middle" if g in (1, 2, 3) else "high" if g in (4, 5, 6, 7) else "unknown"
    elif survey == "summer":
        rt = str(ans.get("role_type") or "")
        role = "librarian" if ("LIBRARIAN" in rt.upper() or to_int(rt) == 2) else "educator"
        lt = str(ans.get("lib_type") or "")
        if role == "librarian" and ("district-wide" in lt.lower() or to_int(lt) == 2):
            role = "district_librarian"
        lvl = "unknown"
    elif survey == "librarian":
        if to_int(ans.get("role_level")) == 0:
            role = "district_librarian"
        s = ans.get("serves")
        picks = set(str(p).strip() for p in (s if isinstance(s, list) else str(s or "").split(","))) - {""}
        lvl = {frozenset({"1"}): "elementary", frozenset({"2"}): "middle", frozenset({"3"}): "high"}.get(frozenset(picks), "mixed" if len(picks) > 1 else "unknown")
    # "tktk" anywhere in the pulled fields is the team's marker for its own test runs
    test_marker = any("tktk" in str(v).lower() for v in list(ans.values()) + list(emb.values()) if v not in (None, ""))
    policy_ok = any(str(ans.get(k) or "").strip() for k in ans if k.startswith("pol_"))
    meta["finished_qualtrics"] = meta["finished"]
    named_school = bool(str(ans.get("nces1") or ans.get("nces2") or ans.get("typed") or "").strip())
    # Complete = named a school AND answered a phone-policy question. Qualtrics' Finished flag is recorded but not required.
    # Librarian branches (decided Oct 26, 2026): district-wide librarians have no school and no policy question, so a submitted
    # response is complete (a valid report that attaches to no school); elementary-only librarians have no policy question on
    # their path but get the device questions (Your View block), which count as their policy block like an elementary educator's
    # device-access question; MS/HS librarians answer the phone-policy questions.
    if survey == "librarian" and role == "district_librarian":
        meta["finished"] = bool(meta["finished_qualtrics"]) or bool(str(ans.get("dist_state") or "").strip())
    else:
        meta["finished"] = policy_ok and named_school   # for elementary-only librarians the policy block is the device "Your View" questions
    return {
        **meta, "survey": survey, "role": role, "respondent_level": lvl, "test_marker": test_marker,
        "state_code": str(ans.get("state") or ans.get("dist_state") or "").strip(),
        "school_string": str(ans.get("nces1") or ans.get("nces2") or "").strip(),
        "school_found": (1 if str(ans.get("in_nces") or "").lower().startswith("yes") else 0 if str(ans.get("in_nces") or "").lower().startswith("no")
                         else (1 if to_int(ans.get("in_nces")) == 6 and survey == "summer" else to_int(ans.get("in_nces")))),
        "policy_answered": policy_ok or (survey == "librarian" and role == "district_librarian"),   # the district path has no policy question
        "typed_name_present": bool(str(ans.get("typed") or "").strip()),
        "typed_name": str(ans.get("typed") or "").strip(),
        "school_zip": re.sub(r"\D", "", str(ans.get("zip") or ""))[:5],
        "zip_present": bool(str(ans.get("zip") or "").strip()),
        "consent": bool(str(ans.get("consent") or "").strip()), "role_type": to_int(ans.get("role_type")),
        "utm_source": (emb.get("utm_source") or "").strip().lower(), "utm_medium": (emb.get("utm_medium") or "").strip().lower(),
        "utm_campaign": (emb.get("utm_campaign") or "").strip().lower(), "src": (emb.get("src") or "").strip().lower(),
        "referer_host": host(emb.get("Referer")),
    }


# Qualtrics refuses a request with 429 when the account or the whole license is over a limit, and now and then answers
# 5xx or not at all. Each request is tried again a few times, further apart each time, and all the waiting in one run
# comes out of one budget, so a run gives up well inside the 15 minutes between triggers instead of stacking up behind
# the next one. A run that gives up exits before anything is written: the published dashboard stays as it was.
RETRY_STATUS = (429, 500, 502, 503, 504)
RETRY_WAITS = (20, 45, 90, 120)          # seconds before tries 2-5 of one request (a Retry-After header wins when longer)
RETRY_BUDGET = 420                       # seconds of waiting allowed in one run, across every request
_retry_waited = 0.0


def qualtrics_request(method, url, what, survey, sleep=time.sleep, **kw):
    """One Qualtrics request with bounded retries. Logs the status code and Qualtrics' own error message only."""
    import requests
    global _retry_waited
    for attempt in range(len(RETRY_WAITS) + 1):
        r, why = None, None
        try:
            r = requests.request(method, url, **kw)
            if r.ok:
                return r
            try:
                msg = r.json()["meta"]["error"]["errorMessage"]
            except Exception:
                msg = "(no message)"
            why = f"Qualtrics returned {r.status_code} while {what} ({survey}): {msg}"
            if r.status_code not in RETRY_STATUS:
                sys.exit(why)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            why = f"Qualtrics did not answer while {what} ({survey}): {type(e).__name__}"
        if attempt == len(RETRY_WAITS):
            sys.exit(f"{why}. Gave up after {attempt + 1} tries; nothing was published.")
        wait = RETRY_WAITS[attempt]
        if r is not None:
            try:
                wait = max(wait, min(300, int(r.headers.get("Retry-After", ""))))
            except (TypeError, ValueError):
                pass
        if _retry_waited + wait > RETRY_BUDGET:
            sys.exit(f"{why}. Gave up: this run has no waiting time left ({int(_retry_waited)}s used); nothing was published.")
        print(f"{why}. Try {attempt + 1} of {len(RETRY_WAITS) + 1}; waiting {wait}s.", flush=True)
        sleep(wait)
        _retry_waited += wait


_QUALTRICS_HEADERS = None


def qualtrics_headers():
    """Headers for the Qualtrics API, worked out once per run. With an OAuth client set (QUALTRICS_CLIENT_ID and
    QUALTRICS_CLIENT_SECRET), a one-hour access token is requested with the client credentials and sent as a Bearer
    token; otherwise the legacy API token is sent. Nothing secret is printed."""
    global _QUALTRICS_HEADERS
    if _QUALTRICS_HEADERS is None:
        import requests
        dc = os.environ["QUALTRICS_DATACENTER"]
        cid, secret = os.environ.get("QUALTRICS_CLIENT_ID", "").strip(), os.environ.get("QUALTRICS_CLIENT_SECRET", "").strip()
        token = os.environ.get("QUALTRICS_TOKEN", "").strip()
        scope = os.environ.get("QUALTRICS_OAUTH_SCOPE", "").strip() or "read:survey_responses"
        if cid and secret:
            r = requests.post(f"https://{dc}.qualtrics.com/oauth2/token", auth=(cid, secret),
                              data={"grant_type": "client_credentials", "scope": scope}, timeout=60)
            try:
                j = r.json()
            except ValueError:
                j = {}
            if not r.ok or not j.get("access_token"):
                why = " ".join(str(j.get(k)) for k in ("error", "error_description") if j.get(k)) or "(no message)"
                sys.exit(f"Qualtrics refused the OAuth client ({r.status_code}) for scope {scope}: {why}")
            print(f"Qualtrics sign-in: OAuth client, scope {j.get('scope') or scope}")
            _QUALTRICS_HEADERS = {"Authorization": "Bearer " + j["access_token"], "Content-Type": "application/json"}
        elif token:
            print("Qualtrics sign-in: legacy API token (no OAuth client set)")
            _QUALTRICS_HEADERS = {"X-API-TOKEN": token, "Content-Type": "application/json"}
        else:
            sys.exit("No Qualtrics credential: set QUALTRICS_CLIENT_ID and QUALTRICS_CLIENT_SECRET (or QUALTRICS_TOKEN)")
    return _QUALTRICS_HEADERS


def qualtrics_export(survey, survey_id, in_progress, sleep=time.sleep):
    dc = os.environ["QUALTRICS_DATACENTER"]
    base, hdr = f"https://{dc}.qualtrics.com/API/v3", qualtrics_headers()
    body = {"format": "json", "compress": True, "questionIds": [q for q, t in pulled_fields(survey).values()],
            "embeddedDataIds": EMBEDDED_BY_SURVEY.get(survey, []), "surveyMetadataIds": METADATA}
    if in_progress:
        body["exportResponsesInProgress"] = True

    r = qualtrics_request("POST", f"{base}/surveys/{survey_id}/export-responses", "starting the export", survey, sleep=sleep,
                          headers=hdr, json=body, timeout=60)
    pid = r.json()["result"]["progressId"]
    deadline = time.time() + 900
    while True:
        pr = qualtrics_request("GET", f"{base}/surveys/{survey_id}/export-responses/{pid}", "checking progress", survey, sleep=sleep,
                               headers=hdr, timeout=60)
        p = pr.json()["result"]
        if p["status"] == "complete":
            break
        if p["status"] == "failed" or time.time() > deadline:
            sys.exit(f"export failed or timed out for {survey}")
        sleep(2)
    f = qualtrics_request("GET", f"{base}/surveys/{survey_id}/export-responses/{p['fileId']}/file", "downloading the file", survey,
                          sleep=sleep, headers=hdr, timeout=300)
    with zipfile.ZipFile(io.BytesIO(f.content)) as z:
        return json.loads(z.read(z.namelist()[0]))["responses"]


# ----------------------------------------------------------------------------- channels
def load_channel_rules(path, partner_slugs):
    rules = []
    for r in read_csv(path):
        rules.append((to_int(r.get("priority")) or 999, r))
    rules.sort(key=lambda x: x[0])

    def assign(resp):
        for _, r in rules:
            ok = True
            for col in ("utm_source", "utm_medium", "utm_campaign", "src", "referer_host"):
                pat = (r.get(col) or "").strip()
                if not pat:
                    continue
                if pat == "@partners":
                    ok = resp["utm_source"] in partner_slugs
                else:
                    ok = glob_match(pat, resp.get(col, ""))
                if not ok:
                    break
            if ok:
                partner = resp["utm_source"] if r["channel"] == "partner" else ""
                return r["channel"], partner
        return "unknown", ""
    return assign


# ----------------------------------------------------------------------------- time helpers
def week_start(d):
    d = d.astimezone(ET).date()
    return d - timedelta(days=d.weekday())


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--data", default=os.path.join(HERE, "data"))
    ap.add_argument("--inputs", default=os.path.join(HERE, "inputs"))
    ap.add_argument("--partners", default=None)
    ap.add_argument("--out", default=os.path.join(HERE, "out"))
    ap.add_argument("--from-csv", action="append", default=[], help="survey=path (student|educator|librarian)")
    ap.add_argument("--from-qualtrics", action="store_true")
    ap.add_argument("--include-in-progress", action="store_true", help="also pull in-progress responses (starts)")
    ap.add_argument("--today", default=None, help="UTC date for 'now' (testing)")
    ap.add_argument("--allow-empty", action="store_true", help="run with no current-cycle responses (before launch): earlier waves only")
    ap.add_argument("--publish-dir", default=None, help="also write the PUBLISHABLE subset here: index.html, assets/, coverage-data.json, lists/state/*.json (never responses.csv)")
    a = ap.parse_args()
    cfg = load_config(a.config)
    now = et(parse_dt(a.today)) if a.today else datetime.now(ET)
    if a.today and len(a.today) == 10:
        y_, m_, d_ = (int(x) for x in a.today.split("-"))
        now = datetime(y_, m_, d_, 23, 59, 59, tzinfo=ET)   # a bare date means the end of that Eastern day
    cycle_start = parse_dt(cfg["cycle_start"])
    test_mode = bool(cfg.get("test_mode"))
    if test_mode:
        cycle_start = parse_dt("2000-01-01T00:00:00Z")   # pre-launch: everything in Qualtrics is test data; show it all
    synthetic = bool(cfg.get("_synthetic"))
    alerts = []   # only for things that are broken or make the data inaccurate (pipeline errors, survey edits, stale inputs, test data)

    # ---- reference data
    schools = read_csv(os.path.join(a.data, "schools.csv"))
    by_id = {s["ncessch"]: s for s in schools}
    # NCES's own level field (Elementary / Middle / High / Secondary / Other ...) for the hero toggle (Sadie, Nov 19, 2026):
    # "Has grades 6-12" is the dashboard's level from the grade span; "NCES classified as MS/HS" is Middle, High or Secondary here.
    nces_lv = {}
    nl_path = os.path.join(a.inputs, "phonebans", "nces_schools_latest.csv")
    if os.path.exists(nl_path):
        nces_lv = {r["ncessch"].zfill(12): (r.get("level") or "").strip() for r in read_csv(nl_path)}
    for s in schools:
        s["nces_level"] = nces_lv.get(s["ncessch"], "")
        s["nces_mshs"] = s["nces_level"] in NCES_MSHS
    fold = lambda t: re.sub(r"\s+", " ", (t or "")).strip().casefold()
    by_key = collections.defaultdict(set)
    for s in schools:
        by_key[(s["state_name"], fold(s["school_name"]))].add(s["ncessch"])
    ov_path = os.path.join(a.inputs, "agency_state_overrides.csv")   # BIE/DoDEA schools moved into states: keep matching under the agency name too
    if os.path.exists(ov_path):
        for r in read_csv(ov_path):
            sid = r["ncessch"].zfill(12)
            if sid in by_id:
                by_key[(norm_state(r["agency"]), fold(by_id[sid]["school_name"]))].add(sid)
    # denominator adjustments (decided Nov 16, 2026): closed schools with no successor leave the eligible set; duplicate NCES ids
    # (same name and city as an open 2024 CCD school) leave it too and their reports and 2025-26 history move to the successor id.
    crosswalk, denom_stats = {}, {"removed": 0, "crosswalked": 0, "history_moved": 0}
    dn_path = os.path.join(a.inputs, "denominator.csv")
    if os.path.exists(dn_path):
        with open(dn_path, encoding="utf-8-sig", newline="") as fh:
            dn_rows = list(csv.DictReader(l for l in fh if not l.startswith("#")))
        for r in dn_rows:
            sid = r["ncessch"].strip().zfill(12); s = by_id.get(sid)
            if not s or not s["eligible"]:
                continue
            if r["action"] == "crosswalk":
                new_id = r["successor_ncessch"].strip().zfill(12); t = by_id.get(new_id)
                if not t or t is s:
                    continue
                crosswalk[sid] = new_id
                s["eligible"], s["ineligible_reason"] = "", "duplicate_id"
                h = to_int(s.get("hist_reports_2025")) or 0
                if h:
                    t["hist_reports_2025"] = str((to_int(t.get("hist_reports_2025")) or 0) + h)
                    t["hist_represented"] = "true" if s.get("hist_represented") == "true" else t.get("hist_represented", "")
                    t["hist_waves"] = ";".join(sorted({w for w in (t.get("hist_waves", "") + ";" + s.get("hist_waves", "")).split(";") if w}))
                    s["hist_reports_2025"], s["hist_represented"], s["hist_waves"] = "0", "", ""
                    denom_stats["history_moved"] += 1
                denom_stats["crosswalked"] += 1
            elif r["action"] == "remove":
                s["eligible"], s["ineligible_reason"] = "", "closed_no_successor"
                denom_stats["removed"] += 1
    dd25 = os.path.join(a.inputs, "phonebans", "nces_dropdown_cities.csv")   # last year's dropdown strings (summer survey still uses them)
    if os.path.exists(dd25):
        from common import STATE_CODE_NAMES
        for r in read_csv(dd25):
            st = norm_state(STATE_CODE_NAMES.get(r["st"].strip().upper(), r["st"]))
            sid = r["ncessch"].strip().zfill(12)
            if sid in by_id:
                by_key[(st, fold(r["school_name"]))].add(sid)
    state_codes = load_state_codes(a.data)
    partners_path = a.partners or os.path.join(a.inputs, "partners.csv")
    partners = {r["partner"].strip().lower(): r for r in read_csv(partners_path) if r.get("partner", "").strip() and r["partner"] != "example-org"} if os.path.exists(partners_path) else {}
    assign_channel = load_channel_rules(os.path.join(a.inputs, "channels.csv"), set(partners))
    manual = {r["response_id"]: r["ncessch"].zfill(12) for r in read_csv(os.path.join(a.inputs, "manual_matches.csv")) if r.get("response_id")}
    test_ids = set()
    tp = os.path.join(a.inputs, "test_responses.txt")
    if os.path.exists(tp):
        for line in open(tp, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "@" not in line:
                test_ids.add(line)

    # ---- responses
    responses = []
    if a.from_qualtrics:
        for survey, sid in cfg["surveys"].items():
            rows = qualtrics_export(survey, sid, False)
            if a.include_in_progress:
                rows += qualtrics_export(survey, sid, True)
            if not rows:
                alerts.append(f"{survey}: Qualtrics returned 0 responses")
            responses += normalize_api(survey, rows)
            print(f"{survey}: {len(rows)} responses pulled")
    for spec in a.from_csv:
        survey, path = spec.split("=", 1)
        rows = read_qualtrics_csv(path)
        responses += normalize_csv(survey, rows)
        print(f"{survey}: {len(rows)} rows read from {os.path.basename(path)}")
    # links the team tags utm_source=test or utm_medium=test are walkthroughs: dropped before anything is counted
    # team tests never reach any count: "tktk" typed in a pulled field, a utm test link, or an id on inputs/test_responses.txt
    is_test = lambda r: (r.get("test_marker") and not test_mode) or r["utm_source"] == "test" or r["utm_medium"] == "test" or r["response_id"] in test_ids
    test_links = sum(1 for r in responses if is_test(r))
    # diagnostic (no ids printed): proves the API rows carry a response id the exclusion list can match against
    test_list_diag = {"listed": len(test_ids), "matched": sum(1 for r in responses if r["response_id"] in test_ids),
                      "rows_with_id": sum(1 for r in responses if (r.get("response_id") or "").startswith("R_")), "rows": len(responses), "api_keys": API_ROW_KEYS}
    print(f"test_responses.txt: {test_list_diag}")
    responses = [r for r in responses if not is_test(r)]
    if not responses and not a.allow_empty:
        sys.exit("no responses: pass --from-qualtrics or --from-csv (or --allow-empty before launch)")

    # ---- state, match, channel
    codebook_misses = collections.Counter()
    for r in responses:
        book = state_codes.get(r["survey"], {})
        r["state_name"] = norm_state(book.get(r["state_code"], "")) if r["state_code"] else ""
        if r["state_code"] and not r["state_name"]:
            from common import state_code_of, STATE_CODE_NAMES
            code = state_code_of(r["state_code"])             # a label instead of a code (choice-text export)
            if code:
                r["state_name"] = norm_state(STATE_CODE_NAMES[code])
            else:
                codebook_misses[(r["survey"], r["state_code"])] += 1
        r["match_status"], r["ncessch"], r["match_method"], r["candidates"] = "", "", "", ""
        if r["role"] == "district_librarian":
            r["match_status"] = "district_only"
        elif r["response_id"] in manual:
            r["match_status"], r["ncessch"], r["match_method"] = "matched", manual[r["response_id"]], "manual"
        elif r["school_string"]:
            sid = r["school_string"].rsplit("[", 1)[-1].rstrip("]").strip() if r["school_string"].endswith("]") else ""
            if len(sid) == 12 and sid.isdigit() and sid in by_id:
                r["match_status"], r["ncessch"], r["match_method"] = "matched", sid, "id_in_string"
            else:
                raw = by_key.get((r["state_name"], fold(r["school_string"])), ())
                cands = sorted({crosswalk.get(c, c) for c in raw})
                if len(cands) == 1:
                    r["match_status"], r["ncessch"], r["match_method"] = "matched", cands[0], "exact" + ("+crosswalk" if any(c in crosswalk for c in raw) else "")
                elif len(cands) > 1:
                    r["match_status"], r["candidates"] = "ambiguous", "|".join(cands)
                else:
                    r["match_status"] = "unmatched"   # string not in the list: the CSV on disk is stale
        elif r["typed_name_present"]:
            r["match_status"] = "unmatched_typed"
        else:
            r["match_status"] = "no_school"
        if r["ncessch"] in crosswalk:   # manual or id-in-string match on a retired duplicate id
            r["ncessch"], r["match_method"] = crosswalk[r["ncessch"]], r["match_method"] + "+crosswalk"
        r["channel"], r["partner"] = assign_channel(r)
        if r["role"] == "student" and not r["utm_source"] and not r["src"] and r["referer_host"].endswith("qualtrics.com"):
            r["channel"] = "redirect_from_educator"
    # typed school names: the team's three stages on every refresh. Stages 1-2 (exact after cleaning) are applied; stage 3 is proposed
    # into the private review queue with its score, never applied without a check pass (see fuzzy_match.py).
    from fuzzy_match import Matcher
    fz = Matcher(schools, a.inputs)
    fuzzy_stats = collections.Counter()
    rej_path = os.path.join(a.inputs, "fuzzy_rejected.txt")
    fuzzy_rejected = {l.strip() for l in open(rej_path, encoding="utf-8")} if os.path.exists(rej_path) else set()
    fuzzy_rejected = {x for x in fuzzy_rejected if x and not x.startswith("#")}
    for r in responses:
        r["fuzzy_stage"] = r["fuzzy_ncessch"] = r["fuzzy_school"] = r["fuzzy_score"] = r["fuzzy_runner_up"] = r["fuzzy_note"] = ""
        if r["match_status"] != "unmatched_typed" or not r.get("typed_name"):
            continue
        f = fz.run(r["typed_name"], r["state_name"], r.get("school_zip", ""))
        if r["response_id"] in fuzzy_rejected and f["stage"] == "3":
            f = dict(f, stage="", ncessch="", school="", score="", runner_up="", note="stage-3 proposal rejected on review (inputs/fuzzy_rejected.txt)")
        if f["stage"] in ("1", "2"):
            r["match_status"], r["ncessch"], r["match_method"] = "matched", crosswalk.get(f["ncessch"], f["ncessch"]), "typed_exact" if f["stage"] == "1" else "typed_zip"
            fuzzy_stats["applied_stage_" + f["stage"]] += 1
        else:
            r["fuzzy_stage"], r["fuzzy_ncessch"], r["fuzzy_school"], r["fuzzy_score"], r["fuzzy_runner_up"], r["fuzzy_note"] = f["stage"], f["ncessch"], f["school"], f["score"], f["runner_up"], f["note"]
            fuzzy_stats["proposed_stage_3" if f["stage"] == "3" else "no_match"] += 1
    if codebook_misses:
        alerts.append("state codes not in state_codes.csv (survey edited?): " + ", ".join(f"{s}:{c}×{n}" for (s, c), n in codebook_misses.most_common(5)))
    unmatched_strings = sum(1 for r in responses if r["match_status"] == "unmatched" and r["school_found"] == 1 and r["finished"])
    if unmatched_strings:
        alerts.append(f"{unmatched_strings} completes picked a dropdown school whose string is not in schools.csv: the dropdown CSV on disk is stale")

    # ---- validity
    def speeder_floor(r):
        # the district-librarian path is two or three questions and the elementary-librarian path has no policy block,
        # so the 60-second floor would throw out genuine responses there
        if r["role"] == "district_librarian":
            return 0
        if r["survey"] == "librarian" and r["respondent_level"] == "elementary":
            return cfg.get("speeder_seconds_short", 25)
        return cfg.get("speeder_seconds", 60)
    responses.sort(key=lambda r: (r["recorded_at"] or datetime.max.replace(tzinfo=timezone.utc), r["response_id"]))
    for r in responses:
        reason, flags = "", []
        if r["distribution_channel"] == "preview":
            reason = "preview"
        elif r["recorded_at"] and r["recorded_at"] < cycle_start:
            reason = "before_cycle"
        elif r["survey"] == "educator" and r["role_type"] not in (1, None):
            reason = "redirected"   # picked student/librarian on the educator survey and was sent to that survey: counted there, not here
        elif not r["finished"]:
            reason = "unfinished"
        elif r["response_id"] in test_ids or (r.get("test_marker") and not test_mode):
            reason = "test"
        elif r["survey"] == "student" and not r["consent"]:
            reason = "ineligible_role"
        elif not r.get("policy_answered", True):
            reason = "no_policy_data"   # unreachable once "complete" requires policy; kept for clarity
        elif r["match_status"] == "no_school":
            reason = "no_school"
        elif r["match_status"] in ("unmatched", "unmatched_typed"):
            reason = "unmatched"
        elif r["match_status"] == "ambiguous":
            reason = "ambiguous"
        elif r["duration_s"] is not None and r["duration_s"] < speeder_floor(r):
            reason = "speeder"
        # Duplicate detection is by Qualtrics response id only (each row is one response); email and IP are never pulled.
        sch = by_id.get(r["ncessch"])
        if sch and sch["level"] not in ("unknown", "other") and r["respondent_level"] not in ("unknown", "mixed", sch["level"]):
            flags.append("respondent_level_mismatch")
        if sch and not sch["eligible"]:
            flags.append("school_out_of_scope")
        r["valid"] = not reason
        r["invalid_reason"] = reason
        r["flags"] = ";".join(flags)
        r["week"] = str(week_start(r["recorded_at"])) if r["recorded_at"] else ""

    # ---- coverage rank per school (chronological), carrying 2025-26 reports forward except for fresh-start levels
    fresh_levels = set(cfg.get("fresh_start_levels", ["elementary"]))
    # Decided Dec 8, 2026 (Angela): students are their own lane, not part of PIF coverage. Only educator and librarian reports make a
    # school covered, get a coverage_rank, or count as "new"; student reports are counted on the Students tab alone.
    cov_surveys = set(cfg.get("coverage_surveys", ["educator", "librarian"]))
    pif = lambda r: r["survey"] in cov_surveys
    per_school = collections.defaultdict(list)
    for r in responses:
        if r["valid"] and r["ncessch"] and pif(r):
            per_school[r["ncessch"]].append(r)
    base_of = {}
    for s in schools:
        hist_n = to_int(s.get("hist_reports_2025")) or 0
        base_of[s["ncessch"]] = 0 if s["level"] in fresh_levels else hist_n
    for sid, rs in per_school.items():
        base = base_of.get(sid, 0)
        for i, r in enumerate(rs, 1):
            r["coverage_rank"] = base + i       # 1 = this report made the school represented for the first time
    pending = collections.Counter()
    for r in responses:
        if r["invalid_reason"] == "ambiguous":
            for c in r["candidates"].split("|"):
                pending[c] += 1

    # ---- school run-time columns
    for s in schools:
        rs = per_school.get(s["ncessch"], [])
        n = len(rs)
        hist_n = to_int(s.get("hist_reports_2025")) or 0
        fresh = s["level"] in fresh_levels
        base = 0 if fresh else hist_n
        total = base + n
        s["cur_valid_reports"] = str(n)
        s["carried_reports_2025"] = str(base)
        s["past_reports_uncounted"] = str(hist_n if fresh else 0)
        s["total_reports"] = str(total)
        s["cur_reports_by_role"] = ";".join(f"{k}:{v}" for k, v in sorted(collections.Counter(r["role"] for r in rs).items()))
        s["first_report_at"] = iso(rs[0]["recorded_at"]) if n else ""
        s["second_report_at"] = iso(rs[1]["recorded_at"]) if n > 1 else ""
        s["last_report_at"] = iso(rs[-1]["recorded_at"]) if n else ""
        # when the school became represented (0 -> 1) and when it reached 2+, counting carried reports
        s["newly_represented_at"] = iso(rs[0]["recorded_at"]) if (n and base == 0) else ""
        s["reached_two_at"] = iso(rs[1 - base]["recorded_at"]) if (base < 2 and n >= 2 - base and n > 0) else ""
        s["first_report_channel"] = rs[0]["channel"] if n else ""
        s["first_report_partner"] = rs[0]["partner"] if n else ""
        s["second_report_channel"] = rs[1]["channel"] if n > 1 else ""
        s["second_report_partner"] = rs[1]["partner"] if n > 1 else ""
        if not s["eligible"]:
            s["status"] = "OUT_OF_SCOPE"
        elif total >= 2:
            s["status"] = "COVERED_2_PLUS"
        elif total == 1:
            s["status"] = "COVERED_1"
        elif fresh and hist_n > 0:
            s["status"] = "STALE_NEEDS_REFRESH"
        else:
            s["status"] = "UNCOVERED"
        s["needs_refresh"] = "true" if (fresh and hist_n > 0 and n == 0 and s["eligible"]) else ""
        s["pending_ambiguous"] = str(pending.get(s["ncessch"], 0))
        fl = []
        if s.get("name_ambiguous"):
            fl.append("name_ambiguous")
        if any(r["match_method"].startswith("manual") for r in rs):
            fl.append("manual_match")
        if any("respondent_level_mismatch" in r["flags"] for r in rs):
            fl.append("respondent_level_mismatch")
        s["flags"] = ";".join(fl)

    # ---- aggregates
    elig = [s for s in schools if s["eligible"]]
    this_wk = week_start(now)
    last_wk = this_wk - timedelta(days=7)

    def block(ss):
        n = len(ss)
        tot = lambda s: int(s["total_reports"])
        cov = [s for s in ss if tot(s) >= 1]
        two = sum(1 for s in ss if tot(s) >= 2)
        carried_only = sum(1 for s in ss if int(s["carried_reports_2025"]) >= 1 and int(s["cur_valid_reports"]) == 0)
        stale = sum(1 for s in ss if s["status"] == "STALE_NEEDS_REFRESH")
        cur_cov = sum(1 for s in ss if int(s["cur_valid_reports"]) >= 1)
        new_cyc = sum(1 for s in ss if s["newly_represented_at"])
        return {"eligible": n, "covered": len(cov), "remaining": n - len(cov), "pct": pct(len(cov), n),
                "covered_this_cycle": cur_cov, "pct_this_cycle": pct(cur_cov, n),
                "carried_only": carried_only, "stale": stale, "past_uncounted": sum(1 for s in ss if int(s["past_reports_uncounted"]) > 0),
                "depth": {"0": n - len(cov), "1": len(cov) - two, "2plus": two},
                "depth_pct": {"0": pct(n - len(cov), n), "1": pct(len(cov) - two, n), "2plus": pct(two, n)},
                "pending_ambiguous": sum(1 for s in ss if int(s["pending_ambiguous"]) > 0 and tot(s) == 0),
                # "up N pts since launch (+M new schools this year)" on the hero (Sadie, Dec 7, 2026): new = first-ever report this cycle;
                # at-launch coverage is today's covered minus those, so carry-forward is the baseline and the rise is this cycle's work.
                "new_this_cycle": new_cyc, "pct_at_launch": pct(len(cov) - new_cyc, n), "pts_since_launch": round(pct(len(cov), n) - pct(len(cov) - new_cyc, n), 1) if n else None}

    coverage = {"overall": block(elig), "by_level": {lv: block([s for s in elig if s["level"] == lv]) for lv in LEVELS},
                "mshs": block([s for s in elig if s["level"] in ("middle", "high")]),
                "mshs_nces": block([s for s in elig if s["nces_mshs"]])}
    coverage["out_of_scope"] = dict(collections.Counter(s["ineligible_reason"] for s in schools if not s["eligible"]))
    role_sch = collections.defaultdict(set)
    for r in responses:
        if r["valid"] and r["ncessch"]:
            role_sch[r["role"]].add(r["ncessch"])
    by_role = {}
    for role in ("student", "educator", "librarian"):
        ids = role_sch.get(role, set())
        rs = [r for r in responses if r["valid"] and (r["role"] == role or (role == "librarian" and r["role"] == "district_librarian"))]
        by_role[role] = {"valid_reports": len(rs), "schools": len(ids),
                         "by_level": {lv: sum(1 for sid in ids if by_id.get(sid, {}).get("level") == lv) for lv in LEVELS},
                         "new_schools": sum(1 for r in rs if r.get("coverage_rank") == 1),
                         "this_week": sum(1 for r in rs if r["week"] == str(this_wk)), "last_week": sum(1 for r in rs if r["week"] == str(last_wk)),
                         "by_survey": dict(collections.Counter(r["survey"] for r in rs)),
                         "top_states": [{"st": st, "schools": n} for st, n in collections.Counter(by_id[sid]["st"] for sid in ids if sid in by_id).most_common(8)],
                         "states": sorted({by_id[sid]["st"] for sid in ids if sid in by_id})}   # every state/territory with at least one school reported by this role
        # level splits (school level from NCES: mshs = middle or high, elementary, other) for the Educators tab's level switch
        lv3 = lambda sid: ("mshs" if by_id.get(sid, {}).get("level") in ("middle", "high") else "elementary" if by_id.get(sid, {}).get("level") == "elementary" else "other")
        per_sch = collections.Counter(r["ncessch"] for r in rs if r["ncessch"])
        by_role[role]["schools_5plus"] = sum(1 for v in per_sch.values() if v >= 5)        # enough responses for a school memo (IRB rule of 5)
        # the role's own coverage, for the Students band (Sadie, Dec 8, 2026): schools with 1 / 2+ reports from this role under both MS/HS
        # definitions, and schools whose first report from this role came this week / last week
        first_at = {}
        for r in sorted(rs, key=lambda r: r["recorded_at"] or now):
            if r["ncessch"] and r["ncessch"] not in first_at: first_at[r["ncessch"]] = r["recorded_at"]
        def role_cov(keep):
            ids_k = [sid for sid in per_sch if sid in by_id and keep(by_id[sid])]
            return {"schools": len(ids_k), "one": sum(1 for sid in ids_k if per_sch[sid] == 1), "two_plus": sum(1 for sid in ids_k if per_sch[sid] >= 2),
                    "new_this_week": sum(1 for sid in ids_k if first_at.get(sid) and week_start(first_at[sid]) == this_wk),
                    "new_last_week": sum(1 for sid in ids_k if first_at.get(sid) and week_start(first_at[sid]) == last_wk)}
        # first report from each state by this role (Sadie, Dec 8, 2026): the Students tab shows a "first report from <state>" card for 24 hours
        st_first = {}
        for sid, t in sorted(first_at.items(), key=lambda kv: kv[1] or now):
            if sid in by_id and by_id[sid]["st"] and by_id[sid]["st"] not in st_first and t:
                st_first[by_id[sid]["st"]] = {"st": by_id[sid]["st"], "state": by_id[sid]["state_name"], "at": iso(t)}
        by_role[role]["state_firsts"] = sorted(st_first.values(), key=lambda x: x["at"], reverse=True)
        # Students only (Sadie, Dec 9, 2026): the survey is 13 and older, so a school whose highest grade is 6 or lower has almost no one
        # who can take it. Those schools leave the student lane's denominator and counts under both definitions. Coverage and the other
        # tabs are untouched. A missing or ungraded top grade is kept.
        def top_grade(s_):
            h = str(s_.get("grade_hi") or "").strip().lower()
            return 0 if h in ("pk", "kg", "k") else int(h) if h.isdigit() else None
        reach = (lambda s_: top_grade(s_) is None or top_grade(s_) >= 7) if role == "student" else (lambda s_: True)
        keep_g = lambda s_: s_["level"] in ("middle", "high") and s_["eligible"] and reach(s_)
        keep_n = lambda s_: s_.get("nces_mshs") and s_["eligible"] and reach(s_)
        by_role[role]["cov"] = {"mshs": role_cov(keep_g), "mshs_nces": role_cov(keep_n)}
        if role == "student":
            for k_, keep_ in (("mshs", keep_g), ("mshs_nces", keep_n)):
                by_role[role]["cov"][k_]["eligible"] = sum(1 for s_ in schools if keep_(s_))
            by_role[role]["cov"]["mshs"]["left_out_k6"] = sum(1 for s_ in schools if s_["level"] in ("middle", "high") and s_["eligible"] and not reach(s_))
            by_role[role]["cov"]["mshs_nces"]["left_out_k6"] = sum(1 for s_ in schools if s_.get("nces_mshs") and s_["eligible"] and not reach(s_))
        by_role[role]["per_school"] = {"mean": round(len(rs) / len(per_sch), 2) if per_sch else None,
                                       "median": statistics.median(per_sch.values()) if per_sch else None,
                                       "max": max(per_sch.values()) if per_sch else None}   # how many reports a school tends to send (Sadie, Dec 8, 2026)
        by_role[role]["schools_this_week"] = len({r["ncessch"] for r in rs if r["ncessch"] and r["week"] == str(this_wk)})
        by_role[role]["schools_last_week"] = len({r["ncessch"] for r in rs if r["ncessch"] and r["week"] == str(last_wk)})
        by_role[role]["valid_by_level"] = dict(collections.Counter(lv3(r["ncessch"]) for r in rs if r["ncessch"]))
        by_role[role]["schools_by_level"] = dict(collections.Counter(lv3(sid) for sid in ids))
        by_role[role]["new_by_level"] = dict(collections.Counter(lv3(r["ncessch"]) for r in rs if r.get("coverage_rank") == 1 and r["ncessch"]))
        by_role[role]["this_week_by_level"] = dict(collections.Counter(lv3(r["ncessch"]) for r in rs if r["week"] == str(this_wk) and r["ncessch"]))
        by_role[role]["last_week_by_level"] = dict(collections.Counter(lv3(r["ncessch"]) for r in rs if r["week"] == str(last_wk) and r["ncessch"]))
        by_role[role]["state_counts"] = {k: [{"st": st, "schools": n} for st, n in collections.Counter(by_id[sid]["st"] for sid in ids if sid in by_id and (k == "all" or lv3(sid) == k)).most_common()]
                                         for k in ("all", "mshs", "elementary")}
        by_role[role]["states_by_level"] = {k: sorted({by_id[sid]["st"] for sid in ids if sid in by_id and (k == "all" or lv3(sid) == k)}) for k in ("all", "mshs", "elementary")}
        # biggest state this week for this role (per level): the state with the most valid reports from the role in the last 7 days
        sd7, sd14 = (now - timedelta(days=6)).date(), (now - timedelta(days=13)).date()
        _win = lambda r, lo, hi: bool(r["recorded_at"]) and lo <= r["recorded_at"].date() <= hi
        spk = {}
        for k in ("all", "mshs", "elementary"):
            rk = [r for r in rs if r["ncessch"] and r["ncessch"] in by_id and (k == "all" or lv3(r["ncessch"]) == k)]
            now7 = collections.Counter(by_id[r["ncessch"]]["st"] for r in rk if _win(r, sd7, now.date()))
            if not now7:
                spk[k] = None
                continue
            st = max(now7, key=lambda x: now7[x])
            in7 = [r for r in rk if by_id[r["ncessch"]]["st"] == st and _win(r, sd7, now.date())]
            rk_st = [r for r in rk if by_id[r["ncessch"]]["st"] == st]
            spk[k] = {"st": st, "state": in7[0]["state_name"], "n": len(in7),
                      "schools": len({r["ncessch"] for r in rk_st}), "schools_new": sum(1 for r in rk_st if r.get("coverage_rank") == 1),
                      "prev": sum(1 for r in rk if by_id[r["ncessch"]]["st"] == st and _win(r, sd14, sd7 - timedelta(days=1))),
                      "new_mshs_7d": sum(1 for r in in7 if r.get("coverage_rank") == 1 and lv3(r["ncessch"]) == "mshs"),
                      "new_elem_7d": sum(1 for r in in7 if r.get("coverage_rank") == 1 and lv3(r["ncessch"]) == "elementary")}
        by_role[role]["spike"] = spk
        # biggest state jump this week, this role only, counted in schools (Sadie, Dec 8, 2026): the state that added the most schools
        # (first report from this role) in the last 7 days, 3 or more, with the week before and the reports behind them
        rk = [r for r in rs if r["ncessch"] and r["ncessch"] in by_id]
        new7 = collections.Counter(by_id[sid]["st"] for sid, t in first_at.items() if sid in by_id and t and sd7 <= t.date() <= now.date())
        newp = collections.Counter(by_id[sid]["st"] for sid, t in first_at.items() if sid in by_id and t and sd14 <= t.date() < sd7)
        if new7 and max(new7.values()) >= 3:
            st = max(new7, key=lambda x: (new7[x], -newp.get(x, 0)))
            in7 = [r for r in rk if by_id[r["ncessch"]]["st"] == st and _win(r, sd7, now.date())]
            by_role[role]["state_jump"] = {"st": st, "state": in7[0]["state_name"] if in7 else st, "new_schools_7d": new7[st], "new_schools_prev": newp.get(st, 0),
                                           "schools_7d": len({r["ncessch"] for r in in7}), "n": len(in7),
                                           "schools_total": sum(1 for sid in per_sch if sid in by_id and by_id[sid]["st"] == st)}
        else:
            by_role[role]["state_jump"] = None
        # reports-per-school buckets (how deep the typical school goes)
        top = sorted(per_sch.values(), reverse=True)
        by_role[role]["per_school"]["top10_reports"] = sum(top[:10])              # concentration: reports from the ten biggest schools
        by_role[role]["per_school"]["buckets"] = {"1": sum(1 for v in per_sch.values() if v == 1), "2_4": sum(1 for v in per_sch.values() if 2 <= v <= 4),
                                                  "5_9": sum(1 for v in per_sch.values() if 5 <= v <= 9), "10plus": sum(1 for v in per_sch.values() if v >= 10)}
    by_role["district_librarian"] = {"reports": sum(1 for r in responses if r["role"] == "district_librarian" and r["valid"])}
    lib_rows = [r for r in responses if r["survey"] == "librarian" and r["distribution_channel"] != "preview"
                and not (r["recorded_at"] and r["recorded_at"] < cycle_start) and (r["school_string"] or r["typed_name_present"] or r["role"] == "district_librarian")]
    by_role["librarian"]["by_branch"] = {
        "district": sum(1 for r in lib_rows if r["role"] == "district_librarian"),
        "elementary_only": sum(1 for r in lib_rows if r["role"] == "librarian" and r["respondent_level"] == "elementary"),
        "mshs": sum(1 for r in lib_rows if r["role"] == "librarian" and r["respondent_level"] in ("middle", "high", "mixed")),
        "valid_district": sum(1 for r in lib_rows if r["valid"] and r["role"] == "district_librarian"),
        "valid_elementary": sum(1 for r in lib_rows if r["valid"] and r["role"] == "librarian" and r["respondent_level"] == "elementary"),
        "valid_mshs": sum(1 for r in lib_rows if r["valid"] and r["role"] == "librarian" and r["respondent_level"] in ("middle", "high", "mixed")),
        "district_by_reason": dict(collections.Counter((r["invalid_reason"] or "valid") + ("" if r["finished_qualtrics"] else " (not submitted)") for r in lib_rows if r["role"] == "district_librarian")),
        "elementary_by_reason": dict(collections.Counter((r["invalid_reason"] or "valid") + ("" if r["finished_qualtrics"] else " (not submitted)") for r in lib_rows if r["role"] == "librarian" and r["respondent_level"] == "elementary")),
        "mshs_by_reason": dict(collections.Counter((r["invalid_reason"] or "valid") + ("" if r["finished_qualtrics"] else " (not submitted)") for r in lib_rows if r["role"] == "librarian" and r["respondent_level"] in ("middle", "high", "mixed"))),
    }
    coverage["by_role"] = by_role

    # new schools (first report) by week / day / level / state / channel
    firsts = [s for s in elig if s["newly_represented_at"]]
    for s in firsts:
        s["_first"] = et(parse_dt(s["newly_represented_at"]))
    twos = [s for s in elig if s["reached_two_at"]]
    for s in twos:
        s["_second"] = et(parse_dt(s["reached_two_at"]))
    for s in firsts:
        s.setdefault("_second", et(parse_dt(s["reached_two_at"])) if s["reached_two_at"] else None)
    weeks_n = cfg.get("weekly_chart_weeks", 12)
    week_list = [w for w in (this_wk - timedelta(days=7 * i) for i in range(weeks_n, -1, -1)) if w >= week_start(cycle_start)]
    weekly = []
    for w in week_list:
        in_w = [s for s in firsts if week_start(s["_first"]) == w]
        weekly.append({"week_start": str(w), "partial": w == this_wk, "new": len(in_w),
                       "by_level": {lv: sum(1 for s in in_w if s["level"] == lv) for lv in LEVELS},
                       "new_mshs_nces": sum(1 for s in in_w if s["nces_mshs"]),
                       "second_reports": sum(1 for s in twos if week_start(s["_second"]) == w),
                       "valid_responses": sum(1 for r in responses if r["valid"] and pif(r) and r["week"] == str(w))})
    daily = []
    # every day since the cycle started (Sadie, Dec 7, 2026: the reports-per-day chart keeps launch on the x-axis instead of a rolling 30 days)
    n_days = max(30, (now.date() - cycle_start.date()).days + 1)
    for i in range(n_days - 1, -1, -1):
        d = (now - timedelta(days=i)).date()
        daily.append({"date": str(d), "new": sum(1 for s in firsts if s["_first"].date() == d),
                      "valid_responses": sum(1 for r in responses if r["valid"] and pif(r) and r["recorded_at"] and r["recorded_at"].date() == d)})
    complete_weeks = [w for w in weekly if not w["partial"]][-cfg.get("rolling_weeks", 4):]
    rolling = statistics.mean([w["new"] for w in complete_weeks]) if complete_weeks else 0.0
    new_this = next((w["new"] for w in weekly if w["week_start"] == str(this_wk)), 0)
    new_last = next((w["new"] for w in weekly if w["week_start"] == str(last_wk)), 0)
    prev_wk = next((w["new"] for w in weekly if w["week_start"] == str(last_wk - timedelta(days=7))), 0)

    def weeks_to_full(remaining, rate):
        return round(remaining / rate, 1) if rate else None

    level_rolling = {lv: (statistics.mean([w["by_level"][lv] for w in complete_weeks]) if complete_weeks else 0.0) for lv in LEVELS}
    target = parse_dt(cfg.get("target_date")) if cfg.get("target_date") else None
    weeks_left = max(0.0, (target - now).total_seconds() / (7 * 86400)) if target else None
    needed = round(coverage["overall"]["remaining"] / weeks_left) if weeks_left else None
    pace = {"target_date": cfg.get("target_date"), "weeks_left": round(weeks_left, 1) if weeks_left is not None else None,
            "needed_per_week": needed, "current_per_week": round(rolling),
            "pct_of_needed": pct(rolling, needed) if needed else None,
            "by_level": {lv: {"needed_per_week": (round(coverage["by_level"][lv]["remaining"] / weeks_left) if weeks_left else None),
                              "current_per_week": round(level_rolling[lv])} for lv in LEVELS}}
    velocity = {
        "pace": pace,
        "this_week": {"week_start": str(this_wk), "new": new_this, "days_elapsed": (now.date() - this_wk).days + 1},
        "last_week": {"week_start": str(last_wk), "new": new_last, "pct_change_vs_prev": pct(new_last - prev_wk, prev_wk) if prev_wk else None},
        "rolling_avg_weekly_new": round(rolling, 1),
        "weeks_to_full": {"overall": weeks_to_full(coverage["overall"]["remaining"], rolling),
                          "by_level": {lv: weeks_to_full(coverage["by_level"][lv]["remaining"], level_rolling[lv]) for lv in LEVELS}},
        "weekly": weekly, "daily": daily,
    }
    gaps = [(s["_second"] - s["_first"]).total_seconds() / 86400 for s in firsts if s.get("_second")]
    depth = {"one_report": coverage["overall"]["depth"]["1"], "two_plus": coverage["overall"]["depth"]["2plus"],
             "new_two_plus_this_week": sum(1 for s in twos if week_start(s["_second"]) == this_wk),
             "new_two_plus_last_week": sum(1 for s in twos if week_start(s["_second"]) == last_wk),
             "median_days_first_to_second": round(statistics.median(gaps), 1) if gaps else None}

    # states
    states = []
    for st_name in sorted({s["state_name"] for s in elig}):
        ss = [s for s in elig if s["state_name"] == st_name]
        b = block(ss)
        states.append({"state": st_name, "st": ss[0]["st"], **{k: b[k] for k in ("eligible", "covered", "remaining", "pct", "stale")},
                       "one": b["depth"]["1"], "two_plus": b["depth"]["2plus"],
                       "new_this_week": sum(1 for s in ss if s["newly_represented_at"] and week_start(parse_dt(s["newly_represented_at"])) == this_wk),
                       "new_last_week": sum(1 for s in ss if s["newly_represented_at"] and week_start(parse_dt(s["newly_represented_at"])) == last_wk),
                       "by_level": {lv: {"eligible": sum(1 for s in ss if s["level"] == lv), "covered": sum(1 for s in ss if s["level"] == lv and int(s["total_reports"]) >= 1),
                                         "two_plus": sum(1 for s in ss if s["level"] == lv and int(s["total_reports"]) >= 2),
                                         "stale": sum(1 for s in ss if s["level"] == lv and s["status"] == "STALE_NEEDS_REFRESH")} for lv in LEVELS}})
    nat = coverage["overall"]["pct"] or 0
    lagging = {x["state"] for x in states if x["pct"] is not None and x["pct"] < nat - cfg.get("lagging_state_gap_points", 10)}
    for x in states:
        x["lagging"] = x["state"] in lagging

    # channels / partners funnel
    def funnel(rs):
        comp = [r for r in rs if r["finished"] and r["distribution_channel"] != "preview" and (not r["recorded_at"] or r["recorded_at"] >= cycle_start)]
        val = [r for r in comp if r["valid"]]
        new = sum(1 for r in val if r.get("coverage_rank") == 1 and r["ncessch"] and by_id[r["ncessch"]]["eligible"])
        sec = sum(1 for r in val if r.get("coverage_rank") == 2 and r["ncessch"] and by_id[r["ncessch"]]["eligible"])
        red = sum(1 for r in val if (r.get("coverage_rank") or 0) >= 3)
        return {"starts": len(rs), "completes": len(comp), "valid": len(val), "matched": sum(1 for r in val if r["ncessch"]),
                "new_schools": new, "second_reports": sec, "redundant": red,
                "conv_start_complete": pct(len(comp), len(rs)), "conv_complete_valid": pct(len(val), len(comp)), "conv_valid_new": pct(new, len(val)),
                "by_level_new": {lv: sum(1 for r in val if r.get("coverage_rank") == 1 and r["ncessch"] and by_id[r["ncessch"]]["level"] == lv) for lv in LEVELS},
                "new_mshs_nces": sum(1 for r in val if r.get("coverage_rank") == 1 and r["ncessch"] and by_id[r["ncessch"]]["nces_mshs"])}
    in_cycle = [r for r in responses if not (r["recorded_at"] and r["recorded_at"] < cycle_start) and r["distribution_channel"] != "preview" and r["invalid_reason"] != "redirected"]
    in_cycle_pif = [r for r in in_cycle if pif(r)]   # the outreach funnel and channels are the educator + librarian lane
    channels = []
    for ch in sorted({r["channel"] for r in in_cycle_pif}):
        rs = [r for r in in_cycle_pif if r["channel"] == ch]
        channels.append({"channel": ch, **funnel(rs), "new_this_week": sum(1 for r in rs if r["valid"] and r.get("coverage_rank") == 1 and r["week"] == str(this_wk)),
                         "new_last_week": sum(1 for r in rs if r["valid"] and r.get("coverage_rank") == 1 and r["week"] == str(last_wk))})
    channels.sort(key=lambda c: (-c["new_schools"], -c["valid"]))
    partner_rows = []
    for slug, p in partners.items():
        rs = [r for r in in_cycle if r["partner"] == slug]
        f = funnel(rs)
        stage = "activated" if p.get("activated_on") else "agreed" if p.get("agreed_on") else "contacted" if p.get("contacted_on") else "identified"
        val = [r for r in rs if r["valid"]]
        cost = float(p["cost_usd"]) if p.get("cost_usd") else None
        hours = float(p["staff_hours"]) if p.get("staff_hours") else None
        partner_rows.append({"partner": slug, "display_name": p.get("display_name") or slug, "type": p.get("type", ""), "owner": p.get("owner", ""),
                             "stage": stage, "contacted_on": p.get("contacted_on", ""), "agreed_on": p.get("agreed_on", ""), "activated_on": p.get("activated_on", ""),
                             "expected_levels": p.get("expected_levels", ""), "expected_states": p.get("expected_states", ""), **f,
                             "states_reached": sorted({by_id[r["ncessch"]]["st"] for r in val if r["ncessch"]}),
                             "levels_reached": sorted({by_id[r["ncessch"]]["level"] for r in val if r["ncessch"]}),
                             "cost_usd": cost, "staff_hours": hours,
                             "cost_per_valid": round(cost / f["valid"], 2) if cost and f["valid"] else None,
                             "cost_per_new_school": round(cost / f["new_schools"], 2) if cost and f["new_schools"] else None,
                             "hours_per_new_school": round(hours / f["new_schools"], 2) if hours and f["new_schools"] else None})
    partner_rows.sort(key=lambda x: (-x["new_schools"], x["partner"]))

    for role in ("student", "educator", "librarian"):
        role_rs = [r for r in responses if r["valid"] and (r["role"] == role or (role == "librarian" and r["role"] == "district_librarian"))]
        lv3 = lambda sid: ("mshs" if by_id.get(sid, {}).get("level") in ("middle", "high") else "elementary" if by_id.get(sid, {}).get("level") == "elementary" else "other")
        role_first = {}   # the week of each school's first report from this role (new schools per week on the Students Pace card)
        for r in sorted((r for r in role_rs if r["ncessch"] and r["recorded_at"]), key=lambda r: r["recorded_at"]):
            role_first.setdefault(r["ncessch"], r["week"])
        by_role[role]["weekly"] = [{"week_start": w["week_start"], "partial": w["partial"],
                                    "reports": sum(1 for r in role_rs if r["week"] == w["week_start"]),
                                    "schools": len({r["ncessch"] for r in role_rs if r["week"] == w["week_start"] and r["ncessch"]}),
                                    "new_schools": sum(1 for wk_ in role_first.values() if wk_ == w["week_start"]),
                                    "mean_per_school": (lambda n_, k_: round(n_ / k_, 2) if k_ else None)(sum(1 for r in role_rs if r["week"] == w["week_start"]), len({r["ncessch"] for r in role_rs if r["week"] == w["week_start"] and r["ncessch"]})),
                                    "by_level": dict(collections.Counter(lv3(r["ncessch"]) for r in role_rs if r["week"] == w["week_start"] and r["ncessch"]))} for w in weekly]
        day0 = max(cycle_start.date(), (now - timedelta(days=120)).date())
        by_role[role]["daily"] = [{"date": str(dd), "valid": sum(1 for r in role_rs if r["recorded_at"] and r["recorded_at"].date() == dd),
                                   "new": sum(1 for r in role_rs if r.get("coverage_rank") == 1 and r["recorded_at"] and r["recorded_at"].date() == dd),
                                   "new_by_level": dict(collections.Counter(lv3(r["ncessch"]) for r in role_rs if r.get("coverage_rank") == 1 and r["ncessch"] and r["recorded_at"] and r["recorded_at"].date() == dd)),
                                   "by_level": dict(collections.Counter(lv3(r["ncessch"]) for r in role_rs if r["ncessch"] and r["recorded_at"] and r["recorded_at"].date() == dd))}
                                  for dd in (day0 + timedelta(days=i) for i in range((now.date() - day0).days + 1))]
    # ---- overview extras: pace detail, 4-week sources, callouts (rule engine, COVERAGE-DESIGN.md §7)
    pace["pts_per_week"] = round(100.0 * rolling / coverage["overall"]["eligible"], 2) if coverage["overall"]["eligible"] else None
    pace["projected_full_date"] = (now + timedelta(weeks=coverage["overall"]["remaining"] / rolling)).strftime("%Y-%m-%d") if rolling else None
    four_wk_start = (now - timedelta(days=29)).date()   # "last 30 days" window for the strip and the source table
    recent = [r for r in in_cycle if r["recorded_at"] and r["recorded_at"].date() >= four_wk_start]
    channels_4w = []
    for ch in sorted({r["channel"] for r in recent}):
        rs = [r for r in recent if r["channel"] == ch]
        f = funnel(rs)
        channels_4w.append({"channel": ch, "valid": f["valid"], "new_schools": f["new_schools"], "conv_valid_new": f["conv_valid_new"]})
    channels_4w.sort(key=lambda c: (-c["new_schools"], -c["valid"]))
    # ---- utm sources: every link the team sends carries utm_source / utm_medium / utm_campaign (the site passes them through)
    def clean_tag(v):
        v = "".join(ch for ch in (v or "") if ch.isprintable()).strip().lower()
        return v[:40]
    def src_label(r):
        return clean_tag(r["utm_source"]) or clean_tag(r["src"]) or "untagged"   # the site's own redirect hides the referer, so no inference from it
    def source_rows(rs, key, fields):
        groups = collections.defaultdict(list)
        for r in rs:
            groups[key(r)].append(r)
        out = []
        for k, g in groups.items():
            f = funnel(g)
            val = [r for r in g if r["valid"]]
            seen = [r["recorded_at"] for r in g if r["recorded_at"]]
            out.append({**dict(zip(fields, k if isinstance(k, tuple) else (k,))), **f,
                        "by_survey": dict(collections.Counter(r["survey"] for r in val)),
                        "schools": len({r["ncessch"] for r in val if r["ncessch"]}),
                        "states": sorted({by_id[r["ncessch"]]["st"] for r in val if r["ncessch"] and r["ncessch"] in by_id}),
                        "this_week": sum(1 for r in val if r["week"] == str(this_wk)), "last_week": sum(1 for r in val if r["week"] == str(last_wk)),
                        "new_this_week": sum(1 for r in val if r.get("coverage_rank") == 1 and r["week"] == str(this_wk) and r["ncessch"] and by_id[r["ncessch"]]["eligible"]),   # same rule as new_schools
                        "first_seen": min(seen).strftime("%Y-%m-%d") if seen else None, "last_seen": max(seen).strftime("%Y-%m-%d") if seen else None})
        out.sort(key=lambda x: (-x["valid"], -x["new_schools"], -x["starts"], x[fields[0]]))
        return out
    link_of = lambda r: (src_label(r), clean_tag(r.get("utm_medium")) or "", clean_tag(r.get("utm_campaign")) or "")   # one tracking link
    lv3 = lambda sid: ("mshs" if by_id.get(sid, {}).get("level") in ("middle", "high") else "elementary" if by_id.get(sid, {}).get("level") == "elementary" else "other")
    def role_sources(survey):
        rs_s = [r for r in in_cycle if r["survey"] == survey]
        rows = source_rows(rs_s, src_label, ["source"])
        for x in rows:   # valid reports by school level, for the Educators tab
            x["valid_by_level"] = dict(collections.Counter(lv3(r["ncessch"]) for r in rs_s if r["valid"] and r["ncessch"] and src_label(r) == x["source"]))
        # schools whose first report from this survey came through each source (Sadie, Dec 8, 2026: the Students source table's "New schools").
        # Each school is credited once, to the source of its earliest valid report, so the column sums to the survey's school count.
        first_by = {}
        for r in sorted((r for r in rs_s if r["valid"] and r["ncessch"] and r["recorded_at"]), key=lambda r: r["recorded_at"]):
            first_by.setdefault(r["ncessch"], r)
        fs = collections.Counter(src_label(r) for r in first_by.values())
        fsw = collections.Counter(src_label(r) for r in first_by.values() if r["week"] == str(this_wk))
        for x in rows:
            x["first_schools"], x["first_schools_this_week"] = fs.get(x["source"], 0), fsw.get(x["source"], 0)
        # the same columns for each tracking link (source · medium · campaign), so a source row can open into its links (Sadie, Dec 15, 2026)
        camp_rows = source_rows(rs_s, link_of, ["source", "medium", "campaign"])
        lvl_by = collections.defaultdict(collections.Counter)
        for r in rs_s:
            if r["valid"] and r["ncessch"]:
                lvl_by[link_of(r)][lv3(r["ncessch"])] += 1
        fl = collections.Counter(link_of(r) for r in first_by.values())
        flw = collections.Counter(link_of(r) for r in first_by.values() if r["week"] == str(this_wk))
        for x in camp_rows:
            k = (x["source"], x["medium"], x["campaign"])
            x["valid_by_level"] = dict(lvl_by.get(k, {}))
            x["first_schools"], x["first_schools_this_week"] = fl.get(k, 0), flw.get(k, 0)
        top = [x["source"] for x in rows[:6]]
        return {"tagged_share": pct(sum(1 for r in rs_s if clean_tag(r["utm_source"]) or clean_tag(r["src"])), len(rs_s)),
                "by_source": rows,
                "by_medium": source_rows(rs_s, lambda r: clean_tag(r["utm_medium"]) or "none", ["medium"]),
                "campaigns": camp_rows,
                "weekly": [{"week_start": w["week_start"], "partial": w["partial"],
                            "by_source": {sl: sum(1 for r in rs_s if r["valid"] and r["week"] == w["week_start"] and src_label(r) == sl) for sl in top},
                            "other": sum(1 for r in rs_s if r["valid"] and r["week"] == w["week_start"] and src_label(r) not in top)} for w in weekly]}
    roles_src = {sv: role_sources(sv) for sv in ("student", "educator", "librarian")}
    sources = {
        "all": source_rows(in_cycle, src_label, ["source"]),
        "tagged_share": pct(sum(1 for r in in_cycle if clean_tag(r["utm_source"]) or clean_tag(r["src"])), len(in_cycle)),
        "roles": roles_src, "student": roles_src["student"]}
    # ---- one tracking link at a time (Sadie, Dec 15, 2026): each source · medium · campaign with its own totals, states and days, so the
    # page can open a single link instead of lumping a morning's sends together. Counts only: no school names, no respondent-level rows.
    # "New schools" follows each lane's own rule: for educators and librarians, schools this link put on the coverage map; for students,
    # schools whose first student report came through this link.
    three = [r for r in in_cycle if r["survey"] in ("student", "educator", "librarian")]
    first_stu = {}
    for r in sorted((r for r in three if r["survey"] == "student" and r["valid"] and r["ncessch"] and r["recorded_at"]), key=lambda r: r["recorded_at"]):
        first_stu.setdefault(r["ncessch"], r["response_id"])
    first_stu_ids = set(first_stu.values())
    is_new = lambda r: bool(r["valid"] and r["ncessch"] and ((r["response_id"] in first_stu_ids) if r["survey"] == "student"
                            else (r.get("coverage_rank") == 1 and by_id[r["ncessch"]]["eligible"])))
    link_groups = collections.defaultdict(list)
    for r in three:
        if src_label(r) != "untagged":
            link_groups[link_of(r)].append(r)
    links = []
    for k, g in link_groups.items():
        val = [r for r in g if r["valid"]]
        per = {}
        for sv in ("student", "educator", "librarian"):
            gs = [r for r in g if r["survey"] == sv]
            if gs:
                vs = [r for r in gs if r["valid"]]
                nw = [r for r in vs if is_new(r)]
                per[sv] = {"starts": len(gs), "valid": len(vs), "schools": len({r["ncessch"] for r in vs if r["ncessch"]}), "new_schools": len(nw),
                           "new_mshs": sum(1 for r in nw if lv3(r["ncessch"]) == "mshs"), "new_elementary": sum(1 for r in nw if lv3(r["ncessch"]) == "elementary")}
        days = collections.defaultdict(lambda: [0, 0, 0, 0, 0])   # starts, student valid, educator valid, librarian valid, new schools
        for r in g:
            at = r["recorded_at"] or r["start_at"]
            if not at:
                continue
            v = days[str(at.date())]
            v[0] += 1
            if r["valid"]:
                v[{"student": 1, "educator": 2, "librarian": 3}[r["survey"]]] += 1
                v[4] += is_new(r)
        st_n = collections.Counter(by_id[r["ncessch"]]["st"] for r in val if r["ncessch"] and r["ncessch"] in by_id)
        links.append({"source": k[0], "medium": k[1], "campaign": k[2], "starts": len(g), "valid": len(val),
                      "schools": len({r["ncessch"] for r in val if r["ncessch"]}), "new_schools": sum(1 for r in val if is_new(r)),
                      "surveys": per, "states": [{"st": st, "n": n} for st, n in st_n.most_common()],
                      "this_week": sum(1 for r in val if r["week"] == str(this_wk)),
                      "first_seen": min(days) if days else None, "last_seen": max(days) if days else None,
                      "daily": [[dd] + days[dd] for dd in sorted(days)]})
    links.sort(key=lambda x: (-x["valid"], -x["starts"], x["source"], x["medium"], x["campaign"]))
    callouts = []
    outreach_path = os.path.join(a.inputs, "outreach.csv")
    outreach = [r for r in read_csv(outreach_path)] if os.path.exists(outreach_path) else []
    for o in outreach:
        o["state_name"] = norm_state(STATE_CODE_NAMES.get(o.get("state", "").strip().upper(), "")) if o.get("state") else ""
    def outreach_for(st_name, lo, hi, audience=None):
        """Outreach sent in [lo, hi] that could explain responses in st_name: same-state sends first, then national ones."""
        hits = []
        for o in outreach:
            try:
                od = datetime.fromisoformat(o["date"]).date()
            except ValueError:
                continue
            if not (lo <= od <= hi):
                continue
            if o["state_name"] and o["state_name"] != st_name:
                continue
            if audience and o.get("audience") not in (audience, "all", ""):
                continue
            hits.append((0 if o["state_name"] else 1, od, o))
        return [o for _, _, o in sorted(hits, key=lambda x: (x[0], x[1]))]
    # (a) average daily valid responses, last 7 days vs the 7 before
    valid_by_day = {x["date"]: x["valid_responses"] for x in daily}
    last7 = [valid_by_day.get(str((now - timedelta(days=i)).date()), 0) for i in range(0, 7)]
    prev7 = [valid_by_day.get(str((now - timedelta(days=i)).date()), 0) for i in range(7, 14)]
    avg7, avgp = sum(last7) / 7.0, sum(prev7) / 7.0
    if sum(last7) or sum(prev7):
        delta = pct(avg7 - avgp, avgp) if avgp else None
        callouts.append({"rule": "avg_daily_responses", "at_stake": 0, "stat": f"{avg7:,.0f}",
                         "title": "valid reports per day, last 7 days.",
                         "body": f"{sum(last7):,} valid reports in the last 7 days" + (f", {'up' if delta >= 0 else 'down'} {abs(delta):.0f}% on the 7 days before." if delta is not None else " (first week of responses)."),
                         "action": "Data quality", "target": "quality"})
    # (b) spike by place: a state whose valid reports in the last 7 days are at least 3x the 7 days before (min 20)
    def in_window(r, lo, hi):
        return r["recorded_at"] and lo <= r["recorded_at"].date() <= hi
    d7, d14 = (now - timedelta(days=6)).date(), (now - timedelta(days=13)).date()
    by_state_now = collections.Counter(r["state_name"] for r in responses if r["valid"] and pif(r) and in_window(r, d7, now.date()))      # educator + librarian lane
    by_state_prev = collections.Counter(r["state_name"] for r in responses if r["valid"] and pif(r) and in_window(r, d14, d7 - timedelta(days=1)))
    spikes = []
    for st_name, n in by_state_now.items():
        prev = by_state_prev.get(st_name, 0)
        if n >= 20 and n >= 3 * max(prev, 1):
            spikes.append((n / max(prev, 1), st_name, n, prev))
    if spikes:
        ratio, st_name, n, prev = max(spikes)
        rs_st = [r for r in responses if r["valid"] and pif(r) and r["state_name"] == st_name and in_window(r, d7, now.date())]
        top_d = collections.Counter(by_id[r["ncessch"]].get("district") or "" for r in rs_st if r["ncessch"]).most_common(1)
        top_c = collections.Counter(by_id[r["ncessch"]].get("city") or "" for r in rs_st if r["ncessch"]).most_common(1)
        city = top_c[0][0] if top_c and top_c[0][0] else ""
        where = ", ".join(x for x in [top_d[0][0] if top_d and top_d[0][0] else "", city.title() if city.isupper() else city] if x)
        causes = outreach_for(st_name, (now - timedelta(days=13)).date(), now.date())
        cause_txt = ("Likely: " + "; ".join(f"{o['label']} ({o['date'][5:]})" for o in causes[:2]) + ". ") if causes else "Nothing in the outreach tracker for this state in the last two weeks. "
        mshs_new_7d = sum(1 for r in rs_st if r.get("coverage_rank") == 1 and r["ncessch"] and by_id[r["ncessch"]]["level"] in ("middle", "high"))
        callouts.append({"rule": "response_spike", "at_stake": 0, "stat": f"{n:,}", "state": st_name, "ratio": round(ratio, 1), "prev": prev, "mshs_new_7d": mshs_new_7d,
                         "title": f"reports from {st_name} in the last 7 days, {ratio:.0f}x the week before.",
                         "body": (f"Most from {where}. " if where else "") + cause_txt,
                         "action": f"Gaps: {st_name}", "target": f"gaps?state={by_id[rs_st[0]['ncessch']]['st'] if rs_st and rs_st[0]['ncessch'] else ''}"})
    elif sum(by_state_now.values()) or sum(by_state_prev.values()):
        callouts.append({"rule": "response_spike", "at_stake": 0, "stat": "—", "title": "No state spiked this week.",
                         "body": "A spike is a state with at least 20 valid reports in 7 days and 3x the week before.", "action": "Gaps", "target": "gaps"})
    # outreach sends with the valid reports in the matching state/audience in the 7 days after vs the 7 before
    outreach_rows = []
    outreach = [o for o in outreach if o.get("date") or o.get("standing") == "true"]
    for o in outreach:
        try:
            od = datetime.fromisoformat(o["date"]).date()
        except ValueError:
            if o.get("standing") == "true":   # published as state + generic label only, no date, so the page can list what each state promised
                outreach_rows.append({"date": "", "state": o.get("state", ""), "state_name": o["state_name"], "type": o.get("type", ""), "audience": o.get("audience") or "",
                                      "label": o.get("label", ""), "campaign": "", "after_7d": None, "before_7d": None, "tagged": 0, "standing": True})
            continue
        aud = o.get("audience") or ""
        def cnt(lo, hi):
            return sum(1 for r in responses if r["valid"] and in_window(r, lo, hi)
                       and (not o["state_name"] or r["state_name"] == o["state_name"])
                       and (aud in ("", "all") or r["survey"] == aud or (aud == "librarian" and r["survey"] == "librarian")))
        after = cnt(od, od + timedelta(days=6)) if od <= now.date() else None
        before = cnt(od - timedelta(days=7), od - timedelta(days=1)) if od <= now.date() else None
        tagged = sum(1 for r in responses if r["valid"] and o.get("campaign") and r.get("utm_campaign") == o["campaign"])
        outreach_rows.append({"date": o["date"], "state": o.get("state", ""), "state_name": o["state_name"], "type": o.get("type", ""), "audience": aud,
                              "label": o.get("label", ""), "campaign": o.get("campaign", ""), "after_7d": after, "before_7d": before,
                              "tagged_reports": tagged if o.get("campaign") else None, "days_elapsed": (now.date() - od).days})
    # ---- spikes in the last 30 days, through three lenses: a state, a utm tag (anywhere), or the whole country, whose valid reports
    # on a day are at least 3x the average over the prior 14 days. Consecutive spike days merge into one event. Each event says what
    # explains it: the tag itself, the utm tags on its reports, a send on the outreach tracker in the week before, or "unknown".
    d30 = (now - timedelta(days=29)).date()
    valr = [r for r in responses if r["valid"] and r["recorded_at"] and r["survey"] in ("student", "educator", "librarian")]
    tag_of = lambda r: (src_label(r), clean_tag(r.get("utm_medium")), clean_tag(r.get("utm_campaign")))
    tag_txt = lambda k: " · ".join(x for x in k if x)
    by_sd, by_td, by_d = collections.defaultdict(list), collections.defaultdict(list), collections.defaultdict(list)
    by_schd = collections.defaultdict(list)
    for r in valr:
        dd = r["recorded_at"].date()
        if r["ncessch"] in by_id:
            by_schd[(r["ncessch"], dd)].append(r)
        by_sd[(r["state_name"], dd)].append(r)
        by_d[dd].append(r)
        if src_label(r) != "untagged":
            by_td[(tag_of(r), dd)].append(r)
    def scan(rows_on, min_n):
        found, run = [], None
        for i in range((now.date() - d30).days + 1):
            dd = d30 + timedelta(days=i)
            n = len(rows_on(dd))
            base = sum(len(rows_on(dd - timedelta(days=k))) for k in range(1, 15)) / 14.0
            if n >= min_n and n >= 3 * max(base, 1):
                if run and run["end"] == dd - timedelta(days=1):
                    run["end"] = dd; run["base"] = min(run["base"], base)
                else:
                    run = {"start": dd, "end": dd, "base": base}; found.append(run)
        # a tag or state that keeps spiking with a quiet day or two in between is one story, not several
        merged = []
        for run in found:
            if merged and (run["start"] - merged[-1]["end"]).days <= 3:
                merged[-1]["end"] = run["end"]; merged[-1]["base"] = min(merged[-1]["base"], run["base"])
            else:
                merged.append(run)
        return merged
    events = []
    for st_name in sorted({r["state_name"] for r in valr if r["state_name"]}):
        for ev in scan(lambda dd, s_=st_name: by_sd.get((s_, dd), []), 8):
            events.append({**ev, "kind": "state", "key": st_name})
    for tg in sorted({k[0] for k in by_td}):
        for ev in scan(lambda dd, t_=tg: by_td.get((t_, dd), []), 8):
            events.append({**ev, "kind": "utm", "key": tg})
    # one row per utm tag (Sadie, Dec 8, 2026): an ad that runs for days, with quiet days between its spikes, is one story, not several
    by_tag = collections.defaultdict(list)
    for ev in [e for e in events if e["kind"] == "utm"]:
        by_tag[ev["key"]].append(ev)
    events = [e for e in events if e["kind"] != "utm"]
    for tg, evs in by_tag.items():
        events.append({"start": min(e["start"] for e in evs), "end": max(e["end"] for e in evs), "base": min(e["base"] for e in evs), "kind": "utm", "key": tg})
    for ev in scan(lambda dd: by_d.get(dd, []), 40):
        events.append({**ev, "kind": "all", "key": ""})
    state_evs = [e for e in events if e["kind"] == "state"]
    for sid in sorted({k[0] for k, v in by_schd.items() if len(v) >= 8 and k[1] >= d30}):
        st_nm = by_id[sid]["state_name"]
        for ev in scan(lambda dd, s_=sid: by_schd.get((s_, dd), []), 8):
            # a state spike on the same days already tells this story (one school, one district or a send)
            if any(e["key"] == st_nm and e["start"] <= ev["end"] and ev["start"] <= e["end"] for e in state_evs):
                continue
            events.append({**ev, "kind": "school", "key": sid})
    rows_of = lambda ev: [r for k in range((ev["end"] - ev["start"]).days + 1) for r in
                          (by_schd.get((ev["key"], ev["start"] + timedelta(days=k)), []) if ev["kind"] == "school" else
                           by_sd.get((ev["key"], ev["start"] + timedelta(days=k)), []) if ev["kind"] == "state" else
                           by_td.get((ev["key"], ev["start"] + timedelta(days=k)), []) if ev["kind"] == "utm" else
                           by_d.get(ev["start"] + timedelta(days=k), []))]
    # a national spike that is mostly one state is that state's spike; otherwise fold the state spikes inside it into the national row
    nat = []
    for ev in [e for e in events if e["kind"] == "all"]:
        rows = rows_of(ev)
        top = collections.Counter(r["state_name"] for r in rows).most_common(1)
        if top and top[0][1] > 0.5 * len(rows):
            events.remove(ev)
        else:
            nat.append(ev)
    inside = lambda ev: next((n for n in nat if n["start"] <= ev["start"] and ev["end"] <= n["end"]), None)
    folded = collections.defaultdict(list)
    for ev in [e for e in events if e["kind"] in ("state", "utm")]:   # a state or tag spiking inside a national spike is part of that story
        n = inside(ev)
        if n:
            if ev["kind"] == "state":
                folded[(n["start"], n["end"])].append((len(rows_of(ev)), ev["key"]))
            events.remove(ev)
    def best_hit(hits, st_name):
        same = [o for o in hits if o["state_name"] == st_name] if st_name else []
        pool = same or hits
        return sorted(pool, key=lambda o: o["date"], reverse=True)[0] if pool else None
    spikes = []
    for ev in events:
        rows = rows_of(ev)
        days = (ev["end"] - ev["start"]).days + 1
        tagged = [r for r in rows if src_label(r) != "untagged"]
        tags = collections.Counter(tag_of(r) for r in tagged)
        share = len(tagged) / len(rows) if rows else 0.0
        st_name = ev["key"] if ev["kind"] == "state" else ""
        hits = outreach_for(st_name, ev["start"] - timedelta(days=7), ev["end"])
        standing = None
        if ev["kind"] == "state":   # a state's spike is explained only by a send to that state; a national send is not evidence (Nov 16, 2026)
            hits = [o for o in hits if o.get("state_name") == st_name]
            if not hits:   # no dated send, but the state said it would send (tracker row with no date): that is the likely source
                standing = next((o for o in outreach if o.get("standing") == "true" and o.get("state_name") == st_name), None)
        top_school = collections.Counter(r["ncessch"] for r in rows if r["ncessch"]).most_common(1)
        top_district = collections.Counter(by_id[r["ncessch"]]["leaid"] for r in rows if r["ncessch"] in by_id and by_id[r["ncessch"]]["leaid"]).most_common(1)
        school_share = top_school[0][1] / len(rows) if top_school and rows else 0.0
        if ev["kind"] == "school":
            explained, hits, standing = ("utm" if share >= 0.5 else "school"), [], None
        elif ev["kind"] == "utm":
            # a tag explains itself; the tracker is only cited when a row names this campaign, or it is a paid send and the tag is paid
            camp, medium = ev["key"][2], ev["key"][1]
            hits = [o for o in hits if (o.get("campaign") and o["campaign"] == camp)
                    or (medium in ("paid_social", "paid", "cpc") and "paid" in (str(o.get("type", "")) + " " + str(o.get("label", ""))).lower())]
            explained = "utm"
        elif school_share >= 0.5 and top_school[0][1] >= 8:
            explained = "school"   # one school's class or staff answering together, not a campaign
            hits = []
        elif top_district and top_district[0][1] >= 8 and top_district[0][1] / len(rows) >= 0.5:
            explained = "district"   # one district's schools answering in the same days (a district-wide send)
            hits = []
        else:
            explained = "utm" if share >= 0.5 else "tracker" if hits else "standing" if standing else "partial" if share >= 0.15 else "unknown"
        hit = best_hit(hits, st_name)
        st_code = next((by_id[r["ncessch"]]["st"] for r in rows if r["ncessch"] and r["ncessch"] in by_id), "") if ev["kind"] in ("state", "school") else ""
        sch_row = by_id.get(ev["key"], {}) if ev["kind"] == "school" else {}
        top_states = collections.Counter(r["state_name"] for r in rows if r["state_name"]).most_common(5) if ev["kind"] not in ("state", "school") else []
        if ev["kind"] == "all" and folded.get((ev["start"], ev["end"])):
            top_states = [(nm, n) for n, nm in sorted(folded[(ev["start"], ev["end"])], reverse=True)[:5]]
        spikes.append({"kind": ev["kind"], "name": tag_txt(ev["key"]) if ev["kind"] == "utm" else sch_row.get("school_name", "") if ev["kind"] == "school" else (ev["key"] or "All states"), "st": st_code,
                       "place": " · ".join(x for x in (sch_row.get("district", ""), sch_row.get("state_name", "")) if x) if ev["kind"] == "school" else "",
                       "start": str(ev["start"]), "end": str(ev["end"]), "days": days, "n": len(rows),
                       "ratio": round(len(rows) / days / max(ev["base"], 1), 1),
                       "by_survey": dict(collections.Counter(r["survey"] for r in rows)),
                       "new_mshs": sum(1 for r in rows if r.get("coverage_rank") == 1 and r["ncessch"] and by_id.get(r["ncessch"], {}).get("level") in ("middle", "high")),   # first-ever MS/HS reports inside the spike (Sadie, Dec 8, 2026)
                       "tagged_share": round(100 * share, 1),
                       "tags": [{"name": tag_txt(k), "n": n, "key": "|".join(k)} for k, n in tags.most_common(3)],
                       "key": "|".join(ev["key"]) if ev["kind"] == "utm" else "",
                       # a national spike broken out by tracking link (Sadie, Dec 15, 2026): every link with 8+ reports, each with its own
                       # counts, so several sends on one morning are not lumped together
                       "links": [{"name": tag_txt(k), "key": "|".join(k), "n": n,
                                  "by_survey": dict(collections.Counter(r["survey"] for r in tagged if tag_of(r) == k)),
                                  "new_mshs": sum(1 for r in tagged if tag_of(r) == k and r.get("coverage_rank") == 1 and r["ncessch"] and by_id.get(r["ncessch"], {}).get("level") in ("middle", "high"))}
                                 for k, n in tags.most_common() if n >= 8] if ev["kind"] == "all" else [],
                       "untagged": len(rows) - len(tagged),
                       "untagged_by_survey": dict(collections.Counter(r["survey"] for r in rows if src_label(r) == "untagged")),
                       "hit": {"label": hit.get("label", ""), "date": hit["date"], "state": hit.get("state", "")} if hit else
                              {"label": standing.get("label", ""), "date": "", "state": standing.get("state", ""), "standing": True} if explained == "standing" else None,
                       "more_hits": max(0, len(hits) - 1),
                       "states": [{"state": nm, "n": n} for nm, n in top_states],
                       "school": {"name": by_id[top_school[0][0]]["school_name"], "n": top_school[0][1]} if explained == "school" and top_school[0][0] in by_id else None,
                       "district": {"name": next(by_id[r["ncessch"]]["district"] for r in rows if r["ncessch"] in by_id and by_id[r["ncessch"]]["leaid"] == top_district[0][0]), "n": top_district[0][1]} if explained == "district" else None,
                       "explained": explained})
    spikes.sort(key=lambda x: (x["start"], x["n"]), reverse=True)
    data_spikes = {"window_days": 30, "since": str(d30), "events": spikes}
    # (c) new schools this week vs the pace the target needs
    if pace.get("needed_per_week") and (new_this or new_last or rolling):
        callouts.append({"rule": "pace_vs_needed", "at_stake": 0, "stat": f"+{new_this:,}",
                         "title": "new schools this week so far." if new_this else "new schools this week so far.",
                         "body": f"Last week {new_last:,}. 4-week average is {rolling:,.0f}.",
                         "action": "Gaps", "target": "gaps"})
    callouts = callouts[:3]

    # ---- site visitors from Plausible (Stats API v2) when PLAUSIBLE_API_KEY is set; falls back to inputs/traffic.csv.
    # Only aggregates leave Plausible: unique visitors and page views per day, no visitor-level data.
    plaus = None
    pkey = os.environ.get("PLAUSIBLE_API_KEY", "").strip()
    psite = (cfg.get("plausible_site") or "screensinschools.org").strip()
    if pkey:
        try:
            import requests
            hdr = {"Authorization": f"Bearer {pkey}", "Content-Type": "application/json"}
            def pq(body):
                r = requests.post("https://plausible.io/api/v2/query", headers=hdr, json=body, timeout=30)
                r.raise_for_status()
                return r.json().get("results") or []
            # the site may be registered under a different spelling than the config says: use whatever this key can see
            try:
                seen = [x.get("domain") for x in (requests.get("https://plausible.io/api/v1/sites", headers=hdr, timeout=30).json().get("sites") or [])]
                if psite not in seen and len(seen) == 1:
                    print(f"plausible: site registered as {seen[0]} (config said {psite}); using it")
                    psite = seen[0]
            except Exception as e:
                print(f"plausible: could not list sites ({e}); trying {psite}")
            rng = [cycle_start.date().isoformat(), now.date().isoformat()]
            daily = pq({"site_id": psite, "metrics": ["visitors", "pageviews"], "date_range": rng, "dimensions": ["time:day"]})
            days = sorted([{"date": x["dimensions"][0][:10], "visitors": int(x["metrics"][0] or 0), "pageviews": int(x["metrics"][1] or 0)} for x in daily], key=lambda x: x["date"])
            live = [x for x in days if x["visitors"] or x["pageviews"]]
            if live:
                d_from, d_to = live[0]["date"], now.date().isoformat()
                tot = pq({"site_id": psite, "metrics": ["visitors", "pageviews"], "date_range": [d_from, d_to]})
                vis_tot = int(tot[0]["metrics"][0]) if tot else sum(x["visitors"] for x in live)
                pv_tot = int(tot[0]["metrics"][1]) if tot else sum(x["pageviews"] for x in live)
                plaus = {"site": psite, "from": d_from, "to": d_to, "visitors": vis_tot, "pageviews": pv_tot, "daily": days}
                print(f"plausible: {vis_tot:,} visitors / {pv_tot:,} page views {d_from}..{d_to}")
            else:
                print("plausible: key works but no visitors recorded yet in the cycle")
        except Exception as e:  # never fail the build over analytics
            print(f"WARNING: Plausible fetch failed ({e}); falling back to inputs/traffic.csv")
            plaus = None

    # ---- funnel (visits come from inputs/traffic.csv; Qualtrics has no page views). Rows are date ranges
    # (start,end inclusive) of homepage loads, pasted from CloudFront's Popular objects report or an analytics tool.
    # A legacy single `date` column is read as start=end. Rows that begin before the cycle are ignored.
    traffic = []
    tpath = os.path.join(a.inputs, "traffic.csv")
    if os.path.exists(tpath):
        for r in read_csv(tpath):
            d0 = parse_dt(r.get("start") or r.get("date")); d1 = parse_dt(r.get("end") or r.get("date"))
            n_ = to_int(r.get("visits"))
            if d0 and d1 and n_ is not None and d0.date() >= cycle_start.date() and d1 >= d0:
                traffic.append((d0.date(), d1.date(), n_))
    def funnel_block(rs, since=None):
        f = funnel(rs)
        if plaus:
            win0 = since or cycle_start.date()
            p_from = max(parse_dt(plaus["from"]).date(), win0)
            p_to = parse_dt(plaus["to"]).date()
            rows = [(p_from, p_to, None)] if p_to >= p_from else []
            dsel = [x for x in plaus["daily"] if p_from.isoformat() <= x["date"] <= p_to.isoformat()]
            # unique visitors over the clipped range: a range query is exact; summing days double-counts return visits,
            # so only re-query when the clip actually moved the start
            vis = plaus["visitors"] if p_from.isoformat() == plaus["from"] else sum(x["visitors"] for x in dsel)
            pv = plaus["pageviews"] if p_from.isoformat() == plaus["from"] else sum(x["pageviews"] for x in dsel)
            v_from, v_to = (p_from, p_to) if rows else (None, None)
            v_days = (p_to - p_from).days + 1 if rows else 0
            # the first day of counting is partial (the tag went live mid-day), so compare starts with visitors only from the
            # next full day on; until then the rate is withheld rather than shown against a few hours of visitors
            full_from = p_from + timedelta(days=1)
            starts_in = sum(1 for r in rs if r["recorded_at"] and rows and full_from <= r["recorded_at"].date() <= p_to) if rows and p_to >= full_from else None
            vis_full = sum(x["visitors"] for x in dsel if x["date"] >= full_from.isoformat()) if starts_in is not None else None
            win_days = ((now.date() - win0).days + 1)
            return {"visits": vis if rows else None, "visits_source": "plausible", "visits_pageviews": pv if rows else None,
                    "visits_from": v_from.isoformat() if v_from else None, "visits_to": v_to.isoformat() if v_to else None,
                    "visits_days": v_days, "window_days": win_days, "visits_starts": starts_in,
                    "starts": f["starts"], "completes": f["completes"], "valid": f["valid"], "matched": f["matched"],
                    "new_schools": f["new_schools"], "second_reports": f["second_reports"],
                    "new_mshs": (f.get("by_level_new") or {}).get("middle", 0) + (f.get("by_level_new") or {}).get("high", 0), "new_mshs_nces": f.get("new_mshs_nces", 0),
                    "conv_visit_start": pct(starts_in, vis_full) if vis_full else None, "conv_start_complete": f["conv_start_complete"],
                    "conv_complete_valid": f["conv_complete_valid"], "conv_valid_new": f["conv_valid_new"]}
        rows = [t for t in traffic if since is None or t[0] >= since]
        vis = sum(n_ for _, _, n_ in rows) if rows else None
        v_from = min(t[0] for t in rows) if rows else None
        v_to = max(t[1] for t in rows) if rows else None
        v_days = sum((t[1] - t[0]).days + 1 for t in rows) if rows else 0
        starts_in = sum(1 for r in rs if r["recorded_at"] and any(t[0] <= r["recorded_at"].date() <= t[1] for t in rows)) if rows else None
        win_days = ((now.date() - (since or cycle_start.date())).days + 1)
        return {"visits": vis, "visits_source": "cloudfront" if rows else None, "visits_from": v_from.isoformat() if v_from else None, "visits_to": v_to.isoformat() if v_to else None,
                "visits_days": v_days, "window_days": win_days, "visits_starts": starts_in,
                "starts": f["starts"], "completes": f["completes"], "valid": f["valid"], "matched": f["matched"],
                "new_schools": f["new_schools"], "second_reports": f["second_reports"],
                "new_mshs": (f.get("by_level_new") or {}).get("middle", 0) + (f.get("by_level_new") or {}).get("high", 0), "new_mshs_nces": f.get("new_mshs_nces", 0),
                "conv_visit_start": pct(starts_in, vis) if vis else None, "conv_start_complete": f["conv_start_complete"],
                "conv_complete_valid": f["conv_complete_valid"], "conv_valid_new": f["conv_valid_new"]}
    # Students funnel (Sadie, Dec 8, 2026): the Overview strip for the student lane. "New schools" = the school's first valid student report
    # (students have no coverage_rank), counted in the same window as the starts.
    stu_rows = [r for r in in_cycle if r["survey"] == "student"]
    stu_first = {}
    for r in sorted((r for r in stu_rows if r["valid"] and r["ncessch"]), key=lambda r: r["recorded_at"] or now):
        stu_first.setdefault(r["ncessch"], r["recorded_at"])
    def stu_funnel(rs, since=None):
        comp = [r for r in rs if r["finished"] and r["distribution_channel"] != "preview"]
        val = [r for r in comp if r["valid"]]
        new = sum(1 for t in stu_first.values() if t and (since is None or t.date() >= since))
        return {"starts": len(rs), "completes": len(comp), "valid": len(val), "matched": sum(1 for r in val if r["ncessch"]), "new_schools": new,
                "window_days": ((now.date() - (since or cycle_start.date())).days + 1),
                "conv_start_complete": pct(len(comp), len(rs)), "conv_complete_valid": pct(len(val), len(comp)), "conv_valid_new": pct(new, len(val))}
    funnel_student = {"cycle": stu_funnel(stu_rows), "last_4w": stu_funnel([r for r in stu_rows if r["recorded_at"] and r["recorded_at"].date() >= four_wk_start], four_wk_start)}
    funnel_data = {"student": funnel_student, "cycle": funnel_block(in_cycle_pif), "last_4w": funnel_block([r for r in recent if pif(r)], four_wk_start), "visits_loaded": bool(plaus or traffic),
                   "traffic": {"source": "plausible", "site": plaus["site"], "daily": plaus["daily"]} if plaus else None}

    # data quality
    cyc = [r for r in responses if not (r["recorded_at"] and r["recorded_at"] < cycle_start) and r["invalid_reason"] != "redirected"]
    redirected = sum(1 for r in responses if r["invalid_reason"] == "redirected")
    completes = [r for r in cyc if r["finished"] and r["distribution_channel"] != "preview"]
    valid = [r for r in cyc if r["valid"]]
    reached_school = [r for r in completes if r["match_status"] not in ("no_school", "district_only")]
    queue = [r for r in completes if r["match_status"] in ("unmatched_typed", "unmatched", "ambiguous") and r["response_id"] not in manual]
    oldest = min((r["recorded_at"] for r in queue if r["recorded_at"]), default=None)
    dq = {"submissions": len(cyc), "completes": len(completes), "valid": len(valid),
          "by_survey": {sv: {"submissions": sum(1 for r in cyc if r["survey"] == sv), "completes": sum(1 for r in completes if r["survey"] == sv),
                             "valid": sum(1 for r in valid if r["survey"] == sv)} for sv in FIELDS if any(r["survey"] == sv for r in cyc)},
          # per state and survey: started / completed / valid this cycle (counts only; the state is the one the respondent picked)
          "by_survey_state": {sv: {st: {"started": sum(1 for r in cyc if r["survey"] == sv and r["state_name"] == st),
                                        "completed": sum(1 for r in completes if r["survey"] == sv and r["state_name"] == st),
                                        "valid": sum(1 for r in valid if r["survey"] == sv and r["state_name"] == st)}
                                   for st in sorted({r["state_name"] for r in cyc if r["survey"] == sv and r["state_name"]})}
                              for sv in FIELDS if any(r["survey"] == sv for r in cyc)},
          "excluded": {k: sum(1 for r in cyc if r["invalid_reason"] == k) for k in INVALID_ORDER if any(r["invalid_reason"] == k for r in cyc)},
          "redirected_to_other_survey": redirected,   # educator-survey responses that chose student/librarian: not a start here
          "before_cycle_total": sum(1 for r in responses if r["invalid_reason"] == "before_cycle"),
          "match_rate": pct(sum(1 for r in reached_school if r["match_status"] == "matched"), len(reached_school)),
          "queue": {"size": len(queue), "oldest_days": (now - oldest).days if oldest else None,
                    "by_type": dict(collections.Counter(r["match_status"] for r in queue))},
          "pending_ambiguous_responses": sum(1 for r in completes if r["match_status"] == "ambiguous"),
          "pending_ambiguous_schools_uncounted": coverage["overall"]["pending_ambiguous"],
          "unknown_channel_share": pct(sum(1 for r in valid if r["channel"] == "unknown"), len(valid)),
          "redirect_from_educator": sum(1 for r in valid if r["channel"] == "redirect_from_educator"), "test_links": test_links, "test_list": test_list_diag,
          "district_reports": sum(1 for r in completes if r["role"] == "district_librarian"),
          "respondent_level_mismatch": sum(1 for r in valid if "respondent_level_mismatch" in r["flags"]),
          "codebook_misses": sum(codebook_misses.values()), "manual_matches_applied": sum(1 for r in responses if r["match_method"].startswith("manual")),
          "fuzzy": dict(fuzzy_stats),
          "denominator": {**denom_stats, "reports_crosswalked": sum(1 for r in responses if r["match_method"].endswith("+crosswalk"))},
          "needs_review": sum(1 for r in completes if r["invalid_reason"] in ("unmatched", "ambiguous", "speeder"))}
    if all(s["level"] == "unknown" for s in schools):
        alerts.append("NCES CCD not loaded: school levels unknown, level tiles are empty (see COVERAGE-DESIGN.md §10.6)")
    if not any(s.get("hist_represented") == "true" for s in schools):
        alerts.append("no historical (2025-26) layer loaded: STALE_NEEDS_REFRESH cannot be computed")

    # ---- lists
    out_lists = os.path.join(a.out, "lists")
    os.makedirs(out_lists, exist_ok=True)
    os.makedirs(os.path.join(a.out, "queue"), exist_ok=True)
    os.makedirs(os.path.join(a.out, "reports"), exist_ok=True)
    LIST_COLS = ["ncessch", "school_name", "district", "state_name", "st", "level", "urbanicity", "enrollment", "status",
                 "total_reports", "cur_valid_reports", "carried_reports_2025", "past_reports_uncounted", "hist_reports_2025",
                 "first_report_at", "first_report_channel", "pending_ambiguous"]
    lists = {}
    def emit(name, rows):
        write_csv(os.path.join(out_lists, name), rows, LIST_COLS)
        lists[name] = len(rows)
    remaining = [s for s in elig if s["status"] in ("UNCOVERED", "STALE_NEEDS_REFRESH")]
    emit("remaining_all.csv", remaining)
    emit("stale_elementary.csv", [s for s in elig if s["needs_refresh"] and s["level"] == "elementary"])
    emit("stale_all_levels.csv", [s for s in elig if s["needs_refresh"]])
    emit("one_report.csv", [s for s in elig if s["status"] == "COVERED_1"])
    emit("lagging_states_uncovered.csv", [s for s in remaining if s["state_name"] in lagging])
    emit("pending_ambiguous.csv", [s for s in elig if int(s["pending_ambiguous"]) > 0 and int(s["cur_valid_reports"]) == 0])
    for p in partner_rows:
        want_lv = set(filter(None, (p["expected_levels"] or "").split("|")))
        want_st = set(filter(None, (p["expected_states"] or "").split("|")))
        rows = [s for s in remaining if (not want_lv or s["level"] in want_lv or s["level"] == "unknown") and (not want_st or s["st"] in want_st)]
        emit(f"partner_remaining_{p['partner']}.csv", rows)
    write_csv(os.path.join(a.out, "queue", "unmatched.csv"),
              sorted(({"response_id": r["response_id"], "survey": r["survey"], "recorded_at": iso(r["recorded_at"]), "state_name": r["state_name"],
                       "match_status": r["match_status"], "school_found": r["school_found"], "typed_name_present": r["typed_name_present"],
                       "zip_present": r["zip_present"], "candidates": r["candidates"], "typed_name": r.get("typed_name", ""), "school_zip": r.get("school_zip", ""),
                       "respondent_level": r.get("respondent_level", ""), "fuzzy_stage": r.get("fuzzy_stage", ""), "fuzzy_ncessch": r.get("fuzzy_ncessch", ""),
                       "fuzzy_school": r.get("fuzzy_school", ""), "fuzzy_score": r.get("fuzzy_score", ""), "fuzzy_runner_up": r.get("fuzzy_runner_up", ""),
                       "fuzzy_note": r.get("fuzzy_note", "")} for r in queue), key=lambda x: x["recorded_at"]),
              ["response_id", "survey", "recorded_at", "state_name", "match_status", "school_found", "typed_name_present", "zip_present", "candidates",
               "typed_name", "school_zip", "respondent_level", "fuzzy_stage", "fuzzy_ncessch", "fuzzy_school", "fuzzy_score", "fuzzy_runner_up", "fuzzy_note"])

    pending_launch = len(cyc) == 0
    # ---- outputs
    for r in responses:
        r["start_at"], r["recorded_at"] = iso(r["start_at"]), iso(r["recorded_at"])
        r["finished"] = "true" if r["finished"] else ""
        r["finished_qualtrics"] = "true" if r.get("finished_qualtrics") else ""
        r["valid"] = "true" if r["valid"] else ""
        r["typed_name_present"] = "true" if r["typed_name_present"] else ""
        r["zip_present"] = "true" if r["zip_present"] else ""
        r["coverage_rank"] = r.get("coverage_rank", "")
    write_csv(os.path.join(a.out, "responses.csv"), responses, RESPONSE_COLUMNS)
    base_cols = [c for c in schools[0].keys() if not c.startswith("_")]
    write_csv(os.path.join(a.out, "schools.csv"), schools, base_cols)

    data = {
        "generated_at": iso(datetime.now(timezone.utc)), "as_of": now.isoformat(timespec="seconds"), "synthetic": synthetic, "test_mode": test_mode,
        "pending_launch": pending_launch,
        "cycle": {"name": cfg["cycle_name"], "start": iso(cycle_start)}, "fresh_start_levels": sorted(fresh_levels),
        "ccd_loaded": any(s["level"] != "unknown" for s in schools), "historical_loaded": any(s.get("hist_represented") == "true" for s in schools),
        "alerts": alerts, "levels": LEVELS, "coverage": coverage, "depth": depth, "velocity": velocity, "states": states,
        "channels": channels, "channels_4w": channels_4w, "sources": sources, "links": links, "funnel": funnel_data, "callouts": callouts, "partners": partner_rows, "dq": dq, "lists": lists,
        "outreach": outreach_rows, "spikes": data_spikes,
        "report_path": f"reports/week-{this_wk.isocalendar()[0]}-W{this_wk.isocalendar()[1]:02d}.md", "config": {k: v for k, v in cfg.items() if not k.startswith("_")},
    }
    with open(os.path.join(a.out, "coverage-data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    # per-state rosters: schools / districts in the data, schools / districts not yet (the team's four-column view)
    os.makedirs(os.path.join(a.out, "lists", "state"), exist_ok=True)
    rosters = {}
    for st_name in sorted({s["state_name"] for s in elig}):
        ss = [s for s in elig if s["state_name"] == st_name]
        in_ids = [s for s in ss if int(s["total_reports"]) >= 1]
        dist_in = sorted({(s["district"] or "(no district)") for s in in_ids})
        dist_all = sorted({(s["district"] or "(no district)") for s in ss})
        roster = {"state": st_name, "st": ss[0]["st"],
                  "schools_in": sorted(s["school_name"] for s in in_ids),
                  "schools_out": sorted(s["school_name"] for s in ss if int(s["total_reports"]) == 0),
                  "districts_in": dist_in, "districts_out": [d_ for d_ in dist_all if d_ not in set(dist_in)]}
        roster["counts"] = {k: len(roster[k]) for k in ("schools_in", "schools_out", "districts_in", "districts_out")}
        # all valid reports in this state (students, educators, librarians) by day and by full utm tag (source · medium · campaign),
        # so the By state page can show a state partner whether their outreach is landing, for any start date, with or without
        # students or tags. Counts only; no respondent-level data. (recorded_at became an ISO string for the private report above.)
        rat = lambda r: et(parse_dt(r["recorded_at"])) if isinstance(r["recorded_at"], str) else r["recorded_at"]
        rs_st = [r for r in responses if r["valid"] and r["survey"] in ("student", "educator", "librarian") and r["state_name"] == st_name
                 and not (rat(r) and rat(r) < cycle_start)]
        tag_of = lambda r: (src_label(r), clean_tag(r.get("utm_medium")), clean_tag(r.get("utm_campaign")))
        tag_tot = collections.Counter(tag_of(r) for r in rs_st)
        tags = [k for k, _ in tag_tot.most_common()]
        tag_ix = {k: i for i, k in enumerate(tags)}
        by_day = collections.defaultdict(list)
        for r in rs_st:
            if rat(r):
                by_day[rat(r).date()].append(r)
        daily = []
        for dd in (cycle_start.date() + timedelta(days=i) for i in range((now.date() - cycle_start.date()).days + 1)):
            g = by_day.get(dd, [])
            t = {}
            for r in g:
                v = t.setdefault(tag_ix[tag_of(r)], [0, 0, 0, 0, 0, 0])   # [valid, new schools] for students, educators, librarians
                j = {"student": 0, "educator": 2, "librarian": 4}[r["survey"]]
                v[j] += 1
                v[j + 1] += r.get("coverage_rank") == 1
            daily.append({"date": str(dd), "stu": sum(1 for r in g if r["survey"] == "student"), "edu": sum(1 for r in g if r["survey"] == "educator"),
                          "lib": sum(1 for r in g if r["survey"] == "librarian"), "t": {str(i): v for i, v in t.items()}})
        roster["responses"] = {
            "total": len(rs_st), "student": sum(1 for r in rs_st if r["survey"] == "student"),
            "educator": sum(1 for r in rs_st if r["survey"] == "educator"), "librarian": sum(1 for r in rs_st if r["survey"] == "librarian"),
            "tags": [{"source": k[0], "medium": k[1], "campaign": k[2], "valid": tag_tot[k]} for k in tags],
            "daily": daily}
        with open(os.path.join(a.out, "lists", "state", f"{ss[0]['st']}.json"), "w", encoding="utf-8") as fh:
            json.dump(roster, fh)
        rosters[ss[0]["st"]] = roster["counts"]
    data["rosters"] = rosters
    with open(os.path.join(a.out, "coverage-data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    if a.publish_dir:
        import shutil as _sh
        pub = a.publish_dir
        if os.path.isdir(pub):
            for f in os.listdir(pub):       # everything is rebuilt except ambassador/, which ambassador_build.py owns and refreshes once a day
                if f != "ambassador":
                    p = os.path.join(pub, f)
                    _sh.rmtree(p) if os.path.isdir(p) else os.remove(p)
        os.makedirs(os.path.join(pub, "lists"), exist_ok=True)
        _sh.copy(os.path.join(a.out, "coverage-data.json"), pub)
        # the page and its assets come straight from dashboard/, so a clean checkout publishes them too
        _sh.copy(os.path.join(HERE, "dashboard", "index.html"), pub)
        if os.path.isdir(os.path.join(HERE, "dashboard", "assets")):
            _sh.copytree(os.path.join(HERE, "dashboard", "assets"), os.path.join(pub, "assets"))
        _sh.copytree(os.path.join(a.out, "lists", "state"), os.path.join(pub, "lists", "state"))
        for must in ("index.html", "coverage-data.json", os.path.join("assets", "us-states-paths.json")):
            if not os.path.exists(os.path.join(pub, must)):
                sys.exit(f"publish failed: {must} missing from {pub}")
        print("publishable copy:", pub, "(page, aggregates, per-state school rosters; no response-level file)")
    import shutil
    dash = os.path.join(HERE, "dashboard", "index.html")
    if os.path.exists(dash):
        shutil.copy(dash, os.path.join(a.out, "index.html"))
    assets = os.path.join(HERE, "dashboard", "assets")
    if os.path.isdir(assets):
        shutil.copytree(assets, os.path.join(a.out, "assets"), dirs_exist_ok=True)
    o = coverage["overall"]
    print(f"coverage: {o['covered']}/{o['eligible']} eligible schools ({o['pct']}%), {o['remaining']} remaining, "
          f"{o['depth']['2plus']} with 2+; new this week {new_this}, last week {new_last}, 4-wk avg {rolling:.1f}")
    print(f"responses: {dq['submissions']} in cycle, {dq['completes']} completes, {dq['valid']} valid; excluded {dq['excluded']}; match rate {dq['match_rate']}%")
    for al in alerts:
        print("ALERT:", al)
    print("wrote", os.path.join(a.out, "coverage-data.json"))


def write_weekly_report(d, path):
    c, v, dq = d["coverage"], d["velocity"], d["dq"]
    o = c["overall"]
    fmt = lambda x: "—" if x is None else (f"{x:,}" if isinstance(x, int) else f"{x}")
    lines = [f"# Screens in Schools coverage — week of {v['this_week']['week_start']}", "",
             f"*As of {d['as_of'][:10]}. Cycle {d['cycle']['name']}.*" + (" **SYNTHETIC DATA.**" if d["synthetic"] else ""), ""]
    if d["alerts"]:
        lines += ["**Attention:** " + " · ".join(d["alerts"]), ""]
    lines += ["## 1. Coverage now", f"- Overall: **{fmt(o['pct'])}%** ({fmt(o['covered'])} of {fmt(o['eligible'])} eligible schools), {fmt(o['remaining'])} remaining. This cycle alone: {fmt(o['pct_this_cycle'])}%; {fmt(o['carried_only'])} schools count only through 2025-26 reports (middle/high carry forward)."]
    for lv in ("elementary", "middle", "high"):
        b = c["by_level"][lv]
        if b["eligible"]:
            lines.append(f"- {lv.title()}: {fmt(b['pct'])}% ({fmt(b['covered'])}/{fmt(b['eligible'])}), {fmt(b['remaining'])} remaining, {fmt(b['stale'])} stale.")
    lw = v["last_week"]
    lines += ["", "## 2. Velocity",
              f"- New schools last week: **{fmt(lw['new'])}** ({'+' if (lw['pct_change_vs_prev'] or 0) >= 0 else ''}{fmt(lw['pct_change_vs_prev'])}% vs the week before). This week so far: {fmt(v['this_week']['new'])} ({v['this_week']['days_elapsed']} days).",
              f"- 4-week average: {fmt(v['rolling_avg_weekly_new'])} new schools/week → {fmt(v['weeks_to_full']['overall'])} weeks to 100% at this pace.",
              "", "## 3. Depth",
              f"- Schools with exactly one report: {fmt(d['depth']['one_report'])}. Moved to 2+ last week: {fmt(d['depth']['new_two_plus_last_week'])}. Median days first → second: {fmt(d['depth']['median_days_first_to_second'])}.",
              "", "## 4. What is driving growth"]
    for ch in d["channels"][:3]:
        lines.append(f"- {ch['channel']}: {fmt(ch['new_schools'])} new schools from {fmt(ch['valid'])} valid reports (valid→new {fmt(ch['conv_valid_new'])}%).")
    for p in [p for p in d["partners"] if p["stage"] == "activated"][:3]:
        st = p['states_reached']
        lines.append(f"- Partner {p['display_name']}: {fmt(p['new_schools'])} new schools, {fmt(p['valid'])} valid, {len(st)} states" + (f" ({', '.join(st[:8])}{'…' if len(st) > 8 else ''})" if st else "") + ".")
    big = [s for s in d["states"] if s["eligible"] >= 500 and s["pct"] is not None]
    low = sorted(big, key=lambda s: s["pct"])[:5]
    gain = sorted(d["states"], key=lambda s: -s["new_last_week"])[:5]
    lines += ["", "## 5. Gaps",
              "- Lowest coverage (≥500 schools): " + ", ".join(f"{s['st']} {fmt(s['pct'])}%" for s in low),
              "- Biggest gainers last week: " + ", ".join(f"{s['st']} +{s['new_last_week']}" for s in gain if s["new_last_week"]),
              "", "## 6. Refresh",
              f"- Elementary schools that reported in 2025-26 and need the new {d['cycle']['name']} survey before they count: {fmt(c['by_level']['elementary']['stale'])}.",
              "", "## 7. Data quality",
              f"- {fmt(dq['submissions'])} submissions, {fmt(dq['completes'])} completes, {fmt(dq['valid'])} valid. Excluded: " + ", ".join(f"{k} {v_}" for k, v_ in dq["excluded"].items()) + ".",
              f"- Match rate {fmt(dq['match_rate'])}%. Manual queue: {fmt(dq['queue']['size'])} (oldest {fmt(dq['queue']['oldest_days'])} days). Unknown channel: {fmt(dq['unknown_channel_share'])}% of valid.",
              "", "## 8. Decisions needed"]
    lines += [f"- {al}" for al in d["alerts"]] or ["- none flagged"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
