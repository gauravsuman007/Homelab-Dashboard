"""Homelab dashboard: a page for everything running on this box.

Serves a single page listing the running containers with a link to each web UI,
plus its public hostname when the reverse proxy in front of this box has one
pointing at it. Discovery lives in ``discovery.py``; this module is the HTTP
surface, the refresh loop, and the icon cache.

Zero required configuration: the Docker socket is the only input. The reverse
proxy is found by image, its config is read through the Docker API, and LAN URLs
are built from the Host header of the request being served -- so the same
container works unchanged on any host, and links follow however the visitor got
here (LAN address, Tailscale address, or hostname).

The page is unauthenticated and lists the whole internal port map, so it is
meant to stay internal. ``ALLOWED_NETWORKS`` is the one control it has for
that; anything stricter belongs to whatever is in front of it.

Endpoints
    GET /              the page
    GET /api/apps      the same data as JSON, for the page's own polling
    GET /icon/<slug>   an icon, cached on disk, falling back to a letter tile
    GET /healthz       liveness, plus what discovery currently believes
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
import threading
import time
from pathlib import Path

import docker
import requests
import urllib3
import yaml
from flask import Flask, Response, jsonify, render_template, request

import discovery
import stats as stats_module
import store as store_module

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("homelab-dashboard")

# Every setting below is optional. HOST_IPS exists only for the one case
# discovery cannot resolve on its own (a box publishing a single service, before
# anyone has loaded the page) and for overriding a wrong guess.
HOST_IPS = {ip.strip() for ip in os.environ.get("HOST_IPS", "").split(",") if ip.strip()}
# Escape hatch: point this at a bind-mounted config directory if the Docker
# socket is behind a proxy that blocks the archive endpoint.
CONFIG_DIR = os.environ.get("EDGE_CONFIG_DIR", "")
OVERRIDES_PATH = os.environ.get("OVERRIDES_PATH", "/config/apps.yml")
# Where edit-mode changes are written. Lives beside apps.yml, but written by the
# app rather than by hand -- so ./config must be mounted read-write for the UI's
# editing features to work.
CUSTOMISATIONS_PATH = os.environ.get("CUSTOMISATIONS_PATH", "/config/customisations.json")
# The page is unauthenticated, so anyone who can load it can also edit it. Set
# false to serve a read-only dashboard.
ALLOW_EDIT = os.environ.get("ALLOW_EDIT", "true").lower() in {"1", "true", "yes"}


def _parse_networks(raw: str) -> list:
    """CIDRs from a comma-separated string, skipping anything unparseable.

    A typo must not lock the page out of its own network: an unusable entry is
    logged and dropped rather than silently matching nothing (or everything).
    """
    nets = []
    for item in raw.replace(" ", "").split(","):
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.warning("ignoring unparseable entry in ALLOWED_NETWORKS: %s", item)
    return nets


# Who may load the page at all. Empty (the default) means anyone who can reach
# the port, which is the honest description of a container published on a LAN.
# The page lists the internal port map of the whole box and links to
# unauthenticated admin UIs, so a deployment that forwards its port from a
# router wants this set.
ALLOWED_NETWORKS = _parse_networks(os.environ.get("ALLOWED_NETWORKS", ""))
# Host vitals in the header. Read from /proc and the socket -- no extra mounts --
# so this is on by default; set false for a page that reports nothing about the
# machine, which some people want on a screen visible to guests.
SHOW_STATS = os.environ.get("SHOW_STATS", "true").lower() in {"1", "true", "yes"}


def _stats_on() -> bool:
    """Whether to collect stats at all this cycle.

    Two switches, deliberately: SHOW_STATS is the deployment's decision and
    cannot be undone from the page, while the header toggle is the household's
    and is stored with the rest of the shared look. Both are consulted here
    rather than only at render time, so turning stats off in the header really
    does stop the daemon being asked for them -- an off switch that still did
    the work and threw it away would be a lie.
    """
    return SHOW_STATS and bool(store.appearance().get("stats", True))


ICON_CACHE_DIR = Path(os.environ.get("ICON_CACHE_DIR", "/cache/icons"))
REFRESH_SECONDS = float(os.environ.get("REFRESH_SECONDS", "30"))
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "2.0"))
INCLUDE_STOPPED = os.environ.get("INCLUDE_STOPPED", "false").lower() in {"1", "true", "yes"}
SITE_TITLE = os.environ.get("SITE_TITLE", "Home Server")

ICON_SOURCES = (
    "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/webp/{slug}.webp",
    "https://cdn.jsdelivr.net/gh/homarr-labs/dashboard-icons/svg/{slug}.svg",
)
# When the icon set has no match, ask the service itself for its favicon.
FAVICON_FALLBACK = os.environ.get("FAVICON_FALLBACK", "true").lower() in {"1", "true", "yes"}
# How long a "no icon anywhere" result is remembered. Bounded rather than
# permanent because a favicon lookup can fail for temporary reasons -- the
# service was still starting, or briefly down -- and should be retried later.
ICON_MISS_TTL = float(os.environ.get("ICON_MISS_TTL_HOURS", "24")) * 3600
FAVICON_MAX_BYTES = 512 * 1024

app = Flask(__name__)
# The template needs the same byte-formatting stats.py already uses for the
# host vitals strip, so a container's usage line matches its units exactly
# rather than having a second implementation drift from the first.
app.jinja_env.filters["bytes"] = stats_module.humanize_bytes

_state_lock = threading.Lock()
_state: dict = {
    "apps": [],
    "updated": 0.0,
    "error": None,
    "edge": None,
    "host_ips": [],
    # Address of the host as seen from this container; where services are
    # probed, and where their favicons are fetched from.
    "probe_target": None,
    "vitals": None,
    # Containers deliberately left off the page, with the reason for each. Kept
    # so the editor can show what was filtered and offer to put it back: a
    # denylist you cannot see is indistinguishable from a bug.
    "suppressed": [],
}

# Peers already refused by ALLOWED_NETWORKS, so the log records each one once
# rather than on every request.
_refused: set = set()

# Addresses visitors have reached this page by. Each one is, by definition, an
# address of this box, which is exactly what upstream matching needs. Kept in
# memory only, so a restart re-learns rather than carrying a stale guess.
_seen_hosts: set[str] = set()

store = store_module.Store(CUSTOMISATIONS_PATH)

# Set by an edit to make the refresh loop reconcile now rather than at the end of
# its sleep. Edits already update the in-memory snapshot for instant feedback;
# this is what re-derives everything properly straight afterwards.
_refresh_now = threading.Event()


def _merged_overrides(containers: list, yaml_cfg: dict, store_cfg: dict) -> dict:
    """Combine apps.yml and the UI's customisations into exact-keyed overrides.

    Resolved per container rather than by merging the two files, because
    apps.yml keys may be a *prefix* of a container name while the UI always
    writes the exact name. Merging the raw dicts would let an exact UI entry
    shadow a prefix entry wholesale and silently drop its other fields; doing it
    per container layers them field by field, with the UI on top.
    """
    apps_yaml = yaml_cfg.get("apps") or {}
    apps_store = store_cfg.get("apps") or {}

    merged: dict[str, dict] = {}
    for facts in containers:
        from_yaml = apps_yaml.get(facts.name)
        if from_yaml is None:
            for key, value in apps_yaml.items():
                if facts.name.startswith(str(key)):
                    from_yaml = value
                    break
        entry = {**(from_yaml or {}), **(apps_store.get(facts.name) or {})}
        if entry:
            merged[facts.name] = entry

    return {
        "apps": merged,
        "defaults": yaml_cfg.get("defaults") or {},
        "hide": yaml_cfg.get("hide") or [],
    }


def _load_overrides() -> dict:
    """Read apps.yml, treating any problem with it as "no overrides".

    A typo in a hand-edited YAML file must not take the landing page down: the
    page falls back to auto-discovered names and icons and logs the reason.
    """
    path = Path(OVERRIDES_PATH)
    if not path.is_file():
        return {}
    try:
        return yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("ignoring %s: %s", path, exc)
        return {}


def _self_container(client: docker.DockerClient):
    """This container, found via the hostname docker sets to its own id.

    Used to hide this service from its own listing and to locate the host
    gateway. Returns None when that lookup fails -- running outside docker, or
    with a hostname overridden -- and every caller degrades rather than fails.
    """
    try:
        return client.containers.get(os.environ.get("HOSTNAME", ""))
    except (docker.errors.NotFound, docker.errors.NullResource, docker.errors.APIError):
        return None


def _self_gateway(me) -> str | None:
    """The docker gateway for this container -- i.e. the host, from in here.

    Used as the probe target: published ports are bound on all host interfaces,
    so connecting to the gateway tests the same listener the visitor will hit,
    without needing to know the box's LAN address. Host-network containers are
    also covered, since they too are bound on this interface.
    """
    if me is None:
        return None
    networks = (me.attrs.get("NetworkSettings", {}) or {}).get("Networks") or {}
    for cfg in networks.values():
        if cfg.get("Gateway"):
            return cfg["Gateway"]
    return None


# How long any single Docker API call may take. docker-py's default is 60s,
# which is longer than the whole refresh interval: a daemon that stops
# answering (host under memory pressure, a storage driver stall) would then
# hold this thread well past the point where the page has anything fresh to
# say. Failing sooner turns a stall into a logged error and a stale-marked
# snapshot, which is what the healthcheck can act on.
DOCKER_TIMEOUT = float(os.environ.get("DOCKER_TIMEOUT", "20"))


def _docker_client() -> docker.DockerClient:
    return docker.DockerClient(
        base_url="unix:///var/run/docker.sock", timeout=DOCKER_TIMEOUT)


def _refresh() -> None:
    """Rebuild the app list and probe each service. Called by the refresh loop."""
    client = _docker_client()
    try:
        containers = discovery.list_containers(client, INCLUDE_STOPPED)

        edge = discovery.find_edge(client)
        proxy_hosts = discovery.proxy_hosts_for(client, edge, containers, CONFIG_DIR)

        published = {port for facts in containers for port in facts.host_ports}
        host_ips = discovery.infer_host_ips(
            proxy_hosts=proxy_hosts,
            published_ports=published,
            gateways=discovery.docker_gateways(client),
            seen_hosts=set(_seen_hosts),
            configured=HOST_IPS,
        )

        me = _self_container(client)
        left_out: list = []
        apps = discovery.build_apps(
            suppressed=left_out,
            containers=containers,
            proxy_hosts=proxy_hosts,
            overrides=_merged_overrides(containers, _load_overrides(), store.overrides()),
            host_ips=host_ips,
            edge=edge,
            self_name=me.name if me else "",
        )
        probe_target = _self_gateway(me) or "127.0.0.1"
        # Read the host's vitals on the same cadence as discovery, so the CPU
        # sample window is the refresh interval and the page never has to make
        # a second round trip for them.
        stats_on = _stats_on()
        vitals = stats_module.read_vitals(client) if stats_on else None

        if stats_on:
            host_mem_total = vitals.mem_total if vitals else None
            for item in apps:
                if item.running:
                    item.mem_used = stats_module.container_memory(client, item.key)
                    if item.mem_used is not None and host_mem_total:
                        item.mem_host_percent = round(100 * item.mem_used / host_mem_total, 1)
    finally:
        client.close()

    # Give every category in use a stable stored position, so it can be renamed
    # like one the user created. Failure here is not fatal: the page still
    # renders, only the editor loses some of its options.
    try:
        store.ensure_categories(sorted({a.category for a in apps}))
    except store_module.ValidationError as exc:
        log.warning("cannot register categories (%s); is ./config read-only?", exc)

    # Probe concurrently: a handful of unreachable ports would otherwise add
    # their full timeout each to every refresh.
    threads = []
    for item in apps:
        if not item.lan_port:
            item.online = None
            continue

        def check(target=item) -> None:
            target.online = discovery.probe_port(probe_target, target.lan_port, PROBE_TIMEOUT)

        thread = threading.Thread(target=check, daemon=True)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join(timeout=PROBE_TIMEOUT + 1)

    with _state_lock:
        _state["apps"] = apps
        _state["updated"] = time.time()
        _state["error"] = None
        _state["edge"] = (
            {"container": edge.container_name, "kind": edge.kind, "image": edge.image}
            if edge else None
        )
        _state["host_ips"] = sorted(host_ips)
        _state["probe_target"] = probe_target
        _state["vitals"] = vitals
        _state["suppressed"] = sorted(left_out, key=lambda e: e["name"].lower())


def _refresh_loop() -> None:
    while True:
        try:
            _refresh()
        except docker.errors.DockerException as exc:
            # An unreachable daemon is a configuration problem, not a crash --
            # usually a missing socket mount. One clear line beats a traceback.
            message = "cannot reach the Docker socket; is /var/run/docker.sock mounted?"
            log.error("%s (%s)", message, exc)
            with _state_lock:
                _state["error"] = message
        except Exception as exc:  # keep serving the last good snapshot
            log.exception("refresh failed")
            with _state_lock:
                _state["error"] = str(exc)
        # Interruptible sleep: an edit wakes this immediately so the stored
        # change is re-derived rather than waiting out the interval.
        _refresh_now.wait(timeout=REFRESH_SECONDS)
        _refresh_now.clear()


def _snapshot() -> dict:
    with _state_lock:
        return dict(_state)


def _request_host() -> str:
    """The bare host the visitor used, without the port.

    This is what LAN links are built from, so browsing over Tailscale or by
    hostname produces links that work from where the visitor actually is. An
    IPv6 literal keeps its brackets so the URL stays valid.
    """
    value = request.host or ""
    if value.startswith("["):
        head, _, _ = value.partition("]")
        return head + "]"
    return value.split(":")[0]


@app.before_request
def _restrict_networks():
    """403 anything outside ALLOWED_NETWORKS, when that is set.

    Deliberately reads the peer address only, never X-Forwarded-For: a header
    is client-supplied, so trusting it would turn this check into a formality
    that any request can pass by asserting it is local. Behind a reverse proxy
    every request genuinely arrives from the proxy, so restrict there instead
    -- this is for the direct-access case, which is how the compose file
    publishes it.
    """
    if not ALLOWED_NETWORKS:
        return None
    try:
        peer = ipaddress.ip_address((request.remote_addr or "").strip())
    except ValueError:
        return Response("Forbidden", status=403, mimetype="text/plain")
    # Loopback is always allowed: it can only come from inside this
    # container's own network namespace, and it is how the compose
    # healthcheck reaches /healthz. Without this, setting the variable would
    # mark the container unhealthy.
    if peer.is_loopback or any(peer in net for net in ALLOWED_NETWORKS):
        return None
    # Logged once per address, because the failure mode this has to be
    # debuggable for is "I allowed my LAN and it still says Forbidden" --
    # which is Docker's IPv6 userland proxy rewriting the peer to the bridge
    # gateway. Seeing the address that was actually refused answers it.
    if peer not in _refused:
        _refused.add(peer)
        log.warning("refused %s: not in ALLOWED_NETWORKS", peer)
    return Response("Forbidden", status=403, mimetype="text/plain")


@app.before_request
def _remember_host() -> None:
    """Record the address this page was reached by, for upstream matching.

    Filtered to private IP literals -- a Host header is client-supplied, and
    without that check a visitor could name any address and have a public link
    attached to the wrong service.
    """
    host = _request_host()
    if host and host not in _seen_hosts and discovery.acceptable_request_host(host):
        _seen_hosts.add(host)
        log.info("learned local address %s from a request", host)


def _flag(name: str) -> bool:
    return request.args.get(name, "").lower() in {"1", "true", "yes", "on"}


@app.route("/")
def index() -> str:
    """The page.

    Query parameters exist for embedding it in something else -- a Home
    Assistant dashboard card, most obviously -- without needing a second
    implementation of the view:

        ?embed=1              drop the header, hint and footer; tighten padding
        ?compact=1            denser cards: no URL line, no public-link chips
        ?theme=dark|light     pin the palette instead of following the OS
        ?category=Media,Apps  show only these categories
        ?edit=1               keep the edit button in embed mode

    Everything else about the page is identical, so an embedded view shows the
    same names, icons and categories as the full one, with no second copy of the
    data to keep in step.
    """
    snap = _snapshot()
    host = _request_host()
    items = [a.as_dict(host) for a in snap["apps"]]

    embed = _flag("embed")
    look = store.appearance()
    stats_on = _stats_on()
    # Precedence: the query parameter (an embedder pinning a palette to match
    # its host page) beats the stored preference, which beats the device's own
    # setting. "system" is expressed as *no* attribute, which is what lets the
    # CSS media query take over.
    theme = request.args.get("theme", "").lower()
    if theme not in {"dark", "light"}:
        theme = look["theme"] if look["theme"] in {"dark", "light"} else ""
    wanted = [c.strip().casefold() for c in request.args.get("category", "").split(",") if c.strip()]

    # Every known category is rendered, empty ones included: they are drop
    # targets in edit mode. The template hides empty ones until editing starts,
    # so the toggle needs no round trip.
    grouped: dict[str, list[dict]] = {c: [] for c in _ordered_categories(snap["apps"])}
    for item in items:
        grouped.setdefault(item["category"], []).append(item)

    if wanted:
        grouped = {c: v for c, v in grouped.items() if c.casefold() in wanted}
        items = [i for i in items if i["category"].casefold() in wanted]

    return render_template(
        "index.html",
        title=SITE_TITLE,
        categories=grouped,
        uncategorized=store_module.UNCATEGORIZED,
        # Editing is off by default in an embedded view: a dashboard card is a
        # place to glance at, and a stray drag there would be a surprise.
        allow_edit=ALLOW_EDIT and (not embed or _flag("edit")),
        embed=embed,
        compact=_flag("compact"),
        theme=theme,
        look=look,
        total=len(items),
        online=sum(1 for a in items if a["online"]),
        public=sum(1 for a in items if a["public_urls"]),
        updated=snap["updated"],
        error=snap["error"],
        # Suppressed when compact: a Home Assistant card has the host's stats
        # already, from integrations that measure them properly.
        # Also gated on stats_on rather than only on what the snapshot holds:
        # the switch takes effect on this render, not whenever the refresh
        # loop next comes round and clears the numbers it took last time.
        vitals=snap["vitals"] if stats_on and not _flag("compact") else None,
        # The button itself only exists where the deployment allows stats at
        # all; with SHOW_STATS off there is nothing for it to turn back on.
        can_toggle_stats=SHOW_STATS and ALLOW_EDIT and not embed,
        stats_on=stats_on,
    )


@app.route("/api/apps")
def api_apps() -> Response:
    snap = _snapshot()
    host = _request_host()
    return jsonify({
        "apps": [a.as_dict(host) for a in snap["apps"]],
        "updated": snap["updated"],
        "error": snap["error"],
        "edge": snap["edge"],
        "host_ips": snap["host_ips"],
        "vitals": snap["vitals"].as_dict() if snap.get("vitals") else None,
    })


# --------------------------------------------------------------------------
# Edit mode
# --------------------------------------------------------------------------

def _require_edit():
    """None when editing is permitted, else the response to return instead."""
    if ALLOW_EDIT:
        return None
    return jsonify({"error": "Editing is disabled (ALLOW_EDIT=false)."}), 403


def _members_of(category: str) -> list[str]:
    """Containers currently shown under ``category``.

    Includes those that landed there by derivation, not just by an explicit
    assignment -- both have to be moved when a category is renamed or deleted,
    or a derived one would spring back on the next scan.
    """
    with _state_lock:
        return [a.key for a in _state["apps"] if a.category == category]


def _patch_snapshot(fn) -> None:
    """Apply a change to the in-memory cards, then ask for a re-derive.

    Edits are written to disk first; this makes them visible immediately rather
    than at the next scan, which is what stops a rename from appearing to do
    nothing for half a minute.
    """
    with _state_lock:
        for item in _state["apps"]:
            fn(item)
    _refresh_now.set()


@app.route("/api/state")
def api_state() -> Response:
    """Everything the editor needs: cards, category order, and whether editing is on."""
    snap = _snapshot()
    return jsonify({
        "apps": [a.as_dict(_request_host()) for a in snap["apps"]],
        "categories": _ordered_categories(snap["apps"]),
        "uncategorized": store_module.UNCATEGORIZED,
        "allow_edit": ALLOW_EDIT,
        "customisations": store.snapshot(),
        "appearance": store.appearance(),
        "suppressed": snap["suppressed"],
    })


@app.route("/api/app/<path:key>/visibility", methods=["POST"])
def api_set_visibility(key: str) -> Response:
    """Show or hide one container, including one the denylist filtered out.

    Separate from the editor endpoint below because it is the one call that
    must accept a key which is *not* currently on the page -- that is the whole
    point of it. The key is still checked against what the last scan actually
    saw, so this cannot invent cards for containers that do not exist.
    """
    blocked = _require_edit()
    if blocked:
        return blocked

    snap = _snapshot()
    real = {a.key for a in snap["apps"]} | {e["key"] for e in snap["suppressed"]}
    if key not in real:
        return jsonify({"error": "No such container."}), 404

    payload = request.get_json(silent=True) or {}
    hidden = bool(payload.get("hidden"))
    try:
        store.set_app_fields(key, {"hidden": hidden})
    except store_module.ValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    # The card appears (or goes) on the next scan, so ask for one now rather
    # than leaving the page looking like the click did nothing.
    _refresh_now.set()
    return jsonify({"ok": True, "key": key, "hidden": hidden})


@app.route("/api/app/<path:key>", methods=["POST"])
def api_set_app(key: str) -> Response:
    """Customise one card: name, icon and/or category. Empty value resets it."""
    blocked = _require_edit()
    if blocked:
        return blocked

    payload = request.get_json(silent=True) or {}
    known = {a.key: a for a in _snapshot()["apps"]}
    if key not in known:
        return jsonify({"error": "No such service."}), 404

    fields = {f: payload[f] for f in ("name", "icon", "category") if f in payload}

    # An icon may also be given as a URL: fetch it once now, cache it under a
    # content-addressed slug, and store that -- so the page keeps serving icons
    # from disk and never asks the browser to reach a third party.
    if payload.get("icon_url"):
        try:
            fields["icon"] = _cache_icon_from_url(payload["icon_url"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    try:
        store.set_app_fields(key, fields)
    except store_module.ValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    # What the card should show now. A field that was not part of this request
    # keeps its current value -- a request that only moves a card must not
    # report, or apply, a stale name for it. A field that was *cleared* falls
    # back to the derived value; if apps.yml also sets it, the scan triggered
    # below restores that within a second.
    target = known[key]
    derived = {
        "name": target.derived_name,
        "icon": target.derived_icon,
        "category": target.derived_category,
    }
    current = {"name": target.name, "icon": target.icon, "category": target.category}
    resolved = {
        field: (fields[field] or derived[field]) if field in fields else current[field]
        for field in ("name", "icon", "category")
    }

    def apply(item):
        if item.key != key:
            return
        for field in ("name", "icon", "category"):
            if field in fields:
                setattr(item, field, resolved[field])

    _patch_snapshot(apply)
    return jsonify({"ok": True, "app": {"key": key, **resolved}})


@app.route("/api/categories", methods=["POST"])
def api_categories() -> Response:
    """Create, rename, delete or reorder categories."""
    blocked = _require_edit()
    if blocked:
        return blocked

    payload = request.get_json(silent=True) or {}
    action = payload.get("action")

    try:
        if action == "create":
            store.create_category(payload.get("name", ""))

        elif action == "rename":
            old, new = payload.get("name", ""), payload.get("new_name", "")
            # Checked before the membership test below: Uncategorized is never
            # in the stored list, so it would otherwise be reported as missing
            # rather than as reserved.
            if old == store_module.UNCATEGORIZED:
                return jsonify({"error": f"{old} cannot be renamed."}), 400
            if not any(c == old for c in store.categories()):
                return jsonify({"error": "No such category."}), 404
            new = store.rename_category(old, new, _members_of(old))
            _patch_snapshot(lambda item: setattr(item, "category", new)
                            if item.category == old else None)

        elif action == "delete":
            name = payload.get("name", "")
            store.delete_category(name, _members_of(name))
            _patch_snapshot(
                lambda item: setattr(item, "category", store_module.UNCATEGORIZED)
                if item.category == name else None)

        elif action == "reorder":
            store.reorder_categories(payload.get("order") or [])
            _refresh_now.set()

        else:
            return jsonify({"error": "Unknown action."}), 400

    except store_module.ValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"ok": True, "categories": _ordered_categories(_snapshot()["apps"])})


def _ordered_categories(apps: list) -> list[str]:
    """Categories in display order: stored order first, then Uncategorized last.

    Every stored category is listed even when empty, so a category created in
    the UI has somewhere to drop things before it has any members.
    """
    stored = store.categories()
    in_use = {a.category for a in apps}
    order = [c for c in stored if c != store_module.UNCATEGORIZED]
    order += sorted(c for c in in_use if c not in order and c != store_module.UNCATEGORIZED)
    order.append(store_module.UNCATEGORIZED)
    return order


def _cache_icon_from_url(url: str) -> str:
    """Fetch an icon from a URL and return the slug it was cached under."""
    if not re.match(r"^https?://", url):
        raise ValueError("An icon URL must start with http:// or https://.")
    try:
        resp = requests.get(url, timeout=8, stream=True, verify=False)
        resp.raise_for_status()
        data = resp.raw.read(FAVICON_MAX_BYTES + 1, decode_content=True) or b""
        content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
    except requests.RequestException as exc:
        raise ValueError(f"Could not fetch that URL: {exc}") from exc

    if not data:
        raise ValueError("That URL returned nothing.")
    if len(data) > FAVICON_MAX_BYTES:
        raise ValueError("That image is too large (max 512 KB).")

    suffix = _SUFFIX_BY_MIME.get(content_type)
    if suffix is None:
        for magic, guessed in _IMAGE_MAGIC:
            if data.startswith(magic):
                suffix = guessed
                break
        else:
            if data[:200].lstrip().lower().startswith(b"<svg"):
                suffix = ".svg"
    if suffix is None:
        raise ValueError("That URL is not an image.")

    slug = "custom-" + hashlib.sha256(data).hexdigest()[:16]
    ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (ICON_CACHE_DIR / f"{slug}{suffix}").write_bytes(data)
    return slug


@app.route("/api/appearance", methods=["POST"])
def api_appearance() -> Response | tuple:
    """Set the shared look: theme, accent, background.

    Shared rather than per-device on purpose -- it is stored next to the
    renames and category assignments, and for the same reason: this is one
    dashboard for one household, and a look chosen on a laptop should be the
    look the wall tablet shows. A single device can still override the palette
    for itself with ``?theme=``, which wins over the stored value.
    """
    denial = _require_edit()
    if denial:
        return denial

    payload = request.get_json(silent=True) or {}
    fields = {k: payload[k] for k in
              ("theme", "accent", "background", "background_dim", "stats") if k in payload}

    # An image is fetched and cached server-side, exactly like a custom icon,
    # so the page never loads from a third-party host and no URL supplied in
    # the form is ever rendered into the markup.
    if payload.get("background_image_url"):
        try:
            fields["background_url"] = _cache_icon_from_url(payload["background_image_url"])
            fields["background"] = "image"
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    elif payload.get("background") and payload["background"] != "image":
        fields["background_url"] = ""

    try:
        store.set_appearance(fields)
    except store_module.ValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    if "stats" in fields:
        # Switching stats back on should fill the strip in on the next paint,
        # not on the next scheduled refresh a minute later.
        _refresh_now.set()
    return jsonify({"ok": True, "appearance": store.appearance()})


# A snapshot older than this is treated as a failure, not just old news. The
# refresh loop is a background thread: if it dies or wedges, gunicorn keeps
# answering requests perfectly well from the last snapshot it took, and a
# health check that only asks "has there ever been a scan?" stays green while
# the page quietly shows a week-old view of the machine. Four intervals is
# slack enough for a slow scan or a daemon hiccup to recover on its own.
STALE_AFTER = max(REFRESH_SECONDS * 4, 120)


@app.route("/healthz")
def healthz():
    snap = _snapshot()
    scanned = snap["updated"] > 0
    age = (time.time() - snap["updated"]) if scanned else None
    stale = bool(scanned and age > STALE_AFTER)
    ok = scanned and not stale
    return jsonify({
        "ok": ok,
        "apps": len(snap["apps"]),
        "edge": snap["edge"],
        "host_ips": snap["host_ips"],
        "error": snap["error"],
        # Seconds since the last *successful* scan, and whether that is now
        # old enough to call this container broken rather than busy.
        "last_scan_age": None if age is None else round(age, 1),
        "stale_after": STALE_AFTER,
        "stale": stale,
    }), (200 if ok else 503)


_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

_MIME_BY_SUFFIX = {
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}
_SUFFIX_BY_MIME = {
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/png": ".png",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
}
# Magic numbers, for servers that hand back a favicon as octet-stream.
_IMAGE_MAGIC = (
    (b"\x00\x00\x01\x00", ".ico"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF8", ".gif"),
    (b"RIFF", ".webp"),
    (b"\xff\xd8\xff", ".jpg"),
)
_MISS_SUFFIX = ".miss"


def _cached_icon(slug: str) -> tuple[bytes, str] | str | None:
    """Look up ``slug`` in the cache.

    Returns the bytes and mime type on a hit, the string ``"miss"`` when a
    still-valid negative marker exists, or None when nothing is cached and the
    upstream sources should be tried.
    """
    for path in sorted(ICON_CACHE_DIR.glob(f"{slug}.*")):
        # A zero-byte file is a negative marker: the old format wrote it with an
        # image suffix, the current one uses .miss. Both are honoured, and both
        # expire so a transient failure is not remembered forever.
        if path.suffix == _MISS_SUFFIX or path.stat().st_size == 0:
            if time.time() - path.stat().st_mtime < ICON_MISS_TTL:
                return "miss"
            path.unlink(missing_ok=True)
            continue
        mime = _MIME_BY_SUFFIX.get(path.suffix)
        if mime:
            return path.read_bytes(), mime
    return None


def _fetch_from_icon_set(slug: str) -> tuple[bytes, str] | None:
    """Try the dashboard-icons set, which is the preferred source."""
    for template in ICON_SOURCES:
        url = template.format(slug=slug)
        try:
            resp = requests.get(url, timeout=6)
        except requests.RequestException as exc:
            log.debug("icon set fetch failed for %s: %s", slug, exc)
            continue
        if resp.status_code == 200 and resp.content:
            return resp.content, ("image/svg+xml" if url.endswith(".svg") else "image/webp")
    return None


_RE_ICON_LINK = re.compile(
    r"""<link\b[^>]*\brel\s*=\s*["']?([^"'>]*icon[^"'>]*)["']?[^>]*>""",
    re.I,
)
_RE_HREF = re.compile(r"""\bhref\s*=\s*["']([^"']+)["']""", re.I)


