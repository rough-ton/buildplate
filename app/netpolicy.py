"""What the design agent may reach on the network (issue #48).

One policy per run, from Settings > Design agent and the request's web toggle:

- open: any public address.
- allowlist: only the listed domains (and their subdomains).
- off: nothing.

Package installs from PyPI are allowed on their own switch, whatever the mode. In
every mode the agent can never reach private, loopback, link-local or other
non-public addresses: not this server, not the user's LAN, not a cloud metadata
service. Names are resolved here and the connection is made to the checked address,
so a name that later resolves somewhere else (DNS rebinding) can't slip through.

The policy is enforced by Buildplate itself: by its egress proxy (egress.py) for
commands the agent runs in the sandbox, and by its own web_fetch tool.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from typing import Any

MODES = ("open", "allowlist", "off")
PYPI_HOSTS = ("pypi.org", "files.pythonhosted.org")
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class Blocked(Exception):
    """The policy refuses this destination; the message is for the agent."""


def clean_domains(raw: Any) -> list[str]:
    """Normalise an allowlist: lowercase domains, no scheme, path or leading dot."""
    if isinstance(raw, str):
        raw = re.split(r"[\s,]+", raw)
    out: list[str] = []
    for d in raw or []:
        d = str(d).strip().lower()
        d = re.sub(r"^[a-z]+://", "", d).split("/")[0].split(":")[0].lstrip("*.").rstrip(".")
        if d and _DOMAIN.match(d) and d not in out:
            out.append(d)
    return out[:200]


def _matches(host: str, domains: tuple[str, ...] | list[str]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


@dataclass(frozen=True)
class Policy:
    mode: str = "off"
    allowlist: tuple[str, ...] = ()
    pypi: bool = False
    extra: tuple[str, ...] = field(default=())  # always allowed for this run (e.g. a model API)

    @property
    def web(self) -> bool:
        """Whether the agent may look things up on the web at all."""
        return self.mode != "off"

    @property
    def any_network(self) -> bool:
        return self.mode != "off" or self.pypi or bool(self.extra)

    def allows_host(self, host: str) -> bool:
        host = (host or "").strip().lower().rstrip(".")
        if not host:
            return False
        if self.pypi and _matches(host, PYPI_HOSTS):
            return True
        if self.extra and _matches(host, self.extra):
            return True
        if self.mode == "open":
            return True
        if self.mode == "allowlist":
            return _matches(host, self.allowlist)
        return False

    def describe(self) -> str:
        """One line for the agent's instructions."""
        parts = []
        if self.mode == "open":
            parts.append("You can fetch any public web address.")
        elif self.mode == "allowlist":
            parts.append("You can fetch only these domains and their subdomains: " + ", ".join(self.allowlist) + "."
                         if self.allowlist else "Web access is limited to an allowlist that is empty.")
        else:
            parts.append("Web access is off for this request.")
        if self.pypi:
            parts.append("Installing Python packages from PyPI with pip works.")
        return " ".join(parts)


def for_request(settings_agent: dict[str, Any], web: bool | None) -> Policy:
    """The run's policy. web is the request's toggle: False turns web access off for
    this request; True turns it on (as configured, or open when Settings has it off)."""
    mode = settings_agent.get("web_access", "open")
    if mode not in MODES:
        mode = "open"
    if web is False:
        mode = "off"
    elif web is True and mode == "off":
        mode = "open"
    return Policy(mode=mode, allowlist=tuple(clean_domains(settings_agent.get("web_allowlist") or [])),
                  pypi=bool(settings_agent.get("pypi", True)))


def public(addr: str) -> bool:
    """Whether an IP address is on the public internet."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def resolve(host: str, port: int, policy: Policy) -> str:
    """Check host against the policy and return a public address to connect to.
    Raises Blocked with a message for the agent."""
    host = (host or "").strip().strip("[]").lower()
    if not policy.allows_host(host):
        if policy.mode == "off":
            raise Blocked(f"Web access is off for this request, so {host} can't be reached.")
        raise Blocked(f"{host} isn't on this server's web allowlist.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not public(host):
            raise Blocked(f"{host} is a private or local address, which the agent can never reach.")
        return host
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise Blocked(f"Couldn't look up {host}: {exc}") from exc
    addrs = [i[4][0] for i in infos]
    good = [a for a in addrs if public(a)]
    if not good or len(good) != len(addrs):
        raise Blocked(f"{host} resolves to a private or local address, which the agent can never reach.")
    return good[0]
