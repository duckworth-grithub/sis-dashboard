#!/usr/bin/env python3
"""Build the locked page data for each Student State Ambassador, from the exporter's own output.

    AMBASSADOR_PASSPHRASES="CA=some long passphrase" python3 ambassador_build.py --out out --publish-dir docs

Runs in the refresh workflow right after coverage_export.py. For every state named in AMBASSADOR_PASSPHRASES (one
"ST=passphrase" per line) it writes <publish-dir>/ambassador/data/<st>.enc.json. The page that opens these files is a
separate site, the sis-ambassadors repository, so ambassadors are not sent to the dashboard. They need its address and
their passphrase, and no account of any kind.

This repository and its logs are public, so:
  * the school list is only ever written encrypted (AES-256-GCM, key by PBKDF2-SHA256, 600,000 rounds);
  * nothing but counts is printed; no school name, label or passphrase;
  * a state's file is rewritten only when its numbers changed, because each rewrite adds a new encrypted copy to git
    history. data/checked.json holds the time of the last refresh, changed or not, and the page shows that time.

Students only: nothing here comes from educator or librarian reports, and only counts leave the response file.
"""
import argparse
import base64
import collections
import datetime as dt
import gzip
import json
import os
import re
import sys
import unicodedata
from zoneinfo import ZoneInfo

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from common import HERE, load_config, read_csv

ET = ZoneInfo("America/New_York")
SCHEMA = 1            # raise when the page needs a new data shape: files with an older number are rebuilt
ITERATIONS = 600000
MIN_PASSPHRASE = 16   # the encrypted file is public, so anyone can guess at it offline
LOCALE = {"11": "City, large", "12": "City, midsize", "13": "City, small", "21": "Suburb, large", "22": "Suburb, midsize",
          "23": "Suburb, small", "31": "Town, fringe", "32": "Town, distant", "33": "Town, remote", "41": "Rural, fringe",
          "42": "Rural, distant", "43": "Rural, remote"}


# ---------------------------------------------------------------- encryption (same format as assets/plan.enc.json)
def _key(passphrase, salt, iterations):
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(unicodedata.normalize("NFKC", passphrase).encode("utf-8"))


def encrypt(obj, passphrase):
    salt, iv = os.urandom(16), os.urandom(12)
    plain = gzip.compress(json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), 9)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return {"v": 1, "schema": SCHEMA, "alg": "AES-256-GCM", "kdf": "PBKDF2-SHA256", "iter": ITERATIONS, "gzip": True,
            "salt": b64(salt), "iv": b64(iv), "ct": b64(AESGCM(_key(passphrase, salt, ITERATIONS)).encrypt(iv, plain, None))}


def decrypt(e, passphrase):
    d = base64.b64decode
    return json.loads(gzip.decompress(AESGCM(_key(passphrase, d(e["salt"]), e["iter"])).decrypt(d(e["iv"]), d(e["ct"]), None)))


def published(path, passphrase):
    """The data now published for a state, or None if there is none, it is an older shape or the passphrase changed."""
    try:
        with open(path, encoding="utf-8") as fh:
            e = json.load(fh)
        return decrypt(e, passphrase) if e.get("schema") == SCHEMA else None
    except (OSError, ValueError, KeyError, InvalidTag):
        return None


def same_numbers(a, b):
    drop = lambda d: {k: v for k, v in d.items() if k != "as_of"}
    return bool(a) and drop(a) == drop(json.loads(json.dumps(b)))


def read_passphrases(text):
    out = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        st, eq, phrase = line.partition("=")
        st, phrase = st.strip().upper(), phrase.strip()
        if not eq or not re.fullmatch(r"[A-Z]{2}", st):
            sys.exit(f"AMBASSADOR_PASSPHRASES line {n}: expected ST=passphrase")
        if len(phrase) < MIN_PASSPHRASE:
            sys.exit(f"AMBASSADOR_PASSPHRASES line {n}: the passphrase must be at least {MIN_PASSPHRASE} characters")
        out[st] = phrase
    return out


