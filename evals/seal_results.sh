#!/usr/bin/env bash
# Seal evaluation outputs before they leave the runner.
#
# The repository is public, so its Actions artifacts and logs are readable by
# anyone. Transcripts, tool responses and the captured app prompt hold the
# owner's live league context (roster, league members' Sleeper names, picks).
# They are bundled and encrypted with a fresh random AES-256 key. That key is
# wrapped (RSA-OAEP-SHA256) once for EVERY public key in evals/keys/, so any
# one of the matching private keys opens the bundle: losing one key never
# strands results. Private keys are never committed; see evals/KEYS.md.
# The plaintext is deleted before upload. ledger.json (spend and counts only,
# no league data) is copied out unencrypted so cost can be checked at a glance.
#
# Usage: seal_results.sh <plaintext_dir> <upload_dir>
set -euo pipefail
in="$1"; out="$2"
keys="$(dirname "$0")/keys"
mkdir -p "$out"
umask 077
key="$(mktemp)"
trap 'rm -f "$key"' EXIT
openssl rand -hex 32 > "$key"
tar czf - -C "$in" . | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass file:"$key" -out "$out/results.tgz.enc"
manifest="{"
sep=""
count=0
for pub in "$keys"/*.pub.pem; do
  [ -f "$pub" ] || continue
  name="$(basename "$pub" .pub.pem)"
  fp="$(openssl pkey -pubin -in "$pub" -outform DER | sha256sum | cut -c1-64)"
  openssl pkeyutl -encrypt -pubin -inkey "$pub" -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 \
    -in "$key" -out "$out/results.key.$name.enc"
  manifest="$manifest$sep\"$name\": \"sha256:$fp\""
  sep=", "
  count=$((count + 1))
done
[ "$count" -ge 1 ] || { echo "no public keys in $keys" >&2; exit 1; }
echo "$manifest}" > "$out/recipients.json"
[ -f "$in/ledger.json" ] && cp "$in/ledger.json" "$out/ledger.json"
rm -rf "$in"
echo "sealed for $count key(s): $(ls "$out" | tr '\n' ' ')"
