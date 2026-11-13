# Pub/Sub (the Gmail notice)

**Fake answers for:** none
**Hosts:** none called by the plugin. Gmail publishes to the topic `projects/<project>/topics/alert-triage-gmail` (`src/intake/sources.py:33,141`). The platform's worker pulls the subscription with the Google Pub/Sub client (`plugin_triggers.py:173-178`); its host is not named in repo code, and that code is outside the plugin.
**Plugin code:** `packages/plugins/alert-triage/src/intake/ingest.py:63-161` (the only receiver), `src/intake/sources.py:33,139-141` (topic name), `src/intake/gmail/client.py:260-263` (the watch call), `src/intake/renewal.py:34-44`, `plugin.toml:49-53`. Table paths drop the leading `packages/plugins/alert-triage/`.

## Finding: there is no push route
The plugin has no HTTP route, no OIDC check and no audience. `rg -i "pubsub|pub/sub|oidc|audience|push|historyId"` over the plugin finds only comments, git pushes, the Gmail history id and the topic name. The notice does not arrive by push at all. The platform's worker pulls a subscription and calls the plugin's function (outside the plugin, read for context only):
- `services/worker/src/ge_worker/plugin_triggers.py:81-94` pulls batches in a loop and `:100-138` calls `intake(TriggerContext, [TriggerMessage(attributes, data)])`, then acks, or nacks on failure.
- `services/worker/src/ge_worker/plugin_triggers.py:183` names the subscription `projects/<project>/subscriptions/alert-triage-gmail-<deployment>`.
- `infra/control-plane/dev/plugin_trigger.tf:4` says "The subscription stays pull: nothing here pushes to the app."

So a fake of the sender needs a topic and a pull subscription, not a push endpoint. Nothing here is verified by running it.

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| none to Pub/Sub | The plugin never calls Pub/Sub. | n/a | n/a |
| (Gmail) POST `/gmail/v1/users/me/watch` | json `{"topicName": "projects/<project>/topics/alert-triage-gmail", "labelIds": [...], "labelFilterBehavior": "include"}`. This is the only thing that points Gmail at the topic. See gmail.md. | `historyId` | `src/intake/gmail/client.py:263`; `src/intake/renewal.py:41` |
| (host to plugin) `ingest(context, messages)` | The platform calls it with a `TriggerContext(plugin, project, state, token, issues)` and a list of `TriggerMessage(attributes: Mapping[str,str], data: bytes)`. | The plugin ignores `attributes` and `data`. | `src/intake/ingest.py:63-71` |

## What the plugin does with one notice
Every message in the batch is a pointer. The body is not parsed (`ingest.py:63-64`, "pointers, so their bodies are ignored"). The steps, in order:
1. Read the stored sender list from plugin state key `mail-sources`, else the seeded `senders.toml` (`sources.py:49-57`).
2. Open Secret Manager and the Gmail client (two secret reads), then GET `/profile` for the mailbox address (`ingest.py:77-78`).
3. GET `/labels` and find the id of each sender's label. A missing label raises `LookupError`, so the worker nacks the batch (`sources.py:128-136`; `plugin_triggers.py:131-133`).
4. Read state key `gmail-history:<mailbox>`. If there is none, store the current `historyId` from GET `/profile` and return with no events. The first notice only sets the cursor (`ingest.py:81-84`).
5. Otherwise GET `/history` once per label from the cursor. On a 404 re-list each label (`/profile` for the new cursor, then `/messages?labelIds=&q=after:<epoch>`) with a one-hour margin before the cursor's `updated_at` (`ingest.py:35-42`).
6. Read each new message (`format=full`), check sender and DMARC, and skip mail that is gone, from another sender, or failing DMARC (`ingest.py:93-109`).
7. Mail that starts no run gets the `triage/no-action` label (POST `/modify`) (`ingest.py:121-125`). Mail that does becomes one `TriggerEvent` (`ingest.py:128-147`).
8. Return `TriggerBatch(events, {cursor key: max(stored, next)}, retry_after)`. The platform stores the state only after every event is launched.

## State the fake must keep
- A topic named `alert-triage-gmail` in the plugin's project and a subscription the worker pulls. A message needs `data` bytes and `attributes`; the plugin reads neither.
- Delivery on a Gmail change: when mail lands under a watched label the fake Gmail should publish one notice. Nothing in the plugin requires it, since a notice is only a prompt to read Gmail.
- Redelivery on nack. The plugin leaves its cursor alone on any failure and relies on the notice coming again (`ingest.py:64-65`).
- A redelivery after `retry_after` (60 s) when Gmail's quota cut a read short (`ingest.py:27,71,156`).

## What a verifier can read back
- That a notice produced a run: a run whose event key is the Gmail message id (`ingest.py:130`), in the platform's plugin events. Not in Pub/Sub.
- The cursor under state key `gmail-history:<mailbox>` moved forward and never back (`ingest.py:160-161`).
- That the plugin called `/watch` with the topic above after a sign-in or in the daily renewal.
- Pub/Sub itself holds no plugin-written state.

## Recorded bodies we hold
- No file. One inline notice in a test: `tests/test_intake.py:33`, `TriggerMessage({}, json.dumps({"emailAddress": "recipient@example.com", "historyId": "3867730"}).encode())`. It is written by hand and the plugin ignores it, so it is not proof of Gmail's real notice body.
- `tests/data/gmail/watch.json` is the answer to the watch call (see gmail.md).

## Not known yet
- Whether the eval world should publish to a Pub/Sub fake or call the intake directly. The plugin runs the same either way, because it never reads the notice.
- The real notice attributes and body. Gmail's notice is documented as JSON with `emailAddress` and `historyId`, but that is from memory and unconfirmed here.
- Which of the platform's worker settings (`plugin_trigger_project`) the eval must set so the worker pulls the fake subscription. That is platform code.
- Any sender check. There is none in the plugin. If the platform pulled with a credential, that check is the platform's.
