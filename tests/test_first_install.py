import base64
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
from first_install import prepare


class FirstInstall(unittest.TestCase):
    @patch("first_install.subprocess.run")
    def test_existing_or_unverified_stack_stops(self, call):
        for code, error in [(0, ""), (1, "AccessDenied"), (255, "connection failure")]:
            call.return_value = subprocess.CompletedProcess([], code, stderr=error)
            with self.assertRaises(SystemExit):
                prepare("us-east-1", ["alpha"])

    @patch("first_install.subprocess.run")
    def test_credential_scopes(self, call):
        call.return_value = subprocess.CompletedProcess(
            [], 254, stderr="ValidationError: Stack with id agent-channel does not exist"
        )
        for invalid in ([], ["Alpha", "alpha"], ["invalid/name"]):
            with self.assertRaises(SystemExit):
                prepare("us-east-1", invalid)
        encoded, admin_hash, admin, *pairs = prepare("us-east-1", ["alpha", "beta"])
        self.assertEqual(admin_hash, hashlib.sha256(admin.encode()).hexdigest())
        hashes = json.loads(base64.b64decode(encoded))
        secrets = {admin}
        for pair in pairs:
            label, value = pair.split("=")
            scope, name = label.split(":")
            self.assertEqual(hashes[scope][name], hashlib.sha256(value.encode()).hexdigest())
            secrets.add(value)
        self.assertEqual(len(secrets), 5)
