Recorded from a real WorkOS Staging delivery on 2026-11-07: the `UserManagementUserDeleted`
test event, 486 bytes of compact JSON, sent with `WorkOS-Signature: t=<ms>, v1=<hex>`
(a comma then a space). `user_deleted.sig` is that body signed by `@workos-inc/node@10.14.0`
`webhooks.computeSignature` with the secret `whsec_test_fixture`; WorkOS's own signing
secret is not returned by its API, so the signature here is the SDK's, over the real bytes.
