# print-scheduler

Keeps an Epson ET-2900 ink tank printer's print head from drying out. Once a week
it prints a tiny pure cyan/magenta/yellow/black line-bar page (a few cents of ink),
verifies the printer's lifetime page counter (SNMP) actually went up, and sends the
result by email through an AWS SNS topic (counter, ink levels, low-ink warning).

## Requirements

- Linux with systemd and CUPS, printer already added to CUPS (IPP/driverless works)
- Python 3.8+ (standard library only; developed on 3.11), `snmpget` (net-snmp), `ipptool` (CUPS)
- AWS CLI and an AWS account (for email notifications; SNS email is free at this volume)
- Printer must answer SNMP v1 (`public` community) on your network. Other printers
  may work if they expose the standard Printer-MIB page counter, but only the ET-2900
  has been tested.

## Setup

Copy the example config and edit the printer section (find the printer's IP in
`avahi-browse -rt _ipp._tcp` or your router, and the queue name with `lpstat -p`):

    cp config.ini.example config.ini

Run `configure.py` with `--aws`, `--systemd` or both. Each part is interactive,
shows a summary, and waits for your confirmation before changing anything.
Both are safe to re-run.

1. **AWS notifications:**

       python3 configure.py --aws                          # prompts for everything
       python3 configure.py --aws --email you@example.com  # skips the email prompt

   It asks for an admin AWS profile (used only for this step), region, your email
   and a topic name. It creates the SNS topic, subscribes your email (click the
   confirmation link), creates a publish-only IAM user, saves its key to a separate
   `print-scheduler` AWS profile (mode 600), updates `config.ini`, and can send a
   test notification.

2. Check without printing, then look at the page, then do one real run:

       python3 print_scheduler.py --dry-run
       python3 print_scheduler.py --pdf-only /tmp/keepalive.pdf
       python3 print_scheduler.py --test

3. **Weekly timer** (Saturday 10:00, catches up if the PC was off):

       python3 configure.py --systemd

   It installs the service and timer into `~/.config/systemd/user/` (using this
   directory's script path), enables the timer, turns on `loginctl enable-linger`
   so it runs while you're logged out, and shows the next scheduled run. To change
   the schedule, edit `OnCalendar` in `systemd/print-scheduler.timer` and re-run.

## Tuning ink use

Edit `[pattern]` in `config.ini`. Print a `--test` page, check under good light
that every line of every color is solid and unbroken, then shrink
`color_height_pt` / `black_height_pt` / `bar_width_pt` until just before it
gets hard to judge. Logs and state: `~/.local/state/print-scheduler/`.

## Behavior notes

- Never auto-retries a print; any failure sends one email and exits non-zero.
- Won't print if the CUPS queue already has jobs or the printer doesn't answer.
- The counter proves a page was printed, not that every color was clean: eyeball
  the first few pages.

## Disclaimer

Use at your own risk. This sends print jobs to a real printer and creates AWS
resources in your account (an SNS topic and a publish-only IAM user). Review
`configure.py` and read each command it prints before confirming. Delete the IAM user
and SNS topic if you uninstall.

## License

[MIT](LICENSE)
