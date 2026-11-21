# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/1455045c-6cec-4e89-86db-951d1ceb9d2a/sha256-122c5fbbb4a5e4f27d70197b3__LrVH6Ah/steps/validator/verifier/reward-details.json

- The /health endpoint decides whether Whisper is downloaded by looking only at one hard-coded model (large-v3-turbo), so when a different registered Whisper model is the one downloaded or selected, the health report says Whisper is missing.
- The transcription endpoints call the blocking Whisper function directly inside async handlers, so a transcription freezes the sidecar's event loop and every other request (health checks, status polls) stalls until it finishes.
- When scanning the model cache raises, the failure is logged but the 'not downloaded' result is still stored in the 30 second cache, so a transient error makes an installed model look missing for the next 30 seconds.
- An unknown Whisper model name is silently used as a Hugging Face repo id instead of being rejected, so a typo or a stale saved setting makes the sidecar try to download and load an arbitrary repository.
- The new delete-model command builds the sidecar URL by pasting the frontend-supplied model name into the path with no validation, so a name containing path segments reaches other sidecar routes with the DELETE method (for example a voice profile), outside the model routes the command is meant for.

## files/170db9f6-ce41-4352-b3d3-c4b28021b0c3/sha256-6580af8622fb7e8bfad75540e__SV7qoph/steps/validator/verifier/reward-details.json

- Unregister widget event listeners after recording ends

`handleRecord` adds new global `listen('recording-stop'/'recording-cancel')` handlers on every recording start but never calls the returned unlisten callback, so after multiple recordings in one app session each widget click triggers `handleStop`/`handleCancel` multiple times. In practice this can race state transitions and produce spurious "No active recording" failures on later sessions because stale listeners from prior runs remain active.
- Mark Drive disconnected in redacted static config

The redacted `_config.json` now clears all Google Drive credentials/tokens but still exports `connected: true`, which puts browser mode into an unrecoverable state: UI treats Drive as connected, upload uses an empty access token, refresh then fails due missing refresh token, and browser settings cannot re-run OAuth (it explicitly requires desktop). This turns a previously usable browser flow (desktop-auth then browser upload) into a persistent failure once sync runs.

## files/2d02c9f4-a69b-4c7a-aba3-e05a913eba95/sha256-143315cac5f2b69b756cba392__vNo5LBr/steps/validator/verifier/reward-details.json

- `send_with_timeout` only times the request head, leaving body reads unprotected.

Wrapping only `.send()` in `tokio::time::timeout()` stops once the `Response` exists; every later `.text()`, `.json()`, and `.bytes()` read is still unbounded. A stalled sidecar body will hang `poll_and_download()` and `get_generation_audio()`. This is a regression from the old reqwest request-timeout behavior, which covers both the request headers and complete response body reading.

Use `RequestBuilder::timeout()` instead, which applies timeout protection from connection start through entire response body consumption:
- `starting` is still racy; two callers can launch two sidecars.

`ensure_running()` reads `starting`, but `start_sidecar()` flips it in a separate critical section. The background startup task in `src-tauri/src/lib.rs:54-58` can overlap with a foreground `ensure_running()`, so both paths can observe `false`, both spawn, and whichever finishes last overwrites `child`/`port`. Please make the check-and-set atomic in one place before any spawn happens.

Also applies to: 304-346
- Namespace these selectors before applying them globally—verified collisions with existing routes.

The added CSS rules for `.header`, `.section`, `.provider-toggle`, and `.provider-btn` are already in use across other routes:
- `.header` in preview route
- `.section`, `.provider-toggle`, and `.provider-btn` in home route

Moving these from scoped styles to the global stylesheet will apply the settings/create-voice styling to these routes unintentionally. Prefix or scope these selectors (e.g., `.create-voice-header`, `.settings-header`) before placing them in `app.css`.
- This only fixes one blob-URL leak path.

`generatedAudioUrl` is revoked before regeneration, but it is still cleared without cleanup when the user goes back to step 3 (Line 566) or leaves the page. Now that `src/lib/voicebox.ts:123-126` returns `blob:` URLs, every path that drops the string needs to revoke it.

## files/33cd64eb-e61d-432f-8c49-4f15eb47b58e/sha256-bbaf4a1f4947c8e3f2a1f44ad__KrLJHbu/steps/validator/verifier/reward-details.json

- Guard shell open with granted permission

