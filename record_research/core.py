"""Provider-neutral briefs, ownership checks and explainable candidate review."""

import copy
import math
import re
import unicodedata


GRADES = {"Poor (P)": 0, "Fair (F)": 1, "Good (G)": 2, "Good Plus (G+)": 3,
          "Very Good (VG)": 4, "Very Good Plus (VG+)": 5,
          "Near Mint (NM or M-)": 6, "Mint (M)": 7}
SHORT_GRADES = {"VG": 4, "VG+": 5, "NM": 6, "M": 7}
DECISIONS = {"like", "dislike", "maybe", "skip", "confirm-version", "owned", "possibly-owned"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("IDs must contain 1–100 letters, digits, dots, underscores or hyphens; start with a letter/digit")
    return value


def normalise(value):
    value = re.sub(r"\s*\(\d+\)$", "", str(value or ""))
    value = unicodedata.normalize("NFKD", value).casefold()
    return "".join(character for character in value if character.isalnum())


def artist_matches(actual, target):
    """Explicit aliases, plus genuine featured/presents credits; no substring match."""
    actual = re.sub(r"\s*\(\d+\)\s*\*?$", "", actual or "").strip(" *")
    names = [target["artist"], *target.get("artist_aliases", [])]
    for name in names:
        if normalise(actual) == normalise(name):
            return True
        for prefix in re.split(r"\s+(?:feat(?:uring)?\.?|ft\.?|presents|pres\.)\s+", actual, flags=re.I)[:1]:
            if normalise(prefix) == normalise(name):
                return True
    return False


def track_matches(actual, target):
    names = [target["title"], *target.get("track_aliases", [])]
    if any(normalise(actual) == normalise(name) for name in names):
        return True
    # Strip only a suffix, never turn "Free Your Mind" into "Free".
    base = re.sub(r"\s*[([][^)\]]*[)\]]\s*$", "", actual or "")
    base = re.sub(r"\s+-\s+.*(?:mix|version|edit|dub|instrumental).*$", "", base, flags=re.I)
    return any(normalise(base) == normalise(name) for name in names)


def grade(value):
    return GRADES.get(value, SHORT_GRADES.get(value, -1)) if isinstance(value, str) else -1


def _number(value, name, minimum, maximum, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if integer and not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")


def _strings(value, name):
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ValueError(f"{name} must be a list of non-empty strings")


def validate_brief(document):
    """Return a validated copy with defaults; never read credentials or call a provider."""
    if not isinstance(document, dict) or document.get("schema_version") != 1:
        raise ValueError("brief.schema_version must be 1")
    allowed = {"schema_version", "profile_id", "goal", "lanes", "targets", "shopping", "limits", "notes", "provenance"}
    if set(document) - allowed:
        raise ValueError("Unknown brief fields: " + ", ".join(sorted(set(document) - allowed)))
    brief = copy.deepcopy(document)
    identifier(brief.get("profile_id"))
    if not isinstance(brief.get("goal"), str) or not brief["goal"].strip():
        raise ValueError("brief.goal is required")
    if not isinstance(brief.get("lanes", []), list) or not all(isinstance(x, dict) for x in brief.get("lanes", [])):
        raise ValueError("brief.lanes must be a list of objects")
    targets = brief.get("targets")
    if not isinstance(targets, list):
        raise ValueError("brief.targets must be a list (empty is allowed while planning)")
    seen = set()
    for target in targets:
        if not isinstance(target, dict):
            raise ValueError("Each target must be an object")
        fields = {"id", "artist", "title", "version", "artist_aliases", "track_aliases", "release_aliases",
                  "lane_id", "rationale", "role", "rating_exception_reason", "notes", "search_query"}
        if set(target) - fields:
            raise ValueError("Unknown target fields: " + ", ".join(sorted(set(target) - fields)))
        identifier(target.get("id"))
        if target["id"] in seen:
            raise ValueError("Duplicate target ID: " + target["id"])
        seen.add(target["id"])
        for key in ("artist", "title"):
            if not isinstance(target.get(key), str) or not target[key].strip():
                raise ValueError(f"target.{key} is required")
        for key in ("artist_aliases", "track_aliases", "release_aliases"):
            _strings(target.get(key, []), "target." + key)
        for key in fields - {"artist_aliases", "track_aliases", "release_aliases"}:
            if key in target and not isinstance(target[key], str):
                raise ValueError("target." + key + " must be text")
    shopping = brief.setdefault("shopping", {})
    defaults = {"currency": "EUR", "max_price": 25, "minimum_media_grade": "VG+", "preferred_minimum_rating": 4,
                "sparse_vote_threshold": 25, "allowed_formats": ['12"', "LP"], "allow_unofficial": False,
                "sellers": [], "destination": "Confirm before comparing delivered costs"}
    if not isinstance(shopping, dict) or set(shopping) - defaults.keys():
        raise ValueError("Invalid shopping fields")
    for key, value in defaults.items():
        shopping.setdefault(key, value)
    if not isinstance(shopping["currency"], str) or not re.fullmatch(r"[A-Z]{3}", shopping["currency"]):
        raise ValueError("shopping.currency must be a three-letter uppercase code")
    _number(shopping["max_price"], "max_price", 0, 100000)
    _number(shopping["preferred_minimum_rating"], "preferred_minimum_rating", 0, 5)
    _number(shopping["sparse_vote_threshold"], "sparse_vote_threshold", 0, 1000000, True)
    if grade(shopping["minimum_media_grade"]) < 0:
        raise ValueError("Unknown minimum media grade")
    for key in ("allowed_formats", "sellers"):
        _strings(shopping[key], "shopping." + key)
    if not shopping["allowed_formats"]:
        raise ValueError("Choose at least one allowed format")
    for seller in shopping["sellers"]:
        identifier(seller)
    if not isinstance(shopping["allow_unofficial"], bool) or not isinstance(shopping["destination"], str):
        raise ValueError("Invalid unofficial/destination setting")
    limits = brief.setdefault("limits", {})
    bounds = {"pages_per_query": (2, 1, 100), "per_page": (100, 1, 100),
              "requests_per_run": (60, 1, 1000), "release_requests_per_run": (20, 1, 500)}
    if not isinstance(limits, dict) or set(limits) - bounds.keys():
        raise ValueError("Invalid limits fields")
    for key, (default, low, high) in bounds.items():
        limits.setdefault(key, default)
        _number(limits[key], key, low, high, True)
    return brief


def validate_collection(document):
    if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(document.get("items"), list):
        raise ValueError("collection must have schema_version 1 and an items list")
    for item in document["items"]:
        if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key].strip() for key in ("artist", "title")):
            raise ValueError("Each collection item needs artist and title text")
        if item.get("status", "owned") not in {"owned", "ordered", "possibly_owned"}:
            raise ValueError("Collection status must be owned, ordered or possibly_owned")
        _strings(item.get("tracks", []), "collection.tracks")
        for key in ("release_id", "master_id"):
            if item.get(key) is not None:
                _number(item[key], "collection." + key, 1, 10**12, True)
    return document