def _favicon_candidates(base: str, html: str) -> list[str]:
    """URLs worth trying for a service's own icon, best first.

    Parsed with a regex rather than an HTML library to avoid a dependency for
    one tag. Precision is not important here: a wrong candidate simply fails the
    image check and the next one is tried. apple-touch-icons come first because
    they are the largest and squarest thing most apps ship, which suits a tile.
    """
    from urllib.parse import urljoin

    touch, regular = [], []
    for match in _RE_ICON_LINK.finditer(html or ""):
        tag = match.group(0)
        rel = match.group(1).lower()
        href = _RE_HREF.search(tag)
        if not href:
            continue
        url = urljoin(base + "/", href.group(1).strip())
        (touch if "apple-touch" in rel else regular).append(url)

    # /favicon.ico last but always tried: plenty of services ship one without
    # ever declaring it, and it is often reachable even when / needs a login.
    return [*touch, *regular, urljoin(base + "/", "/favicon.ico")]


def _fetch_favicon(scheme: str, host: str, port: int) -> tuple[bytes, str] | None:
    """Ask the service itself for its icon.

    Fetched server-side from the host address this container can reach, so it
    works for services the visitor's browser could not query directly, and the
    result is cached like any other icon -- the page still makes no third-party
    requests.

    TLS verification is off on purpose: these are LAN services, overwhelmingly
    with self-signed certificates, and the payload is a decorative image whose
    bytes are validated as an image before use.
    """
    base = f"{scheme}://{host}:{port}"
    session = requests.Session()
    session.verify = False
    session.headers["User-Agent"] = "homelab-dashboard/1.0 (favicon probe)"
    # Suppressed for this session only: verify=False is intentional above, and
    # the warning would otherwise repeat for every https service on every miss.
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    html = ""
    try:
        landing = session.get(base + "/", timeout=4, allow_redirects=True)
        if "html" in landing.headers.get("Content-Type", "").lower():
            html = landing.text[:200_000]
    except requests.RequestException as exc:
        log.debug("favicon: cannot read %s: %s", base, exc)

    for url in _favicon_candidates(base, html):
        try:
            # Streamed with a hard byte cap so a service that answers /favicon.ico
            # with a video file, or an endless stream, cannot fill the cache.
            with session.get(url, timeout=4, allow_redirects=True, stream=True) as resp:
                if resp.status_code != 200:
                    continue
                data = resp.raw.read(FAVICON_MAX_BYTES + 1, decode_content=True) or b""
                content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        except requests.RequestException:
            continue

        if not data or len(data) > FAVICON_MAX_BYTES:
            continue

        suffix = _SUFFIX_BY_MIME.get(content_type)
        if suffix is None:
            # Content-Type was wrong or generic: identify by magic instead, and
            # accept SVG only when it really opens like markup.
            for magic, guessed in _IMAGE_MAGIC:
                if data.startswith(magic):
                    suffix = guessed
                    break
            else:
                head = data[:200].lstrip().lower()
                if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:500].lower()):
                    suffix = ".svg"
        if suffix is None:
            continue

        log.info("favicon: using %s for %s", url, base)
        return data, _MIME_BY_SUFFIX[suffix]
    return None


