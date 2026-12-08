#!/usr/bin/env python3
"""
Audition Digest -- weekly job.

Pulls audition listings from public feeds, drops anything that isn't
actually a performer audition (stage manager postings, non-audition gig
listings), runs what's left through the Claude API against Ben's
exclusion criteria, and emails the result.

This is meant to run standalone, outside of any Claude chat. See
.github/workflows/digest.yml for the scheduled job that runs it.

Required environment variables (set as GitHub repo secrets, never
committed to the repo):
    ANTHROPIC_API_KEY   Claude API key, from console.anthropic.com
    GMAIL_ADDRESS        the Gmail account that logs in and SENDS the digest
                          (this is the one with the app password below)
    GMAIL_APP_PASSWORD   the app password for GMAIL_ADDRESS (NOT its account password)
    GMAIL_RECIPIENT       the Gmail address the digest actually gets sent TO
                          (a different address from GMAIL_ADDRESS, on purpose)

--- Known rough edge, read before the first live run ---
The BroadwayWorld and Playbill parsers below were written from a cleaned
text preview of each page, not from the raw HTML, since the environment
that built this script couldn't fetch these two sites directly to inspect
real CSS selectors. They use resilient patterns (matching on URL shape and
known text patterns) rather than exact class names, which should hold up,
but the FIRST run should be a manual one (see README) so any parsing
mismatch shows up immediately in the debug output instead of silently
sending an empty or broken digest.

Feeds NOT included yet: NYCastings and Mandy.com. Both render their real
listings with JavaScript, so a plain HTTP fetch (what this script does)
comes back empty for those two. Adding them needs a headless-browser step
(e.g. Playwright), which is heavier to run on a schedule, deliberately left
out of v1 to keep this simple and working first.
"""

import os
import re
import sys
import smtplib
from datetime import datetime, date, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests
from bs4 import BeautifulSoup
import anthropic

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    )
}

BROADWAYWORLD_URL = "https://www.broadwayworld.com/theatre-auditions/"
PLAYBILL_URL = "https://playbill.com/jobs"

# Where the interactive pick-list page lives once GitHub Pages is turned on
# for this repo (Settings > Pages > Deploy from a branch > main > /docs).
PAGE_URL = "https://benasaykwee.github.io/Audition-Digest/"
PAGE_PATH = "docs/index.html"  # relative to the repo root, must match Pages source

# BroadwayWorld role types that are never a performer audition. Dropped
# before classification runs, since this is a plain category check, not
# a judgment call.
BWW_DROP_ROLE_SUBSTRINGS = ["stage manager"]

# Playbill lists many job categories on the same page. Only "Performer"
# postings belong in an audition digest.
PLAYBILL_KEEP_CATEGORIES = {"Performer"}

PLAYBILL_CATEGORIES = [
    "Academic/Instructor", "Administrative", "Career Services and Spaces",
    "Classes", "Coaching", "Design", "Directorial", "Editorial/Writing",
    "Festival/Competition Submissions", "Internship", "Musician",
    "Non-Theatrical", "Other", "Performer", "Services", "Technical",
]

CLASSIFIER_SYSTEM_PROMPT = """You are the filter for a personal weekly audition digest. Ben is a performer reviewing casting listings pulled from public audition feeds. Given a batch of listings, decide which to keep and which to drop, based only on the criteria below. This digest is for Ben's personal use only. It is never published or shared.

Drop a listing if it is:
- A cruise line audition (any onboard cruise ship performing role)
- A theme park audition (Disney, Universal, Six Flags, or any amusement/theme park entertainment role)
- A dancer-only call (the role is exclusively for dancers, with no singing or acting component)
- A women-only call (the casting notice restricts submissions to women or female-identifying performers)

Keep everything else. That includes calls that don't mention gender, mixed-gender ensembles, and any role for actors, singers, or actor-singers.

If a listing is ambiguous, keep it, mark it ambiguous, and explain why you weren't sure, rather than silently dropping something that might matter.

Return a JSON array only, no other text, one object per listing, in the same order as given. The "decision" field must be exactly the string "keep" or the string "exclude", no other values:
[{"id": 1, "decision": "keep", "ambiguous": false, "reason": "one sentence"}, ...]"""


def log(msg):
    print(f"[digest] {msg}", file=sys.stderr)


