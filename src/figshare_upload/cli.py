"""Create a new DRAFT figshare item and upload a file to it.

Usage:
    FIGSHARE_JWT=<token> figshare-upload FILE [--write] [--api-version v2|v3]
                                              [--input PRESET.json]

Without --write this is a dry run: it prompts, shows the request bodies and
writes the debug file, but creates nothing on figshare. Add --write to create
the draft and upload the file.

--api-version defaults to v2. The v3 payload (item_type_id plus a "fields"
object, /account/items paths) is a best guess from figshare's v3 documentation,
which does not spell out every field name; check it with a dry run first.

The token is read from the FIGSHARE_JWT environment variable. Title,
description and other metadata are prompted for. The item is left as a draft;
this script never publishes.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
from operator import attrgetter
from urllib.parse import urlparse

import inquirer
import requests

HOST = "https://api.figshare.com"
BASE = f"{HOST}/v2"  # public lookups (categories, licenses) always use v2
DEFAULT_LICENSE = "CC BY 4.0"
# Janelia's figshare DOIs; their DataCite subjects are the figshare keywords.
FIGSHARE_DOI_REGEX = r"^10\.25378/janelia\."
KEYWORD_CHOICES = 40
INSTITUTION_ID = 295  # Janelia on figshare; name matches are limited to it
CATEGORY_TITLES = {}  # id -> label, for the pre-submit summary
REJECTED = []  # authors the user typed but we did not add, for the debug file
UPLOAD_HOST_SUFFIX = ".figshare.com"  # the token is only sent to figshare hosts
TYPES = ["dataset", "figure", "media", "poster", "presentation", "software",
         "paper", "thesis", "code", "preprint", "online resource", "other"]


def ask(prompt, default=None, required=False):
    """Prompt for a value, re-asking if required and blank."""
    shown = (default[:57] + "...") if default and len(default) > 60 else default
    suffix = f" [{shown}]" if default else ""
    while True:
        val = input(f"{prompt}{suffix}: ").strip() or (default or "")
        if val or not required:
            return val
        print("  A value is required.")


def ask_list(prompt, required=False, default=None):
    """Prompt for a comma-separated list; default is a list pre-filled from input."""
    val = ask(prompt + " (comma-separated)", ", ".join(default or []) or None,
              required=required)
    return [v.strip() for v in val.split(",") if v.strip()]


def connect_dis(manifold):
    """Connect read-only to the DIS database and return the database."""
    import jrc_common.jrc_common as JRC  # pylint: disable=import-outside-toplevel
    dbo = attrgetter(f"dis.{manifold}.read")(JRC.get_config("databases"))
    return JRC.connect_database(dbo)


def find_people(coll, text):
    """Find orcid-collection records matching an ORCID or a name."""
    text = re.sub(r"^https?://orcid\.org/", "", text.strip(), flags=re.I)
    if re.fullmatch(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", text):
        return list(coll.find({"orcid": text}))
    if "," in text:
        family, given = [x.strip() for x in text.split(",", 1)]
    else:
        parts = text.split()
        if len(parts) < 2:
            return []
        given, family = " ".join(parts[:-1]), parts[-1]

    def rx(value):
        return {"$regex": f"^{re.escape(value)}$", "$options": "i"}

    return list(coll.find({"given": rx(given), "family": rx(family)}))


def person_name(person):
    """Return 'Given Family' for an orcid-collection record."""
    return f"{(person.get('given') or [''])[0]} {(person.get('family') or [''])[0]}".strip()


def select(message, choices, default=None):
    """Single-choice list; choices are (label, value) pairs or plain strings."""
    answer = inquirer.prompt([inquirer.List("v", message=message,
                                            choices=choices, default=default,
                                            carousel=True)])
    if answer is None:
        sys.exit("Cancelled.")
    return answer["v"]


def multiselect(message, choices, default=None):
    """Multiple-choice checkbox list (space toggles, enter accepts)."""
    answer = inquirer.prompt([inquirer.Checkbox("v", message=message,
                                                choices=choices,
                                                default=default or [])])
    if answer is None:
        sys.exit("Cancelled.")
    return answer["v"]


def confirm(message):
    """Yes/no question, default no."""
    answer = inquirer.prompt([inquirer.Confirm("v", message=message, default=False)])
    return bool(answer and answer["v"])


def fetch_options(path, base=BASE, headers=None):
    """Return a figshare listing, or [] (with a warning) on failure."""
    try:
        resp = requests.get(f"{base}/{path}", params={"page_size": 1000},
                            headers=headers, timeout=60)
        resp.raise_for_status()
        return resp.json()
    except (requests.RequestException, ValueError) as err:
        print(f"Could not fetch {path} from figshare ({err}); skipping that choice.")
        return []


def fetch_allowed(name, headers):
    """List categories/licenses this account may set, else the public list.

    The public lists include entries an institution does not permit, which
    figshare rejects at creation time ("Not allowed to set category ...").
    """
    if headers:
        try:
            resp = requests.get(f"{BASE}/account/{name}", params={"page_size": 1000},
                                headers=headers, timeout=60)
            resp.raise_for_status()
            items = resp.json()
            if items:
                return items
        except (requests.RequestException, ValueError) as err:
            print(f"Could not fetch account {name} ({err}); using the public list.")
    return fetch_options(name)


def figshare_author_id(orcid, headers):
    """Return the figshare author id already holding this ORCID, else None.

    Authors are only ever referenced by id; this script never creates figshare
    users, so a person with no existing figshare author cannot be added.
    """
    try:
        resp = requests.post(f"{BASE}/account/authors/search", json={"orcid": orcid},
                             headers=headers, timeout=60)
        resp.raise_for_status()
        for auth in resp.json():
            if auth.get("orcid_id") == orcid:
                return auth["id"]
    except (requests.RequestException, ValueError) as err:
        print(f"  Could not search figshare authors ({err}).")
    return None


def figshare_authors_by_name(person, headers):
    """Return figshare authors at our institution whose name matches the person.

    Many figshare author records carry no ORCID, so the ORCID search misses
    them. Only exact (case-insensitive) full-name matches at INSTITUTION_ID
    count, because same-named authors elsewhere are different people.
    """
    name = person_name(person).lower()
    try:
        resp = requests.post(f"{BASE}/account/authors/search",
                             json={"search_for": person_name(person), "page_size": 1000},
                             headers=headers, timeout=60)
        resp.raise_for_status()
        return [a for a in resp.json()
                if (a.get("full_name") or "").strip().lower() == name
                and a.get("institution_id") == INSTITUTION_ID]
    except (requests.RequestException, ValueError) as err:
        print(f"  Could not search figshare authors by name ({err}).")
        return []


def resolve_figshare_author(person, headers):
    """Return a figshare author id for a DIS person, or None (never creates one)."""
    fig_id = figshare_author_id(person["orcid"], headers)
    if fig_id:
        return fig_id, "orcid"
    found = figshare_authors_by_name(person, headers)
    if not found:
        return None, None
    choices = [(f"{a['full_name']}  (figshare {a['id']}, no ORCID match; matched by "
                f"name at institution {INSTITUTION_ID})", a["id"]) for a in found]
    pick = select(f"Use this figshare author for {person_name(person)}?",
                  choices + [("None of these - skip this author", None)])
    return (pick, "name") if pick else (None, None)


def add_author(coll, headers, text, authors, seen):
    """Validate one author entry (ORCID or name) and append it; True if added."""
    found = find_people(coll, text)
    if not found:
        print(f"  {text}: not found in the DIS orcid collection.")
        REJECTED.append({"entered": text, "reason": "not in DIS orcid collection"})
        return False
    if len(found) > 1:
        found = [select(f"Which person is '{text}'?", [
            (f"{person_name(per)}  {per.get('orcid')}  "
             f"{', '.join(per.get('affiliations') or [])}", per)
            for per in found])]
    person = found[0]
    if not person.get("orcid"):
        print(f"  {text}: that DIS record has no ORCID; not added.")
        REJECTED.append({"entered": text, "reason": "DIS record has no ORCID"})
        return False
    if person["orcid"] in seen:
        print("  Already added.")
        return False
    fig_id, how = resolve_figshare_author(person, headers)
    if not fig_id:
        print(f"  {person_name(person)} ({person['orcid']}) has no figshare "
              "account; new users are not created. Not added.")
        REJECTED.append({"entered": text, "name": person_name(person),
                         "orcid": person["orcid"],
                         "reason": "no existing figshare author"})
        return False
    if any(a["id"] == fig_id for a in authors):
        print(f"  Figshare author {fig_id} is already on the list.")
        return False
    seen.add(person["orcid"])
    authors.append({"id": fig_id})
    print(f"  Added {person_name(person)} ({person['orcid']}): "
          f"figshare author {fig_id} (matched by {how}).")
    return True


def prompt_authors(coll, headers=None, preset=None):
    """Validate any preset authors, then prompt for more until a blank line.

    Preset entries are ORCIDs or names (validated like typed ones) or
    {"id": N} figshare authors, which are kept as given.
    """
    authors, seen = [], set()
    for entry in preset or []:
        if isinstance(entry, dict) and "id" in entry:
            if not any(a["id"] == entry["id"] for a in authors):
                authors.append({"id": entry["id"]})
                print(f"  Preset figshare author {entry['id']}")
        elif isinstance(entry, str):
            add_author(coll, headers, entry, authors, seen)
        else:
            print(f"  Ignoring unusable preset author: {entry!r}")
    print("Authors: enter an ORCID, 'Given Family' or 'Family, Given'. "
          "Blank line to finish.")
    while True:
        text = ask("  Add author")
        if not text:
            break
        add_author(coll, headers, text, authors, seen)
    return authors


def prompt_categories(headers=None, preset=None):
    """Search figshare categories by text and tick the ones to keep."""
    allowed = fetch_allowed("categories", headers)
    titles = {c["id"]: c["title"] for c in allowed}
    # Figshare rejects parent categories ("Not allowed to set category ..."):
    # only entries flagged is_selectable can be attached to an item.
    cats = {}
    for cat in allowed:
        if cat.get("is_selectable", True):
            parent = titles.get(cat.get("parent_id"))
            cats[cat["id"]] = f"{cat['title']} (in {parent})" if parent else cat["title"]
    CATEGORY_TITLES.update(cats)
    chosen = []
    by_title = {}  # label or bare title -> ids; ambiguous titles match nothing
    for cid, label in cats.items():
        for key in {label.lower(), titles[cid].lower()}:
            by_title.setdefault(key, set()).add(cid)
    for entry in preset or []:  # ids, or titles as shown (with or without parent)
        if isinstance(entry, int) and not isinstance(entry, bool):
            cid = entry if entry in cats else None
        elif isinstance(entry, str):
            ids = by_title.get(entry.strip().lower(), set())
            cid = next(iter(ids)) if len(ids) == 1 else None
            if len(ids) > 1:
                print(f"  Preset category {entry!r} is ambiguous; use its id or "
                      "the 'Title (in Parent)' form.")
                continue
        else:
            cid = None
        if cid is not None:
            if cid not in chosen:
                chosen.append(cid)
        else:
            print(f"  Ignoring preset category not selectable/known: {entry!r}")
    if chosen:
        print("  Preset categories: " + ", ".join(cats[c] for c in chosen))
    while cats:
        term = ask("Category search text (blank to finish)")
        if not term:
            break
        matches = [(f"{title} [{cid}]", cid) for cid, title in cats.items()
                   if term.lower() in title.lower()]
        if not matches:
            print("  No categories match.")
            continue
        # Keep earlier picks visible and ticked, and show newly found ones.
        known = {cid for _, cid in matches}
        matches += [(f"{cats[cid]} [{cid}]", cid) for cid in chosen if cid not in known]
        picked = multiselect("Tick categories with SPACE, then press ENTER", matches,
                             chosen)
        if not picked and not chosen:
            print("  Nothing was ticked (use SPACE to tick, ENTER only accepts).")
        chosen = [c for c in chosen if c in picked] + \
                 [c for c in picked if c not in chosen]
        print("  Selected: " + (", ".join(cats[c] for c in chosen) or "(none)"))
    return chosen


def prompt_item_type(version, headers, preset=None):
    """Return the item type: a name for v2, an integer item_type_id for v3."""
    if version == "v2":
        return select("Item type", TYPES, preset if preset in TYPES else "dataset")
    types = fetch_options("item_types", f"{HOST}/v3", headers)
    # Response shape is undocumented; accept a list of {id, name/title} dicts.
    choices = [(str(t.get("name") or t.get("title") or t.get("id")), t["id"])
               for t in types if isinstance(t, dict) and "id" in t]
    if choices:
        default = next((val for label, val in choices
                        if preset in (val, label)), None)
        return select("Item type", choices, default)
    while True:
        text = ask("Item type ID (integer; /v3/item_types unavailable)",
                   str(preset) if isinstance(preset, int) else None, required=True)
        if text.isdigit():
            return int(text)
        print("  Enter a number.")


def frequent_keywords(db, limit=KEYWORD_CHOICES):
    """Return [(keyword, count)] most used on the institution's figshare DOIs."""
    pipeline = [{"$match": {"doi": {"$regex": FIGSHARE_DOI_REGEX},
                            "subjects.subject": {"$exists": True}}},
                {"$unwind": "$subjects"},
                {"$group": {"_id": {"$toLower": {"$trim": {"input": "$subjects.subject"}}},
                            "count": {"$sum": 1}}},
                {"$match": {"_id": {"$nin": [None, ""]}}},
                {"$sort": {"count": -1, "_id": 1}},
                {"$limit": limit}]
    try:
        return [(row["_id"], row["count"]) for row in db.dois.aggregate(pipeline)]
    except Exception as err:  # pylint: disable=broad-except
        print(f"Could not get frequent keywords from DIS ({err}); type them instead.")
        return []


