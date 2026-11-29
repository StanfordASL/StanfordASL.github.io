#!/usr/bin/env python3
"""Daily publication sync for the ASL website.

Finds Marco's recent Google Scholar papers that include a current PhD student or
postdoc. Each one missing from content/bibliography/ASL_Bib.bib is added
automatically as a preprint (metadata from arXiv when available, else Scholar),
and the lab member closest to first author is emailed daily, cc Marco, asking
them to check the entry and add the venue. Reminders stop when they reply with
VALIDATE_PHRASE, or with DISMISS_PHRASE (which also removes the entry).

Schedule (one daily job): every day it reads replies and re-sends reminders from the
saved state, with no SerpAPI use. Once a week (from SCAN_NOT_BEFORE) it also scans
Scholar, spending at most (searches left - reserve) / (scans until the plan resets on
the 9th), so the budget holds whatever the lab's size. Members are matched by Scholar ID
(the paper must be on their own profile), or by full first name for members whose team
page has no gscholar ID.

Dry-run by default (prints the entries and emails, changes nothing).
  --send     write the bib, email, read replies, save state.
  --commit   with --send: commit and push the bib before emailing, so the
             email never points at an entry that isn't in the repo.
  --init     mark everything currently missing as handled (no entries, no emails).
  --fixture  read Scholar articles from a JSON file instead of calling SerpAPI.
  --show     print full email text and BibTeX.

Env: SERPAPI_KEY, GMAIL_USER, GMAIL_APP_PASSWORD, MARCO_EMAIL (default pavone@stanford.edu).
"""
import argparse, datetime as dt, difflib, email, imaplib, json, os, re, smtplib, subprocess
import sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from email.header import decode_header, make_header
from email.message import EmailMessage
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PEOPLE = ROOT / "public/_people"
BIB = ROOT / "content/bibliography/ASL_Bib.bib"
STATE = Path(__file__).resolve().parent / "publication_reminders_state.json"
REPO_URL = "https://github.com/StanfordASL/stanfordasl.github.io"
SITE_URL = "https://stanfordasl.github.io/publications/"
BOT_OWNER = "asl-reminder-bot"
REMIND_EVERY_DAYS, SINCE_YEARS = 1, 1  # remind daily until the member replies
RECHECK_DAYS, MAX_CHECKS = 7, 4  # papers not (yet) on any member's Scholar profile
# SerpAPI budget: 250 searches/month, plan resets on the 9th. Scholar is only scanned
# weekly; daily runs just read replies and re-send reminders from saved state.
SCAN_EVERY_DAYS, PLAN_RESET_DAY, SEARCH_RESERVE = 7, 9, 5
SCAN_NOT_BEFORE = dt.date(2026, 12, 9)  # current month's searches are nearly used up
VALIDATE_PHRASE = "I have validated this entry."
DISMISS_PHRASE = "This paper does not belong on the lab website."
# Current members whose team page has no email.
EMAIL_OVERRIDES = {"xilun zhang": "xilunz@stanford.edu", "yousef liang": "youzhil@stanford.edu",
                   "zhe fu": "zhefu@stanford.edu"}
