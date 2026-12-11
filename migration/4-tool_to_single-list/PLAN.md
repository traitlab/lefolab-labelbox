# Migrate the legacy 4-tool BCI projects into single-list `Planta` projects

Moves every data row — with its label and its issues — from a
4-tool-ontology project into a single-list segmentation project. Unlike
`../done_to_2024_bci` (which converts masks to boxes for the bbox project), this
migration keeps masks as masks: source and target use the same
`raster-segmentation` tool kind, only the ontology differs.

Re-runnable: a fully migrated row (labelled, out of the initial queue) is skipped;
a half-done one (batched but unlabelled, or labelled but not moved) is finished.

## Scope

Two source projects, each with its own target, so the script takes `--source`,
`--target` and `--queue` (the target task every row lands in) and runs once per
pair. No project or queue id is hardcoded.

| source | rows |
|---|---|
| `2024_BCI_northeast_old` | 736 |
| `2024_BCI_plots_old` | 465 |

Both use ontology `BCI close-up photo segmentation (espanol)`
(`cm4c8gpi401at07wt4bge4p7z`): four raster-segmentation tools `Arbol`,
`Trepadora`, `Otra planta` (each with a `Taxon` checklist) and `No una planta`
(free-text `Type`).

Targets use `BCI close-up photo segmentation - single list (espanol)`
(`cm9fy6wm00xis073obwoa5228`): one `Planta` raster-segmentation tool with a
single `Taxón` checklist (1920 GBIF-id options). The ontology is re-read from
whatever `--target` is given, so a target on a different ontology still works as
long as it has a `Planta` tool with a `Taxón` classification.

## Decisions (locked)

- **No rows are created.** The data rows already live in their
  `2024_bci_<mission>` datasets and are not in the target project yet, so the
  same rows are batched into the target. Nothing is re-uploaded and no URL is
  rewritten (they still point at the legacy Arbutus; that is a separate
  concern — see `../update_labelbox_links.py`).
- **The source projects are left untouched** — this is a copy, not a move. The
  old projects stay as an archive and the migration can be re-run against them.
- **One label per row.** The sources are consensus projects
  (`consensus_expected_label_count: 2`), so 746 rows carry two labels. The kept
  label is, in order: `project_details.selected_label_id` (the winning label) →
  the label by `LABELBOX_PREFERRED_LABELER` → the only label that has
  annotations → the only label with a taxon (species, genus or family) on a
  plant mask; if several, the one with the most plant objects (most recent on
  a tie) → the most recent label. Only 145
  rows actually have a `selected_label_id`, all in `northeast_old`;
  `plots_old` has none, so the fallbacks carry most of the work.

  The export only carries `selected_label_id` when a winner was picked by hand.
  The trophy the UI shows by default (on the first submitted label) is not
  exported, so it cannot be followed.
- **Objects.** `Arbol` / `Trepadora` / `Otra planta` all become `Planta`, mask
  unchanged. `No una planta` objects are dropped; if one carries a free-text
  note it is flagged in the report (none currently do).
- **Species.** Resolved against the target `Taxón` options by GBIF id, then
  through `TAXON_REMAP` (fixed old → new GBIF ids), then by option label — a handful of taxa kept their name but changed GBIF id upstream.
  A taxon that resolves neither way is **never dropped silently**: every
  occurrence is listed (taxon, picture, data row, feature) in the dry run and in
  `unresolved_taxa` of the preview, and `--apply` refuses to write anything
  while any remain. Fix them in the source label (or add the taxon to the target
  list), then re-run.
- **Queues.** Every row goes to the single task given by `--queue` (for the
  plots test: `Revisión de old ontology`). The source task is not mapped to an
  equivalent target task; it is only reported in the dry run. A ground-truth import
  marks a row as labelled, which is what makes it movable. The exception is a
  row left with no mask: it gets no label, and Labelbox **silently ignores**
  moving an unlabelled row out of `Initial labeling task`, so it stays there
  (logged as a warning), to be labelled again. `plots_old` has one such row
  (`DJI_20241217104644_0014_V_1978zoom.JPG`: both source labels are empty).
