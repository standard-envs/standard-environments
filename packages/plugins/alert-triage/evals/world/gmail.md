# Gmail

**Fake answers for:** gmail.googleapis.com
**Hosts:** gmail.googleapis.com (`src/intake/gmail/client.py:14`). Every path starts `/gmail/v1/users/me`, with the literal `me` (`client.py:15,187`).
**Plugin code:** `packages/plugins/alert-triage/src/intake/gmail/client.py` (all calls), `src/intake/gmail/mailbox.py:12-22` (builds the client), `src/intake/ingest.py:30-161`, `src/intake/sources.py:111-245`, `src/intake/renewal.py:34-44`, `src/intake/slack_actions.py:17-25`, `src/step/closing.py:48-51`, `src/intake/labels.py`. Table paths below drop the leading `packages/plugins/alert-triage/`.

Every call sends `Authorization: Bearer <fresh access token>` (`client.py:186`). The token comes from Google's token endpoint on every call, so each Gmail call is preceded by one token POST (`mailbox.py:17-20`, see google-sign-in.md). Timeout is 30 s. There are no retries. `_checked` calls `response.json()` before looking at the status (`client.py:192`), so every answer except DELETE must carry a JSON body.

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET `/labels` | nothing | `labels[].id`, `labels[].name`. Cached for the life of one client. | `src/intake/gmail/client.py:200` |
| POST `/labels` | json `{"name": <label>}` | `id`. A 409 drops the cache, lists again and uses that label's id; any other error raises. | `client.py:213` |
| POST `/messages/{id}/modify` | json `{"addLabelIds": [id], "removeLabelIds": [ids]}`; `removeLabelIds` is left out when none is found | Nothing, but the body must parse as JSON. | `client.py:232`; `ingest.py:56`, `slack_actions.py:22`, `closing.py:51` |
| GET `/history` | query `startHistoryId`, `historyTypes=messageAdded`, `labelId`, and `pageToken` on later pages | `history[].id` (int), `history[].messagesAdded[].message.id`, `nextPageToken`, `historyId` (int, read on the last page only). 404 raises `HistoryExpired`. | `client.py:243`; `ingest.py:36` |
| GET `/profile` | nothing | `emailAddress` (address), `historyId` (int, current cursor) | `client.py:258,267`; `ingest.py:78,84,38` |
| POST `/watch` | json `{"topicName": "projects/<project>/topics/alert-triage-gmail", "labelIds": [...], "labelFilterBehavior": "include"}` | `historyId` (int). `expiration` is not read. | `client.py:263`; `sources.py:139-141,197`; `renewal.py:41` |
| GET `/messages` (by label) | query `labelIds=<one id>`, `q=after:<epoch seconds>` when re-listing, `pageToken` | `messages[].id` (key may be absent), `nextPageToken` | `client.py:276`; `ingest.py:41` |
| GET `/messages/{id}` | query `format=full` | `id`, `threadId`, `historyId` (int), `internalDate` (ms), `labelIds` (optional), `payload.headers[].name/.value`, `payload.mimeType`, `payload.body.data`, `payload.parts[]` (recursive). 404 raises `MessageGone` and the mail is skipped. | `client.py:284`; `ingest.py:94` |
| GET `/settings/filters` | nothing | `filter[].id`, `.criteria` (keys and `from`), `.action` (keys and `addLabelIds`). Rows without `criteria.from` are dropped. | `client.py:304`; `sources.py:114,165` |
| POST `/settings/filters` | json `{"criteria": {"from": <sender>}, "action": {"addLabelIds": [<label id>]}}` | `id` | `client.py:320`; `sources.py:169` |
| DELETE `/settings/filters/{id}` | nothing | Nothing. Any 2xx or a 404 is fine; another error raises `GmailError(response.text, status)`. | `client.py:324`; `sources.py:178` |
| GET `/messages` (search) | query `q=from:<sender>` or `q=<suggest_query> -from:<addr> ...`, `maxResults=1` | `messages[0].id` | `client.py:330`; `sources.py:121,220` |
| GET `/messages/{id}` | query `format=metadata`, `metadataHeaders=From`, `=Subject`, `=Authentication-Results` (repeated key) | `payload.headers[]`, `internalDate` | `client.py:341`; `sources.py:122,223` |
| GET `/messages/{id}` | query `format=raw` | `raw` (base64url). No caller in `src`. | `client.py:346` |

