"""The cookie-free page-view counter (GoatCounter, the `stats` Compose
profile) stays small, opt-in and behind Caddy's bot filter."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _stats_block() -> str:
    text = (ROOT / "docker-compose.prod.yml").read_text()
    block = text[text.index("\n  stats:\n"):]
    return block[:block.index("\nvolumes:")]


def test_stats_service_is_opt_in_small_and_pinned():
    stats = _stats_block()
    assert "    profiles: [stats]\n" in stats
    # A pinned release, never :latest, so a deploy cannot change it silently.
    assert re.search(r"(?m)^    image: arp242/goatcounter:\d+\.\d+\.\d+$", stats)
    assert "build:" not in stats
    assert "    mem_limit: 128m\n" in stats
    # Loopback only: Caddy on the host is the one way in.
    assert '"127.0.0.1:8081:8080"' in stats
    assert "- -base-path=/stats\n" in stats
    # SQLite in a named volume: no database server.
    assert "- -db=sqlite+/home/goatcounter/goatcounter-data/" in stats
    assert "- stats_data:/home/goatcounter/goatcounter-data\n" in stats
    # The dashboard password is created interactively, never passed in.
    assert "environment:" not in stats and "password" not in stats.lower()


def _www_block() -> str:
    text = (ROOT / "Caddyfile").read_text()
    block = text[text.index("\nwww.econnewsfeed.org {"):]
    return re.sub(r"(?m)^\s*#.*\n", "", block)


def test_caddy_proxies_stats_without_bypassing_the_bot_filter():
    block = _www_block()
    # `handle` sorts before `respond`, so a handle block would skip the 403s.
    assert not re.search(r"(?m)^\s*handle(_path)?\b", block)
    stats = block.index("reverse_proxy /stats/* 127.0.0.1:8081")
    assert block.index("respond @blocked_agent 403") < stats
    assert stats < block.index("reverse_proxy 127.0.0.1:3000")
    proxy = block[stats:block.index("reverse_proxy 127.0.0.1:3000")]
    assert "header_up X-Real-IP {remote_host}" in proxy
