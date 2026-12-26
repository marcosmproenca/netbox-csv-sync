from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REQUIRED_COLUMNS = ("name", "site", "role", "device_type", "ip")
VALID_STATUSES = frozenset(
    {
        "offline",
        "active",
        "planned",
        "staged",
        "failed",
        "inventory",
        "decommissioning",
    }
)
# YAML 1.1/1.2 scalars that parsers may coerce to booleans or null if unquoted.
YAML_RESERVED = frozenset(
    {"y", "yes", "n", "no", "true", "false", "on", "off", "null", "~"}
)
_PLAIN_SAFE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._/-]*$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_NON_GROUP_CHARS_RE = re.compile(r"[^A-Za-z0-9_]+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class Device:
    line_no: int
    name: str
    site: str
    role: str
    device_type: str
    ip_interface: str
    ip_address: str
    group: str
    status: str
    tags: tuple[str, ...]


@dataclass(frozen=True)
class RowError:
    line_no: int
    name: str
    reason: str


@dataclass(frozen=True)
class LoadResult:
    devices: list[Device]
    errors: list[RowError]


@dataclass(frozen=True)
class SyncAction:
    device: Device
    action: str
    detail: str = ""


class NetBoxAPIError(RuntimeError):
    """Raised when a NetBox API request fails or returns an invalid response."""


def sanitize_group_name(raw: str) -> str:
    # Ansible warns on group names containing hyphens or other non-identifier chars.
    cleaned = _NON_GROUP_CHARS_RE.sub("_", raw.strip()).strip("_")
    if not cleaned:
        return "ungrouped"
    if cleaned[0].isdigit():
        return f"_{cleaned}"
    return cleaned


def slugify(value: str) -> str:
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-")


def _escape_double_quoted(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return f'"{"".join(out)}"'


def yaml_scalar(value: str) -> str:
    if _PLAIN_SAFE_RE.match(value) and value.lower() not in YAML_RESERVED:
        return value
    return _escape_double_quoted(value)


def yaml_key(value: str) -> str:
    if _SAFE_KEY_RE.match(value) and value.lower() not in YAML_RESERVED:
        return value
    return _escape_double_quoted(value)


def _parse_tags(raw: str) -> tuple[str, ...]:
    seen: set[str] = set()
    tags: list[str] = []
    for part in raw.split(";"):
        tag = part.strip()
        if tag and tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tuple(tags)


def load_devices(csv_path: Path) -> LoadResult:
    devices: list[Device] = []
    errors: list[RowError] = []
    seen_names: dict[str, int] = {}
    seen_ips: dict[str, int] = {}

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("CSV file is empty or missing a header row")
        reader.fieldnames = [field.strip() for field in reader.fieldnames]

        missing_cols = [col for col in REQUIRED_COLUMNS if col not in reader.fieldnames]
        if missing_cols:
            raise ValueError(f"missing required CSV columns: {', '.join(missing_cols)}")

        for line_no, raw_row in enumerate(reader, start=2):
            cleaned = {
                key: (value or "").strip()
                for key, value in raw_row.items()
                if key is not None
            }
            if all(value == "" for value in cleaned.values()):
                continue

            name = cleaned.get("name", "")
            missing_fields = [col for col in REQUIRED_COLUMNS if not cleaned.get(col)]
            if missing_fields:
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name or "(unnamed)",
                        reason=f"missing required fields: {', '.join(missing_fields)}",
                    )
                )
                continue

            raw_ip = cleaned["ip"]
            try:
                iface = ipaddress.ip_interface(raw_ip)
            except ValueError:
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name,
                        reason=f"invalid IPv4/CIDR '{raw_ip}'",
                    )
                )
                continue

            if not isinstance(iface, ipaddress.IPv4Interface):
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name,
                        reason=f"expected IPv4/CIDR, got '{raw_ip}'",
                    )
                )
                continue

            status = cleaned.get("status", "").lower() or "active"
            if status not in VALID_STATUSES:
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name,
                        reason=f"invalid status '{status}'",
                    )
                )
                continue

            name_key = name.lower()
            if name_key in seen_names:
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name,
                        reason=f"duplicate hostname (first seen on line {seen_names[name_key]})",
                    )
                )
                continue

            ip_address = str(iface.ip)
            if ip_address in seen_ips:
                errors.append(
                    RowError(
                        line_no=line_no,
                        name=name,
                        reason=f"duplicate IP '{ip_address}' (first seen on line {seen_ips[ip_address]})",
                    )
                )
                continue

            seen_names[name_key] = line_no
            seen_ips[ip_address] = line_no

            role = cleaned["role"]
            group = sanitize_group_name(cleaned.get("group") or role)
            devices.append(
                Device(
                    line_no=line_no,
                    name=name,
                    site=cleaned["site"],
                    role=role,
                    device_type=cleaned["device_type"],
                    ip_interface=str(iface),
                    ip_address=ip_address,
                    group=group,
                    status=status,
                    tags=_parse_tags(cleaned.get("tags", "")),
                )
            )

    return LoadResult(devices=devices, errors=errors)


