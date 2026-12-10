# Campus environment PKI

Use `campus_pki.py` to issue and verify server certificates for the `campus_lan` environment or to generate a self-signed certificate authority (CA). Clients trust `campus-ca.crt` and web servers present `campus-repository.crt` with `campus-repository.key`. The committed certificate files are in [`src/nika/net_env/campus_lan/`](../../src/nika/net_env/campus_lan/).

> [!WARNING]
> `campus-ca.key` signs certificates for the isolated `campus_lan` environment. Only containers in that environment should trust this CA.

Run the examples from the repository root in the same Bash shell. They require OpenSSL, GNU coreutils (for `chmod --reference`), and `uv`. The Python commands use `uv run --with 'cryptography>=42'` to provide the UTC certificate validity properties. [Cryptography X.509 certificate reference](https://cryptography.io/en/42.0.0/x509/reference/#cryptography.x509.Certificate.not_valid_before_utc).

Check the active campus CA's and server certificate's validity dates before choosing renewal or rotation.

```shell
openssl x509 -in src/nika/net_env/campus_lan/campus-ca.crt -noout -dates
openssl x509 -in src/nika/net_env/campus_lan/campus-repository.crt -noout -dates
```

- If your requested expiration is on or before the active CA's `notAfter`, follow [Renew the server certificate](#renew-the-server-certificate).
- If your requested expiration is after the active CA's `notAfter` (or you need to replace the CA), follow [Rotate the deployed CA](#rotate-the-deployed-ca).

## Renew the server certificate

Choose an ISO 8601 expiration timestamp for `NEW_NOT_AFTER` (UTC ending in `Z`, or with an explicit timezone offset) that is later than now and the certificate's existing `notBefore`, on or before the active campus CA's `notAfter`, and later than the server certificate's current `notAfter` when extending validity.

Stage a renewed server certificate signed by the default campus CA.

```shell
# NEW_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
staged=$(mktemp -d) || exit 1
uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py reissue \
  --cert src/nika/net_env/campus_lan/campus-repository.crt \
  --not-after "${NEW_NOT_AFTER:?set NEW_NOT_AFTER to a UTC expiration within the CA window}" \
  --out "$staged/campus-repository.crt"
```

### Install the renewed certificate

Verify the staged certificate against the deployed CA, then atomically replace the deployed file while preserving its permissions.

```shell
(
  uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py verify \
    --cert "${staged:?stage the renewed certificate first}/campus-repository.crt" || exit 1
  tmp=$(mktemp src/nika/net_env/campus_lan/.campus-repository.crt.XXXXXX) && \
    cp "$staged/campus-repository.crt" "$tmp" && \
    chmod --reference=src/nika/net_env/campus_lan/campus-repository.crt "$tmp" && \
    mv -f "$tmp" src/nika/net_env/campus_lan/campus-repository.crt && \
    rm -rf "$staged"
)
```

Already-running `campus_lan` containers keep the certificate copied in at startup. Deploy a fresh environment for the updated file to take effect.

## Rotate the deployed CA

Finish any active `campus_lan` sessions before rotating the CA: already-running containers keep the CA and server certificate copied in at startup, while TLS-expiry fault injection reads the CA from the checkout and fails against running servers still holding a certificate issued by the previous CA.

1. Inspect the existing server certificate's subject and Subject Alternative Name entries so you preserve the `--cn`, `--dns`, and `--ip` values:

   ```shell
   openssl x509 -in src/nika/net_env/campus_lan/campus-repository.crt -noout -subject -ext subjectAltName
   ```

2. Set `NEW_NOT_AFTER` to the requested future expiration for the server certificate and `CA_NOT_AFTER` to the same time or later. Use ISO 8601 timestamps with `Z` or an explicit timezone offset. Stage a new CA and replacement server certificate in a temporary directory. Replace `--cn`, `--dns`, and `--ip` with the values from step 1. The `server` command issues the replacement under the new CA.

   ```shell
   # NEW_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
   # CA_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
   staged=$(mktemp -d) || exit 1
   uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py ca \
     --not-after "${CA_NOT_AFTER:?set CA_NOT_AFTER to a CA UTC expiration on or after NEW_NOT_AFTER}" \
     --key "$staged/campus-ca.key" \
     --cert "$staged/campus-ca.crt"

   uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py server \
     --ca-key "$staged/campus-ca.key" \
     --ca-cert "$staged/campus-ca.crt" \
     --not-after "${NEW_NOT_AFTER:?set NEW_NOT_AFTER to the requested server UTC expiration}" \
     --cn web0.local \
     --dns web0.local --dns web1.local --dns web2.local --dns web3.local \
     --ip 10.200.0.3 --ip 10.200.0.4 --ip 10.200.0.5 --ip 10.200.0.6 \
     --key src/nika/net_env/campus_lan/campus-repository.key \
     --reuse-key \
     --cert "$staged/campus-repository.crt"
   ```

3. Verify the staged certificate against the staged CA, then back up the deployed files and install the staged CA key, CA certificate, and server certificate. Keep all `campus_lan` deployments stopped until installation or recovery finishes. If the install copy returns an error, the block attempts to restore the prior files. An interruption can leave only part of the new set installed.

   ```shell
   (
     uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py verify \
       --cert "${staged:?stage the replacement certificates first}/campus-repository.crt" \
       --ca-cert "$staged/campus-ca.crt" || exit 1
     backup=$(mktemp -d) || exit 1
     cp src/nika/net_env/campus_lan/campus-ca.crt \
       src/nika/net_env/campus_lan/campus-ca.key \
       src/nika/net_env/campus_lan/campus-repository.crt \
       "$backup/" || { echo "Backup failed; deployed files untouched. Staged files remain in $staged" >&2; exit 1; }
     printf 'Original certificates and CA key are backed up in %s\n' "$backup" || exit 1

     if cp "$staged/campus-ca.crt" "$staged/campus-ca.key" "$staged/campus-repository.crt" \
       src/nika/net_env/campus_lan/; then
       rm -rf "$staged" "$backup"
     else
       if cp "$backup/campus-ca.crt" "$backup/campus-ca.key" "$backup/campus-repository.crt" \
         src/nika/net_env/campus_lan/; then
         echo "Install failed; restored prior files from $backup. Staged files remain in $staged" >&2
       else
         echo "Install and automatic rollback both failed; manually restore from $backup (staged files in $staged)" >&2
       fi
       exit 1
     fi
   )
   ```

If installation was interrupted or automatic rollback failed, set `CAMPUS_PKI_BACKUP` to the backup directory printed before installation. Restore all three files before deploying `campus_lan` again.

```shell
cp "${CAMPUS_PKI_BACKUP:?set to the printed backup directory}/campus-ca.crt" \
  "$CAMPUS_PKI_BACKUP/campus-ca.key" \
  "$CAMPUS_PKI_BACKUP/campus-repository.crt" src/nika/net_env/campus_lan/
```

---

Reference for `campus_pki.py` options.

## Subcommands and options

| Command | What it does |
|---|---|
| `reissue` | Copies the subject, extensions, and public key of a certificate issued by the selected CA, assigns a new serial number, and writes the result to `--out`. It preserves the input validity dates unless you override them. An explicit `--not-after` is applied as supplied, so keep it within the CA's validity period. |
| `ca` | Creates a self-signed CA and key at the required `--key` and `--cert` paths. Defaults to a validity period from one year before issuance to about 100 years after issuance. |
| `server` | Issues a CA-signed certificate for `--cn` and any `--dns` names and `--ip` addresses, writing the certificate to `--cert`. Deploy it with its matching `--key`, or set `--reuse-key` and point `--key` at the deployed key. The default dates use the same one-year and 100-year offsets as `ca`, limited to the CA's validity period. Explicit dates are used as supplied. |
| `verify` | Checks the staged certificate's chain, its validity window against the CA, and its SANs against the deployed server certificate. Set `--ca-cert` or `--reference-cert` to use different inputs. |

For validity overrides, pass ISO 8601 timestamps to `--not-before` or `--not-after`. Without an offset, timestamps use the host's local timezone. `server` and `reissue` use the CA files in `src/nika/net_env/campus_lan/` unless you override them with `--ca-key` and `--ca-cert`.