def _service_endpoint(app_key: str) -> tuple[str, str, int] | None:
    """Where to fetch ``app_key``'s favicon from: (scheme, host, port)."""
    snap = _snapshot()
    host = snap.get("probe_target")
    if not host:
        return None
    for item in snap["apps"]:
        if item.key == app_key and item.lan_port:
            return item.scheme, host, item.lan_port
    return None


@app.route("/icon/<slug>")
def icon(slug: str) -> Response:
    """Serve a service icon: the icon set, then the service's own favicon, then a tile.

    ``slug`` is validated against a strict pattern before being used as a
    filename or interpolated into an upstream URL -- it comes from image names
    and a hand-edited YAML file, so it is not trusted as a path. The optional
    ``?app=`` parameter names the container to ask for a favicon, and is only
    ever compared against the known app list, never used to build a path.
    """
    if not _SLUG_RE.match(slug) or ".." in slug:
        return _letter_tile("?")

    ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = _cached_icon(slug)
    if cached == "miss":
        return _letter_tile(slug[0])
    if isinstance(cached, tuple):
        return _serve_icon(*cached)

    found = _fetch_from_icon_set(slug)

    if not found and FAVICON_FALLBACK:
        endpoint = _service_endpoint(request.args.get("app", ""))
        if endpoint:
            found = _fetch_favicon(*endpoint)

    if found:
        data, mime = found
        suffix = _SUFFIX_BY_MIME.get(mime, ".webp")
        (ICON_CACHE_DIR / f"{slug}{suffix}").write_bytes(data)
        return _serve_icon(data, mime)

    # Remember the miss so a name with no icon anywhere is not looked up on every
    # page load. The marker expires (ICON_MISS_TTL); delete it to retry sooner.
    (ICON_CACHE_DIR / f"{slug}{_MISS_SUFFIX}").write_bytes(b"")
    return _letter_tile(slug[0])


def _serve_icon(data: bytes, mime: str) -> Response:
    return Response(data, mimetype=mime,
                    headers={"Cache-Control": "public, max-age=604800"})


def _letter_tile(letter: str) -> Response:
    """Fallback icon: the service's initial on a neutral tile."""
    safe = (letter or "?").upper().replace("&", "").replace("<", "")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect width="64" height="64" rx="14" fill="#2a3550"/>'
        f'<text x="32" y="43" font-family="system-ui,sans-serif" font-size="32" '
        f'font-weight="600" fill="#8fa6d8" text-anchor="middle">{safe}</text></svg>'
    )
    return Response(svg, mimetype="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


# Started at import so it runs under gunicorn as well as `flask run`.
threading.Thread(target=_refresh_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8500")))
