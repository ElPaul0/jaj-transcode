from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import get_settings, set_work_dir
from app.encoder import (
    FileEncodeOptions,
    batch_to_dict,
    bootstrap_jobs,
    cancel_encodes,
    cancel_job,
    clear_finished_jobs,
    delete_originals,
    ensure_worker,
    generate_thumbnail,
    get_batch,
    get_concurrency,
    global_batch_view,
    jobs_status,
    list_completed_for_replace,
    preview_replace_savings,
    probe_ffmpeg,
    probe_gpu,
    set_concurrency,
    start_batch,
    stop_all_jobs,
)
from app.organize import (
    cancel_organize_job,
    delete_paths as organize_delete_paths,
    get_organize_job,
    start_organize_scan,
)
from app.repair import (
    delete_empty_files,
    delete_reconstructed_originals,
    delete_unrecoverable_files,
    inspect_paths,
    reconstruct_files,
)
from app.scanner import entry_to_dict, scan_videos
from app import session as app_session

APP_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = APP_ROOT / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    app_session.load_session()
    bootstrap_jobs()
    await ensure_worker()
    yield


app = FastAPI(title="jaj-transcode", version="1.2.0", lifespan=lifespan)


class ScanRequest(BaseModel):
    work_dir: str | None = None


class FileOptions(BaseModel):
    denoise: bool = False
    stabilize: bool = False
    cq: int = Field(default=23, ge=18, le=35)
    # auto | encode | remux
    mode: str = "auto"


class EncodeRequest(BaseModel):
    files: list[str]
    options: dict[str, FileOptions] = Field(default_factory=dict)
    default_options: FileOptions = Field(default_factory=FileOptions)


class ReplaceRequest(BaseModel):
    batch_id: str | None = None
    items: list[dict[str, str]] | None = None
    # "delete_original" = garder le .mp4, supprimer la source
    # "cancel" = supprimer le .mp4 encodé, garder l'original
    mode: str = "delete_original"


class RowStateRequest(BaseModel):
    row_state: dict[str, dict] = Field(default_factory=dict)
    ui_filters: dict | None = None


class ConcurrencyRequest(BaseModel):
    max_nvenc: int | None = Field(default=None, ge=1, le=64)
    max_remux: int | None = Field(default=None, ge=1, le=64)


class OrganizeScanRequest(BaseModel):
    work_dir: str | None = None


class OrganizeDeleteRequest(BaseModel):
    work_dir: str | None = None
    files: list[str] = Field(default_factory=list)
    folders: list[str] = Field(default_factory=list)


class RepairPathsRequest(BaseModel):
    work_dir: str | None = None
    files: list[str] = Field(default_factory=list)


class RepairDeleteEmptyRequest(BaseModel):
    work_dir: str | None = None
    files: list[str] = Field(default_factory=list)
    confirm: bool = False


class RepairReconstructRequest(BaseModel):
    work_dir: str | None = None
    files: list[str] = Field(default_factory=list)
    fps: int = Field(default=15, ge=1, le=60)


class RepairDeleteConfirmedRequest(BaseModel):
    work_dir: str | None = None
    files: list[str] = Field(default_factory=list)
    confirm: bool = False


def _resolve_allowed(path_str: str, work_dir: str | None = None) -> Path:
    settings = get_settings()
    base = Path(work_dir or settings.work_dir).resolve()
    target = Path(path_str).resolve()
    try:
        target.relative_to(base)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Chemin hors du répertoire de travail") from e
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Fichier introuvable")
    return target


@app.get("/api/health")
def health():
    settings = get_settings()
    return {
        "ok": True,
        "work_dir": settings.work_dir,
        "ffmpeg": settings.ffmpeg,
        "extensions": sorted(settings.extension_set()),
    }


@app.get("/api/gpu")
def gpu():
    return probe_gpu()


@app.get("/api/ffmpeg")
def ffmpeg_caps():
    return probe_ffmpeg()


@app.get("/api/config")
def config():
    settings = get_settings()
    return {
        "work_dir": settings.work_dir,
        "ffmpeg": settings.ffmpeg,
        "ld_library_path": settings.ld_library_path,
        "extensions": ",".join(sorted(settings.extension_set())),
        "port": settings.port,
        "concurrency": get_concurrency(),
    }


