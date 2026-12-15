from __future__ import annotations

import csv
import json
from pathlib import Path

from docx import Document
from openpyxl import Workbook


def _spreadsheet_value(value: str):
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        return value
    return int(number) if number.is_integer() else number


def create_reports(export_dir: Path, scene: str, job: dict) -> list[Path]:
    created = []
    metrics_path = export_dir / f"{scene}_metrics.json"
    metrics = json.loads(metrics_path.read_text()) if metrics_path.exists() else {}

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Scene summary"
    summary.append(["Field", "Value"])
    summary.append(["Scene", scene])
    summary.append(["Status", job.get("status", "done")])
    summary.append(["Mode", job.get("mode", "unknown")])
    for key in ("gsd_m", "buildings", "measured", "median_height_m",
                "repeatability_mae_m"):
        value = job.get(key)
        if value is not None:
            summary.append([key, value])
    scene_metadata = job.get("scene_metadata", {})
    if scene_metadata:
        summary.append(["Scene metadata", ""])
        for key, value in scene_metadata.items():
            summary.append([key, value])
    summary.append(["Metrics JSON", json.dumps(metrics, ensure_ascii=False)])

    buildings_csv = export_dir / f"{scene}_buildings.csv"
    if buildings_csv.exists():
        buildings = workbook.create_sheet("Buildings")
        with buildings_csv.open(newline="", encoding="utf-8-sig") as source:
            for row in csv.reader(source):
                buildings.append([_spreadsheet_value(cell) for cell in row])

    xlsx_path = export_dir / f"{scene}_report.xlsx"
    workbook.save(xlsx_path)
    created.append(xlsx_path)

    document = Document()
    document.add_heading(f"DepthWizard scene report: {scene}", 0)
    document.add_paragraph(
        "This report summarizes a single-image terrain and building-height "
        "processing job. Check the scene mode and metadata before treating "
        "height values as metric measurements."
    )
    for label, key in (
        ("Processing mode", "mode"),
        ("Ground sample distance (m/px)", "gsd_m"),
        ("Buildings detected", "buildings"),
        ("Buildings measured from shadow", "measured"),
        ("Median measured height (m)", "median_height_m"),
        ("Repeatability MAE (m)", "repeatability_mae_m"),
    ):
        value = job.get(key)
        if value is not None:
            document.add_paragraph(f"{label}: {value}")

    document.add_heading("Scene metadata", level=1)
    if scene_metadata:
        document.add_paragraph(json.dumps(
            scene_metadata, indent=2, ensure_ascii=False
        ))
    document.add_paragraph(json.dumps(metrics, indent=2, ensure_ascii=False))
    docx_path = export_dir / f"{scene}_report.docx"
    document.save(docx_path)
    created.append(docx_path)
    return created
