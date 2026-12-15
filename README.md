# DepthWizard

DepthWizard is a disaster-response web application for analyzing aerial
imagery, estimating building heights, organizing incident information, and
viewing results in an interactive 3D scene.

## What the application does

1. An authorized user selects an incident and uploads an aerial image.
2. The app stores the original image, creates a processing job, and runs its
   image-analysis pipeline.
3. The pipeline estimates image depth with **Depth Anything V2** and uses
   shadow geometry to estimate building heights.
4. The app creates downloadable reports and scene assets, then displays the
   results in the archive and 3D viewer.

DepthWizard does **not** use a large language model (LLM). Depth Anything V2 is
a computer-vision depth-estimation model. The sign-in page and 3D viewer are
web interfaces; MongoDB/GridFS stores application records and files.

### Measurements and limitations

- The upload page offers Small, Base, and Large Depth Anything V2 models; Base
  is selected by default.
- Images without georeferencing or sun information may only produce relative
  measurements. Metric building-height calibration needs suitable image scale
  and shadow/sun information.
- The exported nDSM is height above local ground, not absolute elevation above
  sea level.
- First-time model loading requires internet access to obtain the model weights.

## Main features

- Upload aerial images and process them into scene results.
- Create incidents and restrict incident data to assigned users.
- Register viewers; administrators can create accounts, assign roles, and
  create custom permission roles.
- Upload supporting Excel and Word documents to an incident.
- Inspect scenes and download reports, individual exports, or a ZIP archive.
- Archive accounts while retaining their usernames, timestamps, memberships,
  jobs, and uploaded files.
- Store accounts, incidents, jobs, and uploaded/generated files in MongoDB and
  GridFS.

## Supported files and Excel details

### Files users can upload

| Purpose | Accepted formats |
| --- | --- |
| Aerial imagery for processing | `.tif`, `.tiff`, `.png`, `.jpg`, `.jpeg` |
| Incident supporting documents | Excel `.xlsx`, `.xls`; Word `.docx`, `.doc` |

The default maximum upload size is 2 GiB per file. It can be changed with the
`MAX_UPLOAD_BYTES` environment variable. Supporting spreadsheets and Word
documents are stored with their incident so authorized users can download them;
they are **not automatically parsed as model input**.

### Files generated for a processed scene

Depending on the pipeline run and available source metadata, the export folder
can include:

- `<scene>_ndsm_eave.tif` and `<scene>_ndsm_ridge.tif` — GeoTIFF height rasters.
- `<scene>_ndsm_ref.tif` — optional LiDAR reference raster when validation data
  is available.
- `<scene>_heatmap.png` — quick-look visualization.
- `<scene>_buildings.csv` — per-building data such as IDs, centroids, areas,
  and height measurements.
- `<scene>_mesh.obj` and its `.mtl` material file — 3D mesh export.
- `<scene>_metrics.json` — scene metrics.
- `<scene>_report.xlsx` — generated Excel workbook.
- `<scene>_report.docx` — generated Word report.
- `<scene>_exports.zip` — ZIP bundle of the generated export files.

The generated Excel workbook has a **Scene summary** sheet containing processing
mode, available scene measurements, metadata, and metrics. When the buildings
CSV exists, it also has a **Buildings** sheet populated from that CSV. The
reports describe the processed scene; user-uploaded supporting spreadsheets
remain separate documents.

Generated files are uploaded to GridFS after export. If an export or file-storage
step fails, check the job’s `export_error` and `artifact_error` fields in
MongoDB; a job can finish processing while an export has failed to save. Demo
scenes and working caches may use local project files instead of GridFS.

## Run locally on Windows (no Docker required)

### Requirements

- Python available as `python` in PowerShell.
- MongoDB Community Server running on the laptop.
- MongoDB Compass is useful for viewing MongoDB, but Compass alone is not the
  MongoDB server.
- Internet access for the first model download.

Open PowerShell in the project folder:

```powershell
cd "C:\SIH 2026 Proj\depthwizard-main\depthwizard-main"
```

