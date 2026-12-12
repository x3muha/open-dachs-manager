# Hardening boundaries and operator recovery

This system cannot guarantee absolute safety. Controller protection remains in
the controller; ODM is not an emergency stop or a safety-certified controller.

## HTTP, proxy and local trust

All cookie-authenticated POST/DELETE requests, including login, require exactly
one matching Origin and Host plus X-Open-Dachs-Request: 1. POST bodies must be
JSON with a single nonnegative Content-Length. Bearer-only /api/v1 routes never
fall back to cookies. Client helpers already send the request guard.

Preserve the original Host through a reverse proxy. If the proxy rewrites Host,
configure root-owned OPEN_DACHS_PUBLIC_ORIGIN=https://tools.example (origin only,
no /dachs suffix). This pins the exact external origin and sets Secure cookies;
direct http://ip:8084 logins then fail by design. The configured base path
remains independent, e.g. /dachs. Forwarded headers are ignored by default and
never establish an origin on their own.

Optional proxy trust: root-owned OPEN_DACHS_TRUSTED_PROXIES=<proxy address[,CIDR]>
(empty = off). Only a TCP peer on that list may supply X-Forwarded-For (rightmost
untrusted hop is the client; malformed, oversized or >16-hop values fall back to
the proxy address) and X-Forwarded-Proto (http/https only). Wildcards, /0 and
networks wider than /16 (IPv4) or /48 (IPv6) are rejected at startup (the latter
only with OPEN_DACHS_TRUSTED_PROXIES_ALLOW_BROAD=1). Without PUBLIC_ORIGIN the
Origin must then equal <effective scheme>://Host and the Secure cookie flag
follows the effective scheme, so direct http and proxied https work side by
side (the direct path stays cleartext on the LAN; firewall it if undesired).
Through a trusted peer /healthz answers only {"ok": ...}. Login throttling counts
failures per effective client (IPv6 per /64, per user+IP with exponential
backoff, a global brake and a soft per-account limit that only affects unknown
IPs); without trusted proxies the proxy address is the client.

Direct HTTP remains supported for isolated local networks, but it does not
encrypt passwords/cookies: use TLS at the proxy for any untrusted network. Do
not expose the loopback bypass listener through a proxy. It never evaluates
Forwarded headers, never receives a trust list, and keeps its exact 127.0.0.1
Host/Origin and no-forwarding requirements.

The optional local-admin listener intentionally retains full local account/token
administration. A person/process with that local trust can create persistent
credentials; disabling the listener does not revoke those credentials. Audit
and explicitly revoke them when withdrawing local access. Changing this to a
nonpersistent kiosk role requires an operator policy decision, not an implicit
change hidden in a patch. The Unix worker socket's owning group similarly
confers hardware-level authority: never add unrelated services/users to it.

## Uncertain API write

A request_id reservation is retained after an exception once the write flow has
been entered. Even a validation failure inside that flow is conservatively
retained: a caller must not guess whether transport submission happened.

1. Stop the calling automation and disable its token; do not retry with a new ID.
2. Preserve a consistent SQLite backup and relevant write audit/worker error.
3. Read the actual affected state only through the exclusive worker after the
   transport is known healthy. Compare with intended value and audit evidence.
4. Treat a missing ACK/readback or cleanup confirmation as unknown, not failed.
   Have the operator decide whether a new explicitly authorized change is needed.
5. Keep the old reservation as permanent evidence. Do not delete pending rows
   or reset them to permit a blind retry. A new action may use a new ID only
   after that reconciliation and fresh validation. Pending IDs intentionally
   prevent token deletion; disable the token instead. No automatic expiry.

## Serial correspondence and Auth-0

The controller's TX packet sequence counts its own replies (+1 each) and is
otherwise independent of the host's TX counter, with one measured exception: it
is re-based when the host packet numbering wraps to 0 (live: reply 2 -> 0 on a
sync with packet 0). An equal number across that boundary is therefore not a
replay and does not latch; every other equal number still does, and the first
latch records the involved numbers in `origin_reason.detail`.
Block data lacks a block identifier. Pending data, invalid CRC/noise, duplicate
sequence, missing ACK and timeout taint the serial session and reject later
ordinary operations. A drain/reopen is not proof that a delayed same-CPU frame
belongs to a new request. A valid-looking delayed frame arriving at exactly the
wrong time cannot be fully disproved by this protocol; production qualification
needs passive traces and read-only soak, not host-sequence equality.

