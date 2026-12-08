# Record research

A distinct, server-independent module for finding records and checking seller stock.
It is part of Cue Crate's repository, not a separate repository or an installed agent
skill. It uses only Python's standard library (Python 3.12+, macOS/Linux).

Start agent handoffs with [AGENTS.md](AGENTS.md). The broader musical method is in
[the discovery workflow](../docs/discovery-workflow.md).

## Two loops, not an automatic buying agent

1. **Discovery:** a listener or agent uses reference tracks and feedback to propose a
   small audition set. Record why a track fits and its role in the set. This module
   stores that brief; it does not infer musical similarity from audio or generate
   recommendations automatically.
2. **Purchasing research:** check specified targets against selected sellers, inspect
   actual track lists, ratings **and vote counts**, ownership, price and condition.
   Keep uncertain matches in review and show exclusions with reasons.

All provider calls are GET-only. There is no cart, checkout, Wantlist, collection-write
or playlist-publishing operation. A like is not purchase permission.

## Start offline

Run from the Cue Crate repository root; no running web server is needed:

```bash
python3 -m record_research init --workspace data/record-research/my-hunt
python3 -m record_research validate --workspace data/record-research/my-hunt
```

Edit `brief.json` inside that private workspace. The starter artist and song are
fictional; replace them. Add real sellers under `shopping.sellers`. Targets must have
stable IDs so feedback remains attached to the same recording. Create a new target ID
if the intended song changes.

- `lanes`: open-ended musical directions, reference tracks, negative references and
  their provenance. Separate user-confirmed preferences from hypotheses.
- `targets`: artist, title, optional exact version, explicit artist/track aliases,
  rationale and role. `search_query` optionally overrides the inventory query when an
  album title or alias is a better search term.
- `shopping`: native currency, price ceiling, media grade, formats, rating preference,
  sparse-vote threshold, sellers, destination and unofficial-release policy.
- `limits`: pages per query, page size, total requests per run and release-detail
  requests per run. Listing rechecks also consume the total request budget.

See [the brief example](examples/brief.example.json). An empty target list is valid
while planning, but cannot run a search. Destination is descriptive context for the
researcher, **not an automatic shipping-cost calculator**. Years/style lanes are
musical guidance, not hard filters on reissue dates.

## Optional collection connection

The generic [collection format](examples/collection.example.json) needs no Cue Crate
account. Distinguish `owned`, `ordered` and `possibly_owned`; an MP3 or a reference
from a friend's set does not establish physical ownership.

```bash
python3 -m record_research snapshot --workspace data/record-research/my-hunt \
  --collection-file /path/to/private-collection.json
```

Or take a **local, read-only snapshot** from Cue Crate:

```bash
python3 -m record_research snapshot --workspace data/record-research/my-hunt \
  --cue-crate-root . --owner dj-one
```

This imports only that owner's catalog, ownership overrides and ordered/received
records. It does not import provider credentials or refresh Discogs. An existing stale
catalog remains stale; check the snapshot's timestamps. It does not silently include
a collaborator. For collective ownership, deliberately prepare a combined collection
file. Exact release/artist-and-album ownership excludes a duplicate; master-family or
same-track coverage on another record requests review because versions can differ.

## Plan, search, resume

```bash
python3 -m record_research search --workspace data/record-research/my-hunt --plan
python3 -m record_research search --workspace data/record-research/my-hunt \
  --token-file /path/to/private-token-file
```

Only `search` without `--plan` reads credentials or contacts Discogs. Credential order:

1. Explicit `--token-file` (file contents, never token text in an argument).
2. `DISCOGS_TOKEN` environment variable.
3. `$XDG_CONFIG_HOME/record-research/discogs-token`, defaulting to
   `~/.config/record-research/discogs-token`.
4. On macOS, Keychain service `record-research.discogs-token`.

With `--cue-crate-owner dj-one`, Cue Crate's per-profile and generic config token
files and Keychain services are also checked before the generic research stores.
Use the **profile ID**, not a display name. See [credential setup](../docs/credentials.md).
The module does not copy/store a token in the workspace or handoff.

