"""DepthWizard web service with role-based access and MongoDB/GridFS storage."""

from __future__ import annotations

import io
import json
import mimetypes
import os
import re
import shutil
import threading
import traceback
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from reports import create_reports
from security import hash_password, valid_password, verify_password
from storage import ROOT, connect_database

RAW = ROOT / "data" / "raw"
WORK = ROOT / "data" / "work"
VIEWER = ROOT / "viewer"
EXPORTS = ROOT / "exports"
IMAGE_EXTENSIONS = {".tif", ".tiff", ".png", ".jpg", ".jpeg"}
SUPPORT_EXTENSIONS = {".xlsx", ".xls", ".docx", ".doc"}
ROLES = {"administrator", "operator", "viewer"}
ROLE_NAMES = {
    "administrator": "Administrator",
    "operator": "Uploader / operator",
    "viewer": "Viewer",
}
PERMISSION_LABELS = {
    "upload_process": "Upload imagery and run AI processing",
    "supporting_documents": "Upload and access supporting documents",
    "view_results": "View scenes, archive, and results",
    "download_exports": "Download reports and exports",
    "manage_incidents": "Create incidents and assign incident members",
    "manage_accounts": "Create accounts, assign roles, and archive accounts",
}
BUILTIN_ROLE_PERMISSIONS = {
    "administrator": set(PERMISSION_LABELS) | {"manage_role_definitions"},
    "operator": {
        "upload_process", "supporting_documents", "view_results", "download_exports",
    },
    "viewer": {"view_results", "download_exports"},
}
USERNAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{2,79}")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(2 * 1024**3)))
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
SESSION_COOKIE = "depthwizard_session"