def ownership(listing, release, target, collection):
    possible = None
    for item in collection["items"]:
        same_id = item.get("release_id") and item["release_id"] == listing.get("release_id")
        same_title = artist_matches(item["artist"], {"artist": listing["artist"], "artist_aliases": [target["artist"], *target.get("artist_aliases", [])]}) and normalise(item["title"]) == normalise(listing["title"])
        if same_id or same_title:
            match = {"state": item.get("status", "owned"), "reason": "release_id" if same_id else "artist_title",
                     "owner": item.get("owner", ""), "title": item["title"]}
            if match["state"] in {"owned", "ordered"}:
                return match
            possible = match
        same_master = item.get("master_id") and item["master_id"] == release.get("master_id")
        covered = artist_matches(item["artist"], target) and any(track_matches(t, target) for t in item.get("tracks", []))
        if same_master or covered:
            possible = {"state": "possibly_owned", "reason": "master_family" if same_master else "track_on_owned_record",
                        "owner": item.get("owner", ""), "title": item["title"]}
    return possible or {"state": "not_found", "reason": "No match in supplied snapshot; uncataloged records remain unknown"}


def preliminary_reasons(listing, target, shopping):
    reasons = []
    if not artist_matches(listing.get("artist", ""), target):
        reasons.append("artist_mismatch")
    fmt = listing.get("format", "")
    if not any(marker.lower() in fmt.lower() for marker in shopping["allowed_formats"]):
        reasons.append("format_excluded")
    if not shopping["allow_unofficial"] and "unofficial" in fmt.lower():
        reasons.append("unofficial")
    if grade(listing.get("condition")) < grade(shopping["minimum_media_grade"]):
        reasons.append("media_grade")
    price = listing.get("price")
    if isinstance(price, bool) or not isinstance(price, (float, int)) or not math.isfinite(price) or price < 0 or price > shopping["max_price"]:
        reasons.append("price")
    if listing.get("currency") != shopping["currency"]:
        reasons.append("currency_mismatch_no_conversion")
    if listing.get("status") != "For Sale":
        reasons.append("not_for_sale")
    return reasons