def prompt_keywords(db, preset=None):
    """Tick from frequent institution keywords, then add any others by typing.

    Preset keywords that are in the frequent list start ticked; the rest are
    offered as the default for the typed list.
    """
    preset = [k for k in preset or [] if isinstance(k, str)]
    chosen, extras = [], list(preset)
    freq = frequent_keywords(db)
    if freq:
        known = {kw: kw for kw, _ in freq}
        ticked = [known[k.lower()] for k in preset if k.lower() in known]
        extras = [k for k in preset if k.lower() not in known]
        chosen = multiselect("Frequently used keywords (space to toggle)",
                             [(f"{kw} ({cnt})", kw) for kw, cnt in freq], ticked)
    while True:
        extra = ask_list("Additional keywords" if chosen else "Keywords",
                         required=not chosen, default=extras)
        chosen += [kw for kw in extra if kw.lower() not in {c.lower() for c in chosen}]
        if chosen:
            return chosen
        extras = []


def prompt_metadata(db, version="v2", headers=None, preset=None):
    """Collect the item metadata interactively (version-neutral keys)."""
    preset = preset or {}
    meta = {"title": ask("Title", preset.get("title"), required=True),
            "description": ask("Description", preset.get("description"), required=True),
            "type": prompt_item_type(version, headers, preset.get("type")),
            "keywords": prompt_keywords(db, preset.get("keywords"))}
    authors = prompt_authors(db.orcid, headers, preset.get("authors"))
    if authors:
        meta["authors"] = authors
    cats = prompt_categories(headers, preset.get("categories"))
    if cats:
        meta["categories"] = cats
    licenses = fetch_allowed("licenses", headers)
    if licenses:
        wanted = preset.get("license", DEFAULT_LICENSE)
        default = next((item["value"] for item in licenses
                        if wanted in (item["value"], item["name"])), None)
        lic = select("License", [("(none)", None)] +
                     [(item["name"], item["value"]) for item in licenses], default)
        if lic is not None:
            meta["license"] = lic
    return meta


