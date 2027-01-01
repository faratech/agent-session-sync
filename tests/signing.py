"""A key for releases made by tests, which nothing outside them trusts."""
import hashlib
import json
import re
from pathlib import Path

MODULUS = int("efcac35c25dfca5e43145ffb59257be66a8f261c03284c628bf2e73ef98caf902ed28edc28b187f46b5be063f5b7be0d8fbe9acb6ab6203d442be2296809c2d0"
              "699413f6d8f4fba067af0c6c339785fdedcdbde8ccc9393d42b842bf92229008cc6b1efa8514a23829aa609a8d7fee3ea342aa02abbb11274ea7ade5655afa3f", 16)
PRIVATE = int("2f510f63ab859165304f60f134121574ce2a191705f879ba286b71fe17380f9c9fe0a49804dfa33833c7196c201c75c02f512932628835ac613b57915c1a30fa"
              "954e28343deb1bbb553b9129b1d84dbe26d9275207b98fab4be2e1c88b81adb62c735a14d66278a75e603c36388f90d60f02f3ca3be9fe30ee33216ed154e561", 16)


def sign(data):
    block = b"\0\1" + b"\xff" * (128 - 3 - 51) + b"\0" + bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(data).digest()
    return b"%x\n" % pow(int.from_bytes(block, "big"), PRIVATE, MODULUS)


def trust(tree):
    """Make the program in this folder accept the key of the tests in place of the real one."""
    for path in (Path(tree) / "install.py", Path(tree) / "agent_session_sync/releases.py"):
        if path.is_file():
            text, count = re.subn(r"^KEYS = \(\n.*?^\)\n", "KEYS = ({:#x},)\n".format(MODULUS), path.read_text(encoding="utf-8"), flags=re.M | re.S)
            assert count == 1, path
            path.write_text(text, encoding="utf-8")


def release(version, files, repository="faratech/agent-session-sync"):
    return json.dumps({"repository": repository, "version": version, "files": files}).encode("utf-8")
