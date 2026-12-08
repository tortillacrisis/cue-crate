"""Offline contract tests. No real records, accounts, credentials or provider calls."""

import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
import zipfile

from record_research.__main__ import main
from record_research.core import (artist_matches, preliminary_reasons, review_candidate,
                                  track_matches, validate_brief, validate_collection)
from record_research.discogs import BudgetReached, DiscogsClient, NoRedirect, ResearchError
from record_research.engine import cell, listing_data, load_state, release_data, render_report, search
from record_research.workspace import (add_feedback, cue_crate_snapshot, export_handoff, init_workspace,
                                      load_workspace, read_json, workspace_lock, write_json)


def brief():
    return validate_brief({"schema_version": 1, "profile_id": "dj-one", "goal": "Find electronic dance records",
                           "targets": [{"id": "pulse", "artist": "Example Artist", "title": "Pulse", "version": "Original Mix"}],
                           "shopping": {"sellers": ["example-seller"]}})


def raw_listing(listing_id=10, release_id=20, **fields):
    return {"id": listing_id, "release": {"id": release_id, "artist": "Example Artist", "title": "Pulse",
                                           "format": 'Vinyl, 12", 33 RPM'},
            "price": {"value": 10.0, "currency": "EUR"}, "condition": "Very Good Plus (VG+)",
            "sleeve_condition": "Very Good (VG)", "status": "For Sale", "seller": {"username": "example-seller"}, **fields}


def raw_release(**fields):
    return {"id": 20, "community": {"rating": {"average": 4.3, "count": 100}}, "year": 1986, "master_id": 30,
            "tracklist": [{"title": "Pulse (Original Mix)", "position": "A1", "type_": "track"}], **fields}


def inventory(*items, pages=1):
    return {"pagination": {"pages": pages}, "listings": list(items)}


