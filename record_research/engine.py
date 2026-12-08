"""Bounded targeted searches, resumable checkpoints and offline reports."""

from collections import Counter
import html
import math
from pathlib import Path
import uuid

from .core import identifier, preliminary_reasons, review_candidate
from .discogs import BudgetReached, ResearchError
from .workspace import digest, latest_session, load_workspace, now, read_json, session_dir, write_json, write_text


def positive_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ResearchError("Provider returned a missing or invalid record ID")
    return value


def listing_data(raw, seller):
    """Keep only research fields, never seller prose, account data or raw responses."""
    if not isinstance(raw, dict):
        raise ResearchError("Provider returned invalid listing metadata")
    seller_info = raw.get("seller", {})
    actual_seller = seller_info.get("username", seller) if isinstance(seller_info, dict) else None
    if not isinstance(actual_seller, str) or actual_seller.casefold() != seller.casefold():
        raise ResearchError("Listing seller does not match the requested seller")
    release = raw.get("release", {})
    price = raw.get("price", {})
    if not isinstance(release, dict) or not isinstance(price, dict):
        raise ResearchError("Provider returned invalid listing metadata")
    value = price.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        value = None
    result = {"listing_id": positive_id(raw.get("id")), "release_id": positive_id(release.get("id")),
              "artist": release.get("artist", ""), "title": release.get("title", ""),
              "format": release.get("format", ""), "condition": raw.get("condition", ""),
              "sleeve_condition": raw.get("sleeve_condition", ""), "status": raw.get("status", ""),
              "price": value, "currency": price.get("currency", ""), "seller": seller,
              "observed_at": now()}
    for key in ("artist", "title", "format", "condition", "sleeve_condition", "status", "currency"):
        if not isinstance(result[key], str):
            raise ResearchError("Provider returned invalid listing text fields")
    return result


def release_data(raw):
    community = raw.get("community") or {}
    rating = (community.get("rating") or {}) if isinstance(community, dict) else {}
    if not isinstance(rating, dict):
        rating = {}
    if not isinstance(raw.get("tracklist", []), list):
        raise ResearchError("Provider returned invalid release tracklist")
    average, votes = rating.get("average"), rating.get("count", 0)
    if isinstance(average, bool) or not isinstance(average, (int, float)) or not math.isfinite(average) or not 0 <= average <= 5:
        average = None
    if isinstance(votes, bool) or not isinstance(votes, int) or votes < 0:
        votes = 0
    tracks = []
    for track in raw.get("tracklist", []):
        if isinstance(track, dict) and isinstance(track.get("title"), str) and track.get("type_") != "heading":
            tracks.append({"title": track["title"], "position": str(track.get("position", ""))})
            # Discogs sometimes nests the actual movements/mixes under a track heading.
            for sub in track.get("sub_tracks", []) or []:
                if isinstance(sub, dict) and isinstance(sub.get("title"), str):
                    tracks.append({"title": sub["title"], "position": str(sub.get("position", ""))})
    return {"rating": average, "votes": votes, "tracks": tracks, "year": raw.get("year"),
            "master_id": raw.get("master_id"), "observed_at": now()}


def new_state(brief, collection, sellers):
    if not brief["targets"] or not sellers:
        raise ValueError("Choose at least one target and seller in the brief (or use --seller)")
    for seller in sellers:
        identifier(seller)
    sid = "hunt-" + uuid.uuid4().hex[:12]
    jobs = [{"target_id": t["id"], "seller": s,
             "query": t.get("search_query") or f'{t["artist"]} {t["title"]}',
             "next_page": 1, "scanned_pages": 0, "done": False, "truncated": False}
            for t in brief["targets"] for s in dict.fromkeys(sellers)]
    return {"schema_version": 1, "session_id": sid, "started_at": now(), "brief_hash": digest(brief),
            "collection_hash": digest(collection), "jobs": jobs, "rows": {}, "releases": {}, "runs": [],
            "status": "pending"}


def save_state(root, state):
    state["updated_at"] = now()
    write_json(session_dir(root, state["session_id"]) / "state.json", state)
    write_json(Path(root) / "latest.json", {"session_id": state["session_id"]})


