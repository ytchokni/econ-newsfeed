"""The frontend's statically prerendered pages read some env vars during
`next build`, so app/Dockerfile must declare them as build args and
docker-compose.prod.yml must pass them (13 Dec 2026: /contact was built
without CONTACT_EMAIL and showed no email line)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD_ENV = {"CONTACT_EMAIL", "SITE_URL", "GOOGLE_SITE_VERIFICATION", "BING_SITE_VERIFICATION"}


def _frontend_build_args() -> set[str]:
    text = (ROOT / "docker-compose.prod.yml").read_text()
    block = text[text.index("\n  frontend:"):]
    args = block[block.index("      args:"):block.index("\n    restart:")]
    return set(re.findall(r"^\s{8}([A-Z_]+):", args, re.M))


def test_dockerfile_builder_declares_the_prerender_env():
    dockerfile = (ROOT / "app" / "Dockerfile").read_text()
    builder = dockerfile[dockerfile.index("AS builder"):dockerfile.index("RUN npm run build")]
    declared = set(re.findall(r"^ARG ([A-Z_]+)", builder, re.M))
    assert BUILD_ENV <= declared
    for name in BUILD_ENV:
        assert f"{name}=${name}" in builder


def test_compose_passes_the_prerender_env_as_build_args():
    assert BUILD_ENV <= _frontend_build_args()
