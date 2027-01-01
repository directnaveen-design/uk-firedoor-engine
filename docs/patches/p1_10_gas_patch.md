# P1-10 — Apps Script `Main.js` reference patch (`draft_type` contract matrix)

Backend PR: Batch 5 (`fix/batch5-backend-statemachine-callbacks-purge`).

This patch is the Apps Script half of the P1-10 contract. The backend now sends a
canonical release contract on every `delivery_success` callback:

| `release_state`            | `draft_type`    | `delivery_status` sent | Client draft |
| -------------------------- | --------------- | ---------------------- | ------------ |
| `READY`                    | `client_reply`  | `pending_callback`     | allowed      |
| `NO_REMEDIALS_REQUIRED`    | `client_reply`  | `pending_callback`     | allowed      |
| `HOLD`                     | `admin_triage`  | `held`                 | never        |
| `QUOTE_BLOCKED`            | `admin_triage`  | `held`                 | never        |
| unknown / missing state    | `admin_triage`  | `held`                 | never        |

Additional payload fields: `quote_blocked`, `needs_review`,
`include_internal_qs` (true only when the job is `READY` and the job requested
internal QS outputs), `client_reply_blocked` (present only on HOLD),
`draft_type` (expected acknowledgement) and `idempotency_key`.

## Source file and anchors

Source: `Main_batch1_live.js` (live `Main.js`, **not** checked into this repo).

| Anchor | Line(s) | Target |
| ------ | ------- | ------ |
| `releaseState` | L1228 | canonical release classification |
| `preIsHold` | L1289–1296 | single source of truth for hold/triage routing |
| QS review paths | L1298–1303 | internal artefact paths must never enter a client reply |
| `include_internal_qs` | L1361–1369 | independent `READY` requirement |

The attached live file was not available inside the automation sandbox, so the
blocks below are written against these exact anchors and the payload field names
above. Apply each block **at its anchor** and confirm the surrounding lines match
before saving; do not paste the blocks anywhere else in `Main.js`.

## Patch 1 — add the shared contract resolver (immediately above the `releaseState` use at L1228)

```javascript
// P1-10: one contract for every inbound callback. Fail closed to admin triage.
function resolveReleaseContract_(payload) {
  var p = payload || {};
  var state = String(p.release_state == null ? '' : p.release_state).trim().toUpperCase();
  var known = { READY: true, NO_REMEDIALS_REQUIRED: true, HOLD: true, QUOTE_BLOCKED: true };
  var quoteBlocked = p.quote_blocked === true;
  var needsReview = p.needs_review === true;
  var deliveryStatus = String(p.delivery_status || '').trim().toLowerCase();
  var reasons = [];

  if (!state) { reasons.push('release_state_missing'); }
  else if (!known[state]) { reasons.push('unrecognised_release_state'); }
  if (quoteBlocked) { reasons.push('quote_blocked'); }
  if (needsReview) { reasons.push('needs_review'); }
  if (deliveryStatus === 'held') { reasons.push('delivery_status_held'); }
  if (hasInternalArtefactPath_(p)) { reasons.push('internal_artefact_path'); }

  var isHold = reasons.length > 0 || state === 'HOLD' || state === 'QUOTE_BLOCKED';
  var draftType = isHold ? 'admin_triage' : 'client_reply';
  if (p.draft_type && String(p.draft_type).trim() && String(p.draft_type).trim() !== draftType) {
    reasons.push('draft_type_contract_mismatch');
    isHold = true;
    draftType = 'admin_triage';
  }

  return {
    state: state || 'HOLD',
    isHold: isHold,
    draftType: draftType,
    deliveryStatus: isHold ? 'held' : (deliveryStatus || 'pending_callback'),
    includeInternalQs: !isHold && state === 'READY' && p.include_internal_qs === true,
    reasons: reasons
  };
}

function hasInternalArtefactPath_(p) {
  // Must stay identical to INTERNAL_PATH_MARKERS in app/engine/release_contract.py.
  // Deliberately narrow: a client pack for a site called "Internal Fire Doors"
  // (Internal_Fire_Doors_Quote.pdf) is a legitimate release, not an internal artefact.
  var markers = ['_qs_review_', 'qs_review', '_bom_', '/internal/', '_internal_qs_', '_admin_'];
  var paths = [p.pdf_path, p.xlsx_path];
  for (var i = 0; i < paths.length; i++) {
    var value = String(paths[i] == null ? '' : paths[i]).toLowerCase();
    if (!value) { continue; }
    for (var m = 0; m < markers.length; m++) {
      if (value.indexOf(markers[m]) !== -1) { return true; }
    }
  }
  return false;
}
```

