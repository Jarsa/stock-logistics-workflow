# Copyright 2026 Jarsa
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
from datetime import datetime, time, timedelta

from pytz import timezone, utc

from odoo import api, fields, models

from .stock_picking import STUCK_ACTIVITY_TYPE

PENDING_STATES = ("confirmed", "waiting", "assigned")
QUEUE_ORDER = "priority desc, scheduled_date asc, id asc"


class StockPickingType(models.Model):
    _inherit = "stock.picking.type"

    responsible_user_ids = fields.Many2many(
        comodel_name="res.users",
        relation="stock_picking_type_responsible_user_rel",
        string="Responsible Pool",
        domain=[("share", "=", False)],
        help="Internal users that receive the transfers of this operation "
        "type automatically, e.g. warehouse operators restricted to their "
        "operation types. The transfer goes to the user with the lowest "
        "pending workload.",
    )
    responsible_assign_mode = fields.Selection(
        selection=[
            ("manual", "Manual"),
            ("ready", "When the transfer is ready"),
            ("previous", "Together with the previous operation"),
        ],
        string="Responsible Assignment",
        default="manual",
        required=True,
        help="Manual: nothing is assigned automatically.\n"
        "When the transfer is ready: assign the responsible as soon as the "
        "transfer is reserved.\n"
        "Together with the previous operation: assign the responsible when "
        "the chained previous transfer (e.g. pick before pack) gets its own "
        "responsible, so both users are known from the start.",
    )
    responsible_assign_same_user = fields.Boolean(
        string="Same Responsible as Previous Operation",
        help="Copy the responsible of the previous transfer instead of "
        "balancing the workload within the pool of this operation type.",
    )
    responsible_assign_max_pending = fields.Integer(
        string="Max Pending Transfers per User",
        default=0,
        help="Transfers a user can have pending at the same time. Beyond it "
        "the transfer waits unassigned and is handed out when the user "
        "finishes one, so the work flows as a queue. 0 means no limit.",
    )
    responsible_assign_load = fields.Selection(
        selection=[
            ("moves", "Number of lines"),
            ("quantity", "Quantity"),
            ("pickings", "Number of transfers"),
        ],
        string="Workload Measure",
        default="moves",
        required=True,
        help="What is summed over the pending transfers of each user to pick "
        "the least loaded one.",
    )
    responsible_release_minutes = fields.Integer(
        string="Release Unstarted After (Minutes)",
        default=0,
        help="Working minutes a user has to start a transfer. After them the "
        "transfer is handed out to another user of the pool as soon as one is "
        "free. A transfer already started is never taken away. 0 means never.",
    )
    responsible_notify_minutes = fields.Integer(
        string="Notify Unfinished After (Minutes)",
        default=0,
        help="Working minutes after which a transfer already started and not "
        "finished is notified, once, with an activity. 0 means never.",
    )
    responsible_notify_user_id = fields.Many2one(
        comodel_name="res.users",
        string="Notify To",
        domain=[("share", "=", False)],
        help="Who receives the activity, e.g. the warehouse supervisor.",
    )
    responsible_calendar_id = fields.Many2one(
        comodel_name="resource.calendar",
        string="Warehouse Working Hours",
        check_company=True,
        domain=[("flexible_hours", "=", False)],
        help="The minutes to release or notify are counted only within these "
        "hours, so nothing expires overnight. By default, the working hours of "
        "the company.",
    )

    def _get_assignable_users(self):
        self.ensure_one()
        return self.responsible_user_ids.filtered(
            lambda u: u.active and u.picking_assign_available
        )

    def _get_picking_load(self, picking):
        if self.responsible_assign_load == "quantity":
            return sum(picking.move_ids.mapped("product_uom_qty"))
        if self.responsible_assign_load == "pickings":
            return 1
        return len(picking.move_ids)

    def _get_least_loaded_user(self, users):
        """Return the user of ``users`` with the lowest pending workload on
        this operation type, or an empty recordset when every user already
        has the maximum of pending transfers. Ties are broken by the number
        of pending transfers, then by the work finished today and then by user
        id."""
        self.ensure_one()
        pending = self._get_pending_pickings(users).grouped("user_id")
        users = self._get_free_users(users)
        if not users:
            return self.env["res.users"]

        def workload(user):
            pickings = pending.get(user, [])
            return sum(map(self._get_picking_load, pickings)), len(pickings)

        lowest = min(map(workload, users))
        users = users.filtered(lambda u: workload(u) == lowest)
        if len(users) > 1:
            finished = self._get_finished_load_today(users)
            return min(users, key=lambda u: (finished[u], u.id))
        return users

    def _get_pending_pickings(self, users):
        self.ensure_one()
        return self.env["stock.picking"].search(
            [
                ("picking_type_id", "=", self.id),
                ("user_id", "in", users.ids),
                ("state", "in", PENDING_STATES),
            ],
            order=QUEUE_ORDER,
        )

    def _get_free_users(self, users, finishing=None):
        """Users below the maximum of pending transfers, not counting the
        ``finishing`` ones, about to be done."""
        self.ensure_one()
        maximum = self.responsible_assign_max_pending
        if not maximum:
            return users
        pending = self._get_pending_pickings(users)
        if finishing:
            pending -= finishing
        pending = pending.grouped("user_id")
        return users.filtered(lambda u: len(pending.get(u, [])) < maximum)

    def _get_finished_load_today(self, users):
        self.ensure_one()
        calendar = self._get_responsible_calendar()
        tz = timezone(calendar.tz or self.env.user.tz or "UTC")
        today = datetime.now(tz).date()
        midnight = tz.localize(datetime.combine(today, time.min)).astimezone(utc)
        finished = self.env["stock.picking"].search(
            [
                ("picking_type_id", "=", self.id),
                ("user_id", "in", users.ids),
                ("state", "=", "done"),
                ("date_done", ">=", midnight.replace(tzinfo=None)),
            ]
        )
        load = dict.fromkeys(users, 0.0)
        for picking in finished:
            load[picking.user_id] += self._get_picking_load(picking)
        return load

    def _get_responsible_calendar(self):
        self.ensure_one()
        return self.responsible_calendar_id or self.company_id.resource_calendar_id

    def _get_responsible_minutes(self, since):
        """Working minutes elapsed since the given date."""
        self.ensure_one()
        now = fields.Datetime.now()
        calendar = self._get_responsible_calendar()
        if not calendar:
            return (now - since).total_seconds() / 60
        return calendar.get_work_hours_count(since, now) * 60

    def _filter_queue_types(self):
        return self.filtered(
            lambda t: t.responsible_assign_mode == "ready"
            and t.responsible_assign_max_pending
        )

    def _get_expired_pickings(self, minutes):
        """Ready transfers that their responsible has had for longer than the
        given working minutes, most urgent first."""
        self.ensure_one()
        return (
            self.env["stock.picking"]
            .search(
                [
                    ("picking_type_id", "=", self.id),
                    ("state", "=", "assigned"),
                    ("user_id", "in", self.responsible_user_ids.ids),
                    (
                        "responsible_assign_date",
                        "<=",
                        fields.Datetime.now() - timedelta(minutes=minutes),
                    ),
                ],
                order=QUEUE_ORDER,
            )
            .filtered(
                lambda p: self._get_responsible_minutes(p.responsible_assign_date)
                >= minutes
            )
        )

    def _release_stuck_pickings(self, finishing=None):
        """Take the transfers not started in time away from their user, only
        when somebody else can process them right now: one per free user.

        With ``finishing``, transfers about to be done, the free users are the
        ones finishing them. Those cannot receive work yet, so the transfer
        goes back to the queue, handed out when the others are done.

        A partially reserved transfer, assigned by hand, stays with its user.
        """
        released = self.env["stock.picking"]
        for picking_type in self._filter_queue_types().filtered(
            "responsible_release_minutes"
        ):
            users = picking_type._get_assignable_users()
            if finishing:
                users &= finishing.filtered(
                    lambda p, t=picking_type: p.picking_type_id == t
                ).user_id
            users = picking_type._get_free_users(users, finishing)
            if not users:
                continue
            expired = picking_type._get_expired_pickings(
                picking_type.responsible_release_minutes
            )
            if finishing:
                expired -= finishing
            for picking in expired.filtered(
                lambda p: p._is_fully_reserved() and not p._is_started()
            ):
                candidates = users - picking.user_id
                if not candidates:
                    continue
                if finishing:
                    users -= candidates[:1]
                    # An automation on the change of responsible may hand out the
                    # queue right here, before the others are done
                    picking.with_context(responsible_releasing=True).write(
                        {
                            "responsible_released_user_id": picking.user_id.id,
                            "user_id": False,
                        }
                    )
                else:
                    user = picking_type._get_least_loaded_user(candidates)
                    users -= user
                    picking.user_id = user
                    picking._auto_assign_chained_responsible()
                released |= picking
        return released

    def _notify_stuck_pickings(self):
        for picking_type in self._filter_queue_types().filtered(
            lambda t: t.responsible_notify_minutes and t.responsible_notify_user_id
        ):
            user = picking_type.responsible_notify_user_id
            minutes = picking_type.responsible_notify_minutes
            for picking in picking_type._get_expired_pickings(minutes).filtered(
                lambda p: not p.responsible_stuck_notified and p._is_started()
            ):
                picking.activity_schedule(
                    STUCK_ACTIVITY_TYPE,
                    summary=self.with_context(lang=user.lang).env._(
                        "%(user)s has not finished %(picking)s in %(minutes)s minutes",
                        user=picking.user_id.name,
                        picking=picking.name,
                        minutes=minutes,
                    ),
                    user_id=user.id,
                )
                picking.responsible_stuck_notified = True

    @api.model
    def _cron_release_stuck_pickings(self):
        picking_types = self.search(
            [
                "|",
                ("responsible_release_minutes", ">", 0),
                ("responsible_notify_minutes", ">", 0),
            ]
        )._filter_queue_types()
        # transfers assigned before the feature was in use start counting now
        self.env["stock.picking"].search(
            [
                ("picking_type_id", "in", picking_types.ids),
                ("state", "=", "assigned"),
                ("user_id", "!=", False),
                ("responsible_assign_date", "=", False),
            ]
        ).write({"responsible_assign_date": fields.Datetime.now()})
        released = picking_types._release_stuck_pickings()
        # who lost the transfer is free now
        released.picking_type_id._assign_queued_pickings()
        picking_types._notify_stuck_pickings()

    def _return_user_pickings(self, users):
        """Hand out to others what the given users, now absent, did not start."""
        for picking_type in self.filtered(
            lambda t: t.responsible_assign_mode != "manual"
            and not t.responsible_assign_same_user
        ):
            pickings = picking_type._get_pending_pickings(users).filtered(
                lambda p: not p._is_started()
            )
            if picking_type._filter_queue_types():
                pickings.user_id = False
                picking_type._assign_queued_pickings()
            else:
                pickings._auto_assign_responsible()

    def _assign_queued_pickings(self):
        """Hand out the ready transfers waiting for a responsible, most
        urgent first, until every user of the pool is at its maximum."""
        for picking_type in self._filter_queue_types():
            users = picking_type._get_assignable_users()
            queued = (
                self.env["stock.picking"]
                .search(
                    [
                        ("picking_type_id", "=", picking_type.id),
                        ("state", "=", "assigned"),
                        ("user_id", "not in", users.ids),
                    ],
                    order=QUEUE_ORDER,
                )
                .filtered(
                    lambda p: p._is_fully_reserved()
                    and not (p.user_id and p._is_started())
                )
            )
            for picking in queued:
                if not picking_type._get_free_users(users):
                    break
                picking._auto_assign_responsible()
