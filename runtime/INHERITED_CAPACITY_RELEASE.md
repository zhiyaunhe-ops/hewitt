# Explicit inherited internal capacity release
This maintenance-only Store API is not a scheduler trigger or a browser/client action.
Use only after authorized read-only evidence review. Never change a business outcome, item,
lock, lease, or provider attempt to make a release pass. Never use cancel_unstarted for
completed children.

Call Store.release_completed_inherited_capacity using named parent_request_id, children,
actor, reason. Each exact requested child is an object with id, generation and logical_resource.
The API uses the recorded parent artifact directory; it does not accept an override run or
paths supplied by the operator. It requires matching exact run.json/released parent slot
identity and timestamps, canonical current child resource and exact task provenance,
authoritative DSH parent-to-plan link and exact historical revision/member,
single unstarted child reservation, no independent child attempt, unique provider SID,
completed evidence inside the actual native process lifetime, no active resource peer.
The full batch passes or none releases. No duplicate notification is emitted on retries.
A business outcome of unknown may coexist with independently proven executor termination.
An intermediate provider_finished bookkeeping event is not the actual exit timestamp.

For an accepted batch, only provider_slots and one audit event per released child change.
Any active, missing or ambiguous identity, event, or mapped resource leaves all unchanged.
Do not apply to existing databases without a reviewed rollout procedure and isolated tests.
