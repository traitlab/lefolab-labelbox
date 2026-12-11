"""Migrate legacy 4-tool BCI projects into single-list `Planta` projects.

One source project into one target project per run, both given on the command
line — run it once per pair, since each source has its own target.

Source projects use the 4-tool ontology (`Arbol`, `Trepadora`, `Otra planta`,
`No una planta`), targets use one `Planta` raster-segmentation tool with a
single `Taxón` checklist. Same tool kind, so masks migrate as masks — no
geometry conversion (unlike ../done_to_2024_bci, which fits boxes).

The data rows already exist in their datasets, so nothing is created: the same
rows are batched into the target project, the selected label is imported as
ground truth, and the row is moved to its task queue. Sources are left untouched.

Per row, one label is kept (sources are consensus projects with up to 2 labels):
    1. `project_details.selected_label_id` (the winning label), else
    2. the label by the preferred labeler (`LABELBOX_PREFERRED_LABELER` in .env), else
    3. the only label that has annotations, else
    4. the only label with a taxon on a plant mask; if several, the one with the
       most plant objects (most recent on a tie), else
    5. the most recent label.

Per object: the three plant tools become `Planta`, keeping the mask. Its taxon is
resolved against the target `Taxón` options by GBIF id, then through TAXON_REMAP
(taxa renamed or merged in the new list), then by option label (the GBIF id
changed upstream for a few taxa). A taxon that resolves neither way is
flagged and blocks --apply until it is fixed in the source (or added to the
target list). `No una planta` objects are dropped (their free-text note, if any,
is flagged in the report).

The kept label is imported as ground truth and the row moves to the task queue
given by --queue, whatever queue it sat in before. A row left with no mask gets
no label, and Labelbox keeps an unlabelled row in `Initial labeling task`.

Labelbox stamps the API key owner and the import time on every imported label
and issue, so the kept label's author and creation time are stored as data row
metadata (`original_labeler`, `original_datetime`), and each issue's content is
prefixed with `[author, date]`.

Every open issue on a migrated row is recreated on the target row with its content,
position and category, attached to the imported label. Non-open issues are not migrated.

Dry run by default: exports, plans, and writes a preview JSON without touching
Labelbox. Pass --apply to batch the rows, import the labels, move the queues, and
recreate the issues. Re-runnable: a fully migrated row is skipped, a half-done one is finished.

Usage (run from repo root, in the labelbox conda env):
    python migration/old_to_2024_bci_old/migrate_old.py --source <id> --target <id> --queue <id>
    python migration/old_to_2024_bci_old/migrate_old.py --source <id> --target <id> --queue <id> --apply --limit 5
    python migration/old_to_2024_bci_old/migrate_old.py --source <id> --target <id> --queue <id> --apply
"""

import argparse
import json
import os
import sys
import time
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent.parent / "scripts" / "python"))

import labelbox as lb
import requests
from lbox.exceptions import LabelboxError

from _common import get_client, setup_logging

logger = setup_logging()

# --- fixed migration parameters -------------------------------------------------

PLANT_TOOLS = {"Arbol", "Trepadora", "Otra planta"}
NON_PLANT_TOOL = "No una planta"
TARGET_TOOL = "Planta"
TARGET_TAXON_CLASS = "Taxón"

# Old GBIF id -> target GBIF id, for taxa renamed or merged in the new list.
TAXON_REMAP = {
    "2944742": "2944735",  # Platymiscium pinnatum-PLA1PI-PLAP -> Platymiscium dimorphandrum-PLA1PI-PLAP
    "3152226": "9158473",  # Pochota quinata-POCHQU-BOMQ -> Pochota fendleri-POCHQU-BOMQ
    "2514": "6715",        # Hippocrateaceae -> Celastraceae
}

# Data row metadata schema ids for the kept label's author and creation time.
ORIGINAL_LABELER_FIELD = "cmxgyrmad0bly07zqg5tye5cd"   # original_labeler (string)
ORIGINAL_DATETIME_FIELD = "cmxgys6r20bci0715acja0tc0"  # original_datetime (datetime)

API_KEY = os.getenv("LABELBOX_API_KEY")
PREFERRED_LABELER = os.getenv("LABELBOX_PREFERRED_LABELER")

MASK_TIMEOUT = 120
MASK_RETRIES = 6
MASK_BACKOFF = 3
MASK_BACKOFF_CAP = 60
RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}

