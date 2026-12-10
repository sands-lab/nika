# Campus environment TLS certificates

Use `campus_pki.py` to issue and verify server certificates for the `campus_lan` environment or to generate a self-signed certificate authority (CA). Clients trust `campus-ca.crt` and web servers present `campus-repository.crt` with `campus-repository.key`. The committed certificate files, including `campus-repository-expired.crt` (the server certificate with a past expiration that the `tls_certificate_expired` failure installs), are in [`src/nika/net_env/campus_lan/`](../../src/nika/net_env/campus_lan/).

> [!WARNING]
> `campus-ca.key` signs certificates for the isolated `campus_lan` environment. Only containers in that environment should trust this CA.

Run the examples from the repository root in the same Bash shell, on the host whose checkout deploys `campus_lan`, with `nika.remote.enabled: false` in that host's effective run config (the file selected by `NIKA_RUN_CONFIG` when set, otherwise the default `config/nika.yaml`). If you use remote mode, log in to the lab host, disable it there, and run every step there, including starting, probing, and closing the verification session in step 4. They require OpenSSL, GNU coreutils (for `chmod --reference`), and `uv`. The Python commands use `uv run --with 'cryptography>=42'` to provide the UTC certificate validity properties. [Cryptography X.509 certificate reference](https://cryptography.io/en/42.0.0/x509/reference/#cryptography.x509.Certificate.not_valid_before_utc).

Check the active campus CA's and server certificate's validity dates before choosing renewal or rotation.

```shell
openssl x509 -in src/nika/net_env/campus_lan/campus-ca.crt -noout -dates
openssl x509 -in src/nika/net_env/campus_lan/campus-repository.crt -noout -dates
```

- If your requested expiration is on or before the active CA's `notAfter`, follow [Renew the server certificate](#renew-the-server-certificate).
- If your requested expiration is after the active CA's `notAfter` (or you need to replace the CA), follow [Rotate the deployed CA](#rotate-the-deployed-ca).

## Renew the server certificate

Choose an ISO 8601 expiration timestamp for `NEW_NOT_AFTER` (UTC ending in `Z`, or with an explicit timezone offset) that is later than now and the certificate's existing `notBefore`, on or before the active campus CA's `notAfter`, and later than the server certificate's current `notAfter` when extending validity.

Replace the placeholder with your expiration and set `NEW_NOT_AFTER` before staging a renewed server certificate signed by the default campus CA.

