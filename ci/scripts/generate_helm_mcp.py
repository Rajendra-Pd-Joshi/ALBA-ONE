#!/usr/bin/env python3
"""Generate the Helm ``mcp.servers`` values list from the MCP registry.

Single source of truth: ``apps/api/src/alba_one/mcp_servers/registry.yaml``.
The generated block lives in ``deploy/helm/alba-one/values.yaml`` between the
BEGIN/END GENERATED markers below. Never edit that block by hand.

Usage:
    python3 ci/scripts/generate_helm_mcp.py           # rewrite values.yaml block
    python3 ci/scripts/generate_helm_mcp.py --check   # exit 1 if block has drifted

Stdlib only (no PyYAML) so it runs in any CI image. The registry format is a
flat per-server mapping; this parser intentionally only understands the fields
Helm needs (name/class/profile/port/image_extra) and fails loudly otherwise.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "apps/api/src/alba_one/mcp_servers/registry.yaml"
VALUES = ROOT / "deploy/helm/alba-one/values.yaml"
BEGIN = "    # BEGIN GENERATED MCP SERVERS (ci/scripts/generate_helm_mcp.py) -- do not edit"
END = "    # END GENERATED MCP SERVERS"
FIELDS = ("name", "class", "profile", "port", "image_extra")


def parse_registry(text: str) -> list[dict[str, str]]:
    servers: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    in_servers = False
    for line in text.splitlines():
        if line.startswith("servers:"):
            in_servers = True
            continue
        if not in_servers:
            continue
        m = re.match(r"^  ([a-z0-9_]+):\s*$", line)
        if m:
            current = {"key": m.group(1)}
            servers.append(current)
            continue
        m = re.match(r'^    (name|class|profile|image_extra):\s*"([^"]+)"\s*$', line)
        if m and current is not None:
            current[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^    port:\s*(\d+)\s*$", line)
        if m and current is not None:
            current["port"] = m.group(1)
    for s in servers:
        missing = [f for f in FIELDS if f not in s]
        if missing:
            raise SystemExit(f"registry server {s.get('key')!r} missing fields: {missing}")
        if s["key"] != s["name"]:
            raise SystemExit(f"registry key {s['key']!r} != name {s['name']!r}")
    if not servers:
        raise SystemExit("no servers parsed from registry")
    ports = [s["port"] for s in servers]
    if len(set(ports)) != len(ports):
        raise SystemExit("duplicate ports in registry")
    return servers


def render_block(servers: list[dict[str, str]]) -> str:
    lines = [BEGIN]
    for s in servers:
        dns = s["name"].replace("_", "-")
        lines += [
            f"    - name: {s['name']}",
            f"      dnsName: alba-one-mcp-{dns}",
            f"      class: {s['class']}",
            f"      profile: {s['profile']}",
            f"      port: {s['port']}",
            f"      extra: {s['image_extra']}",
            f"      repository: alba-one-{s['image_extra']}",
        ]
    lines.append(END)
    return "\n".join(lines)


def splice(values_text: str, block: str) -> str:
    pattern = re.compile(
        r"^" + re.escape(BEGIN) + r"$.*?^" + re.escape(END) + r"$",
        re.MULTILINE | re.DOTALL,
    )
    if not pattern.search(values_text):
        raise SystemExit(f"generated-block markers not found in {VALUES}")
    return pattern.sub(lambda _: block, values_text, count=1)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail if values.yaml drifted")
    args = ap.parse_args()
    servers = parse_registry(REGISTRY.read_text(encoding="utf-8"))
    current = VALUES.read_text(encoding="utf-8")
    updated = splice(current, render_block(servers))
    if args.check:
        if updated != current:
            print(
                "DRIFT: deploy/helm/alba-one/values.yaml mcp.servers does not match "
                "registry.yaml; run: python3 ci/scripts/generate_helm_mcp.py",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(servers)} MCP servers in values.yaml match registry.yaml")
        return 0
    VALUES.write_text(updated, encoding="utf-8")
    print(f"Wrote {len(servers)} MCP servers into {VALUES.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