def review_candidate(listing, release, target, brief, collection, feedback):
    result = copy.deepcopy(listing)
    reasons = preliminary_reasons(listing, target, brief["shopping"])
    result.update(target_id=target["id"], target_artist=target["artist"], target_title=target["title"],
                  rationale=target.get("rationale", ""), role=target.get("role", ""),
                  rating=release.get("rating"), votes=release.get("votes", 0), year=release.get("year"),
                  master_id=release.get("master_id"), release_url=f"https://www.discogs.com/release/{listing['release_id']}",
                  matched_tracks=[t for t in release.get("tracks", []) if track_matches(t["title"], target)])
    own = ownership(listing, release, target, collection)
    review, warnings = [], []
    if own["state"] in {"owned", "ordered"}:
        reasons.append(own["state"])
    elif own["state"] == "possibly_owned":
        review.append("ownership_check")
    if not result["matched_tracks"]:
        review.append("track_not_established")
    version = normalise(target.get("version", ""))
    if version:
        if not any(version in normalise(t["title"]) for t in result["matched_tracks"]):
            review.append("requested_version_not_established")
    elif result["matched_tracks"] and not any(normalise(t["title"]) == normalise(target["title"]) for t in result["matched_tracks"]):
        review.append("mix_not_specified")
    if release.get("error"):
        review.append("release_lookup_failed")
    rating = result["rating"]
    if not result["votes"] or rating is None:
        review.append("unrated")
    elif rating < brief["shopping"]["preferred_minimum_rating"]:
        if target.get("rating_exception_reason") and result["matched_tracks"]:
            warnings.append("track_led_rating_exception: " + target["rating_exception_reason"])
        else:
            review.append("rating_below_preference")
    if result["votes"] < brief["shopping"]["sparse_vote_threshold"]:
        warnings.append("sparse_votes")
    applicable = [e for e in feedback if e["target_id"] == target["id"]
                  and (not e.get("release_id") or e["release_id"] == listing["release_id"])
                  and (not e.get("listing_id") or e["listing_id"] == listing["listing_id"])]
    result["feedback"] = applicable
    taste = [e for e in applicable if e["decision"] in {"like", "dislike", "maybe", "skip"}]
    if taste and taste[-1]["decision"] in {"dislike", "skip"}:
        reasons.append("listener_" + taste[-1]["decision"])
    # Version confirmation must be scoped to a release, not to the artist/song generally.
    if any(e["decision"] == "confirm-version" and e.get("release_id") == listing["release_id"] for e in applicable):
        review = [r for r in review if r not in {"requested_version_not_established", "mix_not_specified"}]
    own_feedback = [e for e in applicable if e["decision"] in {"owned", "possibly-owned"}]
    if own_feedback:
        if own_feedback[-1]["decision"] == "owned":
            reasons.append("listener_owned")
        else:
            review.append("listener_possibly_owned")
    result.update(ownership=own, excluded_reasons=sorted(set(reasons)), review_reasons=sorted(set(review)),
                  warnings=warnings, status="excluded" if reasons else "review" if review else "candidate")
    return result
