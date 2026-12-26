# Porting notes: built-in → external app

This repository was ported from Kiro Crew's built-in app at
`src/kiro_crew/apps/builtins/aws_control/` (KiroCrew `main` at `6d07df11cf`):
`backend/`, `hooks.py`, `seams.py`, the whole `crew/` tree (`packaging/`, `runtime/`,
`scripts/`) and `tests/`; its dashboard page at `website/src/apps/aws-control/`; its
store art at `website/public/app-assets/aws-control/`; its backend tests under `test/`
(`test_aws_control_*.py`, the four `aws_control_*_helpers.py`, and the generic
`composition_contract_checks.py` and `named_cases_helpers.py` they import); and its
frontend tests beside the page plus `website/src/test/DrivePage.gridAutoFill.test.tsx`,
`DrivePage.restoreOverwrittenConfirm.test.tsx`, `DrivePage.restoreRecoveredNotice.test.tsx`
and `DrivePageTestUtils.tsx`.

"Gap" means something the built-in gets from Kiro Crew that an installed app has no
public way to get today. Each gap is a Kiro Crew change, not a change here.

Every change to the wheel copy since that commit is carried over here, in the table
below (Kiro Crew's drift guard, #31351, names the commit range to check on the next
change):

| Kiro Crew change | Files here |
|---|---|
| kirodotdev/KiroCrew#44468 (fixes kirodotdev/KiroCrew#44235): a cancel during the drive upload's `mkdtemp` hop or its spool `open` hop no longer leaves a `kc-upload-*` folder; each hop runs shielded, and on a cancel waits for the thread, removes the folder or closes the spool, then re-raises, so the Windows `rmtree` never meets an open handle | `backend/routes_parts/drive_writes.py`, `tests/test_aws_control_drive_upload_cancel.py` |
| kirodotdev/KiroCrew#33196: both backup kinds register with the Job SDK's `retention=100`, so each keeps at most 100 finished run records; on a host without the option the kind registers uncapped | `backend/hooks.py`, `tests/test_aws_control_hooks.py` |
| kirodotdev/KiroCrew#33304: a failed profile scan on a gateway whose `aws` is AWS CLI v1 (no `configure list-profiles`) answers 501 `unsupported_aws_cli_v1` instead of the retryable 503, and Add accounts names the version with no Try again. `aws_cli_is_v1` asks `aws --version` through the same CLI chokepoint, so it needs no host function newer than the pin | `backend/accounts.py`, `backend/routes_parts/accounts.py`, `ui/src/AwsControlPage.tsx`, `ui/src/types.ts`, `ui/i18n/*.json` (`add_accounts_cli_v1`), `tests/test_aws_control_app_profiles.py`, `ui/tests/AwsControlPage.test.tsx` |
| kirodotdev/KiroCrew#34888: a drive key segment or an install id that ends in a newline is refused (`invalid_key`; a folder named like an install id plus a newline is not an owner), since `$` also matches before a trailing newline and the two patterns now end at `\Z` | `backend/storage.py`, `backend/backup_parts/identity.py`, `tests/test_aws_control_trailing_newline.py` |
| kirodotdev/KiroCrew#24732: the crew bundle's sensitive-path list names `.local/share/mimocode/auth.json`, so that harness's credential file never enters a bundle. The test dependency on Kiro Crew moves to `9b32941be6`, whose shared validator carries the same entry, since the producer's suite refuses a local entry the host does not have | `crew/packaging/pipeline/sensitive.py`, `tests/requirements.txt` |
| kirodotdev/KiroCrew#28535: the crew container forces `sandbox_readonly_paths` and `sandbox_readonly_exceptions` to the gateway's own empty default, so a supplied config file cannot decide them | `crew/runtime/container/supervisor/backend.py` |
| kirodotdev/KiroCrew#26624: the hard-linked staging destination refusal test runs on Windows too | `tests/test_aws_control_storage.py` |
| kirodotdev/KiroCrew#33117: Files and Library's Load more keeps keyboard focus while the next page loads (`aria-disabled` and a press latch in the shared `LoadMoreButton`, no native `disabled`), and a second press fetches nothing. The ported test presses with `fireEvent` (this repository has no `user-event`) and drops the dashboard's artifact and code-viewer stubs, which this page does not use | `ui/src/shared.tsx`, `ui/src/DrivePageFiles.tsx`, `ui/src/DrivePageLibrary.tsx`, `ui/tests/DrivePage.loadMoreFocus.test.tsx` |
| kirodotdev/KiroCrew#33436: the Overview pane's Refresh keeps keyboard focus while the accounts re-probe runs, and a press then is ignored | `ui/src/AwsControlPage.tsx`, `ui/tests/AwsControlPageRefreshFocus.test.tsx` |
| kirodotdev/KiroCrew#37370: a backup retention comment states its rule without history wording (comment only, no behaviour change) | `backend/backup_parts/retention.py` |
| kirodotdev/KiroCrew#37394: a container test comment names the sidecar's final backup cycle (`_teardown`) instead of a function that no longer exists (comment only, no behaviour change) | `crew/runtime/container_tests/test_supervisor_process.py` |
| kirodotdev/KiroCrew#37493: the sidecar backup's authority-phase comment says what is tested (only this side's half, the authority files opened before the transcripts are listed) instead of claiming a test pins the backend's rename (comment only, no behaviour change) | `crew/runtime/container/sidecar/backup.py` |
| kirodotdev/KiroCrew#33806: the backup name Save and the rename Save stay focusable while their write runs, and Enter or a second press does not start another write | `ui/src/DrivePageBackup.tsx`, `ui/src/DrivePageFilesViews.tsx`, `ui/src/useDrivePageFiles.ts`, `ui/tests/DrivePage.backup.test.tsx`, `ui/tests/DrivePage.fileActions.test.tsx`, `ui/tests/DrivePage.previewSearch.test.tsx` |
| kirodotdev/KiroCrew#36568 and #37348 (tests only): the two real-bundle fingerprint tests step the snapshot engine's clock one second per build and stamp tar member mtimes instead of sleeping, and three test comments are tightened. kirodotdev/KiroCrew#31863 (tests only) was not carried then, because the host this suite pinned still redacted the example key; it is carried with the Antigravity row below | `tests/test_aws_control_backup_unchanged.py`, `tests/test_aws_control_backup_job.py`, `tests/test_aws_control_backup_retry_backoff.py`, `tests/test_aws_control_hooks.py` |
| kirodotdev/KiroCrew#43265 (open there; this change lands here first, as Kiro Crew's adopted-app check asks): the Drive file menus of the list, the grid and the search results also record their trigger on a click with no pointer or key event (a screen reader's activation, Switch Control, `element.click()`), so focus returns to it after the Share or Move dialog closes | `ui/src/DrivePageFilesViews.tsx`, `ui/tests/DrivePage.fileActions.test.tsx`, `ui/dist/index.mjs` |
| kirodotdev/KiroCrew#46734 (open there; this change lands here first, as Kiro Crew's adopted-app check asks): packaging a crew is Kiro Crew's own deployment capability (`kiro_crew.crew_packaging`, run as `kirocrew crew-bundle`), so the wheel copy's `crew/packaging/` and its suite leave the app, the `crew_runtime` provider drops `bundle_digest` (Kiro Crew's MicroVM lane takes the digest from its own builder), and the `crew/__init__.py` docstring says what the tree holds. This app now only consumes the bundle that command writes | `crew/packaging/` (deleted), `backend/seams.py`, `crew/__init__.py`, `tests/test_external_seams.py`, `tests/test_no_host_imports.py`, `pytest.ini`, `.github/workflows/ci.yml` |
| kirodotdev/KiroCrew#47474 (lands there first): on a gateway at App Kit level 51, "Create drive" creates the bucket through `ctx.aws_cli` under an S3 ticket the gateway issues, and the gateway hardens that bucket itself with `ctx.aws_cli.harden_bucket` (versioning, the public access block, ownership controls, encryption, then the discovery tags), so the drive does not reach `_harden_bucket`. A refused or stopped hardening fails Create drive (502 `aws_call_failed`) with an error that names the bucket; that bucket carries no drive tags, so discovery never lists it as a drive. A gateway refusal of the create answers 403 with its reason; an older gateway keeps the host path unchanged | `backend/_host.py`, `backend/storage_drive.py`, `backend/routes_parts/drive.py`, `tests/test_aws_control_storage.py`, `tests/test_aws_control_app.py` |
| KiroCrewCaptain/kirocrew-app-aws-control#23 (lands here first; the Kiro Crew PR that makes the same change to the wheel copy names this one): a cached bill fetched in another UTC month than now is not fresh, whatever its age, so on the 1st Usage & costs fetches this month's bill instead of showing last month's whole bill as "This month"; otherwise the 24-hour cache stands. `fetch_month_costs` reads the clock once, so a Cost Explorer call that ends past midnight on the last day stamps the bill with the month it asked for | `backend/costs.py`, `tests/test_aws_control_costs_month_rollover.py` |
| KiroCrewCaptain/kirocrew-app-aws-control#25 (lands here first; the Kiro Crew PR that makes the same change to the wheel copy names this one): a multi-file drop on Files names every refused or failed file in the upload strip, not only the last one; each failure is appended to the strip's message instead of replacing it, the clear at the start of a drop still empties it, and the latest wire error keeps the agent hand-off | `ui/src/useDrivePageFiles.ts`, `ui/tests/DrivePage.uploadFailures.test.tsx`, `ui/dist/index.mjs` |
| kirodotdev/KiroCrew#38823 (fixes #38486): a `backup.json` saved as UTF-8 with a byte-order mark reads as the document it is, so the toggles keep their values and the next mutation carries every account forward instead of replacing them; non-UTF-8 and UTF-16 files still abandon the mutation. The wheel copy parses with `kiro_crew.user_json.loads_user_json`; this backend imports no host module, so it strips the one leading mark itself | `backend/backup_parts/state.py`, `tests/test_aws_control_backup_run_state.py` |
| kirodotdev/KiroCrew#21633 (open there; this change lands here first, as Kiro Crew's adopted-app check asks): the crew container also turns `signal` off. Kiro Crew's Signal channel carries no credential in its registry descriptor, so it starts on its config flag alone, and `build_backend_config` now writes `signal` with `enabled` false like every other transport. A Kiro Crew without that channel keeps the section as an unknown top-level one and logs it as unrecognized, which turns nothing on | `crew/runtime/container/supervisor/backend.py`, `crew/runtime/container_tests/test_backend_channels_off.py` |
| kirodotdev/KiroCrew#26171 (merged as #37974): the crew bundle's sensitive-path list names `.gemini/antigravity-acp/acp_token.json` and `.gemini/antigravity-acp/acp_business_token.json`, so Google Antigravity's two token files never enter a bundle. #46734 moved the crew bundle's packaging into Kiro Crew (`kiro_crew.crew_packaging`), so the entries live in the host's own list and no local `sensitive.py` row lands here; what this app carries is the test alignment. The test dependency on Kiro Crew moves to `bb6e096df4`, the commit that merged it, whose shared validator carries the same entries. That host no longer treats the AWS documentation example key or an AWS key ID as a secret, so the redaction tests take kirodotdev/KiroCrew#31863 and the matching test changes of #37408 (tests only): their credentials come from `kiro_crew.testing.synthetic_credentials`, a module the new pin has | `tests/requirements.txt`, `tests/test_aws_control_app.py`, `tests/test_aws_control_app_hardening.py`, `tests/test_aws_control_backup_conversations.py`, `tests/test_aws_control_backup_ownership.py`, `tests/test_aws_control_backup_retry_backoff.py`, `tests/test_aws_control_library.py`, `tests/test_aws_control_routes.py`, `tests/test_aws_control_storage.py` |
| kirodotdev/KiroCrew#47614: the container suite's collection-floor comment names the repository test that pins the margin's derivation by its real name, `test_the_margin_is_smaller_than_the_smallest_module` (comment only, no behaviour change) | `crew/runtime/container_tests/conftest.py` |
| kirodotdev/KiroCrew#48154 (tests only): the two Library ledger timing tests advance a `ManualClock` installed on `backend.library` by 1.1 seconds instead of sleeping 1.1 seconds, so the stamp order they check no longer waits on the wall clock | `tests/test_aws_control_library.py` |
| kirodotdev/KiroCrew#42435 (tests only): the retention setting's docstring check also accepts the "NO console renderer ships" sentence with its indentation stripped, as CPython 3.13 and later compile a docstring | `tests/test_aws_control_backup_retention_setting.py` |
| kirodotdev/KiroCrew#49967: the crew container runtime, its image producers and planner, and the container suite leave the wheel copy for Kiro Crew's own `src/kiro_crew/crew_image/` (`runtime/`, `scripts/`, `runtime/container_tests/`), and the MicroVM lane builds from `kiro_crew.crew_image.RUNTIME_DIR` without asking the `crew_runtime` seam. So the whole `crew/` tree leaves the app, `backend/seams.py` drops the `crew_runtime` provider, and the crew container CI job goes; the account policy provider is unchanged. Every file `crew/` held is at the same relative path in Kiro Crew's tree at that merge (`fbebfe841b47331c24148cd7531c857926fd8ee3`), with the same content apart from path wording in comments, this repository's MicroVM template path fix, and the `signal` entry of kirodotdev/KiroCrew#21633 above, which landed here first and is still open there. The image is no longer built from this tree, so that entry reaches it when that pull request lands in Kiro Crew | `crew/` (deleted), `backend/seams.py`, `backend/hooks.py`, `conftest.py`, `tests/conftest.py`, `tests/test_external_seams.py`, `tests/test_no_host_imports.py`, `tests/test_aws_control_backup_composition_contract_patch_guards.py`, `.github/workflows/ci.yml`, `.gitignore`, `README.md` |
| KiroCrewCaptain/kirocrew-app-aws-control#46 (lands here first; the Kiro Crew PR that makes the same change to the wheel copy names this one): the backup settings writes (the nightly toggles, retention, Layer B and the label) and the nightly loop's state writes run on the app's own bounded pool, built off the event loop through the backend SDK's `blocking_pool` when the app starts and shut down without waiting when it stops, so a long wait for the backup state never holds the gateway's shared pool. Each write keeps its result, its errors and its wait, with the caller's context copied as `asyncio.to_thread` copies it. The tree now needs App Kit level 68 (`_host.REQUIRED_SDK_LEVEL`), and the test dependency on Kiro Crew moves to the commit that adds that level | `backend/state_pool.py`, `backend/_host.py`, `backend/hooks.py`, `backend/routes_parts/backups.py`, `backend/routes.py`, `app.json`, `PORTING.md`, `tests/harness.py`, `tests/requirements.txt`, `tests/test_manifest_contract.py`, `tests/test_no_host_imports.py`, `tests/test_aws_control_state_pool.py`, `tests/test_aws_control_app_hardening.py`, `tests/test_aws_control_backup_left_out.py`, `tests/test_aws_control_nightly_sessions.py` |
| KiroCrewCaptain/kirocrew-app-aws-control#47 (lands here first, after kirodotdev/KiroCrew#51316, which lets adoption carry `export.sessions.attachments` held for the owner; the wheel copy keeps its six `hostData` entries, so a built-in never approves the pictures by shipping them): the sessions backup carries the pictures shared in a chat again. The run asks the gateway's export for them on every run (`attachments=True`, App Kit level 67), and the gateway carries them only while the owner approves the entry for this app. While the entry waits for the owner, the gateway refuses that call (`not_approved`, or `not_declared`), and the run asks once more with only `attachments` changed to false, so the pictures are left out and counted, the one warning says they wait for the owner's approval, and the run succeeds; any other refusal, and a refusal of that second call, fails the run as before. The nightly hint and the left-out lines say what the archive now holds, in every catalog, and the test dependency on Kiro Crew moves to the commit that carries the entry held | `PORTING.md`, `README.md`, `app.json`, `backend/backup.py`, `backend/backup_parts/archive_inputs.py`, `backend/backup_parts/ledger.py`, `backend/backup_parts/retention.py`, `backend/backup_parts/state.py`, `tests/harness.py`, `tests/requirements.txt`, `tests/test_aws_control_backup_left_out.py`, `tests/test_aws_control_backup_pictures.py`, `tests/test_aws_control_backup_retention_left_out.py`, `tests/test_external_seams.py`, `tests/test_manifest_contract.py`, `ui/i18n/*.json`, `ui/src/DrivePageBackup.tsx`, `ui/src/types.ts`, `ui/tests/DrivePage.backup.test.tsx`, `ui/dist/index.mjs` |
| KiroCrewCaptain/kirocrew-app-aws-control#49 (lands here first; the Kiro Crew PR that makes the same change to the wheel copy names this one, kirodotdev/KiroCrew#48909): a profile `aws login` signed in is its own kind, `login`. `classify_profile` asks `aws configure get login_session` last, after the three reads it made before, so a profile that was `sso`, `credential-process` or `other` keeps its answer. Reconnect offers `aws login --profile <name>` with one line that names `--remote` for a machine with no browser, the key's badge reads "AWS login", and the account policy tells core such a sign-in runs out as an SSO one does (`is_sso_profile`). The page still starts nothing: the command is shown to copy. A Kiro Crew that does not yet allow the `login_session` read refuses it (`operation_not_allowed`); the profile then stays `other` as before, and the read is not asked again in that load, so the gateway's security log gets one refusal row. The tests script `ctx.aws_cli`, so the test dependency on Kiro Crew does not move | `PORTING.md`, `README.md`, `app.json`, `backend/accounts.py`, `backend/seams.py`, `tests/test_aws_control_login_profile.py`, `ui/i18n/*.json`, `ui/src/ConsoleView.tsx`, `ui/src/types.ts`, `ui/tests/ConsoleView.test.tsx`, `ui/dist/index.mjs` |
| kirodotdev/KiroCrew#53234 (lands there first, at 8cbd1e46; #50 here carries the same change): a share row whose `createdAt` is `null` or a number sorts as the oldest, as a row without one already did, so the Access listing still lists every share instead of raising a `TypeError` | `backend/shares.py`, `tests/test_aws_control_shares_created_at.py` |
| KiroCrewCaptain/kirocrew-app-aws-control (lands here first; the Kiro Crew PR that makes the same change to the wheel copy names this one): an AWS account id of non-ASCII digits (for example twelve superscript or Arabic-Indic digits) passed `str.isdigit()` and was treated as an account id. The drive routes and the backup account check now require `isascii()` too, so such an id is a 400 `invalid_account` and never reaches an AWS probe | `backend/backup.py`, `backend/routes_parts/common.py`, `app.json`, `PORTING.md`, `tests/test_aws_control_app.py` |
| kirodotdev/KiroCrew#56215 (tests only): the slow-listing highlight test moves the fake clock and releases the held listing inside `act`, and the download-failure-outside-preview test clicks Download inside `act`, so React no longer warns that an update was not wrapped in `act` (no behaviour change) | `ui/tests/DrivePage.previewSearch.test.tsx` |
| KiroCrewCaptain/kirocrew-app-aws-control (only here: Kiro Crew's wheel copy needs no approval for these permissions and is to be deleted): a nightly wake skipped because a permission of this app waits for the owner, or because the default account has no working key, is recorded once per streak with its reason, and the owner gets one notification for that streak (for a key, once it has not worked for a whole nightly window) through the gateway's own `POST /api/notifications/push` (`ctx.app_token()`, `ctx.gateway_origin()`, level 5; the `backup` channel in `app.json` `notifications.channels`, a declaration that asks for no approval). The page says why the nightly is off above every pane, from `nightlyOff` on the accounts read, which is also on the 403 that replaces the list while a permission waits. A backup started by hand then says the permissions wait, and the Backup page says when chat pictures were left out for want of permission | `backend/notify.py`, `backend/hooks.py`, `backend/_host.py`, `backend/accounts.py`, `backend/backup.py`, `backend/backup_parts/`, `backend/routes.py`, `backend/routes_parts/accounts.py`, `backend/routes_parts/common.py`, `app.json`, `ui/src/AwsControlPage.tsx`, `ui/src/DrivePageBackup.tsx`, `ui/src/shared.tsx`, `ui/src/types.ts`, `ui/i18n/*.json`, `tests/test_aws_control_nightly_off.py` |
| kirodotdev/KiroCrew#49856 (Turkish as a dashboard language): the page and the listing in Turkish. 370 of the 388 texts are the wheel copy's own; the other 18 are translated here, because their English is only in this repository or differs from Kiro Crew's. The page's own texts for what the last snapshot goes without (`backup_files_left_out*`, only here) say "items" in every language, since an entry can be a folder that could not be listed; the keys and the `files_left_out` field keep their names | `ui/i18n/*.json`, `ui/src/host/i18n.ts`, `app.json`, `ui/tests/hostAdapters.test.tsx`, `ui/tests/DrivePage.backup.test.tsx` |
| KiroCrewCaptain/kirocrew-app-aws-control (only here: the wheel copy took the chat pictures and the apps' data itself): two places where a backup holds less than the wheel copy's did are said. A nightly sessions run that goes without a chat's pictures, because `export.sessions.attachments` waits for the owner, is recorded once per wait in a slot of its own (`nightly_pictures_held`) by the functions that keep the nightly-off record, and the next wake sends one notification that opens the app's page. The gateway's `leftOut` does not say that a picture was among what it left out, so the run looks for a persistent chat in the archive whose transcript names a file under its `<chat>.attachments/`. A run started by hand sends none, and the first run that is given the pictures drops the record. The Memory & workspace row says that the data of the person's apps is not in the backup (the gateway's `ctx.host_exports.snapshot` leaves `app-data` out) and names `kirocrew snapshot`, which takes it by default from Kiro Crew 0.17.0 | `backend/backup.py`, `backend/backup_parts/archive_inputs.py`, `backend/backup_parts/nightly.py`, `backend/backup_parts/state.py`, `backend/hooks.py`, `backend/notify.py`, `ui/src/DrivePageBackup.tsx`, `ui/i18n/*.json` (`backup_app_data`), `README.md`, `tests/test_aws_control_pictures_notice.py`, `ui/tests/DrivePage.backup.test.tsx` |
| KiroCrewCaptain/kirocrew-app-aws-control (only here; needs kirodotdev/KiroCrew#59998 to take effect): the routes that add or remove an AWS profile, set the retention count or give the Layer B consent ask for the machine's owner (`host_only`, App Kit level 115), and the page tells anyone else that the owner manages the accounts. On a gateway below that level nothing changes | `backend/_host.py`, `backend/routes.py`, `backend/routes_parts/common.py`, `ui/src/AwsControlPage.tsx`, `app.json`, `tests/test_external_seams.py`, `ui/tests/AwsControlPage.test.tsx` |

A fix released here bumps the patch version, so an installed copy shows the update.

## What carried over unchanged

- `app.json` `name` (`aws-control`) and `version` (`0.1.0` at the port; a fix
  released here bumps the patch, see above), so adoption maps an existing built-in
  record onto this source one to one; `defaultEnabled` (`false`),
  `platform`, `permissions` (`api` for `/api/apps/aws-control` and
  `/api/apps/aws-control/*`, `storage`, `network`, `jobs`, `awsCli`, `hostData`), and every display field.
  `tests/test_manifest_contract.py` compares them with the built-in's manifest
  (`tests/fixtures/builtin-app.json`), allowing only the `hostData` entries Kiro Crew's
  adoption carries held for the owner (`host_data_grants.OWNER_ONLY_ENTRIES`, read from
  the pinned Kiro Crew, never copied). `awsCli` (App Kit level 33, the AWS CLI through
  the gateway's chokepoint with paid calls under the person's recorded consent) lists
  every operation the backend builds itself, the same list the built-in declares, so
  adoption sees no widening; the four bucket-hardening puts that the deploy engine's
  `_harden_bucket` runs for the drive are not on it. Every AWS call the backend makes
  goes through `ctx.aws_cli`, and "Create drive" creates the bucket through it and the
  gateway hardens it with `ctx.aws_cli.harden_bucket` (App Kit level 51: versioning, the
  public access block, ownership controls, encryption, then the discovery tags, every
  setting the gateway's own), so the app never reaches `_harden_bucket`. `hostData` (App Kit level 39, the
  gateway's own records read or edited through the gateway, each entry shown at install;
  level 41 for the `export.*` entries) lists `awsProfiles.read`, `awsProfiles.edit`,
  `artifacts.read`, `export.snapshot`, `export.sessions` and `export.conversations`, the
  same list the built-in declares, and `export.sessions.attachments` (level 67), the
  pictures shared in a chat, which the built-in does not declare: adoption carries it held,
  so it stays off until the owner approves it on the app's page, and a built-in never
  approves it by shipping it. The rest is the deploy profile registry read and edited under the
  registry's own lock (`ctx.aws_profiles`), the artifact library read-only
  (`ctx.artifact_library`), and the redacted snapshot, sessions and conversation copies the
  gateway makes into this app's own folder (`ctx.host_exports`), in place of
  `deploy.profiles`, `deploy.iam`, `artifacts`, `snapshot` and the session and conversation
  store readers. The backend reads and edits the registry, reads the library and takes
  both its backups through them (the table below). The app declares no
  agents, skills, MCP servers or agent tools, as the built-in did not.
- Every route's path, method, validation and response shape, and both guard wrappers
  (`_guarded` on every route, `_mutating` on every write: restricted-session refusal and
  an audit row around each AWS write).
- All of `backend/` apart from the import lines and the changes below: accounts,
  storage, drive, shares, library, costs and the backup engine (`backup.py` and its
  `backup_parts/` owners), with the facade composition that lets a patch of
  `backend.backup` / `backend.routes` / `backend.storage` reach every owner.
- The data location. The gateway hands the hooks `ctx.data_dir =
  <data home>/apps/aws-control/data`, the directory the built-in resolved through
  `app_data_dir("aws-control")`, and every file in it keeps its name (backup state,
  the backup ledger, the share ledger, the install id and label, the Library ledger).
  Everything the app keeps elsewhere is Kiro Crew's and is read where it is: the deploy
  profile registry (through `ctx.aws_profiles`), the paid-service consent grants (`s3`, `ce`), the
  gateway's transfer staging root (through `ctx.aws_cli.staging`), and the durable-jobs
  records, which the host keys by app name.
- The page's client-side state: the `kc:app:aws-control:view` view-state records (the
  drive folder per account), the `['aws-control', ...]` query keys, and the
  `awsControl.selectedAccount` and view-mode `localStorage` keys, so a reader lands
  where they left the built-in.

## What changed, and why

| Built-in | Here | Why |
|---|---|---|
| `"backend": {"routes": "backend.routes:register_routes", "hooks": {"on_startup": "hooks:on_startup", ...}}` | `"backend": {"hooks": {"routes": "backend.routes:register_routes", "on_startup": "backend.hooks:on_startup", "on_shutdown": "backend.hooks:on_shutdown"}}` | Top-level `backend.routes` is read only by the built-in boot loop. An installed app's routes go through `RouteRegistry`. `hooks.py` moved under `backend/` so every module is a relative import away from the one it needs. |
| `register_routes(app)` adding 32 absolute routes to `app.router` | `register_routes(ctx) -> list[Route]`, relative paths, handlers `(request, ctx)` | The `hooks.routes` contract. `Route` is the app's own frozen dataclass (`backend/_host.py`). The registry serves the records under `/api/apps/aws-control/`, the built-in's URLs. `register_routes` also binds `ctx` for the domain modules. |
| `is_app_enabled("aws-control")` (private `apps.manager`) | `ctx.lifecycle.is_enabled()` (App Kit level 2), through `_host.is_app_enabled` | The public switch. No seam, a failing seam, or another app's name reads as off, so every route refuses. The registry also takes a disabled app's routes down. |
| `is_owner_dashboard_request` + `_owner_denial_response` (private dashboard handlers) | `ctx.require_owner(request, "access")` (level 1). Four routes pass `host_only=True` from level 115 (kirodotdev/KiroCrew#59998, `_host.HOST_ONLY_SDK_LEVEL`), for the two reasons Kiro Crew keeps an action for the machine's owner: adding and removing an AWS profile and the Layer B consent are security settings, and the retention count deletes archive versions for good. Below that level the call is the plain one, as it is on Kiro Crew 0.17.0's own routes | The host's own owner gate, with the same predicate. App tokens are still refused. The refusal is the host's: a 403 with code `owner_only` (the built-in said `dashboard_owner_required`; the page never branched on it), or a 401 for a stale pre-owner session. |
| `_is_restricted_session(request.app["state"], request)` (private dashboard handlers), read before every write | `ctx.is_restricted_session(request)` (level 22), through `_host.is_restricted_session`, asked only for a request that names a session (`X-Session-Key`) | The host's memory write gate, both halves in its order: the session must be one the host recognizes (a key no live or saved session owns is restricted), then the restricted-mode check the built-in ran. A request that names no session, as the app's own page sends none, is not asked about one, which is the answer the built-in's check gave it, so the page's writes are unchanged. The refusal is unchanged: 403 `restricted_session`, "this session is restricted from AWS mutations", and the same audit row. Each check the gateway runs writes its own `aws-control.session_check` row. The app no longer reads the dashboard state. A context without the seam refuses a request that names a session. |
| `job_sdk.get_sdk("aws-control")` | `ctx.job` of the context bound on the latest enable | `permissions.jobs` (unchanged) is what puts it on the context. A re-enable rebinds, so the nightly loop picks up the fresh SDK as before. |
| `sel().log_api_access(caller=..., operation="aws_control.<op>", source=...)` | `ctx.audit.record("<op>", outcome, resources=..., error=...)` | The level-0 audit seam. Rows read caller `app:aws-control`, operation `aws-control.<op>`. The built-in's `caller` (`dashboard-owner` vs `aws-control-nightly`) has no field on the seam and is not recorded (gap 6). |
| `seams.py` registering three core seams on core's first lookup | `backend/seams.py`, registered by `on_startup` through `ctx.seams.register` (App Kit level 66, `_host.core_seams`); `aws_account_policy` only | The public seam for a provider that runs through the app's context (`ctx.aws_cli`). It registers under the context's own id (the manifest name) and for this load only: a disable, an update or an uninstall removes it. It never replaces another holder. While Kiro Crew still ships the built-in copy, that copy holds the seam under the same id and keeps answering, so the registration is refused with a `PermissionError` naming `aws-control`; that is expected, logged at info, and the app is not marked degraded. A refusal naming another app means core asks that app, so the paid-service consent target falls back to its answer: `ctx.health` is marked degraded and the warning says so. Any other refusal is reported in `ctx.health` too, never raised. The gateway's refusal carries no field naming the holder, so `_host.seam_holder` reads it from the whole of the gateway's sentence (`seam '<seam>' is already provided by app '<app>'`), and a wording it does not know is reported as a refusal it cannot place. On a context without `ctx.seams` the app starts without the registration and logs it once. The adopted-tree hook (`backend.seams:register`, which Kiro Crew's one-time seam load calls with no context once the built-in copy is gone) registers nothing, since the account policy cannot answer without the context and would hold the seam against `ctx.seams`. `crew_runtime` and `transfer_staging` have no provider here: no core caller asks either, because the crew container runtime ships with Kiro Crew (`kiro_crew.crew_image`) and core cuts its own staging directory. |
| `app_data_dir("aws-control")` (private `apps.manager`), also before any hook ran | `ctx.data_dir` of the bound context, through `_host.app_data_dir`; refused with `HostUnavailable` before a context is bound | Every read is inside a route or a hook, after the context is bound, so the app never computes the directory itself. |
| The owner denial's log line and audit row naming the caller's app (`request["app"]`) | Neither names it | The app reads no private request key. The host's own owner gate still audits the denial, with the user named; the app claim is not in that row yet, and a separate core change adds it. |
| `from kiro_crew.apps.builtins.aws_control.backend.X import ...` | `from .X import ...` / `from ..X import ...` | Hook files load into a synthetic package; relative imports are the documented form. |
| Every other `from kiro_crew... import ...` | `from ._host import ...` | See "The backend SDK" below. |
| `iconUrl` / `heroImage*` / `heroImageDetail*` as `/app-assets/aws-control/*.svg`, `screenshots` `/app-assets/...` | `iconPath` / `heroImage*` / `heroImageDetail*` / `screenshots` as repo-relative PNGs under `assets/` | A registry app's art is repo-relative, and the catalog's publish step refuses SVG for a non-builtin source. The PNGs were rendered from the built-in SVGs (kept beside them): the icon at 512×512 on an opaque `#ecfeff` tile with `--ico-a` / `--ico-b` fixed to `#22d3ee` / `#0e7490`, the heroes at 1200×675, the detail heroes at 1200×288. |
| `ui.pages` `[{"route": "/aws-control", "label": "AWS Control", "icon": "Cloud"}]`, page compiled into the dashboard | `ui.entry: "dist/index.mjs"` (a committed ESM bundle built from `ui/src/`), `ui.pages` `[{"route": "/apps/aws-control", "label": "AWS Control"}]`, no `icon` | An installed app ships its page as a bundle AppHost loads. The legacy `/aws-control` route and `Cloud` glyph of an ADOPTED record come from Kiro Crew's adoption pin (`legacyNav`), never from this manifest. |
| App Store copy keys in the dashboard catalogs | `l10n` block in `app.json`, one entry per shipped non-English locale | The listing copy travels with the app; it is the `apps.awsControl.manifest` subtree of `ui/i18n/<locale>.json`, kept equal by a test. |
| `"license": "MIT"` | `"license": "Apache-2.0"` | The code is Kiro Crew's, which is Apache-2.0, and so is this repository (`LICENSE`). Adoption does not compare the field. |
| No `minKiroCrewVersion` | `"minKiroCrewVersion": "0.17.0"` | The first Kiro Crew version whose every build carries App Kit level 68, the highest level this tree needs: the backend SDK's `blocking_pool` (level 68, kirodotdev/KiroCrew#50371, `_host.REQUIRED_SDK_LEVEL`), the app's own pool for the backup state writes, beside `ctx.seams` (level 66, kirodotdev/KiroCrew#49962), where the account policy is registered, the backend SDK's `AWSError` and `ArtifactNotFoundError` (level 61), `ctx.aws_cli.harden_bucket` (level 51), the `permissions.awsCli` (level 33) and `permissions.hostData` (level 39, 41 for its `export.*` entries, 67 for `export.sessions.attachments`) this manifest declares, and `ctx.is_restricted_session` (level 22). The 0.16.x release line stops at level 66, so a 0.16.0 floor would let the store offer this release there as an update that the host then refuses for the `export.sessions.attachments` entry (level 67) this manifest declares. Kiro Crew's `main` moved to 0.17.0 (kirodotdev/KiroCrew#50797) after level 68 landed, so every 0.17.0 build carries it, a prerelease included. The 0.15.x line stops at level 59, and the 0.13.x line (level 9) and the 0.14.x line (level 20) predate it, so the store does not offer this release there and a host on one of them keeps the release it has. Level 2 (`ctx.lifecycle`), the enabled switch every route checks first, came with 0.13.0. A 0.17.0 prerelease counts as 0.17.0. Kiro Crew's adoption pin of this tree also holds back a host below level 68 with its own `minAppSdkLevel` 68. |
| `deploy.profiles` (`load_registry`, `get_entry`, `resolve_profile`, `discover_aws_profiles`, `locked_registry` with `make_entry`), `aws_consent.revoke_for_profile`, `deploy.iam.policy_json(tier="drive")`, and `artifacts` (`get_default_store().list()` / `.get()`, `_validate_slug`) | `ctx.aws_profiles` (`registry`, `resolve`, `discover`, `add`, `remove`, `drive_policy`) and `ctx.artifact_library` (`list`, `read`, `is_slug`), App Kit level 39, called off the event loop | The gateway's own records, reached through the gateway under the `permissions.hostData` entries this manifest already declares (`awsProfiles.read`, `awsProfiles.edit`, `artifacts.read`). Every call re-reads the owner's grant and writes one Security Event Log row as `app:aws-control`. `add` re-reads the AWS CLI's profile names and enforces the 50-key cap under the registry's lock, so a registration lists the profiles twice (the app's own check, then the gateway's); the app drops a repeated name before it asks. `remove` withdraws every consent grant naming a removed key itself, inside the registry's lock and before the registry is saved, from the same names the app's call withdrew. The drive policy text is the same render (`tests/test_aws_control_routes_backup.py`). A refusal answers with its reason code: 403 when the grant is not declared, approved or enabled, 400 or 503 when the registry's own rules refuse, 500 when the gateway cannot read or write a store (it was an unhandled 500). The library listing leaves out an entry whose folder is a link, and a read never writes the store. |
| `aws_consent.probe_identity` (accounts, the nightly wake, the routes' account check), `aws_consent.refuse_and_log` (every paid route, the nightly wake), and `aws_consent.read_grant` with `is_granted` (the upload and recovery-read gates) | `ctx.aws_cli.probe_identity` and `ctx.aws_cli.authorize` (App Kit level 33), through `_host.probe_identity`, `_host.authorize` and, on a job thread, `_host.authorize_from_thread` | The gateway's own consent gate: the operator's recorded grant for the profile and region, and a live check that the profile still resolves to the account the grant names, logged and audited by the gateway when it refuses. A route keeps the ticket it issues for its own paid calls (`_host.consent_scope`, opened by `_guarded`), and so does a backup run. A job thread has no event loop, so it hands the coroutine to the gateway's loop (`run_coroutine_threadsafe`; `on_startup` binds that loop) and waits at most 60 seconds; no loop, a timeout or an error refuses. The upload gates judge the account the ticket names, one record the gateway verified, instead of reading the grant themselves, and their refusal no longer quotes the consent reason, which the gateway's log line and audit row carry. The probe needs the declared `sts get-caller-identity` approved: a refused probe reads unverified in the accounts listing, skips the nightly wake, and answers its reason code (403) on a route. Each probe and each ticket writes one Security Event Log row. |
| `deploy.engine.run_aws` for `aws --version` and `aws configure get` (`accounts.py`) | `ctx.aws_cli.run` (level 33) | The two entries this manifest declares for them (`--version`, and `configure get` with the four settings the frozen table allows), each writing one audit row. The gateway runs nothing for an app that is off, and switching the app off removes its account policy provider with its code, so a disabled copy never answers the seam (gap 3). |
| `deploy.engine.run_aws` and `_checked` (every S3, STS, tagging and Cost Explorer call), the app's own pinned staging directory under `aws-control-staging` with the sandbox's mask answers (`crew_home_visible_spellings`, `carveout_shadowed_by_foreign_mask`, `effective_sandbox_mode`), and `_harden_bucket` with its host-path create | `ctx.aws_cli.run` and `checked` (level 33), through `_host.run_aws` and `_host._checked`; `ctx.aws_cli.staging` (level 33); `ctx.aws_cli.harden_bucket` (level 51) | The gateway checks every argv against its frozen operation table, appends `--profile` and `--region` itself (so no call carries `--region`; tagging discovery and the presign name their region through the seam), and writes one audit row per call. A paid call (`s3`, `s3api`, `ce`) runs under the ticket the task's consent check issued and in that ticket's region, with every bucket-owner pin set to the account the ticket verified; the gateway probes the account live before it, and `_host` asks for a new ticket once the kept one is 840 seconds old (the gateway's last 900). Every upload body, preview, download and spool is staged in a directory `ctx.aws_cli.staging` cuts: private, owner-only and pinned under the gateway's masked transfer staging root, opened to that one CLI call as a window inside the mask. The gateway now places it and refuses a root beneath another masked directory, so the app no longer asks the sandbox. The gateway sends an upload body by name from there (on POSIX it opens the name itself and hands the CLI that descriptor), so a held archive descriptor is checked against the name before the upload, which then sends nothing when they differ, and again after it (`_assert_same_file`), on every platform. A download lands there and is then moved onto its destination. The drive's create and hardening go through the gateway only; the host-path fallback is gone. A refusal raises the seam's `Refused` (a `PermissionError` with its reason): a route answers it 403 with the code, as before. |
| `snapshot.snapshot_main` into the backup's staging directory, then `snapshot.prepare_redacted_copy` (with `snapshot.COMPONENTS`), the operator's upload redaction switch deciding whether the copy is redacted, and the staged archive pinned through `platform_compat` (a no-reparse open with a Windows deny-write share) | `ctx.host_exports.snapshot()` (App Kit level 41, `hostData` `export.snapshot`), through `_host.host_exports`; the staged copy pinned with the backend SDK's `open_file_no_reparse` (level 21) and `stat_owned_by_current_user` (level 22) | The gateway builds the snapshot in its own masked staging root, redacts it every time (the snapshot format's egress pass plus the active credential policy; the signing key and salt dropped; a file it cannot show clean refuses the whole export) and writes only the redacted archive into this app's `exports` folder, answering its name, size and SHA-256. The operator's upload switch no longer applies to this archive. The run copies the export into its `ctx.aws_cli.staging` directory (the one place the AWS CLI reads a body from), pins the copy and proves its size and SHA-256 are the ones the gateway answered before the fingerprints and the upload read that descriptor, and removes the export whatever happens next (only a process killed between the gateway's write and that copy leaves the redacted export there). A context without the seam, or a refusal (`not_declared`, `not_approved`, `not_enabled`, `snapshot_failed`, `redaction_failed`, `write_failed`), fails the run before anything is staged, authorized or sent, and the run's error names the code. The gateway refuses the export on Windows (its snapshot cannot stage through descriptors there), as the built-in's snapshot already failed there; the Windows deny-write share went with `platform_compat`, since no real gateway stages a snapshot there. |
| The sessions archive built in the run's own staging directory: the crew transcripts and kiro-cli's session files walked by the app's own descriptor-pinned walk (`config.paths.data_home` and `kiro_sessions_dir`, `history.SESSIONS_DIR_NAME`) and archived byte for byte; kiro-cli's conversation tables exported table-scoped by the app (the store found through `identity_stores`, read with `_sqlite_compat.sqlite3`, its log lines redacted through `platform.context.redact_log_via_context`, the read audited through `hooks.emit_internal_read_audit` as `aws_control.conversation_export`); and the nightly withheld while the operator's upload redaction switch (`snapshot_redact`) was on | `ctx.host_exports.sessions(cli=..., conversations=..., attachments=True)` (App Kit level 41, 67 for `attachments`; `hostData` `export.sessions`, `export.sessions.attachments` and `export.conversations`), through `_host.host_exports` and `backup_parts.archive_inputs._sessions_export` | The gateway walks both trees through held descriptors in its own masked staging root and leaves out a link, a hard link, a FIFO, a file over 64 MiB, a file that is not UTF-8 text and a file whose name its redactor would change; it redacts every file, adds kiro-cli's conversation tables (the two chat tables only, every text cell redacted, the read audited under core's own `apps.host_export.conversations` row), and writes only the redacted archive into this app's `exports` folder. The run asks for `cli/` and `conversations/` on the Layer B permission and its recorded scope, read once before the export and rechecked before the upload as before; stages, pins and proves the export as the snapshot path does; and records what the archive holds, counted from its members, with the gateway's reason when it left the conversation tables out and the count of entries its walk left out (`left_out` on the run record, a warning in the log, and a per-archive count the retention sweep reads). The sweep keeps its count as before and one archive more when every archive the count keeps left something out: the newest archive that left nothing out, or one built by the built-in's walk, which carried every regular file. The run asks for the chat pictures on every run. The gateway carries a session's pictures as they are, with nothing removed from them, only while the owner approves `export.sessions.attachments` for this app, only for a chat whose transcript the archive carries and that is not incognito or temporary, and only a PNG, JPEG, GIF, WebP or BMP image (a picture that is text, such as an SVG, is redacted; anything else is left out), each at most 25 MiB and 4 GiB in all, at `crew/<session>.attachments/<name>` as the built-in's walk stored them. While the entry waits for the owner, the gateway refuses that first call (`not_approved`, or `not_declared` under a manifest without it), and the run asks once more with only `attachments` changed to false: the pictures are then left out and counted in `left_out`, the one warning says they wait for the owner's approval, and the run goes on and records success. Any other refusal, and a refusal of that second call, fails the run as before, so a run asks at most twice. Nothing remembers the refusal, so an approval reaches the next run with no restart; until then the kept archive holds the last copy of the images that leaves the host. Every file is redacted now, so the operator's switch no longer withholds the nightly, and a redaction inside a provider-signed thinking block breaks that block's signature. A refusal fails the run before anything is authorized or sent, naming the gateway's code; `nothing_to_export` still reads "no session files to archive". The gateway refuses the export on Windows, where the built-in's sessions backup already refused. The Backup page says the same: the nightly sessions switch's hint says passwords and keys are taken out of the text and that pictures shared in a chat go as they are once the owner allows them for this app (the built-in's hint said the archive carries the conversations with nothing removed); the Sessions archive row says how many entries its last run left out when that is more than 0, read from `left_out` on the run record the status route already serves; and the redaction hold notice, whose `redaction_on` code nothing produces any more, is gone. |
| The page's paid-service consent card calling Kiro Crew's `/api/aws/consent` as dashboard code | The same three calls on `/api/aws/consent`, declared in `permissions.api` by its exact entry `=/api/aws/consent` | An installed page may call only the paths its manifest declares. The exact entry admits that one route and no child or neighbour, and Kiro Crew's wheel copy declares the same entry, so adoption is no widening. The route answers the dashboard owner alone and refuses every app token, so the app's backend gains no reach from it; the owner check, the account echo, the drift check and the keystone write are the host's (`tests/test_external_seams.py`, `tests/test_manifest_contract.py`). |

### On a host that lacks what the app needs

`register_routes` and `on_startup` compare the gateway with what the app needs: every
name in the backend SDK table below, and App Kit seam level 68 (`_host.REQUIRED_SDK_LEVEL`,
`blocking_pool`). If anything is missing, every
route answers 503 `host_unavailable` naming it, `on_startup` registers no seam, no job
runner and no nightly loop, and `ctx.health` says why. Nothing is served from a
stand-in. `minKiroCrewVersion` (0.17.0, the first version whose every build is at level
68) keeps a fresh install off such a gateway; the case that remains is a Kiro Crew
downgraded after adoption, where the built-in copy's own routes serve the same paths.

## The backend SDK: read by name in `backend/_host.py`

The backend reaches Kiro Crew through the hook context and the public backend SDK
only. Nothing else under `backend/` names a `kiro_crew` module, the SDK is the one
host module `backend/_host.py` names, and nothing reads the dashboard state
(`tests/test_no_host_imports.py`, which also pins this table and checks each name
against the level the SDK publishes it at). Each name is read from the running
gateway's SDK at the same moment the built-in's import ran (once at import for a
module-level import, on every call for one inside a function), with a refusing
stand-in when the gateway lacks it.

| Module | Names | What it is | The seam it needs |
|---|---|---|---|
| `kiro_crew.apps.backend_sdk` (public) | `AWSError`, `ArtifactNotFoundError`, `JobError`, `UnknownJobKind`; `atomic_write`; `blocking_pool`; `file_lock`, `open_lock_file`, `is_link_or_junction`; `open_file_no_reparse`, `stat_owned_by_current_user`; `publish_denied_reason`; `scrub_outbound`; `contains_credential_finding`, `contains_exfiltration_url` | The backend SDK's spelling of what the built-in imported from `deploy.engine`, `artifacts`, `apps.job_sdk`, `atomic_write`, `platform_compat`, `publish_governance`, `security` and `deploy.scan`: the error classes the gateway's seams raise (the gateway's own objects), and call-time delegates to the same functions. The no-reparse open and the ownership check pin the staged backup archive. `scrub_outbound` is the one outbound redaction pass (the baseline, then the active policy, then blocked links) every preview, listing name, label, error body and retention log line goes through; the retention log lines take it through `_redact_log_text`, which writes a fixed placeholder when it raises. The two content checks are the Library push's refusals. `blocking_pool` builds the app's own bounded pool the backup state writes run on (`backend/state_pool.py`), so a long wait for the backup state never holds the gateway's shared pool | None: this is the seam. `blocking_pool` is level 68 (kirodotdev/KiroCrew#50371), the error classes are level 61 (kirodotdev/KiroCrew#48377), the rest level 22 or below |

### Copied from Kiro Crew

What the built-in took from Kiro Crew that is plain data, or a helper with no policy of
its own, is the app's own copy, so it is not in the table above.
`tests/test_copied_host_values.py` holds each copy equal to the pinned Kiro Crew's: the
data by value, the TLS-only statement byte for byte as the drive serializes it into the
bucket policy, the facade mirror as code, and every other helper by its answers on the
same inputs (the stderr trim apart, as its row says). When that test fails, Kiro Crew changed the original, and the copy follows.

| Copy | Kiro Crew original |
|---|---|
| `backend/aws_values.py`: `SERVICE_S3`, `SERVICE_COST_EXPLORER`, `PROFILE_RE`, `credential_source` | `aws_consent`: `SERVICE_S3`, `SERVICE_COST_EXPLORER`, `_PROFILE_RE`, `credential_source` |
| `backend/aws_values.py`: `REGION_RE`, `now_iso` | `deploy.profiles`: `_REGION_RE`, `now_iso` |
| `backend/aws_values.py`: `DEFAULT_REGION`, `TAG_MANAGED`, `DENY_INSECURE_TRANSPORT_SID`, `deny_insecure_transport_statement`, `trimmed_stderr` | `deploy.engine`: `DEFAULT_REGION` (also `deploy.profiles.DEFAULT_REGION`), `TAG_MANAGED`, `DENY_INSECURE_TRANSPORT_SID`, `deny_insecure_transport_statement`, `_trimmed_stderr`. The copy scrubs with the backend SDK's `scrub_outbound`, read at call time, before it trims, and answers the gateway's withheld placeholder when the scrub raises, so each caller still raises its `AWSError`. Its test compares it with the engine's on text with nothing to remove, and on a credential checks it removes what the engine removes, before the cut |
| `backend/_facade_mirror.py` | `_facade_mirror`, the same code below the module docstring |
| `backend/loop_lock.py` | `loop_lock.LoopBoundLock`, apart from one warning's wording |
| `backend/body_numbers.py` | `dashboard.body_numbers.body_int` |

## UI

The page is `ui/src/`, ported from `website/src/apps/aws-control/` with the same
markup, class strings and behaviour. `npm run build` in `ui/` writes the committed
`ui/dist/index.mjs`; CI rebuilds it and fails on a difference. Every dashboard module
the page imported is replaced under `ui/src/host/`:

| Built-in import | Here |
|---|---|
| `components/ui` (`Btn`, `Badge`, `Card`, `CardTitle`, `StatCard`, `Skeleton`, `ContentSkeleton`, `EmptyState`, `Input`, `SearchInput`, `Toggle`), `Clickable`, `SegmentedControl`, `ErrorNotice` | The same components from `@kirocrew/app-sdk/ui` |
| `IconButton`, `FilteredEmpty`, `PanelSectionHeader`, `Checkbox` (`components/ui`) | Restated in `host/ui.tsx` with the same markup; `IconButton` shows its label as a native tooltip instead of the dashboard's instant tip |
| `components/ui/dropdown-menu` (Radix) | `host/dropdown.tsx`: the same five parts and props, a `role="menu"` list that opens on a primary press or Enter / Space / ArrowDown, closes on Escape, an outside press or a choice, and returns focus unless `onCloseAutoFocus` prevents it. No portal and no edge flipping |
| `AwsConsentGate` and `api/client` (`awsConsent`, `grantAwsConsent`, `revokeAwsConsent`) | `host/AwsConsentGate.tsx`, the same component, over `host/coreApi.ts`, which calls Kiro Crew's `/api/aws/consent` |
| `api/client` `artifact(slug)` and `library/ArtifactThumbs` (`WidgetThumb`, `ContentThumb`, `ImageThumb`, `WebAppThumb`) | Not available to an installed app: a Library card shows its kind's glyph and label instead of a live preview |
| `library/LibraryTable` (`LibraryTableHead`, `PINNED_SURFACE`) | `host/LibraryTable.tsx`, the non-sorting head the drive's tables use |
| `ContentRenderer` / `FileRenderers` (`detectFileType`) | `host/ContentRenderer.tsx` / `host/FileRenderers.ts`: markdown and code through the SDK's `MarkdownRenderer`, JSON pretty-printed, CSV/TSV as a table, everything else (HTML included) as source text |
| `app-sdk/appQuery`, `app-sdk/viewState` (built-in-only) | `host/appQuery.ts`, `host/viewState.ts`: the same keys under the fixed `aws-control` namespace |
| `react-router-dom` (`useLocation`, `useNavigate`, `Link`) | `host/router.ts`: the built-in's `/aws-control/<pane>` spelling, kept as the real path on an adopted copy's legacy route and carried as `?pane=<pane>` on a fresh install's `/apps/aws-control` (whose route takes no sub-path); a link to a dashboard route goes through the SDK's `useNavigate` |
| `react-i18next` `Trans`, `i18n/t` | `host/Trans.tsx`, `host/i18n.ts` over the app's own catalogs (`ui/i18n/<locale>.json`: the `apps.awsControl`, `components.awsConsentGate` subtrees and three `components.ui` keys, copied from Kiro Crew for all 13 dashboard locales) |
| `i18n/format` | `fmtNumber`, `fmtCurrency`, `fmtDate`, `fmtRelative` from `@kirocrew/app-sdk`; `fmtBytes` restated over `fmtNumber` |
| `utils/errorReport` | `host/errorReport.ts`, the journal half (record, find, redact). The page passes each failure's report to the SDK's `ErrorNotice` explicitly, so the host's "ask the agent" hand-off still carries the endpoint, status and code |
| `utils/clipboard`, `hooks/*` (`usePersistedString`, `useDialogFocusTrap`, `useScrollEdges`, `useMenuOpensDialog`, `useNearViewport`, `useIsMobile`), `RadioChipGroup`, `NavBackBar`, `subNavParams` | Restated under `host/`; the focus trap's IME latch is reduced to the native `isComposing` check |

## Tests

| Built-in test | Here | Change |
|---|---|---|
| `test/test_aws_control_*.py` (29 files) and their helpers | `tests/` | Imports moved to `backend.*`; the route-table builders read `register_routes(ctx)` records (`tests/harness.py`); patches of `is_owner_dashboard_request` patch `_owner_refusal`; the owner refusal asserts `owner_only`; the hook tests start with a context at `_host.REQUIRED_SDK_LEVEL`; the composition guards scan this repository's layout. |
| `test/test_core_aws_control_decoupling.py` | (stays in Kiro Crew) | It checks that core does not import the app. |
| `src/.../aws_control/tests/test_aws_control_windows.py` | `tests/test_aws_control_windows.py` | Reads this repository's manifest; the discovery case serializes the parsed manifest instead of built-in discovery. |
| `crew/runtime/container_tests/` | (in Kiro Crew, `src/kiro_crew/crew_image/runtime/container_tests/`) | Kiro Crew owns the crew container runtime (kirodotdev/KiroCrew#49967), so its suite runs in Kiro Crew's own crew container lane. |
| (none) | `tests/test_no_host_imports.py`, `tests/test_manifest_contract.py`, `tests/test_external_seams.py` | No `kiro_crew` import outside the shim and the table pinned; the manifest's parity with the built-in, the bundle's imports, hooks that resolve, no model id; the route records, the lifecycle and owner gates, `ctx.job`, `ctx.audit`, `ctx.data_dir`, the seam registration, and the consent card's exact entry. |
| (none) | `tests/test_aws_control_backup_snapshot_export.py` | The snapshot backup uploads the gateway's redacted export and nothing else: the uploaded bytes are the export's, a real snapshot leaves with its credential masked, the export is removed after every run, and a missing seam, a refusal, an answer that names no export, a copy that is not the export and a link at its name all fail the run with nothing sent. |
| (none) | `tests/test_aws_control_backup_pictures.py` | The sessions backup carries the chat pictures through the gateway's export: each raster picture byte for byte on one call, a picture that reads as text redacted, anything else left out and counted, and an incognito or temporary chat's pictures kept out. With the entry held, each run asks twice, succeeds, carries no picture and writes one denied and one allowed audit row; an approval reaches the next run with no restart; any other refusal fails the run with nothing sent, and a restored archive holds each picture as it was stored. |
| The sessions archive's walk and conversation export tests (`test_aws_control_backup_conversations.py`, and the walk cases in the hardening, ownership, Windows and nightly suites) | The same files under `tests/` | They run `run_sessions_backup` over the gateway's real sessions export, pointed at the test's own trees and store (`harness.session_trees`, `harness.conversation_store`), and assert what was pushed and recorded; the store-lookup cases ask the gateway's own lookup. Tests of code that is gone (the app's scratch-file pin and scratch root, and the redaction switch's gap) are removed, and the switch cases now pin that it no longer withholds the nightly. |
| (none) | `tests/test_copied_host_values.py` | Every value and helper the app copies from Kiro Crew equals the pinned Kiro Crew's. The stderr trim test in `tests/test_aws_control_app_hardening.py` calls the app's copy. |
| `website/src/apps/aws-control/*.test.*` and the three `website/src/test/DrivePage.*` suites | `ui/tests/` | Run by vitest against stand-ins for the host SDK (`ui/tests/stubs/`). The preview suite asserts this page's renderer (fenced code to the host's markdown renderer, HTML shown as source, JSON pretty-printed) where the built-in's asserted the dashboard's viewers; the error-surface suite asserts the report the page hands the host's notice; the two `msw` suites use a local server. |
| (none) | `ui/tests/hostAdapters.test.tsx` | Sub-routes on each mount, the consent calls' paths and their two services, the menu, the built-in's view-state key and query namespace, the catalogs' fallback. |

`python -m pytest` runs the backend suite, and the UI suite adds 450. All run offline.

## Remaining gaps

1. **Private host functions.** Closed: the restricted-session predicate is
   `ctx.is_restricted_session` and the seam registry is `ctx.seams`, so the backend
   names no private Kiro Crew module. The backend SDK's names are public, and
   `tests/test_no_host_imports.py` still fails on a rename in the pinned Kiro Crew.
2. **Core still names the app.** None of these is in this repository, and each is
   correct only while the app is installed as `aws-control`:
   - the `aws_control.conversation_export` row of the sensitive-store read allowlist in
     `kiro_crew/hooks.py`. This copy no longer reads kiro-cli's store (the gateway's
     sessions export does, under its own `apps.host_export.conversations` row), so that
     row serves only the built-in;
   - the `apps/aws-control/data` and `aws-control-staging` sandbox leaves
     (`sandbox_leaves.py`, `security/paths_lists.py`, `sandbox_precreate.py`,
     `sandbox_aliases.py`). App-declared credential masks (#32652, in flight) would let
     the data-directory mask move into this manifest. This copy no longer stages
     anything under `aws-control-staging` (it stages in the gateway's own transfer
     staging root, through `ctx.aws_cli.staging`), so that leaf serves only the
     built-in;
   - `s3` and `ce` in `aws_consent.GATED_SERVICES`;
   - the `security_posture*.py` rows that exempt or classify the built-in's files by
     their built-in paths, which do not cover this copy once it is installed elsewhere;
   - in the dashboard: `AwsConsentGate` and the `apps.awsControl` catalogs (shared with
     the built-in page), the `builtinRegistry` route, the App Store catalog entry, the
     `website/scripts/capture-aws-control*.mjs` and related capture scripts.
3. **Core features served by this app's seams.** The consent cards' and the composer's
   account policy (`aws_account_policy`) ask a seam this app registers from
   `on_startup` through `ctx.seams`, so only in the gateway process and only while the
   app is loaded: a disable removes it. The built-in's `seams.py` answered in every
   process and whether or not the app was on (its default is off). While the wheel
   still ships the built-in, that copy holds the seam and its provider answers; once
   the built-in is removed, a CLI process or a host with the app off gets `None`, so the
   consent card names the AWS default chain and the composer's pill reads
   unavailable, which is what Kiro Crew's level 66 contract states for a provider
   registered from a context. Another enabled app can also hold the seam while this
   one is off, and this app's later registration is then refused and reported in
   `ctx.health`. The built-in's other two seams are no longer asked: the MicroVM
   lane builds its image from Kiro Crew's own `kiro_crew.crew_image` instead of asking
   `crew_runtime` (kirodotdev/KiroCrew#49967), and core stages the MicroVM control
   calls' secrets in its own directory instead of asking `transfer_staging`.
4. **The crew image producers.** Closed: the crew container runtime, the producers,
   the planner and the workflow that runs them are Kiro Crew's own
   (`src/kiro_crew/crew_image/`, kirodotdev/KiroCrew#49967), so the crew images are
   built from Kiro Crew's tree and this repository carries no crew tree.
5. **Execution trust.** A built-in's in-gateway Python is exempt from the third-party
   execution gate. This copy's hooks load only when the operator trusts it. For an
   existing user Kiro Crew's adoption writes that grant for this repository; a fresh
   install goes through the normal trust dialog.
6. **Audit attribution.** `ctx.audit.record` has no actor field, so a row no longer
   says whether the owner or the nightly schedule caused it (the built-in wrote
   `caller="dashboard-owner"` / `"aws-control-nightly"`), and the operation reads
   `aws-control.<op>` instead of `aws_control.<op>`.
7. **The consent card's route.** The page calls Kiro Crew's own owner-only
   `/api/aws/consent` through the exact entry `=/api/aws/consent`, which Kiro Crew's
   wheel copy declares too, so an adoption pin may name a commit with this entry only
   on a Kiro Crew whose wheel copy declares it. The route serves every paid service
   Kiro Crew gates, and an entry cannot name a query value, so the card itself asks
   only for `s3` and `ce`, as the built-in page did, and sends nothing for any other
   (`host/coreApi.ts`, `ui/tests/hostAdapters.test.tsx`).
8. **Page pieces the SDK does not offer.** Library cards show a kind glyph instead of
   the gallery's live preview (the artifact API and the thumbnails are not open to an
   installed app); file previews have no JSON tree, JSONL stream, sandboxed HTML page,
   Excalidraw scene or Pierre code viewer (markdown and code go through the host's
   markdown renderer; HTML is shown as source, never rendered); menus have no portal
   or edge flipping; the dialog focus trap's IME latch is the native check only; a
   fresh install's panes ride in `?pane=` because `/apps/:name` takes no sub-path.
9. **Styles.** The page keeps the built-in's Tailwind utility class strings, which
   render because the dashboard's stylesheet carries them while the compiled built-in
   page ships. Removing that page from Kiro Crew needs the host to keep those
   utilities (or the bundle to carry its own CSS) first.
10. **Store listing localization, sidebar icon, themeable icon, author.** As for the
    other ports: the catalog's publish step does not carry `l10n` yet; the `Cloud`
    glyph and `/aws-control` route come only from the adoption pin's `legacyNav`; the
    raster icon has fixed colours; `"author": "kirocrew"` is attributed on the catalog
    row.

11. **A backup in flight when the app is switched off.** Disabling unloads the app's
    modules (`apps/module_loader.unload_app_modules`), which the built-in's never were.
    A snapshot started just before a disable fails on both: the built-in's run ends
    `aws-control is shutting down; upload refused`, the adopted copy's ends `No module
    named '_kirocrew_app_aws-control'` (reproduced on Kiro Crew `46f62deab7`). Either
    way nothing is uploaded, and the disable removes the app's job records, so the page
    shows the same thing after the next enable. Only the reason in the gateway log
    differs.
12. **Reinstalling after uninstall on a Kiro Crew that still ships the built-in.**
    Fixed in Kiro Crew: on `46f62deab7` an App Store reinstall after uninstalling the
    adopted copy registers every route from the installed tree, `on_startup` runs, and
    the kept `data/` is read back (the earlier run on `6d07df11cf` failed route
    registration with `'AppContext' object has no attribute 'router'`).

## Adoption smoke

Latest run, on an isolated loopback Kiro Crew at `46f62deab7` (the built-in present,
its `app.json` version raised to this repository's, as the pin release does) with
`KIROCREW_HARNESS_ADOPTION_PINS` naming the row `scripts/adoption_pin.py compute
--min-sdk-level 2` printed for the pinned commit (its codeload archive as
`harnessArchive`) and the AWS command line tool pointed at a local stand-in:

1. The built-in was enabled and given state: three registered profiles, the `s3` and
   `ce` confirmations, a drive with one file, a share link, the nightly backup on (it
   ran once), and an install label.
2. STAGE staged the pin from the archive; the next start's APPLY moved the record to
   `origin=registry` at the pinned commit, still enabled. `data/`, the approved grants,
   the consent grants, the deploy profile registry, the crons, the agent specs and the
   MCP registrations were byte for byte the same; the built-in has no `.app_secret`
   and none was created. Besides the swapped tree and the record, the only new state
   is the trust grant and the adoption marker for the pinned repository.
3. The `/aws-control` route rendered the adopted bundle in a real browser with the
   seeded accounts, drive, share link, nightly backup and both confirmations; the
   app row carried `legacyNav` `/aws-control` / `Cloud`; the host's own consent card
   (`/api/aws/consent`) answered `granted` through the adopted copy's account policy,
   and kept answering while the copy was disabled and after it was uninstalled.
4. With the catalog row switched to this repository at the pinned commit, an update
   was a no-op (`v0.1.2 -> v0.1.2`, same commit, `data/` unchanged, still adopted),
   twice. Disable took the routes down and enable brought the same listing back.
   Uninstall kept `data/` and the name stayed released across a restart; an App Store
   reinstall (after the trust prompt) came back disabled as every store install does,
   and on enable served the kept accounts, drive and share link, also after a restart.

The one earlier run, on `6d07df11cf` at commit `513c4cf`, is where gaps 11 and 12
were first seen.

## What Kiro Crew keeps doing

The release that adds adoption still ships the built-in. A user's built-in record
moves onto this repository at the commit Kiro Crew pins; a record that cannot move
keeps running the built-in copy, unchanged. Removing the built-in from Kiro Crew is a
later release, after gaps 2, 3 and 4 above are closed.

## Release handoff: one commit for both pins

1. Push the port here and let CI go green. Call the full 40-hex SHA `C`.
2. In the Kiro Crew release PR that adds the pin, run
   `python3 scripts/adoption_pin.py compute <this URL> C --min-sdk-level 68` and add the
   row it prints (with `legacyNav` `{"route": "/aws-control", "icon": "Cloud"}`) to
   `src/kiro_crew/apps/adoption-pins.json` (`compute` writes `1` without the flag; this
   copy builds its backup state pool through the backend SDK's `blocking_pool`, App Kit
   level 68, above `ctx.seams` at 66, where it registers its account policy, the
   backend SDK's error classes at 61, `ctx.aws_cli.harden_bucket` at 51,
   `permissions.hostData` with `export.sessions.attachments` at 67 and its other
   `export.*` entries at 41, `awsCli` at 33,
   `ctx.is_restricted_session` at 22 and `ctx.lifecycle` at 2, and `verify` refuses a pin
   below the level the tree uses, so a host below level 68 keeps the built-in); then
   `python3 scripts/adoption_pin.py verify`.
3. The KiroCrewApps row for `aws-control` switches to `"type": "git"`, this URL,
   `"ref": "C"`, never a branch name.
4. Check both name the same `C` and that GitHub serves it.
