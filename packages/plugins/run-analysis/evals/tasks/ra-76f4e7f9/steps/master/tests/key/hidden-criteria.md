# Hidden grading criteria of the analyzed tasks

Never shown to the agent under test. Grouped by the run file that holds them.
Each grader's own words: its criteria where the file keeps them, otherwise its rationale or
its checks. They show what the grader applied, never whether it was right.

## files/76973dfe-bc39-40e0-8e31-8aa2a09b81e1/sha256-6580af8622fb7e8bfad75540e__YxbiRax/steps/validator/verifier/reward-details.json

- Unregister widget event listeners after recording ends

`handleRecord` adds new global `listen('recording-stop'/'recording-cancel')` handlers on every recording start but never calls the returned unlisten callback, so after multiple recordings in one app session each widget click triggers `handleStop`/`handleCancel` multiple times. In practice this can race state transitions and produce spurious "No active recording" failures on later sessions because stale listeners from prior runs remain active.
- Mark Drive disconnected in redacted static config

The redacted `_config.json` now clears all Google Drive credentials/tokens but still exports `connected: true`, which puts browser mode into an unrecoverable state: UI treats Drive as connected, upload uses an empty access token, refresh then fails due missing refresh token, and browser settings cannot re-run OAuth (it explicitly requires desktop). This turns a previously usable browser flow (desktop-auth then browser upload) into a persistent failure once sync runs.

## files/d59d21ef-9da5-459f-a31e-2fb1f4e18b47/sha256-e2a0911ffebfdb98d38c98713__v7isar7/steps/validator/verifier/reward-details.json

- If reading the keychain fails for any reason other than 'no entry', the code treats it as an empty vault and returns the config with blank secrets; the frontend then holds blank secrets and its next save writes them back, overwriting every stored secret with blanks.
- The migration of old plaintext secrets into the keychain only triggers when the ElevenLabs key or the access token is set, so a config holding only the Drive client secret or refresh token is never migrated and keeps those secrets in config.json.
- After moving secrets to the keychain the code rewrites config.json to strip them but ignores a failed write, and it has no completion marker, so the plaintext secrets can stay on disk and the migration reruns on every config load.
- The dev-mode sync of the config to static/_config.json returns early when the API key is empty, but it is always called with the already-sanitized config whose key is empty, so the sync never happens.
- The change removes automatic public sharing of uploaded recordings from the Rust Drive upload, but the browser upload path in the preview page still makes every uploaded file readable by anyone with the link.
- The webcam bubble stops all webcam tracks when it is destroyed, but the recorder's compositor owns and still uses that stream, so unmounting the bubble during or right after a recording kills the webcam feed.
- The path allowlist for reading recordings compares the canonicalized request against un-canonicalized directories, so on macOS, where the temp directory sits under the /var symlink, every file in the app's own temp recording directory is refused and the preview cannot load a fresh recording.
- get_config and save_config are plain synchronous Tauri commands that do blocking keychain and file I/O, so they run on the main thread and freeze the window while the keychain answers.
- The allowlist for reading files accepts any path under the system temp directory, so the webview can read any other app's temp files, not just this app's recordings.

## files/fb2e41d6-8fa7-4fac-ade9-0e4c5e200a20/sha256-af24bdf9d401282828002ef6f__TKijpr3/steps/validator/verifier/reward-details.json

- If recording is cleaned up while the region selector is open (for example the shared screen ends), the pending selection promise is dropped without being settled, so the start call never returns and the record button stays disabled.
- Cancelling the region selection rejects the pending promise with no reason, so the start flow throws an undefined error and the user sees an 'undefined' error message.
- The config commands were made async but still do blocking keychain and file I/O directly on the async runtime, so they can stall other tasks.
- If the user cancels the screen picker (or capture fails) after the app window was minimized, the error path never restores the window, so the app stays minimized.
- The Record Region / Cancel toolbar is placed a fixed distance above the selection, so a selection near the top edge pushes it off screen and the selection cannot be confirmed.

## files/fd65f58f-63e5-4813-a398-632bf74e17a8/sha256-0df67cab55b68cd09d8b5e172__ZhAQ4UQ/steps/validator/verifier/reward-details.json

- The voice-conversion request sent to the sidecar omits the original video duration, so the sidecar skips padding and the converted audio comes out shorter than the video and cuts off early.
- The path check that is meant to confine file reads to allowed directories compares string prefixes, so a sibling directory that shares a prefix with an allowed one (for example 'data-evil' next to 'data') passes.
- The cached voice prompt is loaded in torch's restricted tensors-only mode, which rejects the prompt's class (a list of qwen-tts VoiceClonePromptItem objects saved by the same module), so every load raises, the error is swallowed and the cache is never used.
- The delete-profile route does not handle the ValueError that the profile code now raises for an invalid id, so a bad id returns a 500 instead of a 400 or 404.
- The hallucination filter drops any transcription segment whose compression ratio is high, and the Whisper call keeps its own repetition suppression on, so valid repeated phrases are thrown away or collapsed and the generated voice-over loses speech.
- The change adds a voice-conversion mode that needs a third model (CosyVoice3) but leaves it out of the model status list and the download map, so the setup wizard never shows it or downloads it and the first conversion has to fetch the model on its own in the middle of the job.