STAGES = ["ingest", "depth", "orient", "ground", "calibrate", "bake", "export"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    if len(SESSION_SECRET) < 32 or "replace_with" in SESSION_SECRET:
        raise RuntimeError(
            "Set SESSION_SECRET to a random value of at least 32 characters "
            "in the .env file before starting DepthWizard."
        )
    if "change_this_local_password" in os.environ.get("MONGO_URI", ""):
        raise RuntimeError(
            "Replace the sample MongoDB password in MONGO_URI before starting."
        )
    try:
        client, database, bucket = connect_database()
    except Exception as exc:
        raise RuntimeError(
            "Could not connect to MongoDB. Start the MongoDB service and check "
            "MONGO_URI in .env."
        ) from exc

    try:
        app.state.mongo_client = client
        app.state.database = database
        app.state.bucket = bucket
        database.jobs.update_many(
            {"status": "running"},
            {"$set": {
                "status": "error",
                "stage": "failed",
                "error": "Server restarted before this processing job finished.",
            }},
        )
        _seed_demo_scenes(database)
        yield
    finally:
        client.close()


app = FastAPI(title="DepthWizard", version="2.0", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET or "local-startup-requires-a-session-secret",
    session_cookie=SESSION_COOKIE,
    max_age=12 * 60 * 60,
    same_site="lax",
    https_only=os.environ.get("COOKIE_SECURE", "").lower() == "true",
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256)
    role: str = Field(min_length=1, max_length=80)


class SignupRequest(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=256)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class CreateUserRequest(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=256)
    role: str = Field(min_length=1, max_length=80)


class UpdateUserRequest(BaseModel):
    role: str | None = None
    disabled: bool | None = None
    archived: bool | None = None


class CreateIncidentRequest(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str = Field(default="", max_length=2000)


class IncidentMemberRequest(BaseModel):
    user_id: str


class CreateRoleRequest(BaseModel):
    name: str = Field(min_length=2, max_length=60)
    permissions: list[str] = Field(min_length=1, max_length=len(PERMISSION_LABELS))


class UpdateRoleRequest(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=60)
    permissions: list[str] | None = Field(
        default=None, min_length=1, max_length=len(PERMISSION_LABELS)
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _database(request: Request):
    database = getattr(request.app.state, "database", None)
    if database is None:
        raise HTTPException(503, "Database is not ready.")
    return database


def _bucket(request: Request):
    bucket = getattr(request.app.state, "bucket", None)
    if bucket is None:
        raise HTTPException(503, "File storage is not ready.")
    return bucket


def _role_definition(database, role_id: str) -> dict | None:
    if role_id in ROLES:
        return {
            "id": role_id,
            "name": ROLE_NAMES[role_id],
            "permissions": sorted(BUILTIN_ROLE_PERMISSIONS[role_id]),
            "builtin": True,
        }
    role = database.roles.find_one({"_id": role_id})
    if not role:
        return None
    return {
        "id": role["_id"],
        "name": role["name"],
        "permissions": sorted(role.get("permissions", [])),
        "builtin": False,
    }


def _safe_user(user: dict, database=None) -> dict:
    role = _role_definition(database, user["role"]) if database is not None else None
    permissions = user.get("_permissions")
    if permissions is None:
        permissions = role["permissions"] if role else []
    return {
        "id": user["_id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "role_name": user.get("_role_name") or (
            role["name"] if role else ROLE_NAMES.get(user["role"], user["role"])
        ),
        "permissions": sorted(permissions),
        "disabled": user.get("disabled", False),
        "created_at": user.get("created_at"),
        "archived": user.get("archived_at") is not None,
        "archived_at": user.get("archived_at"),
    }


def current_user(request: Request, database=Depends(_database)) -> dict:
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(401, "Please sign in.")
    user = database.users.find_one({
        "_id": user_id,
        "disabled": {"$ne": True},
        "archived_at": {"$exists": False},
    })
    if not user:
        request.session.clear()
        raise HTTPException(401, "Your account is unavailable. Please sign in again.")
    role = _role_definition(database, user["role"])
    if not role:
        request.session.clear()
        raise HTTPException(403, "Your assigned role is no longer available.")
    user["_role_name"] = role["name"]
    user["_permissions"] = role["permissions"]
    return user


def require_roles(*roles: str):
    def dependency(user=Depends(current_user)):
        if user["role"] not in roles:
            raise HTTPException(403, "Your account does not have permission for this action.")
        return user
    return dependency


def _has_permission(database, user: dict, permission: str) -> bool:
    if user.get("role") == "administrator":
        return True
    permissions = user.get("_permissions")
    if permissions is None:
        role = _role_definition(database, user.get("role", ""))
        permissions = role["permissions"] if role else []
    return permission in permissions


def require_permission(permission: str):
    def dependency(user=Depends(current_user), database=Depends(_database)):
        if not _has_permission(database, user, permission):
            raise HTTPException(403, "Your account does not have permission for this action.")
        return user
    return dependency


def require_any_permission(*permissions: str):
    def dependency(user=Depends(current_user), database=Depends(_database)):
        if not any(_has_permission(database, user, item) for item in permissions):
            raise HTTPException(403, "Your account does not have permission for this action.")
        return user
    return dependency


def _validated_permissions(permissions: list[str]) -> list[str]:
    selected = set(permissions)
    unknown = selected - set(PERMISSION_LABELS)
    if unknown:
        raise HTTPException(400, "Select only available permissions.")
    if "upload_process" in selected and "view_results" not in selected:
        raise HTTPException(400, "AI processing roles must also be able to view results.")
    if "download_exports" in selected and "view_results" not in selected:
        raise HTTPException(400, "Download roles must also be able to view results.")
    return sorted(selected)


def _has_incident_access(database, user: dict, incident_id: str) -> bool:
    if _has_permission(database, user, "manage_incidents"):
        return database.incidents.find_one({"_id": incident_id}) is not None
    return database.incident_access.find_one({
        "user_id": user["_id"],
        "incident_id": incident_id,
    }) is not None


def _require_incident(database, user: dict, incident_id: str) -> dict:
    incident = database.incidents.find_one({"_id": incident_id})
    if not incident:
        raise HTTPException(404, "Incident not found.")
    if not _has_incident_access(database, user, incident_id):
        raise HTTPException(403, "You do not have access to this incident.")
    return incident


def _require_scene(database, user: dict, scene: str) -> dict:
    record = database.jobs.find_one({"scene": scene})
    if not record:
        raise HTTPException(404, "Scene not found.")
    if not _has_permission(database, user, "view_results"):
        raise HTTPException(403, "Your account does not have permission to view results.")
    if record.get("is_demo"):
        return record
    if not _has_incident_access(database, user, record["incident_id"]):
        raise HTTPException(403, "You do not have access to this scene.")
    return record


def _seed_demo_scenes(database) -> None:
    data_root = VIEWER / "data"
    if not data_root.exists():
        return
    for folder in data_root.iterdir():
        meta_path = folder / "meta.json"
        if not folder.is_dir() or not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        database.jobs.update_one(
            {"scene": folder.name},
            {"$setOnInsert": {
                "_id": f"demo-{folder.name}",
                "scene": folder.name,
                "status": "done",
                "stage": "done",
                "is_demo": True,
                "shared": True,
                "meta": {
                    "buildings": len(meta.get("buildings", [])),
                    "max_height_m": meta.get("max_height_m"),
                    "gsd_m": meta.get("gsd_m"),
                    "stats": meta.get("stats", {}),
                },
                "created_at": _now(),
            }},
            upsert=True,
        )


def _safe_scene_name(filename: str) -> str:
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(basename).stem.lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", stem).strip("-_")[:24] or "scene"
    return f"{slug}-{uuid.uuid4().hex[:8]}"


def _set_job(database, job_id: str, **fields) -> None:
    fields["updated_at"] = _now()
    result = database.jobs.update_one({"_id": job_id}, {"$set": fields})
    if result.matched_count != 1:
        raise RuntimeError(f"Processing record {job_id} no longer exists.")


def _store_file(bucket, path: Path, *, owner_id: str, incident_id: str,
                kind: str, job_id: str | None = None) -> ObjectId:
    metadata = {
        "owner_id": owner_id,
        "incident_id": incident_id,
        "kind": kind,
        "content_type": mimetypes.guess_type(path.name)[0]
        or "application/octet-stream",
    }
    if job_id:
        metadata["job_id"] = job_id
    with path.open("rb") as source:
        return bucket.upload_from_stream(path.name, source, metadata=metadata)


def _store_processing_artifacts(bucket, scene: str, *, owner_id: str,
                                incident_id: str, job_id: str) -> None:
    for directory, kind in (
        (WORK / scene, "intermediate"),
        (VIEWER / "data" / scene, "viewer-asset"),
    ):
        if not directory.exists():
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file():
                _store_file(
                    bucket, path, owner_id=owner_id,
                    incident_id=incident_id, kind=kind, job_id=job_id,
                )


def _copy_upload(source, destination: Path) -> None:
    with destination.open("wb") as output:
        shutil.copyfileobj(source, output)


def _zip_exports(export_dir: Path, scene: str) -> Path:
    zip_path = export_dir / f"{scene}_exports.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(export_dir.iterdir()):
            if path.is_file() and path != zip_path:
                archive.write(path, arcname=path.name)
    return zip_path


def run_pipeline(job_id: str, scene: str, image_path: Path, max_size: int,
                 model_size: str, min_area: float, database, bucket,
                 owner_id: str, incident_id: str) -> None:
    import numpy as np
    from pipeline import bake as m_bake
    from pipeline import depth_check as m_check
    from pipeline import depth_local as m_depth
    from pipeline import ground as m_ground
    from pipeline import ingest as m_ingest
    from pipeline import planb as m_planb

    try:
        _set_job(database, job_id, stage="ingest", progress=1 / len(STAGES))
        meta = m_ingest.ingest(image_path, WORK, max_size)
        _set_job(
            database, job_id, mode=meta.mode, gsd_m=meta.gsd_m,
            blockers=meta.blockers(),
            scene_metadata={
                "crs": meta.crs,
                "width": meta.width,
                "height": meta.height,
                "gsd_m": meta.gsd_m,
                "gsd_x_m": meta.gsd_x_m,
                "gsd_y_m": meta.gsd_y_m,
                "sun_elevation_deg": meta.sun_elevation_deg,
                "sun_azimuth_deg": meta.sun_azimuth_deg,
                "center_lat": meta.center_lat,
                "center_lon": meta.center_lon,
                "acquisition_date": meta.acquisition_date,
                "metadata_source": meta.metadata_source,
                "mode": meta.mode,
            },
        )

        _set_job(database, job_id, stage="depth", progress=2 / len(STAGES))
        processor, net, torch = get_model(model_size)
        rgb = np.load(WORK / scene / "rgb.npy")
        depth = m_depth.infer(rgb, processor, net, torch, 518)
        np.save(WORK / scene / "depth.npy", depth)

        _set_job(database, job_id, stage="orient", progress=3 / len(STAGES))
        reference = WORK / "synthetic" / "depth.json"
        orientation = None
        if reference.exists():
            orientation = json.loads(reference.read_text()).get("orientation")
        m_check.analyse(scene, WORK, None, orientation or 1)

        _set_job(database, job_id, stage="ground", progress=4 / len(STAGES))
        m_ground.run(scene, WORK, 60.0, None)

        _set_job(database, job_id, stage="calibrate", progress=5 / len(STAGES))
        if meta.mode == "absolute":
            result = m_planb.run(scene, WORK, min_area, 0.0)
            _set_job(database, job_id,
                     buildings=result.get("n_buildings"),
                     measured=result.get("n_measured"),
                     median_height_m=result.get("median_height_m"),
                     repeatability_mae_m=result.get("repeatability_mae_m"))
        else:
            relative = np.load(WORK / scene / "ndsm_rel.npy")
            span = float(relative.max()) or 1.0
            np.save(WORK / scene / "ndsm_m.npy",
                    (relative / span).astype(np.float32) * 100.0)
            _set_job(database, job_id,
                     note="relative DSM — values are unitless (0-100), not metres")

        _set_job(database, job_id, stage="bake", progress=6 / len(STAGES))
        baked = m_bake.run(scene, WORK, VIEWER / "data", 512)
        _set_job(database, job_id, meta={
            "buildings": len(baked.get("buildings", [])),
            "max_height_m": baked.get("max_height_m"),
            "gsd_m": baked.get("gsd_m"),
            "stats": baked.get("stats", {}),
        })

        _set_job(database, job_id, stage="export", progress=7 / len(STAGES))
        export_dir = EXPORTS / scene
        export_dir.mkdir(parents=True, exist_ok=True)
        export_error = None
        try:
            from pipeline import export as m_export
            m_export.run(scene, WORK, EXPORTS, stride=4)
        except Exception as exc:
            export_error = f"{type(exc).__name__}: {exc}"

        job_snapshot = database.jobs.find_one({"_id": job_id}) or {}
        try:
            create_reports(export_dir, scene, job_snapshot)
            zip_path = _zip_exports(export_dir, scene)
            saved_files = []
            zip_file_id = None
            for path in sorted(export_dir.iterdir()):
                if not path.is_file():
                    continue
                kind = "archive" if path == zip_path else "export"
                file_id = _store_file(
                    bucket, path, owner_id=owner_id,
                    incident_id=incident_id, kind=kind, job_id=job_id,
                )
                entry = {"id": str(file_id), "name": path.name, "kind": kind}
                saved_files.append(entry)
                if kind == "archive":
                    zip_file_id = str(file_id)
            _set_job(database, job_id, export_files=saved_files,
                     zip_file_id=zip_file_id)
        except Exception as exc:
            export_error = f"{type(exc).__name__}: {exc}"

        try:
            _store_processing_artifacts(
                bucket, scene, owner_id=owner_id,
                incident_id=incident_id, job_id=job_id,
            )
        except Exception as exc:
            artifact_error = f"{type(exc).__name__}: {exc}"
        else:
            artifact_error = None

        final_fields = {
            "stage": "done",
            "progress": 1.0,
            "status": "done",
            "finished_at": _now(),
            "viewer_url": f"/viewer/?scene={scene}",
            "export_error": export_error,
            "artifact_error": artifact_error,
        }
        _set_job(database, job_id, **final_fields)
    except (Exception, SystemExit) as exc:
        message = str(exc) or f"Pipeline exited with status {getattr(exc, 'code', 'unknown')}."
        try:
            _store_processing_artifacts(
                bucket, scene, owner_id=owner_id,
                incident_id=incident_id, job_id=job_id,
            )
        except Exception as artifact_exc:
            _set_job(
                database, job_id,
                artifact_error=f"{type(artifact_exc).__name__}: {artifact_exc}",
            )
        _set_job(
            database, job_id,
            status="error",
            stage="failed",
            error=f"{type(exc).__name__}: {message}",
            traceback=traceback.format_exc()[-4000:],
            finished_at=_now(),
        )


def get_model(size: str = "base"):
    global _model
    with _model_lock:
        if _model is None or _model[0] != size:
            from pipeline.depth_local import load_model
            processor, net, torch = load_model(size, None)
            _model = (size, processor, net, torch)
    return _model[1], _model[2], _model[3]


_model_lock = threading.Lock()
_model = None


@app.get("/login")
def login_page():
    return FileResponse(VIEWER / "login.html")


@app.get("/signup")
def signup_page():
    return FileResponse(VIEWER / "signup.html")


@app.get("/admin")
def admin_page(user=Depends(require_any_permission("manage_accounts", "manage_incidents"))):
    return FileResponse(VIEWER / "admin.html")


@app.get("/admin/roles")
def admin_roles_page(user=Depends(require_roles("administrator"))):
    return FileResponse(VIEWER / "roles.html")


@app.get("/")
def index(request: Request, database=Depends(_database)):
    user_id = request.session.get("user_id")
    if not user_id or not database.users.find_one(
        {
            "_id": user_id,
            "disabled": {"$ne": True},
            "archived_at": {"$exists": False},
        },
        {"_id": 1},
    ):
        return RedirectResponse("/login", status_code=303)
    return FileResponse(VIEWER / "upload.html")


@app.post("/api/auth/login")
def sign_in(payload: LoginRequest, request: Request,
            database=Depends(_database)):
    username = payload.username.strip().lower()
    user = database.users.find_one({"username": username})
    if (
        not user
        or user.get("disabled")
        or user.get("archived_at") is not None
        or not verify_password(payload.password, user.get("password_hash", ""))
        or user.get("role") != payload.role
        or not _role_definition(database, user.get("role", ""))
    ):
        raise HTTPException(401, "Invalid username, password, or selected role.")
    request.session.clear()
    request.session["user_id"] = user["_id"]
    return {"user": _safe_user(user, database)}


@app.get("/api/auth/roles")
def available_login_roles(database=Depends(_database)):
    roles = [
        {"id": role_id, "name": ROLE_NAMES[role_id]}
        for role_id in sorted(ROLES)
    ]
    roles.extend(
        {"id": role["_id"], "name": role["name"]}
        for role in database.roles.find().sort("name_key", 1)
    )
    return roles


@app.post("/api/auth/signup")
def sign_up(payload: SignupRequest, database=Depends(_database)):
    username = payload.username.strip().lower()
    if not USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(
            400, "Username must use 3-80 letters, numbers, dots, _ or -."
        )
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(400, "Display name cannot be empty.")
    if not valid_password(payload.password):
        raise HTTPException(400, "Password must be at least 12 characters.")

    record = {
        "_id": uuid.uuid4().hex,
        "username": username,
        "display_name": display_name,
        "password_hash": hash_password(payload.password),
        "role": "viewer",
        "disabled": False,
        "created_at": _now(),
    }
    try:
        database.users.insert_one(record)
    except DuplicateKeyError as exc:
        raise HTTPException(409, "That username already exists.") from exc
    return {"user": _safe_user(record, database)}


@app.post("/api/auth/logout")
def sign_out(request: Request):
    request.session.clear()
    return {"ok": True}


@app.post("/api/auth/change-password")
def change_password(payload: ChangePasswordRequest, request: Request,
                    user=Depends(current_user), database=Depends(_database)):
    if not verify_password(payload.current_password, user["password_hash"]):
        raise HTTPException(400, "Current password is incorrect.")
    if not valid_password(payload.new_password):
        raise HTTPException(400, "New password must be at least 12 characters.")
    database.users.update_one(
        {"_id": user["_id"]},
        {"$set": {"password_hash": hash_password(payload.new_password)}},
    )
    request.session.clear()
    request.session["user_id"] = user["_id"]
    return {"ok": True}


@app.get("/api/me")
def who_am_i(user=Depends(current_user), database=Depends(_database)):
    return _safe_user(user, database)


@app.get("/api/incidents")
def list_incidents(user=Depends(current_user), database=Depends(_database)):
    if _has_permission(database, user, "manage_incidents"):
        records = database.incidents.find().sort("created_at", -1)
    else:
        access = database.incident_access.find(
            {"user_id": user["_id"]}, {"incident_id": 1}
        )
        incident_ids = [item["incident_id"] for item in access]
        records = database.incidents.find({"_id": {"$in": incident_ids}}).sort(
            "created_at", -1
        )
    return [{
        "id": row["_id"],
        "name": row["name"],
        "description": row.get("description", ""),
    } for row in records]


@app.post("/api/scenes")
async def upload_scene(
    file: UploadFile = File(...),
    incident_id: str = Form(...),
    max_size: int = Form(1024),
    model: str = Form("base"),
    min_area: float = Form(120.0),
    user=Depends(require_permission("upload_process")),
    database=Depends(_database),
    bucket=Depends(_bucket),
):
    _require_incident(database, user, incident_id)
    suffix = Path((file.filename or "").replace("\\", "/")).suffix.lower()
    if suffix not in IMAGE_EXTENSIONS:
        raise HTTPException(400, "Upload a GeoTIFF, PNG, or JPG image.")
    if max_size not in {768, 1024, 2048}:
        raise HTTPException(400, "Unsupported working resolution.")
    if model not in {"small", "base", "large"}:
        raise HTTPException(400, "Unsupported depth model.")
    if not 0 < min_area <= 10000:
        raise HTTPException(400, "Minimum building area must be between 0 and 10000.")

    file.file.seek(0, io.SEEK_END)
    file_size = file.file.tell()
    file.file.seek(0)
    if file_size == 0:
        raise HTTPException(400, "The uploaded file is empty.")
    if file_size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File exceeds the configured upload-size limit.")

    original_name = (file.filename or "scene").replace("\\", "/").rsplit("/", 1)[-1]
    scene = _safe_scene_name(original_name)
    RAW.mkdir(parents=True, exist_ok=True)
    destination = RAW / f"{scene}{suffix}"
    job_id = uuid.uuid4().hex

    try:
        await run_in_threadpool(_copy_upload, file.file, destination)
        file.file.seek(0)
        original_file_id = await run_in_threadpool(
            bucket.upload_from_stream,
            original_name,
            file.file,
            metadata={
                "owner_id": user["_id"],
                "incident_id": incident_id,
                "job_id": job_id,
                "kind": "source-image",
                "content_type": file.content_type or "application/octet-stream",
            },
        )
    except Exception:
        destination.unlink(missing_ok=True)
        raise

    job = {
        "_id": job_id,
        "scene": scene,
        "incident_id": incident_id,
        "owner_id": user["_id"],
        "original_filename": original_name,
        "source_file_id": str(original_file_id),
        "status": "running",
        "stage": "queued",
        "progress": 0.0,
        "created_at": _now(),
        "started_at": _now(),
        "export_files": [],
    }
    try:
        database.jobs.insert_one(job)
    except Exception:
        await run_in_threadpool(bucket.delete, original_file_id)
        destination.unlink(missing_ok=True)
        raise

    thread = threading.Thread(
        target=run_pipeline,
        args=(job_id, scene, destination, max_size, model, min_area,
              database, bucket, user["_id"], incident_id),
        daemon=True,
    )
    thread.start()
    return {"job_id": job_id, "scene": scene, "stages": STAGES}


@app.post("/api/incidents/{incident_id}/files")
async def upload_supporting_file(
    incident_id: str,
    file: UploadFile = File(...),
    user=Depends(require_permission("supporting_documents")),
    database=Depends(_database),
    bucket=Depends(_bucket),
):
    if not _has_permission(database, user, "supporting_documents"):
        raise HTTPException(403, "Your account cannot access supporting documents.")
    _require_incident(database, user, incident_id)
    suffix = Path((file.filename or "").replace("\\", "/")).suffix.lower()
    if suffix not in SUPPORT_EXTENSIONS:
        raise HTTPException(400, "Upload an Excel (.xlsx/.xls) or Word (.docx/.doc) file.")
    file.file.seek(0, io.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)
    if size == 0 or size > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File is empty or exceeds the configured upload limit.")
    filename = (file.filename or "document").replace("\\", "/").rsplit("/", 1)[-1]
    file_id = await run_in_threadpool(
        bucket.upload_from_stream,
        filename,
        file.file,
        metadata={
            "owner_id": user["_id"],
            "incident_id": incident_id,
            "kind": "supporting-document",
            "content_type": file.content_type or "application/octet-stream",
        },
    )
    return {"id": str(file_id), "name": filename}


@app.get("/api/incidents/{incident_id}/files")
def list_supporting_files(
    incident_id: str,
    user=Depends(current_user),
    database=Depends(_database),
):
    _require_incident(database, user, incident_id)
    files = database["files.files"].find({
        "metadata.incident_id": incident_id,
        "metadata.kind": "supporting-document",
    }).sort("uploadDate", -1)
    return [{
        "id": str(item["_id"]),
        "name": item["filename"],
        "size": item["length"],
        "created_at": item.get("uploadDate"),
    } for item in files]


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str, user=Depends(current_user),
               database=Depends(_database)):
    if not _has_permission(database, user, "view_results"):
        raise HTTPException(403, "Your account does not have permission to view results.")
    job = database.jobs.find_one({"_id": job_id})
    if not job:
        raise HTTPException(404, "Unknown processing job.")
    if not job.get("is_demo") and not _has_incident_access(
        database, user, job["incident_id"]
    ):
        raise HTTPException(403, "You do not have access to this job.")

    result = {
        "id": job["_id"],
        "scene": job["scene"],
        "status": job["status"],
        "stage": job["stage"],
        "progress": job.get("progress", 0.0),
    }
    for key in (
        "mode", "gsd_m", "blockers", "buildings", "measured",
        "median_height_m", "repeatability_mae_m", "note", "error",
        "export_error", "artifact_error", "viewer_url", "zip_file_id",
    ):
        if key in job:
            result[key] = job[key]
    if "scene_metadata" in job:
        result["scene_metadata"] = job["scene_metadata"]
    result["export_files"] = job.get("export_files", [])
    if job.get("zip_file_id"):
        result["zip_url"] = f"/api/files/{job['zip_file_id']}"
    return JSONResponse(result)


@app.get("/api/jobs/{job_id}/files")
def job_files(job_id: str, user=Depends(current_user),
              database=Depends(_database)):
    if not _has_permission(database, user, "view_results"):
        raise HTTPException(403, "Your account does not have permission to view results.")
    job = database.jobs.find_one({"_id": job_id})
    if not job:
        raise HTTPException(404, "Unknown processing job.")
    if not job.get("is_demo") and not _has_incident_access(
        database, user, job["incident_id"]
    ):
        raise HTTPException(403, "You do not have access to this job.")
    records = database["files.files"].find(
        {"metadata.job_id": job_id}
    ).sort("uploadDate", 1)
    return [{
        "id": str(record["_id"]),
        "name": record["filename"],
        "kind": record.get("metadata", {}).get("kind", "file"),
        "size": record["length"],
    } for record in records]


@app.get("/api/scenes")
def list_scenes(user=Depends(current_user), database=Depends(_database)):
    if not _has_permission(database, user, "view_results"):
        raise HTTPException(403, "Your account does not have permission to view results.")
    if _has_permission(database, user, "manage_incidents"):
        records = database.jobs.find({"status": "done"})
    else:
        memberships = database.incident_access.find(
            {"user_id": user["_id"]}, {"incident_id": 1}
        )
        incident_ids = [item["incident_id"] for item in memberships]
        records = database.jobs.find({
            "status": "done",
            "$or": [
                {"is_demo": True},
                {"incident_id": {"$in": incident_ids}},
            ],
        })

    scenes = []
    for job in records:
        meta = job.get("meta", {})
        if job.get("is_demo"):
            meta_path = VIEWER / "data" / job["scene"] / "meta.json"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                meta = {
                    "buildings": len(meta.get("buildings", [])),
                    "max_height_m": meta.get("max_height_m"),
                    "gsd_m": meta.get("gsd_m"),
                    "stats": meta.get("stats", {}),
                }
        scenes.append({
            "scene": job["scene"],
            "buildings": meta.get("buildings"),
            "max_height_m": meta.get("max_height_m"),
            "gsd_m": meta.get("gsd_m"),
            "stats": meta.get("stats", {}),
            "incident_id": job.get("incident_id"),
            "is_demo": bool(job.get("is_demo")),
            "has_exports": bool(job.get("zip_file_id")) or (
                job.get("is_demo")
                and (EXPORTS / job["scene"]).is_dir()
                and any((EXPORTS / job["scene"]).iterdir())
            ),
        })
    return sorted(scenes, key=lambda row: row["scene"])


@app.get("/api/scenes/{scene}/exports")
def scene_exports(scene: str, user=Depends(current_user),
                  database=Depends(_database)):
    if not _has_permission(database, user, "download_exports"):
        raise HTTPException(403, "Your account does not have permission to download exports.")
    job = _require_scene(database, user, scene)
    if job.get("is_demo"):
        export_dir = EXPORTS / scene
        files = sorted(path.name for path in export_dir.iterdir() if path.is_file()) \
            if export_dir.exists() else []
        return {"scene": scene, "files": files}
    return {"scene": scene, "files": job.get("export_files", [])}


@app.get("/api/scenes/{scene}/download")
def download_scene_zip(scene: str, user=Depends(current_user),
                       database=Depends(_database)):
    if not _has_permission(database, user, "download_exports"):
        raise HTTPException(403, "Your account does not have permission to download exports.")
    job = _require_scene(database, user, scene)
    if job.get("zip_file_id"):
        return RedirectResponse(
            f"/api/files/{job['zip_file_id']}", status_code=307
        )

    export_dir = EXPORTS / scene
    if not job.get("is_demo") or not export_dir.exists():
        raise HTTPException(404, "No export archive is available for this scene.")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(export_dir.iterdir()):
            if path.is_file():
                archive.write(path, arcname=path.name)
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{scene}_exports.zip"'},
    )


@app.get("/api/files/{file_id}")
def download_file(file_id: str, user=Depends(current_user),
                  database=Depends(_database), bucket=Depends(_bucket)):
    try:
        object_id = ObjectId(file_id)
    except InvalidId as exc:
        raise HTTPException(404, "File not found.") from exc
    record = database["files.files"].find_one({"_id": object_id})
    if not record:
        raise HTTPException(404, "File not found.")
    metadata = record.get("metadata", {})
    incident_id = metadata.get("incident_id")
    required_permission = (
        "supporting_documents"
        if metadata.get("kind") == "supporting-document"
        else "download_exports"
    )
    if not _has_permission(database, user, required_permission):
        raise HTTPException(403, "Your account does not have permission to download this file.")
    if (
        not incident_id
        or not _has_incident_access(database, user, incident_id)
    ):
        raise HTTPException(403, "You do not have access to this file.")

    def content():
        with bucket.open_download_stream(object_id) as stream:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk

    filename = quote(record["filename"], safe="")
    return StreamingResponse(
        content(),
        media_type=metadata.get("content_type", "application/octet-stream"),
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/viewer/")
def viewer_page(scene: str, user=Depends(current_user),
                database=Depends(_database)):
    _require_scene(database, user, scene)
    return FileResponse(VIEWER / "index.html")


@app.get("/viewer/data/{scene}/{asset}")
def viewer_asset(scene: str, asset: str, user=Depends(current_user),
                 database=Depends(_database)):
    _require_scene(database, user, scene)
    if asset not in {"meta.json", "texture.jpg", "heights.bin"}:
        raise HTTPException(404, "Scene asset not found.")
    path = VIEWER / "data" / scene / asset
    if not path.is_file():
        raise HTTPException(404, "Scene asset not found.")
    return FileResponse(path)


@app.get("/api/health")
def health(request: Request):
    database = getattr(request.app.state, "database", None)
    if database is None:
        return JSONResponse({"ok": False, "database": False}, status_code=503)
    try:
        database.command("ping")
    except Exception:
        return JSONResponse({"ok": False, "database": False}, status_code=503)
    return {
        "ok": True,
        "database": True,
        "model_loaded": _model is not None,
    }


@app.get("/api/admin/users")
def admin_users(
    include_archived: bool = False,
    user=Depends(require_any_permission("manage_accounts", "manage_incidents")),
    database=Depends(_database),
):
    query = {}
    if not include_archived:
        query["archived_at"] = {"$exists": False}
    if user.get("role") != "administrator":
        query["role"] = {"$ne": "administrator"}
    rows = database.users.find(query)
    return [
        _safe_user(row, database)
        for row in rows.sort("created_at", -1)
    ]


def _assignable_roles(database, actor: dict) -> list[dict]:
    roles = [
        {
            "id": role_id,
            "name": ROLE_NAMES[role_id],
            "permissions": sorted(BUILTIN_ROLE_PERMISSIONS[role_id]),
            "builtin": True,
        }
        for role_id in sorted(ROLES)
        if role_id != "administrator" or actor.get("role") == "administrator"
        if actor.get("role") == "administrator"
        or BUILTIN_ROLE_PERMISSIONS[role_id] <= set(actor.get("_permissions", []))
    ]
    actor_permissions = set(actor.get("_permissions", []))
    roles.extend({
        "id": role["_id"],
        "name": role["name"],
        "permissions": sorted(role.get("permissions", [])),
        "builtin": False,
    } for role in database.roles.find().sort("name_key", 1)
      if actor.get("role") == "administrator"
      or set(role.get("permissions", [])) <= actor_permissions)
    return roles


@app.get("/api/admin/roles")
def admin_assignable_roles(
    user=Depends(require_permission("manage_accounts")),
    database=Depends(_database),
):
    return _assignable_roles(database, user)


@app.get("/api/admin/role-definitions")
def admin_role_definitions(
    user=Depends(require_roles("administrator")),
    database=Depends(_database),
):
    return [{
        "id": role["_id"],
        "name": role["name"],
        "permissions": sorted(role.get("permissions", [])),
        "users": database.users.count_documents({"role": role["_id"]}),
    } for role in database.roles.find().sort("name_key", 1)]


@app.post("/api/admin/roles")
def create_custom_role(
    payload: CreateRoleRequest,
    user=Depends(require_roles("administrator")),
    database=Depends(_database),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Role name cannot be empty.")
    name_key = name.casefold()
    reserved_names = set(ROLES) | {
        role_name.casefold() for role_name in ROLE_NAMES.values()
    }
    if name_key in reserved_names:
        raise HTTPException(400, "That name is reserved for a built-in role.")
    permissions = _validated_permissions(payload.permissions)
    role = {
        "_id": f"custom_{uuid.uuid4().hex}",
        "name": name,
        "name_key": name_key,
        "permissions": permissions,
        "created_at": _now(),
        "updated_at": _now(),
    }
    try:
        database.roles.insert_one(role)
    except DuplicateKeyError as exc:
        raise HTTPException(409, "A role with that name already exists.") from exc
    return {
        "id": role["_id"],
        "name": role["name"],
        "permissions": role["permissions"],
        "users": 0,
    }


@app.patch("/api/admin/roles/{role_id}")
def update_custom_role(
    role_id: str,
    payload: UpdateRoleRequest,
    user=Depends(require_roles("administrator")),
    database=Depends(_database),
):
    role = database.roles.find_one({"_id": role_id})
    if not role:
        raise HTTPException(404, "Custom role not found.")
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(400, "No role changes were provided.")
    if "name" in updates:
        if updates["name"] is None:
            raise HTTPException(400, "Role name cannot be empty.")
        name = updates["name"].strip()
        if not name:
            raise HTTPException(400, "Role name cannot be empty.")
        name_key = name.casefold()
        reserved_names = set(ROLES) | {
            role_name.casefold() for role_name in ROLE_NAMES.values()
        }
        if name_key in reserved_names:
            raise HTTPException(400, "That name is reserved for a built-in role.")
        updates["name"] = name
        updates["name_key"] = name_key
    if "permissions" in updates:
        if updates["permissions"] is None:
            raise HTTPException(400, "Select at least one permission.")
        updates["permissions"] = _validated_permissions(updates["permissions"])
    updates["updated_at"] = _now()
    try:
        database.roles.update_one({"_id": role_id}, {"$set": updates})
    except DuplicateKeyError as exc:
        raise HTTPException(409, "A role with that name already exists.") from exc
    updated = database.roles.find_one({"_id": role_id})
    return {
        "id": updated["_id"],
        "name": updated["name"],
        "permissions": sorted(updated.get("permissions", [])),
        "users": database.users.count_documents({"role": role_id}),
    }


@app.delete("/api/admin/roles/{role_id}")
def delete_custom_role(
    role_id: str,
    user=Depends(require_roles("administrator")),
    database=Depends(_database),
):
    role = database.roles.find_one({"_id": role_id})
    if not role:
        raise HTTPException(404, "Custom role not found.")
    if database.users.count_documents({"role": role_id}):
        raise HTTPException(
            409, "Reassign all accounts using this role before deleting it."
        )
    database.roles.delete_one({"_id": role_id})
    return {"ok": True}


@app.post("/api/admin/users")
def create_user(payload: CreateUserRequest,
                user=Depends(require_permission("manage_accounts")),
                database=Depends(_database)):
    username = payload.username.strip().lower()
    if not USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(400, "Username must use 3-80 letters, numbers, dots, _ or -.")
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(400, "Display name cannot be empty.")
    assigned_role = _role_definition(database, payload.role)
    if not assigned_role:
        raise HTTPException(400, "Select a valid role.")
    if user.get("role") != "administrator" and (
        payload.role == "administrator"
        or not set(assigned_role["permissions"]) <= set(user.get("_permissions", []))
    ):
        raise HTTPException(403, "You cannot assign a role with permissions you do not have.")
    if not valid_password(payload.password):
        raise HTTPException(400, "Password must be at least 12 characters.")
    record = {
        "_id": uuid.uuid4().hex,
        "username": username,
        "display_name": display_name,
        "password_hash": hash_password(payload.password),
        "role": payload.role,
        "disabled": False,
        "created_at": _now(),
    }
    try:
        database.users.insert_one(record)
    except DuplicateKeyError as exc:
        raise HTTPException(409, "That username already exists.") from exc
    return _safe_user(record, database)


@app.patch("/api/admin/users/{user_id}")
def update_user(user_id: str, payload: UpdateUserRequest,
                actor=Depends(require_permission("manage_accounts")),
                database=Depends(_database)):
    updates = payload.model_dump(exclude_unset=True)
    archived = updates.pop("archived", None)
    if not updates and archived is None:
        raise HTTPException(400, "No account changes were provided.")
    if "role" in updates:
        assigned_role = _role_definition(database, updates["role"])
        if not assigned_role:
            raise HTTPException(400, "Select a valid role.")
        if actor.get("role") != "administrator" and (
            updates["role"] == "administrator"
            or not set(assigned_role["permissions"]) <= set(actor.get("_permissions", []))
        ):
            raise HTTPException(403, "You cannot assign a role with permissions you do not have.")
    target = database.users.find_one({"_id": user_id})
    if not target:
        raise HTTPException(404, "User not found.")
    if target["role"] == "administrator" and actor.get("role") != "administrator":
        raise HTTPException(403, "Only an administrator can manage administrator accounts.")
    if user_id == actor["_id"] and (
        updates.get("disabled") is True or archived is True
    ):
        raise HTTPException(400, "You cannot disable your own account.")
    if user_id == actor["_id"] and "role" in updates:
        new_role = _role_definition(database, updates["role"])
        if not new_role or "manage_accounts" not in new_role["permissions"]:
            raise HTTPException(400, "You cannot remove your own account-management access.")
    if (
        target.get("archived_at") is not None
        and updates.get("disabled") is False
        and archived is not False
    ):
        raise HTTPException(400, "Restore the account before enabling sign-in.")
    if (
        target["role"] == "administrator"
        and not target.get("disabled")
        and target.get("archived_at") is None
        and (
            updates.get("disabled") is True
            or archived is True
            or ("role" in updates and updates["role"] != "administrator")
        )
    ):
        other_admins = database.users.count_documents({
            "role": "administrator",
            "disabled": {"$ne": True},
            "archived_at": {"$exists": False},
            "_id": {"$ne": user_id},
        })
        if other_admins == 0:
            raise HTTPException(400, "At least one active administrator must remain.")
    set_updates = dict(updates)
    unset_updates = {}
    if archived is True:
        set_updates["disabled"] = True
        set_updates["archived_at"] = _now()
    elif archived is False:
        unset_updates["archived_at"] = ""
    update = {}
    if set_updates:
        update["$set"] = set_updates
    if unset_updates:
        update["$unset"] = unset_updates
    database.users.update_one({"_id": user_id}, update)
    return _safe_user(database.users.find_one({"_id": user_id}), database)


@app.delete("/api/admin/users/{user_id}")
def archive_user(
    user_id: str,
    actor=Depends(require_permission("manage_accounts")),
    database=Depends(_database),
):
    target = database.users.find_one({"_id": user_id})
    if not target:
        raise HTTPException(404, "User not found.")
    if target.get("archived_at") is not None:
        raise HTTPException(409, "Account is already archived.")
    if target["role"] == "administrator" and actor.get("role") != "administrator":
        raise HTTPException(403, "Only an administrator can manage administrator accounts.")
    if user_id == actor["_id"]:
        raise HTTPException(400, "You cannot archive your own account.")
    if (
        target["role"] == "administrator"
        and not target.get("disabled")
        and target.get("archived_at") is None
    ):
        other_admins = database.users.count_documents({
            "role": "administrator",
            "disabled": {"$ne": True},
            "archived_at": {"$exists": False},
            "_id": {"$ne": user_id},
        })
        if other_admins == 0:
            raise HTTPException(400, "At least one active administrator must remain.")
    database.users.update_one(
        {"_id": user_id},
        {"$set": {"disabled": True, "archived_at": _now()}},
    )
    return {"ok": True}


@app.get("/api/admin/incidents")
def admin_incidents(user=Depends(require_permission("manage_incidents")),
                    database=Depends(_database)):
    output = []
    for incident in database.incidents.find().sort("created_at", -1):
        members = database.incident_access.find({"incident_id": incident["_id"]})
        output.append({
            "id": incident["_id"],
            "name": incident["name"],
            "description": incident.get("description", ""),
            "members": [item["user_id"] for item in members],
        })
    return output


@app.post("/api/admin/incidents")
def create_incident(payload: CreateIncidentRequest,
                    user=Depends(require_permission("manage_incidents")),
                    database=Depends(_database)):
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "Incident name cannot be empty.")
    incident = {
        "_id": uuid.uuid4().hex,
        "name": name,
        "description": payload.description.strip(),
        "created_by": user["_id"],
        "created_at": _now(),
    }
    database.incidents.insert_one(incident)
    return {
        "id": incident["_id"],
        "name": incident["name"],
        "description": incident["description"],
    }


@app.post("/api/admin/incidents/{incident_id}/members")
def add_incident_member(incident_id: str, payload: IncidentMemberRequest,
                        user=Depends(require_permission("manage_incidents")),
                        database=Depends(_database)):
    if not database.incidents.find_one({"_id": incident_id}):
        raise HTTPException(404, "Incident not found.")
    member = database.users.find_one({
        "_id": payload.user_id,
        "disabled": {"$ne": True},
        "archived_at": {"$exists": False},
    })
    if not member:
        raise HTTPException(404, "Active user not found.")
    database.incident_access.update_one(
        {"user_id": member["_id"], "incident_id": incident_id},
        {"$setOnInsert": {
            "user_id": member["_id"],
            "incident_id": incident_id,
            "created_at": _now(),
        }},
        upsert=True,
    )
    return {"ok": True}


@app.delete("/api/admin/incidents/{incident_id}/members/{user_id}")
def remove_incident_member(incident_id: str, user_id: str,
                           user=Depends(require_permission("manage_incidents")),
                           database=Depends(_database)):
    database.incident_access.delete_one({
        "incident_id": incident_id,
        "user_id": user_id,
    })
    return {"ok": True}


@app.get("/admin/users")
def admin_users_page(
    user=Depends(require_any_permission("manage_accounts", "manage_incidents"))
):
    return FileResponse(VIEWER / "admin.html")


@app.get("/viewer/vendor/{asset_path:path}")
def viewer_vendor_asset(asset_path: str):
    vendor_root = (VIEWER / "vendor").resolve()
    path = (vendor_root / asset_path).resolve()
    if vendor_root not in path.parents or not path.is_file():
        raise HTTPException(404, "Asset not found.")
    return FileResponse(path)


@app.get("/login.html")
def login_html_alias():
    return RedirectResponse("/login", status_code=307)


@app.get("/api/auth/me")
def auth_me(user=Depends(current_user)):
    return _safe_user(user)


for folder in (RAW, WORK, EXPORTS):
    folder.mkdir(parents=True, exist_ok=True)
