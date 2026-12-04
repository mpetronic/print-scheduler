#!/usr/bin/env python3
"""Interactive one-time setup for print-scheduler.

  --aws      [--email ADDRESS] Create (or reuse) an SNS topic, subscribe your email, create a
             publish-only IAM user, store its key in its own AWS CLI profile
             (mode 600), update config.ini, optionally send a test notification.
  --systemd  Install and enable the weekly systemd user timer (and linger).
Both can be given together; each is safe to re-run. Standard library plus the
`aws` and `systemctl` CLIs only. The secret key never appears on a command line.
"""
import argparse
import configparser
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.ini"
EXAMPLE = HERE / "config.ini.example"
CREDS = Path.home() / ".aws" / "credentials"
AWS_CONFIG = Path.home() / ".aws" / "config"
IAM_USER = "print-scheduler"
POLICY_NAME = "publish-one-topic"


def ask(prompt, default=None, validate=None):
    while True:
        raw = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
        val = raw or default or ""
        if not val:
            print("  A value is required.")
        elif validate and not validate(val):
            print("  That doesn't look right, try again.")
        else:
            return val


def yesno(prompt, default=True):
    d = "Y/n" if default else "y/N"
    raw = input(f"{prompt} [{d}]: ").strip().lower()
    return default if not raw else raw.startswith("y")


def run_cmd(cmd, **kw):
    """Run a command, first printing the exact command line (no secrets are ever in argv)."""
    print(f"    $ {shlex.join(cmd)}")
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kw)


def aws(admin_profile, region, *args, check=True):
    cmd = ["aws", "--profile", admin_profile, "--region", region, "--output", "json", *args]
    r = run_cmd(cmd)
    if check and r.returncode != 0:
        sys.exit(f"\nAWS command failed: aws {' '.join(args[:3])} ...\n{r.stderr.strip()}")
    return r


def aws_json(admin_profile, region, *args):
    out = aws(admin_profile, region, *args).stdout
    return json.loads(out) if out.strip() else {}


def write_profile(access_key, secret):
    """Write [print-scheduler] to ~/.aws/credentials and config with 600 perms."""
    CREDS.parent.mkdir(mode=0o700, exist_ok=True)
    for path, section, values in (
        (CREDS, "print-scheduler", {"aws_access_key_id": access_key,
                                    "aws_secret_access_key": secret}),
        (AWS_CONFIG, "profile print-scheduler", {"region": REGION}),
    ):
        cp = configparser.RawConfigParser()
        cp.read(path)
        cp[section] = values
        old_umask = os.umask(0o077)
        try:
            with open(path, "w") as f:
                cp.write(f)
        finally:
            os.umask(old_umask)
        path.chmod(0o600)


def update_config(topic_arn, region):
    if not CONFIG.exists():
        print(f"    (creating {CONFIG.name} from {EXAMPLE.name})")
        shutil.copy(EXAMPLE, CONFIG)
    text = CONFIG.read_text()
    for key, val in (("aws_profile", "print-scheduler"), ("region", region),
                     ("topic_arn", topic_arn)):
        text, n = re.subn(rf"(?m)^{key}\s*=.*$", f"{key} = {val}", text)
        if n != 1:
            sys.exit(f"Could not update '{key}' in {CONFIG}; edit it by hand.")
    CONFIG.write_text(text)


def valid_email(v):
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v))


