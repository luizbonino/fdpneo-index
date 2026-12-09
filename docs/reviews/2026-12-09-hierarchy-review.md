# Review of indexes of indexes, 2026-12-09

An independent review (Fable 5.2) of the code at `6cb30f8` (TASKS 16.3 to
16.8). Findings 1 to 8 and the migration downgrade were fixed in the commit
that adds this file, each with a regression test; 9 to 11 are deferred.

| # | Finding | Resolution |
|---|---|---|
| 1 | An FDP whose root mentions an index was reclassified as that index | `describe(exact=True)` for entries not registered as indexes; the fallback only for documents that describe no FDP. Test: an FDP naming its index stays an FDP |
| 2 | *Directory only* and rejection of a copied FDP were undone by the next read | Copies are stored only for accepted entries with harvest on. Tests: directory only, rejected |
| 3 | A ping claimed a copied entry as accepted, skipping manual approval | A claim by ping meets the approval policy; an administrator's registration keeps it accepted. Test under manual approval |
| 4 | `prov:wasDerivedFrom` the child's record stayed after a takeover | Cleared when the index reads the FDP itself, and not emitted for entries read here. Test |
| 5 | One short or empty child directory deleted entries and admin decisions | Released after three readings in a row without it (`index_membership.missed`, migration 0026); rejected entries stay. Tests |
| 6 | A child rejected while its description was read was re-materialised | Acceptance re-read under a lock in the sync transaction. Test |
| 7 | A child could take FDPs over with a future `fetchedAt` | Clamped to now; a holder without a date keeps the FDP. Test with two children |
| 8 | Unvalidated child input (long IRIs, its own IRI in `indexedVia`) could wedge the harvest | IRIs, directory, feed, `indexedVia`, records and sources checked; paths deduplicated. Test |
| — | Migration 0025's downgrade left index and copied entries behind | Removed in the downgrade, with their events. Test on PostgreSQL with data |
| — | Unused full-table query in `_store_copies` | Removed |

## Deferred, then fixed in the hardening pass (2026-12-09)

| # | Finding | Resolution |
|---|---|---|
| 9 | Switching *harvest directly* ran the harvest inside the request | The child's harvest is scheduled; the request answers at once |
| 10 | Records under an index entry carried no `fdp-o:indexedVia`; the tree admitted one level more than members; cycle detection was silently off without `FDPINDEX_PUBLIC_URL` | A child's own records name it in `fdp-o:indexedVia`; the tree counts from the child as members do; a warning is logged at start-up and at a child's harvest. Tests |
| 11 | The feed's first page could be on another host; a 500-record page could exceed the body cap on every run | The feed is read only on the child's own site (scheme, host and port), its pages too; a page too large is asked again at half the size, down to 25. Tests |

The tests the review named are written: a feed read over runs with a 429,
a complete full read removing copies and a failed one keeping them,
deleting a child, the depth limit of members and of the tree below.
