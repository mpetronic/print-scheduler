#!/usr/bin/env python3
"""Weekly ink keep-alive print for an Epson ET-2900, with a page-counter failsafe.

Sequence: read page counter (SNMP) -> print small C/M/Y/K nozzle-style test
page via CUPS -> poll counter -> require counter increase -> email result.
Never retries a print. Standard library + net-snmp's `snmpget` + CUPS tools.
"""
import argparse
import configparser
import fcntl
import json
import logging
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = Path.home() / ".local/state/print-scheduler"
LIFE_COUNT_OID = "1.3.6.1.2.1.43.10.2.1.4.1.1"  # Printer-MIB prtMarkerLifeCount

log = logging.getLogger("print-scheduler")


class PrintError(Exception):
    pass


# --------------------------------------------------------------------------- config
def load_config(path):
    cfg = configparser.ConfigParser()
    if not cfg.read(path):
        raise PrintError(f"config file not found: {path} (copy config.ini.example to config.ini)")
    return cfg


# --------------------------------------------------------------------------- printer
def run(cmd, timeout=30):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if r.returncode != 0:
        raise PrintError(f"{cmd[0]} failed ({r.returncode}): {(r.stderr or r.stdout).strip()}")
    return r.stdout


def read_counter(cfg):
    ip, comm = cfg["printer"]["ip"], cfg["printer"].get("snmp_community", "public")
    out = run(["snmpget", "-v1", "-c", comm, "-t", "3", "-r", "1", "-Oqv", ip, LIFE_COUNT_OID], 20)
    m = re.search(r"\d+", out)
    if not m:
        raise PrintError(f"unparseable page counter reply: {out!r}")
    return int(m.group())


def read_ink(cfg):
    """Best-effort ink levels via IPP. Returns {name: percent}; {} on any failure."""
    try:
        out = run(["ipptool", "-tv", f"ipps://{cfg['printer']['ip']}/ipp/print",
                   "get-printer-attributes.test"], 30)
        names = re.search(r"marker-names .*= (.*)", out).group(1).split(",")
        levels = re.search(r"marker-levels .*= (.*)", out).group(1).split(",")
        return {n.strip(): int(v) for n, v in zip(names, levels)}
    except (PrintError, subprocess.TimeoutExpired, AttributeError, ValueError, OSError) as e:
        # ink info is a nicety, never a reason to fail
        log.warning("could not read ink levels: %s", e)
        return {}


def queue_has_jobs(queue):
    return bool(run(["lpstat", "-o", queue]).strip())


# --------------------------------------------------------------------------- test page
def build_pdf(cfg, stamp, counter=None, ink=None):
    """Hand-written one-page Letter PDF: fine line bars in pure C, M, Y, K."""
    t = cfg["pattern"]
    width = float(t.get("bar_width_pt", 110))
    thick = float(t.get("line_thickness_pt", 0.8))
    pitch = float(t.get("line_pitch_pt", 2.4))
    heights = {"C": float(t.get("color_height_pt", 30)), "M": float(t.get("color_height_pt", 30)),
               "Y": float(t.get("color_height_pt", 30)), "K": float(t.get("black_height_pt", 74))}
    cmyk = {"C": "1 0 0 0", "M": "0 1 0 0", "Y": "0 0 1 0", "K": "0 0 0 1"}
    x0, y_top, gap = 54.0, 738.0, 8.0

    short = {"Black": "K", "Cyan": "C", "Magenta": "M", "Yellow": "Y"}
    ink_txt = "  ".join(f"{short.get(k, k)} {v}%" for k, v in (ink or {}).items()) or "n/a"
    lines = [f"Ink keep-alive {stamp}",
             f"Page count before print: {counter if counter is not None else 'n/a'}",
             f"Ink levels before print: {ink_txt}"]
    ops = []
    for i, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        ops.append(f"BT /F1 7 Tf 0 0 0 1 k 54 {772 - 9 * i} Td ({safe}) Tj ET")
    y = y_top
    x = x0
    for ch in "CMYK":
        h = heights[ch]
        ops.append(f"{cmyk[ch]} k")
        ops.append(f"BT /F1 6 Tf 0 0 0 1 k {x} {y + 2:.1f} Td ({ch}) Tj ET")
        ops.append(f"{cmyk[ch]} k")
        yy = y - h
        while yy < y - thick:
            ops.append(f"{x:.1f} {yy:.2f} {width:.1f} {thick:.2f} re f")
            yy += pitch
        x += width + gap
        if x + width > 612 - 54:  # wrap to next row (unlikely with defaults)
            x, y = x0, y - max(heights.values()) - 14
    content = "\n".join(ops).encode()

    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
         b"/Resources << /Font << /F1 5 0 R >> >> >>"),
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def submit_print(cfg, pdf_path):
    opts = cfg["print"]
    cmd = ["lp", "-d", cfg["printer"]["queue"], "-n", "1"]
    for o in opts.get("options", "").split():
        cmd += ["-o", o]
    out = run(cmd + [str(pdf_path)])
    m = re.search(r"request id is (\S+)", out)
    return m.group(1) if m else "unknown"


