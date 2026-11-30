"""Durable state. In Modal this is owned exclusively by the private State class."""

from datetime import datetime, timezone
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import threading
import uuid

from .export import csv_bytes
from .schema import STATUSES, SUPPRESSED, capture_schema
from .vision import rectangle


def now():
    return datetime.now(timezone.utc).isoformat()


def record_history_event(db, source_id, event_type, batch_id=None, actor="system", details=None, created=None):
    event = {
        "id": uuid.uuid4().hex,
        "time": created or now(),
        "type": event_type,
        "actor": actor,
        "batch_id": batch_id,
        "details": details or {},
    }
    db.execute("INSERT INTO history_events VALUES (?,?,?,?,?,?,?)",
               (event["id"], event["time"], batch_id, source_id, event_type, actor, json.dumps(event)))
    return event


def audit_history_event(audit, batch_id, source_id):
    action = audit.get("action", {})
    kind = action.get("kind", "change")
    before = audit.get("before", {})
    after = audit.get("after", {})
    entry_id = action.get("entry_id", "")
    before_entry = next((entry for entry in before.get("entries", []) if entry.get("id") == entry_id), {})
    after_entry = next((entry for entry in after.get("entries", []) if entry.get("id") == entry_id), {})
    details = {"kind": kind, "entry_id": entry_id}

    if kind == "metadata":
        changes = [
            {"field": field, "before": before.get("metadata", {}).get(field, ""),
             "after": after.get("metadata", {}).get(field, "")}
            for field in action.get("values", {})
            if before.get("metadata", {}).get(field, "") != after.get("metadata", {}).get(field, "")
        ]
        details.update(summary="Updated folio identity" if changes else "Confirmed folio identity",
                       changes=changes)
    elif kind == "edit":
        changes = []
        for field in ("entry_type", "status", "regions", "review_note"):
            old, new = before_entry.get(field), after_entry.get(field)
            if old != new:
                changes.append({"field": field, "before": old, "after": new})
        old_attrs = before_entry.get("attributes", {})
        new_attrs = after_entry.get("attributes", {})
        for table in sorted(set(old_attrs) | set(new_attrs)):
            old_rows = old_attrs.get(table, [])
            new_rows = new_attrs.get(table, [])
            for index in range(max(len(old_rows), len(new_rows))):
                old_row = old_rows[index] if index < len(old_rows) else {}
                new_row = new_rows[index] if index < len(new_rows) else {}
                for field in sorted(set(old_row) | set(new_row)):
                    if field.startswith("_"):
                        continue
                    old, new = old_row.get(field), new_row.get(field)
                    if old != new:
                        changes.append({"field": f"{table}[{index}].{field}", "before": old, "after": new})
        details.update(summary=f"Edited {after_entry.get('entry_type', before_entry.get('entry_type', 'entry'))}",
                       entry_type=after_entry.get("entry_type", before_entry.get("entry_type", "")),
                       changes=changes[:200], note=action.get("note", ""))
    elif kind == "approve":
        details.update(summary=f"Approved {before_entry.get('entry_type', 'entry')}",
                       entry_type=before_entry.get("entry_type", ""), note=action.get("note", ""))
    elif kind == "add":
        details.update(summary=f"Added {action.get('entry_type', 'entry')}",
                       entry_type=action.get("entry_type", ""))
    elif kind == "split":
        details.update(summary="Split an entry into separate regions",
                       region_count=len(action.get("regions", [])))
    elif kind == "merge":
        details.update(summary="Merged entries",
                       entry_count=len(action.get("entry_ids", [])))
    elif kind == "acknowledge_issues":
        details.update(summary="Acknowledged structural issues", note=action.get("note", ""))
    elif kind == "reextract_result":
        replacement = action.get("entry", {})
        details.update(summary="Re-extracted entry fields",
                       entry_type=replacement.get("entry_type", before_entry.get("entry_type", "")),
                       tables=list(replacement.get("attributes", {})),
                       extraction_error=replacement.get("extraction_error", ""))
    else:
        details["summary"] = f"Saved {kind.replace('_', ' ')}"

    return {
        "id": audit.get("id", uuid.uuid4().hex),
        "time": audit.get("time", ""),
        "type": "review_action",
        "actor": audit.get("reviewer", "unknown"),
        "batch_id": batch_id,
        "revision": audit.get("revision"),
        "details": details,
    }


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS folios(batch_id TEXT, source_id TEXT, payload TEXT NOT NULL,
                    extracted TEXT NOT NULL, PRIMARY KEY(batch_id,source_id));
                CREATE TABLE IF NOT EXISTS audit(id TEXT PRIMARY KEY, created TEXT, batch_id TEXT,
                    source_id TEXT, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS history_events(id TEXT PRIMARY KEY, created TEXT NOT NULL,
                    batch_id TEXT, source_id TEXT NOT NULL, event_type TEXT NOT NULL, actor TEXT NOT NULL,
                    payload TEXT NOT NULL);
            """)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def call(self, operation, **args):
        with self.lock:
            with self.connection() as db:
                result = self._call(db, operation, args)
            return result

    def _call(self, db, operation, args):
        def load(table, key, value):
            row = db.execute(f"SELECT payload FROM {table} WHERE {key}=?", (value,)).fetchone()
            if row is None:
                raise KeyError(value)
            return json.loads(row[0])

        def save_batch(batch):
            db.execute("UPDATE batches SET payload=? WHERE id=?", (json.dumps(batch), batch["id"]))

        if operation == "sources":
            return [json.loads(row[0]) for row in db.execute("SELECT payload FROM sources ORDER BY id")]
        if operation == "source":
            return load("sources", "id", args["id"])
        if operation == "put_source":
            source = {**args["source"], "uploaded_at": now()}
            db.execute("INSERT INTO sources VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (source["id"], json.dumps(source)))
            record_history_event(db, source["id"], "source_uploaded", actor="system",
                                 details={"filename": source.get("filename", ""),
                                          "kind": source.get("kind", "pdf"),
                                          "page_count": source.get("page_count", 0),
                                          "hash": source.get("hash", "")},
                                 created=source["uploaded_at"])
            return source
        if operation == "batches":
            return sorted([json.loads(r[0]) for r in db.execute("SELECT payload FROM batches")],
                          key=lambda b: b.get("created", ""), reverse=True)
        if operation == "create_batch":
            existing = [json.loads(r[0]) for r in db.execute("SELECT payload FROM batches")]
            if any(b["status"] in {"queued", "running"} for b in existing):
                raise Conflict("A batch is already active; resume or finish it first")
            ids = list(dict.fromkeys(args["source_ids"]))
            if not ids:
                raise ValueError("Select at least one folio")
            sources = {source_id: load("sources", "id", source_id) for source_id in ids}
            batch = {"id": uuid.uuid4().hex, "created": now(), "updated": now(), "status": "queued",
                     "source_ids": ids, "sources": sources, "completed": [], "errors": {}, "progress": {},
                     "schema_hash": capture_schema()["hash"], "downloads_ready": False,
                     "automatic_acceptance": False, "target_accuracy": .995, "attempt": 1,
                     "use_model": args.get("use_model", True)}
            db.execute("INSERT INTO batches VALUES (?,?)", (batch["id"], json.dumps(batch)))
            for source_id in ids:
                record_history_event(db, source_id, "batch_queued", batch_id=batch["id"],
                                     actor=args.get("actor", "system"),
                                     details={"attempt": batch["attempt"], "status": batch["status"]},
                                     created=batch["created"])
            return batch
        if operation == "batch":
            return load("batches", "id", args["id"])
        if operation == "update_batch":
            batch = load("batches", "id", args["id"])
            if args.get("attempt", batch["attempt"]) != batch["attempt"]:
                raise Conflict("Stale worker attempt")
            previous_status = batch.get("status")
            previous_stage = batch.get("progress", {}).get(args.get("source_id"))
            if "source_id" in args:
                batch["progress"][args["source_id"]] = args.get("stage", "working")
            batch.update(args.get("changes", {}))
            batch["updated"] = now()
            save_batch(batch)
            actor = args.get("actor", "worker")
            if "source_id" in args and previous_stage != args.get("stage"):
                record_history_event(db, args["source_id"], "processing_stage", batch_id=batch["id"],
                                     actor=actor, details={"stage": args.get("stage", "working"),
                                                           "attempt": batch["attempt"]})
            if previous_status != batch.get("status"):
                for source_id in batch["source_ids"]:
                    record_history_event(db, source_id, "batch_status", batch_id=batch["id"],
                                         actor=actor, details={"status": batch["status"],
                                                               "attempt": batch["attempt"]})
            return batch
        if operation == "resume_batch":
            batch = load("batches", "id", args["id"])
            for row in db.execute("SELECT payload FROM batches"):
                other = json.loads(row[0])
                if other["id"] != batch["id"] and other["status"] in {"queued", "running"}:
                    raise Conflict("Another batch is active")
            if batch["status"] in {"queued", "running"}:
                raise Conflict("Batch still running; recover only after its worker has stopped")
            batch.update(status="queued", downloads_ready=False, errors={}, attempt=batch["attempt"] + 1,
                         updated=now())
            save_batch(batch)
            for source_id in batch["source_ids"]:
                record_history_event(db, source_id, "batch_resumed", batch_id=batch["id"],
                                     actor=args.get("actor", "system"),
                                     details={"attempt": batch["attempt"]})
            return batch
        if operation == "recover_batch":
            batch = load("batches", "id", args["id"])
            batch.update(status="interrupted", updated=now())
            save_batch(batch)
            return batch
        if operation == "delete_batch":
            batch = load("batches", "id", args["id"])
            if batch["status"] in {"queued", "running"}:
                raise Conflict("Interrupt the active batch before deleting it")
            for source_id in batch["source_ids"]:
                record_history_event(db, source_id, "batch_deleted", batch_id=batch["id"],
                                     actor=args.get("actor", "system"),
                                     details={"status": batch["status"], "attempt": batch["attempt"]})
            db.execute("DELETE FROM folios WHERE batch_id=?", (args["id"],))
            db.execute("DELETE FROM batches WHERE id=?", (args["id"],))
            return batch
        if operation == "delete_source":
            source_id = args["id"]
            source = load("sources", "id", source_id)
            batches = [json.loads(row[0]) for row in db.execute("SELECT payload FROM batches")
                       if source_id in json.loads(row[0]).get("source_ids", [])]
            if any(batch.get("status") in {"queued", "running"} for batch in batches):
                raise Conflict("Interrupt every active batch using this source before deleting it")

            deleted_batches, updated_batches = [], []
            for batch in batches:
                remaining = [item for item in batch.get("source_ids", []) if item != source_id]
                db.execute("DELETE FROM folios WHERE batch_id=? AND source_id=?",
                           (batch["id"], source_id))
                if not remaining:
                    db.execute("DELETE FROM folios WHERE batch_id=?", (batch["id"],))
                    db.execute("DELETE FROM batches WHERE id=?", (batch["id"],))
                    deleted_batches.append(batch)
                    continue

                batch["source_ids"] = remaining
                batch["sources"] = {key: value for key, value in batch.get("sources", {}).items()
                                    if key in remaining}
                batch["completed"] = [key for key in batch.get("completed", []) if key in remaining]
                batch["errors"] = {key: value for key, value in batch.get("errors", {}).items()
                                   if key in remaining}
                batch["progress"] = {key: value for key, value in batch.get("progress", {}).items()
                                     if key in remaining}
                batch["updated"] = now()
                settled = set(batch["completed"]) | set(batch["errors"])
                if set(remaining) <= settled:
                    batch["status"] = "complete_with_errors" if batch["errors"] else "complete"
                    batch["downloads_ready"] = True
                save_batch(batch)
                updated_batches.append(batch)

            db.execute("DELETE FROM audit WHERE source_id=?", (source_id,))
            db.execute("DELETE FROM history_events WHERE source_id=?", (source_id,))
            db.execute("DELETE FROM sources WHERE id=?", (source_id,))
            return {"source": source, "deleted_batches": deleted_batches,
                    "updated_batches": updated_batches}
        if operation == "put_folio":
            folio = args["folio"]
            batch = load("batches", "id", folio["batch_id"])
            if args.get("attempt", batch["attempt"]) != batch["attempt"]:
                raise Conflict("Stale worker attempt")
            current = db.execute("SELECT payload FROM folios WHERE batch_id=? AND source_id=?",
                                 (folio["batch_id"], folio["source_id"])).fetchone()
            if current:
                # Already published results (including human corrections) survive retries.
                return json.loads(current[0])
            payload = json.dumps(folio)
            db.execute("INSERT INTO folios VALUES (?,?,?,?)",
                       (folio["batch_id"], folio["source_id"], payload, payload))
            if folio["source_id"] not in batch["completed"]:
                batch["completed"].append(folio["source_id"])
            batch["errors"].pop(folio["source_id"], None)
            batch["updated"] = now()
            save_batch(batch)
            record_history_event(db, folio["source_id"], "folio_extraction_completed",
                                 batch_id=folio["batch_id"], actor="worker",
                                 details={"entry_count": len(folio.get("entries", [])),
                                          "revision": folio.get("revision", 1),
                                          "attempt": batch["attempt"],
                                          "lineage_id": args.get("lineage_id", "")})
            return folio
        if operation in {"folio", "folios"}:
            column = "extracted" if args.get("version") == "extracted" else "payload"
            query = f"SELECT {column} FROM folios WHERE batch_id=?"
            params = [args["batch_id"]]
            if operation == "folio":
                query += " AND source_id=?"; params.append(args["source_id"])
            values = [json.loads(r[0]) for r in db.execute(query, params)]
            if operation == "folio":
                if not values: raise KeyError(args["source_id"])
                return values[0]
            return values
        if operation == "audit":
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM audit WHERE batch_id=? AND source_id=? ORDER BY created",
                (args["batch_id"], args["source_id"]))]
        if operation == "source_history":
            source_id = args["id"]
            source = load("sources", "id", source_id)
            events = [json.loads(row[0]) for row in db.execute(
                "SELECT payload FROM history_events WHERE source_id=?", (source_id,))]
            if not any(event["type"] == "source_uploaded" for event in events):
                events.append({"id": f"legacy-upload-{source_id}", "time": source.get("uploaded_at", ""),
                               "type": "source_uploaded", "actor": "system", "batch_id": None,
                               "details": {"filename": source.get("filename", ""),
                                           "kind": source.get("kind", "pdf"),
                                           "page_count": source.get("page_count", 0),
                                           "hash": source.get("hash", ""),
                                           "legacy": True}})

            batches = [json.loads(row[0]) for row in db.execute("SELECT payload FROM batches")]
            relevant_batches = [batch for batch in batches if source_id in batch.get("source_ids", [])]
            known_batch_events = {event.get("batch_id") for event in events if event.get("type") == "batch_queued"}
            for batch in relevant_batches:
                if batch["id"] not in known_batch_events:
                    events.append({"id": f"legacy-batch-{batch['id']}", "time": batch.get("created", ""),
                                   "type": "batch_queued", "actor": "system", "batch_id": batch["id"],
                                   "details": {"status": batch.get("status", ""),
                                               "legacy": True}})

            for row in db.execute("SELECT payload,batch_id,source_id FROM audit WHERE source_id=?", (source_id,)):
                audit, batch_id, _ = row
                events.append(audit_history_event(json.loads(audit), batch_id, source_id))
            events.sort(key=lambda event: (event.get("time", ""), event.get("id", "")))
            return {"source": source, "events": events}
        if operation == "record_history_event":
            return record_history_event(db, args["source_id"], args["event_type"],
                                        batch_id=args.get("batch_id"), actor=args.get("actor", "system"),
                                        details=args.get("details", {}), created=args.get("created"))
        if operation == "review":
            action_id = args["action_id"]
            old = db.execute("SELECT payload,batch_id,source_id FROM audit WHERE id=?", (action_id,)).fetchone()
            if old:
                if old[1:] != (args["batch_id"], args["source_id"]) or json.loads(old[0])["action"] != args["action"]:
                    raise Conflict("Action ID was already used for a different change")
                return self._call(db, "folio", args)
            folio = self._call(db, "folio", args)
            if folio["revision"] != args["revision"]:
                raise Conflict("Another change was saved. Reload before editing.")
            action = args["action"]
            before = json.loads(json.dumps(folio))
            entries = folio["entries"]
            entry_id = action.get("entry_id")
            entry = next((e for e in entries if e["id"] == entry_id), None)
            kind = action["kind"]
            if kind == "metadata":
                allowed = {"folio_number", "county", "register_type", "first_registration_date", "edition", "opened_date", "prior_folio"}
                if set(action["values"]) - allowed:
                    raise ValueError("Unknown metadata field")
                if any(not isinstance(v, str) for v in action["values"].values()):
                    raise ValueError("Metadata values must be text")
                for name, value in action["values"].items():
                    if value != folio["metadata"].get(name):
                        if "metadata_evidence" not in folio:
                            folio["metadata_evidence"] = {k: [{**r, "quote": str(v)} for r in folio.get("metadata_sources", [])]
                                                          for k,v in folio["metadata"].items()}
                        folio["metadata_evidence"][name] = []
                        folio.setdefault("metadata_corrections", {})[name] = {"reviewer": args["reviewer"], "time": now()}
                folio["metadata"].update(action["values"])
                folio["metadata_reviewed"] = True
                for item in entries: item["review_status"] = "needs_review"
            elif kind == "acknowledge_issues":
                if not action.get("note", "").strip():
                    raise ValueError("Record why the structural issues are resolved or accepted")
                folio["issues_acknowledged"] = {"note": action["note"], "time": now()}
            elif kind == "add":
                regions = action["regions"]
                if not regions: raise ValueError("An entry needs a source region")
                for region in regions:
                    rectangle(region["box"])
                    if not 1 <= region["page"] <= len(folio["pages"]): raise ValueError("Invalid page")
                entries.append({"id": uuid.uuid4().hex, "parent_id": "", "entry_type": action.get("entry_type", "Other"),
                    "status": "", "regions": regions, "attributes": {}, "field_evidence": {}, "relationships": [],
                    "signals": {}, "review_status": "needs_review", "reasons": ["STRUCTURE_CHANGED_REEXTRACT"]})
            elif entry is None:
                raise KeyError(entry_id)
            elif kind == "edit":
                status = action.get("status", entry.get("status", ""))
                if status not in STATUSES: raise ValueError("Invalid cancellation code")
                attrs = action.get("attributes", entry.get("attributes", {}))
                original_attrs = entry.get("attributes", {})
                if not isinstance(attrs, dict): raise ValueError("Attributes must be a table map")
                schema = capture_schema()
                for table, records in attrs.items():
                    if table not in schema["tables"] or not isinstance(records, list):
                        raise ValueError("Unknown attribute table")
                    for record in records:
                        if not isinstance(record, dict): raise ValueError("Each record must be an object")
                        if set(record) - set(schema["tables"][table]) - {"_record_id", "_parent_id"}:
                            raise ValueError("Unknown attribute field")
                        if any(v is not None and not isinstance(v, (str, int, float)) for v in record.values()):
                            raise ValueError("Attribute values must be scalar")
                regions = action.get("regions", entry["regions"])
                if not regions: raise ValueError("An entry needs a source region")
                for region in regions:
                    rectangle(region["box"])
                    if not 1 <= region["page"] <= len(folio["pages"]): raise ValueError("Invalid page")
                changed_structure = regions != entry["regions"] or action.get("entry_type", entry["entry_type"]) != entry["entry_type"]
                entry.update(status=status, entry_type=action.get("entry_type", entry["entry_type"]), regions=regions,
                             attributes={} if status else attrs, review_status="needs_review",
                             review_note=action.get("note", ""))
                if status: entry["field_evidence"] = {}; entry["relationships"] = []
                entry["human_edited"] = True
                if changed_structure: entry["reasons"] = sorted(set(entry["reasons"] + ["STRUCTURE_CHANGED_REEXTRACT"]))
                for table, records in entry["attributes"].items():
                    for index, record in enumerate(records):
                        for field in record:
                            if not field.startswith("_"):
                                old_records = original_attrs.get(table, [])
                                if index < len(old_records) and old_records[index].get(field) == record[field] and old_records[index].get("_record_id") == record.get("_record_id"):
                                    continue
                                entry.setdefault("field_evidence", {})[f"{table}[{index}].{field}"] = {
                                    "basis": "human", "reviewer": args["reviewer"], "time": now()}
                from .checks import validate_entry
                validate_entry(entry, folio["pages"])
            elif kind == "approve":
                if not folio.get("metadata_reviewed"):
                    raise ValueError("Confirm folio identity before approving entries")
                if folio.get("issues") and not folio.get("issues_acknowledged"):
                    raise ValueError("Resolve or acknowledge folio structural issues first")
                if entry.get("status") == "U": raise ValueError("Resolve uncertain cancellation before approving")
                if "STRUCTURE_CHANGED_REEXTRACT" in entry.get("reasons", []):
                    raise ValueError("Re-extract this changed region before approving")
                if not entry.get("status") and not entry.get("attributes"):
                    raise ValueError("Extract or enter the attributes before approving")
                entry.update(review_status="reviewed", reviewed_by=args["reviewer"], reviewed_at=now(),
                             review_note=action.get("note", ""))
            elif kind == "split":
                new_regions = action["regions"]
                if len(new_regions) < 2: raise ValueError("A split needs two or more regions")
                for region in new_regions:
                    rectangle(region["box"])
                    if not 1 <= region["page"] <= len(folio["pages"]): raise ValueError("Invalid page")
                entries.remove(entry)
                for region in new_regions:
                    entries.append({**entry, "id": uuid.uuid4().hex, "parent_id": entry["id"],
                                    "regions": [region], "attributes": {}, "field_evidence": {}, "relationships": [],
                                    "review_status": "needs_review", "reasons": ["STRUCTURE_CHANGED_REEXTRACT"]})
            elif kind == "merge":
                ids = set(action["entry_ids"])
                merging = [e for e in entries if e["id"] in ids]
                if len(merging) != len(ids) or len(ids) < 2: raise ValueError("Select at least two existing entries")
                merged = {**entry, "id": uuid.uuid4().hex, "parent_id": entry["id"],
                          "regions": [r for e in merging for r in e["regions"]], "attributes": {},
                          "field_evidence": {}, "relationships": [], "review_status": "needs_review",
                          "reasons": ["STRUCTURE_CHANGED_REEXTRACT"]}
                entries[:] = [e for e in entries if e["id"] not in ids] + [merged]
            elif kind == "reextract_result":
                replacement = action["entry"]
                replacement.update(id=entry["id"], parent_id=entry.get("parent_id", ""), review_status="needs_review")
                entries[entries.index(entry)] = replacement
            else:
                raise ValueError("Unknown review action")
            entries.sort(key=lambda e: (e["regions"][0]["page"], e["regions"][0]["box"][1], e["id"]))
            folio["revision"] += 1
            audit = {"id": action_id, "time": now(), "reviewer": args["reviewer"],
                     "revision": folio["revision"], "action": action, "before": before, "after": folio}
            db.execute("UPDATE folios SET payload=? WHERE batch_id=? AND source_id=?",
                       (json.dumps(folio), args["batch_id"], args["source_id"]))
            db.execute("INSERT INTO audit VALUES (?,?,?,?,?)",
                       (action_id, now(), args["batch_id"], args["source_id"], json.dumps(audit)))
            return folio
        raise ValueError(f"Unknown state operation: {operation}")
