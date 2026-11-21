# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/1b5d4bba-7e19-410a-a27a-0c5cf7526634/sha256-122c5fbbb4a5e4f27d70197b3__Ebb4nut/steps/validator/verifier/reward-details.json

- The /health endpoint decides whether Whisper is downloaded by looking only at one hard-coded model (large-v3-turbo), so when a different registered Whisper model is the one downloaded or selected, the health report says Whisper is missing.
- The transcription endpoints call the blocking Whisper function directly inside async handlers, so a transcription freezes the sidecar's event loop and every other request (health checks, status polls) stalls until it finishes.
- When scanning the model cache raises, the failure is logged but the 'not downloaded' result is still stored in the 30 second cache, so a transient error makes an installed model look missing for the next 30 seconds.
- An unknown Whisper model name is silently used as a Hugging Face repo id instead of being rejected, so a typo or a stale saved setting makes the sidecar try to download and load an arbitrary repository.
- The new delete-model command builds the sidecar URL by pasting the frontend-supplied model name into the path with no validation, so a name containing path segments reaches other sidecar routes with the DELETE method (for example a voice profile), outside the model routes the command is meant for.

## files/2502a79f-e307-4386-a4e2-187338930b41/sha256-86146488ac43d5a4219017b21__2osPLLp/steps/validator/verifier/reward-details.json

- Stop serializing OAuth secrets into static config

`sync_to_static` now writes the full `AppConfig` to `static/_config.json`, which includes Google `client_secret`, `refresh_token`, and access tokens. That file is directly fetched by the web app (`fetch('/_config.json')`), so anyone who can access the served app can read those credentials, and static-site builds can also package them into deployable artifacts. This is a security regression from the prior redaction logic and should be reverted by excluding sensitive fields from static assets.

## files/34da75a6-0dc9-4207-a2bf-5dacd20ff039/sha256-af24bdf9d401282828002ef6f__cVB9Rwx/steps/validator/verifier/reward-details.json

- If recording is cleaned up while the region selector is open (for example the shared screen ends), the pending selection promise is dropped without being settled, so the start call never returns and the record button stays disabled.
- Cancelling the region selection rejects the pending promise with no reason, so the start flow throws an undefined error and the user sees an 'undefined' error message.
- The config commands were made async but still do blocking keychain and file I/O directly on the async runtime, so they can stall other tasks.
- If the user cancels the screen picker (or capture fails) after the app window was minimized, the error path never restores the window, so the app stays minimized.
- The Record Region / Cancel toolbar is placed a fixed distance above the selection, so a selection near the top edge pushes it off screen and the selection cannot be confirmed.

## files/3bb8486a-d5b9-4a32-a2ec-eb09b636f089/sha256-fce0b51e241d793385ce216a9__22ijt6s/steps/validator/verifier/reward-details.json

