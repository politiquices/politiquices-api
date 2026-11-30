import hashlib
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Set

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from cache import all_entities_info
from sparql import get_all_relationships_paginated, get_relationship_by_url, get_total_relationships_count

router = APIRouter(prefix="/annotator", tags=["annotator"])

# kept alongside the rest of the annotation tooling and its output
# (nlp_extraction/annotations/jsonl/), not scattered between the API and nlp_extraction repos.
# annotations.jsonl gets deleted by nlp_extraction/annotations/release/build_release.py once its rows
# are folded into a release -- see load_release_annotated_ids() below for why _annotated_ids
# also has to be seeded from the release itself, not just this file.
ANNOTATIONS_FILE = Path(os.getenv("ANNOTATIONS_FILE", "../nlp_extraction/annotations/jsonl/annotations.jsonl"))
_annotated_ids: Set[str] = set()

# A browser file picker can't hand back an absolute filesystem path (a security
# restriction, not an oversight) -- the API always runs with cwd api/, so the
# pipeline's own results_*/ output lives one level up, discoverable without one.
JSONL_SEARCH_DIR = Path(os.getenv("JSONL_SEARCH_DIR", "../nlp_extraction/scripts"))

# api/ has no runtime dependency on nlp_extraction (separate repo, separate deployment), so this
# duplicates find_latest_release()'s version-sort from
# nlp_extraction/annotations/release/build_release.py rather than importing it.
DATA_RELEASES_DIR = Path(os.getenv("DATA_RELEASES_DIR", "../data-releases"))