LB_RETRIES = 5
LB_BACKOFF = 5
LB_BACKOFF_CAP = 60
CHUNK_SIZE = 100


# --- planning (read-only) -------------------------------------------------------


def load_target_taxa(client, ontology_id):
    """Resolve the target ontology into what the import needs.

    Returns (schema, by_id, by_label): ``schema`` holds the feature schema ids of
    the `Planta` tool and its `Taxón` classification, and the two maps take a
    legacy taxon (by GBIF id, or by option label when the GBIF id changed
    upstream) to a target option.

    Annotations are imported by feature schema id rather than by name: the import
    API resolves a nested classification by its *instructions*, not its name, so
    ids sidestep that mismatch and any later renaming.
    """
    normalized = client.get_ontology(ontology_id).normalized
    tool = next((t for t in normalized["tools"] if t["name"] == TARGET_TOOL), None)
    if tool is None:
        logger.error(f"Target ontology has no '{TARGET_TOOL}' tool.")
        sys.exit(1)
    clf = next((c for c in tool.get("classifications", []) if c["name"] == TARGET_TAXON_CLASS), None)
    if clf is None:
        logger.error(f"Target tool '{TARGET_TOOL}' has no '{TARGET_TAXON_CLASS}' classification.")
        sys.exit(1)

    schema = {"tool": tool["featureSchemaId"], "taxon": clf["featureSchemaId"]}
    options = [{"label": o["label"], "schema_id": o["featureSchemaId"]} for o in clf["options"]]
    by_id = {o["value"]: opt for o, opt in zip(clf["options"], options)}
    by_label = {opt["label"]: opt for opt in options}
    return schema, by_id, by_label


def objects_of(label):
    return label.get("annotations", {}).get("objects", [])


def taxa_of(obj):
    """(value, name) of every taxon answer on a legacy object (checklist or radio)."""
    out = []
    for c in obj.get("classifications", []):
        for a in c.get("checklist_answers") or []:
            out.append((a.get("value"), a.get("name")))
        radio = c.get("radio_answer")
        if radio:
            out.append((radio.get("value"), radio.get("name")))
    return out


def text_notes(obj):
    """Free-text answers on an object, as 'name=content' (used for No una planta)."""
    out = []
    for c in obj.get("classifications", []):
        answer = c.get("text_answer")
        if answer and (answer.get("content") or "").strip():
            out.append(f"{c['name']}={answer['content'].strip()}")
    return out


def select_label(pdata):
    """Pick the one label to migrate. Returns (label, reason)."""
    labels = pdata.get("labels", [])
    if not labels:
        return None, "no label"
    if len(labels) == 1:
        return labels[0], "single label"

    selected = pdata.get("project_details", {}).get("selected_label_id")
    if selected:
        winner = next((l for l in labels if l["id"] == selected), None)
        if winner:
            return winner, "selected_label_id (winning label)"

    preferred = [l for l in labels if l.get("label_details", {}).get("created_by") == PREFERRED_LABELER]
    if preferred:
        if len(preferred) == 1:
            return preferred[0], "preferred labeler"
        return newest(preferred), "preferred labeler (most recent of several)"

    with_objects = [l for l in labels if objects_of(l)]
    if len(with_objects) == 1:
        return with_objects[0], "only label with annotations"

    with_species = [l for l in with_objects
                    if any(o["name"] in PLANT_TOOLS and taxa_of(o) for o in objects_of(l))]
    if len(with_species) == 1:
        return with_species[0], "only label with species"
    if with_species:
        most = max(plant_count(l) for l in with_species)
        biggest = [l for l in with_species if plant_count(l) == most]
        if len(biggest) == 1:
            return biggest[0], "most plant objects of labels with species"
        return newest(biggest), "most recent of labels with species (same object count)"

    return newest(with_objects or labels), "most recent"


def plant_count(label):
    return sum(1 for o in objects_of(label) if o["name"] in PLANT_TOOLS)


def newest(labels):
    return max(labels, key=lambda l: l.get("label_details", {}).get("created_at") or "")


