from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import time

import httpx

from incident_replay.replay import document_fingerprint, evaluate_flags

DEFAULT_CONFIG_PATH = Path(".flagsmith.local.json")
DEFAULT_FLAGS = ("fast_parser", "dedupe_checker", "innocent_banner")


@dataclass(frozen=True)
class FlagsmithConfig:
    """Connection details and credentials for a self-hosted Flagsmith environment."""

    flagsmith_url: str
    env_key: str
    server_key: str
    admin_key: str
    app_url: str = "http://127.0.0.1:18721"


def load_flagsmith_config(path: Path = DEFAULT_CONFIG_PATH) -> FlagsmithConfig:
    """Load self-hosted Flagsmith config from env vars or a local untracked JSON file."""
    file_data: dict[str, str] = {}
    if path.exists():
        file_data = json.loads(path.read_text())

    def _pick(env_name: str, file_key: str, default: str | None = None) -> str:
        value = os.environ.get(env_name) or file_data.get(file_key) or default
        if not value:
            raise ValueError(f"Missing {env_name} (or {file_key} in {path})")
        return value.rstrip("/") if "url" in file_key else value

    return FlagsmithConfig(
        flagsmith_url=_pick("FLAGSMITH_URL", "flagsmith_url", "http://127.0.0.1:18720"),
        env_key=_pick("FLAGSMITH_ENV_KEY", "env_key"),
        server_key=_pick("FLAGSMITH_SERVER_KEY", "server_key"),
        admin_key=_pick("FLAGSMITH_ADMIN_KEY", "admin_key"),
        app_url=_pick("INCIDENT_APP_URL", "app_url", "http://127.0.0.1:18721"),
    )


