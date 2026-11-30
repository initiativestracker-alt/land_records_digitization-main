"""Authenticated same-origin React UI, API, images, and revision-safe downloads."""

import asyncio
import base64
from functools import partial
import json
import logging
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit
import uuid

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .export import batch_zip, coordinates_csv_bytes, csv_bytes
from .manual import manual_xlsx_bytes
from .schema import capture_schema
from .store import Conflict
from .annotations import annotated_attributes

logger = logging.getLogger(__name__)


class BatchRequest(BaseModel):
    source_ids: list[str] = Field(min_length=1, max_length=500)
    use_model: bool = True


class ReviewRequest(BaseModel):
    revision: int = Field(ge=1)
    action_id: str = Field(min_length=8, max_length=100)
    action: dict


def create_app(state_call, launch_batch, ingest_pdf, reextract, cancel_batch, read_artifact, frontend=None, ingest_folio=None, push_to_qa=None, delete_batch=None, delete_source=None, qa_workspace=None):
    username, password = os.environ.get("APP_USERNAME"), os.environ.get("APP_PASSWORD")
    if not username or not password or len(password) < 16:
        raise RuntimeError("APP_USERNAME and a strong APP_PASSWORD must be configured")
    app = FastAPI(title="Folio capture", docs_url=None, redoc_url=None, openapi_url=None)

    async def call(operation, **args):
        try:
            return await asyncio.to_thread(partial(state_call, operation, **args))
        except Conflict as error:
            raise HTTPException(409, str(error)) from error
        except KeyError as error:
            raise HTTPException(404, "Record not found") from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.middleware("http")
    async def credentials(request: Request, next_handler):
        valid = False
        header = request.headers.get("authorization", "")
        try:
            if header.startswith("Basic "):
                name, given = base64.b64decode(header[6:], validate=True).decode().split(":", 1)
                valid = secrets.compare_digest(name.encode(), username.encode()) & secrets.compare_digest(given.encode(), password.encode())
        except (ValueError, UnicodeError):
            pass
        if not valid:
            return Response("Authentication required", 401, headers={"WWW-Authenticate": 'Basic realm="Folio capture", charset="UTF-8"', "Cache-Control": "no-store"})
        request.state.reviewer = username
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if origin and (urlsplit(origin).netloc != request.headers.get("host") or urlsplit(origin).scheme not in {"https", "http"}):
                return Response("Cross-origin mutation rejected", 403)
            if request.method == "OPTIONS":
                return Response("Cross-origin access disabled", 403)
        response = await next_handler(request)
        response.headers.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY"})
        return response

    @app.get("/api/schema")
    async def schema():
        return capture_schema()

    @app.get("/api/sources")
    async def sources():
        return [{k: source.get(k) for k in ["id", "filename", "folio_name", "kind", "hash", "page_count", "uploaded_at", "numbering_gaps"]} for source in await call("sources")]

    @app.get("/api/sources/{source_id}/history")
    async def source_history(source_id: str):
        return await call("source_history", id=source_id)

    @app.post("/api/sources/folio")
    async def upload_folio(folio_name: str = Form(...), files: list[UploadFile] = File(...)):
        if ingest_folio is None: raise HTTPException(503, "Image folio ingestion is unavailable")
        if not 1 <= len(files) <= 200: raise HTTPException(422, "A folio must contain 1–200 JPEG pages")
        pages, total = [], 0
        for file in files:
            content = bytearray()
            while chunk := await file.read(1024 * 1024):
                total += len(chunk)
                if total > 50 * 1024 * 1024: raise HTTPException(413, "An image folio must be at most 50 MB")
                content.extend(chunk)
            pages.append((file.filename or "", bytes(content)))
        try:
            source = await asyncio.to_thread(ingest_folio, folio_name, pages)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return {k: source.get(k) for k in ["id", "filename", "folio_name", "kind", "hash", "page_count", "uploaded_at", "numbering_gaps"]}

    @app.post("/api/sources")
    async def upload(files: list[UploadFile] = File(...)):
        if len(files) > 50: raise HTTPException(413, "Upload at most 50 PDFs at a time")
        results = []
        for file in files:
            content = bytearray()
            while chunk := await file.read(1024 * 1024):
                content.extend(chunk)
                if len(content) > 50 * 1024 * 1024:
                    raise HTTPException(413, "Each PDF must be at most 50 MB")
            if b"%PDF-" not in content[:1024]: raise HTTPException(422, "Expected a PDF document")
            try:
                source = await asyncio.to_thread(ingest_pdf, file.filename or "upload.pdf", bytes(content))
                results.append({k: source.get(k) for k in ["id", "filename", "hash", "page_count", "uploaded_at"]})
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
        return results

    @app.delete("/api/sources/{source_id}")
    async def delete_uploaded_source(source_id: str, request: Request):
        if delete_source is None:
            raise HTTPException(503, "Source deletion is not configured")
        result = await call("delete_source", id=source_id, actor=request.state.reviewer)
        try:
            warnings = await asyncio.to_thread(delete_source, result) or []
        except Exception:
            logger.exception("Source %s was deleted from state but artifact cleanup failed", source_id)
            warnings = ["Source records were deleted, but some stored files may remain. Contact an administrator."]
        return {"deleted": source_id, "deleted_batches": len(result["deleted_batches"]),
                "updated_batches": len(result["updated_batches"]), "warnings": warnings}

    @app.get("/api/batches")
    async def batches():
        return await call("batches")

    @app.post("/api/batches", status_code=202)
    async def start(body: BatchRequest, request: Request):
        batch = await call("create_batch", source_ids=body.source_ids, use_model=body.use_model,
                           actor=request.state.reviewer)
        try:
            worker_id = await asyncio.to_thread(launch_batch, batch["id"], batch["attempt"], body.use_model)
            return await call("update_batch", id=batch["id"], changes={"worker_id": worker_id})
        except Exception:
            await call("update_batch", id=batch["id"], changes={"status": "interrupted"})
            raise

    @app.get("/api/batches/{batch_id}")
    async def batch(batch_id: str):
        return await call("batch", id=batch_id)

    @app.post("/api/batches/{batch_id}/resume", status_code=202)
    async def resume(batch_id: str, request: Request):
        batch = await call("resume_batch", id=batch_id, actor=request.state.reviewer)
        try:
            worker_id = await asyncio.to_thread(launch_batch, batch_id, batch["attempt"],
                                                batch.get("use_model", True))
            return await call("update_batch", id=batch_id, changes={"worker_id": worker_id})
        except Exception:
            await call("update_batch", id=batch_id, changes={"status": "interrupted"})
            raise

    @app.post("/api/batches/{batch_id}/interrupt")
    async def interrupt(batch_id: str, request: Request):
        batch = await call("batch", id=batch_id)
        await asyncio.to_thread(cancel_batch, batch)
        return await call("update_batch", id=batch_id,
                          changes={"status": "interrupted", "attempt": batch["attempt"] + 1},
                          actor=request.state.reviewer)

    @app.get("/api/batches/{batch_id}/folios")
    async def folios(batch_id: str):
        values = await call("folios", batch_id=batch_id)
        return [{"source_id": f.get("source_id", ""), "source_filename": f.get("source_filename", ""),
                 "folio_name": f.get("folio_name"), "metadata": f.get("metadata", {}),
                 "revision": f.get("revision", 0), "entries": len(f.get("entries", [])),
                 "reviewed": sum(e.get("review_status") == "reviewed" for e in f.get("entries", [])),
                 "issues": len(f.get("issues", [])), "elapsed_seconds": f.get("elapsed_seconds")} for f in values]

    @app.get("/api/batches/{batch_id}/folios/{source_id}")
    async def folio(batch_id: str, source_id: str):
        value = await call("folio", batch_id=batch_id, source_id=source_id)
        value["annotations"] = await asyncio.to_thread(annotated_attributes, value)
        return value

    @app.post("/api/batches/{batch_id}/folios/{source_id}/review")
    async def review(batch_id: str, source_id: str, body: ReviewRequest, request: Request):
        if body.action.get("kind") == "reextract_result":
            raise HTTPException(422, "Extraction results can only be submitted by the private worker")
        value = await call("review", batch_id=batch_id, source_id=source_id, revision=body.revision,
                           action_id=body.action_id, action=body.action, reviewer=request.state.reviewer)
        value["annotations"] = await asyncio.to_thread(annotated_attributes, value)
        return value

    @app.post("/api/batches/{batch_id}/folios/{source_id}/entries/{entry_id}/reextract", status_code=202)
    async def extract_again(batch_id: str, source_id: str, entry_id: str,
                            body: dict = None):
        use_model = True if body is None else body.get("use_model", True)
        value = await call("folio", batch_id=batch_id, source_id=source_id)
        if not any(e["id"] == entry_id for e in value["entries"]): raise HTTPException(404, "Entry not found")
        task = await asyncio.to_thread(reextract, batch_id, source_id, entry_id, value["revision"], use_model)
        return {"task_id": task, "message": "Extracting the selected source region; refresh to see the proposed attributes."}

    @app.get("/api/batches/{batch_id}/folios/{source_id}/audit")
    async def audit(batch_id: str, source_id: str):
        return await call("audit", batch_id=batch_id, source_id=source_id)

    @app.get("/api/batches/{batch_id}/folios/{source_id}/pages/{page}")
    async def image(batch_id: str, source_id: str, page: int):
        value = await call("folio", batch_id=batch_id, source_id=source_id)
        if not 1 <= page <= len(value["pages"]): raise HTTPException(404, "Page not found")
        path = str(Path(value["directory"]) / "pages" / f"page-{page:04d}.png")
        content = await asyncio.to_thread(read_artifact, path)
        return Response(content, media_type="image/png")

    @app.get("/api/batches/{batch_id}/folios/{source_id}/evidence")
    async def evidence(batch_id: str, source_id: str):
        value = await call("folio", batch_id=batch_id, source_id=source_id)
        return Response(json.dumps(value, ensure_ascii=False, indent=2), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{source_id}-evidence.json"'})

    async def downloadable(batch_id, version):
        if version not in {"extracted", "current", "reviewed"}: raise HTTPException(422, "Unknown export version")
        batch = await call("batch", id=batch_id)
        if not batch["downloads_ready"]: raise HTTPException(409, "Extraction exports are not published yet")
        return batch

    def require_reviewed(values):
        if any(e.get("review_status") != "reviewed" for f in values for e in f["entries"]):
            raise HTTPException(409, "Review is not complete")

    @app.get("/api/batches/{batch_id}/folios/{source_id}/csv")
    async def download_folio(batch_id: str, source_id: str, version: str = "extracted"):
        await downloadable(batch_id, version)
        value = await call("folio", batch_id=batch_id, source_id=source_id, version=version)
        if version == "reviewed": require_reviewed([value])
        content = (await asyncio.to_thread(read_artifact, str(Path(value["directory"]) / "extracted.csv"))
                   if version == "extracted" else csv_bytes(value))
        batch = await call("batch", id=batch_id)
        source_filename = batch.get("sources", {}).get(source_id, {}).get("filename", source_id)
        stem = Path(source_filename).stem or source_id
        return Response(content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.csv"'})

    @app.get("/api/batches/{batch_id}/folios/{source_id}/coordinates")
    async def download_coordinates(batch_id: str, source_id: str, version: str = "current"):
        await downloadable(batch_id, version)
        value = await call("folio", batch_id=batch_id, source_id=source_id, version=version)
        batch = await call("batch", id=batch_id)
        source_filename = batch.get("sources", {}).get(source_id, {}).get("filename", source_id)
        stem = Path(source_filename).stem or source_id
        content = await asyncio.to_thread(coordinates_csv_bytes, [value])
        return Response(content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{stem}-coordinates.csv"'})

    @app.get("/api/batches/{batch_id}/download")
    async def download_batch(batch_id: str, version: str = "extracted", format: str = "csv"):
        batch = await downloadable(batch_id, version)
        if format not in {'csv', 'manual'}:
            raise HTTPException(422, 'Unknown export format')
        if format == 'manual':
            values = await call('folios', batch_id=batch_id, version=version)
            if version == 'reviewed':
                if batch['errors'] or len(batch['completed']) != len(batch['source_ids']):
                    raise HTTPException(409, 'Finish every selected folio before downloading a reviewed batch')
                require_reviewed(values)
            content = await asyncio.to_thread(manual_xlsx_bytes, values)
            return Response(content, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                headers={'Content-Disposition':f'attachment; filename="manual-capture-{batch_id[:8]}-{version}.xlsx"'})
        if version == "extracted":
            content = await asyncio.to_thread(read_artifact, f"/artifacts/results/{batch_id}/extracted.zip")
            return Response(content, media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="folios-{batch_id[:8]}-extracted.zip"'})
        if version == "reviewed" and (batch["errors"] or len(batch["completed"]) != len(batch["source_ids"])):
            raise HTTPException(409, "Finish every selected folio before downloading a reviewed batch")
        values = await call("folios", batch_id=batch_id, version=version)
        if version == "reviewed": require_reviewed(values)
        manifest = {"batch_id": batch_id, "version": version, "source_ids": batch["source_ids"],
                    "completed": batch["completed"], "errors": batch["errors"],
                    "review_required": version != "reviewed", "schema_hash": batch["schema_hash"],
                    "revisions": {f["source_id"]: f["revision"] for f in values}}
        return Response(batch_zip(values, manifest), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="folios-{batch_id[:8]}-{version}.zip"'})

    @app.post("/api/batches/{batch_id}/push-to-qa")
    async def push_qa(batch_id: str):
        if push_to_qa is None: raise HTTPException(503, "QA delivery is not configured")
        batch = await downloadable(batch_id, "current")
        values = await call("folios", batch_id=batch_id, version="current")
        return await asyncio.to_thread(push_to_qa, batch_id, batch, values)

    @app.delete("/api/batches/{batch_id}")
    async def delete(batch_id: str, request: Request):
        batch = await call("delete_batch", id=batch_id, actor=request.state.reviewer)
        warnings = []
        if delete_batch is not None:
            try:
                await asyncio.to_thread(delete_batch, batch_id, batch)
            except Exception:
                logger.exception("Batch %s was deleted from state but artifact cleanup failed", batch_id)
                warnings.append("Batch records were deleted, but some stored files may remain. Contact an administrator.")
        return {"deleted": batch_id, "warnings": warnings}

    frontend = Path(frontend or Path(__file__).resolve().parent.parent / "frontend/dist")
    if (frontend / "assets").exists():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

    # The Intelligent QA workspace is a separate static site; expose it under /qa so
    # the sidebar link resolves. Registered before the SPA catch-all so it wins.
    if qa_workspace and Path(qa_workspace).is_dir():
        app.mount("/qa", StaticFiles(directory=qa_workspace, html=True), name="qa")

    @app.get("/{path:path}")
    async def ui(path: str):
        if path.startswith("api/"): raise HTTPException(404, "Endpoint not found")
        if not (frontend / "index.html").exists(): return Response("Build the React frontend first", 503)
        return FileResponse(frontend / "index.html")

    return app