# --------------------------------------------------------------------------- email
def send_email(cfg, subject, body):
    """Publish to an AWS SNS topic (which emails the subscriber) via the aws CLI."""
    n = cfg["notify"]
    subject = subject.encode("ascii", "replace").decode()[:100]  # SNS subject limit
    run(["aws", "--profile", n["aws_profile"], "--region", n["region"], "sns", "publish",
         "--topic-arn", n["topic_arn"], "--subject", subject, "--message", body], 60)


# --------------------------------------------------------------------------- main flow
def execute(cfg, args):
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = STATE_DIR / "keepalive.pdf"
    if args.pdf_only:
        pdf_path.write_bytes(build_pdf(cfg, stamp))
        out = Path(args.pdf_only)
        out.write_bytes(pdf_path.read_bytes())
        print(f"wrote {out}")
        return None

    queue = cfg["printer"]["queue"]
    before = read_counter(cfg)
    ink_before = read_ink(cfg)
    log.info("counter before: %d, ink: %s", before, ink_before)
    pdf_path.write_bytes(build_pdf(cfg, stamp, before, ink_before))
    if queue_has_jobs(queue):
        raise PrintError(f"queue {queue} already has pending jobs; not printing")
    if args.dry_run:
        print(f"dry run OK: counter={before} ink={ink_before}; PDF at {pdf_path}")
        return None

    job = submit_print(cfg, pdf_path)
    log.info("submitted %s", job)
    timeout = int(cfg["print"].get("verify_timeout_s", 180))
    deadline = time.time() + timeout
    after = before
    while time.time() < deadline:
        time.sleep(10)
        try:
            after = read_counter(cfg)
        except PrintError as e:
            log.warning("counter poll failed: %s", e)
            continue
        if after > before:
            break
    ink_after = read_ink(cfg)
    if after <= before:
        raise PrintError(f"job {job} submitted but page counter did not increase "
                         f"({before} -> {after}) within {timeout}s. Check the printer "
                         f"(paper, ink, error lights) and the CUPS queue.")
    return {"job": job, "before": before, "after": after, "ink_before": ink_before,
            "ink_after": ink_after, "stamp": stamp}


def fmt_ink(d):
    return ", ".join(f"{k} {v}%" for k, v in d.items()) or "unavailable"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(HERE / "config.ini"))
    ap.add_argument("--test", action="store_true", help="run now; mark email as TEST")
    ap.add_argument("--dry-run", action="store_true", help="check printer, don't print or email")
    ap.add_argument("--pdf-only", metavar="FILE", help="just write the test PDF to FILE")
    args = ap.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(STATE_DIR / "run.log"),
                                  logging.StreamHandler()])
    with open(STATE_DIR / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.error("another run is in progress")
            return 1
        return run_job(args)


def run_job(args):
    cfg = load_config(args.config)
    state_file = STATE_DIR / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {"history": []}
    tag = "[TEST] " if args.test else ""
    try:
        res = execute(cfg, args)
        if res is None:
            return 0
        low = int(cfg["print"].get("low_ink_percent", 15))
        warn = [k for k, v in res["ink_after"].items() if v <= low]
        body = (f"Keep-alive print succeeded.\n\nPage counter: {res['before']} -> {res['after']}\n"
                f"Job: {res['job']}\nInk before: {fmt_ink(res['ink_before'])}\n"
                f"Ink after:  {fmt_ink(res['ink_after'])}\n")
        if warn:
            body += f"\nWARNING: low ink: {', '.join(warn)}\n"
        subject = f"{tag}Printer keep-alive OK ({res['stamp']})" + (" - LOW INK" if warn else "")
        state["history"].append({k: res[k] for k in ("stamp", "before", "after", "ink_after")})
        state["history"] = state["history"][-104:]
        state_file.write_text(json.dumps(state, indent=1))
        log.info("success: %d -> %d", res["before"], res["after"])
        send_email(cfg, subject, body)
        return 0
    except Exception as e:  # noqa: BLE001 - top level: any failure must raise an alert
        log.error("FAILED: %s", e)
        if args.dry_run or args.pdf_only:
            return 2
        try:
            send_email(cfg, f"{tag}Printer keep-alive FAILED", f"{e}\n\nSee {STATE_DIR / 'run.log'}")
        except Exception as mail_err:  # noqa: BLE001 - alerting must never mask the real error
            log.error("could not send failure email: %s", mail_err)
        return 2


if __name__ == "__main__":
    sys.exit(main())