# ---------------------------------------------------------------- which schools an ambassador can work on
def unreachable(x, listed):
    """Why a school is left off the ambassador's list and goal, or "". First rule that fits wins.
    The public dashboard still counts these schools (Sadie, Dec 9, 2026)."""
    name, dist = x["n"], x["d"]
    if x["id"] in listed:
        return listed[x["id"]]
    if re.search(r"juvenile|correction|youth services", dist, re.I) or re.search(r"detention|\bR?YDC\b|youth development c|\bjail\b|correction", name, re.I):
        return "Juvenile justice or corrections"
    if re.search(r"treatment|therapeutic|hospital|psychiatric|children's home|kidspeace|youth villages|care center|residential|youth estate", name, re.I):
        return "Residential treatment or hospital program"
    if x["ty"] == "Special Education School":
        return "Special education school"
    if x["ty"] == "Alternative School":
        return "Alternative school"
    if x["vt"] == "full" or re.search(r"\bvirtual\b|\bonline\b|\bcyber", name, re.I):
        return "Fully virtual school"
    hi = str(x["ghi"] or "").lower()      # the survey is for ages 13 and up
    if hi in ("pk", "kg") or (hi.isdigit() and int(hi) <= 6):
        return "No grades above 6"
    if x["e"] is None or x["e"] < 50:
        return "Fewer than 50 students"
    return ""