@app.get("/api/concurrency")
def api_get_concurrency():
    return get_concurrency()


@app.put("/api/concurrency")
def api_put_concurrency(body: ConcurrencyRequest):
    return set_concurrency(max_nvenc=body.max_nvenc, max_remux=body.max_remux)


@app.get("/api/session")
def api_session():
    """État unique partagé : scan, sélection, jobs (toutes fenêtres / après reload)."""
    base = app_session.session_public()
    jobs_view = global_batch_view()
    return {
        **base,
        "jobs": jobs_view.get("jobs") or [],
        "jobs_running": jobs_view.get("running", False),
        "jobs_status": jobs_view.get("jobs_status") or jobs_status(),
        "batch_ids": jobs_view.get("batch_ids") or [],
    }


@app.post("/api/session/ui")
def api_session_ui(body: RowStateRequest):
    app_session.set_row_state(body.row_state)
    if body.ui_filters is not None:
        app_session.set_ui_filters(body.ui_filters)
    return {"ok": True, "revision": app_session.revision()}


@app.post("/api/scan")
def scan(body: ScanRequest):
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    set_work_dir(root)
    try:
        entries = scan_videos(root)
    except FileNotFoundError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    remux_n = sum(1 for e in entries if e.action == "remux")
    encode_n = sum(1 for e in entries if e.action == "encode")
    files = [entry_to_dict(e) for e in entries]
    payload = {
        "work_dir": root,
        "count": len(entries),
        "remux_count": remux_n,
        "encode_count": encode_n,
        "files": files,
    }
    # Prépare row_state par défaut pour les nouveaux fichiers
    rows = app_session.get_row_state()
    for f in files:
        path = f["path"]
        if path not in rows:
            rows[path] = {
                "selected": True,
                "denoise": False,
                "stabilize": False,
                "cq": 23,
                "mode": "auto",
            }
    # Retire les chemins qui ne sont plus dans le scan
    keep = {f["path"] for f in files}
    rows = {k: v for k, v in rows.items() if k in keep}
    app_session.set_row_state(rows)
    app_session.set_last_scan(payload)
    return {**payload, "revision": app_session.revision(), "row_state": rows}


@app.get("/api/thumbnail")
def thumbnail(
    path: str = Query(..., description="Chemin absolu du fichier vidéo"),
    work_dir: str | None = Query(None),
):
    resolved = _resolve_allowed(path, work_dir)
    data = generate_thumbnail(str(resolved))
    if not data:
        raise HTTPException(status_code=422, detail="Impossible de générer l'aperçu")
    return Response(content=data, media_type="image/jpeg")


