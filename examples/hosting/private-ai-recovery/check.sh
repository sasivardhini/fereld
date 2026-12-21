# Recovery check for the reference private AI app. Runs inside the checker
# container (busybox sh + curl) and exits nonzero on the first failed check.
# It proves: model weights and identity, stored embeddings, authentication,
# document permissions, retrieval with citation, a correct generated answer,
# the uploaded file, and a successful write after recovery.
set -eu
API=http://api:3000
MODEL=http://model:11434
QUESTION="What is the warehouse dispatch reference?"
pass() { echo "PASS $1"; }
fail() { echo "FAIL $1" >&2; exit 1; }
post() { # token path json -> body; status in $TMP/status
  curl -sS -o "$TMP/body" -w '%{http_code}' -X POST "$API$2" \
    -H "Content-Type: application/json" ${1:+-H "Authorization: Bearer $1"} \
    --data "$3" > "$TMP/status" || fail "request to $2"
  cat "$TMP/body"
}
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# Normalize whitespace around JSON punctuation so compact or pretty JSON both match.
json_compact() {
  awk '{
    out = ""
    in_str = 0
    esc = 0
    for (i = 1; i <= length($0); i++) {
      c = substr($0, i, 1)
      if (esc) { out = out c; esc = 0; continue }
      if (c == "\\" && in_str) { out = out c; esc = 1; continue }
      if (c == "\"") { in_str = !in_str; out = out c; continue }
      if (!in_str && (c == " " || c == "\t" || c == "\r" || c == "\n")) continue
      out = out c
    }
    printf "%s", out
  }'
}

# Extract a top-level JSON string field value (e.g. Ollama's "response") without
# matching unrelated metadata fields.
extract_json_string() {
  key="$1"
  awk -v k="\"$key\"" '{
    s = s $0
  }
  END {
    pos = index(s, k)
    if (pos == 0) exit 1
    rest = substr(s, pos + length(k))
    sub(/^[[:space:]]*:[[:space:]]*"/, "", rest)
    out = ""
    esc = 0
    for (i = 1; i <= length(rest); i++) {
      c = substr(rest, i, 1)
      if (esc) {
        if (c == "n") out = out "\n"
        else if (c == "t") out = out "\t"
        else out = out c
        esc = 0
        continue
      }
      if (c == "\\") { esc = 1; continue }
      if (c == "\"") { print out; exit 0 }
      out = out c
    }
    exit 1
  }'
}

# Match an exact reference token bounded by non-identifier characters so
# ABC123 matches "ABC123." or "ABC123" but not "ABC1234" or "XABC123".
contains_exact_token() {
  tok="$1"
  awk -v tok="$tok" '{ s = s (NR > 1 ? "\n" : "") $0 }
  END {
    tlen = length(tok)
    if (tlen == 0) exit 1
    start = 1
    while (1) {
      rest = substr(s, start)
      idx = index(rest, tok)
      if (idx == 0) exit 1
      abs = start + idx - 1
      before = (abs > 1) ? substr(s, abs - 1, 1) : ""
      after = (abs + tlen <= length(s)) ? substr(s, abs + tlen, 1) : ""
      if ((before == "" || before !~ /[A-Za-z0-9_-]/) && (after == "" || after !~ /[A-Za-z0-9_-]/)) {
        exit 0
      }
      start = abs + 1
    }
  }'
}

# 1. Model weights and identity survived (no network access is needed).
curl -sS "$MODEL/api/tags" > "$TMP/tags" || fail "model server reachable"
tags_compact=$(json_compact < "$TMP/tags")
echo "$tags_compact" | grep -q "\"digest\":\"$EXPECTED_MODEL_DIGEST\"" || fail "chat model digest matches $EXPECTED_MODEL_DIGEST"
echo "$tags_compact" | grep -q '"name":"nomic-embed-text:latest"' || fail "embedding model present"
pass "model weights restored with expected digest"

