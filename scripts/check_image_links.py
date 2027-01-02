"""Find image links in plane_images.csv that most likely show the wrong
aircraft.

Many links were collected by searching image sites for the registration
and taking the first results. For short or generic registrations (e.g.
French Gendarmerie "642" or 4-digit US Coast Guard numbers) this picked
up photos of completely unrelated aircraft.

The script runs in up to three stages:

1. Static checks (always, no network):
   - the same URL is used for aircraft of different ICAO types,
   - the same URL appears twice in one row,
   - the registration is short/numeric only (risk indicator only).
2. Visual check (``--visual``): downloads a small thumbnail of every
   image and uses a CLIP zero-shot classifier to decide whether it shows a
   helicopter, a jet or a propeller aircraft. That is compared with the
   class derived from the ICAO type designator (ICAO Doc 8643
   description, e.g. ``H2T`` = helicopter, ``L4J`` = jet). An image is
   only flagged when the expected class is nearly ruled out (probability
   below ``--max-expected``) and another class is likely (``--threshold``),
   so look-alikes such as small jet trainers vs. turboprops are not
   flagged. Only mismatches between helicopters and fixed-wing aircraft are
   reliable enough to be removed; jet vs. propeller mismatches are only
   reported for manual review (small jets and turboprops are often
   confused). Dead links (HTTP 404/410) are flagged too.
3. Suggestions (``--suggest``): for every aircraft with a flagged link,
   the Planespotters.net photo API is queried by ICAO hex. Results are
   only written to the report (with photographer and photo page) so they
   can be reviewed; they are never added to the database automatically.

With ``--apply`` the flagged links are removed from plane_images.csv and
the remaining links of the row are moved to the front.

Results of the visual stage are cached per URL, so the (slow) run can be
interrupted and resumed.

Example::

    python scripts/check_image_links.py --visual --suggest \\
        --report image_report.csv
"""

import argparse
import csv
import gzip
import hashlib
import io
import json
import logging
import os
import re
import sys
import time
from collections import defaultdict