Calling `invoke('plugin:shell|open', { path: driveLink })` here will fail in Tauri unless the `shell:allow-open` capability is granted, and this repo’s `src-tauri/capabilities/default.json` currently only grants `shell:allow-execute`, `shell:allow-spawn`, and `shell:allow-kill`. Because the `<a>` was replaced by a `<button>`, a denied invoke leaves users with a non-functional Drive link in desktop builds instead of falling back to navigation.

## files/778081e6-008d-4cd7-8a2d-21b49cfcb830/sha256-db8a2b117de4b8bbce3c0fc4b__gzFg9o2/steps/validator/verifier/reward-details.json

- Load Tauri config even when API key is empty

This branch only accepts `get_config` results when `tauriConfig.elevenlabs_api_key` is truthy, so valid app-data settings (for example `output_dir`, preferences, or Drive metadata) are discarded whenever the key is blank or intentionally cleared. In that case startup falls through to static/localStorage instead of using the persisted Tauri config, which regresses config durability compared to previous behavior where app-data config was always loaded.
- Accept static bridge files without an API key

The static fallback now requires `data.elevenlabs_api_key`, but `sync_to_static` intentionally writes `_config.json` with an empty API key (`"elevenlabs_api_key": ""`) to avoid exposing secrets. As a result, browser/Tauri-fallback loading will skip the synced static file and lose non-sensitive bridged settings (voices/preferences/output dir) that were previously imported from `static/_config.json`.

## files/7f5ac0f0-df8b-4de4-8701-713e2db23bad/sha256-beff0a40ff3e72fa5ccea9386__XDZ5xVB/steps/validator/verifier/reward-details.json

- The commands that open a file and reveal it in Finder act on any path the frontend sends, with no check that the path is inside the recordings folder, unlike the delete command beside them.
- For the local provider the metadata file stores the voice profile's opaque id as the voice name, so the library shows an id like a UUID instead of the voice name.
- The status bar shows the local voice profile's id as the voice label instead of its name.
- The change removes the settings page's save-and-back step, which was the only thing that saved several settings: adding, removing or changing the default voice, and edits to the output folder, API key and Google Drive credential inputs, now only change in-memory state and are lost on restart unless some other control happens to save.
- The new library resolver says it mirrors the pipeline's output-folder fallback but does not: when the configured output folder is empty the pipeline's own (older) fallback creates nothing and writes the video into the current working directory, while the library lists the default folder, so the two disagree and the recording does not appear. The pipeline was not switched to the shared resolver.
- After a successful Drive upload the code updates the recording's metadata file only if it exists and parses; write failures are discarded, so the Drive link is silently not recorded.

## files/969dff18-d204-495a-a760-67dc82399e2c/sha256-fce0b51e241d793385ce216a9__5RD3aUP/steps/validator/verifier/reward-details.json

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

## files/993dbb7f-cad2-4aad-ac16-0805f0331221/sha256-af24bdf9d401282828002ef6f__ECJc5RE/steps/validator/verifier/reward-details.json

- If recording is cleaned up while the region selector is open (for example the shared screen ends), the pending selection promise is dropped without being settled, so the start call never returns and the record button stays disabled.
- Cancelling the region selection rejects the pending promise with no reason, so the start flow throws an undefined error and the user sees an 'undefined' error message.
- The config commands were made async but still do blocking keychain and file I/O directly on the async runtime, so they can stall other tasks.
- If the user cancels the screen picker (or capture fails) after the app window was minimized, the error path never restores the window, so the app stays minimized.
- The Record Region / Cancel toolbar is placed a fixed distance above the selection, so a selection near the top edge pushes it off screen and the selection cannot be confirmed.

## files/9bd611b9-64f8-41a3-82ff-d7e8e3006581/sha256-86146488ac43d5a4219017b21__fNMiCcK/steps/validator/verifier/reward-details.json

- Stop serializing OAuth secrets into static config

`sync_to_static` now writes the full `AppConfig` to `static/_config.json`, which includes Google `client_secret`, `refresh_token`, and access tokens. That file is directly fetched by the web app (`fetch('/_config.json')`), so anyone who can access the served app can read those credentials, and static-site builds can also package them into deployable artifacts. This is a security regression from the prior redaction logic and should be reverted by excluding sensitive fields from static assets.

## files/ce6cb8c8-0bea-4fb9-b542-f296578d47e3/sha256-4d4290e11b36bb8251e13eea8__y3ESp4r/steps/validator/verifier/reward-details.json