def plan_row(row, project_id, project_name, by_id, by_label, stats):
    """Turn one exported source row into a migration record.

    Returns (record, None) or (None, reason). ``stats`` collects report counters:
    selection reasons, taxon resolution, dropped non-plant notes.
    """
    pdata = row["projects"][project_id]
    source_task = pdata.get("project_details", {}).get("task_name")

    label, reason = select_label(pdata)
    stats["selection"][reason] += 1

    data_row_id = row["data_row"]["id"]
    objects = []
    for obj in objects_of(label) if label else []:
        name = obj["name"]
        if name == NON_PLANT_TOOL:
            notes = text_notes(obj)
            stats["non_plant"]["with text note" if notes else "no text note"] += 1
            if notes:
                stats["dropped_notes"].append({
                    "data_row_id": data_row_id,
                    "global_key": row["data_row"].get("global_key"),
                    "notes": notes,
                })
            continue
        if name not in PLANT_TOOLS:
            stats["objects"][f"unknown tool '{name}' dropped"] += 1
            continue
        mask_url = (obj.get("mask") or {}).get("url")
        if not mask_url:
            stats["objects"]["plant object without mask, dropped"] += 1
            continue

        taxa = taxa_of(obj)
        resolved = []
        for value, taxon_name in taxa:
            if value in by_id:
                resolved.append(by_id[value])
                stats["taxa"]["resolved by GBIF id"] += 1
            elif TAXON_REMAP.get(value) in by_id:
                resolved.append(by_id[TAXON_REMAP[value]])
                stats["taxa"]["resolved by TAXON_REMAP"] += 1
                stats["name_resolved"][f"{value} {taxon_name} -> {by_id[TAXON_REMAP[value]]['label']}"] += 1
            elif taxon_name in by_label:
                resolved.append(by_label[taxon_name])
                stats["taxa"]["resolved by option label (GBIF id changed)"] += 1
                stats["name_resolved"][f"{value} {taxon_name}"] += 1
            else:
                stats["taxa"]["UNRESOLVED (blocks --apply)"] += 1
                stats["unresolved"].append({
                    "data_row_id": data_row_id,
                    "global_key": row["data_row"].get("global_key"),
                    "source_task": source_task,
                    "feature_id": obj["feature_id"],
                    "taxon": f"{value} {taxon_name}",
                })
        if not taxa:
            stats["taxa"]["no species in source"] += 1

        objects.append({
            "feature_id": obj["feature_id"],
            "source_tool": name,
            "mask_url": mask_url,
            "taxa": resolved,
        })

    if not objects:
        stats["no_mask"][f"from '{source_task}'"] += 1

    return {
        "data_row_id": data_row_id,
        "global_key": row["data_row"].get("global_key"),
        "source_project": project_name,
        "source_task": source_task,
        "label_id": label["id"] if label else None,
        "labeler": label["label_details"].get("created_by") if label else None,
        "labeled_at": label["label_details"].get("created_at") if label else None,
        "selection_reason": reason,
        "objects": objects,
    }, None


def export_source(project):
    """Live-export one source project (project details + label details)."""
    logger.info(f"Exporting source project '{project.name}'…")
    task = lb_retry("source export", lambda: project.export(
        params={"project_details": True, "label_details": True}))
    task.wait_till_done()
    if task.has_errors():
        logger.warning(f"Export of '{project.name}' reported errors; continuing with the rows that exported.")
    return [o.json for o in task.get_buffered_stream(stream_type=lb.StreamType.RESULT)]


def target_state(project):
    """(has label, task name) by data row id already in the target (the re-run key).

    A project with no rows yet produces an export with no result stream at all.
    """
    task = lb_retry("target export", lambda: project.export(params={"project_details": True}))
    task.wait_till_done()
    if not task.has_result():
        return {}
    out = {}
    for o in task.get_buffered_stream(stream_type=lb.StreamType.RESULT):
        p = o.json["projects"][project.uid]
        out[o.json["data_row"]["id"]] = (bool(p["labels"]), p["project_details"].get("task_name"))
    return out


def target_label_ids(project):
    """Label id by data row id on the target (one ground-truth label per migrated row)."""
    task = lb_retry("target export", lambda: project.export(params={}))
    task.wait_till_done()
    if not task.has_result():
        return {}
    out = {}
    for o in task.get_buffered_stream(stream_type=lb.StreamType.RESULT):
        labels = o.json["projects"][project.uid]["labels"]
        if labels:
            out[o.json["data_row"]["id"]] = labels[0]["id"]
    return out


# --- issues ---------------------------------------------------------------------