- The profile id from the request URL is joined into file paths and used for recursive deletion with no validation, so an id like '..' can read or delete directories outside the profiles folder.
- The cached voice prompt is loaded with PyTorch's loader in its unrestricted mode, which unpickles arbitrary objects from a file in the cache directory.
- The YouTube extraction endpoint passes any user-supplied URL straight to yt-dlp with no scheme or host check, so the sidecar can be made to fetch arbitrary URLs.
- Two sidecar endpoints read any file path the caller names (the transcribe-from-path and the add-sample-from-path routes) without restricting it to the data or temp directories, so they can be used to copy arbitrary readable files into a voice profile or to transcribe them.
- Generation records are kept in an in-memory dict forever and their audio files are never deleted, and the work queue is unbounded, so a long session grows memory and disk without limit.
- The Rust side health-checks the sidecar with a 2 second timeout before every proxied call and kills and restarts it when the check fails, but the Python server can be too slow to answer /health while it is busy with ML work (transcription runs directly on the event loop; generation and model loading run in a worker thread but compete for the interpreter), so a long-running job is killed and restarted mid-run by the next status poll.
- The model download command reads the whole progress stream into one string before parsing it, so progress events reach the UI only after the download has finished.
- The webview's content security policy does not allow audio from the local sidecar address, so playing generated audio in a production build fails even though it works in development.
- The sidecar is meant to be frozen with PyInstaller but its entry point never calls the multiprocessing freeze-support call before the heavy imports, so child processes spawned by torch re-run the whole server start-up and the frozen build silently misbehaves.
- The generic proxy command forwards any path the frontend names to the sidecar and treats any unknown HTTP method as GET, so frontend code can reach every sidecar endpoint, not just the ones the app uses.
- The model download call goes through the generic JSON proxy and parses the reply with JSON.parse, but the download endpoint answers with a server-sent-event stream, so every model download from the UI fails with a JSON syntax error.
- The YouTube download passes no playlist or retry limits to yt-dlp, so a playlist or channel URL makes it work through every entry with no download cap and no socket timeout.
- Transcription loads a different Hugging Face repository than the one the model download endpoint fetches and the status check reports: the download map points Whisper at the mlx-community repository while the transcribe function loads the openai one, so the model the setup step downloads is never the one transcription uses, and the first transcription has to fetch another model on its own.

## files/814519ac-07c7-449c-8885-0029ca1d0672/sha256-db8a2b117de4b8bbce3c0fc4b__hJyDR2j/steps/validator/verifier/reward-details.json

- Load Tauri config even when API key is empty

This branch only accepts `get_config` results when `tauriConfig.elevenlabs_api_key` is truthy, so valid app-data settings (for example `output_dir`, preferences, or Drive metadata) are discarded whenever the key is blank or intentionally cleared. In that case startup falls through to static/localStorage instead of using the persisted Tauri config, which regresses config durability compared to previous behavior where app-data config was always loaded.
- Accept static bridge files without an API key

The static fallback now requires `data.elevenlabs_api_key`, but `sync_to_static` intentionally writes `_config.json` with an empty API key (`"elevenlabs_api_key": ""`) to avoid exposing secrets. As a result, browser/Tauri-fallback loading will skip the synced static file and lose non-sensitive bridged settings (voices/preferences/output dir) that were previously imported from `static/_config.json`.

## files/a58ec37d-eb0c-434a-b921-0e69558d0a03/sha256-e2a0911ffebfdb98d38c98713__y9kc6i5/steps/validator/verifier/reward-details.json

- If reading the keychain fails for any reason other than 'no entry', the code treats it as an empty vault and returns the config with blank secrets; the frontend then holds blank secrets and its next save writes them back, overwriting every stored secret with blanks.
- The migration of old plaintext secrets into the keychain only triggers when the ElevenLabs key or the access token is set, so a config holding only the Drive client secret or refresh token is never migrated and keeps those secrets in config.json.
- After moving secrets to the keychain the code rewrites config.json to strip them but ignores a failed write, and it has no completion marker, so the plaintext secrets can stay on disk and the migration reruns on every config load.
- The dev-mode sync of the config to static/_config.json returns early when the API key is empty, but it is always called with the already-sanitized config whose key is empty, so the sync never happens.
- The change removes automatic public sharing of uploaded recordings from the Rust Drive upload, but the browser upload path in the preview page still makes every uploaded file readable by anyone with the link.
- The webcam bubble stops all webcam tracks when it is destroyed, but the recorder's compositor owns and still uses that stream, so unmounting the bubble during or right after a recording kills the webcam feed.
- The path allowlist for reading recordings compares the canonicalized request against un-canonicalized directories, so on macOS, where the temp directory sits under the /var symlink, every file in the app's own temp recording directory is refused and the preview cannot load a fresh recording.
- get_config and save_config are plain synchronous Tauri commands that do blocking keychain and file I/O, so they run on the main thread and freeze the window while the keychain answers.
- The allowlist for reading files accepts any path under the system temp directory, so the webview can read any other app's temp files, not just this app's recordings.