- Clamp repaired zero-duration words to the next real timestamp.

This rebuilds degenerate words by repeatedly adding `avg_gap + avg_duration`, but it never caps the run against the next non-degenerate `start`. A zero-duration cluster in the middle of a phrase can therefore spill past the next anchored word, and `pad_audio_to_match_timing()` will then clamp that negative gap to zero and lose the pause entirely. Distribute the repaired run inside the available window up to the next real timestamp instead of extending it unboundedly.
- Case-sensitive extension check may cause `.MP4.mp4` suffix for uppercase extensions.

The `ends_with(".mp4")` check is case-sensitive, but the frontend strips the extension case-insensitively (`/\.mp4$/i`). If a filename is `video.MP4`, the frontend passes `"video"`, and this works. However, if a user types `video.MP4` directly (with uppercase), it won't match `ends_with(".mp4")` and will become `video.MP4.mp4`.
- Backend SSE buffering prevents live progress updates.

The frontend `downloadModel()` now relies entirely on `Channel` callbacks, but the backend at `src-tauri/src/models.rs` buffers the entire SSE response with `response.text().await` before processing it. This means all progress events are queued and sent only after the download finishes, causing the UI to hang silently until completion. The Rust handler must stream the response body incrementally rather than buffering it.

## files/df450118-de4e-49f7-9811-dc8f69bf7d4f/sha256-0df67cab55b68cd09d8b5e172__dHCD6Up/steps/validator/verifier/reward-details.json

- The voice-conversion request sent to the sidecar omits the original video duration, so the sidecar skips padding and the converted audio comes out shorter than the video and cuts off early.
- The path check that is meant to confine file reads to allowed directories compares string prefixes, so a sibling directory that shares a prefix with an allowed one (for example 'data-evil' next to 'data') passes.
- The cached voice prompt is loaded in torch's restricted tensors-only mode, which rejects the prompt's class (a list of qwen-tts VoiceClonePromptItem objects saved by the same module), so every load raises, the error is swallowed and the cache is never used.
- The delete-profile route does not handle the ValueError that the profile code now raises for an invalid id, so a bad id returns a 500 instead of a 400 or 404.
- The hallucination filter drops any transcription segment whose compression ratio is high, and the Whisper call keeps its own repetition suppression on, so valid repeated phrases are thrown away or collapsed and the generated voice-over loses speech.
- The change adds a voice-conversion mode that needs a third model (CosyVoice3) but leaves it out of the model status list and the download map, so the setup wizard never shows it or downloads it and the first conversion has to fetch the model on its own in the middle of the job.

## files/e2099e48-a988-48c7-ad57-af8ee0c2c8e6/sha256-e2a0911ffebfdb98d38c98713__ZXx4WMX/steps/validator/verifier/reward-details.json

- If reading the keychain fails for any reason other than 'no entry', the code treats it as an empty vault and returns the config with blank secrets; the frontend then holds blank secrets and its next save writes them back, overwriting every stored secret with blanks.
- The migration of old plaintext secrets into the keychain only triggers when the ElevenLabs key or the access token is set, so a config holding only the Drive client secret or refresh token is never migrated and keeps those secrets in config.json.
- After moving secrets to the keychain the code rewrites config.json to strip them but ignores a failed write, and it has no completion marker, so the plaintext secrets can stay on disk and the migration reruns on every config load.
- The dev-mode sync of the config to static/_config.json returns early when the API key is empty, but it is always called with the already-sanitized config whose key is empty, so the sync never happens.
- The change removes automatic public sharing of uploaded recordings from the Rust Drive upload, but the browser upload path in the preview page still makes every uploaded file readable by anyone with the link.
- The webcam bubble stops all webcam tracks when it is destroyed, but the recorder's compositor owns and still uses that stream, so unmounting the bubble during or right after a recording kills the webcam feed.
- The path allowlist for reading recordings compares the canonicalized request against un-canonicalized directories, so on macOS, where the temp directory sits under the /var symlink, every file in the app's own temp recording directory is refused and the preview cannot load a fresh recording.
- get_config and save_config are plain synchronous Tauri commands that do blocking keychain and file I/O, so they run on the main thread and freeze the window while the keychain answers.
- The allowlist for reading files accepts any path under the system temp directory, so the webview can read any other app's temp files, not just this app's recordings.