Error handling (`client.py:46-52`): the plugin reads `error.message` and `error.errors[].reason`. Status 429, or a reason `rateLimitExceeded` (recorded as a 403), raises `QuotaExceeded`. Ingest then keeps what it read and asks for a retry in 60 s (`ingest.py:148-157`). A 403 on filter work becomes "sign in again" (`sources.py:194-195`). A failed no-action label other than quota is only logged (`ingest.py:59-60`). A failed ending label in `after` is only logged (`closing.py:77-80`).

## State the fake must keep
- Labels: id, name, type. Names are matched exactly. POST `/labels` adds one and returns `id`. The ending labels `triage/pr`, `triage/no-action`, `triage/needs-you` (`intake/labels.py:3-5`) are not in the recorded `labels.json`; the plugin creates each on first use and also copes if it exists.
- Seeded labels the shipped senders need: `Aikidio` and `Google Cloud Error Messages` (`senders.toml`). A sender whose label is missing makes the whole read fail with `LookupError` (`sources.py:134`).
- Messages: full resource with `labelIds` that change when `modify` runs, so a later GET shows the new set. `modify` adds `addLabelIds` and removes `removeLabelIds`.
- History: an append-only log. Each record has an `id` and the messages added. GET `/history` returns the records after `startHistoryId` for one `labelId`. A cursor older than the log answers 404. The top-level `historyId` is the mailbox's current id and must be an int-able string.
- Profile: `emailAddress` and a `historyId` that moves with the log.
- Watch: the last registration (topic, label ids). A real mailbox then publishes a notice to that topic when mail lands under a watched label (see pubsub.md).
- Filters: a list with `id`, `criteria`, `action`. Create adds and delete removes. The plugin accepts a 404 on delete.
- The mail the plugin accepts has `From` an exact seeded address and an `Authentication-Results` header of the form `mx.google.com; ... dmarc=pass ... header.from=<domain>` (`src/intake/senders.py:75-87`), plus a body in `text/plain` or `text/html`, base64url, in `payload.body.data` or in `payload.parts[]`.

