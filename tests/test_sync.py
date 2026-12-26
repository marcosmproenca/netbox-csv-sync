from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import sync

SAMPLE_CSV = Path(__file__).resolve().parent.parent / "samples" / "devices.csv"


def _write_csv(directory: Path, content: str, *, encoding: str = "utf-8", name: str = "devices.csv") -> Path:
    path = directory / name
    path.write_text(content, encoding=encoding)
    return path


class TestCsvParsingAndValidation(unittest.TestCase):
    def test_sample_csv_loads_cleanly(self) -> None:
        result = sync.load_devices(SAMPLE_CSV)
        self.assertEqual(len(result.devices), 8)
        self.assertEqual(result.errors, [])

        by_name = {d.name: d for d in result.devices}
        self.assertEqual(by_name["sw-core-01"].ip_address, "10.20.1.1")
        self.assertEqual(by_name["sw-core-01"].ip_interface, "10.20.1.1/24")
        self.assertEqual(by_name["sw-core-01"].tags, ("core", "prod"))
        # Empty group falls back to role with hyphens normalized for Ansible.
        self.assertEqual(by_name["srv-db-01"].group, "db_server")
        self.assertEqual(by_name["srv-lab-01"].status, "planned")

    def test_utf8_bom_whitespace_and_blank_rows(self) -> None:
        csv_text = (
            "name, site, role, device_type, ip, group, status, tags\n"
            "\n"
            "  sw-01 , dc-1 , switch , model-a , 10.0.0.1/24 , , , edge ; core ; edge \n"
            "   ,   ,   ,   ,   ,   ,   ,   \n"
            "sw-02,dc-1,switch,model-a,10.0.0.2,core,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text, encoding="utf-8-sig")
            result = sync.load_devices(path)

        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.devices), 2)
        self.assertEqual(result.devices[0].name, "sw-01")
        self.assertEqual(result.devices[0].group, "switch")
        self.assertEqual(result.devices[0].status, "active")
        self.assertEqual(result.devices[0].tags, ("edge", "core"))
        self.assertEqual(result.devices[1].ip_address, "10.0.0.2")
        self.assertEqual(result.devices[1].ip_interface, "10.0.0.2/32")

    def test_invalid_ip_rejected(self) -> None:
        csv_text = (
            "name,site,role,device_type,ip,group,status,tags\n"
            "sw-bad,dc-1,switch,model-a,10.20.1.999/24,net,active,\n"
            "sw-v6,dc-1,switch,model-a,2001:db8::1/64,net,active,\n"
            "sw-ok,dc-1,switch,model-a,10.20.1.5/24,net,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text)
            result = sync.load_devices(path)

        self.assertEqual([d.name for d in result.devices], ["sw-ok"])
        self.assertEqual(len(result.errors), 2)
        self.assertIn("invalid IPv4/CIDR", result.errors[0].reason)
        self.assertIn("expected IPv4/CIDR", result.errors[1].reason)

    def test_duplicate_hostname_and_ip_detected(self) -> None:
        csv_text = (
            "name,site,role,device_type,ip,group,status,tags\n"
            "sw-01,dc-1,switch,model-a,10.20.1.10/24,net,active,\n"
            "SW-01,dc-1,switch,model-a,10.20.1.11/24,net,active,\n"
            "sw-02,dc-1,switch,model-a,10.20.1.10/32,net,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text)
            result = sync.load_devices(path)

        self.assertEqual([d.name for d in result.devices], ["sw-01"])
        self.assertEqual(len(result.errors), 2)
        self.assertIn("duplicate hostname", result.errors[0].reason)
        self.assertIn("duplicate IP '10.20.1.10'", result.errors[1].reason)

    def test_missing_required_fields_and_bad_status(self) -> None:
        csv_text = (
            "name,site,role,device_type,ip,group,status,tags\n"
            "sw-01,,switch,model-a,10.20.1.10/24,net,active,\n"
            "sw-02,dc-1,switch,model-a,10.20.1.11/24,net,unknown,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text)
            result = sync.load_devices(path)

        self.assertEqual(result.devices, [])
        self.assertEqual(len(result.errors), 2)
        self.assertIn("missing required fields: site", result.errors[0].reason)
        self.assertIn("invalid status 'unknown'", result.errors[1].reason)


class TestAnsibleExport(unittest.TestCase):
    def test_yaml_export_grouping_and_escaping(self) -> None:
        csv_text = (
            "name,site,role,device_type,ip,group,status,tags\n"
            'srv-01,dc:1,app-server,"poweredge ""r650""",10.20.10.5/24,,active,yes;prod\n'
            "sw-01,dc-1,switch,model-a,10.20.1.1/24,network-core,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text)
            result = sync.load_devices(path)

        yaml_text = sync.render_ansible_yaml(result.devices)
        self.assertIn("    app_server:\n", yaml_text)
        self.assertIn("    network_core:\n", yaml_text)
        self.assertIn('          ansible_host: "10.20.10.5"\n', yaml_text)
        self.assertIn('          ip_cidr: "10.20.10.5/24"\n', yaml_text)
        self.assertIn('          site: "dc:1"\n', yaml_text)
        self.assertIn('          device_type: "poweredge \\"r650\\""\n', yaml_text)
        self.assertIn('            - "yes"\n', yaml_text)
        self.assertIn("            - prod\n", yaml_text)
        self.assertIn("          tags: []\n", yaml_text)


class TestCliAndNetBox(unittest.TestCase):
    def test_dry_run_exit_codes(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = sync.main([str(SAMPLE_CSV)])
        self.assertEqual(code, 0)
        self.assertIn("Valid rows: 8", out.getvalue())
        self.assertIn("would create", out.getvalue())

        bad_csv = (
            "name,site,role,device_type,ip,group,status,tags\n"
            "sw-bad,dc-1,switch,model-a,not-an-ip,net,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), bad_csv)
            out = io.StringIO()
            with redirect_stdout(out):
                code = sync.main([str(path), "--dry-run"])
        self.assertEqual(code, 1)
        self.assertIn("Skipped/error rows: 1", out.getvalue())

    def test_ansible_out_cli_writes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "nested" / "inventory.yml"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = sync.main([str(SAMPLE_CSV), "--ansible-out", str(out_file)])
            self.assertEqual(code, 0)
            self.assertTrue(out_file.is_file())
            content = out_file.read_text(encoding="utf-8")
            self.assertIn("sw-core-01:", content)
            self.assertIn('ansible_host: "10.20.1.1"', content)

    def test_apply_requires_netbox_url_and_token(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = sync.main([str(SAMPLE_CSV), "--apply"])
        self.assertEqual(code, 1)
        self.assertIn("--netbox-url is required", err.getvalue())

        err = io.StringIO()
        with patch.dict(os.environ, {"NETBOX_TOKEN": ""}, clear=False):
            with redirect_stderr(err):
                code = sync.main(
                    [str(SAMPLE_CSV), "--apply", "--netbox-url", "https://netbox.example.com"]
                )
        self.assertEqual(code, 1)
        self.assertIn("NETBOX_TOKEN", err.getvalue())

    def test_netbox_sync_reports_existing_and_created(self) -> None:
        csv_text = (
            "name,site,role,device_type,ip,group,status,tags\n"
            "sw-01,dc-1,switch,model-a,10.20.1.1/24,net,active,\n"
            "sw-02,dc-1,switch,model-a,10.20.1.2/24,net,active,\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_csv(Path(tmp), csv_text)
            devices = sync.load_devices(path).devices

        client = sync.NetBoxClient("https://netbox.example.com", "fake-token")

        def fake_request(method: str, req_path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            if method == "GET" and "name=sw-01" in req_path:
                return {"results": [{"id": 10, "name": "sw-01"}]}
            if method == "GET" and "name=sw-02" in req_path:
                return {"results": []}
            if method == "GET" and req_path.startswith("/api/dcim/sites/"):
                return {"results": [{"id": 1}]}
            if method == "GET" and req_path.startswith("/api/dcim/device-roles/"):
                return {"results": [{"id": 2}]}
            if method == "GET" and req_path.startswith("/api/dcim/device-types/"):
                return {"results": [{"id": 3}]}
            if method == "POST" and req_path == "/api/dcim/devices/":
                assert payload is not None
                return {"id": 11, "name": payload["name"]}
            raise AssertionError(f"unexpected request: {method} {req_path}")

        with patch.object(client, "_request", side_effect=fake_request):
            actions = sync.sync_devices(devices, client, apply=True)

        self.assertEqual([(a.device.name, a.action) for a in actions], [
            ("sw-01", "already exists"),
            ("sw-02", "created"),
        ])

    def test_netbox_http_error_returns_error_action(self) -> None:
        devices = sync.load_devices(SAMPLE_CSV).devices[:1]
        client = sync.NetBoxClient("https://netbox.example.com", "fake-token")
        http_err = urllib.error.HTTPError(
            url="https://netbox.example.com/api/dcim/devices/?name=sw-core-01",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(json.dumps({"detail": "Invalid token"}).encode("utf-8")),
        )
        with patch("urllib.request.urlopen", side_effect=http_err):
            actions = sync.sync_devices(devices, client, apply=False)

        self.assertEqual(actions[0].action, "error")
        self.assertIn("HTTP 403", actions[0].detail)


if __name__ == "__main__":
    unittest.main()