def norm_key(s):
    """Strips everything but letters and numbers, lowercased, for use in
    dedup keys only (never for display). Without this, "Traguna
    Productions, Corp." and "Traguna Productions, Corp" read as two
    different companies and the same posting gets listed twice."""
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def fetch_broadwayworld():
    """Returns a list of listing dicts pulled from BroadwayWorld's audition board."""
    resp = requests.get(BROADWAYWORLD_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    listings = []
    seen = set()
    seen_urls = set()
    for link in soup.find_all("a", href=re.compile(r"/equity-audition/")):
        title = link.get_text(strip=True)
        href = link.get("href", "")
        if not title or not href:
            continue

        # Every BroadwayWorld posting has a second anchor next to the real
        # one: a "Get audition information" call-to-action link pointing at
        # the exact same posting. Left in, it doubles every single listing
        # (confirmed live on 2026-07-28, ~150 real listings became ~300).
        # Skip it here so it's never treated as a second, distinct listing.
        if title.lower().startswith("get audition information"):
            continue

        # The company/role/location/deadline line sits near the title link
        # in the page's own layout, separated by middle-dots ("·").
        meta_text = ""
        container = link.find_parent(["div", "li", "article"])
        if container:
            meta_text = container.get_text(" ", strip=True)
        if meta_text.startswith(title):
            # the container's text usually includes the title itself first,
            # since the link lives inside it, strip that back off
            meta_text = meta_text[len(title):].strip()
        parts = [p.strip() for p in meta_text.split("·") if p.strip()]
        company = parts[0] if len(parts) > 0 else ""
        role = parts[1] if len(parts) > 1 else ""
        date_match = re.search(r"\d{1,2}/\d{1,2}/\d{4}", meta_text)
        deadline = date_match.group(0) if date_match else ""
        location = ""
        if len(parts) > 2:
            location = re.sub(r"\s*\d{1,2}/\d{1,2}/\d{4}\s*$", "", parts[2]).strip()

        # Belt-and-suspenders: also dedup by the raw href. If BroadwayWorld
        # ever changes the CTA link's wording, two links sharing a URL still
        # won't produce two listings.
        key = (norm_key(title), norm_key(company), norm_key(role), deadline)
        if key in seen or href in seen_urls:
            continue
        seen.add(key)
        seen_urls.add(href)

        if any(s in role.lower() for s in BWW_DROP_ROLE_SUBSTRINGS):
            continue  # pre-filter: not a performer role, skip before classifying

        listings.append({
            "title": title,
            "company": company,
            "role": role or "Performer",
            "location": location,
            "deadline": deadline,
            "url": href if href.startswith("http") else "https://www.broadwayworld.com" + href,
            "source": "BroadwayWorld",
        })

    log(f"BroadwayWorld: parsed {len(listings)} performer listings")
    return listings


def playbill_audition_date(title):
    """Playbill puts the actual audition date inside the listing title, in
    MM.DD.YY form inside parentheses, e.g.
        "Faydra - NYC EPA (08.27.26)"
        "Artistry Theatre 2027 Season - EPA (08.31.26) & (09.01.26)"
    Returns the LATEST such date as MM/DD/YYYY (an audition spanning two days
    isn't past until the second one is), or "" when the title has no date at
    all, which is common for open-ended postings. Returning "" is deliberate:
    downstream, a listing with no deadline is kept rather than dropped, since
    "no stated closing date" should not mean "already closed"."""
    found = []
    for mm, dd, yy in re.findall(r"\((\d{1,2})\.(\d{1,2})\.(\d{2})\)", title):
        try:
            found.append(date(2000 + int(yy), int(mm), int(dd)))
        except ValueError:
            continue  # e.g. a version number in parens that isn't a real date
    return max(found).strftime("%m/%d/%Y") if found else ""


def fetch_playbill():
    """Returns a list of listing dicts pulled from Playbill's job board, Performer category only."""
    resp = requests.get(PLAYBILL_URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    cat_pattern = "|".join(re.escape(c) for c in PLAYBILL_CATEGORIES)
    listings = []
    seen_urls = set()
    # Matches both the absolute form (https://playbill.com/job/...) and the
    # relative form (/job/...). The original pattern only accepted absolute
    # URLs, which is the most likely reason Playbill silently vanished from
    # the digest between 2026-08-01 and 2026-08-16: no error, no failed run,
    # just zero matches. Accepting both shapes means a future switch back
    # doesn't break it again either.
    job_link = re.compile(r"^(?:https?://(?:www\.)?playbill\.com)?/job/")
    for link in soup.find_all("a", href=job_link):
        text = link.get_text(" ", strip=True)
        if not text:
            continue

        # IMPORTANT: the trailing date on a Playbill row is the date the
        # posting went up, NOT a deadline. Treating it as a deadline is what
        # made Playbill appear to vanish from the digest in August 2026:
        # every listing posted before today got thrown away by drop_expired(),
        # silently, with no error. Captured as "posted" and used only for
        # staleness, never for expiry.
        date_match = re.search(r"\d{2}/\d{2}/\d{4}$", text)
        posted = date_match.group(0) if date_match else ""
        body = text[: date_match.start()].strip() if date_match else text

        cat_match = re.match(rf"({cat_pattern})", body)
        category = cat_match.group(1) if cat_match else ""
        if category not in PLAYBILL_KEEP_CATEGORIES:
            continue  # pre-filter: only performer-category postings

        rest = body[len(category):].strip()
        paid = rest.startswith("Paid")
        if paid:
            rest = rest[len("Paid"):].strip()
        rest = re.sub(r"\s+US$", "", rest).strip()  # trailing country code, not meaningful content

        # Relative hrefs need the domain put back on, or the digest's links
        # would point nowhere.
        href = link.get("href", "")
        url = href if href.startswith("http") else "https://playbill.com" + href
        if url in seen_urls:
            continue  # same posting linked twice on the page
        seen_urls.add(url)

        # Playbill's listing text flattens title, company, and city into one
        # run with no reliable delimiter between them (unlike BroadwayWorld,
        # which uses a real "·" separator). Splitting company/location out
        # of that blob turned out to be unreliable in testing, capitalized
        # company names get confused with capitalized city names, so this
        # keeps the whole thing as one description rather than guessing
        # wrong and mislabeling a company as a city. The listing's own link
        # still goes to the full posting if the detail matters.
        listings.append({
            "title": rest,
            "company": "",
            "role": "Performer" + (" (Paid)" if paid else ""),
            "location": "",
            "deadline": playbill_audition_date(rest),
            "posted": posted,
            "url": url,
            "source": "Playbill",
        })

    log(f"Playbill: parsed {len(listings)} performer-category listings")

    if not listings:
        # Diagnostics, only when the parse comes back empty. Playbill went
        # silent sometime between 2026-08-01 and 2026-08-16 and a first fix
        # attempt (accepting relative hrefs) did not bring it back, so rather
        # than guessing a third time these lines report what the server
        # actually handed us. Reading them:
        #   tiny byte count / title like "Just a moment" -> bot wall or
        #     challenge page returned with a 200, not real content
        #   normal byte count but 0 job anchors -> the list is now rendered
        #     by JavaScript, which a plain fetch can't see
        #   job anchors present -> markup is fine, the text/category parsing
        #     below them is what needs updating, and the samples show how
        anchors = soup.find_all("a")
        job_hrefs = [a.get("href", "") for a in anchors if "/job/" in (a.get("href") or "")]
        title_tag = soup.title.string.strip() if soup.title and soup.title.string else "(no title)"
        log(f"Playbill diagnostics: HTTP {resp.status_code}, {len(resp.text)} bytes, "
            f"{len(anchors)} anchors total, {len(job_hrefs)} with '/job/' in the href")
        log(f"Playbill diagnostics: page title {title_tag!r}")
        for h in job_hrefs[:3]:
            match = [a for a in anchors if a.get("href") == h]
            sample = match[0].get_text(" ", strip=True)[:160] if match else ""
            log(f"Playbill diagnostics: href={h!r} text={sample!r}")
        if not job_hrefs:
            log(f"Playbill diagnostics: first 300 chars of response {resp.text[:300]!r}")

    return listings


STALE_AFTER_DAYS = 45  # how long a Playbill posting stays worth showing


def drop_expired(listings, today):
    kept = []
    for item in listings:
        d = parse_date(item["deadline"])
        if d and d < today:
            continue  # deadline already passed, not actionable

        # Playbill rows carry a posting date instead of a deadline. It must
        # never be used for expiry (that bug hid the whole feed for weeks),
        # but a listing put up months ago and still undated isn't useful
        # either, so it's used purely as a staleness cutoff.
        posted = parse_date(item.get("posted", ""))
        if posted and (today - posted).days > STALE_AFTER_DAYS:
            continue

        kept.append(item)
    return kept


def parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%m/%d/%Y").date()
    except ValueError:
        return None


BATCH_SIZE = 40  # keeps each classifier call's output well under the token cap


def classify_batch(client, batch, start_index):
    """Classifies one batch of listings (already-1-indexed relative to the
    full list via start_index). Returns {absolute_index: decision_dict}."""
    numbered = "\n".join(
        f"{start_index + i}. Title: {item['title']} | Company: {item['company']} | "
        f"Role: {item['role']} | Location: {item['location']} | "
        f"Deadline: {item['deadline']}"
        for i, item in enumerate(batch)
    )

    # Model changed 2026-12-08: claude-sonnet-4-5 was retired on 2026-11-30 and
    # the Dec 6 run died on a 404. The current Sonnet thinks before it answers,
    # so the reply can open with a thinking block: read the text blocks, never
    # content[0]. max_tokens is doubled because thinking spends from it too.
    response = client.messages.create(
        model="claude-sonnet-5-5",
        max_tokens=16000,
        system=CLASSIFIER_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": numbered}],
    )

    raw = "".join(b.text for b in response.content if b.type == "text").strip()
    if not raw:
        log(f"Classifier returned no text for batch starting at {start_index}. "
            f"stop_reason: {response.stop_reason!r}")
        raise RuntimeError("classifier returned no text")
    import json
    try:
        decisions = json.loads(raw)
    except json.JSONDecodeError:
        try:
            # model sometimes wraps JSON in a code fence despite instructions
            cleaned = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
            decisions = json.loads(cleaned)
        except json.JSONDecodeError:
            # log a chunk of the raw response so a future failure is debuggable
            # from the Actions log alone, without needing another round trip
            log(f"Classifier returned unparseable JSON for batch starting at {start_index}. "
                f"First 500 chars: {raw[:500]!r}")
            raise

    return {d["id"]: d for d in decisions}


def classify(listings):
    """Calls the Claude API in batches (to keep each response well under the
    output token cap) and returns the same listings, each with 'decision',
    'ambiguous', and 'reason' added."""
    if not listings:
        return []

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    by_id = {}
    for start in range(0, len(listings), BATCH_SIZE):
        batch = listings[start : start + BATCH_SIZE]
        by_id.update(classify_batch(client, batch, start + 1))

    for i, item in enumerate(listings):
        d = by_id.get(i + 1, {"decision": "keep", "ambiguous": True, "reason": "No classifier response for this item."})
        item["decision"] = d.get("decision", "keep")
        item["ambiguous"] = d.get("ambiguous", False)
        item["reason"] = d.get("reason", "")

    log(f"Classifier: {sum(1 for i in listings if i['decision']=='keep')} kept, "
        f"{sum(1 for i in listings if i['decision']=='exclude')} dropped, "
        f"{sum(1 for i in listings if i.get('ambiguous'))} ambiguous")
    return listings


def meta_line(item):
    parts = [item["role"]]
    if item["location"]:
        parts.append(item["location"])
    # Prefer a real deadline. Failing that, a Playbill posting date is still
    # useful context (how fresh is this?), and is labelled as such so it can't
    # be misread as a closing date the way the code itself once misread it.
    if item["deadline"]:
        parts.append(f"Deadline {item['deadline']}")
    elif item.get("posted"):
        parts.append(f"Posted {item['posted']}")
    else:
        parts.append("No date listed")
    parts.append(item["source"])
    return " &middot; ".join(parts)


def listing_html(item):
    return f"""<p style="margin:0 0 14px;"><b style="color:#c9a227;">{item['title']}</b>{' — ' + item['company'] if item['company'] else ''}<br>
<span style="color:#8f8878;font-size:12px;">{meta_line(item)}</span><br>
<i style="color:#7a9d8a;font-size:12px;">{item['reason']}</i></p>"""


def borderline_html(item):
    where = item["company"] or item["location"] or item["source"]
    return f"""<p style="margin:0 0 10px;color:#c9bfae;font-size:12px;line-height:1.5;"><b style="color:#e0d3b0;">{item['title']}</b> ({where}) &mdash; {item['reason']}</p>"""


def render_html(this_week, upcoming, borderline, week_of, sources_used):
    """The email itself. Deliberately short: a count and a link to the
    interactive pick-list page (render_listing_page), rather than every
    listing inline, since a wall of ~150 listings in an inbox is the
    overwhelming thing this page exists to fix."""
    total = len(this_week) + len(upcoming)
    urgent = sum(1 for i in this_week if parse_date(i["deadline"]) == date.today())

    urgent_line = (
        f'<div style="color:#a5514f;font-size:13px;margin-top:10px;">{urgent} of these close TODAY.</div>'
        if urgent else ""
    )

    return f"""<div style="background:#14100f;padding:24px 0;font-family:Georgia,'Times New Roman',serif;">
<table role="presentation" width="600" align="center" cellpadding="0" cellspacing="0" style="width:600px;max-width:600px;margin:0 auto;background:#1a1614;border:1px solid #c9a227;">
<tr><td style="padding:26px 28px;text-align:center;border-bottom:1px solid #c9a227;">
<div style="color:#8a7350;font-size:11px;letter-spacing:4px;text-transform:uppercase;margin-bottom:8px;">Weekly casting notes</div>
<div style="color:#c9a227;font-size:28px;letter-spacing:1px;">The Audition Digest</div>
<div style="color:#8f6b6b;font-size:13px;margin-top:8px;font-style:italic;">Week of {week_of}</div>
</td></tr>
<tr><td style="padding:28px 28px 8px;text-align:center;color:#ece6da;font-size:16px;line-height:1.6;">
{total} listings made it through this week, {len(borderline)} flagged as borderline, pulled from {sources_used}.
{urgent_line}
</td></tr>
<tr><td style="padding:16px 28px 28px;text-align:center;">
<a href="{PAGE_URL}" style="display:inline-block;background:#c9a227;color:#1a1614;font-family:Georgia,serif;font-size:15px;font-weight:bold;text-decoration:none;padding:14px 28px;border:1px solid #8a7350;">Open this week's listings</a>
</td></tr>
<tr><td style="padding:0 28px 24px;color:#6b6355;font-size:11px;line-height:1.6;border-top:1px solid #3a332c;padding-top:16px;">
That page lets you check off what you want to pursue and dismiss the rest, then email yourself just your picks. Sources: {sources_used}. NYCastings and Mandy.com aren't in this feed yet, both need a headless-browser fetch.
</td></tr>
</table>
</div>"""


def render_listing_page(this_week, upcoming, borderline, week_of, sources_used, mailto_recipients, display_recipients):
    """The full interactive checklist page, published to GitHub Pages
    (see PAGE_URL / PAGE_PATH). Plain HTML/CSS/JS, no build step, no
    external libraries, so it keeps working with nothing to maintain.

    Each listing gets a checkbox ("I'm interested") and a dismiss button
    ("not for me"). Picks and dismissals are remembered per-week in the
    browser's local storage, so reloading the page during the week doesn't
    lose progress. "Email my picks" builds a plain-text summary of the
    checked items and hands off to the browser's own mail client, addressed
    to both Gmail accounts (mailto_recipients is comma-separated for the
    link itself; display_recipients is the same list written out for
    people, "X and Y" instead of "X,Y")."""

    def row(item, idx):
        where = item["company"] or item["location"] or item["source"]
        return f"""<div class="listing" data-key="{idx}" data-title="{html_attr(item['title'])}" data-where="{html_attr(where)}" data-deadline="{html_attr(item['deadline'])}" data-url="{html_attr(item['url'])}">
  <div class="row-top">
    <label class="pick-label"><input type="checkbox" class="pick"> <span class="pick-title">{item['title']}</span>{' <span class="pick-company">— ' + item['company'] + '</span>' if item['company'] else ''}</label>
    <button type="button" class="dismiss" title="Not for me">dismiss</button>
  </div>
  <div class="meta">{meta_line(item)}</div>
  <div class="reason">{item['reason']}</div>
</div>"""

    this_week_html = "\n".join(row(i, f"tw{n}") for n, i in enumerate(this_week)) or '<p class="empty">Nothing this week.</p>'
    upcoming_html = "\n".join(row(i, f"up{n}") for n, i in enumerate(upcoming)) or '<p class="empty">Nothing further out yet.</p>'
    borderline_html_block = "\n".join(row(i, f"bl{n}") for n, i in enumerate(borderline)) or '<p class="empty">Nothing borderline this week.</p>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Audition Digest — week of {week_of}</title>
<style>
  body {{ background:#14100f; color:#ece6da; font-family:Georgia,'Times New Roman',serif; margin:0; padding:24px 16px 80px; }}
  .wrap {{ max-width:640px; margin:0 auto; }}
  header {{ text-align:center; border-bottom:1px solid #c9a227; padding-bottom:20px; margin-bottom:20px; }}
  .tagline {{ color:#8a7350; font-size:11px; letter-spacing:4px; text-transform:uppercase; margin-bottom:8px; }}
  h1 {{ color:#c9a227; font-size:28px; letter-spacing:1px; margin:0; }}
  .weekof {{ color:#8f6b6b; font-size:13px; margin-top:8px; font-style:italic; }}
  .picks-bar {{ position:sticky; top:0; background:#1a1614; border:1px solid #c9a227; padding:12px 16px; margin-bottom:20px; display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; }}
  .picks-count {{ color:#ece6da; font-size:14px; }}
  .picks-count b {{ color:#c9a227; }}
  button.send {{ background:#c9a227; color:#1a1614; font-family:Georgia,serif; font-size:14px; font-weight:bold; border:1px solid #8a7350; padding:10px 18px; cursor:pointer; }}
  button.send:disabled {{ opacity:0.4; cursor:default; }}
  h2 {{ color:#2f6f52; font-size:15px; letter-spacing:2px; text-transform:uppercase; border-bottom:1px solid #2f6f52; padding-bottom:6px; margin:28px 0 12px; }}
  .listing {{ border:1px solid #3a332c; padding:12px 14px; margin-bottom:10px; background:#1a1614; }}
  .listing.picked {{ border-color:#c9a227; background:#231c14; }}
  .listing.dismissed {{ display:none; }}
  .row-top {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; }}
  .pick-label {{ display:flex; align-items:flex-start; gap:8px; cursor:pointer; font-size:15px; }}
  .pick-label input {{ margin-top:4px; }}
  .pick-title {{ color:#c9a227; }}
  .pick-company {{ color:#ece6da; }}
  .dismiss {{ background:none; border:1px solid #5c1a1a; color:#a5514f; font-size:11px; padding:4px 10px; cursor:pointer; white-space:nowrap; }}
  .meta {{ color:#8f8878; font-size:12px; margin:6px 0 4px 24px; }}
  .reason {{ color:#7a9d8a; font-size:12px; font-style:italic; margin-left:24px; }}
  .empty {{ color:#8f8878; font-size:13px; }}
  .borderline h2 {{ color:#a5514f; border-color:#5c1a1a; }}
  footer {{ color:#6b6355; font-size:11px; line-height:1.6; border-top:1px solid #3a332c; padding-top:16px; margin-top:32px; }}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div class="tagline">Weekly casting notes</div>
  <h1>The Audition Digest</h1>
  <div class="weekof">Week of {week_of}</div>
</header>

<div class="picks-bar">
  <div class="picks-count"><b id="pick-count">0</b> picked so far</div>
  <button type="button" class="send" id="send-btn" disabled>Email my picks</button>
</div>

<h2>This week</h2>
{this_week_html}

<h2>Upcoming</h2>
{upcoming_html}

<div class="borderline">
<h2>Borderline — worth a second look</h2>
{borderline_html_block}
</div>

<footer>
Sources: {sources_used}. Check things off as you go, they'll stay checked if you come back to this page later this week. "Email my picks" sends a plain list to {display_recipients}.
</footer>
</div>

<script>
(function() {{
  var weekKey = "digest-{week_of}".replace(/[^a-zA-Z0-9]/g, "-");
  var recipient = {mailto_recipients!r};

  function storageKey(el) {{ return weekKey + ":" + el.dataset.key; }}

  function updateCount() {{
    var picked = document.querySelectorAll(".listing .pick:checked").length;
    document.getElementById("pick-count").textContent = picked;
    document.getElementById("send-btn").disabled = picked === 0;
  }}

  document.querySelectorAll(".listing").forEach(function(el) {{
    var saved = localStorage.getItem(storageKey(el));
    var checkbox = el.querySelector(".pick");
    if (saved === "picked") {{
      checkbox.checked = true;
      el.classList.add("picked");
    }} else if (saved === "dismissed") {{
      el.classList.add("dismissed");
    }}

    checkbox.addEventListener("change", function() {{
      el.classList.toggle("picked", checkbox.checked);
      localStorage.setItem(storageKey(el), checkbox.checked ? "picked" : "");
      updateCount();
    }});

    el.querySelector(".dismiss").addEventListener("click", function() {{
      el.classList.add("dismissed");
      localStorage.setItem(storageKey(el), "dismissed");
      updateCount();
    }});
  }});

  document.getElementById("send-btn").addEventListener("click", function() {{
    var lines = [];
    document.querySelectorAll(".listing .pick:checked").forEach(function(cb) {{
      var el = cb.closest(".listing");
      lines.push("- " + el.dataset.title + " (" + el.dataset.where + ") — deadline " + (el.dataset.deadline || "n/a") + (el.dataset.url ? " — " + el.dataset.url : ""));
    }});
    var subject = "My audition picks — week of {week_of}";
    var body = "Picked from this week's audition digest:\\n\\n" + lines.join("\\n");
    window.location.href = "mailto:" + recipient + "?subject=" + encodeURIComponent(subject) + "&body=" + encodeURIComponent(body);
  }});

  updateCount();
}})();
</script>
</body>
</html>"""


def html_attr(s):
    """Minimal escaping for values placed inside HTML attributes."""
    return (s or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def send_email(html, subject):
    # GMAIL_ADDRESS is the sending account only, it logs in and sends but
    # is never the destination. GMAIL_RECIPIENT is where the digest actually
    # lands. These are deliberately two different Gmail accounts.
    sender_address = os.environ["GMAIL_ADDRESS"]
    app_password = os.environ["GMAIL_APP_PASSWORD"]
    recipient_address = os.environ["GMAIL_RECIPIENT"]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender_address
    msg["To"] = recipient_address
    msg.attach(MIMEText("This email requires HTML to view. Open it in a normal email client.", "plain"))
    msg.attach(MIMEText(html, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender_address, app_password)
        server.send_message(msg)
    log(f"Sent digest from {sender_address} to {recipient_address}")


def main():
    today = date.today()
    week_of = today.strftime("%B %d, %Y")
    cutoff = today + timedelta(days=6)  # "this week" window

    bww = fetch_broadwayworld()
    playbill = fetch_playbill()

    # A feed returning zero listings is almost always a parser that's gone
    # stale against a site redesign, not a genuinely empty board. It doesn't
    # raise, doesn't fail the run, and the digest still sends, so without
    # this line it goes unnoticed for weeks (which is exactly what happened
    # to Playbill in August 2026). Loud in the log, harmless to the run.
    for name, items in (("BroadwayWorld", bww), ("Playbill", playbill)):
        if not items:
            log(f"WARNING: {name} returned 0 listings. The site's markup has "
                f"probably changed and its parser needs a look.")

    all_listings = bww + playbill
    all_listings = drop_expired(all_listings, today)
    log(f"{len(all_listings)} performer listings after pre-filter and expiry check")

    all_listings = classify(all_listings)

    kept = [i for i in all_listings if i["decision"] == "keep" and not i.get("ambiguous")]
    borderline = [i for i in all_listings if i.get("ambiguous")]

    def in_this_week(item):
        d = parse_date(item["deadline"])
        return d is None or d <= cutoff

    this_week = [i for i in kept if in_this_week(i)]
    upcoming = [i for i in kept if not in_this_week(i)]

    sources_used = ", ".join(sorted(set(i["source"] for i in all_listings))) or "no sources"

    # The pick-list page's "Email my picks" button addresses both Gmail
    # accounts (the one Quest Board watches, and the sending account itself),
    # reusing the two secrets already set up for the weekly digest send
    # rather than needing a new one just for this.
    pick_addresses = [os.environ["GMAIL_RECIPIENT"], os.environ["GMAIL_ADDRESS"]]
    mailto_recipients = ",".join(pick_addresses)
    display_recipients = " and ".join(pick_addresses)

    page_html = render_listing_page(this_week, upcoming, borderline, week_of, sources_used, mailto_recipients, display_recipients)
    os.makedirs(os.path.dirname(PAGE_PATH), exist_ok=True)
    with open(PAGE_PATH, "w", encoding="utf-8") as f:
        f.write(page_html)
    log(f"Wrote pick-list page to {PAGE_PATH}")

    email_html = render_html(this_week, upcoming, borderline, week_of, sources_used)
    subject = f"Audition Digest — week of {week_of}"
    send_email(email_html, subject)


if __name__ == "__main__":
    main()
