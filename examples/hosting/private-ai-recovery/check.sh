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

# 1. Model weights and identity survived (no network access is needed).
curl -sS "$MODEL/api/tags" > "$TMP/tags" || fail "model server reachable"
grep -q "\"digest\":\"$EXPECTED_MODEL_DIGEST\"" "$TMP/tags" || fail "chat model digest matches $EXPECTED_MODEL_DIGEST"
grep -q '"name":"nomic-embed-text:latest"' "$TMP/tags" || fail "embedding model present"
pass "model weights restored with expected digest"

# 2. Uploaded file and database agree.
actual=$(sha256sum /uploads/handbook.txt | cut -d' ' -f1)
[ "$actual" = "$EXPECTED_UPLOAD_SHA256" ] || fail "uploaded file hash"
inv=$(post "$ALICE_TOKEN" /rpc/inventory '{}')
echo "$inv" | grep -q "\"handbook.txt\" : \"$EXPECTED_UPLOAD_SHA256\"" || fail "database records the same file hash: $inv"
echo "$inv" | grep -q '"embedded" : 2' || fail "stored embeddings present: $inv"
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
echo "$alice" | grep -q '"citation":"Operations handbook, section 4.2"' || fail "alice retrieves cited source: $alice"
echo "$alice" | grep -q "$EXPECTED_CODE" || fail "retrieved passage contains the reference"
pass "authorized user retrieves the cited document"

# 5. Permissions survived: bob cannot see or write to the operations document.
bob=$(post "$BOB_TOKEN" /rpc/search "{\"query_embedding\":$vec,\"k\":5}")
[ "$(cat "$TMP/status")" = 200 ] || fail "bob search: $bob"
echo "$bob" | grep -q "Operations handbook" && fail "bob must not retrieve the operations handbook"
echo "$bob" | grep -q "$EXPECTED_CODE" && fail "bob must not see the reference"
doc_id=$(echo "$alice" | sed -n 's/.*"id":\([0-9]*\).*/\1/p')
post "$BOB_TOKEN" /rpc/add_note "{\"document_id\":$doc_id,\"body\":\"bob attempt\"}" > /dev/null
case $(cat "$TMP/status") in 401|403) ;; *) fail "bob write rejected (got $(cat "$TMP/status"))";; esac
pass "unauthorized user denied read and write"

# 6. Correct generated answer from the restored model, grounded in the source.
passage=$(echo "$alice" | sed -n 's/.*"body":"\([^"]*\)".*/\1/p')
prompt="Answer using only this source. Reply with the reference only. Source: $passage Question: $QUESTION"
curl -sS "$MODEL/api/generate" -d "{\"model\":\"qwen2.5:0.5b\",\"prompt\":\"$prompt\",\"stream\":false,\"options\":{\"temperature\":0,\"seed\":7}}" > "$TMP/answer" \
  || fail "generate answer"
grep -q "$EXPECTED_CODE" "$TMP/answer" || fail "answer contains $EXPECTED_CODE: $(cat "$TMP/answer")"
pass "restored model answers with the correct reference"

# 7. The recovered app accepts new writes.
note=$(post "$ALICE_TOKEN" /rpc/add_note "{\"document_id\":$doc_id,\"body\":\"verified after recovery\"}")
[ "$(cat "$TMP/status")" = 200 ] || fail "alice write: $note"
pass "authorized write succeeded (note $note)"
echo "RECOVERY CHECK PASSED"
