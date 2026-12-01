"""One CSV per source folio, plus a lossless evidence JSON and batch ZIP."""

import csv
import io
import json
import os
import re
from copy import deepcopy
from pathlib import Path
import zipfile

from .annotations import locate
from .manual import complete_capture
from .schema import capture_schema
from .sources import entry_page_numbers, entry_image_names
from .vision import RENDER_DPI

META_COLUMNS = ["source_id", "source_filename", "folio_name", "folio_number", "county", "register_type",
                "first_registration_date", "edition", "opened_date", "prior_folio",
                "entry_id", "parent_entry_id", "record_kind", "register_part", "entry_type",
                "source_pages", "cancellation_status", "review_status", "reason_codes",
                "revision", "scope", "folio_issues", "local_relationships"]


def csv_bytes(folio):
    schema = capture_schema()
    columns = META_COLUMNS + [f"{table}.{field}" for table, fields in schema["tables"].items()
                              for field in fields] + [table for table in schema["tables"]]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    for entry in folio["entries"]:
        row = {k: folio.get("metadata", {}).get(k, "") for k in META_COLUMNS}
        row.update({"source_id": folio["source_id"], "source_filename": folio["source_filename"],
                    "folio_name": folio.get("folio_name", Path(folio["source_filename"]).stem),
                    "entry_id": entry["id"], "parent_entry_id": entry.get("parent_id", ""),
                    "record_kind": entry.get("record_kind", "entry"),
                    "register_part": entry.get("register_part", ""), "entry_type": entry["entry_type"],
                    "source_pages": json.dumps(entry_page_numbers(folio, entry)),
                    "cancellation_status": entry.get("status", ""),
                    "review_status": entry.get("review_status", "needs_review"),
                    "reason_codes": json.dumps(entry.get("reasons", [])),
                    "revision": folio["revision"], "scope": "supplied_pages",
                    "folio_issues": json.dumps(folio.get("issues", []), ensure_ascii=False),
                    "local_relationships": json.dumps(entry.get("relationships", []), ensure_ascii=False)})
        attrs = entry.get("attributes", {}) if entry.get("status", "") == "" else {}
        for table, fields in schema["tables"].items():
            records = attrs.get(table, [])
            row[table] = json.dumps(records, ensure_ascii=False) if records else ""
            for field in fields:
                values = [record.get(field, "") for record in records]
                row[f"{table}.{field}"] = (values[0] if len(values) == 1 else
                                           json.dumps(values, ensure_ascii=False) if values else "")
        # Suppression applies to body/margin attributes, not record identity and status.
        row["FT_FOLIO_TEXT.FT_ENTRY_TEXT_TYPE_NAME"] = entry["entry_type"]
        row["FT_FOLIO_TEXT.IS_ENTRY_STRIKETHROUGH"] = entry.get("status", "")
        row["FT_FOLIO_TEXT.FOLIO_IMAGE_FILENAME"] = ";".join(entry_image_names(folio, entry) or [
            f"{folio['source_id']}/page-{p:04d}.pdf" for p in sorted({r["page"] for r in entry["regions"]})])
        writer.writerow({k: "" if v is None else v for k, v in row.items()})
    return b"\xef\xbb\xbf" + stream.getvalue().encode("utf-8")


COORDINATE_COLUMNS = ["source_filename", "folio_name", "source_page_number", "page", "entry_id",
                      "entry_type", "entry_number", "table", "record_index", "field", "value",
                      "basis", "quote", "x0_pt", "y0_pt", "x1_pt", "y1_pt"]


def box_points(box, width_px, height_px):
    """Convert a 0-1000 page box to PDF points using the rendered page's pixel size."""
    scale_x = width_px * 72 / RENDER_DPI / 1000
    scale_y = height_px * 72 / RENDER_DPI / 1000
    return [round(box[0] * scale_x, 2), round(box[1] * scale_y, 2),
            round(box[2] * scale_x, 2), round(box[3] * scale_y, 2)]