logging.basicConfig(
    format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("check_image_links")

MAIN_DATABASE_NAME = "plane-alert-db.csv"
PLANE_IMAGES_DATABASE_NAME = "plane_images.csv"
TYPES_URL = (
    "https://raw.githubusercontent.com/wiedehopf/tar1090-db/csv/"
    "db/icao_aircraft_types.js"
)
TYPES_URL_FALLBACK = (
    "https://raw.githubusercontent.com/wiedehopf/tar1090-db/master/"
    "db/icao_aircraft_types.js"
)
PLANESPOTTERS_API = "https://api.planespotters.net/pub/photos/hex/{}"
USER_AGENT = (
    "plane-alert-db-image-check/1.0 "
    "(+https://github.com/sdr-enthusiasts/plane-alert-db)"
)
IMAGE_COLUMNS = ["#ImageLink", "#ImageLink2", "#ImageLink3", "#ImageLink4"]

# Zero-shot prompts per class. Several prompts per class are averaged.
CLASS_PROMPTS = {
    "helicopter": [
        "a photo of a helicopter",
        "a photo of a military helicopter",
        "a photo of a police helicopter in flight",
    ],
    "jet": [
        "a photo of a jet airliner",
        "a photo of a jet fighter aircraft",
        "a photo of a business jet",
        "a photo of a large jet cargo aircraft",
        "a photo of a military jet trainer aircraft",
        "a photo of a large jet bomber aircraft",
    ],
    "propeller": [
        "a photo of a propeller airplane",
        "a photo of a turboprop aircraft",
        "a photo of a small single engine propeller plane",
        "a photo of a military turboprop transport aircraft",
        "a photo of a twin engine propeller airplane",
    ],
}

FLAG_TYPE_CONFLICT = "shared_url_type_conflict"
FLAG_DUPLICATE = "duplicate_in_row"
FLAG_DEAD = "dead_link"
FLAG_MISMATCH = "class_mismatch"
FLAG_REVIEW = "jet_prop_mismatch_review"
REMOVABLE_FLAGS = {FLAG_TYPE_CONFLICT, FLAG_DUPLICATE, FLAG_DEAD, FLAG_MISMATCH}


def parse_args():
    """Parse the command line arguments."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=MAIN_DATABASE_NAME)
    p.add_argument("--images", default=PLANE_IMAGES_DATABASE_NAME)
    p.add_argument(
        "--types",
        help="Local copy of tar1090-db icao_aircraft_types.js (gzip JSON). "
        "Downloaded when omitted.",
    )
    p.add_argument("--report", default="image_report.csv")
    p.add_argument("--visual", action="store_true", help="Run the CLIP image check.")
    p.add_argument(
        "--suggest",
        action="store_true",
        help="Look up replacement photos on Planespotters.net.",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Remove flagged links from the images database.",
    )
    p.add_argument(
        "--threshold",
        type=float,
        default=0.5,
        help="Min. CLIP probability of the other class to flag (0.5).",
    )
    p.add_argument(
        "--max-expected",
        type=float,
        default=0.02,
        help="Max. CLIP probability of the expected class to flag (0.02).",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to wait between HTTP requests (default 1.0).",
    )
    p.add_argument("--cache", default=".image_check_cache.jsonl")
    p.add_argument("--icao", nargs="*", help="Only check these ICAO hex codes.")
    p.add_argument("--limit", type=int, help="Only check the first N rows.")
    p.add_argument("--model", default="ViT-B-32")
    p.add_argument("--pretrained", default="laion2b_s34b_b79k")
    return p.parse_args()


def http_get(url, timeout=30):
    """GET a URL with the script's user agent. Returns (status, bytes)."""
    import requests

    try:
        r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        return r.status_code, r.content
    except requests.RequestException as exc:
        log.warning(f"Request failed for {url}: {exc}")
        return None, b""


def load_types(path):
    """Load the ICAO type designator -> description mapping."""
    if path:
        raw = open(path, "rb").read()
    else:
        status, raw = http_get(TYPES_URL)
        if status != 200:
            status, raw = http_get(TYPES_URL_FALLBACK)
        if status != 200:
            log.error("Could not download the ICAO aircraft types.")
            sys.exit(1)
    try:
        raw = gzip.decompress(raw)
    except OSError:
        pass
    return {k: v.get("desc", "") for k, v in json.loads(raw).items()}


def expected_class(icao_type, types):
    """Map an ICAO type designator to helicopter/jet/propeller or None."""
    desc = types.get(icao_type.strip().upper(), "")
    if len(desc) < 3:
        return None
    if desc[0] in "HG":
        return "helicopter"
    if desc[0] in "LSA":
        if desc[2] == "J":
            return "jet"
        if desc[2] in "TPE":
            return "propeller"
    return None


def is_generic_registration(reg):
    """True for short numeric registrations that are easily confused."""
    reg = reg.strip()
    return bool(re.fullmatch(r"[0-9\-]{1,4}", reg))


def read_csv(path):
    """Read a CSV file into (header, rows) keeping the raw strings."""
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    return rows[0], rows[1:]


def thumbnail_url(url):
    """Use the small 400px version for JetPhotos images."""
    return url.replace("cdn.jetphotos.com/full/", "cdn.jetphotos.com/400/")


class Classifier:
    """CLIP zero-shot classifier for helicopter/jet/propeller."""

    def __init__(self, model_name, pretrained):
        import open_clip
        import torch

        self.torch = torch
        torch.set_num_threads(max(1, (os.cpu_count() or 2) - 1))
        model, _, preprocess = open_clip.create_model_and_transforms(
            model_name, pretrained=pretrained
        )
        model.eval()
        tokenizer = open_clip.get_tokenizer(model_name)
        self.model, self.preprocess = model, preprocess
        self.classes = list(CLASS_PROMPTS)
        with torch.no_grad():
            feats = []
            for cls in self.classes:
                t = model.encode_text(tokenizer(CLASS_PROMPTS[cls]))
                t = t / t.norm(dim=-1, keepdim=True)
                t = t.mean(dim=0)
                feats.append(t / t.norm())
            self.text = torch.stack(feats)

    def classify(self, image_bytes):
        """Return {class: probability} for one image."""
        from PIL import Image

        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        with self.torch.no_grad():
            x = self.preprocess(img).unsqueeze(0)
            f = self.model.encode_image(x)
            f = f / f.norm(dim=-1, keepdim=True)
            probs = (100.0 * f @ self.text.T).softmax(dim=-1)[0]
        return {c: round(float(p), 4) for c, p in zip(self.classes, probs)}


def cache_key(model, pretrained):
    """Identify model and prompts, so a changed setup invalidates the cache."""
    blob = json.dumps([model, pretrained, CLASS_PROMPTS], sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def load_cache(path, key):
    """Load cached visual results (one JSON object per line)."""
    cache = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    if entry.get("key") == key:
                        cache[entry["url"]] = entry
                except (ValueError, KeyError):
                    continue
    return cache


def visual_check(url, classifier, cache, cache_file, delay, key):
    """Download and classify one image, using and filling the cache."""
    if url in cache:
        return cache[url]
    status, data = http_get(thumbnail_url(url))
    if status == 200 and url != thumbnail_url(url) and len(data) < 1000:
        status, data = http_get(url)
    entry = {"url": url, "status": status, "key": key}
    if status == 200 and data:
        try:
            entry["probs"] = classifier.classify(data)
        except Exception as exc:  # noqa: BLE001 - broken image data
            entry["error"] = str(exc)[:200]
    cache[url] = entry
    cache_file.write(json.dumps(entry) + "\n")
    cache_file.flush()
    time.sleep(delay)
    return entry


def planespotters_suggestions(icao, delay):
    """Return up to 4 photos for an ICAO hex from Planespotters.net."""
    status, data = http_get(PLANESPOTTERS_API.format(icao.lower()))
    time.sleep(delay)
    if status != 200:
        return []
    try:
        photos = json.loads(data).get("photos", [])
    except ValueError:
        return []
    return [
        {
            "url": p.get("thumbnail_large", {}).get("src", ""),
            "page": p.get("link", ""),
            "photographer": p.get("photographer", ""),
        }
        for p in photos[:4]
    ]


def main():
    """Run the checks and write the report."""
    args = parse_args()
    _, db_rows = read_csv(args.db)
    img_header, img_rows = read_csv(args.images)
    db = {r[0]: r for r in db_rows if r}
    url_cols = [img_header.index(c) for c in IMAGE_COLUMNS]
    types = load_types(args.types)

    rows = [r for r in img_rows if r and any(r[i] for i in url_cols)]
    if args.icao:
        wanted = {i.upper() for i in args.icao}
        rows = [r for r in rows if r[0].upper() in wanted]
    if args.limit:
        rows = rows[: args.limit]
    log.info(f"Checking {len(rows)} aircraft with images.")

    # Stage 1: static checks over the whole database.
    url_types = defaultdict(set)
    for r in img_rows:
        if not r or r[0] not in db:
            continue
        for i in url_cols:
            if r[i]:
                url_types[r[i]].add(db[r[0]][4].strip().upper())

    flags = defaultdict(list)  # (icao, url) -> [flag, ...]
    details = {}
    for r in rows:
        seen = set()
        for i in url_cols:
            url = r[i]
            if not url:
                continue
            if url in seen:
                flags[(r[0], url)].append(FLAG_DUPLICATE)
            seen.add(url)
            if len(url_types[url]) > 1:
                flags[(r[0], url)].append(FLAG_TYPE_CONFLICT)

    # Stage 2: visual check.
    if args.visual:
        classifier = Classifier(args.model, args.pretrained)
        key = cache_key(args.model, args.pretrained)
        cache = load_cache(args.cache, key)
        with open(args.cache, "a", encoding="utf-8") as cache_file:
            for n, r in enumerate(rows, 1):
                info = db.get(r[0])
                exp = expected_class(info[4], types) if info else None
                for i in url_cols:
                    url = r[i]
                    if not url:
                        continue
                    res = visual_check(
                        url, classifier, cache, cache_file, args.delay, key
                    )
                    details[(r[0], url)] = (exp, res)
                    if res.get("status") in (404, 410):
                        flags[(r[0], url)].append(FLAG_DEAD)
                    probs = res.get("probs")
                    if exp and probs:
                        best = max(probs, key=probs.get)
                        if (
                            best != exp
                            and probs[best] >= args.threshold
                            and probs[exp] <= args.max_expected
                        ):
                            if "helicopter" in (best, exp):
                                flags[(r[0], url)].append(FLAG_MISMATCH)
                            else:
                                flags[(r[0], url)].append(FLAG_REVIEW)
                if n % 100 == 0:
                    log.info(f"Visual check: {n}/{len(rows)} aircraft done.")

    # Stage 3: suggestions for aircraft with removable flags.
    flagged_icaos = sorted(
        {icao for (icao, _), f in flags.items() if REMOVABLE_FLAGS.intersection(f)}
    )
    suggestions = {}
    if args.suggest:
        log.info(f"Looking up {len(flagged_icaos)} aircraft on Planespotters.")
        for icao in flagged_icaos:
            suggestions[icao] = planespotters_suggestions(icao, args.delay)

    # Report.
    with open(args.report, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(
            [
                "icao",
                "registration",
                "operator",
                "type",
                "icao_type",
                "generic_registration",
                "url",
                "flags",
                "expected_class",
                "probabilities",
                "suggestions",
            ]
        )
        for r in rows:
            info = db.get(r[0], [r[0], "", "", "", ""])
            for i in url_cols:
                url = r[i]
                if not url:
                    continue
                f_ = flags.get((r[0], url), [])
                exp, res = details.get((r[0], url), (None, {}))
                if not f_ and not args.visual:
                    continue
                sugg = suggestions.get(r[0], [])
                w.writerow(
                    [
                        r[0],
                        info[1],
                        info[2],
                        info[3],
                        info[4],
                        is_generic_registration(info[1]),
                        url,
                        ";".join(sorted(set(f_))),
                        exp or "",
                        json.dumps(res.get("probs", {})),
                        " ".join(
                            f"{s['url']} ({s['photographer']}, {s['page']})"
                            for s in sugg
                        ),
                    ]
                )

    removable = {k for k, f in flags.items() if REMOVABLE_FLAGS.intersection(f)}
    counts = defaultdict(int)
    for f in flags.values():
        for x in set(f):
            counts[x] += 1
    log.info(f"Flags: {dict(counts)}")
    log.info(
        f"{len(removable)} links on {len(flagged_icaos)} aircraft flagged. "
        f"Report written to '{args.report}'."
    )

    # Apply: remove flagged links and shift the rest to the left.
    if args.apply and removable:
        for r in img_rows:
            if not r:
                continue
            if not any((r[0], r[i]) in removable for i in url_cols):
                continue
            keep, seen = [], set()
            for i in url_cols:
                url = r[i]
                if url and (r[0], url) not in removable and url not in seen:
                    keep.append(url)
                    seen.add(url)
            keep += [""] * (len(url_cols) - len(keep))
            for i, url in zip(url_cols, keep):
                r[i] = url
        with open(args.images, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(img_header)
            w.writerows(img_rows)
        log.info(f"Removed {len(removable)} links from '{args.images}'.")


if __name__ == "__main__":
    main()
