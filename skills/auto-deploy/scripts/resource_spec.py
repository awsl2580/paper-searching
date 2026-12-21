#!/usr/bin/env python3
import argparse
import json
import re
import time
from pathlib import Path
from typing import Optional


FLAVOR_TIERS = {
    "small": "s6.large.2",         # 2 vCPU, 4 GB  — default for non-Java
    "standard": "s6.large.2",      # 2 vCPU, 4 GB  — same as small (alias)
    "performance": "s6.xlarge.2",  # 4 vCPU, 8 GB  — default for Java/Spring
}

# Target specs for default flavors (used by resolve_flavor for fallback matching)
FLAVOR_TARGETS = {
    "s6.large.2":   {"vcpus": 2, "ram_mb": 4096},   # 2C4G
    "s6.xlarge.2":  {"vcpus": 4, "ram_mb": 8192},   # 4C8G
}

# Minimum acceptable specs — reject flavors smaller than this
MIN_ACCEPTABLE_VCPUS = 2
MIN_ACCEPTABLE_RAM_MB = 2048  # 2 GB

# Environment keys that indicate an application-managed relational database.
DATABASE_ENV_KEYS = {
    "DATABASE_URL",
    "POSTGRES_URL",
    "POSTGRESQL_URL",
    "MYSQL_URL",
    "JDBC_URL",
    "SPRING_DATASOURCE_URL",
    "DB_HOST",
    "DB_URL",
}

# Environment keys that indicate an application-managed Redis cache.
REDIS_ENV_KEYS = {"REDIS_URL", "REDIS_HOST", "CACHE_URL"}

RDS_ENGINE_DEFAULTS = {
    "mysql": {
        "engine": "MySQL",
        "version": "8.0",
        "flavor": "rds.mysql.n1.large.2",
        "port": 3306,
        "url_scheme": "mysql",
    },
    "postgresql": {
        "engine": "PostgreSQL",
        "version": "14",
        "flavor": "rds.pg.n1.large.2",
        "port": 5432,
        "url_scheme": "postgresql",
    },
}


def slug(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9-]+", "-", value.strip().lower()).strip("-") or "app"


def flavor_for(analysis: dict, tier: Optional[str] = None) -> str:
    """Return an ECS flavor name.

    When *tier* is given (minimal / small / standard / performance) it takes
    precedence over the automatic project-type-based selection so callers can
    honour user requests such as "最便宜" → minimal.
    """
    if tier and tier in FLAVOR_TIERS:
        return FLAVOR_TIERS[tier]

    modules = analysis.get("modules") or {}
    backend = modules.get("backend") or {}
    if (
        analysis.get("project_type") == "java"
        or str(analysis.get("framework", "")).startswith("spring")
        or backend.get("project_type") == "java"
        or str(backend.get("framework", "")).startswith("spring")
    ):
        return "s6.xlarge.2"
    if analysis.get("project_type") in {"nodejs", "python", "go", "dotnet", "rust"}:
        return "s6.large.2"
    return "s6.large.2"


def image_for(analysis: dict) -> str:
    strategy = str(analysis.get("deploy_strategy") or "")
    if strategy in {"docker", "docker-compose"}:
        return "^Ubuntu 22.04.*"
    return "Ubuntu 22.04 server 64bit"


def required_env_keys(analysis: dict) -> set[str]:
    return {str(key) for key in analysis.get("required_env_vars") or [] if key}


def database_inject_key(args: argparse.Namespace, required: set[str]) -> str:
    explicit = getattr(args, "inject_database_url_key", None)
    if explicit:
        return str(explicit)
    for candidate in (
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRESQL_URL",
        "MYSQL_URL",
        "SPRING_DATASOURCE_URL",
        "JDBC_URL",
        "DB_URL",
    ):
        if candidate in required:
            return candidate
    return "DATABASE_URL"


def redis_inject_keys(args: argparse.Namespace, required: set[str]) -> list[str]:
    explicit = getattr(args, "inject_redis_url_key", None)
    if explicit:
        return [str(explicit)]
    if "REDIS_URL" in required:
        return ["REDIS_URL"]
    if "REDIS_HOST" in required:
        return ["REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD"]
    if "CACHE_URL" in required:
        return ["CACHE_URL"]
    return ["REDIS_URL"]