Authentication is bounded by the same lease as write/readback/validated Auth-0.
Cleanup uses the exact PW4 used for authentication. Cleanup failure is uncertainty
and must never cause an automatic write retry. Process kill, power loss, unplug
and systemd forced timeout can prevent cleanup despite Python finally blocks.
Preserve evidence, disable initiating automation, and use an explicitly approved
operator recovery procedure; do not restart repeatedly to clear a safety latch.

Updater quiescence queues behind a complete lease, rejects further serial work
and must positively confirm no cleanup uncertainty before stopping services.
A timeout is not successful quiescence. Resume only releases admission; it never
retries a write. First upgrade from older workers without this protocol requires
an operator-controlled drain/maintenance installation, not a bypass in the helper.

## Domain questions and retained evidence

Unknown fuel types retain the existing documented unbounded generator setpoint
policy because no validated range was supplied for those types. This is a
remaining domain decision; do not describe unknown-fuel setpoints as thermally
validated. Known gas/oil ranges and firmware-owned B50/B60 protections remain.

Decoded temperatures 0/90/-1/127/255 alone are not protocol evidence of sensor
faults. No global sentinel deletion runs. Historical records already removed by
older versions can only be recovered from verified backups; they cannot be
reconstructed. Established display plausibility ranges remain, not write limits.
History reduction preserves bucket extrema and endpoints; exact sub-bucket outage
boundaries remain uncertain. Zoom reloads the selected interval. Full scans now
trade more local CPU/I/O for retaining peaks; large-history performance must be
qualified on a representative private copy before rollout.

## Local candidate validation versus rollout

The hardening candidate was qualified offline with fake serial/PTY, real local
HTTP and executable Node drawing/zoom behavior. The installable QA wheel still
uses the existing version; it must not be published as a replacement asset for
an existing release. A separately authorized release needs a new version,
changelog/release metadata, explicit minimum helper compatibility, signed artifact
verification and CI. No service or controller action is implied by local tests.

Before rollout: qualify the exact adapter/controller's independent sequence
semantics from passive evidence; verify a consistent recovery set and rollback
on representative data; check serial ownership, proxy origin/base path and TLS;
upgrade helper and worker coherently. Full retention chart queries now inspect
all source samples to preserve extrema: benchmark the actual retained volume
on a private copy. A local synthetic 100,000-row/eight-series scan was below one
second, not proof of acceptable multi-million-row latency on the target host.


## Private pilot history acceleration (unpublished)

Large compact-history queries use a versioned disposable SQLite sidecar named
dachs-web.db.extrema-v1.sqlite3; the source schema and original history are
unchanged. A bounded background builder commits a watermark with a binary
first/last/min/max summary pyramid. Exact raw boundary reads preserve arbitrary
zoom bucket edges; no sparse/stride fallback is allowed. At most two history
batches are admitted per web process. Incomplete/busy/cancelled coverage returns
HTTP503 with history_complete=false and Retry-After, never an empty-success
chart. Small indexed ranges up to4096 samples remain exact without the sidecar.

A first backfill can take minutes and must not be included in a serial/web-stop
maintenance window. The source contract is chronological append with prefix
retention. Historical/backdated INSERT OR REPLACE triggers resumable chronological
rebuilding. Arbitrary in-place UPDATE/restore requires a new generation token;
do not reuse a stale index after an in-place restore. File
replacement and watermark mismatch invalidate coverage. The sidecar is not a
backup or authority for original data. Code rollback leaves original history
intact; old code ignores this derived file. Only remove/rebuild the sidecar
with builder/query processes stopped, never delete the source database.

The private development/local version pauses stable-channel checks/automatic
staging. The root public-update helper still accepts only stable metadata;
returning to a signed stable release needs separately authorized coordinated
maintenance, not fabricated release assets or disabled signature verification.