- **Issues.** Every open issue on a migrated row is recreated (all 114 in
  `plots_old` are `Open`; a non-open one, like the one `Resolved` issue in
  `northeast_old`, is not migrated and is counted in the dry run), with content, position and **category** unchanged, attached to the
  **imported target label**. Categories are matched by name and must exist in
  the target project, otherwise `--apply` refuses to start. Labelbox stamps the
  API key owner as the author; the original author cannot be set, so the
  content is prefixed with `[author email, YYYY-MM-DD]`.
- **Original labeler.** An imported label likewise gets the API key owner and
  the import time. The kept source label's `created_by` and `created_at` are
  written as data row metadata `original_labeler` (`cmxgyrmad0bly07zqg5tye5cd`)
  and `original_datetime` (`cmxgys6r20bci0715acja0tc0`) on every row that gets a
  label. Metadata lives on the data row, so it shows in every project using it.

## Numbers from the last full dry run (both sources)

`plots_old` → `2024_BCI_plots (Copy)` (dry run 2026-10-29): 465 rows, 534 masks
over 464 rows, 1 row with no mask. Species: 508 answers resolved by GBIF id, 2 by
option label (`Spondias mombin`), 24 objects with no species in the source.

The first dry runs flagged 6 unresolved taxa across both sources. Resolved on
2026-10-29: `Tetrapterys tinifolia` (7386810) and `Paullinia fibrigera`
(7264792) were added to the target ontology, and `TAXON_REMAP` in the script
maps the renamed / merged ones:

| old taxon | target taxon |
|---|---|
| `2944742 Platymiscium pinnatum` | `2944735 Platymiscium dimorphandrum` (same code `PLA1PI-PLAP`) |
| `3152226 Pochota quinata` | `9158473 Pochota fendleri` (same code `POCHQU-BOMQ`) |
| `2514 Hippocrateaceae` | `6715 Celastraceae` |

Both sources now dry-run with 0 unresolved taxa. Resolution is always against
the target project's ontology on Labelbox, not `projects/2024_bci/labelbox_list.csv`.

Issues: 114 on 105 rows, all `Open`; 15 `especie desconocida`, 9 `otro asunto`,
90 uncategorised. 19 of them sit on the consensus label that was *not* kept;
they move to the kept (imported) label.

Earlier full dry run of both sources (2026-07-28): 1201 rows, 1657 masks,
`northeast_old` 736 rows / 1124 masks.

## Verified in rehearsal (2026-10-29, `2024_BCI_plots (Copy)`)

Five `plots_old` rows driven through the apply functions (batch → label import →
queue move → issues): a categorised issue, an issue on the non-kept label, a row
with two issues, the no-mask row, and a `Spondias` row.

- the 4 rows with masks landed `IN_REVIEW` in `Revisión de old ontology`; the
  no-mask row stayed `TO_LABEL` in `Initial labeling task` (the move was
  silently ignored — hence the warning in the script);
- species as in the source, including `Spondias` resolved by label;
- 4/4 issues recreated with the same position, the category mapped by name
  (`otro asunto`), and `labelId` = the imported label.

The earlier rehearsal created issues **without** a `labelId` or category; this
was the part that did not work.

## Earlier rehearsal (2026-07-28, test copy)

Four rows carrying open issues, driven through batch → label import → queue move
→ issue recreation:

- masks are **pixel-identical** to the source (IoU 1.000000 on all 5, same
  4000×3000 shape, same foreground pixel counts);
- species match, including a taxon resolved by option label (`Tabebuia`, whose
  GBIF id is absent from the target list);
- all 4 rows landed `IN_REVIEW` in `Control de calidad`;
- 10 open issues recreated, matching the per-row source counts, none detached.

A mask costs ~1.3 s (0.9 s fetch + 0.4 s upload), so the 1657 masks take roughly
36 min sequentially; the rest of a chunk's time is label-import polling.

## API notes worth keeping

- **Import by feature schema id, not by name.** The import API resolves a nested
  classification by its *instructions* (`Seleccionar taxón de planta`), not by its
  `name` (`Taxón`) — passing the name fails with `Ontology object: 'Planta' does
  not have nested object: 'Taxón'`. Feature schema ids avoid the mismatch and any
  later renaming.