class FakeClient:
    def __init__(self, replies, budget=100):
        self.replies = list(replies)
        self.budget = budget
        self.calls = 0
        self.requests = []

    def get(self, path, parameters=None):
        if self.calls >= self.budget:
            raise BudgetReached("Test budget reached")
        self.calls += 1
        self.requests.append((path, parameters))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.brief = brief()
        self.target = self.brief["targets"][0]
        self.listing = listing_data(raw_listing(), "example-seller")
        self.release = release_data(raw_release())
        self.collection = {"schema_version": 1, "items": []}

    def review(self, feedback=()):
        return review_candidate(self.listing, self.release, self.target, self.brief, self.collection, feedback)

    def test_defaults_and_no_mutation(self):
        source = {"schema_version": 1, "profile_id": "dj-one", "goal": "Explore", "targets": []}
        self.assertEqual(validate_brief(source)["shopping"]["max_price"], 25)
        self.assertNotIn("shopping", source)

    def test_invalid_briefs(self):
        invalid = [{"profile_id": None}, {"shopping": {"max_price": float("nan")}},
                   {"shopping": {"max_price": True}}, {"shopping": {"currency": 5}},
                   {"shopping": {"allowed_formats": []}}, {"limits": {"pages_per_query": 0}},
                   {"targets": [self.target, self.target]}, {"unknown_field": "x"},
                   {"profile_id": "../other"}]
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_brief({**self.brief, **values})

    def test_explicit_alias_not_substring(self):
        target = {"artist": "Example Artist", "artist_aliases": ["EA"]}
        self.assertTrue(artist_matches("EA (2)", target))
        self.assertTrue(artist_matches("Example Artist Feat. Singer", target))
        self.assertFalse(artist_matches("Another Example Artist", target))

    def test_track_matching_is_not_substring(self):
        self.assertTrue(track_matches("Pulse (Original Mix)", self.target))
        self.assertFalse(track_matches("Pulse Of The Night", self.target))

    def test_unicode_names_do_not_collapse_to_same_empty_identity(self):
        self.assertFalse(artist_matches("東京", {"artist": "大阪"}))
        self.assertTrue(artist_matches("Andrés", {"artist": "Andres"}))

    def test_external_text_is_not_active_markdown_or_html(self):
        escaped = cell('<script>run()</script> ![image](https://example.com) | row')
        self.assertNotIn("<script>", escaped)
        self.assertNotIn("![image]", escaped)
        self.assertIn("\\|", escaped)

    def test_good_candidate(self):
        self.assertEqual(self.review()["status"], "candidate")

    def test_conditions_currency_and_non_vinyl(self):
        for key, value, reason in [("condition", "Very Good (VG)", "media_grade"),
                                   ("price", 26, "price"), ("price", True, "price"),
                                   ("currency", "USD", "currency_mismatch_no_conversion"),
                                   ("format", "CD, Album", "format_excluded"),
                                   ("format", 'Vinyl, 12", Unofficial Release', "unofficial"),
                                   ("status", "Sold", "not_for_sale")]:
            with self.subTest(key=key, value=value):
                listing = {**self.listing, key: value}
                self.assertIn(reason, preliminary_reasons(listing, self.target, self.brief["shopping"]))

    def test_sparse_votes_warn_not_disqualify(self):
        self.release["votes"] = 15
        result = self.review()
        self.assertEqual(result["status"], "candidate")
        self.assertIn("sparse_votes", result["warnings"])

    def test_lower_rated_album_needs_explicit_track_exception(self):
        self.release["rating"] = 3.8
        self.assertEqual(self.review()["status"], "review")
        self.target["rating_exception_reason"] = "Listener auditioned the desired bass-led track"
        self.assertEqual(self.review()["status"], "candidate")
        self.release["tracks"] = []
        self.assertEqual(self.review()["status"], "review")

    def test_like_does_not_confirm_wrong_version(self):
        self.target["version"] = "Dub"
        feedback = [{"target_id": "pulse", "decision": "like"}]
        self.assertIn("requested_version_not_established", self.review(feedback)["review_reasons"])
        feedback.append({"target_id": "pulse", "decision": "confirm-version", "release_id": 20})
        self.assertEqual(self.review(feedback)["status"], "candidate")
        self.release["tracks"] = []
        self.assertIn("track_not_established", self.review(feedback)["review_reasons"])

    def test_feedback_scope_and_latest_taste(self):
        events = [{"target_id": "pulse", "decision": "dislike", "release_id": 21},
                  {"target_id": "pulse", "decision": "like"}]
        self.assertEqual(self.review(events)["status"], "candidate")
        events.append({"target_id": "pulse", "decision": "skip", "listing_id": 10})
        self.assertIn("listener_skip", self.review(events)["excluded_reasons"])

    def test_owned_or_ordered_excluded_even_after_uncertain_duplicate(self):
        for status in ("owned", "ordered"):
            self.collection["items"] = [{"artist": "Example Artist", "title": "Pulse", "status": s} for s in ("possibly_owned", status)]
            self.assertEqual(self.review()["status"], "excluded")
            self.assertEqual(self.review()["ownership"]["state"], status)

    def test_master_or_track_coverage_requires_review_not_exclusion(self):
        self.collection["items"] = [{"artist": "Example Artist", "title": "Different Album", "master_id": 30}]
        self.assertEqual(self.review()["status"], "review")
        self.collection["items"] = [{"artist": "Example Artist", "title": "Different Album", "tracks": ["Pulse"]}]
        self.assertEqual(self.review()["status"], "review")

    def test_invalid_collection(self):
        with self.assertRaises(ValueError):
            validate_collection({"schema_version": 1, "items": [{"artist": "A", "title": "B", "release_id": True}]})


class WorkspaceFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "research"
        init_workspace(self.root, brief())


