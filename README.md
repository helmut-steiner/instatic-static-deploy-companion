# Instatic Static Deploy Companion

## Local Docker integration · 0.4.0 (experimental)

Use this companion with [Static Deploy 0.5.0](https://github.com/helmut-steiner/instatic-static-deploy-plugin) and Instatic 1.0.0 or later. An existing 0.4.0 local companion can keep using the same settings endpoint, pairing key and read-only uploads mount. The local integration runs entirely on a private Docker network with loopback access to the preview.

### Set up the preview

1. Install the plugin's local ZIP and open **Static Deploy** in the top navigation. Enable **Automatic export** and leave **Upload after automatic export** off. For upgrades, see the [migration guide](https://github.com/helmut-steiner/instatic-static-deploy-plugin/blob/main/MIGRATION-1.0.md).
2. Add the `deploy` service from [compose.local.example.yaml](compose.local.example.yaml) to the Instatic Compose project. Adjust the build context and bind paths. The local watcher expects the CMS service at `http://instatic:3001`. Its uploads mount must point at the CMS uploads folder and remain read-only. The output folder must be writable by UID 10001.
3. Start the service with `docker compose up -d --build deploy`. For an existing stopped container, use `docker compose start deploy`. Check `docker compose ps` for the running CMS image and port bindings.
4. After the site has a published version, visit [http://127.0.0.1:8787/](http://127.0.0.1:8787/) from the Docker host. In the editable Site workspace you can also choose **Open local static preview** from the dock or Spotlight. The preview can return 404 until the first successful export.

The watcher polls plugin settings every ten seconds. If the settings endpoint becomes unavailable, it pauses exports and keeps the previous preview. When the endpoint recovers, it resumes according to the saved settings.

| Path under the output directory | Contents |
| --- | --- |
| `site/` | The exported site. Publish only this subdirectory. |
| `status.json` | Export result, file sources and warnings |
| `effective-settings.json` | Applied non-secret options and pairing status |
| `pairing-key.txt` | Private pairing key. Restrict access to this file. |

If a previously working Docker Desktop installation loses access to a bind mount, stop the services and verify that the host and container see the same existing files before restarting. Avoid initializing a new database over an empty mount.

The companion prefers valid CMS files. For missing optional files it can generate robots.txt and sitemap.xml using the configured public origin and rules. It accepts a CMS sitemap index. Python alone handles standard square PNG favicons up to 256 px and ICO files. Pillow adds resizing and common raster formats. SVG rasterization is unsupported. Missing optional files produce warnings. Missing required assets stop the export.

### Test a connection without deploying

Open **Static Deploy** in the top navigation. Enter the companion pairing key and a staging target, then select **Test connection**. The plugin tests the current draft without saving it. The check works with automatic export and uploads off. An already scheduled deployment continues independently, so leave uploads off during setup.

The companion authenticates and checks the existing destination directory without creating, changing or deleting remote files. A successful check does not establish write access. FTP and explicit FTPS use `CWD`. SFTP checks the host key and each path component before changing directory. SFTP needs the Paramiko image and a verified `known_hosts` entry. Plain FTP requires explicit opt-in and transmits credentials in clear text.

Only CMS users with `plugins.configure` can start a check and read its result. A job waits in plugin memory for up to 25 seconds. Only the matching companion can claim it. After pickup, the plugin discards the draft credentials and waits up to 60 seconds for an authenticated result. Keep the page open during the check. The pairing key and transfer credentials cross the trusted private Docker network over HTTP.

Choose **Save settings** to persist the draft. Changing the destination or pairing key can require re-entering the credentials. Enabling uploads and automatic export together can immediately overwrite remote files. Managed deletion is separately opt-in.

## Standalone CLI and webhook service · legacy configuration

The following instructions apply to deploy.py directly.

**Experimental — v0.1.0, first draft. Not production-ready.**

> This is an independent, unofficial integration, not affiliated with or endorsed by Instatic. Only local tests with simulated targets have been completed. The Docker build, real Instatic integration, FTP/FTPS/SFTP transfers, and Apache hosting have not been verified. Use an isolated staging site and dedicated test account; do not deploy production or sensitive content. Review the source and verify the exported website before enabling automatic deployment.


Export the *published* public website from Instatic and synchronize it to a conventional FTP, explicit FTPS or SFTP host. The public website runs without the Instatic CMS, database, or Bun runtime. The companion is a separate Docker service and can run on a cloud VM, a NAS or a Docker Desktop machine alongside Instatic. No fork of Instatic is required.

## Design

```
Instatic (existing container)
  | published/current pointer + active a/b slot (read-only volume)
  | anonymous HTTP GET of each published page and referenced assets
  v
Static Deploy Companion (Python, separate Docker service)
  | validate / stage / hash / synchronize
  v
Dedicated public document root (SFTP / FTPS / FTP)
```

A full publish builds the inactive slot and atomically switches the `published/current` pointer. Current Instatic versions use a plain pointer file (`a` or `b`); the exporter also recognizes the older symlink form. A single-row publish can modify files in the active slot, so the watcher checks the file inventory, sizes, timestamps and inodes as well as the active slot. It waits for a quiet period and verifies the snapshot again after exporting. It does **not** export draft content or indiscriminately copy the uploads folder.

The companion fetches every discovered baked HTML page without cookies or authorization, rejects redirects and private/no-store responses, and compares the public response with the baked file. Each referenced local asset is fetched anonymously from the configured Instatic origin. This conservative validation intentionally refuses some valid websites rather than risk exposing content or deploying a broken site. It is not a comprehensive web-security audit.

## 1. Connect the existing Instatic instance

Requirements: Docker Engine / Docker Desktop with Compose v2, an existing working Instatic instance, and a staging FTP/SFTP account. The Instatic `uploads` directory must contain `published/current` after a full-site publish. Both containers must share a Docker network. Instatic's official production Compose defaults to `/app/uploads` and port `3001` inside its container; your installation may differ.

Extract the project on the machine that runs Instatic. From the project directory:

```sh
cp .env.example .env
cp config/deploy.example.json config/deploy.json
```

On Windows PowerShell, use `Copy-Item` instead of `cp`, if necessary. Find the existing container and network:

```sh
docker ps
docker network ls
docker inspect <instatic-container> --format '{{json .Mounts}}'
docker inspect <instatic-container> --format '{{json .NetworkSettings.Networks}}'
```

Set `INSTATIC_UPLOADS_DIR` in `.env` to the **host path of the existing uploads bind mount**, not its `published` subfolder. Set `INSTATIC_NETWORK` to the actual network name. If the existing instance uses a named Docker volume rather than a host path, replace the uploads bind-mount line in `compose.yml` with `instatic_uploads:/instatic/uploads:ro`, and declare it in the top-level `volumes` section:

```yaml
volumes:
  deploy_state:
  instatic_uploads:
    external: true
    name: actual_existing_uploads_volume_name
```

Set `source_url` in `config/deploy.json` to the CMS's accessible internal Docker HTTP origin, for example `http://app:3001` if that is the network alias. Set `public_origin` to your public website origin, e.g. `https://www.example.com`. Do not include a path in either origin. The public site must be published at its domain root, not in a subdirectory. Absolute URLs pointing to the private CMS are rejected; use root-relative URLs or your actual public origin in the CMS. The internal URL must serve the normal anonymous public site, with no redirects or auth bypass. If your CMS has canonical host enforcement, configure a suitable reachable source origin instead of disabling it.

## 2. Configure hosting credentials

Use a new empty staging document root or a dedicated account/directory. **The companion will overwrite files with matching names, including `.htaccess`; it does not back up or detect pre-existing unmanaged files.** Do not point it at a live WordPress installation, a shared directory, or the account root. Back up the target before using an existing document root.

Example SFTP profile in `config/deploy.json`:

```json
{
  "id": "staging",
  "protocol": "sftp",
  "host": "sftp.example.com",
  "port": 22,
  "username": "your-user",
  "password_file": "/config/sftp-password.txt",
  "known_hosts": "/config/known_hosts",
  "remote_root": "/html",
  "delete_managed": false
}
```

`/html` is only an example. Use the actual document root visible to your FTP/SFTP account (including on World4You). The directory must already exist and must not be `/`. FTP/SFTP user permissions should restrict access to the intended hosting tree. Do not send hosting credentials in chat.

Store the SFTP password in `config/sftp-password.txt` (one line). Alternatively specify `key_file` with a mounted private key and use `password_file` for its passphrase, if encrypted. The companion requires a verified OpenSSH `known_hosts` file and rejects unknown/changed SSH host keys. Obtain the host key/fingerprint from your hosting provider via a trusted channel; verify it before storing the key. `ssh-keyscan` alone does not establish trust.

For explicit FTPS, use `"protocol": "ftps"`, typically port 21, and the same password file; remove `known_hosts`. TLS certificate and hostname validation are enabled, including encryption of data connections. Implicit FTPS on port 990 is not implemented. Plain FTP (`"protocol": "ftp"`, port 21) requires the explicit additional setting `"allow_insecure_ftp": true`; credentials and data travel unencrypted, so prefer SFTP or FTPS.

Multiple destinations are configured by adding distinct profiles to `profiles`. Each has an independent SHA-256 deployment state. A changed target identity requires a new profile ID, so stale-file cleanup cannot silently run against another host or directory.

Generate an API token (at least 32 characters). For example on Linux/macOS:

```sh
openssl rand -hex 32 > config/api-token.txt
```

The daemon uses this token only for its local HTTP API or optional HTTPS integration. Protect config files, private keys, known_hosts and token files from other host users; never commit them. The container runs as UID/GID 10001; ensure that UID can read the Instatic uploads and mounted config/secret files (e.g. use an appropriate ACL or set ownership and owner-read permissions on Linux). Keep write access to the config mount disabled. Windows Docker Desktop has different bind-mount permissions. The state volume is initialized with the companion's ownership by Docker; if reusing an existing volume, ensure UID 10001 can write to it.

## 3. Preview before upload

Leave `automatic` set to `false` initially. Publish the entire site in Instatic. Build and create a local export in the persistent state volume (no FTP credentials are used by the exporter):

```sh
docker compose build
docker compose run --rm deploy export /state/preview
```

The export directory must not already exist. Start the companion, copy out the preview and inspect it:

```sh
docker compose up -d
docker compose cp deploy:/state/preview ./preview
docker compose logs -f deploy
```

Serve the preview using an Apache staging server with `mod_rewrite` and `AllowOverride` support (a basic static HTTP server won't resolve extensionless `/about` to `about.html`). The exporter preserves Instatic's disk naming and emits a minimal `.htaccess` file with the rewrite rule. Verify your host accepts the rule and preserves MIME types for fonts, JS modules and other assets. If an existing server configuration or `MultiViews` interferes, adjust it on the staging server. No HTTP security headers are copied from the original server; retain CSP meta tags as emitted and configure HTTPS, HSTS, content types, cache policy and other required headers on the destination separately.

If the export fails, see its error message. Common issues: no full publish, a dynamic hole or form, inaccessible media, missing baked HTML for linked pages, absolute CMS URLs, or unsupported plugin assets. Fix the source and republish. Where the source sends `Cache-Control: private` or `no-store` for genuinely public pages, the prototype will still refuse them; do not casually remove this check for mixed public/private sites.

## 4. Deploy

Once you have reviewed the local export and verified the staging account:

```sh
docker compose exec deploy python /app/deploy.py deploy --profile staging
```

Replace `staging` with your configured profile ID (`production` in the shipped example, which is still only a placeholder). For every configured profile, omit `--profile`. To retransmit all managed files when the remote has changed manually, use `--force`. An exclusive file lock serializes manual CLI deployments and the daemon within the same state volume.

The companion uploads changed files only, uploads assets before pages, and writes each remote file via a temporary filename followed by a rename. FTP or SFTP servers that refuse overwrite-by-rename cause a safe failure (the old file is not deliberately deleted). The *whole site* is not switched atomically; visitors can briefly observe a mix of old and new pages. The manifest is updated after each successful remote operation to support retries after partial transfers. The manifest is local state, not a proof of remote file integrity; out-of-band remote changes require a forced deployment or separate remote verification. No rollback or remote backup is implemented.

### Deletion behavior

By default, obsolete assets are retained and a removed managed HTML page blocks deployment, requiring an operator decision. A removed page is still present on the previous remote deployment until you remove it. If content becomes private, remove the remote copy immediately and investigate, rather than relying on a later deploy. To enable removal of previously managed files, set `delete_managed: true` for that profile. Deletions apply **only to paths recorded by the companion** and are performed after uploads. No remote directory mirroring or arbitrary remote cleanup is used. Retaining old assets is useful for cached HTML; enabling deletion may break clients still using older pages. Preserve the state volume across restarts, and back it up. Do not edit its manifests by hand unless you understand the consequences. Existing unmanaged files will not be deleted.

### Automatic deployment

After successful staging validation, change `automatic` to `true` and restart the companion:

```sh
docker compose restart deploy
docker compose logs -f deploy
```

The watcher polls every 5 seconds by default and waits for 15 seconds of unchanged inventory before attempting deployment. It retries failed attempts after a delay; deployment credentials and server addresses are never taken from page content. The first run with automatic mode enabled attempts to deploy the current published slot; subsequent unchanged files are skipped. It detects full and incremental publishes, but not every possible asset mutation that occurs without a publish. A full publish is recommended for consistent snapshots. `automatic=false` is the safer initial setting. Use the CLI for manual staging and the authenticated HTTP endpoint for triggering the daemon.

## 5. Optional native Instatic plugin and manual HTTP API

The companion works **without a plugin**, which is recommended when both containers share a private network. Instatic server plugins run in a QuickJS-WASM sandbox. The documented outbound network policy blocks loopback/private destinations and requires an allowlisted hostname; direct FTP/SFTP and host filesystem APIs are not exposed. The `publish.after` hook also runs per rendered HTML page and may run before the full slot swap. The read-only volume watcher is therefore the source of truth for automatic deployment, not the webhook.

For the optional editor button and publish notification integration, see the separate [Instatic Static Deploy Plugin](https://github.com/helmut-steiner/instatic-static-deploy-plugin) repository. The plugin queues deployments through a public HTTPS reverse proxy; no FTP secrets are stored in the CMS. The companion is usable without it.

Use a valid TLS certificate, dedicated DNS name, rate limiting, and the bearer token; leave port 8787 bound to loopback. `config/Caddyfile.example` shows the two routes to proxy (for Caddy running on the host; other reverse proxy deployments require adapting the upstream). Do not expose the unencrypted Python HTTP server directly to the internet; every API call requires the token, but the service is not a hardened public web server. Do not disable Instatic's SSRF protection.

Manual companion API on the Docker host (keep the token local):

```sh
TOKEN=$(cat config/api-token.txt)
curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8787/deploy
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8787/status
unset TOKEN
```

`POST /deploy` accepts an empty request body and coalesces notifications. `GET /status` returns the latest outcome. Both require the bearer token. For a CLI-only status check:

```sh
docker compose exec deploy python /app/deploy.py status
```

## 6. Scope and limitations

Supported: public, fully baked pages; CSS including ordinary `url()` and `@import`; linked media, fonts, common JS module imports, plugin frontend assets served by Instatic; extensionless URLs on Apache; opt-in `robots.txt`, `sitemap.xml`, and `favicon.ico` via `extra_public_files` in config. External HTTP(S) assets stay external. A missing referenced local page/asset blocks deployment. This release intentionally rejects all HTML forms, dynamic holes, iframes/object/embed, runtime CMS endpoints, base tags, and unsupported asset types/import-map directory prefixes. Some legitimate external embeds or forms could be enabled in a later version after review.

Limitations: asset discovery is conservative but not exhaustive; CSS/JS scanning is not a full CSS or JS parser. Dynamically assembled JS requests, custom web components, JS-created URLs, some SVG/media references, advanced srcset grammar, service workers, dynamic module dependency graphs, and links generated at runtime may not be detected. Inspect the deployed website in a browser and test navigation/assets. Export includes discovered baked routes only, and cannot prove that every unlinked CMS route was baked; a full publish and review of the route inventory is required. Dynamic loops and member-authentication features are not supported. The companion does not publish drafts, edit the CMS database, implement a multi-tenant cloud service, or manage FTP accounts. This is not a production security review.

Target assumptions: Apache-compatible domain root with `mod_rewrite` enabled; dedicated FTP/SFTP tree; server allows rename-overwrite; no existing unmanaged production application in the target. For other servers (nginx, IIS, static object storage), adapt routing instead of `.htaccess`.

## Development and verification

Python 3.13 on Linux (or container). The FTP/FTPS client is Python's standard library; the SFTP client uses Paramiko (pinned direct dependency in `requirements.txt`).

```sh
python -m unittest discover -s tests -v
```

The tests cover local HTTP preview and exports, simulated transfer adapters, loopback FTP, connection checks and the managed deletion option. They exercise error handling for TLS and SSH using test doubles. Verify real transfers and permissions against a dedicated staging destination before enabling production uploads.

Upstream references (reviewed December 12, 2026):

- https://github.com/CoreBunch/Instatic/blob/main/docs/features/publisher.md
- https://github.com/CoreBunch/Instatic/blob/main/docs/features/plugin-system.md
- https://github.com/CoreBunch/Instatic/blob/main/server/publish/staticArtefact.ts
- https://github.com/CoreBunch/Instatic/blob/main/compose.prod.yml

## License

[MIT](LICENSE). Instatic is a separate upstream project; this repository contains the independent deployment companion.
