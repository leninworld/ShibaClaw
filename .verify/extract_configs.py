#!/usr/bin/env python3
"""Extract the documented proxy examples and apply local-test substitutions."""

from __future__ import annotations

import argparse
import difflib
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent


def repository_root() -> Path:
    """Support both this lane and a verification branch with .verify/."""
    if (ROOT.parent / "source" / "docs" / "REVERSE_PROXY.md").exists():
        return ROOT.parent / "source"
    return ROOT.parent


def section(text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\s*$([\s\S]*?)(?=^## |\Z)", text, re.M)
    if not match:
        raise RuntimeError(f"missing section: {heading}")
    return match.group(1)


def fences(body: str, language: str) -> list[str]:
    return re.findall(rf"```{re.escape(language)}\n([\s\S]*?)```", body)


def write_diff(directory: Path, documented: str, tested: str) -> None:
    diff = difflib.unified_diff(
        documented.splitlines(True), tested.splitlines(True),
        fromfile="documented", tofile="tested",
    )
    (directory / "doc-vs-tested.diff").write_text("".join(diff), encoding="utf-8")


def extract_docker(text: str, image: str, output: Path) -> None:
    """Write the documented Compose override with CI-only substitutions."""
    docker_dir = ROOT / "work" / "traefik-docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    blocks = fences(section(text, "Traefik"), "yaml")
    if len(blocks) < 3:
        raise RuntimeError("missing Traefik Docker Compose example")
    documented = blocks[2]
    tested = documented.replace("shiba.example.com", "shiba.test")
    tested = tested.replace(
        "services:\n  shibaclaw-web:\n",
        "services:\n"
        "  shibaclaw-gateway:\n"
        f"    image: {image}\n"
        "    environment:\n"
        "      HOSTED_VLLM_API_KEY: local-verification-key\n\n"
        "  shibaclaw-web:\n"
        f"    image: {image}\n",
    )
    tested = tested.replace(
        '      FORWARDED_ALLOW_IPS: "172.30.0.2"',
        '      FORWARDED_ALLOW_IPS: "172.30.0.2"\n'
        '      HOSTED_VLLM_API_KEY: local-verification-key',
    )
    tested = tested.replace(
        '      - "traefik.http.routers.shibaclaw.tls.certresolver=letsencrypt"',
        '      - "traefik.http.routers.shibaclaw.tls=true"',
    )
    tested = "\n".join(
        line for line in tested.splitlines()
        if "--certificatesresolvers.letsencrypt." not in line
    ) + "\n"
    tested = tested.replace(
        '      - "--providers.docker.exposedbydefault=false"',
        '      - "--providers.docker.exposedbydefault=false"\n'
        '      - "--providers.file.filename=/etc/traefik/dynamic.yml"',
    )
    tested = tested.replace(
        '      - "/var/run/docker.sock:/var/run/docker.sock:ro"',
        '      - "/var/run/docker.sock:/var/run/docker.sock:ro"\n'
        '      - "./.verify/work/traefik-docker/dynamic.yml:/etc/traefik/dynamic.yml:ro"\n'
        '      - "./.verify/work/certs/shiba.test.pem:/certs/shiba.test.pem:ro"\n'
        '      - "./.verify/work/certs/shiba.test-key.pem:/certs/shiba.test-key.pem:ro"',
    )
    mock_service = (
        "\n  mock-llm:\n"
        f"    image: {image}\n"
        "    entrypoint: []\n"
        "    command:\n"
        "      - python\n"
        "      - /.verify/mock_llm.py\n"
        "      - --host\n"
        "      - 0.0.0.0\n"
        "      - --port\n"
        "      - '18000'\n"
        "      - --log\n"
        "      - /logs/mock-llm.jsonl\n"
        "    volumes:\n"
        "      - ./.verify:/.verify:ro\n"
        "      - ./.verify/work/logs:/logs\n"
        "    networks:\n"
        "      - default\n"
    )
    tested = tested.replace("\nnetworks:\n", mock_service + "\nnetworks:\n", 1)
    dynamic = """tls:
  certificates:
    - certFile: /certs/shiba.test.pem
      keyFile: /certs/shiba.test-key.pem
"""
    (docker_dir / "dynamic.yml").write_text(dynamic, encoding="utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(tested, encoding="utf-8")
    write_diff(docker_dir, documented, tested)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--http-port", type=int)
    parser.add_argument("--https-port", type=int)
    parser.add_argument("--docker", action="store_true")
    parser.add_argument("--image", default="shibaclaw-pr225:verify")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    repo = repository_root()
    text = (repo / "docs" / "REVERSE_PROXY.md").read_text(encoding="utf-8")
    if args.docker:
        output = args.output or (repo / "docker-compose.override.yml")
        extract_docker(text, args.image, output)
        return
    if args.http_port is None or args.https_port is None:
        parser.error("--http-port and --https-port are required without --docker")
    cert_dir = (ROOT / "work" / "certs").resolve()
    work = (ROOT / "work").resolve()

    # Nginx: the documented map and servers remain one include under http{}.
    nginx_dir = work / "nginx"
    nginx_dir.mkdir(parents=True, exist_ok=True)
    documented = fences(section(text, "Nginx"), "nginx")[0]
    tested = documented.replace("shiba.example.com", "shiba.test")
    tested = tested.replace("listen 80;", f"listen {args.http_port};")
    tested = tested.replace("listen [::]:80;", f"listen [::]:{args.http_port};")
    tested = tested.replace("listen 443 ssl http2;", f"listen {args.https_port} ssl http2;")
    tested = tested.replace("listen [::]:443 ssl http2;", f"listen [::]:{args.https_port} ssl http2;")
    tested = re.sub(r"ssl_certificate .*;", f"ssl_certificate {cert_dir / 'shiba.test.pem'};", tested)
    tested = re.sub(r"ssl_certificate_key .*;", f"ssl_certificate_key {cert_dir / 'shiba.test-key.pem'};", tested)
    (nginx_dir / "site.conf").write_text(tested, encoding="utf-8")
    nginx_conf = f"""pid {nginx_dir / 'nginx.pid'};
error_log {nginx_dir / 'error.log'} info;
events {{ worker_connections 128; }}
http {{
    access_log {nginx_dir / 'access.log'};
    client_body_temp_path {nginx_dir / 'client_body'};
    proxy_temp_path {nginx_dir / 'proxy_temp'};
    include {nginx_dir / 'site.conf'};
}}
"""
    (nginx_dir / "nginx.conf").write_text(nginx_conf, encoding="utf-8")
    for name in ("client_body", "proxy_temp"):
        (nginx_dir / name).mkdir(exist_ok=True)
    write_diff(nginx_dir, documented, tested)

    # Caddy: add only local listener settings and the throwaway certificate.
    caddy_dir = work / "caddy"
    caddy_dir.mkdir(parents=True, exist_ok=True)
    documented = fences(section(text, "Caddy"), "caddyfile")[0]
    tested = (
        "{\n"
        "    admin off\n"
        f"    http_port {args.http_port}\n"
        f"    https_port {args.https_port}\n"
        "}\n\n" +
        documented.replace("shiba.example.com {", "shiba.test {\n"
                           f"    tls {cert_dir / 'shiba.test.pem'} {cert_dir / 'shiba.test-key.pem'}")
    )
    (caddy_dir / "Caddyfile").write_text(tested, encoding="utf-8")
    write_diff(caddy_dir, documented, tested)

    # Traefik: use the two native file-provider blocks, not the Compose block.
    traefik_dir = work / "traefik"
    traefik_dir.mkdir(parents=True, exist_ok=True)
    blocks = fences(section(text, "Traefik"), "yaml")
    static_doc, dynamic_doc = blocks[0], blocks[1]
    static_test = static_doc.replace('address: ":80"', f'address: ":{args.http_port}"')
    static_test = static_test.replace('address: ":443"', f'address: ":{args.https_port}"')
    static_test = static_test.replace("/etc/traefik/shibaclaw-dynamic.yml", str(traefik_dir / "dynamic.yml"))
    dynamic_test = dynamic_doc.replace("shiba.example.com", "shiba.test")
    dynamic_test = dynamic_test.replace(
        "/etc/letsencrypt/live/shiba.test/fullchain.pem", str(cert_dir / "shiba.test.pem")
    ).replace(
        "/etc/letsencrypt/live/shiba.test/privkey.pem", str(cert_dir / "shiba.test-key.pem")
    )
    (traefik_dir / "traefik.yml").write_text(static_test, encoding="utf-8")
    (traefik_dir / "dynamic.yml").write_text(dynamic_test, encoding="utf-8")
    write_diff(traefik_dir, static_doc + "--- dynamic.yml ---\n" + dynamic_doc,
               static_test + "--- dynamic.yml ---\n" + dynamic_test)

    (work / "ports.env").write_text(
        f"HTTP_PORT={args.http_port}\nHTTPS_PORT={args.https_port}\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
