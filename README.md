# netbox-csv-sync

Small Python CLI that validates a CSV list of network and server devices, exports an Ansible YAML inventory, and optionally creates missing devices in NetBox via the REST API.

## CSV format

Expected header:

```csv
name,site,role,device_type,ip,group,status,tags
```

- Required: `name`, `site`, `role`, `device_type`, `ip` (IPv4 or IPv4/CIDR).
- Optional: `group` (defaults to `role`, normalized for Ansible), `status` (defaults to `active`; must be a valid NetBox device status), `tags` (semicolon-separated).
- Handles UTF-8 with BOM, trims surrounding whitespace, skips blank rows, and rejects duplicate hostnames or IP addresses.

See `samples/devices.csv` for an example file.

## Usage

Dry-run validation (default):

```bash
python sync.py samples/devices.csv --dry-run
```

Export an Ansible YAML inventory:

```bash
python sync.py samples/devices.csv --ansible-out inventory.yml
```

Check existing devices or create missing ones in NetBox:

```bash
export NETBOX_TOKEN="your-api-token"
python sync.py samples/devices.csv --dry-run --netbox-url https://netbox.example.com
python sync.py samples/devices.csv --apply --netbox-url https://netbox.example.com
```

Exit code is `0` on a clean run and `1` when validation, file, or API errors occur. If validation errors are found, `--ansible-out` and `--apply` are skipped.

## Example output

```text
CSV: samples/devices.csv
Valid rows: 8
Skipped/error rows: 0

Groups:
  app_servers (1): srv-app-01
  db_server (1): srv-db-01
  lab (1): srv-lab-01
  network_access (1): sw-access-01
  network_core (2): sw-core-01, sw-core-02
  network_edge (2): fw-edge-01, rtr-wan-01

Plan (dry-run):
  would create   sw-core-01       10.20.1.1/24       site=dc-sp1 role=core-switch group=network_core
  would create   sw-core-02       10.20.1.2/24       site=dc-sp1 role=core-switch group=network_core
  ...
```

## Requirements

- Python 3.10 or newer (standard library only).

## Limitations

- Referenced `site`, `role`, and `device_type` objects must already exist in NetBox before running `--apply`.
- Existing devices are reported as `already exists` and are not updated.
- IPv4 only; IPv6 addresses are currently rejected during validation.
- Primary IP assignment and NetBox tag attachment are not performed by `--apply` (`ip_cidr` and `tags` are included in `--ansible-out`).
