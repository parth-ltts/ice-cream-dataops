"""Read-only live inventory of a CDF project, used by the environment comparison (--live).

Only list calls are made. Nothing is created, updated or deleted in CDF.

Credentials are read from environment variables or GitHub secrets, never from config files:
  CDF_<ENV>_CLIENT_ID, CDF_<ENV>_CLIENT_SECRET   service principal with READ access to the project
                                                 (<ENV> is the environment key, e.g. TEST, PROD)
  IDP_TOKEN_URL                                  OAuth token endpoint of the identity provider
  CDF_CLUSTER                                    optional, default westeurope-1 (as in deploy.yaml)
  CDF_SCOPES                                     optional, default https://<cluster>.cognitedata.com/.default
The CDF project name comes from config.<env>.yaml (environment.project).

Secret values are never written to reports or logs; errors are reported by exception type only.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable

DEFAULT_CLUSTER = "westeurope-1"

# Resource types read from CDF, named as the Toolkit folders (same names as the Git side).
LIVE_TYPES = ("auth", "spaces", "data_sets", "containers", "views", "data_models",
              "functions", "transformations", "workflows", "extraction_pipelines")
# CDF ships groups of its own; live-only groups are not a governance signal, so they are not reported.
LIVE_ONLY_EXCLUDED = {"auth"}


@dataclass
class LiveInventory:
    identities: dict[str, set[str]] = field(default_factory=dict)  # rtype -> identities that exist live
    read: set[str] = field(default_factory=set)                    # rtypes that were listed successfully
    problems: list[str] = field(default_factory=list)              # what could not be read, and why


def env_var_prefix(env_key: str) -> str:
    return "CDF_" + env_key.upper().replace("-", "_")


def credentials_for(env_key: str) -> tuple[dict[str, str] | None, str | None]:
    """Return (credentials, None) or (None, reason) when the environment cannot be read live."""
    prefix = env_var_prefix(env_key)
    client_id = os.environ.get(f"{prefix}_CLIENT_ID", "").strip()
    secret = os.environ.get(f"{prefix}_CLIENT_SECRET", "").strip()
    token_url = os.environ.get("IDP_TOKEN_URL", "").strip()
    missing = [n for n, v in ((f"{prefix}_CLIENT_ID", client_id), (f"{prefix}_CLIENT_SECRET", secret),
                              ("IDP_TOKEN_URL", token_url)) if not v]
    if missing:
        return None, f"no live credentials (set {', '.join(missing)})"
    cluster = os.environ.get("CDF_CLUSTER", "").strip() or DEFAULT_CLUSTER
    scopes = os.environ.get("CDF_SCOPES", "").strip() or f"https://{cluster}.cognitedata.com/.default"
    return {"client_id": client_id, "client_secret": secret, "token_url": token_url,
            "cluster": cluster, "scopes": scopes}, None


def make_client(project: str, creds: dict[str, str]) -> Any:
    # Imported here so that offline runs do not need the SDK installed.
    from cognite.client import ClientConfig, CogniteClient
    from cognite.client.credentials import OAuthClientCredentials

    config = ClientConfig(
        client_name="env-governance-report",
        project=project,
        base_url=f"https://{creds['cluster']}.cognitedata.com",
        credentials=OAuthClientCredentials(token_url=creds["token_url"], client_id=creds["client_id"],
                                           client_secret=creds["client_secret"], scopes=[creds["scopes"]]),
    )
    return CogniteClient(config)


def _listers() -> dict[str, Callable[[Any], list[dict]]]:
    """One list call per resource type, returning the fields needed to build an identity."""
    return {
        "auth": lambda c: [{"name": g.name} for g in c.iam.groups.list(all=True)],
        "spaces": lambda c: [{"space": s.space} for s in c.data_modeling.spaces.list(limit=-1)],
        "data_sets": lambda c: [{"externalId": d.external_id} for d in c.data_sets.list(limit=-1)
                                if d.external_id],
        "containers": lambda c: [{"space": x.space, "externalId": x.external_id}
                                 for x in c.data_modeling.containers.list(limit=-1)],
        "views": lambda c: [{"space": x.space, "externalId": x.external_id, "version": x.version}
                            for x in c.data_modeling.views.list(limit=-1, all_versions=True,
                                                                include_inherited_properties=False)],
        "data_models": lambda c: [{"space": x.space, "externalId": x.external_id, "version": x.version}
                                  for x in c.data_modeling.data_models.list(limit=-1, all_versions=True)],
        "functions": lambda c: [{"externalId": f.external_id} for f in c.functions.list(limit=-1)
                                if f.external_id],
        "transformations": lambda c: [{"externalId": t.external_id} for t in c.transformations.list(limit=-1)
                                      if t.external_id],
        "workflows": lambda c: [{"externalId": w.external_id} for w in c.workflows.list(limit=-1)
                                if w.external_id],
        "extraction_pipelines": lambda c: [{"externalId": p.external_id}
                                           for p in c.extraction_pipelines.list(limit=-1) if p.external_id],
    }


def fetch_inventory(client: Any, rtypes: tuple[str, ...] = LIVE_TYPES) -> LiveInventory:
    """List each resource type in the live project. A failing type is reported, not fatal."""
    from cdf_env_compare import identity_of  # same identity rule as the Toolkit files

    inv = LiveInventory()
    listers = _listers()
    for rtype in rtypes:
        try:
            items = listers[rtype](client)
        except Exception as exc:  # one type failing (e.g. no read access) must not hide the others
            inv.problems.append(f"live {rtype} could not be read ({type(exc).__name__}); "
                                "check the service principal's read access")
            continue
        ids: set[str] = set()
        for item in items:
            ident = item.get("name") if rtype == "auth" else identity_of(rtype, item)
            if ident:
                ids.add(str(ident))
        inv.identities[rtype] = ids
        inv.read.add(rtype)
    return inv
