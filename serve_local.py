"""Run the folio capture app locally, without Modal.

Serves the same ASGI app as the deployed service: the built UI, the API, page
images and exports, authenticated with HTTP Basic. Extraction runs in local
threads instead of Modal containers. The GPU PaddleOCR step calls the deployed
Modal ``DocumentOCR`` function remotely (hybrid mode) so this server produces
the same high-quality OCR/layout evidence as the Modal deployment; if Modal is
unreachable it falls back to a Tesseract-only stub (see gpu_ocr below).

Usage:
    python serve_local.py

Configuration (environment, or a .env file beside this script):
    APP_USERNAME / APP_PASSWORD   HTTP Basic credentials; password must be >= 16 chars
    GEMINI_API_KEY                required for extraction
    GEMINI_MODEL                  optional, defaults to gemini-3.8-flash
    FOLIO_HOST / FOLIO_PORT       optional, default 0.0.0.0:8080
    FOLIO_STATE                   SQLite path, default runtime/state/review.sqlite3
    FOLIO_ARTIFACTS               artifacts root, default runtime/artifacts
    QA_DELIVERY_ROOT              QA pickup folder for "Push to QA"; default
                                  ../lpsdemointelligentqa/sample_delivery
    SCHEMA_PATH                   optional; defaults to the single *.xlsx in this folder
    FOLIO_SHARE_CACHE             optional, default 1; reuse model boxes across batches for
                                  the same document. Set 0 to cache per batch instead.

External programs that must be on PATH:
    tesseract                     all extraction
    pdfinfo, pdfseparate, pdftoppm   PDF ingest and page rendering (Poppler)

For hybrid OCR (Modal DocumentOCR), the local environment must have a Modal
token for the workspace where folio-digitization is deployed, and the
``DocumentOCR`` function must be deployed. Set the token with
``modal token new`` or ``modal token set``; the client reads it from
~/.modal.toml or the MODAL_TOKEN_ID / MODAL_TOKEN_SECRET environment variables.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).parent
STATE_PATH = Path(os.getenv("FOLIO_STATE", ROOT / "runtime" / "state" / "review.sqlite3"))
ARTIFACTS = Path(os.getenv("FOLIO_ARTIFACTS", ROOT / "runtime" / "artifacts"))
SOURCES = ARTIFACTS / "sources"
RESULTS = ARTIFACTS / "results"
# Shared, fingerprint-keyed model cache so repeat runs of the same document reuse identical boxes.
MODEL_CACHE = ARTIFACTS / "model-cache"

from folio_capture.api import create_app
from folio_capture.engine import extract_entry, process_folio
from folio_capture.export import atomic_write, batch_zip, qa_batch_zip
from folio_capture.sources import ingest_images
from folio_capture.store import Store
from folio_capture.vision import entry_signals

store = Store(STATE_PATH)
cancellations = {}


def gpu_ocr(images, model_audit=None, model_context=None):
    """Run GPU PaddleOCR via the deployed Modal DocumentOCR function.

    Returns full word, layout and table evidence identical to the Modal
    deployment, so this server produces the same high-quality extraction.
    If Modal is unreachable (no token, network failure, or the function is not
    deployed), or the remote call does not return within MODAL_OCR_TIMEOUT
    seconds, falls back to a Tesseract-only result and logs a warning — the
    pipeline still completes but loses the independent OCR cross-check.
    """
    timeout = int(os.getenv("MODAL_OCR_TIMEOUT", "120"))
    context = dict(model_context or {})
    started_at = datetime.now(timezone.utc).isoformat()
    started_clock = time.monotonic()
    call_id = uuid.uuid4().hex
    call_group_id = uuid.uuid4().hex
    call_details = {
        **{key: context[key] for key in (
            "lineage_id", "attempt", "operation", "phase", "page_numbers"
        ) if context.get(key) is not None},
        "call_id": call_id,
        "call_group_id": call_group_id,
        "parent_call_group_id": None,
        "call_group_sequence": 1,
        "request_attempt": 1,
        "started_at": started_at,
        "model": "modal:folio-digitization/DocumentOCR",
        "page_count": len(images),
    }

    def emit(event_type, details, created):
        if model_audit is None:
            return
        try:
            model_audit(event_type, details, created)
        except Exception as error:
            print(f"WARNING: Could not record model-call audit event ({type(error).__name__})")

    modal_enabled = os.getenv("USE_MODAL_OCR", "1").strip().lower() not in {"0", "false", "no", "off"}
    if not modal_enabled or not context.get("use_model", True):
        reason = "USE_MODAL_OCR disabled" if not modal_enabled else "use_model disabled by operator"
        ended_at = datetime.now(timezone.utc).isoformat()
        emit("model_call_skipped", {**call_details, "ended_at": ended_at, "reason": reason}, ended_at)
        print(f"WARNING: Modal DocumentOCR skipped ({reason}); using Tesseract-only OCR.")
        return [{"words": [], "layout": [], "tables": [],
                 "models": {"engine": "tesseract-only"}} for _ in images]

    emit("model_call_started", call_details, started_at)
    try:
        import modal
        ocr = modal.Cls.from_name("folio-digitization", "DocumentOCR")()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(ocr.run.remote, images)
            result = future.result(timeout=timeout)
    except FuturesTimeoutError as error:
        ended_at = datetime.now(timezone.utc).isoformat()
        emit("model_call_failed", {
            **call_details, "ended_at": ended_at,
            "duration_ms": round((time.monotonic() - started_clock) * 1000),
            "error_type": type(error).__name__, "will_retry": False,
        }, ended_at)
        print(f"WARNING: Modal DocumentOCR did not return within {timeout}s; "
              f"falling back to Tesseract-only OCR. OCR cross-check unavailable.")
    except Exception as error:
        ended_at = datetime.now(timezone.utc).isoformat()
        emit("model_call_failed", {
            **call_details, "ended_at": ended_at,
            "duration_ms": round((time.monotonic() - started_clock) * 1000),
            "error_type": type(error).__name__, "will_retry": False,
        }, ended_at)
        import traceback
        print(f"WARNING: Modal DocumentOCR unavailable "
              f"({type(error).__name__}: {error}); "
              f"falling back to Tesseract-only OCR. "
              f"OCR cross-check will be unavailable.")
        traceback.print_exc()
    else:
        ended_at = datetime.now(timezone.utc).isoformat()
        emit("model_call_completed", {
            **call_details, "ended_at": ended_at,
            "duration_ms": round((time.monotonic() - started_clock) * 1000),
            "output_page_count": len(result),
        }, ended_at)
        return result
    return [{"words": [], "layout": [], "tables": [],
             "models": {"engine": "tesseract-only"}} for _ in images]


def progress_reporter(batch_id, attempt, source_id):
    def report(stage):
        store.call("update_batch", id=batch_id, attempt=attempt, source_id=source_id, stage=stage)
    return report


def model_audit_reporter(batch_id, source_id):
    def report(event_type, details, created):
        store.call("record_history_event", source_id=source_id, batch_id=batch_id,
                   event_type=event_type, actor="worker", details=details, created=created)
    return report


def extract_folio(source_id, batch_id, attempt, use_model=True):
    batch = store.call("batch", id=batch_id)
    source = batch["sources"][source_id]
    directory = RESULTS / batch_id / source_id / f"attempt-{attempt}"
    lineage_id = uuid.uuid4().hex
    store.call("record_history_event", source_id=source_id, batch_id=batch_id,
               event_type="folio_extraction_started", actor="worker",
               details={"attempt": attempt, "lineage_id": lineage_id, "use_model": use_model})
    try:
        folio = process_folio(source, batch_id, str(directory), gpu_ocr,
                              progress_reporter(batch_id, attempt, source_id),
                              model_audit=model_audit_reporter(batch_id, source_id),
                              lineage_id=lineage_id, attempt=attempt, use_model=use_model,
                              cache_root=MODEL_CACHE)
        store.call("put_folio", folio=folio, attempt=attempt, lineage_id=lineage_id)
        return {"source_id": source_id, "ok": True}
    except Exception as error:
        # Private diagnostics stay in the server log; the public error carries no credentials.
        import traceback
        traceback.print_exc()
        store.call("record_history_event", source_id=source_id, batch_id=batch_id,
                   event_type="folio_extraction_failed", actor="worker",
                   details={"attempt": attempt, "error_type": type(error).__name__,
                            "lineage_id": lineage_id, "use_model": use_model})
        return {"source_id": source_id, "ok": False,
                "error": f"{type(error).__name__}: extraction did not finish; retry or inspect the server log"}


def run_batch(batch_id, attempt, cancelled, use_model=True):
    batch = store.call("batch", id=batch_id)
    store.call("update_batch", id=batch_id, attempt=attempt, changes={"status": "running"})
    remaining = [s for s in batch["source_ids"] if s not in batch["completed"]]
    errors = {}
    for source_id in remaining:
        if cancelled.is_set():
            return store.call("update_batch", id=batch_id, attempt=attempt, changes={"status": "interrupted"})
        result = extract_folio(source_id, batch_id, attempt, use_model=use_model)
        if not result["ok"]:
            errors[result["source_id"]] = result["error"]
    if cancelled.is_set():
        return store.call("update_batch", id=batch_id, attempt=attempt, changes={"status": "interrupted"})
    folios = store.call("folios", batch_id=batch_id, version="extracted")
    batch = store.call("batch", id=batch_id)
    manifest = {"batch_id": batch_id, "version": "extracted", "completed": batch["completed"], "errors": errors,
                "schema_hash": batch["schema_hash"], "source_ids": batch["source_ids"], "review_required": True}
    atomic_write(RESULTS / batch_id / "extracted.zip", batch_zip(folios, manifest))
    atomic_write(RESULTS / batch_id / "manifest.json", json.dumps(manifest, indent=2).encode())
    return store.call("update_batch", id=batch_id, attempt=attempt,
                      changes={"status": "complete_with_errors" if errors else "complete",
                               "errors": errors, "downloads_ready": True})


def _heartbeat(batch_id, attempt, stop):
    """Touch batch.updated every 30s so the UI knows the worker is still alive.

    Long API calls (Gemini 240s, Modal OCR up to 30 min) leave batch.updated
    stale, which makes the UI report "worker may have stopped" even though the
    worker is healthy. The heartbeat keeps the timestamp fresh without recording
    spurious history events.
    """
    while not stop.wait(30):
        try:
            store.call("update_batch", id=batch_id, attempt=attempt, changes={})
        except Exception:
            # Stale attempt or transient error — the worker itself will surface the real failure.
            break


def _run_batch_safe(batch_id, attempt, cancelled, stop_heartbeat, use_model=True):
    """run_batch wrapper that always stops the heartbeat and records crashes."""
    try:
        run_batch(batch_id, attempt, cancelled, use_model=use_model)
    except Exception:
        import traceback
        traceback.print_exc()
        try:
            store.call("update_batch", id=batch_id, attempt=attempt,
                       changes={"status": "interrupted",
                                "errors": {s: "worker crashed; inspect the server log"
                                           for s in store.call("batch", id=batch_id)["source_ids"]
                                           if s not in store.call("batch", id=batch_id)["completed"]}})
        except Exception:
            pass
    finally:
        stop_heartbeat.set()


def launch_batch(batch_id, attempt, use_model=True):
    worker_id = uuid.uuid4().hex
    cancelled = threading.Event()
    cancellations[worker_id] = cancelled
    stop_heartbeat = threading.Event()
    threading.Thread(target=_run_batch_safe,
                     args=(batch_id, attempt, cancelled, stop_heartbeat, use_model), daemon=True).start()
    threading.Thread(target=_heartbeat, args=(batch_id, attempt, stop_heartbeat), daemon=True).start()
    # The heartbeat is owned by the worker_id; interrupt/cancel stops it.
    cancellations[worker_id + "_heartbeat"] = stop_heartbeat
    return worker_id


def cancel_batch(batch):
    # Threads cannot be killed; the running folio finishes and the rest are skipped.
    cancelled = cancellations.get(batch.get("worker_id") or "")
    if cancelled:
        cancelled.set()


def read_artifact(path):
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(RESULTS.resolve()):
        raise ValueError("Invalid artifact path")
    return resolved.read_bytes()


QA_DEFAULT_ROOT = ROOT.parent / "lpsdemointelligentqa" / "sample_delivery"


def qa_delivery_root():
    """The folder the QA workspace ingests from. QA_DELIVERY_ROOT overrides the default."""
    configured = os.getenv("QA_DELIVERY_ROOT")
    if not configured:
        return QA_DEFAULT_ROOT
    path = Path(configured).expanduser()
    return path if path.is_absolute() else (ROOT / path).resolve()


def read_page(directory, page):
    return read_artifact(str(Path(directory) / "pages" / f"page-{page:04d}.png"))


def _folio_label(folio):
    """Best-effort folio identifier for a QA batch name.

    Prefers the extracted folio number, then the source filename stem. Falls back
    to the source id's leading hex only when neither is available.
    """
    label = (folio.get("metadata") or {}).get("folio_number") \
        or folio.get("folio_name") \
        or Path(folio.get("source_filename", "")).stem
    if not label:
        label = folio.get("source_id", "folio").split("-")[0]
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(label)).strip("-_")
    return cleaned or "folio"


def _qa_batch_name(folios, root):
    """Human-readable QA batch folder name based on the folios it contains.

    Single folio:  ``Batch_folio-23548``
    Few folios:    ``Batch_folios-23548-24596``
    Many folios:   ``Batch_folios-23548-38639_5``  (first, last, count)
    Re-pushes get a version suffix: ``Batch_folio-23548_v2``, ``_v3``, ...
    """
    labels = [_folio_label(f) for f in folios]
    labels = list(dict.fromkeys(labels))  # dedupe, keep order
    if len(labels) == 1:
        base = f"Batch_folio-{labels[0]}"
    elif len(labels) <= 3:
        base = "Batch_folios-" + "-".join(labels)
    else:
        base = f"Batch_folios-{labels[0]}-{labels[-1]}_{len(labels)}"
    # Version suffix if a previous push of the same logical batch exists.
    name = base
    version = 2
    while (root / name).exists():
        name = f"{base}_v{version}"
        version += 1
    return name


def push_to_qa(batch_id, batch, folios):
    """Write a finished batch into the QA delivery root.

    The QA ingester treats every folder directly under its root as one batch and reads the
    folios from the ZIPs inside it, so this writes
    ``<QA_DELIVERY_ROOT>/Batch_folio-<n>/delivery.zip`` holding each folio's values CSV,
    coordinate CSV and rendered page images, plus the batch manifest. The folder is named
    after the folio number(s) for clarity in QA Allocation.
    """
    root = qa_delivery_root()
    batch_name = _qa_batch_name(folios, root)
    target = root / batch_name
    target.mkdir(parents=True, exist_ok=True)
    manifest = {"batch_id": batch_id, "version": "current", "batch_name": batch_name,
                "source_ids": batch["source_ids"], "completed": batch["completed"],
                "errors": batch["errors"], "schema_hash": batch["schema_hash"],
                "revisions": {f["source_id"]: f["revision"] for f in folios}}
    atomic_write(target / "delivery.zip", qa_batch_zip(folios, manifest, read_page))
    # Record the QA folder name on the batch so deletion can remove it precisely.
    try:
        store.call("update_batch", id=batch_id, changes={"qa_batch_name": batch_name})
    except Exception:
        # Non-fatal: the file is already written; deletion falls back to the old name.
        pass
    return {"batch": batch_name, "folder": str(target), "zip": "delivery.zip", "folios": len(folios)}


def delete_batch_files(batch_id, batch):
    """Remove a deleted batch's disk artifacts and its QA delivery folder.

    The QA workspace ingests every folder directly under its delivery root, so
    dropping its folder and re-running ``qa_ingest.py`` (automatic via the systemd
    path unit on the VM) removes the batch from QA.
    """
    shutil.rmtree(RESULTS / batch_id, ignore_errors=True)
    qa_name = batch.get("qa_batch_name")
    if qa_name:
        shutil.rmtree(qa_delivery_root() / qa_name, ignore_errors=True)
    else:
        # Backward compat for batches pushed before folio-based naming existed.
        shutil.rmtree(qa_delivery_root() / f"Batch_{batch_id[:8]}", ignore_errors=True)


def delete_source_files(result):
    """Remove a source's stored pages and every dependent result or QA copy."""
    source_id = result["source"]["id"]
    source_root = (SOURCES / source_id).resolve()
    if source_root.parent == SOURCES.resolve():
        shutil.rmtree(source_root, ignore_errors=True)

    warnings = []
    for batch in result["deleted_batches"]:
        delete_batch_files(batch["id"], batch)

    for batch in result["updated_batches"]:
        batch_id = batch["id"]
        shutil.rmtree(RESULTS / batch_id / source_id, ignore_errors=True)
        if batch.get("downloads_ready"):
            try:
                batch_root = RESULTS / batch_id
                batch_root.mkdir(parents=True, exist_ok=True)
                extracted = store.call("folios", batch_id=batch_id, version="extracted")
                manifest = {"batch_id": batch_id, "version": "extracted",
                            "completed": batch.get("completed", []),
                            "errors": batch.get("errors", {}),
                            "schema_hash": batch.get("schema_hash", ""),
                            "source_ids": batch.get("source_ids", []),
                            "review_required": True}
                atomic_write(batch_root / "extracted.zip", batch_zip(extracted, manifest))
                atomic_write(batch_root / "manifest.json",
                             json.dumps(manifest, indent=2).encode())
            except Exception as error:
                warnings.append(f"Could not refresh extracted exports for batch {batch_id}: {error}")

        qa_root = qa_delivery_root()
        qa_name = batch.get("qa_batch_name")
        if not qa_name:
            legacy_name = f"Batch_{batch_id[:8]}"
            if (qa_root / legacy_name).exists():
                qa_name = legacy_name
        had_qa_delivery = bool(qa_name and (qa_root / qa_name).exists())
        if had_qa_delivery:
            shutil.rmtree(qa_root / qa_name, ignore_errors=True)
            try:
                store.call("update_batch", id=batch_id, changes={"qa_batch_name": None})
                remaining = store.call("folios", batch_id=batch_id, version="current")
                if remaining:
                    current = store.call("batch", id=batch_id)
                    push_to_qa(batch_id, current, remaining)
            except Exception as error:
                warnings.append(f"Could not rebuild QA delivery for batch {batch_id}: {error}")

    return warnings