def build_payload(meta, version):
    """Turn the version-neutral metadata into the request body for an API version."""
    if version == "v2":
        body = {"title": meta["title"], "description": meta["description"],
                "defined_type": meta["type"], "tags": meta["keywords"]}
        for key, out in (("authors", "authors"), ("categories", "categories"),
                         ("license", "license")):
            if key in meta:
                body[out] = meta[key]
        return body
    # v3 (best guess): structural keys at top level, all metadata under "fields".
    fields = {"title": meta["title"], "description": meta["description"],
              "keywords": meta["keywords"]}
    for key, out in (("authors", "authors"), ("categories", "categories"),
                     ("license", "licence")):
        if key in meta:
            fields[out] = meta[key]
    return {"item_type_id": meta["type"], "fields": fields}


def load_input(path):
    """Read the optional pre-population file (also accepts a debug file's "meta")."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as err:
        sys.exit(f"Cannot read input file {path}: {err}")
    if isinstance(data, dict) and isinstance(data.get("meta"), dict):
        data = data["meta"]
    if not isinstance(data, dict):
        sys.exit(f"Input file {path} must hold a JSON object")
    known = {"title", "description", "type", "keywords", "authors", "categories",
             "license"}
    for key in sorted(set(data) - known):
        print(f"Ignoring unknown input key: {key}")
    for key in ("keywords", "authors", "categories"):
        if key in data and not isinstance(data[key], list):
            sys.exit(f"Input key '{key}' must be a list")
    return data


def md5_of(path):
    """Return the file's MD5 hex digest (figshare requires it)."""
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def check(resp):
    """Raise a readable error for a failed response."""
    if not resp.ok:
        sys.exit(f"figshare error {resp.status_code} on {resp.request.method} "
                 f"{resp.url}: {resp.text[:500]}")
    return resp