def setup_aws(email=None):
    global REGION
    if not shutil.which("aws"):
        sys.exit("The aws CLI is not installed or not on PATH.")

    print("== print-scheduler AWS setup ==\n"
          "Nothing is created until you confirm the summary.\n")
    admin = ask("AWS CLI profile with admin rights to use for THIS setup only", "default")
    REGION = ask("AWS region for the SNS topic", "us-east-1",
                 lambda v: re.fullmatch(r"[a-z]{2}-[a-z]+-\d", v))
    if email:
        print(f"Email address to receive the notifications: {email} (from --email)")
    else:
        email = ask("Email address to receive the notifications", validate=valid_email)
    topic_name = ask("SNS topic name", "printer-keepalive",
                     lambda v: re.fullmatch(r"[A-Za-z0-9_-]{1,256}", v))

    ident = aws_json(admin, REGION, "sts", "get-caller-identity")
    account = ident["Account"]
    topic_arn = f"arn:aws:sns:{REGION}:{account}:{topic_name}"
    print(f"\nLogged in as: {ident['Arn']}\nAccount:      {account}")
    print(f"\nWill do:\n"
          f"  1. create/reuse SNS topic        {topic_arn}\n"
          f"  2. subscribe                     {email} (you click a confirm link)\n"
          f"  3. create/reuse IAM user         {IAM_USER} (no console access)\n"
          f"  4. attach policy                 sns:Publish on that one topic only\n"
          f"  5. create access key, save as    profile 'print-scheduler' in ~/.aws (mode 600)\n"
          f"  6. update                        {CONFIG.name}")
    if not yesno("\nProceed?", False):
        sys.exit("Aborted. Nothing was changed.")

    # 1. topic (create-topic is idempotent)
    aws(admin, REGION, "sns", "create-topic", "--name", topic_name)
    print("\n[1] topic ready")

    # 2. subscription
    subs = aws_json(admin, REGION, "sns", "list-subscriptions-by-topic",
                    "--topic-arn", topic_arn).get("Subscriptions", [])
    mine = [s for s in subs if s["Endpoint"].lower() == email.lower()]
    if mine and mine[0]["SubscriptionArn"] != "PendingConfirmation":
        print("[2] already subscribed and confirmed")
    else:
        if not mine:
            aws(admin, REGION, "sns", "subscribe", "--protocol", "email",
                "--topic-arn", topic_arn, "--notification-endpoint", email)
        print(f"[2] confirmation email sent to {email}.\n"
              "    Open it and click 'Confirm subscription' (check spam).")
        input("    Press Enter once you have clicked the link... ")
        for _ in range(6):
            subs = aws_json(admin, REGION, "sns", "list-subscriptions-by-topic",
                            "--topic-arn", topic_arn)["Subscriptions"]
            if any(s["Endpoint"].lower() == email.lower()
                   and s["SubscriptionArn"] != "PendingConfirmation" for s in subs):
                print("    confirmed")
                break
            time.sleep(5)
        else:
            print("    WARNING: still pending. Notifications won't arrive until you confirm.")

    # 3. IAM user
    if aws(admin, REGION, "iam", "get-user", "--user-name", IAM_USER, check=False).returncode == 0:
        print(f"[3] IAM user '{IAM_USER}' already exists, reusing it")
    else:
        aws(admin, REGION, "iam", "create-user", "--user-name", IAM_USER)
        print(f"[3] created IAM user '{IAM_USER}'")

    # 4. policy
    policy = {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": "sns:Publish", "Resource": topic_arn}]}
    aws(admin, REGION, "iam", "put-user-policy", "--user-name", IAM_USER,
        "--policy-name", POLICY_NAME, "--policy-document", json.dumps(policy))
    print("[4] publish-only policy attached")

    # 5. access key
    keys = aws_json(admin, REGION, "iam", "list-access-keys",
                    "--user-name", IAM_USER)["AccessKeyMetadata"]
    if keys:
        print(f"[5] user already has {len(keys)} access key(s). The secret of an existing key "
              "cannot be retrieved, so a new one is needed.")
        if not yesno("    Delete the existing key(s) and create a fresh one?", True):
            sys.exit("Stopped: no key available to save. Re-run when ready.")
        for k in keys:
            aws(admin, REGION, "iam", "delete-access-key", "--user-name", IAM_USER,
                "--access-key-id", k["AccessKeyId"])
    key = aws_json(admin, REGION, "iam", "create-access-key",
                   "--user-name", IAM_USER)["AccessKey"]
    print(f"    (writing key to {CREDS} and region to {AWS_CONFIG}, mode 600; secret not shown)")
    write_profile(key["AccessKeyId"], key["SecretAccessKey"])
    del key
    print("[5] key saved to profile 'print-scheduler' (files set to mode 600)")

    # 6. config
    print(f"    (editing aws_profile, region, topic_arn in {CONFIG})")
    update_config(topic_arn, REGION)
    print(f"[6] {CONFIG.name} updated")

    # optional end-to-end test using the NEW restricted profile
    if yesno("\nSend a test notification now using the new restricted profile?", True):
        print("    (a new key can take ~10 s to become active)")
        for attempt in range(6):
            time.sleep(10 if attempt == 0 else 8)
            r = run_cmd(
                ["aws", "--profile", "print-scheduler", "--region", REGION, "sns", "publish",
                 "--topic-arn", topic_arn, "--subject", "print-scheduler setup test",
                 "--message", "If you can read this, notifications work."])
            if r.returncode == 0:
                print(f"    sent. Check {email}.")
                break
        else:
            print(f"    failed: {r.stderr.strip()}\n    Try again in a minute.")

    print("\nAWS setup complete.")


def setup_systemd():
    UNIT_DIR = Path.home() / ".config" / "systemd" / "user"
    src = HERE / "systemd"
    timer_src, service_src = src / "print-scheduler.timer", src / "print-scheduler.service"
    if not (timer_src.exists() and service_src.exists()):
        sys.exit(f"Unit templates missing in {src}")
    if not shutil.which("systemctl"):
        sys.exit("systemctl not found; this system does not use systemd.")
    sched = re.search(r"(?m)^OnCalendar=(.*)$", timer_src.read_text()).group(1)
    exec_line = f"ExecStart={sys.executable} -I {HERE / 'print_scheduler.py'}"

    print("== print-scheduler systemd setup ==")
    print(f"  Schedule:   {sched} (catches up after the PC was off)\n"
          f"  Command:    {exec_line[len('ExecStart='):]}\n"
          f"  Install to: {UNIT_DIR}\n"
          f"  Also:       loginctl enable-linger {os.environ.get('USER', '')} "
          f"(run while logged out)")
    if not CONFIG.exists() or "ACCOUNT_ID" in CONFIG.read_text():
        print("\n  WARNING: config.ini still has the placeholder topic ARN. "
              "Run `configure.py --aws` first, or notifications will fail.")
    if not yesno("\nInstall and enable the weekly timer?", False):
        sys.exit("Aborted. Nothing was changed.")

    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"    (writing {UNIT_DIR / 'print-scheduler.service'})\n"
          f"    $ cp {timer_src} {UNIT_DIR / 'print-scheduler.timer'}")
    service = re.sub(r"(?m)^ExecStart=.*$", lambda m: exec_line, service_src.read_text())
    (UNIT_DIR / "print-scheduler.service").write_text(service)
    shutil.copy(timer_src, UNIT_DIR / "print-scheduler.timer")
    for cmd in (["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", "print-scheduler.timer"],
                ["loginctl", "enable-linger", os.environ.get("USER", "")]):
        r = run_cmd(cmd)
        if r.returncode != 0:
            sys.exit(f"Failed: {' '.join(cmd)}\n{r.stderr.strip()}")
    print(run_cmd(["systemctl", "--user", "list-timers", "print-scheduler.timer"]).stdout)
    print("systemd setup complete.")


def main():
    ap = argparse.ArgumentParser(description="print-scheduler one-time setup")
    ap.add_argument("--aws", action="store_true", help="set up SNS topic, IAM user and profile")
    ap.add_argument("--systemd", action="store_true", help="install the weekly systemd timer")
    ap.add_argument("--email", metavar="ADDRESS",
                    help="with --aws: notification email, skips that prompt")
    args = ap.parse_args()
    if not (args.aws or args.systemd):
        ap.error("choose --aws, --systemd, or both")
    if args.email and not args.aws:
        ap.error("--email only applies together with --aws")
    if args.email and not valid_email(args.email):
        ap.error(f"invalid email address: {args.email}")
    if args.aws:
        setup_aws(args.email)
    if args.systemd:
        if args.aws:
            print()
        setup_systemd()
    print("\nNext: python3 print_scheduler.py --dry-run, then --test.")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled.")