The search performs bounded seller-inventory queries, then release-detail and listing
GETs. Inventory `q` behavior was observed in this project; do not assume every server
filter is supported or that it finds every matching title. Artist, format, condition,
native currency and price are checked locally. Unrelated artists/compilation matches
are excluded; add aliases deliberately rather than use fuzzy substring matching.
See the [Discogs developer reference](https://www.discogs.com/developers/) for provider
policies; the module is not an official Discogs client.

Requests are spaced by at least 1.3 seconds. A local budget or HTTP 429 pauses the
session, saves a report/checkpoint, and prints its ID. It does not retry in a loop.
Wait after a rate limit, then deliberately permit another bounded run:

```bash
python3 -m record_research search --workspace data/record-research/my-hunt \
  --resume hunt-SESSION_ID --token-file /path/to/private-token-file
```

Exit code `2` means paused/partial, `1` means error, `0` means completed command.
Resume keeps already captured metadata and its original timestamps; it is **not a
fresh stock refresh**. Start a new search to recheck today's availability. Changing
the brief or ownership snapshot requires a new search to avoid mixing inputs.

## Feedback and reports

```bash
python3 -m record_research feedback --workspace data/record-research/my-hunt \
  --target a-stable-target-id --decision like --note "The bass and drum texture fit"
python3 -m record_research feedback --workspace data/record-research/my-hunt \
  --target a-stable-target-id --decision confirm-version --release-id 123 \
  --note "Checked the track listing and listened to this pressing's mix"
python3 -m record_research report --workspace data/record-research/my-hunt
```

Other decisions: `dislike`, `maybe`, `skip`, `owned`, `possibly-owned`. Optional
`--release-id` and `--listing-id` scope feedback. Version confirmation requires a
release ID and does not override an absent track, low grade, price or ownership.
Feedback is append-only; latest applicable taste/ownership feedback wins. Reports
apply current local feedback/collection without a provider call. If the brief changed,
start a new search; old sessions remain saved.

Every session writes `state.json`, `results.json` and `report.md`. Reports show bounded
coverage, candidates, review cases and exclusions. Metadata passing the brief is not
an endorsement of the music. Sparse votes warn rather than automatically exclude;
below-preference release ratings need review unless the target contains an explicit
`rating_exception_reason` and the desired track is present. No per-track rating is
invented. Unknown versions and missing listings are not silently approved.

Shipping/tax, free-shipping thresholds, original recording dates, audio similarity,
BPM/key, and whether a seller's grade is accurate are **not verified** here. Research
those separately, and recheck any listing before buying.

## Private storage and portable handoff

```text
my-hunt/
├── brief.json           # taste, target versions and shopping context
├── collection.json      # dated ownership snapshot
├── feedback.json        # explicit local decisions/reasons
├── latest.json
└── sessions/<id>/       # durable checkpoint + derived results/report
```

Keep workspaces under ignored `data/`, never among public source examples. New files
are owner-readable/writable only; this is not encryption or multi-user authentication.
Commands take an advisory local lock and replace JSON atomically. Do not edit the
workspace simultaneously in an external editor while a command runs.

```bash
python3 -m record_research handoff --workspace data/record-research/my-hunt \
  --output data/exports/my-hunt-handoff.zip \
  --context /path/to/private-research-notes.md
```

The ZIP includes only the validated brief, collection, feedback, latest checkpoint
and explicitly selected Markdown notes; it never recursively copies the workspace.
It will not overwrite an existing ZIP. Review context notes before sharing: they may
contain personal information. Source code is **not** bundled. Give the next agent the
same source checkout plus the private ZIP, extract into ignored data, then run
`validate` and (if a session exists) `report` offline. Read the included `HANDOFF.txt`.
Historical notes/stock are evidence, not current availability or new permission.

## Boundaries and future integration

- `core.py`: provider-neutral brief validation, exact/alias matching, ownership and
  explainable candidate classification.
- `discogs.py`: credentials and allowlisted, budgeted GET requests; redirects blocked.
- `workspace.py`: private local storage, Cue Crate snapshot adapter and handoff export.
- `engine.py`: targeted queries, checkpoints and offline reports.
- `__main__.py`: standalone CLI.

This first version has no Scout UI integration, recommendation model, arbitrary
database discovery search or basket optimizer. Those can build on these contracts
without putting personal preferences in code. Existing `scan-seller`/Scout workflows
remain separate; this module does not automatically load their caches or modify them.