def ingest_pdf(filename, content, preferred_id=None):
    from pdf_to_folio import convert_pdf
    digest = hashlib.sha256(content).hexdigest()
    source_id = preferred_id or (re.sub(r"[^A-Za-z0-9_-]", "_", Path(filename).stem)[:50] + "-" + digest[:12])
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", source_id):
        raise ValueError("Invalid source ID")
    root = SOURCES / source_id / digest
    root.mkdir(parents=True, exist_ok=True)
    pdf = root / "source.pdf"
    atomic_write(pdf, content)
    try:
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, check=True, timeout=30).stdout
    except (subprocess.SubprocessError, OSError) as error:
        raise ValueError("PDF could not be read; install Poppler and check for corruption or encryption") from error
    count = int(next(line for line in info.splitlines() if line.startswith("Pages:")).split()[1])
    if not 1 <= count <= 200:
        raise ValueError("PDF must contain 1-200 pages")
    target = root / "pages" / "source"
    if not target.exists():
        convert_pdf(pdf, root / "pages")
    source = {"id": source_id, "filename": Path(filename).name, "kind": "pdf", "hash": digest,
              "page_count": count, "pages_path": str(target), "pdf_path": str(pdf)}
    return store.call("put_source", source=source)


def ingest_folio(folio_name, files):
    return store.call("put_source", source=ingest_images(folio_name, files, str(SOURCES)))