# 2. Uploaded file and database agree.
actual=$(sha256sum /uploads/handbook.txt | cut -d' ' -f1)
[ "$actual" = "$EXPECTED_UPLOAD_SHA256" ] || fail "uploaded file hash"
inv=$(post "$ALICE_TOKEN" /rpc/inventory '{}')
inv_compact=$(printf '%s' "$inv" | json_compact)
echo "$inv_compact" | grep -q "\"handbook.txt\":\"$EXPECTED_UPLOAD_SHA256\"" || fail "database records the same file hash: $inv"
echo "$inv_compact" | grep -q '"embedded":2' || fail "stored embeddings present: $inv"
pass "uploaded file and stored embeddings restored"

# 3. Authentication is required.
post "" /rpc/search '{"query_embedding":[1]}' > /dev/null
case $(cat "$TMP/status") in 401|403) ;; *) fail "anonymous search rejected (got $(cat "$TMP/status"))";; esac
pass "anonymous access rejected"

# 4. Retrieval with the restored embedding model and stored vectors.
curl -sS "$MODEL/api/embed" -d "{\"model\":\"nomic-embed-text\",\"input\":\"$QUESTION\"}" > "$TMP/embed" || fail "embed question"
vec=$(sed -n 's/.*"embeddings":\[\(\[[^]]*\]\)\].*/\1/p' "$TMP/embed")
[ -n "$vec" ] || fail "embedding returned"
alice=$(post "$ALICE_TOKEN" /rpc/search "{\"query_embedding\":$vec,\"k\":1}")
[ "$(cat "$TMP/status")" = 200 ] || fail "alice search: $alice"
alice_compact=$(printf '%s' "$alice" | json_compact)
echo "$alice_compact" | grep -q '"citation":"Operations handbook, section 4.2"' || fail "alice retrieves cited source: $alice"
printf '%s' "$alice_compact" | contains_exact_token "$EXPECTED_CODE" || fail "retrieved passage contains the exact reference"
pass "authorized user retrieves the cited document"

# 5. Permissions survived: bob cannot see or write to the operations document.
bob=$(post "$BOB_TOKEN" /rpc/search "{\"query_embedding\":$vec,\"k\":5}")
[ "$(cat "$TMP/status")" = 200 ] || fail "bob search: $bob"
echo "$bob" | grep -q "Operations handbook" && fail "bob must not retrieve the operations handbook"
echo "$bob" | grep -q "$EXPECTED_CODE" && fail "bob must not see the reference"
doc_id=$(printf '%s' "$alice_compact" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
post "$BOB_TOKEN" /rpc/add_note "{\"document_id\":$doc_id,\"body\":\"bob attempt\"}" > /dev/null
case $(cat "$TMP/status") in 401|403) ;; *) fail "bob write rejected (got $(cat "$TMP/status"))";; esac
pass "unauthorized user denied read and write"

# 6. Correct generated answer from the restored model, grounded in the source.
passage=$(printf '%s' "$alice_compact" | sed -n 's/.*"body":"\([^"]*\)".*/\1/p')
prompt="Answer using only this source. Reply with the reference only. Source: $passage Question: $QUESTION"
curl -sS "$MODEL/api/generate" -d "{\"model\":\"qwen2.5:0.5b\",\"prompt\":\"$prompt\",\"stream\":false,\"options\":{\"temperature\":0,\"seed\":7}}" > "$TMP/answer" \
  || fail "generate answer"
answer_text=$(extract_json_string "response" < "$TMP/answer") || fail "missing response field in model output: $(cat "$TMP/answer")"
printf '%s' "$answer_text" | contains_exact_token "$EXPECTED_CODE" || fail "answer response missing exact reference $EXPECTED_CODE: $answer_text"
if printf '%s' "$answer_text" | grep -qiE '(^|[^a-z])(not|isn'\''t|never|incorrect|wrong|cannot|can'\''t|unable|denied|false|no)([^a-z]|$)'; then
  fail "answer response negates or rejects expected reference: $answer_text"
fi
pass "restored model answers with the correct reference"

# 7. The recovered app accepts new writes.
note=$(post "$ALICE_TOKEN" /rpc/add_note "{\"document_id\":$doc_id,\"body\":\"verified after recovery\"}")
[ "$(cat "$TMP/status")" = 200 ] || fail "alice write: $note"
pass "authorized write succeeded (note $note)"
echo "RECOVERY CHECK PASSED"
