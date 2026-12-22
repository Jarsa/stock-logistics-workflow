Nothing has to be done: the responsible is set when the transfer is reserved
(check availability, scheduler, order confirmation or backorder creation).

Only fully reserved transfers are handed out. A partially reserved transfer
(ready under the *As soon as possible* shipping policy) waits without
responsible until every line is reserved; it can still be assigned by hand or
with *Reassign Responsible*.

A responsible set by hand to a user of the pool is respected. A responsible
outside the pool (the salesperson that confirmed the order, the scheduler) is
replaced.

With a maximum of pending transfers per user, the transfers waiting for a
responsible are the ready ones without responsible. They are handed out when
a transfer is validated or cancelled, or when a user becomes available again.

With *Release Unstarted After (Minutes)*, a scheduled action checks every 5
minutes the transfers that nobody started. If another user of the pool is free
it receives the transfer; if everybody is busy it stays with its user, who can
still start it, until somebody else finishes. Whoever finishes may get a more
urgent transfer of the queue instead: then the released one goes back to its
user. A partially reserved transfer, assigned by hand, is never released. The
chained transfer (e.g. the pack) keeps its responsible, unless it is always the
same user. The time starts again with every change of responsible. The optional
columns *Responsible Since* and *Started by Responsible* of the list help to
follow it.

A transfer counts as started when it has a picked line. The barcode app saves
the picked lines only on leaving or validating, so a module that depends on it
can call `_mark_responsible_started` when the user opens the transfer.

The transfer shows its *Progress* (picked lines over total lines) and is
*In Progress* once the operator picked a line, e.g. by scanning it in the
barcode app. The *In Progress* filter lists them.

To redistribute the work, select the transfers in the list and run
*Reassign Responsible*, or use the same action on the transfer form. It
ignores the current responsible and picks the least loaded available user,
but skips the transfers already started: to take one away from its operator,
change the responsible by hand.

The field *Next Operation Responsible* on the transfer shows who is in charge
of the following chained transfer (e.g. who packs what is being picked).
Changing it there changes the responsible of that transfer.
