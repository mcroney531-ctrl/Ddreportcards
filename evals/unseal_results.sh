#!/usr/bin/env bash
# Reverse of seal_results.sh, run only where a private key is (never CI).
# Any one recipient's private key works: the script finds the wrapped key
# that matches it by fingerprint (recipients.json).
# Usage: unseal_results.sh <private_key.pem> <sealed_dir> <out_dir>
set -euo pipefail
priv="$1"; in="$2"; out="$3"
mkdir -p "$out"
umask 077
key="$(mktemp)"
trap 'rm -f "$key"' EXIT
fp="$(openssl pkey -in "$priv" -pubout -outform DER | sha256sum | cut -c1-64)"
wrapped=""
if [ -f "$in/recipients.json" ]; then
  name="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(next((k for k,v in d.items() if v=="sha256:"+sys.argv[2]), ""))' "$in/recipients.json" "$fp")"
  [ -n "$name" ] && wrapped="$in/results.key.$name.enc"
elif [ -f "$in/results.key.enc" ]; then
  wrapped="$in/results.key.enc"          # bundles sealed before multi-recipient sealing
fi
[ -n "$wrapped" ] && [ -f "$wrapped" ] || { echo "this key (sha256:$fp) is not a recipient of the bundle" >&2; exit 1; }
openssl pkeyutl -decrypt -inkey "$priv" -pkeyopt rsa_padding_mode:oaep -pkeyopt rsa_oaep_md:sha256 \
  -in "$wrapped" -out "$key"
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass file:"$key" -in "$in/results.tgz.enc" | tar xzf - -C "$out"