def plan_data_services(args: argparse.Namespace, analysis: dict, app_name: str, provided_env: list[str]) -> dict:
    """Decide whether bundled RDS/Redis provisioning is required.

    Auto mode only creates a data service when the analyzer detected the
    matching runtime signal AND an injectable env key was detected AND the user
    did not already supply that key. Explicit --with-rds/--with-redis bypasses
    auto detection; --no-rds/--no-redis and --no-auto-data-services disable it.
    """
    required = required_env_keys(analysis)
    provided = {str(key) for key in provided_env or [] if key}
    signals = analysis.get("signals") or {}
    auto_disabled = bool(getattr(args, "no_auto_data_services", False))

    engine_key = str(getattr(args, "rds_engine", None) or "").lower()
    if engine_key not in RDS_ENGINE_DEFAULTS:
        joined = " ".join(sorted(required)).lower()
        engine_key = "postgresql" if "postgres" in joined else "mysql"
    engine = dict(RDS_ENGINE_DEFAULTS[engine_key])

    if getattr(args, "no_rds", False):
        rds_enabled, rds_reason = False, "disabled by --no-rds"
    elif getattr(args, "with_rds", False):
        rds_enabled, rds_reason = True, "requested by --with-rds"
    elif auto_disabled:
        rds_enabled, rds_reason = False, "auto detection disabled"
    elif not signals.get("database"):
        rds_enabled, rds_reason = False, "no database signal detected"
    elif provided & DATABASE_ENV_KEYS:
        rds_enabled = False
        rds_reason = "database env already provided: " + ", ".join(sorted(provided & DATABASE_ENV_KEYS))
    elif not (required & DATABASE_ENV_KEYS):
        rds_enabled, rds_reason = False, "database detected but no injectable env key found"
    else:
        rds_enabled = True
        rds_reason = "auto: " + ", ".join(sorted(required & DATABASE_ENV_KEYS)) + " required and not provided"

    db_name = re.sub(r"[^a-zA-Z0-9_]+", "_", str(getattr(args, "rds_db_name", None) or app_name)).strip("_") or "app"
    rds = {
        "enabled": rds_enabled,
        "engine": engine["engine"],
        "engine_key": engine_key,
        "version": str(getattr(args, "rds_version", None) or engine["version"]),
        "flavor": str(getattr(args, "rds_flavor", None) or engine["flavor"]),
        "storage_gb": int(getattr(args, "rds_storage", None) or 40),
        "db_name": db_name,
        "port": engine["port"],
        "url_scheme": engine["url_scheme"],
        "inject_key": database_inject_key(args, required),
        "reason": rds_reason,
    }

    if getattr(args, "no_redis", False):
        redis_enabled, redis_reason = False, "disabled by --no-redis"
    elif getattr(args, "with_redis", False):
        redis_enabled, redis_reason = True, "requested by --with-redis"
    elif auto_disabled:
        redis_enabled, redis_reason = False, "auto detection disabled"
    elif provided & REDIS_ENV_KEYS:
        redis_enabled = False
        redis_reason = "redis env already provided: " + ", ".join(sorted(provided & REDIS_ENV_KEYS))
    elif not (required & REDIS_ENV_KEYS):
        redis_enabled, redis_reason = False, "no redis env key detected"
    else:
        redis_enabled = True
        redis_reason = "auto: " + ", ".join(sorted(required & REDIS_ENV_KEYS)) + " required and not provided"

    inject_keys = redis_inject_keys(args, required)
    redis = {
        "enabled": redis_enabled,
        "version": str(getattr(args, "redis_version", None) or "5.0"),
        "flavor": str(getattr(args, "redis_flavor", None) or "redis.single.xu1.large.1"),
        "capacity_gb": int(getattr(args, "redis_capacity", None) or 1),
        "port": 6379,
        "inject_keys": inject_keys,
        "reason": redis_reason,
    }

    inject_env: dict[str, str] = {}
    if rds_enabled:
        inject_env[rds["inject_key"]] = "managed"
        if rds["inject_key"] == "SPRING_DATASOURCE_URL":
            inject_env["SPRING_DATASOURCE_USERNAME"] = "managed"
            inject_env["SPRING_DATASOURCE_PASSWORD"] = "managed"
    if redis_enabled:
        for key in inject_keys:
            inject_env[key] = "managed"

    return {
        "auto_created": bool(rds_enabled or redis_enabled),
        "rds": rds,
        "redis": redis,
        "inject_env": inject_env,
    }


