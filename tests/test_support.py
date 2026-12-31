from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from openvpn_addon.main import build_parser
from openvpn_addon.support import support_report


class SupportTests(unittest.TestCase):
    def setUp(self):
        self.status = {
            "summary": {"public_address": "private.example:1194", "protocol": "udp", "lan_access": True},
            "health": {"status": "warn", "checks": [
                {"name": "crl", "status": "warn", "detail": "private.example"},
                {"name": "crl", "status": "ok"},
                {"name": "unknown-private-check", "status": "error"},
            ]},
            "clients": [{"name": "private-client", "online": True, "real_address": "198.51.100.9"},
                        {"name": "private-revoked", "status": "revoked"}],
            "routes": ["192.0.2.0/24"],
            "warnings": ["private warning"],
            "networking": {"ip_forward": True, "out_interface": "private-iface"},
            "crl": {"days_remaining": 2},
            "new_field": "private data",
        }

    def test_allowlist_filters_log_details_names_paths_and_future_fields(self):
        report = support_report(self.status, {"openvpn_running": False, "openvpn_restarts": 7,
                                              "log_tail": ["private log /data/secret"]})
        self.assertEqual(report["checks"], {"crl": "warn"})
        self.assertEqual(report["clients"], {"total": 2, "online": 1, "revoked": 1})
        self.assertEqual(report["network"]["pushed_routes"], 1)
        self.assertEqual(report["runtime"], {"running": False, "has_restarted": True})
        self.assertEqual(len(report["next_steps"]), 2)
        self.assertNotRegex(json.dumps(report), r"private|198\.51|192\.0|/data|1194")

    def test_documented_example_matches_the_current_cli_schema(self):
        guide = Path(__file__).resolve().parents[1] / "addon" / "SUPPORT.md"
        sample = guide.read_text(encoding="utf-8").split("```json\n", 1)[1].split("\n```", 1)[0]
        self.assertEqual(json.loads(sample), support_report(self.status))

    def test_unknown_values_cannot_smuggle_strings(self):
        self.status["health"] = {"status": "secret", "checks": [{"name": "crl", "status": ["secret"]}]}
        self.status["summary"] = {"protocol": {"secret": True}, "nat_enabled": "secret"}
        self.status["crl"] = {"days_remaining": False}
        report = support_report(self.status, {"openvpn_running": "secret", "openvpn_restarts": "secret"})
        self.assertNotIn("secret", json.dumps(report))
        self.assertEqual(report["health"], "unknown")
        self.assertEqual(report["checks"]["crl"], "unknown")
        self.assertIsNone(report["network"]["nat"])
        self.assertIsNone(report["runtime"]["running"])
        self.assertEqual(report["crl"], "unknown")

    def test_crl_window_matches_health_thresholds(self):
        for days, expected in [(-1, "expired"), (0, "expired"), (89, "due_soon"),
                               (90, "current"), (None, "unknown")]:
            self.assertEqual(support_report({"crl": {"days_remaining": days}})["crl"], expected)

    def test_cli_reads_only_and_never_includes_errors(self):
        args = build_parser().parse_args(["support-report"])
        with patch("openvpn_addon.main.load_and_validate"), patch("openvpn_addon.main.collect_status",
                return_value=self.status), patch("openvpn_addon.main.ensure_dirs") as write, redirect_stdout(StringIO()) as out:
            self.assertEqual(args.func(args), 0)
            self.assertEqual(json.loads(out.getvalue()), support_report(self.status))
            write.assert_not_called()
        with patch("openvpn_addon.main.load_and_validate", side_effect=ValueError("private.example")), \
                redirect_stderr(StringIO()) as error, redirect_stdout(StringIO()) as out:
            self.assertEqual(args.func(args), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private", error.getvalue())