class WorkspaceTests(WorkspaceFixture, unittest.TestCase):
    def test_init_never_resets_existing_workspace(self):
        with self.assertRaises(ValueError):
            init_workspace(self.root)
        self.assertEqual(stat.S_IMODE((self.root / "brief.json").stat().st_mode), 0o600)

    def test_feedback_and_version_scope_validation(self):
        with self.assertRaises(ValueError):
            add_feedback(self.root, "pulse", "confirm-version")
        with self.assertRaises(ValueError):
            add_feedback(self.root, "unknown", "like")
        add_feedback(self.root, "pulse", "confirm-version", "Checked", release_id=20)
        self.assertEqual(load_workspace(self.root)[2][0]["note"], "Checked")

    def test_lock(self):
        with workspace_lock(self.root):
            with self.assertRaises(ValueError), workspace_lock(self.root):
                pass

    def test_snapshot_is_owner_scoped_and_omits_private_notes(self):
        source = Path(self.temp.name) / "cue"
        write_json(source / "config/profiles.local.json", {"profiles": {"dj-one": {"display_name": "DJ One"}}})
        write_json(source / "data/library/catalog.json", {"records": [
            {"owner_id": "dj-one", "artist": "A", "title": "B", "status": "confirmed", "discogs_release_id": 20, "private_note": "not for export"},
            {"owner_id": "dj-two", "artist": "Friend", "title": "Other record", "status": "confirmed"}]})
        write_json(source / "data/workspace/dj-one/purchases.json", {"purchases": [
            {"artist": "C", "title": "D", "status": "ordered", "invoice": "private"},
            {"artist": "E", "title": "F", "status": "cancelled"}]})
        result = cue_crate_snapshot(source, "DJ One")
        self.assertEqual([x["status"] for x in result["items"]], ["owned", "ordered"])
        self.assertNotIn("private", json.dumps(result))
        with self.assertRaises(ValueError):
            cue_crate_snapshot(source, "not-an-owner")

    def test_export_whitelist_and_no_overwrite(self):
        write_json(self.root / "unrelated-token.json", {"private": "do not copy"})
        note = Path(self.temp.name) / "notes.md"
        note.write_text("Historical audition notes", encoding="utf-8")
        output = Path(self.temp.name) / "handoff.zip"
        export_handoff(self.root, output, [note])
        with zipfile.ZipFile(output) as bundle:
            self.assertEqual(set(bundle.namelist()), {"brief.json", "collection.json", "feedback.json", "HANDOFF.txt", "context/notes.md"})
        with self.assertRaises(FileExistsError):
            export_handoff(self.root, output)
        with self.assertRaises(ValueError):
            export_handoff(self.root, Path(self.temp.name) / "other.zip", [self.root / "unrelated-token.json"])

    def test_symlinked_workspace_file_refused(self):
        path = self.root / "collection.json"
        saved = self.root / "saved.json"
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises(ValueError):
            load_workspace(self.root)


class EngineTests(WorkspaceFixture, unittest.TestCase):
    def run_search(self, *replies, budget=100):
        client = FakeClient(replies, budget)
        return search(self.root, client), client

    def test_complete_revalidated_query_and_offline_feedback(self):
        state, client = self.run_search(inventory(raw_listing()), raw_release(), raw_listing())
        self.assertEqual(state["status"], "complete_bounded_search")
        self.assertEqual(client.calls, 3)
        self.assertEqual(client.requests[0][1]["q"], "Example Artist Pulse")
        self.assertIsNone(client.requests[-1][1])  # no implicit currency conversion
        directory = self.root / "sessions" / state["session_id"]
        self.assertEqual(read_json(directory / "results.json")["results"][0]["status"], "candidate")
        add_feedback(self.root, "pulse", "dislike", "Too smooth")
        with patch("record_research.discogs.DiscogsClient.get", side_effect=AssertionError("offline")):
            render_report(self.root)
        self.assertEqual(read_json(directory / "results.json")["results"][0]["status"], "excluded")

    def test_page_cap_honestly_truncates(self):
        state, _ = self.run_search(inventory(pages=5), inventory(pages=5))
        self.assertTrue(state["jobs"][0]["truncated"])
        self.assertEqual(state["jobs"][0]["scanned_pages"], 2)

    def test_irrelevant_artist_not_enriched(self):
        raw = raw_listing()
        raw["release"]["artist"] = "Another Example Artist"
        state, client = self.run_search(inventory(raw))
        self.assertEqual(client.calls, 1)
        rows = read_json(self.root / "sessions" / state["session_id"] / "results.json")["results"]
        self.assertIn("artist_mismatch", rows[0]["excluded_reasons"])

    def test_pause_resume_skips_completed_calls_preserves_timestamp(self):
        state, _ = self.run_search(inventory(raw_listing()), raw_release(), budget=2)
        self.assertEqual(state["status"], "paused")
        captured = state["releases"]["20"]["observed_at"]
        client = FakeClient([raw_listing()])
        resumed = search(self.root, client, resume=state["session_id"])
        self.assertEqual(resumed["status"], "complete_bounded_search")
        self.assertEqual(client.requests[0][0], "/marketplace/listings/10")
        self.assertEqual(resumed["releases"]["20"]["observed_at"], captured)
        export = Path(self.temp.name) / "session.zip"
        export_handoff(self.root, export)
        with zipfile.ZipFile(export) as bundle:
            self.assertIn("sessions/" + state["session_id"] + "/state.json", bundle.namelist())

    def test_resume_rejects_changed_inputs(self):
        state, _ = self.run_search(inventory())
        document = read_json(self.root / "brief.json")
        document["goal"] = "Changed goal"
        write_json(self.root / "brief.json", document)
        client = FakeClient([])
        with self.assertRaises(ValueError):
            search(self.root, client, resume=state["session_id"])
        self.assertEqual(client.calls, 0)

    def test_rate_limit_checkpoints_unfinished_page(self):
        state, _ = self.run_search(BudgetReached("Rate limited"))
        self.assertEqual(state["status"], "paused")
        self.assertEqual(load_state(self.root)["jobs"][0]["next_page"], 1)

    def test_failed_inventory_is_partial_not_unavailable(self):
        state, _ = self.run_search(ResearchError("HTTP 503"))
        self.assertEqual(state["status"], "partial")
        self.assertFalse(state["jobs"][0]["done"])

    def test_changed_listing_and_currency_require_review_or_exclusion(self):
        fresh = raw_listing(price={"value": 10, "currency": "USD"})
        state, _ = self.run_search(inventory(raw_listing()), raw_release(), fresh)
        result = read_json(self.root / "sessions" / state["session_id"] / "results.json")["results"][0]
        self.assertIn("currency_mismatch_no_conversion", result["excluded_reasons"])

    def test_failed_listing_cannot_be_candidate(self):
        state, _ = self.run_search(inventory(raw_listing()), raw_release(), ResearchError("HTTP 404"))
        result = read_json(self.root / "sessions" / state["session_id"] / "results.json")["results"][0]
        self.assertEqual(result["status"], "review")
        self.assertIn("listing_not_revalidated", result["review_reasons"])

    def test_invalid_inventory_shape_is_saved_error(self):
        state, _ = self.run_search({"pagination": {"pages": "one"}, "listings": []})
        self.assertEqual(state["status"], "partial")

    def test_listing_seller_is_revalidated(self):
        state, _ = self.run_search(inventory(raw_listing()), raw_release(), raw_listing(seller={"username": "other-seller"}))
        self.assertEqual(state["status"], "partial")
        self.assertFalse(state["rows"]["pulse:10"].get("verified_at"))

    def test_release_identity_is_checked(self):
        state, _ = self.run_search(inventory(raw_listing()), raw_release(id=99))
        self.assertEqual(state["status"], "partial")
        self.assertNotIn("20", state["releases"])

    def test_resume_remembers_explicit_seller_override(self):
        client = FakeClient([inventory()], budget=1)
        state = search(self.root, client, sellers=["other-seller"])
        resumed = search(self.root, FakeClient([]), resume=state["session_id"])
        self.assertEqual(resumed["jobs"][0]["seller"], "other-seller")