def planned_injection_keys(analysis: dict, provided_env: list[str], args: argparse.Namespace, app_name: str) -> set[str]:
    plan = plan_data_services(args, analysis, app_name, provided_env)
    return set(plan.get("inject_env") or {})


def optional_resource_recommendations(args: argparse.Namespace, analysis: Optional[dict] = None, app_name: str = "app", provided_env: Optional[list[str]] = None) -> dict:
    if analysis is None:
        return {}
    return plan_data_services(args, analysis, app_name, provided_env or [])


def bandwidth_for(analysis: dict, explicit_bandwidth: Optional[int]) -> int:
    if explicit_bandwidth is not None:
        return explicit_bandwidth
    strategy = str(analysis.get("deploy_strategy") or "")
    if strategy in {"docker", "docker-compose"}:
        return 200
    return 5


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Huawei Cloud resource requirements JSON.")
    parser.add_argument("--analysis", required=True)
    parser.add_argument("--plan", help="Accepted for workflow traceability; generation uses analysis JSON.")
    parser.add_argument("--app-name")
    parser.add_argument("--region", default="cn-north-4")
    parser.add_argument("--availability-zone")
    parser.add_argument("--bandwidth", type=int)
    parser.add_argument("--disk-size", type=int, default=40)
    parser.add_argument("--flavor-tier", choices=list(FLAVOR_TIERS), help="Override ECS flavor by tier: minimal/small/standard/performance.")
    parser.add_argument("--domain")
    parser.add_argument("--network-mode", choices=["create", "reuse"], default="create")
    parser.add_argument("--existing-vpc-id")
    parser.add_argument("--existing-subnet-id")
    parser.add_argument("--app-port", type=int)
    parser.add_argument("--no-http", action="store_true")
    parser.add_argument("--no-https", action="store_true")
    parser.add_argument("--public-cidr", default="0.0.0.0/0", help="CIDR allowed to reach the application port.")
    parser.add_argument("--ssh-cidr", default="auto-detected-public-ip/32")
    parser.add_argument("--node-version")
    parser.add_argument("--provided-env-key", action="append", default=[], help="Application env key supplied by --env or --env-file; values are never stored.")
    parser.add_argument("--allow-missing-env", action="store_true", help="Mark missing analyzed env vars as explicitly allowed.")
    parser.add_argument("--ssh-key-info", help="JSON from prepare_ssh_key.py; embeds keypair name and public key for bundled Terraform provisioning.")
    parser.add_argument("--with-rds", action="store_true", help="Provision a Huawei Cloud RDS instance even if auto detection is inconclusive.")
    parser.add_argument("--no-rds", action="store_true", help="Never provision RDS; rely on supplied database env keys.")
    parser.add_argument("--rds-engine", choices=list(RDS_ENGINE_DEFAULTS), help="RDS engine: mysql or postgresql.")
    parser.add_argument("--rds-version", help="RDS engine version, for example 8.0 or 14.")
    parser.add_argument("--rds-flavor", help="RDS flavor name, for example rds.mysql.n1.large.2.")
    parser.add_argument("--rds-storage", type=int, help="RDS storage size in GB (default 40).")
    parser.add_argument("--rds-db-name", help="Database name to include in the injected connection URL.")
    parser.add_argument("--inject-database-url-key", help="Env key that receives the generated database URL (default DATABASE_URL).")
    parser.add_argument("--with-redis", action="store_true", help="Provision a Huawei Cloud DCS Redis instance even if auto detection is inconclusive.")
    parser.add_argument("--no-redis", action="store_true", help="Never provision Redis; rely on supplied cache env keys.")
    parser.add_argument("--redis-version", help="DCS Redis engine version, for example 5.0 or 6.0.")
    parser.add_argument("--redis-flavor", help="DCS Redis flavor, for example redis.single.xu1.large.1.")
    parser.add_argument("--redis-capacity", type=int, help="DCS Redis capacity in GB (default 1).")
    parser.add_argument("--inject-redis-url-key", help="Env key that receives the generated Redis URL (default REDIS_URL).")
    parser.add_argument("--no-auto-data-services", action="store_true", help="Disable automatic RDS/Redis provisioning even when analysis requests it.")
    parser.add_argument("--output")
    args = parser.parse_args()

    if args.network_mode == "reuse" and (not args.existing_vpc_id or not args.existing_subnet_id):
        raise SystemExit("--network-mode reuse requires --existing-vpc-id and --existing-subnet-id")

    analysis = json.loads(Path(args.analysis).read_text(encoding="utf-8-sig"))
    ssh_key = json.loads(Path(args.ssh_key_info).read_text(encoding="utf-8-sig")) if args.ssh_key_info else {}
    app_name = slug(args.app_name or analysis.get("app_name") or Path(analysis.get("project_root", "app")).name)
    app_port = int(args.app_port or analysis.get("listen_port") or 8080)
    strategy = analysis.get("deploy_strategy")
    required_env = sorted({str(key) for key in analysis.get("required_env_vars") or [] if key})
    provided_env = sorted({str(key) for key in args.provided_env_key or [] if key})
    missing_env = sorted(key for key in required_env if key not in provided_env)
    data_services = plan_data_services(args, analysis, app_name, provided_env)
    bandwidth = bandwidth_for(analysis, args.bandwidth)
    uses_nginx_by_default = bool(args.domain or analysis.get("has_frontend_backend_split"))
    open_http = (not args.no_http) and uses_nginx_by_default
    open_https = (not args.no_https) and bool(args.domain)
    ingress_ports = [22]
    if open_http:
        ingress_ports.append(80)
    if open_https:
        ingress_ports.append(443)
    if app_port not in ingress_ports:
        ingress_ports.append(app_port)

    rules = [
        {"direction": "ingress", "protocol": "tcp", "port": 22, "source": args.ssh_cidr, "description": "SSH"},
    ]
    if open_http:
        rules.append({"direction": "ingress", "protocol": "tcp", "port": 80, "source": "0.0.0.0/0", "description": "HTTP"})
    if open_https:
        rules.append({"direction": "ingress", "protocol": "tcp", "port": 443, "source": "0.0.0.0/0", "description": "HTTPS"})
    if app_port not in (22, 80, 443):
        rules.append({"direction": "ingress", "protocol": "tcp", "port": app_port, "source": args.public_cidr, "description": "Application"})
    rules.append({"direction": "egress", "protocol": "all", "source": "0.0.0.0/0", "description": "Allow all egress"})

    vpc = {
        "mode": args.network_mode,
        "cidr": "10.254.0.0/16",
        "subnet_cidr": "10.254.1.0/24",
        "subnet_gateway_ip": "10.254.1.1",
    }
    if args.network_mode == "reuse":
        vpc.update(
            {
                "existing_vpc_id": args.existing_vpc_id,
                "existing_subnet_id": args.existing_subnet_id,
            }
        )

    spec = {
        "provider": "huaweicloud",
        "region": args.region,
        "network_mode": args.network_mode,
        "resources": {
            "ecs": {
                "count": 1,
                "flavor": flavor_for(analysis, args.flavor_tier),
                "flavor_validation": "validated by bundled Terraform plan against Huawei Cloud provider",
                "image": image_for(analysis),
                "image_validation": "resolved by bundled Terraform data.huaweicloud_images_image",
                "disk_size_gb": args.disk_size,
                "disk_type": "SSD",
                "availability_zone": args.availability_zone or f"{args.region}a",
                "availability_zone_validation": "resolved before Terraform when possible; validated by bundled Terraform plan",
                "eip": True,
                "bandwidth_size_mbps": bandwidth,
                "ssh_key_name": ssh_key.get("ssh_key_name") or f"auto-deploy-key-{int(time.time())}",
                "ssh_public_key": ssh_key.get("ssh_public_key"),
            },
            "security_group": {
                "name": f"auto-deploy-sg-{app_name}",
                "rules": rules,
                "open_http": open_http,
                "open_https": open_https,
                "app_public_cidr": args.public_cidr,
            },
            "vpc": vpc,
            "data_services": data_services,
        },
        "optional_resources": {
            "rds": data_services.get("rds") if data_services.get("rds", {}).get("enabled") else {},
            "redis": data_services.get("redis") if data_services.get("redis", {}).get("enabled") else {},
        },
        "deployment_context": {
            "app_name": app_name,
            "app_port": app_port,
            "deploy_strategy": strategy,
            "health_endpoint": analysis.get("health_endpoint", "/"),
            "node_version": args.node_version,
            "requires_post_apply_resource_info": True,
            "planned_injection_keys": sorted((data_services.get("inject_env") or {}).keys()),
            "env": {
                "required_env_keys": required_env,
                "provided_env_keys": provided_env,
                "missing_env_keys": missing_env,
                "allow_missing_env": bool(args.allow_missing_env),
                "risk": bool(missing_env and args.allow_missing_env),
            },
        },
    }
    text = json.dumps(spec, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


# ---------------------------------------------------------------------------
# Resource resolution: AZ and flavor fallback logic
# ---------------------------------------------------------------------------

def resolve_az(desired_az: str, available_azs: list[str]) -> tuple[str, str]:
    """Resolve availability zone against available list.

    Returns (resolved_az, reason).
    - Exact match → use it.
    - Not found but list non-empty → use first available.
    - Empty list → return desired (let Terraform error).
    """
    if not available_azs:
        return desired_az, "no_az_list_available"
    if desired_az in available_azs:
        return desired_az, "exact_match"
    return available_azs[0], f"fallback_from_{desired_az}"


def _flavor_score(target: dict, candidate: dict) -> float:
    """Distance score: lower is better. CPU weighted 2x, RAM by ratio."""
    vcpu_diff = abs(candidate["vcpus"] - target["vcpus"])
    ram_ratio = max(candidate["ram_mb"], 1) / max(target["ram_mb"], 1)
    ram_penalty = abs(ram_ratio - 1.0)
    return vcpu_diff * 2.0 + ram_penalty


def find_closest_flavor(target_vcpus: int, target_ram_mb: int, available: list[dict]) -> dict | None:
    """Find the closest acceptable flavor from available list.

    Rules:
    - Reject flavors below MIN_ACCEPTABLE_VCPUS or MIN_ACCEPTABLE_RAM_MB.
    - Prefer exact vcpus+ram match.
    - Otherwise pick lowest score (closest in CPU and RAM).
    - Tie-break: fewer vCPUs (cheaper) wins.
    """
    candidates = [
        f for f in available
        if f["vcpus"] >= MIN_ACCEPTABLE_VCPUS and f["ram_mb"] >= MIN_ACCEPTABLE_RAM_MB
    ]
    if not candidates:
        return None

    target = {"vcpus": target_vcpus, "ram_mb": target_ram_mb}
    # Exact match first
    for f in candidates:
        if f["vcpus"] == target_vcpus and f["ram_mb"] == target_ram_mb:
            return f
    # Closest by score
    candidates.sort(key=lambda f: (_flavor_score(target, f), f["vcpus"]))
    return candidates[0]


def resolve_flavor(desired_flavor: str, available_flavors: list[dict]) -> tuple[str, str]:
    """Resolve ECS flavor against available list.

    Returns (resolved_flavor_name, reason).
    - Exact name match → use it.
    - Same vcpus+ram from another series → use it.
    - Closest acceptable flavor → use it.
    - Nothing acceptable → return desired (let Terraform error).
    """
    if not available_flavors:
        return desired_flavor, "no_flavor_list_available"

    # 1. Exact name match
    for f in available_flavors:
        if f["name"] == desired_flavor:
            return desired_flavor, "exact_match"

    # 2. Same specs from another series
    target = FLAVOR_TARGETS.get(desired_flavor)
    if target:
        for f in available_flavors:
            if f["vcpus"] == target["vcpus"] and f["ram_mb"] == target["ram_mb"]:
                return f["name"], f"same_spec_as_{desired_flavor}"

    # 3. Closest acceptable
    if target:
        closest = find_closest_flavor(target["vcpus"], target["ram_mb"], available_flavors)
        if closest:
            return closest["name"], f"closest_to_{desired_flavor}"

    # 4. Fallback — let Terraform handle it
    return desired_flavor, "no_acceptable_alternative"


if __name__ == "__main__":
    raise SystemExit(main())