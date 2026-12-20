"""Exercise local authenticator enrollment against a simulated personal stack."""
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import pyotp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import setup_profile


class Setup(unittest.TestCase):
    def test_enrollment(self):
        from botocore.exceptions import ClientError

        session = MagicMock()
        client = session.client.return_value
        client.describe_stacks.return_value = {"Stacks": [
            {"StackName": "example", "Parameters": [{"ParameterKey": "AuthMode", "ParameterValue": "Legacy"}]}
        ]}
        client.exceptions.ParameterNotFound = ClientError
        client.get_parameter.side_effect = ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
        with self.assertRaises(ValueError):
            setup_profile.enroll(session, "example", lambda uri: None)
        client.put_parameter.assert_not_called()
        setup_profile.enroll(session, "example", lambda uri: pyotp.parse_uri(uri).now())
        saved = client.put_parameter.call_args.kwargs
        self.assertEqual(saved["Type"], "SecureString")
        self.assertEqual(saved["Name"], "/example/auth/profile-totp")
        self.assertFalse(saved["Overwrite"])
        client.get_parameter.side_effect = None
        with self.assertRaises(ValueError):
            setup_profile.enroll(session, "example", lambda uri: self.fail("must not replace a seed"))
        client.put_parameter.assert_called_once()