def number(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f == int(f) else round(f, 1)


def monday(day):
    return day - dt.timedelta(days=day.weekday())


def clean(tag):
    return "".join(ch for ch in (tag or "") if ch.isprintable()).strip().lower()


def build_state(st, schools, nces, listed, reports, as_of, cycle_start, target):
    """One state's page data. `reports`: every valid student report this cycle, oldest first, with an Eastern `day`."""
    today, week = as_of.date(), monday(as_of.date())
    mine = [r for r in schools if r["st"] == st and r["eligible"] == "true" and r["level"] in ("middle", "high")]
    if not mine:
        sys.exit(f"{st}: no eligible middle or high schools; check the state code")
    first = {}                             # school -> its first valid student report
    for r in reports:
        if r["ncessch"]:
            first.setdefault(r["ncessch"], r)

    rows, reached, left_out = [], {}, collections.Counter()
    for r in mine:
        n = nces.get(r["ncessch"], {})
        enrolled = number(n.get("tot_enr"))
        year = number(n.get("year"))
        x = {"id": r["ncessch"], "n": n.get("sch_name") or r["school_name"], "d": r["district"], "c": r["city"], "l": r["level"].capitalize(),
             "glo": r["grade_lo"], "ghi": r["grade_hi"], "e": enrolled if enrolled is not None else number(r["enrollment"]),
             "yr": f"{year - 1}–{str(year)[2:]}" if year else "", "loc": LOCALE.get(n.get("locale", "").split(".")[0], ""),
             "ch": n.get("charter_text", ""), "fr": number(n.get("frpl_count")), "ty": n.get("sch_type_text", ""), "vt": n.get("virtual_type", "")}
        why = unreachable(x, listed)
        if why:
            left_out[why] += 1
        elif r["ncessch"] in first:
            reached[r["ncessch"]] = first[r["ncessch"]]
        else:
            rows.append({k: v for k, v in x.items() if k not in ("ty", "vt")})
    rows.sort(key=lambda x: x["n"])

    in_state = [r for r in reports if r["state_name"] == mine[0]["state_name"]]
    per_day = collections.Counter(r["day"] for r in in_state)
    cycle_start = min([cycle_start] + list(per_day))      # the cycle opens at midnight UTC, which is the evening before in Eastern
    span = (today - cycle_start).days + 1
    new_by_week = collections.Counter(monday(r["day"]) for r in reached.values())
    by_week = collections.Counter(monday(r["day"]) for r in in_state)
    weekly, w = [], monday(cycle_start)
    while w <= week:
        weekly.append({"w": w.isoformat(), "reports": by_week[w], "new_schools": new_by_week[w], "partial": w == week})
        w += dt.timedelta(days=7)

    # the ambassador's own links: utm_source is fixed per state, the kind of place is the medium, the label is the campaign
    source = st.lower() + "-ambassador"
    via = lambda r: clean(r["utm_source"]) == source
    link = lambda r: (clean(r["utm_medium"]), clean(r["utm_campaign"]))
    channels = {}
    for r in reports:
        if via(r):
            c = channels.setdefault(link(r), {"medium": link(r)[0], "label": link(r)[1], "reports": 0, "schools": 0, "week": 0})
            c["reports"] += 1
    for r in reached.values():
        if via(r):
            channels[link(r)]["schools"] += 1
            channels[link(r)]["week"] += monday(r["day"]) == week
    ranked = sorted(channels.values(), key=lambda c: (-c["schools"], -c["reports"], c["label"], c["medium"]))
    total = lambda k: sum(c[k] for c in ranked)
    return {"state": mine[0]["state_name"], "st": st, "as_of": as_of.isoformat(), "target": target.isoformat(),
            "eligible": len(reached) + len(rows), "with_student": len(reached), "left_out": sum(left_out.values()),
            "daily": [[(cycle_start + dt.timedelta(days=i)).isoformat(), per_day[cycle_start + dt.timedelta(days=i)]] for i in range(span)],
            "weekly": weekly, "reports": len(in_state), "tagged": sum(1 for r in in_state if clean(r["utm_source"]) or clean(r["src"])),
            "link": {"source": source, "reports": total("reports"), "schools": total("schools"), "week": total("week"), "channels": ranked},
            "schools": rows}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(HERE, "out"), help="coverage_export.py's output folder")
    ap.add_argument("--publish-dir", default=os.path.join(HERE, "docs"))
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    a = ap.parse_args()

    data = os.path.join(a.publish_dir, "ambassador", "data")
    os.makedirs(data, exist_ok=True)
    phrases = read_passphrases(os.environ.get("AMBASSADOR_PASSPHRASES", ""))
    if not phrases:
        print("ambassador pages: no AMBASSADOR_PASSPHRASES secret, so no state was built")
        return
    for f in os.listdir(data):            # a state taken out of the secret loses its page
        if f.endswith(".enc.json") and f.split(".")[0].upper() not in phrases:
            os.remove(os.path.join(data, f))

    with open(os.path.join(a.out, "coverage-data.json"), encoding="utf-8") as fh:
        as_of = dt.datetime.fromisoformat(json.load(fh)["as_of"]).astimezone(ET)
    path = lambda st: os.path.join(data, st.lower() + ".enc.json")
    todo = sorted(phrases)

    cfg = load_config(a.config)
    cycle_start = dt.datetime.fromisoformat(cfg["cycle_start"].replace("Z", "+00:00"))
    # the exporter's school table, not data/schools.csv: it carries the denominator rule and the agency-to-state overrides
    schools = [r for r in read_csv(os.path.join(a.out, "schools.csv")) if r["st"] in todo]
    ids = {r["ncessch"] for r in schools}
    nces = {r["ncessch"]: r for r in read_csv(os.path.join(HERE, "inputs", "phonebans", "nces_schools_latest.csv")) if r["ncessch"] in ids}
    listed = {r["ncessch"]: r["reason"] for r in read_csv(os.path.join(HERE, "inputs", "ambassador_exclude.csv"))}
    reports = []
    for r in read_csv(os.path.join(a.out, "responses.csv")):
        if r["survey"] == "student" and r["valid"] == "true" and r["recorded_at"]:
            at = dt.datetime.fromisoformat(r["recorded_at"].replace("Z", "+00:00"))
            if at >= cycle_start:
                reports.append({**r, "at": at, "day": at.astimezone(ET).date()})
    reports.sort(key=lambda r: r["at"])
    for st in todo:
        d = build_state(st, schools, nces, listed, reports, as_of, cycle_start.date(), dt.date.fromisoformat(cfg["target_date"]))
        changed = not same_numbers(published(path(st), phrases[st]), d)
        if changed:
            with open(path(st), "w", encoding="utf-8") as fh:
                json.dump(encrypt(d, phrases[st]), fh)
        print(f"ambassador page {st}: {d['with_student']} of {d['eligible']} schools reached, {d['left_out']} left out, "
              f"{d['link']['reports']} reports through the ambassador link{'' if changed else ' (no change)'}")
    with open(os.path.join(data, "checked.json"), "w", encoding="utf-8") as fh:
        json.dump({"checked": as_of.isoformat()}, fh)


if __name__ == "__main__":
    main()