def upload_file(path, file_info, call, headers, files_url):
    """Register the file, upload its parts to figshare's uploader, and complete it."""
    resp = call("register_file", "POST", files_url, json=file_info)
    file_url = resp.json()["location"]
    upload_url = call("file_info", "GET", file_url).json()["upload_url"]
    host = urlparse(upload_url).hostname or ""
    if urlparse(upload_url).scheme != "https" or not (
            host == UPLOAD_HOST_SUFFIX[1:] or host.endswith(UPLOAD_HOST_SUFFIX)):
        sys.exit(f"Refusing to send the token to unexpected upload host {host!r}")
    parts = check(requests.get(upload_url, headers=headers, timeout=60)).json()["parts"]
    with open(path, "rb") as fh:
        for part in parts:
            fh.seek(part["startOffset"])
            data = fh.read(part["endOffset"] - part["startOffset"] + 1)
            check(requests.put(f"{upload_url}/{part['partNo']}", data=data,
                               headers=headers, timeout=600))
            print(f"  uploaded part {part['partNo']}/{len(parts)}")
    call("complete_file", "POST", file_url)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("file", help="file to upload")
    parser.add_argument("--manifold", default="prod", choices=["dev", "prod"],
                        help="DIS database manifold for author validation")
    parser.add_argument("--api-version", default="v2", choices=["v2", "v3"],
                        help="figshare API version (default: v2)")
    parser.add_argument("--input", metavar="JSON",
                        help="JSON file used to pre-populate the prompts")
    parser.add_argument("--write", action="store_true",
                        help="create the draft and upload the file "
                             "(default: dry run, nothing is sent)")
    args = parser.parse_args()

    if not os.path.isfile(args.file):
        sys.exit(f"No such file: {args.file}")
    token = os.environ.get("FIGSHARE_JWT")
    if not token:
        sys.exit("FIGSHARE_JWT is not set (needed to look up figshare authors)")

    try:
        dis_db = connect_dis(args.manifold)
    except Exception as err:  # pylint: disable=broad-except
        sys.exit(f"Cannot connect to the DIS database to validate authors: {err}")
    headers = {"Authorization": f"token {token}"}
    preset = load_input(args.input) if args.input else None
    meta = prompt_metadata(dis_db, args.api_version, headers, preset)
    payload = build_payload(meta, args.api_version)
    api = f"{HOST}/{args.api_version}"
    noun = "articles" if args.api_version == "v2" else "items"
    name = os.path.basename(args.file)
    size = os.path.getsize(args.file)
    file_info = {"name": name, "size": size, "md5": md5_of(args.file)}

    debug = {"api_version": args.api_version, "dry_run": not args.write,
             "file": file_info, "meta": meta, "rejected_authors": REJECTED,
             "request": {"create": {"url": f"{api}/account/{noun}", "body": payload}}}
    debug_path = f"figshare_upload_{datetime.datetime.now():%Y%m%dT%H%M%S}.json"

    def save_debug():
        """Rewrite the debug file (called after every step, so a crash keeps it)."""
        with open(debug_path, "w", encoding="utf-8") as dfh:
            json.dump(debug, dfh, indent=2, default=str)

    save_debug()
    print(f"Debug JSON: {debug_path}")

    print("\nSummary")
    print(f"  Title:      {meta['title']}")
    print(f"  Type:       {meta['type']}")
    print(f"  Keywords:   {', '.join(meta['keywords'])}")
    print(f"  Authors:    {len(meta.get('authors', []))} "
          f"({', '.join(str(a['id']) for a in meta.get('authors', []))})")
    cat_names = [CATEGORY_TITLES.get(c, str(c)) for c in meta.get("categories", [])]
    print(f"  Categories: {'; '.join(cat_names) if cat_names else '(NONE selected)'}")
    print(f"  License:    {meta.get('license', '(none)')}")
    if not args.write:
        print(f"\nPOST {api}/account/{noun}\n" + json.dumps(payload, indent=2))
        print(f"\nPOST {api}/account/{noun}/<id>/files\n" + json.dumps(file_info, indent=2))
        print("\nDry run: nothing was sent to figshare. Add --write to create the draft.")
        return
    if not confirm("Create this draft and upload the file?"):
        sys.exit("Cancelled.")

    sess = requests.Session()
    sess.headers["Authorization"] = f"token {token}"
    responses = debug["responses"] = {}

    def call(step, method, url, **kwargs):
        """Make a request, record status and body in the debug file, then check it."""
        resp = sess.request(method, url, timeout=kwargs.pop("timeout", 60), **kwargs)
        try:
            body = resp.json()
        except ValueError:
            body = resp.text[:2000]
        responses[step] = {"method": method, "url": url, "status": resp.status_code,
                           "body": body}
        save_debug()
        return check(resp)

    # 1. Create the draft item.
    resp = call("create", "POST", f"{api}/account/{noun}", json=payload)
    article_url = resp.json()["location"]
    article_id = article_url.rstrip("/").split("/")[-1]
    debug["article_id"] = article_id
    print(f"Created draft {noun[:-1]} {article_id}")

    # 2. Figshare silently drops some create-time fields (categories, authors),
    #    so compare with what was stored and add anything missing explicitly.
    def stored():
        data = call("get_after", "GET", article_url).json()
        return data.get("fields", data) if args.api_version == "v3" else data

    have = stored()
    have_authors = {a.get("id") for a in have.get("authors") or []}
    want_authors = [a for a in meta.get("authors", []) if a["id"] not in have_authors]
    if want_authors:
        print(f"  Adding {len(want_authors)} missing author(s) explicitly")
        call("add_authors", "POST", f"{api}/account/{noun}/{article_id}/authors",
             json={"authors": want_authors})
    have_cats = {c.get("id") for c in have.get("categories") or []}
    want_cats = [c for c in meta.get("categories", []) if c not in have_cats]
    if want_cats:
        print(f"  Adding {len(want_cats)} missing category id(s) explicitly")
        call("add_categories", "POST", f"{api}/account/{noun}/{article_id}/categories",
             json={"categories": want_cats})
    if want_authors or want_cats:
        have = stored()
        miss_auth = {a["id"] for a in meta.get("authors", [])} - \
            {a.get("id") for a in have.get("authors") or []}
        miss_cats = set(meta.get("categories", [])) - \
            {c.get("id") for c in have.get("categories") or []}
        if miss_auth or miss_cats:
            print(f"  WARNING: still missing authors {sorted(miss_auth)} "
                  f"categories {sorted(miss_cats)}")
        else:
            print("  Authors and categories verified.")

    # 3. Reserve a DOI.
    try:
        resp = call("reserve_doi", "POST", f"{api}/account/{noun}/{article_id}/reserve_doi")
        debug["doi"] = resp.json().get("doi")
        print(f"Reserved DOI {debug['doi']}")
    except (SystemExit, requests.RequestException) as err:
        print(f"  Could not reserve a DOI: {err}")

    try:
        upload_file(args.file, file_info, call, sess.headers,
                    f"{api}/account/{noun}/{article_id}/files")
    except (SystemExit, KeyError, ValueError, requests.RequestException) as err:
        debug["upload_error"] = str(err)
        save_debug()
        sys.exit(f"File upload failed ({err}). Draft {article_id} exists without "
                 f"its file: https://figshare.com/account/articles/{article_id}\n"
                 f"Details are in {debug_path}")
    debug["final"] = stored()
    save_debug()
    print(f"Done. Draft (unpublished): https://figshare.com/account/articles/{article_id}")
    print(f"Debug JSON: {debug_path}")


def run():
    """Entry point: run main(), turning Ctrl-C / closed stdin into a clean exit."""
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled.")


if __name__ == "__main__":
    run()