CREATE_ISSUE = """
mutation CreateIssuePyApi($data: CreateIssueInput!) {
  createIssue(data: $data) { id friendlyId dataRowId }
}
"""


def fetch_issues(project):
    """All issues of a project, from the server-side issues export."""
    url = lb_retry("issues export", project.export_issues)
    response = requests.get(url, timeout=MASK_TIMEOUT)
    response.raise_for_status()
    return response.json()


def issue_categories(client, project):
    """Issue category id by name for one project."""
    result = client.execute("query($id: ID!) { project(where: {id: $id}) { issueCategories { id name } } }",
                            {"id": project.uid}, experimental=True)
    return {c["name"]: c["id"] for c in result["project"]["issueCategories"]}


def migrate_issues(client, source, target, issues, data_row_ids, categories):
    """Recreate a source's issues on the given target rows, skipping any
    (row, content) pair the target already has."""
    existing = {(i.get("dataRowId"), i.get("content") or "") for i in fetch_issues(target)}
    issues = [i for i in issues if i.get("dataRowId") in data_row_ids]
    labels = target_label_ids(target)
    logger.info(f"{len(issues)} issue(s) on migrated rows in '{source.name}'")
    created = 0
    for issue in issues:
        if (issue["dataRowId"], issue_content(issue)) in existing:
            continue
        try:
            create_issue(client, target.uid, issue, labels.get(issue["dataRowId"]), categories)
            created += 1
        except Exception as exc:
            logger.error(f"issue {issue['id']} on row {issue['dataRowId']} failed: {str(exc)[:160]}")
    logger.info(f"{created} issue(s) recreated on '{target.name}'.")
    return created


def issue_content(issue):
    """Source content prefixed with its author and date (Labelbox can't set either)."""
    return f"[{issue.get('createdBy')}, {(issue.get('createdAt') or '')[:10]}] {issue.get('content') or ''}".strip()


def create_issue(client, target_id, issue, label_id, categories):
    """Recreate one issue on the target project, attached to the same data row.

    ``dataRowId`` is required: the API silently drops an unknown data row and
    creates an issue attached to nothing, which never shows up in the UI.
    """
    data = {
        "projectId": target_id,
        "dataRowId": issue["dataRowId"],
        "content": issue_content(issue),
    }
    if label_id:
        data["labelId"] = label_id
    if issue.get("categoryName"):
        data["categoryId"] = categories[issue["categoryName"]]
    if issue.get("position"):
        data["position"] = issue["position"]
    result = lb_retry("createIssue", lambda: client.execute(
        CREATE_ISSUE, {"data": data}, experimental=True))
    created = result["createIssue"]
    if not created.get("dataRowId"):
        raise LabelboxError(f"issue {created['id']} was created detached from its data row")
    return created


# --- applying -------------------------------------------------------------------


def lb_retry(desc, fn):
    """Call fn() with retry+backoff on transient Labelbox / network errors."""
    last = None
    for attempt in range(LB_RETRIES):
        try:
            return fn()
        except (LabelboxError, requests.exceptions.RequestException) as exc:
            last = exc
            wait = min(LB_BACKOFF * (2 ** attempt), LB_BACKOFF_CAP)
            logger.warning(f"{desc}: transient error (attempt {attempt + 1}/{LB_RETRIES}), "
                           f"retrying in {wait}s: {str(exc)[:120]}")
            time.sleep(wait)
    raise last


def fetch_mask_png(url):
    """Raw PNG bytes of one annotation mask (authenticated), with retries."""
    last = None
    for attempt in range(MASK_RETRIES):
        try:
            response = requests.get(url, headers={"Authorization": f"Bearer {API_KEY}"},
                                    timeout=MASK_TIMEOUT)
            response.raise_for_status()
            return response.content
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            last = exc
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in RETRY_STATUSES:
                raise
            last = exc
        if attempt < MASK_RETRIES - 1:
            time.sleep(min(MASK_BACKOFF * (2 ** attempt), MASK_BACKOFF_CAP))
    raise last