# Papers never to add or email about (matched by title prefix).
SKIP_TITLES = ["Nemotron 3.5 Super and Lightning"]
ATOM = "{http://www.w3.org/2005/Atom}"


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def frontmatter(path):
    text = path.read_text()
    m = re.match(r"---\n(.*?)\n---", text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        if line.lstrip().startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_roster():
    """(members, marco). Members = current PhD students and postdocs."""
    members, marco = [], None
    for f in sorted(PEOPLE.glob("*.markdown")):
        fm = frontmatter(f)
        pos = fm.get("position")
        if pos not in ("phd", "postdoc", "faculty") or not fm.get("title"):
            continue
        p = {"name": fm["title"],
             "email": fm.get("email") or EMAIL_OVERRIDES.get(norm(fm["title"])),
             "scholar": (fm.get("gscholar") or "").split("&")[0] or None,
             "last": norm(fm.get("last") or fm["title"].split()[-1])}
        p["first"] = norm(fm["title"].replace("Prof.", "").split()[0])
        if pos == "faculty":
            marco = p
        else:
            members.append(p)
    return members, marco


def is_author(person, author):
    a = norm(author).split()
    if not a:
        return False
    # "M Foutter" / "Matt Foutter"; compare last name + first initial.
    last = person["last"].split()[-1]
    return a[-1] == last and a[0][:1] == person["first"][:1]


PROFILE_CACHE = {}


def on_profile(member, title):
    """Is this paper on the member's own Google Scholar profile? (one SerpAPI call per
    member per run, cached)."""
    sid = member["scholar"]
    if sid not in PROFILE_CACHE:
        try:
            data = serpapi(author_id=sid, sort="pubdate", num=100, hl="en")
            PROFILE_CACHE[sid] = [a.get("title", "") for a in data.get("articles", [])]
        except Exception as e:
            print(f"warn: could not fetch {member['name']}'s Scholar profile: {e}", file=sys.stderr)
            PROFILE_CACHE[sid] = None
    titles = PROFILE_CACHE[sid]
    return None if titles is None else any(same_title(title, t) for t in titles)


def full_name_match(member, author):
    """Without a Scholar ID, require the full first name (arXiv lists full names)."""
    a = norm(author).split()
    return is_author(member, author) and len(a[0]) > 1 and a[0] == member["first"]


def confirmed_recipient(title, authors, members):
    """Earliest author who is a current member, confirmed by Scholar ID when the member
    has one. Returns (member, how) or (None, reason)."""
    unresolved = False
    for a in authors:
        for m in members:
            if not is_author(m, a):
                continue
            if m["scholar"]:
                ok = on_profile(m, title)
                if ok:
                    return m, "scholar-id"
                unresolved |= ok is None
            elif full_name_match(m, a):
                return m, "full-name (no Scholar ID on team page)"
            else:
                print(f"warn: {a!r} may be {m['name']} but they have no Scholar ID and only "
                      f"initials are listed; not counting it for {title!r}", file=sys.stderr)
    return None, ("profile fetch failed" if unresolved else "no confirmed current member")


def bib_titles(bib_text):
    titles = re.findall(r"^\s*title\s*=\s*(.+?),?\s*$", bib_text, re.M)
    return [norm(re.sub(r"[{}]", "", t)) for t in titles]


def same_title(a, b):
    a, b = norm(a), norm(b)
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.9


def in_bib(title, titles):
    return any(same_title(title, t) for t in titles)


# --- Scholar (SerpAPI) -------------------------------------------------------

SERPAPI_CALLS, SERPAPI_CAP = 0, 0


def searches_left():
    """Searches left on the SerpAPI plan (the account endpoint itself is free)."""
    url = "https://serpapi.com/account.json?" + urllib.parse.urlencode(
        {"api_key": os.environ.get("SERPAPI_KEY", "")})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return int(json.load(r)["plan_searches_left"])
    except Exception as e:
        print(f"warn: could not read SerpAPI balance: {e}", file=sys.stderr)
        return None


def scan_cap(left, today):
    """Searches this scan may use: what's left, minus a reserve, split evenly over the
    scans remaining before the plan resets."""
    reset = today.replace(day=PLAN_RESET_DAY)
    if today.day >= PLAN_RESET_DAY:
        reset = (reset.replace(day=1) + dt.timedelta(days=32)).replace(day=PLAN_RESET_DAY)
    scans = max(1, -(-(reset - today).days // SCAN_EVERY_DAYS))
    return max(0, (left - SEARCH_RESERVE) // scans)


def serpapi(**params):
    global SERPAPI_CALLS
    key = os.environ.get("SERPAPI_KEY")
    if not key:
        sys.exit("SERPAPI_KEY not set (or use --fixture)")
    if SERPAPI_CALLS >= SERPAPI_CAP:
        raise RuntimeError(f"SerpAPI budget for this scan used ({SERPAPI_CAP} searches)")
    SERPAPI_CALLS += 1
    params.update(api_key=key, engine="google_scholar_author")
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return json.load(r)
        except (TimeoutError, urllib.error.URLError):
            if attempt == 1:
                raise
            time.sleep(5)


def fetch_articles(marco_id):
    data = serpapi(author_id=marco_id, sort="pubdate", num=40, hl="en")
    return data.get("articles", [])


LOOKUP_FAILURES = 0


def scholar_authors(article):
    """Scholar truncates long author lists with '...'; fetch the full list."""
    global LOOKUP_FAILURES
    authors = article.get("authors", "")
    if "..." in authors and article.get("citation_id") and LOOKUP_FAILURES < 3:
        try:
            data = serpapi(view_op="view_citation", citation_id=article["citation_id"], hl="en")
            authors = data.get("citation", {}).get("authors", authors)
        except Exception as e:  # keep the daily run alive; fall back to the truncated list
            LOOKUP_FAILURES += 1
            print(f"warn: Scholar author lookup failed for {article.get('title')!r}: {e}",
                  file=sys.stderr)
    return [a.strip() for a in authors.split(",") if a.strip() and a.strip() != "..."]


# --- arXiv -------------------------------------------------------------------

def arxiv_lookup(title, publication=""):
    """arXiv record for a paper (by the ID Scholar lists, else by title), or None."""
    m = re.search(r"arXiv:(\d{4}\.\d{4,5})", publication)
    if m:
        params = {"id_list": m.group(1)}
    else:
        params = {"search_query": 'ti:"' + re.sub(r"[^A-Za-z0-9 ]+", " ", title).strip() + '"',
                  "max_results": 5}
    url = "http://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)
    time.sleep(3)  # arXiv asks for at most one request every 3 seconds
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            feed = ET.fromstring(r.read())
    except Exception as e:
        print(f"warn: arXiv lookup failed for {title!r}: {e}", file=sys.stderr)
        return None
    for e in feed.findall(ATOM + "entry"):
        t = " ".join(e.findtext(ATOM + "title", "").split())
        if not same_title(t, title):
            continue
        arxiv_id = re.sub(r"v\d+$", "", e.findtext(ATOM + "id", "").rsplit("/abs/", 1)[-1])
        return {"id": arxiv_id, "title": t,
                "authors": [a.findtext(ATOM + "name", "").strip() for a in e.findall(ATOM + "author")],
                "abstract": " ".join(e.findtext(ATOM + "summary", "").split()),
                "year": e.findtext(ATOM + "published", "")[:4]}
    return None


# --- BibTeX ------------------------------------------------------------------

def bib_name(full):
    """'Luis A. Pabon' or 'LA Pabon' -> 'Pabon, L. A.'"""
    parts = full.replace(".", " ").split()
    if len(parts) < 2:
        return full
    given = parts[:-1]
    if len(given) == 1 and given[0].isupper() and len(given[0]) <= 3:
        initials = list(given[0])  # Scholar style "LA"
    else:
        initials = [g[0] for g in given]
    return f"{parts[-1]}, " + " ".join(i.upper() + "." for i in initials)


def tex(s):
    return re.sub(r"(?<!\\)([%&#])", r"\\\1", s.replace("{", "").replace("}", ""))


def make_key(authors, year, bib_text):
    lasts = [re.sub(r"[^A-Za-z]", "", unicodedata.normalize("NFKD", a.split()[-1])
                    .encode("ascii", "ignore").decode()) for a in authors[:2]]
    base = "".join(lasts[:2]) + ("EtAl" if len(authors) > 2 else "") + str(year)
    key, n = base, 0
    while re.search(r"@\w+\{" + re.escape(key) + ",", bib_text):
        n += 1
        key = base + "abcdefghijklmnopqrstuvwxyz"[n - 1]
    return key


def build_entry(art, authors, arxiv, year, bib_text, today):
    title = arxiv["title"] if arxiv else art.get("title", "")
    key = make_key(authors, year, bib_text)
    fields = [("author", " and ".join(bib_name(a) for a in authors)), ("title", tex(title))]
    if arxiv:
        fields += [("journal", f"arXiv preprint arXiv:{arxiv['id']}"), ("year", str(year)),
                   ("abstract", tex(arxiv["abstract"])),
                   ("url", f"https://arxiv.org/abs/{arxiv['id']}")]
    else:
        venue = re.sub(r",\s*\d{4}$", "", art.get("publication", "")).strip()
        fields += ([("journal", tex(venue))] if venue else []) + [("year", str(year))]
        if art.get("link"):
            fields.append(("url", art["link"]))
    fields += [("keywords", "sub"), ("owner", BOT_OWNER), ("timestamp", today.isoformat())]
    body = ",\n".join(f"  {k:<9} = {{{v}}}" for k, v in fields)
    return key, f"@article{{{key},\n{body}\n}}\n"


def insert_entry(bib_text, entry):
    marker = bib_text.find("\n@Comment{jabref-meta")
    if marker == -1:
        return bib_text.rstrip("\n") + "\n\n" + entry
    return bib_text[:marker].rstrip("\n") + "\n\n" + entry + bib_text[marker:]


def remove_bot_entry(bib_text, key):
    """Remove an entry this bot added (only if it still carries the bot owner)."""
    m = re.search(r"\n*@article\{" + re.escape(key) + r",.*?\n\}\n", bib_text, re.S)
    if not m or f"{{{BOT_OWNER}}}" not in m.group(0):
        return bib_text
    return bib_text[:m.start()] + "\n" + bib_text[m.end():]


def git_commit_push(paths, message):
    subprocess.run(["git", "add", *map(str, paths)], cwd=ROOT, check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        return
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=ROOT, check=True)
    for attempt in range(3):
        if subprocess.run(["git", "push", "-q"], cwd=ROOT).returncode == 0:
            return
        subprocess.run(["git", "pull", "-q", "--rebase"], cwd=ROOT, check=True)
    sys.exit("git push failed; not sending emails")


# --- Email -------------------------------------------------------------------

def send(msg_to, cc, subject, body):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = os.environ["GMAIL_USER"], msg_to, subject
    if cc:
        msg["Cc"] = cc
    msg.set_content(body)
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls()
        s.login(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"])
        s.send_message(msg)


def email_text(entry, authors_display, n):
    first = entry["recipient"].split()[0]
    subject = f"[ASL website] Please check your paper on the lab website: {entry['title']}"
    body = (
        f"Hi {first},\n\n"
        f"Google Scholar lists a publication with author list \"{authors_display}\" that was not "
        f"on the lab website:\n\n"
        f"  \"{entry['title']}\" ({entry['year']})\n  {entry['link']}\n\n"
        f"It has now been added to the lab website automatically as a preprint "
        f"({SITE_URL}). Because the entry was generated automatically from {entry['source']}, "
        f"it may contain mistakes. Please:\n\n"
        f"  1. Check the entry is populated correctly: title, author names and order, year, "
        f"and link.\n"
        f"  2. If the paper has been accepted at a conference or journal, add the venue "
        f"(for a conference, change it to @inproceedings with booktitle = {{...}}; for a "
        f"journal, set journal = {{...}}) and remove the line keywords = {{sub}}.\n\n"
        f"The entry has key {entry['bibkey']} in content/bibliography/ASL_Bib.bib in "
        f"{REPO_URL} (edit it directly or open a pull request). As added:\n\n"
        f"{entry['bibtex']}\n"
        f"When you have checked it (and fixed anything wrong), reply to this email with:\n\n"
        f"  {VALIDATE_PHRASE}\n\n"
        f"That stops these reminders. Replies are checked once a day, and you will get a "
        f"confirmation email when yours is recorded.\n\n"
        f"If this paper should not be on the lab website, speak with Marco first. Only if you "
        f"both agree, reply with:\n\n"
        f"  {DISMISS_PHRASE}\n\n"
        f"That removes the entry and stops these reminders.\n\n"
        f"Marco is cc'd. This is automated reminder #{n}; it repeats every day until you reply.\n")
    return subject, body


def top_of_reply(text):
    """Only the new text of a reply: drop the quoted original."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if (line.startswith(">") or re.match(r"On .*wrote:", s) or s.startswith("From:")
                or s.startswith("-----Original Message") or s.startswith("________")):
            break
        out.append(line)
    return "\n".join(out)


def message_text(msg):
    """Plain-text body; falls back to the HTML part for HTML-only replies."""
    parts = {"text/plain": "", "text/html": ""}
    for part in msg.walk():
        if part.get_content_type() in parts and part.get_payload(decode=True):
            parts[part.get_content_type()] += part.get_payload(decode=True).decode(errors="ignore")
    if parts["text/plain"].strip():
        return parts["text/plain"]
    html = re.split(r"(?i)<blockquote|<div[^>]*(gmail_quote|divRplyFwdMsg|appendonsend)", parts["text/html"])[0]
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", html)
    return re.sub(r"<[^>]+>", " ", html).replace("&nbsp;", " ")


def sender_allowed(sender, allowed):
    return sender in allowed or sender.endswith("@stanford.edu") or sender.endswith(".stanford.edu")


def read_replies(state, allowed):
    """Apply validate/dismiss replies from the inbox (and spam) to pending entries,
    and send each replier a confirmation so a missed reply can't go unnoticed."""
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not (user and pw):
        sys.exit("GMAIL_USER / GMAIL_APP_PASSWORD not set; cannot read replies")
    pending = {k: e for k, e in state.items() if e.get("status") == "pending"}
    if not pending:
        return
    since = (dt.date.today() - dt.timedelta(days=60)).strftime("%d-%b-%Y")
    recorded = []
    used = {e["msgid"] for e in state.values() if e.get("msgid")}  # each reply counts once
    m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
    m.login(user, pw)
    for folder in ("INBOX", '"[Gmail]/Spam"'):
        if m.select(folder, readonly=True)[0] != "OK":
            continue
        _, ids = m.search(None, f"(SINCE {since})")
        for i in ids[0].split():
            _, data = m.fetch(i, "(BODY.PEEK[])")
            msg = email.message_from_bytes(data[0][1])
            sender = email.utils.parseaddr(msg.get("From", ""))[1].lower()
            msgid = (msg.get("Message-ID") or "").strip()
            if not sender_allowed(sender, allowed) or msgid in used:
                continue
            reply = norm(top_of_reply(message_text(msg)))
            verdict = ("dismissed" if norm(DISMISS_PHRASE) in reply
                       else "validated" if norm(VALIDATE_PHRASE) in reply else None)
            if not verdict:
                continue
            subj = norm(str(make_header(decode_header(msg.get("Subject", "")))))
            open_ = {k: e for k, e in pending.items() if e["status"] == "pending"}
            hits = [k for k, e in open_.items() if k in subj or norm(e["title"]) in subj]
            about_known = any(k in subj or norm(e["title"]) in subj
                              for k, e in state.items() if not k.startswith("_") and e.get("title"))
            if not hits and not about_known:
                # Subject edited or a fresh email (not a reply about any tracked paper,
                # e.g. an old one already handled): use the sender's only pending paper.
                mine = [k for k, e in open_.items() if (e.get("email") or "").lower() == sender]
                hits = mine if len(mine) == 1 else []
            if not hits and not about_known:
                print(f"warn: {verdict} reply from {sender} matched no pending paper "
                      f"(subject {subj[:80]!r})", file=sys.stderr)
            for k in hits:
                pending[k].update(status=verdict, by=sender, on=dt.date.today().isoformat(),
                                  msgid=msgid)
                used.add(msgid)
                recorded.append((sender, pending[k]))
                print(f"{verdict.upper()} by {sender}: {pending[k]['title']}")
    m.logout()
    for sender, e in recorded:
        done = ("is marked as validated" if e["status"] == "validated"
                else "will be removed from the lab website")
        send(sender, None, f"[ASL website] Recorded: {e['title']}",
             f"Thanks. Your reply was recorded: the entry for \"{e['title']}\" {done}, "
             f"and you will not get further reminders about it.\n")


# --- Main --------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--commit", action="store_true")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--fixture")
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--scan", action="store_true", help="force a Scholar scan today")
    ap.add_argument("--no-scan", action="store_true", help="reminders and replies only")
    args = ap.parse_args()

    members, marco = load_roster()
    if not marco or not marco["scholar"]:
        sys.exit("Could not find Marco's Scholar ID in public/_people")
    marco_email = os.environ.get("MARCO_EMAIL") or "pavone@stanford.edu"
    bib_text = BIB.read_text()
    original_bib = bib_text
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    today = dt.date.today()
    tag = "SEND" if args.send else "DRY "

    if args.send and not args.fixture:
        allowed = {m["email"].lower() for m in members if m["email"]} | {marco_email.lower()}
        read_replies(state, allowed)
    for e in state.values():  # dismissed papers come off the site
        if e.get("status") == "dismissed" and e.get("bibkey") and not e.get("removed"):
            bib_text = remove_bot_entry(bib_text, e["bibkey"])
            e["removed"] = True

    # 1. Weekly (budgeted) Scholar scan: add each recent lab paper missing from the bib.
    global SERPAPI_CAP
    meta = state.setdefault("_meta", {})
    last = meta.get("last_scan")
    due = (today >= SCAN_NOT_BEFORE and
           (not last or (today - dt.date.fromisoformat(last)).days >= SCAN_EVERY_DAYS))
    articles = []
    if args.fixture:
        SERPAPI_CAP = 10 ** 6
        articles = json.load(open(args.fixture))
    elif args.scan or (due and not args.no_scan and (args.send or args.init)):
        left = searches_left()
        SERPAPI_CAP = 0 if left is None else scan_cap(left, today)
        print(f"scan: {left} searches left, this scan may use {SERPAPI_CAP}")
        if SERPAPI_CAP >= 1:
            articles = fetch_articles(marco["scholar"])
            meta["last_scan"] = today.isoformat()
    else:
        print(f"no Scholar scan today (last scan {last}; next due "
              f"{max(SCAN_NOT_BEFORE, dt.date.fromisoformat(last) + dt.timedelta(SCAN_EVERY_DAYS)) if last else SCAN_NOT_BEFORE})")
    titles = bib_titles(bib_text)
    for art in articles:
        title = art.get("title", "")
        year = int(art["year"]) if str(art.get("year", "")).isdigit() else today.year
        key = norm(title)
        prior = state.get(key)
        recheck = (prior and prior.get("status") == "not-lab"
                   and (today - dt.date.fromisoformat(prior["checked"])).days >= RECHECK_DAYS
                   and prior.get("checks", 0) < MAX_CHECKS)
        if (prior and not recheck) or year < today.year - SINCE_YEARS or in_bib(title, titles):
            continue
        if any(key.startswith(norm(t)) for t in SKIP_TITLES):
            continue
        if args.init:
            state[key] = {"title": title, "status": "preexisting"}
            continue
        arxiv = arxiv_lookup(title, art.get("publication", ""))
        authors = arxiv["authors"] if arxiv else scholar_authors(art)
        if not any(is_author(m, a) for a in authors for m in members):
            continue  # no current PhD/postdoc name on this paper at all
        who, how = confirmed_recipient(title, authors, members)
        if not who:
            if how != "profile fetch failed":  # Scholar profiles can lag; look again later
                state[key] = {"title": title, "status": "not-lab", "checked": today.isoformat(),
                              "checks": (prior or {}).get("checks", 0) + 1}
            print(f"skip ({how}): {title}")
            continue
        if not who["email"]:
            print(f"warn: no email for {who['name']}; skipping {title!r}", file=sys.stderr)
            continue
        if arxiv and arxiv["year"].isdigit():
            year = int(arxiv["year"])
        bibkey, bibtex = build_entry(art, authors, arxiv, year, bib_text, today)
        bib_text = insert_entry(bib_text, bibtex)
        titles.append(norm(title))
        state[key] = {
            "title": arxiv["title"] if arxiv else title, "year": year, "bibkey": bibkey,
            "bibtex": bibtex, "authors": ", ".join(authors),
            "source": "arXiv" if arxiv else "Google Scholar",
            "link": f"https://arxiv.org/abs/{arxiv['id']}" if arxiv else art.get("link", ""),
            "recipient": who["name"], "email": who["email"], "matched_by": how,
            "status": "pending",
            "sent": 0, "last": None, "added": today.isoformat()}
        print(f"{tag}  add {bibkey} ({state[key]['source']}; {who['name']} via {how}): "
              f"{state[key]['title']}")
        if args.show:
            print(bibtex)

    # 2. Commit the bib before any email points at it.
    if args.send and bib_text != original_bib:
        BIB.write_text(bib_text)
        if args.commit:
            git_commit_push([BIB], "Sync lab publications from Google Scholar [skip ci]")

    # 3. Email (and re-email daily) everyone with a pending entry.
    for key, e in state.items():
        if e.get("status") != "pending":
            continue
        if not in_bib(e["title"], bib_titles(bib_text)):
            e["status"] = "removed"  # someone took it off the site by hand
            continue
        if e["last"] and (today - dt.date.fromisoformat(e["last"])).days < REMIND_EVERY_DAYS:
            continue
        subject, body = email_text(e, e["authors"], e["sent"] + 1)
        print(f"{tag}  email {e['recipient']} <{e['email']}> cc {marco_email}: {e['title']}")
        if args.show:
            print(f"Subject: {subject}\n\n{body}\n{'-' * 60}")
        if args.send:
            send(e["email"], marco_email, subject, body)
        e.update(sent=e["sent"] + 1, last=today.isoformat())

    if args.send or args.init:
        STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