def group_devices(devices: list[Device]) -> dict[str, list[Device]]:
    grouped: dict[str, list[Device]] = {}
    for device in devices:
        grouped.setdefault(device.group, []).append(device)
    for host_list in grouped.values():
        host_list.sort(key=lambda item: item.name)
    return dict(sorted(grouped.items()))


def render_ansible_yaml(devices: list[Device]) -> str:
    grouped = group_devices(devices)
    lines = ["all:", "  children:"]
    if not grouped:
        lines[-1] = "  children: {}"
        return "\n".join(lines) + "\n"

    for group_name, hosts in grouped.items():
        lines.append(f"    {yaml_key(group_name)}:")
        lines.append("      hosts:")
        for device in hosts:
            lines.append(f"        {yaml_key(device.name)}:")
            lines.append(f"          ansible_host: {yaml_scalar(device.ip_address)}")
            lines.append(f"          ip_cidr: {yaml_scalar(device.ip_interface)}")
            lines.append(f"          site: {yaml_scalar(device.site)}")
            lines.append(f"          role: {yaml_scalar(device.role)}")
            lines.append(f"          device_type: {yaml_scalar(device.device_type)}")
            lines.append(f"          status: {yaml_scalar(device.status)}")
            if device.tags:
                lines.append("          tags:")
                for tag in device.tags:
                    lines.append(f"            - {yaml_scalar(tag)}")
            else:
                lines.append("          tags: []")

    return "\n".join(lines) + "\n"


