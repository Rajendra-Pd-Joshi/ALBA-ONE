"""Step 7 tests: real document extraction + MLflow/deployment adapters.

Fixtures (docx/xlsx/pdf/txt/csv/png) are generated for real in tmp dirs;
MLflow and GitHub/health traffic goes through httpx.MockTransport only —
no live network, no secrets.
"""

from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path
from typing import Any

from . import _bootstrap  # noqa: F401
import httpx
import pytest

from alba_one.mcp_servers.adapters import (
    AdapterConfigError,
    DeploymentStatusAdapter,
    MLflowAdapter,
)
from alba_one.mcp_servers.document_extraction.extractor import (
    DocumentExtractionError,
    PathTraversalError,
    extract_document,
)


def _minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


@pytest.fixture()
def doc_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "docs"
    root.mkdir()
    monkeypatch.setenv("DOCUMENT_EXTRACTION_ROOT", str(root))
    return root


def test_extract_txt_csv_and_base64(doc_root: Path) -> None:
    (doc_root / "sop.txt").write_text("cold chain SOP\n2-8C", encoding="utf-8")
    result = extract_document("sop.txt")
    assert result["format"] == "txt"
    assert "cold chain SOP" in result["extracted_text"]
    assert result["provenance"]["source"] == "local_path"
    assert result["provenance"]["sha256"]

    csv_b64 = base64.b64encode(b"port,berth\nYokohama,TYO-B3\n").decode()
    result = extract_document("ports.csv", content_base64=csv_b64)
    assert result["format"] == "csv"
    assert result["tables_extracted"] == 1
    assert result["tables"][0]["rows"][1] == ["Yokohama", "TYO-B3"]
    assert result["provenance"]["source"] == "base64"


def test_extract_docx_xlsx_pdf(doc_root: Path) -> None:
    import docx
    from openpyxl import Workbook

    document = docx.Document()
    document.add_paragraph("Pharma cold-chain escalation SOP")
    table = document.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "metric"
    table.rows[0].cells[1].text = "limit"
    table.rows[1].cells[0].text = "temp_c"
    table.rows[1].cells[1].text = "8"
    document.save(str(doc_root / "sop.docx"))
    result = extract_document("sop.docx")
    assert result["format"] == "docx"
    assert "escalation SOP" in result["extracted_text"]
    assert result["tables"][0]["rows"][1] == ["temp_c", "8"]

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "berths"
    sheet.append(["port", "berth", "capacity"])
    sheet.append(["Yokohama", "TYO-B3", 42])
    workbook.save(str(doc_root / "berths.xlsx"))
    result = extract_document("berths.xlsx")
    assert result["format"] == "xlsx"
    assert result["tables"][0]["sheet"] == "berths"
    assert result["tables"][0]["rows"][1] == ["Yokohama", "TYO-B3", 42]
    assert "Yokohama" in result["extracted_text"]

    (doc_root / "note.pdf").write_bytes(_minimal_pdf("Hello ALBA ONE"))
    result = extract_document("note.pdf")
    assert result["format"] == "pdf"
    assert "Hello ALBA ONE" in result["extracted_text"]
    assert result["metadata"]["page_count"] == 1
    assert result["provenance"]["extractor"] == "pypdf"


def test_docx_zip_xml_fallback(doc_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import docx

    document = docx.Document()
    document.add_paragraph("fallback paragraph")
    buf = io.BytesIO()
    document.save(buf)
    monkeypatch.setitem(sys.modules, "docx", None)  # forces ImportError on import
    result = extract_document(
        "fallback.docx", content_base64=base64.b64encode(buf.getvalue()).decode()
    )
    assert "fallback paragraph" in result["extracted_text"]
    assert result["provenance"]["extractor"] == "zip_xml_fallback"


def test_extract_image_metadata_ocr_labelled(doc_root: Path) -> None:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (16, 8), color=(10, 20, 30)).save(buf, format="PNG")
    result = extract_document("scan.png", content_base64=base64.b64encode(buf.getvalue()).decode())
    assert result["format"] == "png"
    assert result["metadata"]["width"] == 16
    assert result["metadata"]["height"] == 8
    if result["metadata"]["ocr_status"] == "ocr_unavailable":
        assert result["extracted_text"] == ""
    else:
        assert result["metadata"]["ocr_status"] == "ocr_completed"


