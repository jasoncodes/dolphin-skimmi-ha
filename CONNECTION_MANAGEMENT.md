# Connection ownership

## Ownership contracts

1. Give each foreground operation its own handle, released by identity rather
   than by a shared stack. Keep queued and shared work owned if a caller cancels.
2. Own each configuration, telemetry and control response from registration
   through response, rejection, timeout, cancellation or transport failure.
3. Reserve ownership before scheduling background work or waiting for a lock.
4. Protect every serialized frame write with a private write lease. Recovery and
   shutdown writes also await their protocol responses under request leases.
5. Make graceful close atomic against acquisition and use the same primitives in
   Home Assistant and the CLI.

These contracts are implemented in the shared connection manager, request
session, control engine, telemetry engine and serialized frame writer.

## Lifetimes

Each acquisition creates an independent token, even when another operation has
the same reason. Release is idempotent. An operation releases only its own token.
The reasons property is a deduplicated diagnostic view, not ownership storage.

Foreground HA commands retain the handle returned by connection preparation
until the command and status confirmation finish. The control operation guard
owns queued work while waiting for its serialization lock. Collapsed manual
requests retain a separate handle until their completion future resolves, even
if the caller cancels its shielded wait. Shared connection setup retains its own
handle independently of the callers waiting for it.

Configuration refresh reserves a handle synchronously before scheduling its
task. Individual configuration reads and writes retain private handles through
their correlated replies. Write ownership includes waiting for the write lock.
Transport failure fails both read and write response routers. Read ownership
uses the snapshot/poll reason; config is reserved for applying configuration
changes, including their confirming readback. Active quick and full updates
take priority over background read ownership in the connection reason.

Temporary connect can add its ten-minute lease to an existing short-mode
connection. While that lease is active, the connection reason is temporary and
the button is unavailable. Other leases remain held and resume determining the
reason when the temporary lease expires.

Telemetry requests keep handles in the pending-request registry, releasing the
matching handle when a valid response is consumed. Queued snapshots and battery
requests reserve ownership before task creation. Requests expire at the existing
stale-response deadline (120 seconds), or at the enclosing short-session probe
deadline (normally 10 seconds, 30 seconds for a full update). Response batching
is preserved: sending the next opcode does not require the previous response,
but the outstanding operation continues to own the connection. Background
snapshots coalesce requests for an opcode that is already awaiting a reply,
so fresh snapshots cannot keep replacing an unanswered read with another hold.

Cleaning, mode-change, and raw CLI commands wait up to ten seconds for a
matching response. Cleaning and mode-change commands require a success ACK;
raw commands accept the matching data response without interpreting it as an
ACK. Manual motor intent holds a stream lease, sends changes immediately,
and repeats the current body every second. Successful motor ACKs refresh a
shared heartbeat; five seconds of silence triggers recovery. Mode changes
stop the stream first. Recovery remains best effort: timeout or rejection is
logged and cleanup proceeds. During shutdown each safety command gets at
most four seconds, leaving room for both all-off and manual-exit plus
transport teardown within HA's ten-second unload callback budget.

## Closing

Normal idle teardown requires zero leases, including setup and finite request
leases. The manager's begin_close checks that condition and reserves closing
without yielding. New foreground acquisitions wait until finish_close; they
then prepare the new transport rather than using the closing client. Concurrent
teardown callers share the existing teardown task.

Activity holds and finite request ownership have different presentation effects.
persistent_held describes manual, pickup, charging and explicit hold activity;
finite config, telemetry and write requests prevent teardown without turning a
poll into a persistent activity session. can_disconnect checks all ownership.
The five-second dwell and five-second protocol quiet period are additional idle
policy. A settle deadline does not override a live lease.

Explicit shutdown and transport resets can terminate outstanding requests.
Transport loss cannot be prevented by a lease; engines fail or expire their
pending work so each private handle can release normally. No ACK is fabricated.

## CLI parity

SkimmiSession gives the same manager to all three engines and the serialized
writer. Raw sends await responses. Transport loss invalidates control,
configuration and telemetry work through the shared engine APIs. Debug
notifications are subscribed before protocol notifications, matching HA.
The CLI remains an explicitly connected interactive session; it does not copy
HA-specific advertisement scheduling, entities or polling-mode policy.

New Home Assistant connection attempts wait at least five seconds after the
previous disconnect completes or transport loss is observed, including manual
requests. Concurrent callers share the setup and its wait. The next periodic
poll retains its existing cadence.
