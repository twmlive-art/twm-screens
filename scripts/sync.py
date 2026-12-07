"""
TWM Screens sync.

SOURCE 1 (automatic): the venue website calendar.
  Every event on https://threewisemonkeyscolchester.com/calendar/ already has a date and a poster.
  We pull those, so anything on sale is on the screens with nobody uploading anything.

SOURCE 2 (in-house promos): the site/extras/ folder in this repo.
  For things that aren't events: how-to-book videos, bar menus, house rules, offers.
  Drop files in on github.com (Add file > Upload files). Same naming rules as below.

SOURCE 3 (drag and drop): a Google Drive folder shared as "Anyone with the link can view".
  Set DRIVE_PUBLIC_FOLDER_ID in the workflow. Staff drop files in Drive; no Google keys needed.

SOURCE 4 (optional): a private Drive folder via service account, only if GDRIVE_FOLDER_ID and GDRIVE_SA_JSON are set.

  File naming (sources 2, 3 and 4):
    2026-10-31 Halloween.mp4        -> until 6am the morning after 31 Oct
    Bar Menu [15s].png              -> no date = always; 15 second hold
    Spin to Win [40s].html          -> animated slide (repo extras folder only)
    site/topfloor/Studio Hire @noqr [12s].jpg -> Top Floor TV only (?screen=topfloor); @noqr = no "what's on" QR tile
    Sliders Special.png + a line in site/sellout.txt -> off once the till has sold N (needs SQUARE_TOKEN)
    _draft.mp4                      -> ignored

Output: site/media/*, site/playlist.json, site/status.html
"""
import datetime as dt
import hashlib
import html
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

SITE_URL = os.environ.get("VENUE_CALENDAR_URL", "https://threewisemonkeyscolchester.com/calendar/")
UA = "TWM-Screens/1.0 (+venue signage)"
VIDEO_EXT = {".mp4", ".m4v", ".webm"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
HTML_EXT = {".html", ".htm"}   # animated in-house slides, site/extras/ only
MAX_MB = 95
WARN_MB = 40
LOOKAHEAD_DAYS = int(os.environ.get("LOOKAHEAD_DAYS", "60"))   # don't advertise gigs 4 months out
MAX_EVENTS = int(os.environ.get("MAX_EVENTS", "25"))           # keep the loop watchable
# Listings whose "poster" is an auto-named photo upload (e.g. 09-08-2026-102113-3840.jpg, the
# Fringe-style listings) rather than a designed graphic. Set to "0" to show them anyway.
SKIP_PHOTO_POSTERS = os.environ.get("SKIP_PHOTO_POSTERS", "1") != "0"
PHOTO_NAME_RE = re.compile(r"^\d{2}-\d{2}-\d{4}-\d{6}-\d{4}\.(jpe?g|png|webp)$", re.I)
UK = ZoneInfo("Europe/London")

NAME_RE = re.compile(r"^\s*(\d{4})[-_. ](\d{2})[-_. ](\d{2})[\s_\-]*(.*)$")
SECS_RE = re.compile(r"\[(\d{1,3})\s*s\]", re.I)
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}


