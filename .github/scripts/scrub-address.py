#!/usr/bin/env python3
"""Remove the sensor's own public address from an export.

    scrub-address.py DATADIR --db DB [--address IP ...] [--check]

Scanners tell a honeypot its own address. One sends MGLNDD_<target>_<port> as
its SSH version; HTTP clients that hit the telnet port send "Host: <target>".
Cowrie records both, as a client version, a password or a command, so the
published database named the machine it came from. redact-replay.py never saw it
(it reads transcripts) and assert-clean.py only knew internal names.

The address is learned from the capture rather than configured, because writing
it in a repository would be the same leak. An address counts as ours when
MIN_SENDERS different sources each named it as their target and it never
appears as a source. One sender is not enough, or anyone could have an address
of their choosing erased from the dataset. --address adds one explicitly.

Two forms can only be naming their target, so they are cleaned where they stand
without waiting for MIN_SENDERS: a MGLNDD_ greeting, and a value that is nothing
but a Host header. That covers a new sensor's first day, and JSON files that sync
after the database they could have been learned from was already scrubbed.

Run on the assembled database before it is sharded, and again whenever the
data directory is regenerated. Idempotent. The address itself is never printed.
"""

import argparse
import ipaddress
import os
import re
import sqlite3
import sys

PLACEHOLDER = "192.0.2.%d"  # RFC 5737 documentation range
MIN_SENDERS = 3
SKIP_DIRS = {"samples", "db"}
TEXT = (".json", ".cast", ".csv", ".txt", ".md")
IP = r"(\d{1,3}(?:\.\d{1,3}){3})"
TARGET = re.compile(rf"MGLNDD_{IP}_\d+|\bHost: *{IP}(?::\d+)?\b", re.I)

# Group 1 is what to keep. In a file the bare Host header is a whole JSON string.
NOT_OURS_YET = r"(?!192\.0\.2\.)\d{1,3}(?:\.\d{1,3}){3}(?![\d.])"
GREETING = rf"(MGLNDD_){NOT_OURS_YET}(?=_\d)"
BARE_DB = re.compile(rf"{GREETING}|\A(Host: *){NOT_OURS_YET}(?=(?::\d+)?\s*\Z)", re.I)
BARE_FILE = re.compile(rf'{GREETING}|("Host: *){NOT_OURS_YET}(?=(?::\d+)?")', re.I)

# (table with the text, how to reach the address that sent it)
SOURCES = [
    "SELECT c.version, s.ip_id FROM clients c JOIN sessions s ON s.client_id = c.id",
    "SELECT password, ip_id FROM logins",
    "SELECT username, ip_id FROM logins",
    "SELECT c.text, sc.ip_id FROM commands c JOIN session_commands sc ON sc.command_id = c.id",
]


def learn(db):
    senders = {}
    for sql in SOURCES:
        for text, ip_id in db.execute(sql):
            for m in TARGET.finditer(text if isinstance(text, str) else ""):
                senders.setdefault(m.group(1) or m.group(2), set()).add(ip_id)
    ours = set()
    for addr, who in senders.items():
        try:
            public = ipaddress.ip_address(addr).is_global
        except ValueError:
            continue
        is_source = db.execute("SELECT 1 FROM ips WHERE ip = ?", (addr,)).fetchone()
        if public and len(who) >= MIN_SENDERS and not is_source:
            ours.add(addr)
    return ours


def pattern(addresses):
    """Dotted and the dashed form cloud reverse DNS uses."""
    if not addresses:
        return re.compile(r"(?!)")
    forms = [re.escape(a) for a in addresses] + [re.escape(a.replace(".", "-")) for a in addresses]
    return re.compile(r"(?<!\d)(?:" + "|".join(forms) + r")(?!\d)")


def clean(value, pat, bare, n=1):
    value = pat.sub(PLACEHOLDER % n, value)
    return bare.sub(lambda m: (m.group(1) or m.group(2)) + PLACEHOLDER % n, value)


def scrub_db(db, pat, check):
    edits = 0
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    for table in tables:
        for col in [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')]:
            # By value, not rowid: the rollup tables are WITHOUT ROWID.
            rows = db.execute(f'SELECT "{col}", count(*) FROM "{table}" '
                              f'WHERE typeof("{col}") = \'text\' GROUP BY "{col}" COLLATE BINARY')
            for value, count in [r for r in rows if clean(r[0], pat, BARE_DB) != r[0]]:
                edits += count
                if check:
                    continue
                # Two addresses can turn a UNIQUE column's values into the same text,
                # as after moving the sensor. The next placeholder keeps them apart.
                for n in range(1, 255):
                    try:
                        db.execute(f'UPDATE "{table}" SET "{col}" = ? WHERE "{col}" = ? COLLATE BINARY',
                                   (clean(value, pat, BARE_DB, n), value))
                        break
                    except sqlite3.IntegrityError:
                        if n == 254:
                            raise
    if edits and not check:
        db.commit()
        # Without this the old text survives in freed pages, which are published.
        db.execute("VACUUM")
    return edits


def scrub_files(root, pat, check):
    edits = 0
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            if not name.endswith(TEXT):
                continue
            path = os.path.join(base, name)
            with open(path, encoding="utf-8", errors="surrogateescape", newline="") as fh:
                before = fh.read()
            after = clean(before, pat, BARE_FILE)
            if after != before:
                edits += 1
                if not check:
                    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                        fh.write(after)
    return edits


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("data")
    ap.add_argument("--db", required=True)
    ap.add_argument("--address", action="append", default=[])
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 if anything would change")
    args = ap.parse_args()
    if not os.path.isfile(args.db):
        ap.error(f"no database at {args.db}")

    db = sqlite3.connect(args.db)
    addresses = learn(db) | {str(ipaddress.ip_address(a)) for a in args.address}
    pat = pattern(addresses)
    rows, files = scrub_db(db, pat, args.check), scrub_files(args.data, pat, args.check)
    verb = "would scrub" if args.check else "scrubbed"
    print(f"scrub-address: {verb} {rows} database value(s) and {files} file(s); "
          f"{len(addresses)} address(es) learned", file=sys.stderr)
    return 1 if args.check and (rows or files) else 0


if __name__ == "__main__":
    sys.exit(main())
