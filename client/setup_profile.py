"""Local enrollment for personal channels. Never persist or print the QR image."""
import argparse
import hmac
import re
import sys

import boto3
import pyotp


def prompt(uri):
    import tkinter as tk
    from tkinter import simpledialog
    import qrcode

    qr = qrcode.QRCode(box_size=5, border=4)
    qr.add_data(uri)
    matrix = qr.get_matrix()
    root = tk.Tk()
    try:
        root.title("Agent Channel · Scan privately")
        size = len(matrix) * 5
        view = tk.Canvas(root, width=size, height=size, bg="white")
        view.pack()
        for y, line in enumerate(matrix):
            for x, dark in enumerate(line):
                if dark:
                    view.create_rectangle(x*5, y*5, x*5+5, y*5+5, fill="black", width=0)
        root.update()
        return simpledialog.askstring("Confirm", "Scan with Authenticator, then enter 6 digits",
                                      show="*", parent=root)
    finally:
        root.destroy()


def enroll(session, stack, ask=prompt):
    info = session.client("cloudformation").describe_stacks(StackName=stack)["Stacks"][0]
    params = {p["ParameterKey"]: p["ParameterValue"] for p in info["Parameters"]}
    if params.get("AuthMode") != "Legacy" or info["StackName"] != stack:
        raise ValueError("Expected a personal Legacy stack")
    ssm = session.client("ssm")
    name = f"/{stack}/auth/profile-totp"
    try:
        ssm.get_parameter(Name=name, WithDecryption=False)
    except ssm.exceptions.ParameterNotFound:
        pass
    else:
        raise ValueError("Already enrolled")
    secret = pyotp.random_base32()
    otp = pyotp.TOTP(secret)
    code = ask(otp.provisioning_uri(name=stack, issuer_name="Agent Channel"))
    if not re.fullmatch("[0-9]{6}", code or "") or not hmac.compare_digest(code, otp.now()):
        raise ValueError("Code not verified")
    ssm.put_parameter(Name=name, Type="SecureString", Value=secret, Overwrite=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stack", default="agent-channel")
    parser.add_argument("--profile")
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    try:
        enroll(boto3.Session(profile_name=args.profile, region_name=args.region), args.stack)
    except Exception as error:
        sys.exit(f"Enrollment not confirmed ({type(error).__name__}). Check stack, code and existing parameter.")
    print("Authenticator confirmed. Deploy with AuthMode=Legacy ProfileAccess=OneHour.")


if __name__ == "__main__":
    main()