# ---------------------------------------------------------------- helpers
def fetch(url, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    return data if binary else data.decode("utf-8", "replace")


def still_current(until, now):
    """Keep an item until 6am UK the day after its date (matches the player)."""
    if until is None:
        return True
    today = now.date().isoformat()
    if until >= today:
        return True
    yesterday = (now.date() - dt.timedelta(days=1)).isoformat()
    return until == yesterday and now.hour < 6


def parse_uk_date(text):
    """'October 5, 2026' -> '2026-10-05'. Returns None if it doesn't parse."""
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", text)
    if not m or m.group(1).lower() not in MONTHS:
        return None
    try:
        return dt.date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()
    except ValueError:
        return None


# ---------------------------------------------------------------- website
ITEM_RE = re.compile(r'<div class="em-event em-item[^"]*"[^>]*>(.*?)</div>\s*</div>\s*</div>', re.S)
IMG_RE = re.compile(r'data-src="([^"]+)"|<img[^>]+src=[\'"](https?://[^\'"]+)[\'"]', re.S)
TITLE_RE = re.compile(r'<h3 class="em-item-title"><a href="([^"]+)">(.*?)</a></h3>', re.S)
DATE_RE = re.compile(r'em-event-date[^>]*>.*?</span>\s*(.*?)\s*</div>', re.S)
TIME_RE = re.compile(r'em-event-time[^>]*>.*?</span>\s*(.*?)\s*</div>', re.S)
DESC_RE = re.compile(r'<div class="em-item-desc">(.*?)</div>', re.S)
CLOCK_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m", re.I)


def parse_start_time(text):
    """'7:30 pm - 11:45 pm' -> '7:30pm'; '7:00 pm' -> '7pm'. None if nothing sensible."""
    m = CLOCK_RE.search(text or "")
    if not m:
        return None
    h, mins, ap = m.group(1), m.group(2), m.group(3).lower()
    return f"{h}{'' if not mins or mins == '00' else ':' + mins}{ap}m"


def parse_calendar(page_html):
    """Pure: website HTML -> list of {title, url, start, end, img}. Returns (events, problems)."""
    events, problems = [], []
    for block in ITEM_RE.findall(page_html):
        t = TITLE_RE.search(block)
        if not t:
            continue
        url, title = t.group(1), html.unescape(re.sub(r"<[^>]+>", "", t.group(2))).strip()
        d = DATE_RE.search(block)
        date_text = html.unescape(re.sub(r"<[^>]+>", "", d.group(1))).replace("\xa0", " ") if d else ""
        parts = [p.strip() for p in date_text.split(" - ")]
        start = parse_uk_date(parts[0]) if parts else None
        end = parse_uk_date(parts[-1]) if len(parts) > 1 else start
        tm = TIME_RE.search(block)
        time_text = html.unescape(re.sub(r"<[^>]+>", "", tm.group(1))) if tm else ""
        start_time = parse_start_time(time_text)
        ds = DESC_RE.search(block)
        desc = html.unescape(re.sub(r"<[^>]+>", " ", ds.group(1))) if ds else ""
        img = None
        for a, b in IMG_RE.findall(block):
            cand = a or b
            if cand and not cand.startswith("data:"):
                img = html.unescape(cand)
                break
        if not start:
            problems.append((title, "Couldn't read the date on the website listing."))
            continue
        if not img:
            problems.append((title, "No poster on the website. Add a featured image to the event."))
            continue
        events.append({"title": title, "url": url, "start": start, "end": end or start, "img": img, "time": start_time, "desc": desc})
    return events, problems


def read_skip_list(site):
    """site/skip.txt: one line per event to keep off the screens (any part of the title, case-insensitive)."""
    p = os.path.join(site, "skip.txt")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [ln.strip().lower() for ln in f if ln.strip() and not ln.startswith("#")]


def read_next_only(site):
    """site/nextonly.txt: recurring events where only the next date goes on the screens
    (any part of the title, case-insensitive). AJ, 7 Dec 2026: Spearhead Night has 11 dates
    on the website, show just the closest one so it doesn't fill the loop."""
    p = os.path.join(site, "nextonly.txt")
    if not os.path.exists(p):
        return []
    with open(p, encoding="utf-8") as f:
        return [ln.strip().lower() for ln in f if ln.strip() and not ln.startswith("#")]


def read_floor_rules(site):
    """site/floors.txt: 'words in the title = Floor name', one per line, first match wins.
    A line starting with '* =' is the fallback for anything that doesn't match."""
    p = os.path.join(site, "floors.txt")
    rules, default = [], None
    if not os.path.exists(p):
        return rules, default
    with open(p, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            key, _, floor = ln.partition("=")
            key, floor = key.strip().lower(), floor.strip()
            if not floor:
                continue
            if key == "*":
                default = floor
            else:
                rules.append((key, floor))
    return rules, default


def floor_for(title, rules, default):
    t = (title or "").lower()
    for key, floor in rules:
        if key in t:
            return floor
    return default


# ---------------------------------------------------------------- sell-out promos (Square till)
SQUARE_API = "https://connect.squareup.com/v2/orders/search"
SQUARE_VERSION = "2025-10-16"


def read_sellout_rules(site):
    """site/sellout.txt: take a promo off the screens once the till has sold enough of it.
    One line per promo:  words in the promo title = how many | Square item variation id | count from YYYY-MM-DD
    e.g.  Sliders Special = 13 | DQEGOORIJOPWXMUYHC4WWUZ4 | 2026-11-06"""
    p = os.path.join(site, "sellout.txt")
    rules, problems = [], []
    if not os.path.exists(p):
        return rules, problems
    with open(p, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            key, _, rest = ln.partition("=")
            parts = [x.strip() for x in rest.split("|")]
            try:
                target, var_id, since = int(parts[0]), parts[1], dt.date.fromisoformat(parts[2])
            except Exception:
                problems.append(("sellout.txt", f"Couldn't read the line '{ln}'. Use: Title words = 13 | VARIATION_ID | 2026-11-06"))
                continue
            rules.append({"key": key.strip().lower(), "target": target, "var": var_id, "since": since})
    return rules, problems


def square_sold(token, location, var_id, since):
    """Units of one item variation sold at one location since 00:00 UK on `since` (open tabs count, returns taken off)."""
    start = dt.datetime.combine(since, dt.time(0, 0), UK).isoformat()
    body = {"location_ids": [location], "limit": 500, "return_entries": False,
            "query": {"filter": {"date_time_filter": {"created_at": {"start_at": start}},
                                 "state_filter": {"states": ["OPEN", "COMPLETED"]}}}}
    sold = 0.0
    for _ in range(60):   # 60 pages x 500 orders is plenty for a weekend
        req = urllib.request.Request(SQUARE_API, data=json.dumps(body).encode(), method="POST", headers={
            "Authorization": "Bearer " + token, "Square-Version": SQUARE_VERSION,
            "Content-Type": "application/json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = json.load(r)
        for o in resp.get("orders", []):
            for li in o.get("line_items", []):
                if li.get("catalog_object_id") == var_id:
                    sold += float(li.get("quantity", 0) or 0)
            for ret in o.get("returns", []):
                for li in ret.get("return_line_items", []):
                    if li.get("catalog_object_id") == var_id:
                        sold -= float(li.get("quantity", 0) or 0)
        if not resp.get("cursor"):
            break
        body["cursor"] = resp["cursor"]
    return int(sold)


def apply_sellouts(items, site):
    """Drop in-house promos that have hit their sell-out number on the till. Returns (items, notes)."""
    rules, notes = read_sellout_rules(site)
    if not rules:
        return items, notes
    token = os.environ.get("SQUARE_TOKEN", "").strip()
    location = os.environ.get("SQUARE_LOCATION_ID", "").strip()
    if not token or not location:
        notes.append(("Sell-out promos", "SQUARE_TOKEN secret or SQUARE_LOCATION_ID not set, so sell-out promos stay on."))
        return items, notes
    gone = set()
    for r in rules:
        try:
            n = square_sold(token, location, r["var"], r["since"])
        except Exception as ex:   # till unreachable: leave the promo up rather than guess
            notes.append((r["key"], f"Couldn't check the till ({ex}), so it stays on."))
            continue
        if n >= r["target"]:
            gone.add(r["key"])
            notes.append((r["key"], f"Sold {n} of {r['target']} since {r['since']:%a %d %b}. Off the screens."))
        else:
            notes.append((r["key"], f"Sold {n} of {r['target']} since {r['since']:%a %d %b}. Still on."))
    keep = [i for i in items if not (i["source"] in ("extras", "drive")
                                     and any(k in i["title"].lower() for k in gone))]
    return keep, notes


def is_photo_listing(img_url):
    return bool(PHOTO_NAME_RE.match(img_url.rsplit("/", 1)[-1].split("?")[0]))


def choose_events(events, now, skip=(), next_only=()):
    """Current, soonest first, within the look-ahead window, de-duplicated by poster, capped."""
    today = now.date()
    horizon = (today + dt.timedelta(days=LOOKAHEAD_DAYS)).isoformat()
    seen, out, shown_series = set(), [], set()
    for e in sorted(events, key=lambda e: (e["start"], e["title"].lower())):
        if not still_current(e["end"], now) or e["start"] > horizon:
            continue
        if any(s in e["title"].lower() for s in skip):
            continue                # listed in site/skip.txt
        series = next((n for n in next_only if n in e["title"].lower()), None)
        if series:
            if series in shown_series:
                continue            # site/nextonly.txt: a later date of a series already showing
            shown_series.add(series)
        if SKIP_PHOTO_POSTERS and is_photo_listing(e["img"]):
            continue                # photo upload, not a designed graphic
        if e["img"] in seen:        # same poster used for a run of dates: show once, keep latest date
            for o in out:
                if o["img"] == e["img"]:
                    o["end"] = max(o["end"], e["end"])
            continue
        seen.add(e["img"])
        out.append(e)
        if len(out) >= MAX_EVENTS:
            break
    return out


# ---------------------------------------------------------------- extras (repo folder + optional Drive)
def plan_extras_folder(site, now):
    """In-house promos committed to site/extras/. Served straight from there, no copying."""
    folder = os.path.join(site, "extras")
    if not os.path.isdir(folder):
        return [], []
    files = [{"id": n, "name": n, "size": os.path.getsize(os.path.join(folder, n)), "modifiedTime": str(os.path.getmtime(os.path.join(folder, n)))}
             for n in sorted(os.listdir(folder)) if os.path.isfile(os.path.join(folder, n))]
    items, problems = plan_drive(files, now, allow_html=True)
    for i in items:
        i["source"] = "extras"
        i["local"] = "../extras/" + i["name"]   # relative to site/media/
    return items, problems


def plan_topfloor_folder(site, now):
    """Adverts for the Top Floor TV only, committed to site/topfloor/ (AJ, 15 Nov 2026).
    The Top Floor TV (address ending ?screen=topfloor) plays Top Floor gigs plus these, nothing else."""
    folder = os.path.join(site, "topfloor")
    if not os.path.isdir(folder):
        return [], []
    files = [{"id": n, "name": n, "size": os.path.getsize(os.path.join(folder, n)), "modifiedTime": str(os.path.getmtime(os.path.join(folder, n)))}
             for n in sorted(os.listdir(folder)) if os.path.isfile(os.path.join(folder, n))]
    items, problems = plan_drive(files, now, allow_html=True)
    for i in items:
        i["source"] = "topfloor"
        i["local"] = "../topfloor/" + i["name"]
    return items, problems


def interleave(posters, adverts):
    """Spread the adverts evenly through the posters, so they're not bunched together."""
    if not posters:
        return list(adverts)
    out, step = list(posters), (len(posters) + 1) / (len(adverts) + 1)
    for k in range(len(adverts) - 1, -1, -1):
        out.insert(round(step * (k + 1)), adverts[k])
    return out


def parse_name(filename):
    stem, ext = os.path.splitext(filename)
    ext = ext.lower()
    until = None
    m = NAME_RE.match(stem)
    if m:
        y, mo, d, rest = m.groups()
        until = dt.date(int(y), int(mo), int(d)).isoformat()
        stem = rest or stem
    seconds = None
    s = SECS_RE.search(stem)
    if s:
        seconds = max(3, min(int(s.group(1)), 300))
        stem = SECS_RE.sub("", stem)
    noqr = bool(re.search(r"@noqr\b", stem, re.I))      # slide has its own QR, so no "what's on" tile
    stem = re.sub(r"@noqr\b", "", stem, flags=re.I)
    title = re.sub(r"\s{2,}", " ", re.sub(r"[_]+", " ", stem)).strip() or filename
    return {"until": until, "seconds": seconds, "title": title, "ext": ext, "noqr": noqr}


def plan_drive(files, now, allow_html=False):
    items, problems = [], []
    for f in files:
        name = f["name"]
        if name.startswith(("_", ".")):
            continue
        try:
            info = parse_name(name)
        except ValueError:
            problems.append((name, "Date at the start isn't a real date. Use YYYY-MM-DD."))
            continue
        if info["ext"] in VIDEO_EXT:
            kind = "video"
        elif info["ext"] in IMAGE_EXT:
            kind = "image"
        elif info["ext"] in HTML_EXT and allow_html:
            kind = "html"           # only from the repo folder; a Drive .html can't be served from media/
        else:
            problems.append((name, "Not supported. Use MP4 for video, JPG/PNG for graphics."))
            continue
        size_mb = int(f.get("size", 0)) / 1_000_000
        if size_mb > MAX_MB:
            problems.append((name, f"Too big ({size_mb:.0f}MB). Re-export under {WARN_MB}MB."))
            continue
        if not still_current(info["until"], now):
            continue
        if size_mb > WARN_MB:
            problems.append((name, f"Playing, but large ({size_mb:.0f}MB)."))
        md5 = f.get("md5Checksum") or f.get("modifiedTime", "x")
        items.append({
            "source": "drive", "id": f["id"], "name": name, "title": info["title"], "type": kind,
            "until": info["until"], "seconds": info["seconds"], "noqr": info["noqr"],
            "local": f"drive-{f['id']}-{re.sub(r'[^0-9a-zA-Z]', '', md5)[:10]}{info['ext']}",
        })
    return items, problems


# Public ("anyone with the link") Drive folder: no credentials, read via the embedded folder view.
PUBLIC_LIST_URL = "https://drive.google.com/embeddedfolderview?id={id}#list"
PUBLIC_DL_URL = "https://drive.google.com/uc?export=download&confirm=t&id={id}"
ENTRY_RE = re.compile(r'id="entry-([A-Za-z0-9_-]+)"(.*?)<div class="flip-entry-title">(.*?)</div>', re.S)


def parse_public_listing(page_html):
    """Pure: embedded folder view HTML -> [{id, name}]. Folders inside are skipped."""
    out = []
    for fid, mid, name in ENTRY_RE.findall(page_html):
        name = html.unescape(re.sub(r"<[^>]+>", "", name)).strip()
        if name:
            out.append({"id": fid, "name": name})
    return out


def plan_public_drive(folder_id, now):
    page = fetch(PUBLIC_LIST_URL.format(id=folder_id))
    listing = parse_public_listing(page)
    files = [{"id": f["id"], "name": f["name"], "size": 0, "modifiedTime": "pub"} for f in listing]
    items, problems = plan_drive(files, now)
    for i in items:
        i["source"] = "drive"
        i["url"] = PUBLIC_DL_URL.format(id=i["id"])
        i["local"] = f"pub-{i['id']}" + (".jpg" if i["type"] == "image" else os.path.splitext(i["name"])[1].lower())
    return items, problems, len(listing)


def fetch_drive(folder, sa_json):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(
        json.loads(sa_json), scopes=["https://www.googleapis.com/auth/drive.readonly"])
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    files, token = [], None
    while True:
        resp = drive.files().list(
            q=f"'{folder}' in parents and trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            fields="nextPageToken, files(id,name,size,md5Checksum,modifiedTime)",
            pageSize=200, pageToken=token, supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        files += resp.get("files", [])
        token = resp.get("nextPageToken")
        if not token:
            return drive, files


# ---------------------------------------------------------------- output
def make_entry(i):
    if i["source"] in ("extras", "topfloor"):
        src = i["source"] + "/" + urllib.parse.quote(i["name"])
    else:
        src = "media/" + i["local"]
    entry = {"src": src, "name": i["title"], "type": i["type"]}
    for k in ("date", "until", "seconds", "time", "floor"):
        if i.get(k):
            entry[k] = i[k]
    if i.get("noqr"):
        entry["qr"] = False
    return entry


def write_outputs(site, items, problems, now, source_ok, topfloor=()):
    playlist = {"generated": now.isoformat(timespec="seconds"), "items": []}
    # Top Floor TV (?screen=topfloor): website events except Restaurant Floor ones (site/floors.txt) + site/topfloor/ adverts only.
    # Kept under "screens" so the other TVs (and old players) never see the adverts.
    tf_posters = [make_entry(i) for i in items if i["source"].startswith("website") and i.get("floor") in (None, "", "Top Floor")]   # untagged events are gigs too; Restaurant Floor stays off
    tf_ads = [make_entry(i) for i in topfloor]
    if tf_ads or tf_posters:
        playlist["screens"] = {"topfloor": interleave(tf_posters, tf_ads)}
    for i in items:
        src = ("extras/" + urllib.parse.quote(i["name"])) if i["source"] == "extras" else ("media/" + i["local"])
        entry = {"src": src, "name": i["title"], "type": i["type"]}
        if i.get("date"):
            entry["date"] = i["date"]       # event start; shown next to the poster
        if i.get("until"):
            entry["until"] = i["until"]
        if i.get("seconds"):
            entry["seconds"] = i["seconds"]
        if i.get("time"):
            entry["time"] = i["time"]        # start time from the website listing, e.g. 7:30pm
        if i.get("floor"):
            entry["floor"] = i["floor"]      # from site/floors.txt
        playlist["items"].append(entry)
    with open(os.path.join(site, "playlist.json"), "w") as fh:
        json.dump(playlist, fh, indent=1)

    rows = "".join(
        f"<tr><td>{html.escape(i['title'])}</td><td>{i['source']}</td><td>{i['type']}</td><td>{i.get('until') or 'Always'}</td></tr>"
        for i in items) or "<tr><td colspan=4>Nothing playing</td></tr>"
    probs = "".join(f"<li><b>{html.escape(n)}</b>: {html.escape(m)}</li>" for n, m in problems) or "<li>None</li>"
    warn = "" if source_ok else "<p style='color:#b00'><b>Couldn't reach the website calendar on this run. Showing the last good list.</b></p>"
    page = f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TWM Screens status</title>
<style>body{{font:16px system-ui,sans-serif;max-width:760px;margin:24px auto;padding:0 16px;color:#111;background:#fff}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #ddd;padding:6px;text-align:left;vertical-align:top}}
h2{{margin-top:28px}}</style></head><body>
<h1>TWM Screens</h1><p>Last synced {now.strftime('%d %b %Y, %H:%M')} (UK). Updates every hour from the website calendar.</p>{warn}
<h2>Playing now ({len(items)})</h2><table><tr><th>Item</th><th>From</th><th>Type</th><th>Until</th></tr>{rows}</table>
<h2>Top Floor TV only ({len(playlist.get("screens", {}).get("topfloor", []))})</h2><p>Address ending <code>?screen=topfloor</code>. Top Floor gigs plus the site/topfloor/ adverts.</p><ul>{"".join(f"<li>{html.escape(e['name'])}</li>" for e in playlist.get("screens", {}).get("topfloor", [])) or "<li>Nothing</li>"}</ul>
<h2>Problems to fix</h2><ul>{probs}</ul>
<p>Events come from the <a href="{SITE_URL}">website calendar</a>. Fix a poster or date there and it updates here within the hour.</p>
</body></html>"""
    with open(os.path.join(site, "status.html"), "w") as fh:
        fh.write(page)


MAX_SIDE = 1920   # posters are shrunk to this on the long side; 2560px 7MB PNGs choke a TV browser on Wi-Fi


def download(url, path, binary_fetch):
    tmp = path + ".part"
    with open(tmp, "wb") as fh:
        fh.write(binary_fetch(url))
    os.replace(tmp, path)


def shrink_poster(raw_bytes, path_jpg):
    """Resize + recompress a poster to JPEG. Falls back to the original bytes if Pillow is missing."""
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw_bytes))
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", im.size, (0, 0, 0))
            bg.paste(im.convert("RGBA"), mask=im.convert("RGBA").split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        im.save(path_jpg + ".part", "JPEG", quality=85, optimize=True, progressive=True)
    except Exception as ex:
        print(f"  (no resize: {ex})")
        with open(path_jpg + ".part", "wb") as fh:
            fh.write(raw_bytes)
    os.replace(path_jpg + ".part", path_jpg)


# ---------------------------------------------------------------- main
def main():
    now = dt.datetime.now(UK)
    site = os.environ.get("SITE_DIR", "site")
    media = os.path.join(site, "media")
    os.makedirs(media, exist_ok=True)
    items, problems = [], []

    # 1. Website
    source_ok = True
    try:
        # Cache-buster: the website's page cache served a stale calendar without new events (7 Dec 2026)
        page = fetch(SITE_URL + ("&" if "?" in SITE_URL else "?") + "screens=" + now.strftime("%Y%m%d%H%M"))
        events, probs = parse_calendar(page)
        problems += probs
        skip = read_skip_list(site)
        next_only = read_next_only(site)
        floor_rules, floor_default = read_floor_rules(site)
        for e in choose_events(events, now, skip, next_only):
            ext = os.path.splitext(e["img"].split("?")[0])[1].lower() or ".jpg"
            if ext not in IMAGE_EXT:
                problems.append((e["title"], f"Poster is {ext}, not an image we can show."))
                continue
            h = hashlib.sha1(e["img"].encode()).hexdigest()[:12]
            items.append({"source": "website", "title": e["title"], "type": "image", "date": e["start"],
                          "until": e["end"], "seconds": None, "local": f"web-{h}.jpg", "url": e["img"],
                          "time": e.get("time"), "floor": floor_for(e["title"] + " " + e.get("desc", ""), floor_rules, floor_default)})
        print(f"website: {len(events)} events listed, {len(items)} selected")
    except Exception as ex:  # keep last good list rather than blank the screens
        source_ok = False
        print(f"website fetch failed: {ex}", file=sys.stderr)
        try:
            # playlist.json isn't in the repo, so the last good copy lives in the cached media folder
            # (site/media/_last_playlist.json). Fall back to the live page if the cache was lost too.
            last = os.path.join(media, "_last_playlist.json")
            if os.path.exists(last):
                old = json.load(open(last))
            else:
                old = json.load(urllib.request.urlopen(urllib.request.Request(
                    os.environ.get("LIVE_PLAYLIST_URL", "https://twmlive-art.github.io/twm-screens/playlist.json"),
                    headers={"User-Agent": UA}), timeout=30))
            print(f"using last good website list ({sum(1 for o in old['items'] if o['src'].startswith('media/web-'))} posters)")
            for o in old["items"]:
                if o["src"].startswith("media/web-"):
                    items.append({"source": "website (cached)", "title": o["name"], "type": o["type"],
                                  "date": o.get("date"), "until": o.get("until"), "seconds": o.get("seconds"),
                                  "time": o.get("time"), "floor": o.get("floor"),
                                  "local": o["src"].split("/", 1)[1], "url": None})
        except Exception:
            pass

    # 2. In-house promos from site/extras/
    x_items, x_probs = plan_extras_folder(site, now)
    items += x_items
    problems += x_probs
    print(f"extras: {len(x_items)} selected")
    tf_items, tf_probs = plan_topfloor_folder(site, now)
    problems += tf_probs
    print(f"topfloor adverts: {len(tf_items)} selected")

    # 3. Public Drive folder (drag and drop, no keys)
    if os.environ.get("DRIVE_PUBLIC_FOLDER_ID"):
        try:
            p_items, p_probs, n = plan_public_drive(os.environ["DRIVE_PUBLIC_FOLDER_ID"].strip(), now)
            items += p_items
            problems += p_probs
            print(f"public drive: {n} files listed, {len(p_items)} selected")
            if n == 0:
                problems.append(("Google Drive folder", "Listed 0 files. If there are files in it, check the folder is shared as 'Anyone with the link'."))
        except Exception as ex:
            problems.append(("Google Drive folder", f"Couldn't read it: {ex}"))

    # 4. Private Drive via service account (optional)
    drive = None
    if os.environ.get("GDRIVE_FOLDER_ID") and os.environ.get("GDRIVE_SA_JSON"):
        try:
            drive, files = fetch_drive(os.environ["GDRIVE_FOLDER_ID"].strip(), os.environ["GDRIVE_SA_JSON"])
            d_items, d_probs = plan_drive(files, now)
            items += d_items
            problems += d_probs
            print(f"drive: {len(files)} files, {len(d_items)} selected")
        except Exception as ex:
            problems.append(("Google Drive", f"Couldn't read the extras folder: {ex}"))

    # 5. Sell-out promos: off the screens once the till has sold enough (site/sellout.txt)
    items, s_notes = apply_sellouts(items, site)
    problems += s_notes
    for n, m in s_notes:
        print(f"sellout: {n}: {m}")

    # 4. Downloads (website + Drive only; repo extras are already on disk)
    wanted = set()
    for i in items:
        if i["source"] == "extras":
            continue
        path = os.path.join(media, i["local"])
        wanted.add(i["local"])
        if os.path.exists(path):
            continue
        try:
            if i["source"] == "website":
                print("download", i["title"])
                shrink_poster(fetch(i["url"], binary=True), path)
            elif i["source"] == "drive" and i.get("url"):
                print("download", i["name"])
                data = fetch(i["url"], binary=True)
                if data[:200].lstrip().lower().startswith(b"<!doctype html") or b"<html" in data[:300].lower():
                    raise RuntimeError("Drive returned a web page instead of the file (too big, or not shared with the link)")
                if len(data) > MAX_MB * 1_000_000:
                    raise RuntimeError(f"{len(data)/1e6:.0f}MB is too big, re-export under {WARN_MB}MB")
                if i["type"] == "image":
                    shrink_poster(data, path)
                else:
                    with open(path + ".part", "wb") as fh:
                        fh.write(data)
                    os.replace(path + ".part", path)
            elif i["source"] == "drive" and drive:
                from googleapiclient.http import MediaIoBaseDownload
                print("download", i["name"])
                req = drive.files().get_media(fileId=i["id"], supportsAllDrives=True)
                with io.FileIO(path + ".part", "wb") as fh:
                    dl = MediaIoBaseDownload(fh, req, chunksize=8 * 1024 * 1024)
                    done = False
                    while not done:
                        _, done = dl.next_chunk()
                os.replace(path + ".part", path)
        except Exception as ex:
            problems.append((i["title"], f"Download failed: {ex}"))
            wanted.discard(i["local"])
    items = [i for i in items if i["source"] == "extras" or i["local"] in wanted]
    # In-house promos (repo folder + Drive) play first, then the event posters
    items.sort(key=lambda i: 0 if i["source"] in ("extras", "drive") else 1)

    for old in os.listdir(media):
        if old not in wanted and not old.startswith("_"):
            os.remove(os.path.join(media, old))

    write_outputs(site, items, problems, now, source_ok, tf_items)
    if source_ok:
        # Keep a copy of this good list in the cached media folder for next time the website is down
        import shutil
        shutil.copy(os.path.join(site, "playlist.json"), os.path.join(media, "_last_playlist.json"))
    print(f"{len(items)} items playing, {len(problems)} problems")
    for n, m in problems:
        print(f"  ! {n}: {m}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