def load_state(root, sid=None):
    sid = sid or latest_session(root)
    state = read_json(session_dir(root, sid) / "state.json")
    if not isinstance(state, dict) or state.get("schema_version") != 1 or state.get("session_id") != sid:
        raise ValueError("Invalid saved search session")
    for key, kind in (("rows", dict), ("releases", dict), ("jobs", list), ("runs", list)):
        if not isinstance(state.get(key), kind):
            raise ValueError("Invalid saved search session fields")
    return state


def search(root, client, sellers=None, resume=None):
    brief, collection, _ = load_workspace(root)
    explicit_sellers = sellers
    sellers = sellers if sellers is not None else brief["shopping"]["sellers"]
    for seller in sellers:
        identifier(seller)
    state = load_state(root, resume) if resume else new_state(brief, collection, sellers)
    if state["brief_hash"] != digest(brief) or state["collection_hash"] != digest(collection):
        raise ValueError("Brief/collection changed: start a fresh search instead of mixing snapshots")
    if resume and explicit_sellers is not None and set(sellers) != {j["seller"] for j in state["jobs"]}:
        raise ValueError("Seller selection changed: start a fresh search")
    targets = {t["id"]: t for t in brief["targets"]}
    limits = brief["limits"]
    run = {"started_at": now(), "requests": 0, "release_requests": 0}
    state["runs"].append(run)
    state["status"] = "running"
    save_state(root, state)
    try:
        for job in state["jobs"]:
            job.pop("error", None)
            while not job["done"]:
                try:
                    raw = client.get("/users/" + job["seller"] + "/inventory", {
                        "q": job["query"], "status": "For Sale", "sort": "price", "sort_order": "asc",
                        "per_page": limits["per_page"], "page": job["next_page"]})
                    pagination, listings = raw.get("pagination", {}), raw.get("listings")
                    pages = pagination.get("pages") if isinstance(pagination, dict) else None
                    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0 or not isinstance(listings, list):
                        raise ResearchError("Provider returned invalid inventory pagination")
                    parsed = [listing_data(item, job["seller"]) for item in listings]
                    for listing in parsed:
                        key = job["target_id"] + ":" + str(listing["listing_id"])
                        state["rows"].setdefault(key, {"target_id": job["target_id"], "listing": listing})
                    job["reported_pages"] = pages
                    job["scanned_pages"] += 1
                    job["next_page"] += 1
                    job["done"] = job["next_page"] > pages or job["scanned_pages"] >= limits["pages_per_query"]
                    job["truncated"] = job["done"] and job["next_page"] <= pages
                    save_state(root, state)
                except BudgetReached:
                    raise
                except ResearchError as exc:
                    job["error"] = str(exc)
                    save_state(root, state)
                    break
        for row in state["rows"].values():
            target, listing = targets[row["target_id"]], row["listing"]
            if preliminary_reasons(listing, target, brief["shopping"]):
                continue
            rid = str(listing["release_id"])
            row.pop("error", None)
            if rid not in state["releases"]:
                if run["release_requests"] >= limits["release_requests_per_run"]:
                    raise BudgetReached("Release-detail budget reached; resume explicitly to continue")
                run["release_requests"] += 1
                try:
                    raw = client.get("/releases/" + rid)
                    if positive_id(raw.get("id")) != listing["release_id"]:
                        raise ResearchError("Release identity changed; start a fresh search")
                    state["releases"][rid] = release_data(raw)
                    save_state(root, state)
                except BudgetReached:
                    raise
                except ResearchError as exc:
                    row["error"] = str(exc)
                    continue
            if not row.get("verified_at"):
                try:
                    # Do not request currency conversion: preserve and check the native sale currency.
                    raw = client.get("/marketplace/listings/" + str(listing["listing_id"]))
                    seller_info = raw.get("seller")
                    if not isinstance(seller_info, dict) or not isinstance(seller_info.get("username"), str):
                        raise ResearchError("Listing seller could not be revalidated")
                    fresh = listing_data(raw, listing["seller"])
                    if fresh["listing_id"] != listing["listing_id"] or fresh["release_id"] != listing["release_id"]:
                        raise ResearchError("Listing identity changed; start a fresh search")
                    row["listing"] = fresh
                    row["verified_at"] = fresh["observed_at"]
                    save_state(root, state)
                except BudgetReached:
                    raise
                except ResearchError as exc:
                    row["error"] = str(exc)
        state["status"] = "partial" if any(j.get("error") for j in state["jobs"]) or any(r.get("error") for r in state["rows"].values()) else "complete_bounded_search"
    except BudgetReached as exc:
        state["status"] = "paused"
        run["pause_reason"] = str(exc)
    finally:
        run["requests"] = client.calls
        run["finished_at"] = now()
        save_state(root, state)
    render_report(root, state["session_id"])
    return state