def coordinates_csv_bytes(folios):
    """Per-field source geometry in PDF points, matching the manual workbook values."""
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=COORDINATE_COLUMNS)
    writer.writeheader()
    for folio in sorted(folios, key=lambda f: f["source_id"]):
        pages = folio["pages"]
        for original in sorted(folio["entries"], key=lambda e: (
                min((r["page"] for r in e["regions"]), default=0),
                min((r["box"][1] for r in e["regions"]), default=0))):
            entry = complete_capture(deepcopy(original), folio["source_id"], entry_image_names(folio, original))
            attributes = entry.get("attributes", {}) if not entry.get("status") else {}
            evidence = entry.get("field_evidence", {})
            for table in sorted(attributes):
                for index, record in enumerate(attributes[table]):
                    for field in sorted(record):
                        if field.startswith("_") or record[field] in (None, ""):
                            continue
                        found = evidence.get(f"{table}[{index}].{field}", {})
                        for source in found.get("sources") or [None]:
                            row = {"source_filename": folio["source_filename"],
                                   "folio_name": folio.get("folio_name", ""), "page": "",
                                   "source_page_number": "", "entry_id": entry["id"],
                                   "entry_type": entry["entry_type"],
                                   "entry_number": entry.get("page_entry_number", ""),
                                   "table": table, "record_index": index, "field": field,
                                   "value": record[field], "basis": found.get("basis", ""),
                                   "quote": "", "x0_pt": "", "y0_pt": "", "x1_pt": "", "y1_pt": ""}
                            if source:
                                page = source["page"]
                                tesseract = pages[page - 1].get("tesseract", {})
                                width, height = tesseract.get("width"), tesseract.get("height")
                                row.update({"quote": source.get("quote", ""), "page": page,
                                            "source_page_number": pages[page - 1].get("source_page_number", page)})
                                if width and height:
                                    coordinate_box = source["box"]
                                    locations = locate(
                                        source,
                                        record[field] if found.get("basis") == "observed" else "",
                                        pages[page - 1])
                                    ocr_boxes = [item["box"] for item in locations if item["locator"] == "ocr"]
                                    if len(ocr_boxes) == 1:
                                        coordinate_box = ocr_boxes[0]
                                    (row["x0_pt"], row["y0_pt"], row["x1_pt"], row["y1_pt"]
                                     ) = box_points(coordinate_box, width, height)
                            writer.writerow(row)
    return b"\xef\xbb\xbf" + stream.getvalue().encode("utf-8")


def entry_regions_csv_bytes(folios):
    """Entry boundary geometry for QA, kept separate from field evidence boxes."""
    columns = ["source_filename", "folio_name", "page", "source_page_number",
               "entry_id", "entry_type", "entry_number", "region_index",
               "x0_pt", "y0_pt", "x1_pt", "y1_pt"]
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    for folio in sorted(folios, key=lambda f: f["source_id"]):
        pages = folio["pages"]
        for original in sorted(folio["entries"], key=lambda e: (
                min((r["page"] for r in e["regions"]), default=0),
                min((r["box"][1] for r in e["regions"]), default=0))):
            entry = complete_capture(deepcopy(original), folio["source_id"], entry_image_names(folio, original))
            for index, region in enumerate(entry.get("regions", [])):
                page = region.get("page")
                if not isinstance(page, int) or not 1 <= page <= len(pages):
                    continue
                tesseract = pages[page - 1].get("tesseract", {})
                width, height = tesseract.get("width"), tesseract.get("height")
                box = region.get("box")
                if not width or not height or not box or len(box) != 4:
                    continue
                row = {
                    "source_filename": folio["source_filename"],
                    "folio_name": folio.get("folio_name", ""),
                    "page": page,
                    "source_page_number": pages[page - 1].get("source_page_number", page),
                    "entry_id": entry["id"],
                    "entry_type": entry["entry_type"],
                    "entry_number": entry.get("page_entry_number", ""),
                    "region_index": index,
                }
                (row["x0_pt"], row["y0_pt"], row["x1_pt"], row["y1_pt"]
                 ) = box_points(box, width, height)
                writer.writerow(row)
    return b"\xef\xbb\xbf" + stream.getvalue().encode("utf-8")


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique temp name: a shared model cache lets two runs of the same document write the same file.
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


def batch_zip(folios, manifest):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for folio in folios:
            archive.writestr(f"{folio['source_id']}.csv", csv_bytes(folio))
            archive.writestr(f"{folio['source_id']}-coordinates.csv", coordinates_csv_bytes([folio]))
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return out.getvalue()


HASH_SUFFIX = re.compile(r"-[0-9a-f]{12}$")


def qa_base(source_id):
    """The folio base the QA ingester derives: the source id without its content hash."""
    return HASH_SUFFIX.sub("", source_id)


def qa_batch_zip(folios, manifest, read_page):
    """Delivery for the QA workspace: values, coordinates and page images per folio.

    ``read_page(directory, page)`` returns the PNG bytes of one rendered page. Page images
    are named ``{base}_p{page}.png`` so the QA ingester groups them with the folio's
    ``{source_id}.csv`` and ``{source_id}-coordinates.csv``: it strips the producer's
    ``-<12 hex>`` hash from a CSV base but not from a name ending in ``_p{n}``, so the
    images use the already-stripped base.
    """
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for folio in folios:
            archive.writestr(f"{folio['source_id']}.csv", csv_bytes(folio))
            archive.writestr(f"{folio['source_id']}-coordinates.csv", coordinates_csv_bytes([folio]))
            archive.writestr(f"{folio['source_id']}-entry-regions.csv",
                             entry_regions_csv_bytes([folio]))
            base = qa_base(folio["source_id"])
            for page in range(1, len(folio["pages"]) + 1):
                archive.writestr(f"{base}_p{page}.png", read_page(folio["directory"], page))
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return out.getvalue()