def _reextract(batch_id, source_id, entry_id, revision, lineage_id):
    folio = store.call("folio", batch_id=batch_id, source_id=source_id)
    if folio["revision"] != revision:
        store.call("record_history_event", source_id=source_id, batch_id=batch_id,
                   event_type="entry_reextract_abandoned", actor="worker",
                   details={"entry_id": entry_id, "reason": "revision_changed",
                            "lineage_id": lineage_id})
        return {"error": "Revision changed; retry from refreshed page"}
    entry = next(e for e in folio["entries"] if e["id"] == entry_id)
    try:
        entry["reasons"] = []
        directory = Path(folio["directory"]) / "pages"
        entry["signals"] = entry_signals(entry, folio["pages"], directory)
        result, usage = extract_entry(
            entry, folio, directory, model_audit_reporter(batch_id, source_id),
            {"lineage_id": lineage_id, "revision": revision, "operation": "entry_reextract",
             "phase": "entry_capture", "entry_id": entry_id, "entry_type": entry.get("entry_type"),
             "page_numbers": sorted({region["page"] for region in entry["regions"]})})
    except Exception as error:
        import traceback
        traceback.print_exc()
        result = entry
        result["reasons"] = ["ENTRY_EXTRACTION_FAILED"]
        result["extraction_error"] = type(error).__name__
        result["attributes"] = {}
        result["field_evidence"] = {}
        result["relationships"] = []
    saved = store.call("review", batch_id=batch_id, source_id=source_id, revision=revision,
                       action_id=uuid.uuid4().hex, reviewer="extraction-worker",
                       action={"kind": "reextract_result", "entry_id": entry_id, "entry": result})
    store.call("record_history_event", source_id=source_id, batch_id=batch_id,
               event_type="entry_reextract_completed", actor="worker",
               details={"entry_id": entry_id, "extraction_error": result.get("extraction_error", ""),
                        "lineage_id": lineage_id})
    return saved


