# Evaluation result keys

Paid evaluation outputs (transcripts, tool results, the captured app prompt) contain live league context. The repository is public, so they leave the GitHub runner only **sealed**:
- AES-256 for the bundle;
- the AES key wrapped with RSA-OAEP-SHA256 for **every** public key in `evals/keys/`;
- `recipients.json` naming each wrapped copy's key fingerprint.

**Any one** recipient's private key opens a bundle. Private keys are never committed, logged or kept in a session between reviews.

## Current recipients (since 2026-12-10)

| Name | Public key | Fingerprint (sha256 of the DER public key) | Private key held by | Purpose |
|---|---|---|---|---|
| review | `evals/keys/review.pub.pem` | `bb950daa9071782f9a09646795b963712b7b1b6d38165a81d693506863f4524e` | Owner (`gm-eval-review.private.pem`) | Brought into a session for a review, deleted from the session afterwards |
| recovery | `evals/keys/recovery.pub.pem` | `9ea49b1940cdee56efb055819f050b9f4f4b316ec4fa262cdc23ffde67c04f6f` | Owner only (`gm-eval-recovery.private.pem`) | Never kept in a session. Opens everything if the review key is lost. |

To check a key file's fingerprint:
```
openssl pkey -in KEY.pem -pubout -outform DER | sha256sum
```

## Where the private keys live
- **Both** are stored by the owner outside any Claude session: a password manager, or encrypted personal storage.
- **A cloud session's container is not storage.** It can be replaced at any time, and the 2026-12-10 replacement is how the previous key was lost. So no session is expected to keep a key across container changes.

## Opening results (recovery procedure)
1. **In a session:** the owner attaches `gm-eval-review.private.pem` when a review needs it.
   - Claude saves it with 0600 permissions in its scratchpad, outside every repository.
   - It checks the fingerprint against the table above, runs `evals/unseal_results.sh <key> <sealed_dir> <out_dir>`, and deletes the key file when the review is done.
2. **Without Claude:** run the same script on any machine with bash, openssl and python3, using either private key.
3. **If the review key is lost or exposed:** open bundles with the recovery key, then rotate (below).

Sealed bundles are GitHub artifacts with a 7-day retention. To keep one for longer, download the sealed zip; the ciphertext is safe to store anywhere.

## Rotation
1. Generate a new pair:
   ```
   openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out gm-eval-<name>.private.pem
   openssl pkey -in gm-eval-<name>.private.pem -pubout -out <name>.pub.pem
   ```
   The owner can do this on their own machine, so the private half never enters a session.
2. Commit only `<name>.pub.pem` under `evals/keys/`, replacing the retired one. Update this table with the new fingerprint, and record the retirement below.
3. **Before any paid run,** prove the new key end to end: a no-cost dry run seals a synthetic bundle in CI, which must open with each private key.
4. Keep retired private keys only as long as there are bundles sealed to them that are worth reopening.

## History and known losses
- **Phase A** (`phase-a-1`, `phase-a-2`): sealed to the Phase A key, whose private half the owner holds.
- **B1 key** (`evals/results_pubkey.pem`, single recipient): retired 2026-12-10. **Its private half was lost** when the session's container was replaced, and no other copy existed.
  - Bundles sealed to it can no longer be reopened by anyone: `b1-1`, `r1-1`, `r1-2` and `r3-dry-1`.
  - Their results were reviewed before the loss, and the review notes and scores in the conversation stand. But the underlying sealed artifacts can't be independently re-examined.
  - **This is an auditability loss.** The two-recipient design above exists to prevent a repeat.