```shell
NEW_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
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

Finish any active `campus_lan` sessions before rotating the CA. Running containers keep the CA and server certificate copied in at startup, and the `tls_certificate_expired` failure installs the checkout's `campus-repository-expired.crt` on a running server. That fixture is the server certificate with an expiration in the past, so it must be signed by the CA the environment trusts. Replacing it during rotation makes it incompatible with sessions that started with the previous CA.

1. Inspect the existing server certificate's subject, Subject Alternative Name entries, and start date so you preserve the `--cn`, `--dns`, `--ip`, and validity start values:

   ```shell
   openssl x509 -in src/nika/net_env/campus_lan/campus-repository.crt -noout -subject -startdate -ext subjectAltName
   ```

2. Replace the placeholders so `NOT_BEFORE` is the existing server certificate's start date from step 1, written as an ISO 8601 UTC timestamp ending in `Z`, `NEW_NOT_AFTER` is the requested future expiration for the server certificate, and `CA_NOT_AFTER` is the same time or later. Use ISO 8601 timestamps with `Z` or an explicit timezone offset. The new CA starts at `NOT_BEFORE`, so it is already valid when the server certificate begins. The expiry fixture inherits that start date, which must precede the fixture's fixed `2026-11-01T00:00:00Z` expiration. Replace `--cn`, `--dns`, and `--ip` with the values from step 1, then stage the new CA, server certificate, and expiry fixture in a temporary directory.

   ```shell
   NOT_BEFORE="YYYY-MM-DDTHH:MM:SSZ"
   NEW_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
   CA_NOT_AFTER="YYYY-MM-DDTHH:MM:SSZ"
   staged=$(mktemp -d) || exit 1
   uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py ca \
     --not-before "${NOT_BEFORE:?set NOT_BEFORE to the server certificate start date}" \
     --not-after "${CA_NOT_AFTER:?set CA_NOT_AFTER to a CA UTC expiration on or after NEW_NOT_AFTER}" \
     --key "$staged/campus-ca.key" \
     --cert "$staged/campus-ca.crt"

   uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py server \
     --ca-key "$staged/campus-ca.key" \
     --ca-cert "$staged/campus-ca.crt" \
     --not-before "$NOT_BEFORE" \
     --not-after "${NEW_NOT_AFTER:?set NEW_NOT_AFTER to the requested server UTC expiration}" \
     --cn web0.local \
     --dns web0.local --dns web1.local --dns web2.local --dns web3.local \
     --ip 10.200.0.3 --ip 10.200.0.4 --ip 10.200.0.5 --ip 10.200.0.6 \
     --key src/nika/net_env/campus_lan/campus-repository.key \
     --reuse-key \
     --cert "$staged/campus-repository.crt"

   uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py reissue \
     --ca-key "$staged/campus-ca.key" \
     --ca-cert "$staged/campus-ca.crt" \
     --cert "$staged/campus-repository.crt" \
     --not-after 2026-11-01T00:00:00Z \
     --out "$staged/campus-repository-expired.crt"
   ```

3. Verify the staged certificate against the staged CA and the staged fixture against its CA and the deployed fixture's expiration, then back up the deployed files and install the staged CA key, CA certificate, server certificate, and expiry fixture. Keep all `campus_lan` deployments stopped until installation or recovery finishes. If the install fails or is interrupted, follow [Recover from an interrupted CA rotation](#recover-from-an-interrupted-ca-rotation).

   ```shell
   (
     uv run --with 'cryptography>=42' python scripts/pki/campus_pki.py verify \
       --cert "${staged:?stage the replacement certificates first}/campus-repository.crt" \
       --ca-cert "$staged/campus-ca.crt" || exit 1
     openssl verify -no_check_time -CAfile "$staged/campus-ca.crt" \
       "$staged/campus-repository-expired.crt" || exit 1
     [ "$(openssl x509 -in "$staged/campus-repository-expired.crt" -noout -enddate)" = \
       "$(openssl x509 -in src/nika/net_env/campus_lan/campus-repository-expired.crt -noout -enddate)" ] || \
       { echo "Staged expiry fixture has a different expiration" >&2; exit 1; }
     backup=$(mktemp -d "$HOME/.campus-pki-backup.XXXXXX") || exit 1
     cp src/nika/net_env/campus_lan/campus-ca.crt \
       src/nika/net_env/campus_lan/campus-ca.key \
       src/nika/net_env/campus_lan/campus-repository.crt \
       src/nika/net_env/campus_lan/campus-repository-expired.crt \
       "$backup/" || { echo "Backup failed; deployed files untouched. Staged files remain in $staged" >&2; exit 1; }
     printf 'Original certificates and CA key are backed up in %s; record this path\n' "$backup" || exit 1

     if cp "$staged/campus-ca.crt" "$staged/campus-ca.key" "$staged/campus-repository.crt" \
       "$staged/campus-repository-expired.crt" src/nika/net_env/campus_lan/; then
       rm -rf "$staged"
       printf 'Installed. Keep %s until a client verifies the new certificate over HTTPS.\n' "$backup"
     else
       if cp "$backup/campus-ca.crt" "$backup/campus-ca.key" "$backup/campus-repository.crt" \
         "$backup/campus-repository-expired.crt" src/nika/net_env/campus_lan/; then
         echo "Install failed; restored prior files from $backup. Staged files remain in $staged" >&2
       else
         echo "Install and automatic rollback both failed; manually restore from $backup (staged files in $staged)" >&2
       fi
       exit 1
     fi
   )
   ```

4. Continue only if step 3 printed `Installed.`. If it failed before printing the backup path, the deployed files are untouched: fix the reported error and repeat step 3. If it failed or was interrupted after printing the backup path, the deployed files may be the prior ones, so these checks would not verify the rotation; follow [Recover from an interrupted CA rotation](#recover-from-an-interrupted-ca-rotation) instead. Start a fresh `campus_lan` session as described in the [Campus LAN scenario](../../docs/operations/network-scenarios.md#campus-lan-scenario), then check that the server presents the newly installed certificate and that a PC trusts it. Replace `<SESSION_ID>` with the new session's ID. Each `nika exec` command is one quoted argument so its quotes and `$?` reach the container, and `--timeout 30` keeps the outer timeout above `curl`'s 10 seconds.

   ```shell
   openssl x509 -in src/nika/net_env/campus_lan/campus-repository.crt -noout -fingerprint -sha256
   uv run nika exec --session_id <SESSION_ID> --timeout 30 pc_1_1_1_1 \
     "echo | openssl s_client -connect web0.local:443 -servername web0.local 2>/dev/null | openssl x509 -noout -fingerprint -sha256"
   uv run nika exec --session_id <SESSION_ID> --timeout 30 pc_1_1_1_1 \
     "curl -sS -m 10 -o /dev/null -w 'verify=%{ssl_verify_result} code=%{http_code}\n' https://web0.local/small; echo rc=\$?"
   ```

   | Result | Meaning | Next action |
   |---|---|---|
   | The two fingerprints match, and `curl` prints `verify=0 code=200` and `rc=0` | The server presents the new certificate and the PC trusts it. | Close the session with `uv run nika session close --session_id <SESSION_ID> -y` and delete the backup directory from step 3. |
   | The fingerprints differ, `rc=60`, or `verify` is nonzero | The server presents a different certificate, or the PC rejects it. | Close the session, then [recover from the backup](#recover-from-an-interrupted-ca-rotation). |
   | The fingerprints match, and `curl` prints `verify=0` and `rc=0` with an unexpected `code` | The new certificate is presented and trusted; the web service returned an unexpected HTTP status. | Investigate the HTTP response; the rotation does not need a rollback. When the response is resolved, close the session and delete the backup directory. |
   | Anything else, including no output, `[TIMEOUT]`, a TLS handshake error, or another `rc` | The check did not finish, or a connectivity failure hid the certificate result. | Keep the backup and repeat the checks. If they still do not complete, close the session and recover from the backup. |

### Recover from an interrupted CA rotation

Use this when installation fails, is interrupted, or the step 4 check rejects the certificate. Close every session started with the new files first: its containers keep the new CA and server certificate, and a later `tls_certificate_expired` injection reads the restored fixture from the checkout. The installation block already tries to restore the prior files if the install copy fails, and its message says whether that restore succeeded. Otherwise set `CAMPUS_PKI_BACKUP` to the backup directory printed before installation, then restore all four files before deploying `campus_lan` again.

```shell
(
  CAMPUS_PKI_BACKUP="${CAMPUS_PKI_BACKUP:?set to the printed backup directory}"
  for f in campus-ca.crt campus-ca.key campus-repository.crt campus-repository-expired.crt; do
    [ -f "$CAMPUS_PKI_BACKUP/$f" ] || { echo "Backup is missing $f; nothing was restored" >&2; exit 1; }
  done
  cp "$CAMPUS_PKI_BACKUP/campus-ca.crt" "$CAMPUS_PKI_BACKUP/campus-ca.key" \
    "$CAMPUS_PKI_BACKUP/campus-repository.crt" \
    "$CAMPUS_PKI_BACKUP/campus-repository-expired.crt" src/nika/net_env/campus_lan/
)
```

---

Reference for `campus_pki.py` options.

## Subcommands and options

| Command | What it does |
|---|---|
| `reissue` | Copies the subject, extensions, and public key of a certificate issued by the selected CA, assigns a new serial number, and writes the result to `--out`. It preserves the input validity dates unless you override them. An explicit `--not-after` is applied as supplied, so keep it within the CA's validity period. |
| `ca` | Creates a self-signed CA and key at the required `--key` and `--cert` paths. Defaults to a validity period from one year before issuance to about 100 years after issuance. |
| `server` | Issues a CA-signed certificate for `--cn` and any `--dns` names and `--ip` addresses, writing the certificate to `--cert`. Deploy it with its matching `--key`. Without `--reuse-key`, `server` writes a new key to `--key` and overwrites an existing file there, even if issuance then fails, so stage new keys at a separate path. Set `--reuse-key` to sign the certificate for the existing key at `--key` instead. The default dates use the same one-year and 100-year offsets as `ca`, limited to the CA's validity period. Explicit dates are used as supplied. |
| `verify` | Checks the staged certificate's chain, its validity window against the CA, and its SANs against the deployed server certificate. Set `--ca-cert` or `--reference-cert` to use different inputs. |

For validity overrides, pass ISO 8601 timestamps to `--not-before` or `--not-after`. Without an offset, timestamps use the host's local timezone. `server` and `reissue` use the CA files in `src/nika/net_env/campus_lan/` unless you override them with `--ca-key` and `--ca-cert`.