## Patch 2 — `releaseState` at L1228

Replace the existing `releaseState` derivation with the contract value (keep the
original local variable name so downstream code is untouched):

```javascript
// P1-10: never derive the release state from a single field again.
var releaseContract = resolveReleaseContract_(payload);
var releaseState = releaseContract.state;
```

## Patch 3 — `preIsHold` at L1289–L1296

Replace the entire `preIsHold` expression block with the contract decision, and
log the fail-closed reasons so a misrouted callback is visible in `Executions`:

```javascript
// P1-10: single source of truth. Never recompute hold here.
var preIsHold = releaseContract.isHold;
var releaseReasons = releaseContract.reasons || [];
if (preIsHold) {
  Logger.log('HOLD contract: state=' + releaseContract.state + ' reasons=' + releaseReasons.join(','));
}
```

## Patch 4 — QS review paths at L1298–L1303

Any `_QS_REVIEW_` / internal artefact path must stay inside the admin branch. Keep
the existing path construction, but gate the client-facing naming on the contract:

```javascript
// P1-10: internal artefacts are admin-only, whatever the filename helper produced.
var qsReviewPaths = [xlsxPath, pdfPath].filter(function (value) {
  return String(value || '').toLowerCase().indexOf('_qs_review_') !== -1;
});
if (!preIsHold && qsReviewPaths.length > 0) {
  Logger.log('CONTRACT VIOLATION: internal QS artefacts requested for a client reply; forcing admin triage.');
  preIsHold = true;
  releaseState = 'HOLD';
  releaseContract.draftType = 'admin_triage';
  releaseContract.includeInternalQs = false;
}
if (preIsHold) {
  // Admin triage branch: QS review pack/schedule go to the internal thread only.
  includeInternalQs = false;
}
```

## Patch 5 — `include_internal_qs` at L1361–L1369

The internal QS pack is an independent READY-only decision. It must not inherit
the client draft branch:

```javascript
// P1-10: internal QS outputs require an independently proven READY state.
var includeInternalQs = releaseContract.includeInternalQs === true
  && releaseState === 'READY'
  && preIsHold === false
  && (payload.include_internal_qs === true);
```

## Patch 6 — acknowledgement body

Every accepted callback must report the contract it honoured so the backend's
`post_callback_with_retry()` can verify it:

```javascript
return ContentService.createTextOutput(JSON.stringify({
  ok: true,
  draft_id: draftId,
  draft_type: releaseContract.draftType,
  delivery_status: preIsHold ? 'held' : 'drafted',
  state: releaseState
})).setMimeType(ContentService.MimeType.JSON);
```

For a `job_failed` callback the acknowledgement stays:

```javascript
return ContentService.createTextOutput(JSON.stringify({
  ok: true,
  handled: 'failed_recorded',
  state: 'FAILED'
})).setMimeType(ContentService.MimeType.JSON);
```

A failed/quarantined job must never be acknowledged with `draft_type` or
`delivery_status: 'delivered'` (P1-05). The backend now stores
`delivery_status = 'failed_recorded'` for that acknowledgement.

## Verification checklist

1. `READY` callback → one `client_reply` draft; acknowledgement
   `draft_type: "client_reply"`, `delivery_status: "drafted"`.
2. `QUOTE_BLOCKED` callback → one `admin_triage` draft; acknowledgement
   `draft_type: "admin_triage"`, `delivery_status: "held"`; no client draft.
3. Repeat the same callback with the same `idempotency_key` → no second draft;
   the acknowledgement repeats the same `draft_id`.
4. `READY` + `include_internal_qs: true` → client reply plus internal QS pack.
5. `HOLD` + `include_internal_qs: true` → admin triage only; **no** internal QS
   pack is created in the client thread.
6. Callback with `release_state: "MAYBE_READY"` (unknown) → treated as HOLD.
7. Callback with a `pdf_path` containing `_QS_REVIEW_` and
   `release_state: "READY"` → forced to HOLD admin triage.
8. `job_failed` callback → `{ok: true, handled: "failed_recorded"}`; backend
   records `delivery_status = "failed_recorded"`, never `"delivered"`.
