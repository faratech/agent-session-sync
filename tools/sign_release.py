#!/usr/bin/env python3
"""Sign a release, or check one: release.json lists the files of a tag, release.json.sig signs that list.

    python3 tools/sign_release.py v2.5.0 --key PATH --output DIRECTORY
    python3 tools/sign_release.py v2.5.0 --check DIRECTORY

Run it in a checkout of the tag; docs/releasing.md has the whole procedure. Signing needs openssl.
"""
import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("agent_session_sync_installer", str(ROOT / "install.py"))
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def listing(tree):
    """release.json for a source tree: the same bytes wherever it is made."""
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory)
        installer.stage_from(tree, staged)  # what is installed, no more
        version = installer.vet(staged)
        release = {"repository": installer.REPO, "version": version, "files": installer.contents(staged)}
    return version, (json.dumps(release, indent=1, sort_keys=True) + "\n").encode("utf-8")


def tagged(tag):
    """release.json for a tag, from what git has under it and not from the files of the checkout."""
    # Without the line ends of Windows, which git would put in there: GitHub has the files as they are.
    packed = subprocess.run(["git", "-C", str(ROOT), "-c", "core.autocrlf=false", "archive", "--format=tar.gz", "--prefix=source/", "refs/tags/" + tag],
                            check=True, stdout=subprocess.PIPE).stdout
    with tempfile.TemporaryDirectory() as directory:
        installer.extract(packed, directory)
        version, data = listing(directory)
    if tag != "v" + version:
        raise SystemExit("{} contains version {}".format(tag, version))
    return data


def signature(data, key):
    return subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key)], input=data, check=True, stdout=subprocess.PIPE).stdout.hex()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tag")
    parser.add_argument("--key", action="append", help="private key (PEM); give two while a new one replaces the old one")
    parser.add_argument("--output", help="where to write release.json and release.json.sig")
    parser.add_argument("--check", metavar="DIRECTORY", help="compare the two files there with the tag instead of writing them")
    args = parser.parse_args(argv)
    if bool(args.check) == bool(args.key and args.output):
        parser.error("give either --key and --output, or --check")
    data = tagged(args.tag)
    if args.check:
        if (Path(args.check) / "release.json").read_bytes() != data:
            raise SystemExit("release.json is not what {} contains".format(args.tag))
        signatures = (Path(args.check) / "release.json.sig").read_bytes()
    else:
        signatures = "".join(signature(data, key) + "\n" for key in args.key).encode("ascii")
    if not installer.signed(data, signatures):
        raise SystemExit("not signed with a key that install.py knows")
    if not args.check:
        Path(args.output).mkdir(parents=True, exist_ok=True)
        (Path(args.output) / "release.json").write_bytes(data)
        (Path(args.output) / "release.json.sig").write_bytes(signatures)
    print("{}: {} files, signature valid".format(args.tag, len(json.loads(data.decode("utf-8"))["files"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