@app.get("/api/jobs")
def jobs():
    return jobs_status()


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel_job(job_id: str):
    result = cancel_job(job_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message", "Annulation impossible"))
    return {**result, "jobs_status": jobs_status()}


@app.post("/api/jobs/stop-all")
def api_stop_all():
    return stop_all_jobs()


@app.post("/api/jobs/clear-finished")
def api_clear_finished():
    return clear_finished_jobs()


@app.post("/api/encode")
async def encode(body: EncodeRequest):
    if not body.files:
        raise HTTPException(status_code=400, detail="Aucun fichier sélectionné")
    settings = get_settings()
    validated: list[str] = []
    opt_map: dict[str, FileEncodeOptions] = {}
    for f in body.files:
        p = _resolve_allowed(f, settings.work_dir)
        validated.append(str(p))
        fo = body.options.get(f) or body.options.get(str(p)) or body.default_options
        mode = (fo.mode or "auto").lower()
        if fo.denoise or fo.stabilize:
            mode = "encode"
        opt_map[str(p)] = FileEncodeOptions(
            denoise=fo.denoise,
            stabilize=fo.stabilize,
            cq=fo.cq,
            mode=mode,
        )
    batch_id = await start_batch(validated, opt_map)
    return {
        "batch_id": batch_id,
        "jobs_status": jobs_status(),
        "session": {
            "jobs": global_batch_view().get("jobs") or [],
            "jobs_running": True,
        },
    }


@app.get("/api/batch/{batch_id}")
def batch_status(batch_id: str):
    if batch_id == "all":
        return global_batch_view()
    batch = get_batch(batch_id)
    if not batch:
        raise HTTPException(status_code=404, detail="Lot inconnu")
    return batch_to_dict(batch)


def _resolve_under_work(path_str: str, work_dir: str) -> Path:
    base = Path(work_dir).resolve()
    target = Path(path_str).resolve()
    try:
        target.relative_to(base)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Chemin hors du répertoire de travail") from e
    return target


@app.post("/api/organize/scan")
def organize_scan(body: OrganizeScanRequest):
    """Lance jaj-organize (photos+vidéos, doublons fichiers/dossiers)."""
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    if body.work_dir:
        set_work_dir(body.work_dir)
    if not Path(root).is_dir():
        raise HTTPException(status_code=400, detail=f"Répertoire introuvable: {root}")
    return start_organize_scan(root)


@app.get("/api/organize/status")
def organize_status(job_id: str | None = None):
    job = get_organize_job(job_id)
    if not job:
        return {"state": "idle", "log": [], "message": "Aucun job"}
    return job


@app.post("/api/organize/cancel")
def organize_cancel(job_id: str | None = None):
    job = cancel_organize_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Aucun job à annuler")
    return job


@app.post("/api/organize/delete")
def organize_delete(body: OrganizeDeleteRequest):
    """Supprime fichiers et/ou dossiers sélectionnés ; met à jour les économies."""
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    files = list(body.files or [])
    folders = list(body.folders or [])
    if not files and not folders:
        raise HTTPException(status_code=400, detail="Rien à supprimer")
    for p in files:
        _resolve_allowed(p, root)
    for p in folders:
        path = _resolve_under_work(p, root)
        if not path.is_dir():
            raise HTTPException(status_code=400, detail=f"Dossier introuvable: {p}")
    results: list[dict] = []
    if folders:
        results.extend(organize_delete_paths(folders, root, recursive_dirs=True))
    if files:
        results.extend(organize_delete_paths(files, root, recursive_dirs=False))
    savings_update = app_session.record_dedup(results)
    return {
        "results": results,
        "deleted": sum(1 for r in results if r.get("deleted")),
        "bytes_freed": sum(int(r.get("bytes") or 0) for r in results if r.get("deleted")),
        "run_savings": savings_update.get("run"),
        "savings": savings_update.get("total") or app_session.get_savings(),
    }


@app.get("/organize")
@app.get("/organize/")
def organize_index():
    index_path = STATIC_DIR / "organize" / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=500, detail="jaj-organize UI manquante")
    return FileResponse(index_path)


@app.get("/api/replace/preview")
def replace_preview(batch_id: str | None = None):
    """Économie potentielle si on remplace les originaux (lecture seule)."""
    return preview_replace_savings(batch_id)


@app.post("/api/replace")
def replace(body: ReplaceRequest):
    items = body.items
    if not items:
        items = list_completed_for_replace(body.batch_id)
    if not items:
        raise HTTPException(status_code=400, detail="Rien à finaliser")
    mode = (body.mode or "delete_original").lower()
    # aliases
    if mode in ("replace", "delete_originals", "keep_encoded"):
        mode = "delete_original"
    if mode in ("alongside", "cancel_encoded", "undo"):
        mode = "cancel"
    if mode not in ("delete_original", "cancel"):
        raise HTTPException(
            status_code=400,
            detail="mode doit être delete_original ou cancel",
        )
    settings = get_settings()
    base = settings.work_dir
    for it in items:
        src = it.get("source", "")
        if src:
            # original may already be gone if re-clicked; only check when deleting encode
            try:
                _resolve_allowed(src, base)
            except HTTPException:
                if mode == "delete_original":
                    raise
        final = it.get("output_final", "")
        if final:
            _resolve_under_work(final, base)
        tmp = it.get("output_tmp", "")
        if tmp:
            _resolve_under_work(tmp, base)
    if mode == "cancel":
        results = cancel_encodes(items)
        clear_finished_jobs()
        return {
            "mode": mode,
            "results": results,
            "savings": app_session.get_savings(),
        }

    results = delete_originals(items)
    savings_update = app_session.record_replacements(results)
    clear_finished_jobs()
    return {
        "mode": mode,
        "results": results,
        "run_savings": savings_update.get("run"),
        "savings": savings_update.get("total") or app_session.get_savings(),
    }