def load_existing_annotations() -> None:
    if not ANNOTATIONS_FILE.exists():
        return
    with open(ANNOTATIONS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                if "record_id" in record:
                    _annotated_ids.add(record["record_id"])
            except json.JSONDecodeError:
                pass


def _record_id(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def _find_latest_release(releases_dir: Path) -> Optional[Path]:
    versioned = sorted(
        releases_dir.glob("politiquices_data_v*.jsonl"),
        key=lambda p: [int(n) for n in re.search(r"v(\d+)\.(\d+)", p.name).groups()],
    )
    return versioned[-1] if versioned else None


def load_release_annotated_ids() -> None:
    """Seed _annotated_ids from the current release too, not just ANNOTATIONS_FILE. Once
    build_release.py folds an annotation in and deletes annotations.jsonl (see that script's
    post-build cleanup), the release is the ONLY place that record_id still exists on disk -- a
    server restart after that point must not lose the dedup protection for it, or a previously
    annotated record would be re-served as if unannotated.
    """
    release_path = _find_latest_release(DATA_RELEASES_DIR)
    if release_path is None or not release_path.exists():
        return
    with open(release_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                if "url" in record:
                    _annotated_ids.add(_record_id(record["url"]))
            except json.JSONDecodeError:
                pass


# Load on module import so IDs are ready before any request arrives -- both sources, since
# either one alone can be incomplete (see load_release_annotated_ids()'s docstring).
load_existing_annotations()
load_release_annotated_ids()


def _compute_entropy(scores: dict) -> float:
    entropy = 0.0
    for p in scores.values():
        if p > 0:
            entropy -= p * math.log2(p)
    return round(entropy, 4)


def _normalize_sparql_record(e: dict) -> dict:
    ent1_id = e["ent1"]["value"].split("/")[-1]
    ent2_id = e["ent2"]["value"].split("/")[-1]
    arquivo_url = e["arquivo_doc"]["value"]
    return {
        "record_id": _record_id(arquivo_url),
        "source": "sparql",
        "arquivo_url": arquivo_url,
        "original_url": e.get("publisher", {}).get("value", ""),
        "date": e.get("date", {}).get("value", "")[:10],
        "title": e.get("title", {}).get("value", ""),
        "paragraph_text": e.get("description", {}).get("value", ""),
        "domain": e.get("creator", {}).get("value", ""),
        "rel_type": e.get("rel_type", {}).get("value", "other"),
        "ent1_id": ent1_id,
        "ent1_str": e.get("ent1_str", {}).get("value", ""),
        "ent1_img": all_entities_info.get(ent1_id, {}).get("image_url", ""),
        "ent2_id": ent2_id,
        "ent2_str": e.get("ent2_str", {}).get("value", ""),
        "ent2_img": all_entities_info.get(ent2_id, {}).get("image_url", ""),
        "predicted_scores": None,
        "uncertainty_score": None,
    }


def _normalize_jsonl_record(record: dict) -> dict:
    entities = record.get("entities", [])
    ent1 = entities[0] if len(entities) > 0 else {}
    ent2 = entities[1] if len(entities) > 1 else {}

    ent1_wikidata = ent1.get("wikidata", "")
    ent2_wikidata = ent2.get("wikidata", "")
    # wikidata field can be a plain URI string or {"wiki_id": "...", "label": "...", "aliases": [...]}
    if isinstance(ent1_wikidata, dict):
        ent1_wikidata = ent1_wikidata.get("wiki_id", "")
    if isinstance(ent2_wikidata, dict):
        ent2_wikidata = ent2_wikidata.get("wiki_id", "")
    ent1_id = ent1_wikidata.split("/")[-1] if ent1_wikidata else ""
    ent2_id = ent2_wikidata.split("/")[-1] if ent2_wikidata else ""

    arquivo_url = record.get("arquivo_url", "")
    predicted_scores = record.get("predicted_scores") or {}
    entropy = _compute_entropy(predicted_scores) if predicted_scores else 0.0

    return {
        "record_id": _record_id(arquivo_url),
        "source": "jsonl",
        "arquivo_url": arquivo_url,
        "original_url": record.get("original_url", ""),
        "date": (record.get("publication_date") or record.get("crawled_date", ""))[:10],
        "title": record.get("title", ""),
        "paragraph_text": record.get("paragraph_text", ""),
        "domain": record.get("domain", ""),
        "rel_type": record.get("predicted_relationship", "other"),
        "ent1_id": ent1_id,
        "ent1_str": ent1.get("name", ""),
        "ent1_img": all_entities_info.get(ent1_id, {}).get("image_url", ""),
        "ent2_id": ent2_id,
        "ent2_str": ent2.get("name", ""),
        "ent2_img": all_entities_info.get(ent2_id, {}).get("image_url", ""),
        "predicted_scores": predicted_scores,
        "uncertainty_score": entropy,
    }


@router.get("/articles")
async def get_articles(
    source: str = Query(..., pattern="^(sparql|jsonl)$"),
    jsonl_path: Optional[str] = Query(None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    sort_by: str = Query(default="default", pattern="^(default|uncertainty)$"),
):
    if source == "sparql":
        total = get_total_relationships_count()
        bindings = get_all_relationships_paginated(offset=offset, limit=limit)
        items = [_normalize_sparql_record(e) for e in bindings]
        return {"total": total, "offset": offset, "items": items}

    if not jsonl_path:
        raise HTTPException(status_code=400, detail="jsonl_path required when source=jsonl")
    path = Path(jsonl_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {jsonl_path}")

    with open(path, encoding="utf-8") as f:
        all_records = [
            r
            for line in f
            if line.strip()
            for r in [json.loads(line)]
            if any(v > 0 for v in (r.get("predicted_scores") or {}).values())
            and _record_id(r.get("arquivo_url", "")) not in _annotated_ids
        ]

    total = len(all_records)

    if sort_by == "uncertainty":
        for r in all_records:
            scores = r.get("predicted_scores") or {}
            r["_entropy"] = _compute_entropy(scores) if scores else 0.0
        all_records.sort(key=lambda r: r["_entropy"], reverse=True)

    page_records = all_records[offset : offset + limit]
    items = [_normalize_jsonl_record(r) for r in page_records]
    return {"total": total, "offset": offset, "items": items}


@router.get("/article")
async def get_article(
    url: str = Query(...),
    source: str = Query(..., pattern="^(sparql|jsonl)$"),
    jsonl_path: Optional[str] = Query(None),
):
    if source == "sparql":
        bindings = get_relationship_by_url(url)
        if not bindings:
            raise HTTPException(status_code=404, detail="Article not found in SPARQL endpoint")
        return _normalize_sparql_record(bindings[0])

    if not jsonl_path:
        raise HTTPException(status_code=400, detail="jsonl_path required when source=jsonl")
    path = Path(jsonl_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"File not found: {jsonl_path}")
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if record.get("arquivo_url") == url:
                return _normalize_jsonl_record(record)
    raise HTTPException(status_code=404, detail="Article not found in JSONL file")


@router.get("/jsonl_files")
async def list_jsonl_files():
    if not JSONL_SEARCH_DIR.is_dir():
        return {"results": []}

    results = []
    for path in JSONL_SEARCH_DIR.glob("*/titles_processed.jsonl"):
        stat = path.stat()
        results.append(
            {
                "path": str(path.resolve()),
                "label": path.parent.name,
                "size_mb": round(stat.st_size / (1024 * 1024), 1),
                "mtime": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    results.sort(key=lambda r: r["mtime"], reverse=True)
    return {"results": results}


@router.get("/entities")
async def search_entities(
    q: str = Query(..., min_length=2),
    limit: int = Query(default=10, ge=1, le=50),
):
    q_lower = q.lower()
    matches = [
        {
            "wiki_id": wiki_id,
            "name": info["name"],
            "image_url": info.get("image_url", ""),
            "nr_articles": info.get("nr_articles", 0),
        }
        for wiki_id, info in all_entities_info.items()
        if q_lower in info.get("name", "").lower()
    ]
    matches.sort(key=lambda x: x["nr_articles"], reverse=True)
    return {"results": matches[:limit]}


class AnnotationPayload(BaseModel):
    record_id: str
    action: str
    source: str
    annotator: str
    arquivo_url: str
    original_url: str = ""
    date: str = ""
    title: str = ""
    paragraph_text: str = ""
    domain: str = ""
    rel_type: str
    ent1_id: str
    ent1_str: str
    ent2_id: str
    ent2_str: str
    original_rel_type: str
    original_ent1_id: str
    original_ent2_id: str
    predicted_scores: Optional[dict] = None
    overwrite: bool = False


def _drop_existing_annotation(record_id: str) -> None:
    """Rewrite ANNOTATIONS_FILE without any line for record_id.

    load_annotations() in build_release.py keeps the first line it sees per
    (url, ent1_q, ent2_q) key, so simply appending a corrected annotation
    behind an older one for the same record would silently lose the
    correction at release time. Overwriting must instead leave at most one
    line per record_id -- a no-op when the prior annotation already got
    folded into a release and deleted from this file (build_release.py's
    update-in-place logic handles that case on its own).
    """
    if not ANNOTATIONS_FILE.exists():
        return
    with open(ANNOTATIONS_FILE, encoding="utf-8") as f:
        lines = f.readlines()
    kept = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            kept.append(line)
            continue
        if record.get("record_id") != record_id:
            kept.append(line)
    with open(ANNOTATIONS_FILE, "w", encoding="utf-8") as f:
        f.writelines(kept)


@router.post("/annotations")
async def submit_annotation(payload: AnnotationPayload):
    if payload.record_id in _annotated_ids:
        if not payload.overwrite:
            raise HTTPException(status_code=409, detail="Record already annotated")
        _drop_existing_annotation(payload.record_id)

    record = payload.model_dump()
    record.pop("overwrite", None)
    record["annotated_at"] = datetime.now(timezone.utc).isoformat()

    with open(ANNOTATIONS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")

    _annotated_ids.add(payload.record_id)
    return {"status": "ok", "record_id": payload.record_id}


@router.get("/stats")
async def get_stats():
    if not ANNOTATIONS_FILE.exists():
        return {"total_annotated": 0, "total_skipped": 0, "by_rel_type": {}}

    total_annotated = 0
    total_skipped = 0
    by_rel_type: dict = {}

    with open(ANNOTATIONS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
                if record.get("action") == "skip":
                    total_skipped += 1
                else:
                    total_annotated += 1
                    rel = record.get("rel_type", "other")
                    by_rel_type[rel] = by_rel_type.get(rel, 0) + 1
            except json.JSONDecodeError:
                pass

    return {"total_annotated": total_annotated, "total_skipped": total_skipped, "by_rel_type": by_rel_type}
