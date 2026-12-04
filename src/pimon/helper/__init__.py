"""Privileged helper: the only pimon component that runs as root.

It is socket-activated by systemd, one process per request, and acts only on the
services and config files listed in its own root-owned config. The agent stays
unprivileged and talks to it over a Unix socket restricted to the pimon group.
"""