def test_traversal_and_remote_and_missing_root_blocked(
    doc_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secret.txt").write_text("outside", encoding="utf-8")
    with pytest.raises(PathTraversalError):
        extract_document("../secret.txt")
    with pytest.raises(PathTraversalError):
        extract_document(str(tmp_path / "secret.txt"))
    (doc_root / "link.txt").symlink_to(tmp_path / "secret.txt")
    with pytest.raises(PathTraversalError):
        extract_document("link.txt")
    with pytest.raises(DocumentExtractionError, match="Remote URI"):
        extract_document("https://example.invalid/doc.pdf")
    monkeypatch.delenv("DOCUMENT_EXTRACTION_ROOT")
    with pytest.raises(DocumentExtractionError, match="DOCUMENT_EXTRACTION_ROOT"):
        extract_document("sop.txt")


# ---------------------------------------------------------------- MLflow ---

_RUNS = {
    "run_base": {"ndcg_at_10": 0.86, "hallucination_rate": 0.010, "p95_latency_ms": 410.0},
    "run_cand": {"ndcg_at_10": 0.892, "hallucination_rate": 0.008, "p95_latency_ms": 385.0},
    "run_bad": {"ndcg_at_10": 0.70, "hallucination_rate": 0.050, "p95_latency_ms": 900.0},
}


def _mlflow_handler(request: httpx.Request) -> httpx.Response:
    assert request.headers.get("authorization") == "Bearer test-token"
    path = request.url.path
    if path.endswith("/experiments/search"):
        return httpx.Response(
            200,
            json={
                "experiments": [
                    {"experiment_id": "42", "name": "routing", "lifecycle_stage": "active"}
                ]
            },
        )
    if path.endswith("/runs/get"):
        run_id = request.url.params["run_id"]
        metrics = [{"key": k, "value": v} for k, v in _RUNS[run_id].items()]
        return httpx.Response(
            200,
            json={
                "run": {
                    "info": {"run_id": run_id, "experiment_id": "42", "status": "FINISHED"},
                    "data": {"metrics": metrics, "params": [{"key": "lr", "value": "0.01"}]},
                }
            },
        )
    if path.endswith("/runs/search"):
        body = json.loads(request.content)
        assert body["experiment_ids"] == ["42"]
        metrics = [{"key": k, "value": v} for k, v in _RUNS["run_cand"].items()]
        return httpx.Response(
            200,
            json={
                "runs": [
                    {
                        "info": {"run_id": "run_cand", "experiment_id": "42", "status": "FINISHED"},
                        "data": {"metrics": metrics},
                    }
                ]
            },
        )
    if path.endswith("/model-versions/search"):
        return httpx.Response(
            200,
            json={
                "model_versions": [
                    {
                        "name": "ALBA-NEPTUNE",
                        "version": "3",
                        "current_stage": "Production",
                        "status": "READY",
                        "run_id": "run_base",
                    },
                    {
                        "name": "ALBA-NEPTUNE",
                        "version": "4",
                        "current_stage": "Staging",
                        "status": "READY",
                        "run_id": "run_cand",
                    },
                ]
            },
        )
    if path.endswith("/model-versions/get"):
        assert request.url.params["name"] == "ALBA-NEPTUNE"
        return httpx.Response(200, json={"model_version": {"run_id": "run_cand"}})
    return httpx.Response(404, json={"error_code": "NOT_FOUND"})


def _mlflow(env_extra: dict[str, str] | None = None) -> MLflowAdapter:
    env = {
        "MLFLOW_TRACKING_URI": "https://mlflow.example.invalid",
        "MLFLOW_TRACKING_TOKEN": "test-token",
        **(env_extra or {}),
    }
    return MLflowAdapter(transport=httpx.MockTransport(_mlflow_handler), env=env)


def test_mlflow_list_get_compare_versions() -> None:
    with _mlflow() as adapter:
        experiments = adapter.list_experiments("tenant_1")
        assert experiments["experiments"][0]["experiment_id"] == "42"
        assert experiments["mode"] == "live"

        run = adapter.get_run("42", tenant_id="tenant_1")
        assert run["run_id"] == "run_cand"
        assert run["metrics"]["ndcg_at_10"] == pytest.approx(0.892)

        compared = adapter.compare_runs("run_base", "run_cand", "tenant_1")
        assert compared["deltas"]["ndcg_at_10_delta"] == pytest.approx(0.032)
        assert compared["deltas"]["p95_latency_ms_delta"] == pytest.approx(-25.0)
        assert compared["deltas"]["regression_detected"] is False

        versions = adapter.get_model_versions("ALBA-NEPTUNE", "tenant_1")
        assert versions["versions"][1] == {
            "version_tag": "ALBA-NEPTUNE@4",
            "version": "4",
            "stage": "Staging",
            "status": "READY",
            "run_id": "run_cand",
        }


def test_mlflow_release_readiness_computed_from_thresholds() -> None:
    with _mlflow() as adapter:
        ready = adapter.get_release_readiness_summary("ALBA-NEPTUNE@4", "tenant_1")
        assert ready["ready_for_canary"] is True
        assert ready["safety_eval_passed"] is True
        assert ready["run_id"] == "run_cand"
        assert all(c["passed"] for c in ready["checks"])

        not_ready = adapter.get_release_readiness_summary("candidate", "tenant_1", run_id="run_bad")
        assert not_ready["ready_for_canary"] is False
        assert not_ready["safety_eval_passed"] is False

    strict = _mlflow({"MLFLOW_RELEASE_THRESHOLDS_JSON": '{"ndcg_at_10": 0.95}'})
    with strict:
        assert (
            strict.get_release_readiness_summary("x", run_id="run_cand")["ready_for_canary"]
            is False
        )

    with pytest.raises(AdapterConfigError, match="MLFLOW_TRACKING_URI"):
        MLflowAdapter(env={})


# ------------------------------------------------------------- deployment ---


def _deployment_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "api.github.com":
        assert request.url.path == "/repos/acme/alba/actions/runs"
        assert request.headers.get("authorization") == "Bearer gh-test"
        return httpx.Response(
            200,
            json={
                "workflow_runs": [
                    {
                        "id": 7,
                        "name": "CI",
                        "status": "completed",
                        "conclusion": "success",
                        "head_branch": "main",
                        "html_url": "https://example.invalid/run/7",
                        "created_at": "2026-12-17T00:00:00Z",
                    }
                ]
            },
        )
    if request.url.host == "health.example.invalid":
        return httpx.Response(200, json={"status": "ok"})
    return httpx.Response(404)


def test_deployment_live_github_and_health() -> None:
    env: dict[str, Any] = {
        "DEPLOYMENT_STATUS_MODE": "live",
        "APP_ENV": "production",
        "GITHUB_REPO": "acme/alba",
        "GITHUB_TOKEN": "gh-test",
        "DEPLOYMENT_HEALTH_URLS_JSON": json.dumps(
            {"production": ["https://health.example.invalid/healthz"]}
        ),
        "DEPLOYMENT_ACTIVE_MODEL_VERSION": "ALBA-NEPTUNE-V2.3",
        "DEPLOYMENT_CANARY_MODEL_VERSION": "ALBA-NEPTUNE-V2.4",
        "DEPLOYMENT_CANARY_TRAFFIC_PCT": "10",
    }
    adapter = DeploymentStatusAdapter(transport=httpx.MockTransport(_deployment_handler), env=env)
    status = adapter.get_environment_status("production", "tenant_1")
    assert status["mode"] == "live"
    assert status["labelled_fake"] is False
    assert status["healthy"] is True
    assert status["active_model_version"] == "ALBA-NEPTUNE-V2.3"
    assert status["canary_traffic_pct"] == 10
    assert status["pipeline"]["latest_run"]["conclusion"] == "success"
    assert status["health_checks"][0]["status_code"] == 200


def test_deployment_fake_labelled_and_forbidden_in_production() -> None:
    fake = DeploymentStatusAdapter(env={"DEPLOYMENT_STATUS_MODE": "fake", "APP_ENV": "test"})
    status = fake.get_environment_status("development", "tenant_1")
    assert status["mode"] == "fake"
    assert status["labelled_fake"] is True
    assert status["healthy"] is True

    for app_env in ("staging", "production"):
        with pytest.raises(AdapterConfigError, match="forbidden in staging/production"):
            DeploymentStatusAdapter(env={"DEPLOYMENT_STATUS_MODE": "fake", "APP_ENV": app_env})

    with pytest.raises(AdapterConfigError, match="GITHUB_REPO"):
        DeploymentStatusAdapter(
            env={"DEPLOYMENT_STATUS_MODE": "live", "APP_ENV": "production"}
        ).get_environment_status("production")
