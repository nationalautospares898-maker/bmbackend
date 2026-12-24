"""A notification kind for a part entered on a bill and kept nowhere yet.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-18

The owner asked (2026-12-18) for the counter to be able to sell a part the shop has
never stocked:

> When I'm entering the bill, let's say I don't have some item in the already presented
> stock. When I enter a new item, it should directly be entered in the bill, and for
> that moment, I should be able to print it. Later, when I come to the stock section, I
> should get a notification that this is the particular stock you have entered at the
> time in the bill.

The sale itself needs nothing new: the part is created through the existing stock-entry
path (`domain/stockentry/service.py`) before the bill is finalised, so by the time
`POST /sales:finalize` runs it is an ordinary product with ordinary stock and the
finalisation transaction (invariant 6) is **completely untouched**. What is missing
afterwards is only an *address* — the part sits on no shelf, so the next person to look
for it has nowhere to be sent.

This migration adds the one `notification_kind` that says so. Everything else the
feature needs already exists: `notifications` carries `entity_type`/`entity_id`, and
`0025`'s partial unique index on `(business_id, kind, entity_id) WHERE status =
'active'` is what keeps one part from raising the same prompt twice.

## Why a notification rather than a new table

A "pending placement" is a condition that is open until somebody fixes it, which is
exactly what `notifications` already models — including the distinction the lifecycle
exists for: **dismissing is not resolving**. Only `LocationService.place` moves one of
these to `resolved`, because only putting the part on a shelf actually answers the
question; the owner clicking the bell away leaves it `dismissed`, and the part still
shows up in the Stock area's "needs an address" list. A bespoke table would have had to
re-earn all of that.

## Why `stock_placement` and not `stock_reminder`

`stock_reminder` (migration `0025`) is a scheduled nudge to go and look at stock in
general. This one names **one part**, carries its id in `entity_id`, and is resolved by
a specific action. Reusing the older kind would have made the two indistinguishable in
the bell and in `resolve_for_entity`, which matches on kind.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Written as a literal rather than interpolated from `infra/db/enums.py`. A migration
#: has to keep describing the schema it created even after the enum moves on, which is
#: the same reason `0025` spells its four values out.
_NEW_KIND = "stock_placement"


def upgrade() -> None:
    # `IF NOT EXISTS` for the same reason `0025` uses it: re-running a migration against
    # a database that already has the value is a no-op rather than a failure.
    #
    # Postgres 12+ permits `ADD VALUE` inside a transaction block provided the new value
    # is not *used* in that same transaction. Nothing here inserts a notification, so the
    # ordinary transactional migration is safe — and `0025` added four values the same
    # way against the same type.
    op.execute(f"ALTER TYPE notification_kind ADD VALUE IF NOT EXISTS '{_NEW_KIND}'")


def downgrade() -> None:
    """Deliberately a no-op, and this is the honest implementation rather than a missing
    one.

    **Postgres cannot remove a value from an enum type.** The only mechanisms are
    rewriting the type and every column that uses it, or leaving the value in place;
    `0025` faced the identical question for its four kinds and answered it the same way.

    Dropping and recreating `notification_kind` would mean rewriting the whole
    `notifications` table — a table that holds a real record of what the shop was told
    and when — in order to retire a label that costs nothing to leave behind. An unused
    enum value is inert: no row references it once the application stops writing it, and
    no constraint depends on it.

    So the downgrade is tested and it passes; what it asserts is that going back does not
    corrupt anything, not that the label disappears.
    """