- **Masks round-trip as PNGs.** A source mask is a white-on-black grayscale PNG
  per annotation, fetched with the API key, re-hosted with `client.upload_data`,
  and referenced as `mask.instanceURI` with `colorRGB: [255, 255, 255]`. No
  conversion to RGB is needed.
- **Issues have no SDK support.** Reading uses `project.export_issues()` (a JSON
  document, not CSV). Creating uses the undocumented
  `createIssue(data: CreateIssueInput!)` mutation —
  `{content!, projectId!, dataRowId, labelId, position, categoryId, type}`.
  Pass the *target* label id (read back from a target export after the import)
  and the *target* category id; the export only gives `categoryName` (its
  `categoryId` is null). Categories are listed with
  `project(where: {id}) { issueCategories { id name } }`.
  **An unknown `dataRowId` is silently dropped**, producing an issue attached to
  nothing that never appears in the UI, so the script verifies that the created
  issue came back with a `dataRowId`.
- `Batch.delete_labels()` then `Batch.delete()` resets a rehearsal target;
  `project.data_row_count` stays stale afterwards, so verify with an export.

## Pipeline (per run)

```
1. Live-export the source project (project_details + label_details).
   -> verify: row counts match the queue totals
2. Export the target project to collect rows already migrated.
   -> verify: skipped count logged (empty target has no result stream)
3. Per row (all rows, even with --limit): select the label, map objects ->
   Planta + Taxón.
   -> verify: dry run logs selection reasons, species resolution, and every
      unresolved taxon with its picture; plan written to preview_<ts>.json
4. Read the source issues; check their categories exist in the target.
   -> verify: issue counts by status and category logged
5. Stop if any taxon is unresolved or a category is missing (nothing written).
6. Batch the rows into the target project (chunks of 100).
7. Fetch + re-host each mask, import the annotations as ground truth.
8. Move the rows that have a mask to the --queue task.
9. Recreate the issues on the migrated rows, on the imported label.
   -> verify: rows appear in the queue with their masks and issues; re-running
      now skips them
```

Steps 5–9 run only with `--apply`; the default stops after step 4.

## Usage

One source into one target per run — no project id lives in the code, and each
source has its own target, so run it once per pair.

```bash
SRC=cm7axzuax0lat07vw4o2va3zk     # 2024_BCI_plots_old
DST=cmvtm67b600uf07zf6qxl2n4b     # 2024_BCI_plots (Copy) — test target
QUEUE=384ebb44-23f0-4145-8179-f473c7bcf9f3   # its 'Revisión de old ontology'

# dry run: plan + report, writes preview_<timestamp>.json, touches nothing
python migration/old_to_2024_bci_old/migrate_old.py --source $SRC --target $DST --queue $QUEUE

# rehearse a few rows end to end (still blocked while a taxon is unresolved)
python migration/old_to_2024_bci_old/migrate_old.py --source $SRC --target $DST --queue $QUEUE --apply --limit 5

# the real thing
python migration/old_to_2024_bci_old/migrate_old.py --source $SRC --target $DST --queue $QUEUE --apply
```

For the real `2024_BCI_plots` (`cme99tjc606h4075147dfd6j6`), the
`Revisión de old ontology` task does not exist yet. Create it, then pass its id;
a wrong or filter-queue id prints the movable queues of the target.

`--no-issues` skips the issue pass. `LABELBOX_PREFERRED_LABELER` must be set in
`.env` (kept out of the code so no email is committed).

`--apply` never reads a preview — it always replans from a fresh export, so an
old `preview_*.json` is only a record to read, never an input. (This is where
this migration differs from `../done_to_2024_bci`, whose `--from-preview` exists
only because its mask→box fitting takes hours; planning here is one ~90 s export.)

## Files

- `PLAN.md` — this file.
- `migrate_old.py` — the driver (dry run by default, `--apply` to write).
- `preview_<timestamp>.json` — dry-run plan, one file per run (not committed).