def build_annotations(client, record, schema):
    """NDJSON mask annotations for one row, uploading each mask to Labelbox.

    The source mask is a white-on-black PNG per annotation, re-hosted as-is and
    referenced by ``instanceURI``; ``colorRGB`` white selects the mask pixels.
    """
    annotations = []
    for obj in record["objects"]:
        png = fetch_mask_png(obj["mask_url"])
        uri = lb_retry("upload_data", lambda: client.upload_data(
            content=png, filename=f"{obj['feature_id']}.png",
            content_type="image/png", sign=True))
        annotation = {
            "uuid": str(uuid.uuid4()),
            "dataRow": {"id": record["data_row_id"]},
            "schemaId": schema["tool"],
            "mask": {"instanceURI": uri, "colorRGB": [255, 255, 255]},
        }
        if obj["taxa"]:
            annotation["classifications"] = [{
                "schemaId": schema["taxon"],
                "answer": [{"schemaId": t["schema_id"]} for t in obj["taxa"]],
            }]
        annotations.append(annotation)
    return annotations


def apply_chunk(client, project, chunk, schema, queue, run_tag, index, total):
    """Batch one chunk of rows, import their labels, then move them to the queue.

    Steps a previous run already did (row batched, label imported) are skipped.
    """
    data_row_ids = [r["data_row_id"] for r in chunk if not r["in_target"]]
    if data_row_ids:
        logger.info(f"[chunk {index}/{total}] batching {len(data_row_ids)} rows…")
        lb_retry("create_batch", lambda: project.create_batch(
            name=f"old_migration_{run_tag}_{index}", data_rows=data_row_ids, priority=5))

    with_masks = [r for r in chunk if r["objects"]]
    if with_masks:
        set_original_metadata(client, with_masks)
    to_import = [r for r in with_masks if not r["labelled"]]
    if to_import:
        n_masks = sum(len(r["objects"]) for r in to_import)
        logger.info(f"[chunk {index}/{total}] uploading {n_masks} masks for {len(to_import)} rows…")
        annotations = [a for r in to_import for a in build_annotations(client, r, schema)]
        # Not retried: a retry could import a partly-imported chunk twice; a re-run finishes it.
        import_labels(client, project, f"{run_tag}_{index}", annotations)

    # Labelbox silently ignores moving an unlabelled row out of the initial queue.
    for r in chunk:
        if not r["objects"]:
            logger.warning(f"[chunk {index}/{total}] {r['global_key']} has no mask: stays in the initial queue")
    if with_masks:
        logger.info(f"[chunk {index}/{total}] moving {len(with_masks)} rows to '{queue.name}'…")
        lb_retry("move_data_rows_to_task_queue", lambda: project.move_data_rows_to_task_queue(
            lb.UniqueIds([r["data_row_id"] for r in with_masks]), task_queue_id=queue.uid))


def set_original_metadata(client, records):
    """Store the kept source label's author and creation time on each data row."""
    metadata = [lb.DataRowMetadata(data_row_id=r["data_row_id"], fields=[
        lb.DataRowMetadataField(schema_id=ORIGINAL_LABELER_FIELD, value=r["labeler"]),
        lb.DataRowMetadataField(schema_id=ORIGINAL_DATETIME_FIELD, value=r["labeled_at"]),
    ]) for r in records]
    mdo = client.get_data_row_metadata_ontology()
    failed = [r for r in lb_retry("metadata upsert", lambda: mdo.bulk_upsert(metadata)) if r.error]
    if failed:
        raise LabelboxError(f"metadata upsert errors: {[(r.data_row_id, r.error) for r in failed][:5]}")


def import_labels(client, project, tag, annotations):
    task = lb.LabelImport.create_from_objects(
        client=client, project_id=project.uid,
        name=f"old_migration_labels_{tag}", labels=annotations)
    task.wait_till_done()
    if task.errors:
        raise LabelboxError(f"label import errors: {str(task.errors)[:300]}")


def resolve_queue(project, queue_id):
    """The target task queue with this id; rows can only be moved to a manual queue."""
    queues = {q.uid: q for q in project.task_queues()}
    queue = queues.get(queue_id)
    if queue is None or queue.queue_type == "AUTOMATED_FILTER_QUEUE":
        logger.error(f"'{project.name}' has no movable task queue '{queue_id}'. Available: "
                     + ", ".join(f"{q.uid} '{q.name}'" for q in queues.values()
                                 if q.queue_type != "AUTOMATED_FILTER_QUEUE"))
        sys.exit(1)
    return queue


# --- report ---------------------------------------------------------------------