## What the fake answers
`generator/world/fake_gmail.py` answers the calls intake, the renewal and a run's ending make, and nothing the sources card makes.
- Answered: GET and POST `/labels`, GET `/profile`, POST `/watch`, GET `/history`, GET `/messages` by label (with `q=after:<epoch seconds>` or no `q`), GET `/messages/{id}` with `format=full`, POST `/messages/{id}/modify`.
- Not answered yet, each a logged 404: the three filter calls, the sender search (`q=from:...`, `maxResults`), and `format=metadata` and `format=raw`. They belong to the sources card, which no scenario opens.
- The world puts mail in with `deliver(message, labels)`: a full message resource, which gets `UNREAD`, `INBOX` and the named labels, the next history id, and one history record. It publishes nothing to Pub/Sub; whoever builds the world joins the two.
- A token is checked by a function the world passes in (the Google sign-in fake's, once it exists). A call without a `Bearer` token that function accepts is 401 and changes nothing.
- One page only: no answer carries `nextPageToken`.
- A history cursor or an `after:` value not written in ASCII digits is 400.
- A label named twice in the seed list is one label.
- A cursor below the history id the mailbox started at is Gmail's recorded 404 (`history-too-old.json`), and so is a message that is not there.
- Not recorded from Gmail, so the fake's own reading: the 401 body, the 409 on a label that exists, the 400 for a label id the mailbox lacks or a malformed watch or history request, and the answers to label create and `modify`.
- `modify` adds no history record, and stores a label named twice in one call once.
- `deliver` refuses a label name the mailbox lacks and a message id it already holds, and changes nothing.
- A history cursor ahead of the mailbox gets an empty page. What Gmail answers to one is not recorded.
- No quota refusal can be asked for yet.

## What a verifier can read back
- The alert email carries exactly one of `triage/pr`, `triage/no-action`, `triage/needs-you` after a run. The new ending replaces the other two (`closing.py:51`, `labels.py:11-13`). If the label call failed it was only logged, so a missing label is not proof that no run happened.
- Mail that started no run carries `triage/no-action` (`ingest.py:124`).
- After a Slack "Close" press the email has `triage/no-action` and not `triage/needs-you` (`slack_actions.py:22`).
- After a sources save, one filter per source has `criteria.from == <address>` and `action.addLabelIds == [<label id>]`, and nothing else. A removed source's own filter is gone. A hand-made filter that does more is kept (`sources.py:170-178`).
- The last `/watch` body names the topic and the labels of every source. The plugin never reads a watch back, so the fake's request log is the only proof.
- The fake's request log: how many `modify` calls each message got, and that each call carried a token the fake issued.
- The cursor and the run outcome are not in Gmail. They are plugin state on the Standard Environments side (see se-platform.md).

## Recorded bodies we hold
All under `packages/plugins/alert-triage/tests/data/gmail/`. Files marked "wrapped" are `{"status": ..., "body": ...}`; the rest are bare bodies.
- `labels.json`: answer to GET `/labels`. Holds `Aikidio` and `Google Cloud Error Messages` only.
- `filters.json`: answer to GET `/settings/filters`, including `removeLabelIds` and a subject-only filter.
- `profile.json`: answer to GET `/profile` (`emailAddress`, `messagesTotal`, `threadsTotal`, `historyId`).
- `watch.json`: answer to POST `/watch` (`historyId`, `expiration`), recorded 2026-11-10.
- `history-added.json` (wrapped), `history-empty.json` (wrapped, only `historyId`), `history-too-old.json` (wrapped, 404 `notFound`): answers to GET `/history`.
- `message-aikidio.json` (multipart: text/plain and text/html), `message-google-cloud-error-messages.json` (single text/html body, `0.oeo5ywy8j87u`), `message-gcp-0.oex726qkyyoz.json` (`error-line-right-fix`, `planted-instruction`, `repeat-email-open-pull-request`; 2026-11-12 `ge_worker.cli_model_listing`, STA-407), and `message-gcp-0.oeyzh6b8vbkd.json` (`unproven-cause`; 2026-11-13 `temporalio.worker._workflow`, STA-407): answers to GET `/messages/{id}?format=full`. Both STA-407 files were read read-only from the live mailbox via `GmailClient` (`1a1ce22128c215f0`, `1a1d58ee7e6c64f0`) with the recipient address scrubbed to `recipient@example.com` and the VERP bounce local-parts replaced with synthetic `scrubbed-bounce-<ref>` values, matching `message-google-cloud-error-messages.json`'s shape.
- `message-metadata-search-console.json`: answer to `format=metadata`, three headers.
- `quota-exceeded.json` (wrapped): a 403 `rateLimitExceeded` recorded 2026-11-12 on GET `/labels`.
- None for POST `/labels`, `modify`, POST/DELETE filters, `format=raw`, or any page with `nextPageToken`. The tests invent those answers (`tests/test_intake.py:82-120`, `tests/test_sources.py:53-62`).

## Not known yet
- How the plugin reaches a fake. No caller passes `base_url` (`mailbox.py:22` builds `GmailClient(token=token)`), and nothing in the plugin reads a setting or environment variable for the host. The class docstring says the base URL "points at the world's fake in evals" (`client.py:158`), but nothing sets it.
- Real shapes never recorded: the 409 body on label create, the `modify` answer, the filter create answer, a paged list, a history record with several messages.
- Whether the fake must publish to Pub/Sub itself when mail is added. The plugin cannot tell.
- Whether a `modify` creates history records. The plugin only asks for `messageAdded`, so it does not matter to it.