def results(root, state):
    brief, collection, feedback = load_workspace(root)
    if state["brief_hash"] != digest(brief):
        raise ValueError("Brief changed: report belongs to a different brief; restore it or start a fresh search")
    targets = {t["id"]: t for t in brief["targets"]}
    output = []
    for row in state["rows"].values():
        release = state["releases"].get(str(row["listing"]["release_id"]), {})
        result = review_candidate(row["listing"], release, targets[row["target_id"]], brief, collection, feedback)
        if not row.get("verified_at"):
            result["review_reasons"].append("listing_not_revalidated")
            if result["status"] == "candidate":
                result["status"] = "review"
        if row.get("error"):
            result["lookup_error"] = row["error"]
        result["verified_at"] = row.get("verified_at")
        output.append(result)
    return output


def cell(value):
    value = html.escape(str(value if value is not None else "—"), quote=False).replace("\n", " ").replace("\r", " ")
    for character in ("\\", "|", "[", "]", "`", "*", "_"):
        value = value.replace(character, "\\" + character)
    return value


def render_report(root, sid=None):
    state = load_state(root, sid)
    rows = results(root, state)
    _, collection, _ = load_workspace(root)
    counts = Counter(r["status"] for r in rows)
    lines = ["# Record research", "", f"Session: {state['session_id']} · {state['status']}", "",
             f"Report generated: {now()}. Collection snapshot: {collection.get('captured_at', 'unknown')}.", "",
             "PRIVATE taste/collection data. Research only: nothing was added to a cart, Wantlist or collection.", "",
             "Prices exclude shipping/tax. Stock and prices are historical as of each listing check below; recheck before buying.", "",
             "Candidate means metadata passed the brief, not musical approval or a purchase recommendation. Ratings are release-level, not song-level.", "",
             "## Coverage", "", "Inventory q is an observed provider behavior, not a guarantee of exhaustive title search.", "",
             "| Seller / target | Pages checked / reported | Scope |", "| --- | --- | --- |"]
    for job in state["jobs"]:
        scope = job.get("error") or ("page cap reached" if job["truncated"] else "bounded query finished" if job["done"] else "pending")
        lines.append(f"| {cell(job['seller'])} / {cell(job['target_id'])} | {job['scanned_pages']} / {job.get('reported_pages', '?')} | {cell(scope)} |")
    lines += ["", f"Candidates: {counts['candidate']}; review: {counts['review']}; excluded: {counts['excluded']}.", "",
              "No results does not establish that a seller has no suitable records. No shipping tiers or free-shipping threshold are inferred."]
    for status in ("candidate", "review", "excluded"):
        lines += ["", "## " + status.capitalize(), "", "| Target / listing | Record | Price / media / sleeve | Rating / votes | Evidence / action |", "| --- | --- | --- | --- | --- |"]
        for row in rows:
            if row["status"] != status:
                continue
            evidence = [*row["excluded_reasons"], *row["review_reasons"], *row["warnings"]]
            tracks = "; ".join(t["title"] for t in row["matched_tracks"]) or "track not established"
            evidence += [tracks, "checked: " + str(row["verified_at"] or "not revalidated")]
            if row.get("lookup_error"):
                evidence.append(row["lookup_error"])
            lines.append(f"| {cell(row['target_id'])} / [listing {row['listing_id']}](https://www.discogs.com/sell/item/{row['listing_id']}) | {cell(row['artist'])} — {cell(row['title'])} ([release]({row['release_url']})) | {cell(row['price'])} {cell(row['currency'])} / {cell(row['condition'])} / {cell(row['sleeve_condition'])} | {cell(row['rating'])} / {row['votes']} | {cell('; '.join(evidence))} |")
    directory = session_dir(root, state["session_id"])
    write_json(directory / "results.json", {"schema_version": 1, "generated_at": now(), "session_id": state["session_id"], "results": rows})
    write_text(directory / "report.md", "\n".join(lines) + "\n")
    return directory / "report.md"