class NetBoxClient:
    def __init__(self, base_url: str, token: str, timeout: float = 10.0) -> None:
        normalized = base_url.rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ValueError("NetBox URL must start with http:// or https://")
        self.base_url = normalized
        self.token = token
        self.timeout = timeout
        self._id_cache: dict[tuple[str, str], int] = {}

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
    ) -> dict[str, object]:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Token {self.token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            if len(detail) > 300:
                detail = detail[:300] + "..."
            raise NetBoxAPIError(f"HTTP {exc.code} on {method} {path}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NetBoxAPIError(f"request failed on {method} {path}: {exc}") from exc

        try:
            parsed = json.loads(body)
        except json.JSONDecodeError as exc:
            raise NetBoxAPIError(f"invalid JSON response from {method} {path}") from exc

        if not isinstance(parsed, dict):
            raise NetBoxAPIError(f"unexpected response shape from {method} {path}")
        return parsed

    def get_device(self, name: str) -> dict[str, object] | None:
        query = urllib.parse.urlencode({"name": name})
        data = self._request("GET", f"/api/dcim/devices/?{query}")
        results = data.get("results", [])
        if not isinstance(results, list):
            raise NetBoxAPIError("unexpected 'results' field in devices response")
        for item in results:
            if isinstance(item, dict) and item.get("name") == name:
                return item
        return None

    def _lookup_id(
        self,
        endpoint: str,
        value: str,
        lookups: tuple[tuple[str, str], ...],
        label: str,
    ) -> int:
        cache_key = (endpoint, value)
        if cache_key in self._id_cache:
            return self._id_cache[cache_key]

        for field, query_value in lookups:
            if not query_value:
                continue
            query = urllib.parse.urlencode({field: query_value})
            data = self._request("GET", f"{endpoint}?{query}")
            results = data.get("results", [])
            if isinstance(results, list) and results:
                obj_id = results[0].get("id")
                if isinstance(obj_id, int):
                    self._id_cache[cache_key] = obj_id
                    return obj_id

        raise NetBoxAPIError(f"{label} '{value}' not found in NetBox")

    def create_device(self, device: Device) -> dict[str, object]:
        site_id = self._lookup_id(
            "/api/dcim/sites/",
            device.site,
            (("slug", slugify(device.site)), ("name", device.site)),
            "site",
        )
        role_id = self._lookup_id(
            "/api/dcim/device-roles/",
            device.role,
            (("slug", slugify(device.role)), ("name", device.role)),
            "role",
        )
        device_type_id = self._lookup_id(
            "/api/dcim/device-types/",
            device.device_type,
            (("model", device.device_type), ("slug", slugify(device.device_type))),
            "device type",
        )
        payload: dict[str, object] = {
            "name": device.name,
            "site": site_id,
            "role": role_id,
            "device_type": device_type_id,
            "status": device.status,
        }
        return self._request("POST", "/api/dcim/devices/", payload=payload)


def sync_devices(
    devices: list[Device],
    client: NetBoxClient,
    *,
    apply: bool,
) -> list[SyncAction]:
    actions: list[SyncAction] = []
    for device in devices:
        try:
            existing = client.get_device(device.name)
            if existing is not None:
                actions.append(
                    SyncAction(device, "already exists", f"id={existing.get('id')}")
                )
            elif apply:
                created = client.create_device(device)
                actions.append(
                    SyncAction(device, "created", f"id={created.get('id')}")
                )
            else:
                actions.append(SyncAction(device, "would create"))
        except NetBoxAPIError as exc:
            actions.append(SyncAction(device, "error", str(exc)))
    return actions


def print_summary(csv_path: Path, result: LoadResult) -> None:
    print(f"CSV: {csv_path}")
    print(f"Valid rows: {len(result.devices)}")
    print(f"Skipped/error rows: {len(result.errors)}")

    if result.devices:
        print("\nGroups:")
        for group_name, hosts in group_devices(result.devices).items():
            names = ", ".join(host.name for host in hosts)
            print(f"  {group_name} ({len(hosts)}): {names}")

    if result.errors:
        print("\nErrors:")
        for err in result.errors:
            print(f"  line {err.line_no} ({err.name}): {err.reason}")


def print_actions(title: str, actions: list[SyncAction]) -> None:
    print(f"\n{title}:")
    for item in actions:
        line = (
            f"  {item.action:<14} {item.device.name:<16} "
            f"{item.device.ip_interface:<18} site={item.device.site} "
            f"role={item.device.role} group={item.device.group}"
        )
        if item.detail:
            line += f" ({item.detail})"
        print(line)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate a device CSV, export Ansible YAML inventory, and optionally sync devices to NetBox."
    )
    parser.add_argument("csv_file", help="Path to the input CSV file.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print the planned actions without creating devices (default).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Create missing devices in NetBox via the REST API.",
    )
    parser.add_argument(
        "--netbox-url",
        help="NetBox base URL (e.g. https://netbox.example.com). Required with --apply.",
    )
    parser.add_argument(
        "--ansible-out",
        help="Write an Ansible YAML inventory file to this path.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="HTTP timeout in seconds for NetBox API calls (default: 10).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.apply and args.dry_run:
        print("error: --apply and --dry-run cannot be used together", file=sys.stderr)
        return 1

    if args.apply and not args.netbox_url:
        print("error: --netbox-url is required with --apply", file=sys.stderr)
        return 1

    token = os.environ.get("NETBOX_TOKEN", "").strip()
    if args.netbox_url and not token:
        print("error: NETBOX_TOKEN environment variable is required when --netbox-url is set", file=sys.stderr)
        return 1

    csv_path = Path(args.csv_file)
    try:
        result = load_devices(csv_path)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print_summary(csv_path, result)

    if result.errors:
        if args.apply or args.ansible_out:
            print("\nAborted export/apply because validation errors were found.", file=sys.stderr)
        return 1

    if args.ansible_out:
        out_path = Path(args.ansible_out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(render_ansible_yaml(result.devices), encoding="utf-8")
        except OSError as exc:
            print(f"error: could not write Ansible inventory '{out_path}': {exc}", file=sys.stderr)
            return 1
        print(f"\nWrote Ansible inventory: {out_path}")

    if args.netbox_url:
        try:
            client = NetBoxClient(args.netbox_url, token, timeout=args.timeout)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        title = "NetBox apply" if args.apply else "NetBox dry-run"
        actions = sync_devices(result.devices, client, apply=args.apply)
        print_actions(title, actions)
        if any(item.action == "error" for item in actions):
            return 1
    else:
        offline_actions = [SyncAction(device, "would create") for device in result.devices]
        print_actions("Plan (dry-run)", offline_actions)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
