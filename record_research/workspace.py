"""Private workspaces, safe checkpoints, local collection adapters and handoff export."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

from .core import DECISIONS, identifier, normalise, validate_brief, validate_collection


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_json(path):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("Refusing a symlinked workspace file")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise ValueError("Cannot read valid JSON from " + str(path)) from None


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        name = handle.name
        try:
            os.chmod(name, 0o600)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            os.unlink(name)
            raise
    try:
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_text(path, value):
    # Same atomic path as checkpoints, without reimplementing credential/file handling.
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            name = handle.name
            os.chmod(name, 0o600)
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


@contextmanager
def workspace_lock(root):
    """Advisory macOS/Linux lock, automatically released even after a process exits."""
    import fcntl
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = root / ".research.lock"
    if lock_path.is_symlink():
        raise ValueError("Refusing a symlinked workspace lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another research command is using this workspace") from None
        yield
    finally:
        os.close(fd)


def init_workspace(root, brief=None):
    root = Path(root)
    # An existing workspace is never reset by init.
    if any((root / p).exists() for p in ("brief.json", "collection.json", "feedback.json", "sessions")):
        raise ValueError("Workspace already contains research files; init will not overwrite them")
    if brief is None:
        brief = read_json(Path(__file__).parent / "examples" / "brief.example.json")
    brief = validate_brief(brief)
    write_json(root / "brief.json", brief)
    write_json(root / "collection.json", {"schema_version": 1, "captured_at": now(), "source": "empty; not proof of no ownership", "items": []})
    write_json(root / "feedback.json", {"schema_version": 1, "events": []})


def load_workspace(root):
    root = Path(root)
    brief = validate_brief(read_json(root / "brief.json"))
    collection = validate_collection(read_json(root / "collection.json"))
    feedback = read_json(root / "feedback.json")
    if not isinstance(feedback, dict) or feedback.get("schema_version") != 1 or not isinstance(feedback.get("events"), list):
        raise ValueError("feedback must have schema_version 1 and an events list")
    for event in feedback["events"]:
        if not isinstance(event, dict) or event.get("decision") not in DECISIONS:
            raise ValueError("Invalid saved feedback decision")
        identifier(event.get("target_id"))
        for key in ("release_id", "listing_id"):
            value = event.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
                raise ValueError("Saved feedback provider IDs must be positive integers")
        if not isinstance(event.get("note", ""), str):
            raise ValueError("Saved feedback note must be text")
        if event["decision"] == "confirm-version" and not event.get("release_id"):
            raise ValueError("Version confirmation needs a release_id")
    return brief, collection, feedback["events"]


def add_feedback(root, target_id, decision, note="", release_id=None, listing_id=None):
    brief, _, _ = load_workspace(root)
    if target_id not in {t["id"] for t in brief["targets"]} or decision not in DECISIONS:
        raise ValueError("Choose an existing target ID and supported feedback decision")
    if decision == "confirm-version" and not release_id:
        raise ValueError("confirm-version requires --release-id")
    for value in (release_id, listing_id):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError("Provider IDs must be positive integers")
    path = Path(root) / "feedback.json"
    data = read_json(path)
    data["events"].append({"target_id": target_id, "decision": decision, "note": note,
                           "release_id": release_id, "listing_id": listing_id, "at": now(), "source": "explicit_local_feedback"})
    write_json(path, data)


def cue_crate_snapshot(root, owner):
    """Read local JSON only. No import of Cue Crate, server, credentials or provider calls."""
    root = Path(root)
    names = {normalise(owner)}
    owner_id = None
    for filename, field in (("profiles.local.json", "profiles"), ("people.local.json", "people")):
        path = root / "config" / filename
        if path.exists():
            for key, profile in read_json(path).get(field, {}).items():
                if normalise(key) in names or normalise(profile.get("display_name")) in names:
                    owner_id = key
                    names.update({normalise(key), normalise(profile.get("display_name"))})
    catalog = read_json(root / "data" / "library" / "catalog.json")
    records = [r for r in catalog.get("records", []) if normalise(r.get("owner_id")) in names or normalise(r.get("owner")) in names]
    if not records and owner_id is None:
        raise ValueError("Owner not found in the supplied Cue Crate catalog/configuration")
    owner_id = owner_id or records[0].get("owner_id") or owner.lower()
    identifier(owner_id)
    items = []
    for record in records:
        items.append({"artist": record.get("artist", ""), "title": record.get("title", ""),
                      "owner": record.get("owner", owner), "release_id": record.get("discogs_release_id"),
                      "master_id": record.get("discogs_master_id") or record.get("master_id"),
                      "tracks": [t["title"] for t in record.get("tracklist", []) if t.get("title")],
                      "status": "owned" if record.get("status") == "confirmed" else "possibly_owned",
                      "source": "cue_crate_catalog"})
    workspace = root / "data" / "workspace" / owner_id
    for filename, field, status in (("owned-overrides.json", "records", "owned"), ("purchases.json", "purchases", "ordered")):
        path = workspace / filename
        if path.exists():
            for item in read_json(path).get(field, []):
                if filename == "purchases.json" and item.get("status") not in {"ordered", "received", "owned"}:
                    continue
                items.append({"artist": item.get("artist", ""), "title": item.get("title", ""), "owner": owner,
                              "release_id": item.get("release_id"), "tracks": [],
                              "status": "owned" if item.get("status") in {"received", "owned"} else status,
                              "source": filename})
    return validate_collection({"schema_version": 1, "captured_at": now(), "catalog_updated_at": catalog.get("updated_at"),
                                "source": "local Cue Crate snapshot; refresh the application collection separately", "items": items})


def session_dir(root, session_id):
    directory = Path(root) / "sessions" / identifier(session_id)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("Refusing a symlinked session directory")
    return directory


def latest_session(root):
    path = Path(root) / "latest.json"
    if not path.exists():
        raise ValueError("No session yet; run search first")
    manifest = read_json(path)
    return identifier(manifest.get("session_id") if isinstance(manifest, dict) else None)


def export_handoff(root, output, context=()):
    """Export only explicitly allowed structured files, never a recursive directory copy."""
    root, output = Path(root), Path(output)
    brief, collection, events = load_workspace(root)
    files = {"brief.json": brief, "collection.json": collection, "feedback.json": {"schema_version": 1, "events": events}}
    notes = {}
    for path in map(Path, context):
        if path.suffix.lower() != ".md" or path.is_symlink() or not path.is_file():
            raise ValueError("Handoff context must be explicitly selected regular Markdown files")
        if path.name in notes:
            raise ValueError("Handoff context filenames must be unique")
        notes[path.name] = path.read_text(encoding="utf-8")
    if (root / "latest.json").exists():
        sid = latest_session(root)
        state = read_json(session_dir(root, sid) / "state.json")
        files["sessions/" + sid + "/state.json"] = state
        files["latest.json"] = {"session_id": sid}
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle, zipfile.ZipFile(handle, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, value in files.items():
            bundle.writestr(name, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        for name, content in notes.items():
            bundle.writestr("context/" + name, content)
        bundle.writestr("HANDOFF.txt", "PRIVATE COLLECTION / TASTE DATA. Share deliberately. Credential stores and photos are not copied.\n"
                        "Review any explicitly included Markdown context for private information before sharing.\n"
                        "Use the record_research module from the same Cue Crate source checkout (Python 3.12+, macOS/Linux).\n"
                        "Read record_research/AGENTS.md and record_research/README.md first.\n"
                        "Extract this bundle to an ignored private workspace. Validate, then render the saved session offline.\n"
                        "Configure credentials locally only if a fresh live search is requested.\n"
                        "Old prices and stock are historical. Candidate/liked is not purchase permission.\n")