def report(source, target, queue, records, stats, skips):
    logger.info(f"\n{'=' * 70}\nPLAN '{source.name}' -> '{target.name}': {len(records)} data rows")

    logger.info(f"source queues -> '{queue.name}':")
    for src, n in Counter(r["source_task"] for r in records).most_common():
        logger.info(f"  {n:5d}  '{src}'")

    logger.info("label selection:")
    for reason, n in stats["selection"].most_common():
        logger.info(f"  {n:5d}  {reason}")

    n_masks = sum(len(r["objects"]) for r in records)
    logger.info(f"masks to migrate: {n_masks} over {sum(1 for r in records if r['objects'])} rows")
    logger.info(f"rows with no mask (no label, stay in the initial queue): "
                f"{sum(1 for r in records if not r['objects'])}")
    for origin, n in stats["no_mask"].most_common():
        logger.info(f"  {n:5d}  {origin}")

    logger.info("species resolution (per taxon answer):")
    for reason, n in stats["taxa"].most_common():
        logger.info(f"  {n:5d}  {reason}")

    if stats["name_resolved"]:
        logger.info(f"resolved by TAXON_REMAP or option label — GBIF id absent from the target list "
                    f"({len(stats['name_resolved'])} distinct):")
        for taxon, n in stats["name_resolved"].most_common():
            logger.info(f"  {n:5d}  {taxon}")

    if stats["unresolved"]:
        logger.warning(f"UNRESOLVED taxa — not in the target {TARGET_TAXON_CLASS} list by GBIF id or by name "
                       f"({len(stats['unresolved'])}). Fix them in '{source.name}' before --apply:")
        for u in stats["unresolved"]:
            logger.warning(f"  {u['taxon']}  |  {u['global_key']}  (data row {u['data_row_id']}, "
                           f"'{u['source_task']}', feature {u['feature_id']})")

    if stats["non_plant"]:
        logger.info(f"'{NON_PLANT_TOOL}' objects dropped: " +
                    ", ".join(f"{k}={v}" for k, v in stats["non_plant"].items()))
    for flagged in stats["dropped_notes"]:
        logger.warning(f"dropped '{NON_PLANT_TOOL}' mask carried a note: "
                       f"{flagged['global_key']} {flagged['notes']}")

    if stats["objects"]:
        for reason, n in stats["objects"].most_common():
            logger.warning(f"  {n:5d}  {reason}")

    if skips:
        logger.info("rows skipped: " + ", ".join(f"{r}={n}" for r, n in skips.most_common()))


def check_issues(issues, categories, data_row_ids):
    """Report the issues to migrate; return the category names missing from the target."""
    issues = [i for i in issues if i.get("dataRowId") in data_row_ids]
    for status, n in Counter(i.get("status") for i in issues if i.get("status") != "Open").most_common():
        logger.info(f"issues not migrated: {n} with status '{status}'")
    issues = [i for i in issues if i.get("status") == "Open"]
    logger.info(f"issues to migrate: {len(issues)} on {len({i['dataRowId'] for i in issues})} rows")
    by_category = Counter(i.get("categoryName") for i in issues)
    for name, n in by_category.most_common():
        logger.info(f"  {n:5d}  category '{name}'")
    missing = sorted(n for n in by_category if n and n not in categories)
    if missing:
        logger.warning(f"issue categories missing from the target project: {missing}")
    return missing