class FlagsmithLiveClient:
    """HTTP client for reading snapshots and patching flags in self-hosted Flagsmith."""

    def __init__(self, config: FlagsmithConfig, timeout: float = 10.0) -> None:
        self.config = config
        self.timeout = timeout

    def fetch_document(self) -> dict[str, object]:
        resp = httpx.get(
            f"{self.config.flagsmith_url}/api/v1/environment-document/",
            headers={"X-Environment-Key": self.config.server_key},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def set_flag_enabled(self, flag_name: str, enabled: bool) -> dict[str, object]:
        doc = self.fetch_document()
        match = next(
            (s for s in doc.get("feature_states", []) if s["feature"]["name"] == flag_name),
            None,
        )
        if match is None:
            raise ValueError(f"Flag {flag_name!r} not found in live Flagsmith environment")

        fs_id = match["django_id"]
        resp = httpx.patch(
            f"{self.config.flagsmith_url}/api/v1/environments/{self.config.env_key}/featurestates/{fs_id}/",
            headers={"Authorization": f"Api-Key {self.config.admin_key}"},
            json={"enabled": enabled},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        return resp.json()


class LiveFlagsmithTarget:
    """Live EnvTarget backed by self-hosted Flagsmith API and the FastAPI /import endpoint."""

    requires_batch_id = True

    def __init__(self, config: FlagsmithConfig, batch_id: str | None = None) -> None:
        self.client = FlagsmithLiveClient(config)
        self.app_url = config.app_url
        self.batch_id = batch_id

    def fingerprint(self) -> str:
        return document_fingerprint(self.client.fetch_document())

    def active_flags(
        self, identity: str = "demo-user", traits: dict[str, object] | None = None
    ) -> dict[str, bool]:
        return evaluate_flags(self.client.fetch_document(), identity=identity, traits=traits or {})

    def set_flag(self, flag_name: str, enabled: bool) -> dict[str, bool]:
        self.client.set_flag_enabled(flag_name, enabled)
        return self.active_flags()

    def get_batch(self, batch_id: str) -> dict[str, object]:
        resp = httpx.get(f"{self.app_url}/batches/{batch_id}", timeout=15.0)
        resp.raise_for_status()
        return resp.json()

    def run_live_import(
        self,
        raw_csv: bytes,
        identity: str = "demo-user",
        traits: dict[str, object] | None = None,
        batch_id: str | None = None,
    ) -> dict[str, object]:
        resolved_batch_id = batch_id or self.batch_id
        data = {"identity": identity, "capture": "false"}
        if resolved_batch_id:
            data["batch_id"] = resolved_batch_id
        resp = httpx.post(
            f"{self.app_url}/import",
            data=data,
            files={"file": ("payload.csv", raw_csv, "text/csv")},
            timeout=15.0,
        )
        resp.raise_for_status()
        body = resp.json()
        return {
            "batch_id": body.get("batch_id", resolved_batch_id),
            "consumed_flags": body["consumed_flags"],
            "status": body["status"],
            "error": body.get("error"),
            "records": body.get("records", []),
        }


def _detect_flagsmith_container(env: dict[str, str]) -> str:
    """Find a running Flagsmith container name across Compose project names."""
    proc = subprocess.run(
        ["docker", "ps", "--format", "{{.Names}}"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    for preferred in ("incident-replay-flagsmith-1", "missing-case-demo-flagsmith-1"):
        if preferred in names:
            return preferred
    for name in names:
        if "flagsmith" in name and "migrate" not in name:
            return name
    raise RuntimeError("No running Flagsmith container found; start compose.yaml first.")


def bootstrap_demo_container(
    container_name: str | None = None,
    docker_context: str | None = None,
    output_path: Path = DEFAULT_CONFIG_PATH,
    flagsmith_url: str = "http://127.0.0.1:18720",
    app_url: str = "http://127.0.0.1:18721",
) -> FlagsmithConfig:
    """Provision the demo org/project/environment, admin user, and API keys inside Flagsmith."""
    django_script = """
import json
from django.db import transaction
from api_keys.models import MasterAPIKey
from environments.models import Environment, EnvironmentAPIKey
from features.models import Feature, FeatureState
from organisations.models import Organisation, OrganisationRole, UserOrganisation
from projects.models import Project
from users.models import FFAdminUser

with transaction.atomic():
    org, _ = Organisation.objects.get_or_create(name="Incident Replay Demo")
    user, created = FFAdminUser.objects.get_or_create(
        email="demo@incidentreplay.local",
        defaults={"first_name": "Demo", "last_name": "User"},
    )
    if created:
        user.set_password("ToggleWars2026!")
        user.is_active = True
        user.save()
    membership = UserOrganisation.objects.filter(user=user, organisation=org).first()
    if membership is None:
        user.add_organisation(org, role=OrganisationRole.ADMIN)
    elif membership.role != OrganisationRole.ADMIN.name:
        membership.role = OrganisationRole.ADMIN.name
        membership.save(update_fields=["role"])
    proj, _ = Project.objects.get_or_create(organisation=org, name="Billing")
    env, _ = Environment.objects.get_or_create(project=proj, name="Demo")
    for fname in ("fast_parser", "dedupe_checker", "innocent_banner"):
        feat, _ = Feature.objects.get_or_create(project=proj, name=fname)
        FeatureState.objects.get_or_create(
            feature=feat, environment=env, feature_segment=None, defaults={"enabled": False}
        )
    skey, _ = EnvironmentAPIKey.objects.get_or_create(environment=env, name="FastAPI SDK Key")
    MasterAPIKey.objects.filter(organisation=org, name="Incident Replay Admin").delete()
    _, admin_key = MasterAPIKey.objects.create_key(
        organisation=org, name="Incident Replay Admin", is_admin=True
    )

print(json.dumps({
    "env_key": env.api_key,
    "server_key": skey.key,
    "admin_key": admin_key,
}))
"""
    env = os.environ.copy()
    if docker_context:
        env["DOCKER_CONTEXT"] = docker_context
    resolved_container = container_name or _detect_flagsmith_container(env)
    proc = subprocess.run(
        ["docker", "exec", "-i", resolved_container, "flagsmith", "shell", "-c", django_script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    cfg_dict = {
        "flagsmith_url": flagsmith_url,
        "app_url": app_url,
        **payload,
    }
    output_path.write_text(json.dumps(cfg_dict, indent=2) + "\n")
    return FlagsmithConfig(**cfg_dict)


def _unwrap_items(payload: object) -> list[dict[str, object]]:
    if isinstance(payload, dict) and "results" in payload:
        results = payload["results"]
        return results if isinstance(results, list) else []
    return payload if isinstance(payload, list) else []


def bootstrap_via_http(
    flagsmith_url: str = "http://127.0.0.1:18720",
    *,
    app_url: str = "http://127.0.0.1:18721",
    output_path: Path = DEFAULT_CONFIG_PATH,
    email: str = "demo@incidentreplay.local",
    password: str = "ToggleWars2026!",
    wait_seconds: float = 30.0,
) -> FlagsmithConfig:
    """Provision the demo org/project/env, flags, and API keys over Flagsmith's REST API."""
    base_url = flagsmith_url.rstrip("/")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            probe = httpx.get(f"{base_url}/health", timeout=5.0)
            if probe.status_code < 500:
                break
        except httpx.HTTPError:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for Flagsmith at {base_url}")
        time.sleep(1.5)

    with httpx.Client(base_url=base_url, timeout=15.0) as client:
        login = client.post("/api/v1/auth/login/", json={"email": email, "password": password})
        if login.status_code != 200:
            reg = client.post(
                "/api/v1/auth/users/",
                json={
                    "email": email,
                    "password": password,
                    "re_password": password,
                    "first_name": "Demo",
                    "last_name": "User",
                },
            )
            if reg.status_code not in (200, 201):
                reg.raise_for_status()
            login = client.post("/api/v1/auth/login/", json={"email": email, "password": password})
            login.raise_for_status()

        headers = {"Authorization": f"Token {login.json()['key']}"}

        orgs = _unwrap_items(client.get("/api/v1/organisations/", headers=headers).raise_for_status().json())
        org = next((o for o in orgs if o.get("name") == "Incident Replay Demo"), None)
        if org is None:
            org = client.post(
                "/api/v1/organisations/", headers=headers, json={"name": "Incident Replay Demo"}
            ).raise_for_status().json()
        org_id = org["id"]

        projs = _unwrap_items(
            client.get(f"/api/v1/projects/?organisation={org_id}", headers=headers).raise_for_status().json()
        )
        proj = next((p for p in projs if p.get("name") == "Billing"), None)
        if proj is None:
            proj = client.post(
                "/api/v1/projects/",
                headers=headers,
                json={"name": "Billing", "organisation": org_id},
            ).raise_for_status().json()
        proj_id = proj["id"]

        envs = _unwrap_items(
            client.get(f"/api/v1/environments/?project={proj_id}", headers=headers).raise_for_status().json()
        )
        env_obj = next((e for e in envs if e.get("name") == "Demo"), None)
        if env_obj is None:
            env_obj = client.post(
                "/api/v1/environments/",
                headers=headers,
                json={"name": "Demo", "project": proj_id},
            ).raise_for_status().json()
        env_key = str(env_obj["api_key"])

        feats = _unwrap_items(
            client.get(f"/api/v1/projects/{proj_id}/features/", headers=headers).raise_for_status().json()
        )
        existing_names = {str(f.get("name")) for f in feats}
        for fname in DEFAULT_FLAGS:
            if fname not in existing_names:
                client.post(
                    f"/api/v1/projects/{proj_id}/features/",
                    headers=headers,
                    json={"name": fname, "type": "STANDARD", "default_enabled": False},
                ).raise_for_status()

        skeys = _unwrap_items(
            client.get(f"/api/v1/environments/{env_key}/api-keys/", headers=headers).raise_for_status().json()
        )
        skey_obj = next((k for k in skeys if k.get("name") == "FastAPI SDK Key" and k.get("key")), None)
        if skey_obj is None:
            skey_obj = client.post(
                f"/api/v1/environments/{env_key}/api-keys/",
                headers=headers,
                json={"name": "FastAPI SDK Key"},
            ).raise_for_status().json()
        server_key = str(skey_obj["key"])

        mkeys = _unwrap_items(
            client.get(f"/api/v1/organisations/{org_id}/master-api-keys/", headers=headers)
            .raise_for_status()
            .json()
        )
        for mk in mkeys:
            if mk.get("name") == "Incident Replay Admin" and mk.get("prefix"):
                client.delete(
                    f"/api/v1/organisations/{org_id}/master-api-keys/{mk['prefix']}/",
                    headers=headers,
                )
        admin_resp = client.post(
            f"/api/v1/organisations/{org_id}/master-api-keys/",
            headers=headers,
            json={"name": "Incident Replay Admin", "is_admin": True},
        ).raise_for_status().json()
        admin_key = str(admin_resp["key"])

    cfg_dict = {
        "flagsmith_url": base_url,
        "app_url": app_url.rstrip("/"),
        "env_key": env_key,
        "server_key": server_key,
        "admin_key": admin_key,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(cfg_dict, indent=2) + "\n")
    return FlagsmithConfig(**cfg_dict)


def ensure_flagsmith_config(path: Path = DEFAULT_CONFIG_PATH) -> FlagsmithConfig:
    """Load Flagsmith config, optionally bootstrapping over HTTP when FLAGSMITH_AUTO_BOOTSTRAP is set."""
    try:
        return load_flagsmith_config(path)
    except ValueError:
        auto = os.environ.get("FLAGSMITH_AUTO_BOOTSTRAP", "").strip().lower() in {"1", "true", "yes"}
        flagsmith_url = os.environ.get("FLAGSMITH_URL", "").strip()
        if not (auto and flagsmith_url):
            raise
        app_url = os.environ.get("INCIDENT_APP_URL", "http://127.0.0.1:18721")
        return bootstrap_via_http(flagsmith_url=flagsmith_url, app_url=app_url, output_path=path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage live self-hosted Flagsmith connection.")
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap", help="Create demo org/flags/keys in Flagsmith container")
    boot.add_argument("--container", default=None)
    boot.add_argument("--docker-context", default=os.environ.get("DOCKER_CONTEXT"))
    boot.add_argument("--output", type=Path, default=DEFAULT_CONFIG_PATH)

    boot_http = sub.add_parser("bootstrap-http", help="Create demo org/flags/keys via Flagsmith REST API")
    boot_http.add_argument("--flagsmith-url", default=os.environ.get("FLAGSMITH_URL", "http://127.0.0.1:18720"))
    boot_http.add_argument("--app-url", default=os.environ.get("INCIDENT_APP_URL", "http://127.0.0.1:18721"))
    boot_http.add_argument("--output", type=Path, default=DEFAULT_CONFIG_PATH)

    set_cmd = sub.add_parser("set-flag", help="Set a flag boolean state via Flagsmith Management API")
    set_cmd.add_argument("flag_name")
    set_cmd.add_argument("state", choices=("on", "off"))
    set_cmd.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)

    show_cmd = sub.add_parser("status", help="Show active flags from live Flagsmith")
    show_cmd.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)

    args = parser.parse_args()
    if args.command == "bootstrap":
        cfg = bootstrap_demo_container(
            container_name=args.container,
            docker_context=args.docker_context,
            output_path=args.output,
        )
        print(f"Bootstrapped Flagsmith config into {args.output} (env_key={cfg.env_key})")
        return 0
    if args.command == "bootstrap-http":
        cfg = bootstrap_via_http(
            flagsmith_url=args.flagsmith_url,
            app_url=args.app_url,
            output_path=args.output,
        )
        print(f"Bootstrapped Flagsmith via HTTP into {args.output} (env_key={cfg.env_key})")
        return 0

    cfg = load_flagsmith_config(args.config)
    client = FlagsmithLiveClient(cfg)
    if args.command == "set-flag":
        client.set_flag_enabled(args.flag_name, args.state == "on")
    flags = evaluate_flags(client.fetch_document())
    print(json.dumps(flags, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
