"""Answers as a store.py of a release before the hub-client refusal."""
import argparse
import os
import sys

parser = argparse.ArgumentParser()
commands = parser.add_subparsers(dest="cmd", required=True)
for name in ("retain", "retain-adapt"):
    command = commands.add_parser(name)
    for flag in ("--input", "--namespace", "--session", "--host"):
        command.add_argument(flag)
commands.add_parser("hermes-reflect").add_argument("--json", action="store_true")
args = parser.parse_args()
text = sys.stdin.read()
with open(os.path.join(os.environ["ZMEM_DATA"], "old-store.log"), "a") as log:
    log.write(args.cmd + "\n")
print({"retain-adapt": text.strip(), "retain": '{"count":1,"ok":true}',
       "hermes-reflect": '{"correction_captured":true}'}[args.cmd])