def _scan_paths_or_request(files: list[str], work_dir: str) -> list[Path]:
    if files:
        return [_resolve_allowed(p, work_dir) for p in files]
    scan = app_session.get_last_scan() or {}
    out: list[Path] = []
    for item in scan.get("files") or []:
        path = item.get("path") or ""
        if not path:
            continue
        try:
            out.append(_resolve_allowed(path, work_dir))
        except HTTPException:
            continue
    return out


@app.post("/api/repair/inspect")
def repair_inspect(body: RepairPathsRequest):
    """Classe les fichiers du scan : vides, lisibles, ou à reconstruire."""
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    paths = _scan_paths_or_request(body.files, root)
    return inspect_paths(paths)


@app.post("/api/repair/delete-empty")
def repair_delete_empty(body: RepairDeleteEmptyRequest):
    """Supprime définitivement uniquement les fichiers encore à 0 octet."""
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirmation requise pour la suppression définitive",
        )
    if not body.files:
        raise HTTPException(status_code=400, detail="Aucun fichier indiqué")
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    paths = [_resolve_allowed(p, root) for p in body.files]
    results = delete_empty_files(paths)
    deleted = [r["path"] for r in results if r.get("deleted")]
    if deleted:
        app_session.drop_paths_from_scan(deleted)
    return {
        "results": results,
        "deleted": len(deleted),
        "revision": app_session.revision(),
        "scan": app_session.get_last_scan(),
    }


def _delete_confirmed(
    body: RepairDeleteConfirmedRequest,
    deleter,
    empty_detail: str,
) -> dict:
    if not body.confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirmation requise pour la suppression définitive",
        )
    if not body.files:
        raise HTTPException(status_code=400, detail=empty_detail)
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    paths = [_resolve_allowed(p, root) for p in body.files]
    results = deleter(paths)
    deleted = [r["path"] for r in results if r.get("deleted")]
    if deleted:
        app_session.drop_paths_from_scan(deleted)
    return {
        "results": results,
        "deleted": len(deleted),
        "revision": app_session.revision(),
        "scan": app_session.get_last_scan(),
    }


@app.post("/api/repair/delete-unrecoverable")
def repair_delete_unrecoverable(body: RepairDeleteConfirmedRequest):
    """Supprime définitivement des fichiers dont la reconstruction a échoué."""
    return _delete_confirmed(body, delete_unrecoverable_files, "Aucun fichier indiqué")


@app.post("/api/repair/delete-originals")
def repair_delete_originals(body: RepairDeleteConfirmedRequest):
    """Supprime les originaux dont une reconstruction lisible existe déjà."""
    return _delete_confirmed(
        body, delete_reconstructed_originals, "Aucun original indiqué"
    )


@app.post("/api/repair/reconstruct")
def repair_reconstruct(body: RepairReconstructRequest):
    """Reconstruit des fichiers non vides et supprime l'original en cas de succès."""
    if not body.files:
        raise HTTPException(status_code=400, detail="Aucun fichier indiqué")
    settings = get_settings()
    root = body.work_dir or settings.work_dir
    paths = [_resolve_allowed(p, root) for p in body.files]
    results = reconstruct_files(paths, fps=body.fps)
    deleted = [r["path"] for r in results if r.get("original_deleted")]
    if deleted:
        app_session.drop_paths_from_scan(deleted)
    return {
        "results": results,
        "ok": sum(1 for r in results if r.get("ok")),
        "failed": sum(1 for r in results if not r.get("ok")),
        "originals_deleted": len(deleted),
        "failed_paths": [r["path"] for r in results if not r.get("ok")],
        "revision": app_session.revision(),
        "scan": app_session.get_last_scan(),
    }


@app.get("/")
def index():
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=500, detail="Interface statique manquante")
    return FileResponse(index_path)


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def run():
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=False,
    )


if __name__ == "__main__":
    run()
