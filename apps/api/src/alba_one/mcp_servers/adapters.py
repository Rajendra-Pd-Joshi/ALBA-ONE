"""Real MLflow + deployment-status adapters for MCP servers (Step 7).

Replaces the hard-coded demo handler data with live REST calls while
preserving the existing handler output keys where feasible
(``experiments``/``metrics``/``deltas``/``versions``/``ready_for_canary`` and
``active_model_version``/``canary_model_version``/``canary_traffic_pct``/
``healthy``). Both adapters accept an injectable ``httpx`` transport so tests
run against ``httpx.MockTransport`` with no live network.

MLflow (``MLflowAdapter``, always live; no fake mode):
- ``MLFLOW_TRACKING_URI`` (required), ``MLFLOW_TRACKING_TOKEN`` (optional,
  sent as a bearer token, never returned/logged).
- ``MLFLOW_RELEASE_THRESHOLDS_JSON``: release-gate thresholds, e.g.
  ``{"ndcg_at_10": {"min": 0.85}, "hallucination_rate": {"max": 0.02}}``
  (a bare number means ``min``). Defaults are used when unset.
- ``MLFLOW_RELEASE_APPROVER_ROLE`` (default ``AI Governance Lead``),
  ``MLFLOW_REGRESSION_TOLERANCE`` (default ``0``).

Deployment status (``DeploymentStatusAdapter``):
- ``DEPLOYMENT_STATUS_MODE=fake|live`` (default ``fake``, always labelled
  via ``mode``/``labelled_fake`` in the output). Fake mode is forbidden when
  ``APP_ENV`` is ``staging``/``production``, mirroring the startup checks for
  other fake modes.
- Live mode: ``GITHUB_REPO`` (``owner/repo``) + optional ``GITHUB_TOKEN``
  for GitHub Actions runs (``GITHUB_API_BASE_URL`` overridable,
  ``DEPLOYMENT_GITHUB_BRANCH`` optional filter), and
  ``DEPLOYMENT_HEALTH_URLS_JSON`` health checks — a JSON list of URLs, a
  ``{name: url}`` object, or ``{environment: [url, ...]}``.
- ``DEPLOYMENT_ACTIVE_MODEL_VERSION`` / ``DEPLOYMENT_CANARY_MODEL_VERSION`` /
  ``DEPLOYMENT_CANARY_TRAFFIC_PCT`` report rollout state in live mode
  (``None``/``0`` when unset — never fabricated).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any

import httpx

_LOWER_IS_BETTER = ("latency", "hallucination", "error", "loss", "cost", "p95", "p99")
_DEFAULT_THRESHOLDS: dict[str, dict[str, float]] = {
    "ndcg_at_10": {"min": 0.85},
    "hallucination_rate": {"max": 0.02},
    "p95_latency_ms": {"max": 500.0},
}
_PROD_ENVS = {"staging", "production", "prod"}


class AdapterError(RuntimeError):
    """Adapter call failed (config, HTTP, or malformed upstream response)."""


class AdapterConfigError(AdapterError):
    """Required adapter configuration (env) is missing or invalid."""


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


class MLflowAdapter:
    """MLflow Tracking/Registry REST adapter (``/api/2.0/mlflow/...``)."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._env = _env(env)
        base = self._env.get("MLFLOW_TRACKING_URI", "").strip().rstrip("/")
        if not base:
            raise AdapterConfigError(
                "MLFLOW_TRACKING_URI is not set; MLflow adapter cannot run "
                "(there is no fake MLflow mode)."
            )
        headers = {"Content-Type": "application/json"}
        token = self._env.get("MLFLOW_TRACKING_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=base, transport=transport, headers=headers, timeout=timeout
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> MLflowAdapter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise AdapterError(f"MLflow request {method} {path} failed: {exc}") from exc
        if response.status_code >= 400:
            raise AdapterError(
                f"MLflow request {method} {path} returned HTTP {response.status_code}."
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise AdapterError(f"MLflow response for {path} was not JSON.") from exc
        if not isinstance(payload, dict):
            raise AdapterError(f"MLflow response for {path} was not a JSON object.")
        return payload

    @staticmethod
    def _metrics(run: Mapping[str, Any]) -> dict[str, float]:
        data = run.get("data") or {}
        return {
            str(m["key"]): float(m["value"])
            for m in data.get("metrics") or []
            if "key" in m and "value" in m
        }

    @staticmethod
    def _params(run: Mapping[str, Any]) -> dict[str, str]:
        data = run.get("data") or {}
        return {
            str(p["key"]): str(p.get("value", "")) for p in data.get("params") or [] if "key" in p
        }

    def _get_run_raw(self, run_id: str) -> dict[str, Any]:
        payload = self._request("GET", "/api/2.0/mlflow/runs/get", params={"run_id": run_id})
        run = payload.get("run")
        if not isinstance(run, dict):
            raise AdapterError(f"MLflow run '{run_id}' not found in response.")
        return run

    def list_experiments(self, tenant_id: str | None = None) -> dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/2.0/mlflow/experiments/search",
            json={"max_results": 100, "view_type": "ACTIVE_ONLY"},
        )
        experiments = [
            {
                "experiment_id": str(exp.get("experiment_id", "")),
                "name": str(exp.get("name", "")),
                "status": str(exp.get("lifecycle_stage", "active")),
            }
            for exp in payload.get("experiments") or []
        ]
        return {
            "tenant_id": tenant_id,
            "experiments": experiments,
            "mode": "live",
            "source": "mlflow",
        }

    def get_run(
        self,
        experiment_id: str | None = None,
        *,
        run_id: str | None = None,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Get run metrics; by ``run_id``, else latest run of ``experiment_id``."""
        if run_id:
            run = self._get_run_raw(run_id)
        elif experiment_id:
            payload = self._request(
                "POST",
                "/api/2.0/mlflow/runs/search",
                json={
                    "experiment_ids": [experiment_id],
                    "max_results": 1,
                    "order_by": ["attributes.start_time DESC"],
                },
            )
            runs = payload.get("runs") or []
            if not runs:
                raise AdapterError(f"No MLflow runs found for experiment '{experiment_id}'.")
            run = runs[0]
        else:
            raise AdapterConfigError("get_run requires experiment_id or run_id.")
        info = run.get("info") or {}
        return {
            "tenant_id": tenant_id,
            "experiment_id": str(info.get("experiment_id", experiment_id or "")),
            "run_id": str(info.get("run_id", run_id or "")),
            "status": str(info.get("status", "")),
            "metrics": self._metrics(run),
            "params": self._params(run),
            "mode": "live",
            "source": "mlflow",
        }

    def compare_runs(
        self,
        baseline_id: str,
        candidate_id: str,
        tenant_id: str | None = None,
    ) -> dict[str, Any]:
        """Compare two runs by run id; deltas are candidate minus baseline."""
        baseline = self._metrics(self._get_run_raw(baseline_id))
        candidate = self._metrics(self._get_run_raw(candidate_id))
        try:
            tolerance = float(self._env.get("MLFLOW_REGRESSION_TOLERANCE", "0") or 0)
        except ValueError as exc:
            raise AdapterConfigError("MLFLOW_REGRESSION_TOLERANCE must be a number.") from exc
        deltas: dict[str, Any] = {}
        regression = False
        for key in sorted(baseline.keys() & candidate.keys()):
            delta = candidate[key] - baseline[key]
            deltas[f"{key}_delta"] = delta
            lower_better = any(token in key.lower() for token in _LOWER_IS_BETTER)
            if (lower_better and delta > tolerance) or (not lower_better and delta < -tolerance):
                regression = True
        deltas["regression_detected"] = regression
        return {
            "tenant_id": tenant_id,
            "baseline_id": baseline_id,
            "candidate_id": candidate_id,
            "baseline_metrics": baseline,
            "candidate_metrics": candidate,
            "deltas": deltas,
            "mode": "live",
            "source": "mlflow",
        }

    def get_model_versions(self, model_family: str, tenant_id: str | None = None) -> dict[str, Any]:
        payload = self._request(
            "POST",
            "/api/2.0/mlflow/model-versions/search",
            json={"filter": f"name='{model_family}'", "max_results": 100},
        )
        versions = [
            {
                "version_tag": f"{mv.get('name', model_family)}@{mv.get('version', '')}",
                "version": str(mv.get("version", "")),
                "stage": str(mv.get("current_stage", "None")),
                "status": str(mv.get("status", "")),
                "run_id": str(mv.get("run_id", "")),
            }
            for mv in payload.get("model_versions") or []
        ]
        return {
            "tenant_id": tenant_id,
            "model_family": model_family,
            "versions": versions,
            "mode": "live",
            "source": "mlflow",
        }

    def _thresholds(self) -> dict[str, dict[str, float]]:
        raw = self._env.get("MLFLOW_RELEASE_THRESHOLDS_JSON", "").strip()
        if not raw:
            return dict(_DEFAULT_THRESHOLDS)
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise AdapterConfigError("MLFLOW_RELEASE_THRESHOLDS_JSON is not valid JSON.") from exc
        if not isinstance(parsed, dict) or not parsed:
            raise AdapterConfigError(
                "MLFLOW_RELEASE_THRESHOLDS_JSON must be a non-empty JSON object."
            )
        thresholds: dict[str, dict[str, float]] = {}
        for metric, spec in parsed.items():
            if isinstance(spec, (int, float)):
                thresholds[str(metric)] = {"min": float(spec)}
            elif isinstance(spec, dict) and spec.keys() & {"min", "max"}:
                thresholds[str(metric)] = {k: float(spec[k]) for k in ("min", "max") if k in spec}
            else:
                raise AdapterConfigError(
                    f"Invalid threshold for '{metric}': use a number or "
                    '{"min": x} / {"max": y}.'
                )
        return thresholds

    def get_release_readiness_summary(
        self,
        version_tag: str,
        tenant_id: str | None = None,
        *,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute canary readiness from a run's metrics vs env thresholds.

        ``version_tag`` may be ``model_name@version`` (resolved via the
        registry to its run) or any label when ``run_id`` is given directly.
        A missing metric fails its check (never silently passes).
        """
        resolved_run_id = run_id
        if not resolved_run_id and "@" in version_tag:
            name, _, version = version_tag.partition("@")
            payload = self._request(
                "GET",
                "/api/2.0/mlflow/model-versions/get",
                params={"name": name, "version": version},
            )
            mv = payload.get("model_version") or {}
            resolved_run_id = str(mv.get("run_id") or "") or None
        if not resolved_run_id:
            raise AdapterConfigError(
                "Release readiness needs run_id or version_tag as "
                "'model_name@version' to resolve the evaluated run."
            )
        metrics = self._metrics(self._get_run_raw(resolved_run_id))
        checks: list[dict[str, Any]] = []
        for metric, spec in sorted(self._thresholds().items()):
            value = metrics.get(metric)
            for operator, threshold in sorted(spec.items()):
                passed = value is not None and (
                    value >= threshold if operator == "min" else value <= threshold
                )
                checks.append(
                    {
                        "metric": metric,
                        "value": value,
                        "operator": operator,
                        "threshold": threshold,
                        "passed": passed,
                    }
                )
        ready = bool(checks) and all(c["passed"] for c in checks)
        return {
            "tenant_id": tenant_id,
            "version_tag": version_tag,
            "run_id": resolved_run_id,
            "ready_for_canary": ready,
            "safety_eval_passed": ready,
            "required_approver_role": self._env.get(
                "MLFLOW_RELEASE_APPROVER_ROLE", "AI Governance Lead"
            ),
            "metrics": metrics,
            "checks": checks,
            "mode": "live",
            "source": "mlflow",
        }


class DeploymentStatusAdapter:
    """CI/CD + environment health adapter (labelled fake or live)."""

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._env = _env(env)
        self.mode = self._env.get("DEPLOYMENT_STATUS_MODE", "fake").strip().lower()
        if self.mode not in {"fake", "live"}:
            raise AdapterConfigError(
                f"DEPLOYMENT_STATUS_MODE must be 'fake' or 'live', got '{self.mode}'."
            )
        app_env = self._env.get("APP_ENV", "").strip().lower()
        if self.mode == "fake" and app_env in _PROD_ENVS:
            raise AdapterConfigError(
                "DEPLOYMENT_STATUS_MODE=fake is forbidden in staging/production; "
                "set DEPLOYMENT_STATUS_MODE=live with GITHUB_REPO / "
                "DEPLOYMENT_HEALTH_URLS_JSON configured."
            )
        self._transport = transport
        self._timeout = timeout

    def _health_urls(self, environment: str) -> list[str]:
        raw = self._env.get("DEPLOYMENT_HEALTH_URLS_JSON", "").strip()
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise AdapterConfigError("DEPLOYMENT_HEALTH_URLS_JSON is not valid JSON.") from exc
        if isinstance(parsed, list):
            return [str(u) for u in parsed]
        if isinstance(parsed, dict):
            scoped = parsed.get(environment)
            if isinstance(scoped, list):
                return [str(u) for u in scoped]
            if isinstance(scoped, str):
                return [scoped]
            # {name: url} mapping applies to every environment.
            return [str(u) for u in parsed.values() if isinstance(u, str)]
        raise AdapterConfigError("DEPLOYMENT_HEALTH_URLS_JSON must be a JSON list or object.")

    def get_environment_status(
        self, environment: str, tenant_id: str | None = None
    ) -> dict[str, Any]:
        if self.mode == "fake":
            return {
                "tenant_id": tenant_id,
                "environment": environment,
                "active_model_version": "ALBA-NEPTUNE-V2.3",
                "canary_model_version": "ALBA-NEPTUNE-V2.4",
                "canary_traffic_pct": 10,
                "healthy": True,
                "mode": "fake",
                "labelled_fake": True,
                "source": "fake_deployment_status",
            }
        repo = self._env.get("GITHUB_REPO", "").strip()
        health_urls = self._health_urls(environment)
        if not repo and not health_urls:
            raise AdapterConfigError(
                "Live deployment status needs GITHUB_REPO and/or "
                "DEPLOYMENT_HEALTH_URLS_JSON configured."
            )
        api_base = self._env.get("GITHUB_API_BASE_URL", "https://api.github.com").rstrip("/")
        headers = {"Accept": "application/vnd.github+json"}
        token = self._env.get("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
            headers["X-GitHub-Api-Version"] = "2022-11-28"
        runs: list[dict[str, Any]] = []
        health_checks: list[dict[str, Any]] = []
        with httpx.Client(
            base_url=api_base,
            transport=self._transport,
            headers=headers,
            timeout=self._timeout,
        ) as client:
            if repo:
                params: dict[str, Any] = {"per_page": 5}
                branch = self._env.get("DEPLOYMENT_GITHUB_BRANCH", "").strip()
                if branch:
                    params["branch"] = branch
                try:
                    response = client.get(f"/repos/{repo}/actions/runs", params=params)
                except httpx.HTTPError as exc:
                    raise AdapterError(f"GitHub Actions request failed: {exc}") from exc
                if response.status_code >= 400:
                    raise AdapterError(
                        f"GitHub Actions request returned HTTP {response.status_code}."
                    )
                for run in response.json().get("workflow_runs") or []:
                    runs.append(
                        {
                            "id": run.get("id"),
                            "name": run.get("name"),
                            "status": run.get("status"),
                            "conclusion": run.get("conclusion"),
                            "head_branch": run.get("head_branch"),
                            "html_url": run.get("html_url"),
                            "created_at": run.get("created_at"),
                        }
                    )
            for url in health_urls:
                try:
                    resp = client.get(url)
                    health_checks.append(
                        {
                            "url": url,
                            "status_code": resp.status_code,
                            "healthy": 200 <= resp.status_code < 300,
                        }
                    )
                except httpx.HTTPError as exc:
                    health_checks.append(
                        {"url": url, "status_code": None, "healthy": False, "error": str(exc)}
                    )
        if health_checks:
            healthy = all(c["healthy"] for c in health_checks)
        else:
            healthy = bool(runs) and runs[0].get("conclusion") == "success"
        try:
            canary_pct = int(self._env.get("DEPLOYMENT_CANARY_TRAFFIC_PCT", "0") or 0)
        except ValueError as exc:
            raise AdapterConfigError("DEPLOYMENT_CANARY_TRAFFIC_PCT must be an integer.") from exc
        return {
            "tenant_id": tenant_id,
            "environment": environment,
            "active_model_version": self._env.get("DEPLOYMENT_ACTIVE_MODEL_VERSION") or None,
            "canary_model_version": self._env.get("DEPLOYMENT_CANARY_MODEL_VERSION") or None,
            "canary_traffic_pct": canary_pct,
            "healthy": healthy,
            "mode": "live",
            "labelled_fake": False,
            "source": "github_actions+health_checks",
            "pipeline": {
                "repo": repo or None,
                "latest_run": runs[0] if runs else None,
                "runs": runs,
            },
            "health_checks": health_checks,
        }