def main():
    run_ts = datetime.now()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="Source project id to migrate rows from.")
    parser.add_argument("--target", required=True, help="Target project id to migrate rows into.")
    parser.add_argument("--queue", required=True, help="Target task queue id every migrated row is moved to.")
    parser.add_argument("--apply", action="store_true",
                        help="Batch rows, import labels, move queues, recreate issues (default: dry run).")
    parser.add_argument("--limit", type=int, help="Process at most N data rows (for testing).")
    parser.add_argument("--no-issues", action="store_true", help="Skip the issue migration.")
    parser.add_argument("--preview", default=str(HERE / f"preview_{run_ts.strftime('%Y%m%d_%H%M%S')}.json"),
                        help="Where to write the plan (default: preview_<timestamp>.json).")
    args = parser.parse_args()

    if not API_KEY:
        logger.error("LABELBOX_API_KEY must be set in .env")
        sys.exit(1)
    if not PREFERRED_LABELER:
        logger.error("LABELBOX_PREFERRED_LABELER must be set in .env (rule 2 of the label selection).")
        sys.exit(1)
    if args.source == args.target:
        logger.error("--source and --target are the same project.")
        sys.exit(1)

    client = get_client()
    source = client.get_project(args.source)
    target = client.get_project(args.target)
    logger.info(f"'{source.name}' ({source.uid})  ->  '{target.name}' ({target.uid})")

    queue = resolve_queue(target, args.queue)
    logger.info(f"Target queue: '{queue.name}' ({queue.uid})")

    schema, by_id, by_label = load_target_taxa(client, target.ontology().uid)
    logger.info(f"Target {TARGET_TAXON_CLASS} options: {len(by_id)} GBIF ids")
    categories = issue_categories(client, target)

    state = target_state(target) if args.apply else {}
    initial = next(q.name for q in target.task_queues() if q.queue_type == "INITIAL_LABELING_QUEUE")
    # Labelled and out of the initial queue: fully migrated by an earlier run.
    done = {i for i, (labelled, task) in state.items() if labelled and task != initial}
    if state:
        logger.info(f"{len(state)} data row(s) already in '{target.name}': {len(done)} done (will be skipped), "
                    f"{len(state) - len(done)} to finish")

    stats = {
        "selection": Counter(), "taxa": Counter(), "objects": Counter(),
        "non_plant": Counter(), "no_mask": Counter(),
        "unresolved": [], "name_resolved": Counter(), "dropped_notes": [],
    }
    skips = Counter()
    records = []
    # Plan every row, even with --limit, so the checks below cover the whole source.
    for row in export_source(source):
        if row["data_row"]["id"] in done:
            skips["already migrated"] += 1
            continue
        record, reason = plan_row(row, source.uid, source.name, by_id, by_label, stats)
        if record is None:
            skips[reason] += 1
            continue
        record["in_target"] = record["data_row_id"] in state
        record["labelled"] = state.get(record["data_row_id"], (False, None))[0]
        records.append(record)

    report(source, target, queue, records, stats, skips)
    # Only open issues migrate; resolved or other non-open ones are left behind.
    issues = [i for i in fetch_issues(source) if i.get("status") == "Open"]
    missing_categories = check_issues(issues, categories, {r["data_row_id"] for r in records})

    if not args.apply:
        with open(args.preview, "w", encoding="utf-8") as f:
            json.dump({"generated_at": run_ts.isoformat(timespec="seconds"),
                       "source": {"id": source.uid, "name": source.name},
                       "target": {"id": target.uid, "name": target.name},
                       "queue": {"id": queue.uid, "name": queue.name},
                       "unresolved_taxa": stats["unresolved"],
                       "records": records}, f, ensure_ascii=False, indent=2)
        logger.info(f"\nDry run: plan for {len(records)} rows written to {args.preview}. "
                    f"Re-run with --apply to write to Labelbox.")
        return

    if stats["unresolved"] or missing_categories:
        logger.error("Nothing written: fix the unresolved taxa / missing issue categories above, then re-run.")
        sys.exit(1)

    if args.limit:
        records = records[:args.limit]
        logger.info(f"--limit {args.limit}: applying the first {len(records)} rows")

    if not records:
        logger.info("Nothing to migrate.")
        return

    run_tag = f"{run_ts.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    chunks = [records[i:i + CHUNK_SIZE] for i in range(0, len(records), CHUNK_SIZE)]
    logger.info(f"\nApplying {len(records)} rows in {len(chunks)} chunk(s) of up to {CHUNK_SIZE}…")

    migrated = []
    failed = 0
    for index, chunk in enumerate(chunks, 1):
        try:
            apply_chunk(client, target, chunk, schema, queue, run_tag, index, len(chunks))
            migrated.extend(chunk)
        except Exception as exc:
            failed += 1
            logger.error(f"Chunk {index}/{len(chunks)} failed after retries; skipping it "
                         f"(re-run to finish it): {str(exc)[:200]}")

    logger.info(f"{len(migrated)}/{len(records)} rows migrated"
                + (f"; {failed} chunk(s) failed — re-run to finish them." if failed else "."))

    # Also earlier runs' rows, in case their issue pass never ran; existing issues are skipped.
    issue_rows = done | {r["data_row_id"] for r in migrated}
    if args.no_issues or not issue_rows:
        return

    migrate_issues(client, source, target, issues, issue_rows, categories)


if __name__ == "__main__":
    main()