def reextract(batch_id, source_id, entry_id, revision):
    worker_id = uuid.uuid4().hex
    lineage_id = uuid.uuid4().hex
    cancellations[worker_id] = threading.Event()
    store.call("record_history_event", source_id=source_id, batch_id=batch_id,
               event_type="entry_reextract_started", actor="worker",
               details={"entry_id": entry_id, "revision": revision, "lineage_id": lineage_id})
    threading.Thread(target=_reextract,
                     args=(batch_id, source_id, entry_id, revision, lineage_id), daemon=True).start()
    return worker_id


def build():
    frontend = ROOT / "frontend" / "dist"
    qa_workspace = Path(os.getenv("QA_WEB_ROOT", ROOT.parent / "lpsdemointelligentqa"))
    return create_app(
        lambda operation, **args: store.call(operation, **args),
        launch_batch,
        ingest_pdf,
        reextract,
        cancel_batch,
        read_artifact,
        frontend=str(frontend) if frontend.exists() else None,
        ingest_folio=ingest_folio,
        push_to_qa=push_to_qa,
        delete_batch=delete_batch_files,
        delete_source=delete_source_files,
        qa_workspace=str(qa_workspace) if qa_workspace.is_dir() else None,
    )


if __name__ == "__main__":
    import uvicorn
    if not (ROOT / "frontend" / "dist").exists():
        print("WARNING: frontend/dist is missing. Run 'npm run build' in frontend/ first, "
              "otherwise the API works but no UI is served.")
    if not os.getenv("GEMINI_API_KEY"):
        print("WARNING: GEMINI_API_KEY is not set. Extraction will fail when a batch is started.")
    print(f"State DB:  {STATE_PATH}")
    print(f"Artifacts: {ARTIFACTS}")
    uvicorn.run(build(), host=os.getenv("FOLIO_HOST", "0.0.0.0"), port=int(os.getenv("FOLIO_PORT", "8080")))
