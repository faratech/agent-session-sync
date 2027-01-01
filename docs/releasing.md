# Releasing

Installed copies update themselves from the releases of this repository, so a release has
to be signed with a key that is not on GitHub. Without the two files below, or with other
ones, every installed copy since 2.5.0 refuses the release, and so does `install.py`.

- `release.json` names the version and the SHA-256 of each file that is installed.
- `release.json.sig` holds its signatures, in hexadecimal, one a line: RSA, PKCS #1 v1.5,
  SHA-256. One by a key in `KEYS` is enough. `KEYS` is in `install.py` and in
  `agent_session_sync/releases.py`; a test keeps the two the same.

## Publish a release

1. Raise the version in `agent_session_sync/__init__.py` and `pyproject.toml`, merge, and
   wait for the tests. `main` has to stay installable: its `install.py` takes the newest
   release, so publish directly after merging.
2. Tag it `v` and the version, and push the tag.
3. In a clean checkout of the tag, sign it on the machine that has the key:

   ```sh
   python3 tools/sign_release.py v2.5.0 --key PATH/signing-key.pem --output release-v2.5.0
   ```

4. Publish it with both files. `gh` keeps it a draft until they are uploaded, so no copy
   sees it without them:

   ```sh
   gh release create v2.5.0 --verify-tag --title v2.5.0 --notes-file NOTES release-v2.5.0/release.json release-v2.5.0/release.json.sig
   ```

`attest-release.yml` then makes `release.json` again from the tag, checks the signature, and
adds a GitHub build attestation to both files. Installed copies do not wait for it or read
it: it is for people, and shows which workflow and commit the list came from.

```sh
gh release download v2.5.0 --repo faratech/agent-session-sync --pattern 'release.json*'
gh attestation verify release.json --repo faratech/agent-session-sync
```

There is no Authenticode signature: the project ships Python source and no Windows binary.

## The key

Keep the private key off GitHub, including Actions secrets, and keep a backup offline. If it
is lost, no installed copy accepts another release, and each has to be installed again by hand.

To replace it, add the new modulus to `KEYS` in both files and sign that release, and those
that follow, with both keys (`--key OLD --key NEW`). Copies that skipped releases still know
only the old one. Remove the old key from `KEYS` once it must no longer count.

```sh
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out signing-key.pem
openssl rsa -in signing-key.pem -noout -modulus
```