class TransportTests(unittest.TestCase):
    def test_get_only_allowlist_and_token_not_in_url(self):
        observed = []

        def opener(request, timeout):
            observed.append(request)
            return io.BytesIO(b'{"ok": true}')

        client = DiscogsClient("test-credential", max_requests=1, opener=opener)
        self.assertTrue(client.get("/releases/20")["ok"])
        self.assertEqual(observed[0].method, "GET")
        self.assertNotIn("test-credential", observed[0].full_url)
        with self.assertRaises(BudgetReached):
            client.get("/releases/20")
        with self.assertRaises(ResearchError):
            client.get("/marketplace/orders")
        with self.assertRaises(ResearchError):
            client.get("https://example.com/")
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com"))

    def test_errors_withhold_sensitive_provider_bodies(self):
        for failure, expected in [(HTTPError("https://api.discogs.com", 403, "private-body", {}, io.BytesIO(b"private-body")), ResearchError),
                                  (HTTPError("https://api.discogs.com", 429, "private-body", {}, None), BudgetReached),
                                  (URLError("private-body"), ResearchError)]:
            def opener(*args, **kwargs):
                raise failure
            client = DiscogsClient("test-credential", opener=opener)
            with self.assertRaises(expected) as caught:
                client.get("/releases/20")
            self.assertNotIn("private-body", str(caught.exception))
            self.assertNotIn("test-credential", str(caught.exception))

    def test_no_credential_lookup_for_offline_commands(self):
        with tempfile.TemporaryDirectory() as folder, patch("record_research.__main__.read_token", side_effect=AssertionError("offline")), patch("sys.stdout", new_callable=io.StringIO):
            root = Path(folder) / "research"
            self.assertEqual(main(["init", "--workspace", str(root)]), 0)
            self.assertEqual(main(["validate", "--workspace", str(root)]), 0)
            self.assertEqual(main(["search", "--workspace", str(root), "--seller", "example-seller", "--plan"]), 0)


if __name__ == "__main__":
    unittest.main()