Create a virtual environment and install dependencies. PyTorch and Torchvision
are installed separately as CPU packages to avoid downloading the CUDA build:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision
python -m pip install -r requirements.txt
```

Copy the example configuration:

```powershell
Copy-Item .env.example .env
```

For a local MongoDB server without authentication, edit `.env` and set:

```dotenv
MONGO_URI=mongodb://127.0.0.1:27017/depthwizard
MONGO_DATABASE=depthwizard
SESSION_SECRET=paste-a-random-secret-here
COOKIE_SECURE=false
MAX_UPLOAD_BYTES=2147483648
```

Generate a session secret:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Paste the generated value into `SESSION_SECRET`. If MongoDB authentication is
enabled, configure `MONGO_URI` with the correct local credentials. Keep `.env`
private; it is excluded from Git.

Create the first administrator and start the server:

```powershell
python scripts\create_admin.py
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

The administrator setup script prompts you to create a username and password;
there are no default credentials. Open <http://127.0.0.1:8000/login>. Public
sign-ups start as Viewers, and an administrator assigns their permissions and
incident access.

Stop the server with `Ctrl+C`. Restart it after changing backend Python code.
Browser pages are served from the project files; reload the page to see frontend
changes.

## Accounts, roles, and incidents

- **Administrator** — manages accounts, incidents, all permissions, and custom
  roles.
- **Uploader / operator** — can upload/process images and use other permissions
  assigned to their role.
- **Viewer** — can view assigned scenes and results according to their
  permissions.
- **Custom roles** — administrators can combine upload/AI, supporting-document,
  result-viewing, export-download, incident-management, and account-management
  permissions.

Incident membership scopes access to incident data. Selecting a role on the
login page only verifies the account's assigned role; it does not grant that
role. Archiving an account blocks sign-in but preserves the account record and
its associated disaster history and files.

## MongoDB and MongoDB Compass

The default database name is `depthwizard`. `MONGO_DATABASE` can change it.
With the local no-auth configuration above, connect Compass to
`mongodb://127.0.0.1:27017`, then open the `depthwizard` database.

| Collection | What it stores |
| --- | --- |
| `users` | Username, display name, role ID, disabled/archive status, and timestamps such as `created_at` and `archived_at`. |
| `roles` | Custom role name, permissions, and created/updated timestamps. Built-in roles are defined in the application. |
| `incidents` | Incident name/description, creator, and creation timestamp. |
| `incident_access` | User-to-incident assignments and assignment timestamp. |
| `jobs` | Scene/job IDs, owner and incident IDs, original filename, status/stage/progress, metadata, measurements, timestamps, errors, and generated-file references. |
| `files.files` | GridFS filename, size, upload date, and metadata such as owner, incident, job, file kind, and content type. |
| `files.chunks` | The binary contents of GridFS files, stored as chunks. |

GridFS file kinds include `source-image`, `supporting-document`, `export`,
`archive`, `intermediate`, and `viewer-asset`. Use the app's incident document
links and archive download links for individual files; do not try to assemble
`files.chunks` manually. Passwords are hashed, not stored as readable text.

### Back up MongoDB

MongoDB Database Tools provide `mongodump` and `mongorestore`. For a local
no-auth database, a compressed full database backup can be made with:

```powershell
mongodump --uri="mongodb://127.0.0.1:27017/depthwizard" --archive="depthwizard.archive" --gzip
```

Restore that archive with:

```powershell
mongorestore --uri="mongodb://127.0.0.1:27017" --archive="depthwizard.archive" --gzip
```

The dump includes both GridFS collections, so it preserves file metadata and
binary chunks together. Store backups securely because they contain account and
incident data.

## Tests

From the project folder with the virtual environment activated:

```powershell
python -m unittest discover -s tests -v
```

## Troubleshooting

- **MongoDB connection error:** make sure MongoDB Community Server is running
  and `MONGO_URI` points to it. Compass is a client, not the database service.
- **Torchvision is missing:** install CPU PyTorch and Torchvision using the
  command above, then install `requirements.txt` and restart the app.
- **Session-secret startup error:** set `SESSION_SECRET` to the generated
  random value in `.env`.
- **Relative-mode or missing sun information:** the image lacks metadata needed
  for calibrated metric measurements; use suitable georeferenced imagery with
  sun information when available.
- **Missing exports:** inspect the job's `export_error` and `artifact_error`
  fields and the GridFS `files.files` metadata.

## Project structure

- `app.py` — FastAPI routes, authentication, permissions, processing jobs, and
  GridFS handling.
- `pipeline/` — image ingestion, depth estimation, geometry, and exports.
- `viewer/` — sign-in, sign-up, administration, upload, and 3D viewer pages.
- `reports.py` — generated Excel and Word reports.
- `storage.py` — MongoDB connection, indexes, and GridFS configuration.
- `scripts/create_admin.py` — first-administrator setup.
