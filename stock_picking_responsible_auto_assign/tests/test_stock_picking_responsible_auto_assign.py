# Copyright 2026 Jarsa
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
import warnings
from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase


class TestStockPickingResponsibleAutoAssign(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.warehouse = cls.env.ref("stock.warehouse0")
        cls.stock_location = cls.warehouse.lot_stock_id
        cls.pack_location = cls.env["stock.location"].create(
            {"name": "Packing Zone", "location_id": cls.stock_location.id}
        )
        cls.customer_location = cls.env.ref("stock.stock_location_customers")
        group = cls.env.ref("stock.group_stock_user")
        cls.picker_a, cls.picker_b, cls.packer_c, cls.packer_d = (
            cls.env["res.users"].create(
                {
                    "name": name,
                    "login": name.lower(),
                    "group_ids": [Command.link(group.id)],
                }
            )
            for name in ("Picker A", "Picker B", "Packer C", "Packer D")
        )
        cls.pick_type = cls.env["stock.picking.type"].create(
            {
                "name": "Pick",
                "code": "internal",
                "sequence_code": "TPICK",
                "warehouse_id": cls.warehouse.id,
                "default_location_src_id": cls.stock_location.id,
                "default_location_dest_id": cls.pack_location.id,
                "reservation_method": "manual",
                "responsible_assign_mode": "ready",
                "responsible_user_ids": [
                    Command.set((cls.picker_a | cls.picker_b).ids)
                ],
            }
        )
        cls.pack_type = cls.env["stock.picking.type"].create(
            {
                "name": "Pack",
                "code": "outgoing",
                "sequence_code": "TPACK",
                "warehouse_id": cls.warehouse.id,
                "default_location_src_id": cls.pack_location.id,
                "default_location_dest_id": cls.customer_location.id,
                "responsible_assign_mode": "previous",
                "responsible_user_ids": [
                    Command.set((cls.packer_c | cls.packer_d).ids)
                ],
            }
        )
        cls.products = cls.env["product.product"].create(
            [{"name": f"Product {i}", "is_storable": True} for i in range(60)]
        )
        for product in cls.products:
            cls.env["stock.quant"]._update_available_quantity(
                product, cls.stock_location, 1000
            )

    def _create_picking(self, picking_type, lines, orig_moves=None, qty=1):
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": picking_type.id,
                "location_id": picking_type.default_location_src_id.id,
                "location_dest_id": picking_type.default_location_dest_id.id,
                "move_ids": [
                    Command.create(
                        {
                            "product_id": product.id,
                            "product_uom_qty": qty,
                            "location_id": picking_type.default_location_src_id.id,
                            "location_dest_id": (
                                picking_type.default_location_dest_id.id
                            ),
                        }
                    )
                    for product in self.products[:lines]
                ],
            }
        )
        if orig_moves:
            for move, orig in zip(picking.move_ids, orig_moves, strict=True):
                move.move_orig_ids = orig
        picking.action_confirm()
        return picking

    def _create_chain(self, lines, qty=1):
        """A pick ready to be reserved, chained to a waiting pack."""
        pick = self._create_picking(self.pick_type, lines, qty=qty)
        pack = self._create_picking(
            self.pack_type, lines, orig_moves=pick.move_ids, qty=qty
        )
        self.assertEqual(pack.state, "waiting")
        return pick, pack

    def test_01_least_loaded_by_lines(self):
        big, _ = self._create_chain(60)
        small_1, _ = self._create_chain(2)
        small_2, _ = self._create_chain(2)
        big.action_assign()
        self.assertEqual(big.user_id, self.picker_a)
        small_1.action_assign()
        self.assertEqual(small_1.user_id, self.picker_b)
        small_2.action_assign()
        # B has 2 lines pending, A has 60: B gets it again
        self.assertEqual(small_2.user_id, self.picker_b)

    def test_02_unavailable_user_is_skipped(self):
        self.picker_a.picking_assign_available = False
        for _i in range(3):
            pick, _ = self._create_chain(1)
            pick.action_assign()
            self.assertEqual(pick.user_id, self.picker_b)

    def test_03_manual_choice_in_pool_is_kept(self):
        pick, _ = self._create_chain(1)
        # created by the admin (default responsible), who is not in the pool
        self.assertEqual(pick.user_id, self.env.user)
        pick.user_id = self.picker_b
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_b)
        # repeated reservations do not reshuffle
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_b)

    def test_04_backorder_is_assigned(self):
        pick, _ = self._create_chain(1, qty=10)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_a)
        pick.move_ids.quantity = 4
        pick.move_ids.picked = True
        pick.with_context(skip_backorder=True).button_validate()
        backorder = pick.backorder_ids
        self.assertFalse(backorder.user_id)
        backorder.action_assign()
        self.assertEqual(backorder.state, "assigned")
        # nobody has anything pending: B gets it, A already worked today
        self.assertEqual(backorder.user_id, self.picker_b)

    def test_05_chained_pack_balanced_in_its_pool(self):
        pick_1, pack_1 = self._create_chain(60)
        pick_2, pack_2 = self._create_chain(2)
        pick_1.action_assign()
        self.assertEqual(pack_1.user_id, self.packer_c)
        self.assertEqual(pick_1.next_picking_user_id, self.packer_c)
        pick_2.action_assign()
        self.assertEqual(pack_2.user_id, self.packer_d)
        self.assertEqual(pick_2.next_picking_user_id, self.packer_d)

    def test_06_chained_pack_same_user(self):
        self.pack_type.responsible_assign_same_user = True
        pick, pack = self._create_chain(3)
        pick.action_assign()
        self.assertEqual(pack.user_id, pick.user_id)

    def test_07_chain_three_levels(self):
        ship_type = self.pack_type.copy(
            {
                "name": "Ship",
                "sequence_code": "TSHIP",
                "responsible_assign_same_user": True,
            }
        )
        pick, pack = self._create_chain(2)
        ship = self._create_picking(ship_type, 2, orig_moves=pack.move_ids)
        pick.action_assign()
        self.assertEqual(pack.user_id, self.packer_c)
        self.assertEqual(ship.user_id, self.packer_c)

    def test_08_manual_mode_does_nothing(self):
        self.pick_type.responsible_assign_mode = "manual"
        pick, pack = self._create_chain(1)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.env.user)
        self.assertEqual(pack.user_id, self.env.user)

    def test_09_reassign_forces_least_loaded(self):
        pick_1, _ = self._create_chain(60)
        pick_2, _ = self._create_chain(2)
        pick_1.action_assign()
        pick_2.action_assign()
        self.assertEqual(pick_2.user_id, self.picker_b)
        self.picker_b.picking_assign_available = False
        pick_2.action_auto_assign_responsible()
        self.assertEqual(pick_2.user_id, self.picker_a)

    def test_10_load_measures(self):
        self.pick_type.responsible_assign_load = "quantity"
        pick_1, _ = self._create_chain(1, qty=100)
        pick_2, _ = self._create_chain(5, qty=1)
        pick_3, _ = self._create_chain(1, qty=1)
        pick_1.action_assign()
        pick_2.action_assign()
        pick_3.action_assign()
        # A: 100 units, B: 5 units -> B gets the third one
        self.assertEqual(pick_1.user_id, self.picker_a)
        self.assertEqual(pick_2.user_id, self.picker_b)
        self.assertEqual(pick_3.user_id, self.picker_b)

        self.pick_type.responsible_assign_load = "pickings"
        pick_4, _ = self._create_chain(1)
        pick_4.action_assign()
        # A: 1 transfer, B: 2 transfers -> A
        self.assertEqual(pick_4.user_id, self.picker_a)

    def test_11_pack_confirmed_after_pick_is_assigned(self):
        pick = self._create_picking(self.pick_type, 2)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_a)
        pack = self._create_picking(self.pack_type, 2, orig_moves=pick.move_ids)
        self.assertEqual(pack.user_id, self.packer_c)
        self.assertEqual(pick.next_picking_user_id, self.packer_c)

    def test_12_no_pool_does_nothing(self):
        self.pick_type.responsible_user_ids = False
        pick, _ = self._create_chain(1)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.env.user)

    def _validate(self, picking):
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
        picking.move_ids.picked = True
        picking.button_validate()

    def test_13_queue_one_at_a_time(self):
        self.pick_type.responsible_assign_max_pending = 1
        pick_1, pack_1 = self._create_chain(60)
        pick_2, _ = self._create_chain(2)
        pick_3, pack_3 = self._create_chain(2)
        pick_4, _ = self._create_chain(2, qty=1)
        pick_4.priority = "1"
        for pick in (pick_1, pick_2, pick_3, pick_4):
            pick.action_assign()
        self.assertEqual(pick_1.user_id, self.picker_a)
        self.assertEqual(pick_2.user_id, self.picker_b)
        # both at their maximum: the rest wait unassigned, pack too
        self.assertFalse(pick_3.user_id)
        self.assertFalse(pick_4.user_id)
        self.assertEqual(pack_1.user_id, self.packer_c)
        self.assertNotIn(pack_3.user_id, self.packer_c | self.packer_d)
        # repeated reservation does not assign either
        pick_3.action_assign()
        self.assertFalse(pick_3.user_id)
        # B finishes: the urgent one goes to B, with its pack
        self._validate(pick_2)
        self.assertEqual(pick_4.user_id, self.picker_b)
        self.assertFalse(pick_3.user_id)
        self._validate(pick_4)
        self.assertEqual(pick_3.user_id, self.picker_b)
        self.assertEqual(pack_3.user_id, self.packer_d)

    def test_14_queue_cancel_and_availability(self):
        self.pick_type.responsible_assign_max_pending = 1
        self.picker_b.picking_assign_available = False
        pick_1, _ = self._create_chain(1)
        pick_2, _ = self._create_chain(1)
        (pick_1 | pick_2).action_assign()
        self.assertEqual(pick_1.user_id, self.picker_a)
        self.assertFalse(pick_2.user_id)
        self.picker_b.picking_assign_available = True
        self.assertEqual(pick_2.user_id, self.picker_b)
        pick_3, _ = self._create_chain(1)
        pick_3.action_assign()
        self.assertFalse(pick_3.user_id)
        pick_1.action_cancel()
        self.assertEqual(pick_3.user_id, self.picker_a)

    def test_15_no_limit_assigns_everything(self):
        picks = [self._create_chain(1)[0] for _ in range(4)]
        for pick in picks:
            pick.action_assign()
        self.assertTrue(all(p.user_id in self.picker_a | self.picker_b for p in picks))

    def test_16_next_responsible_editable(self):
        pick, pack = self._create_chain(2)
        pick.action_assign()
        self.assertEqual(pick.next_picking_id, pack)
        self.assertEqual(pick.next_picking_user_id, self.packer_c)
        pick.next_picking_user_id = self.packer_d
        self.assertEqual(pack.user_id, self.packer_d)
        pack.user_id = self.packer_c
        self.assertEqual(pick.next_picking_user_id, self.packer_c)
        self._validate(pick)
        self._validate(pack)
        self.assertFalse(pick.next_picking_id)

    def test_17_progress_and_in_progress(self):
        pick, _ = self._create_chain(3)
        self.assertEqual(pick.picking_progress, "0/3")
        self.assertFalse(pick.is_in_progress)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_a)
        line = pick.move_line_ids[0]
        line.quantity = line.quantity
        line.picked = True
        self.assertEqual(pick.picking_progress, "1/3")
        self.assertTrue(pick.is_in_progress)
        self.assertIn(
            pick, self.env["stock.picking"].search([("is_in_progress", "=", True)])
        )
        self.assertNotIn(
            pick, self.env["stock.picking"].search([("is_in_progress", "=", False)])
        )
        # reassign skips it, and complains when there is nothing else to do
        other, _ = self._create_chain(1)
        other.action_assign()
        self.assertEqual(other.user_id, self.picker_b)
        self.picker_b.picking_assign_available = False
        (pick | other).action_auto_assign_responsible()
        self.assertEqual(pick.user_id, self.picker_a)
        self.assertEqual(other.user_id, self.picker_a)
        with self.assertRaises(UserError):
            pick.action_auto_assign_responsible()
        self._validate(pick)
        self.assertFalse(pick.is_in_progress)

    def test_18_partially_reserved_waits(self):
        self.pick_type.responsible_assign_max_pending = 1
        pickers = self.picker_a | self.picker_b
        scarce = self.products[1]
        self.env["stock.quant"]._update_available_quantity(
            scarce, self.stock_location, -1000
        )
        partial = self._create_picking(self.pick_type, 2)
        partial.action_assign()
        # ready under the "as soon as possible" policy, but not completable
        self.assertEqual(partial.state, "assigned")
        self.assertNotIn(partial.user_id, pickers)
        pick_a = self._create_picking(self.pick_type, 1)
        pick_b = self._create_picking(self.pick_type, 1)
        queued = self._create_picking(self.pick_type, 1)
        (pick_a | pick_b | queued).action_assign()
        self.assertEqual(pick_a.user_id, self.picker_a)
        self.assertEqual(pick_b.user_id, self.picker_b)
        # the queue skips the older partial transfer
        self._validate(pick_b)
        self.assertEqual(queued.user_id, self.picker_b)
        self.assertNotIn(partial.user_id, pickers)
        # once fully reserved it is handed out, and by hand it always can
        self.env["stock.quant"]._update_available_quantity(
            scarce, self.stock_location, 5
        )
        self._validate(pick_a)
        self.assertNotIn(partial.user_id, pickers)
        partial.action_assign()
        self.assertEqual(partial.user_id, self.picker_a)

    def test_19_tie_goes_to_who_worked_less_today(self):
        self.pick_type.responsible_assign_max_pending = 1
        for user, lines in ((self.picker_a, 3), (self.picker_b, 1), (self.picker_b, 1)):
            pick, _ = self._create_chain(lines)
            pick.user_id = user
            pick.action_assign()
            self._validate(pick)
        pick, _ = self._create_chain(1)
        pick.action_assign()
        # A finished 3 lines and B only 2, although in more transfers
        self.assertEqual(pick.user_id, self.picker_b)
        # what was finished another day does not count
        self._validate(pick)
        done = self.env["stock.picking"].search(
            [("picking_type_id", "=", self.pick_type.id), ("state", "=", "done")]
        )
        done.date_done = fields.Datetime.now() - timedelta(days=2)
        pick, _ = self._create_chain(1)
        pick.action_assign()
        self.assertEqual(pick.user_id, self.picker_a)

    def _setup_release(self):
        """Queue of one at a time, released after 40 working minutes. 2026-12-21
        is a Monday and the working hours are 8 to 12 and 13 to 17 UTC."""
        calendar = self.env["resource.calendar"].create(
            {"name": "Warehouse", "tz": "UTC", "company_id": False}
        )
        self.pick_type.write(
            {
                "responsible_assign_max_pending": 1,
                "responsible_release_minutes": 40,
                "responsible_calendar_id": calendar.id,
            }
        )

    def _cron(self):
        self.env["stock.picking.type"]._cron_release_stuck_pickings()

    def test_20_release_to_free_user(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            pick, pack = self._create_chain(2)
            pick.action_assign()
            packer = pack.user_id
        self.assertEqual(pick.user_id, self.picker_a)
        with freeze_time("2026-12-21 09:39:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)
        with freeze_time("2026-12-21 09:41:00"):
            self._cron()
            self.assertEqual(pick.user_id, self.picker_b)
            # the packer does not change, and B has its own 40 minutes
            self.assertEqual(pack.user_id, packer)
            self._cron()
        self.assertEqual(pick.user_id, self.picker_b)
        with freeze_time("2026-12-21 10:25:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)

    def test_21_release_counts_working_time(self):
        self._setup_release()
        with freeze_time("2026-12-21 16:45:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
        for now in ("2026-12-21 23:00:00", "2026-12-22 08:20:00"):
            with freeze_time(now):
                self._cron()
            self.assertEqual(pick.user_id, self.picker_a)
        with freeze_time("2026-12-22 08:26:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_b)

    def test_22_started_is_not_released(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            opened, _ = self._create_chain(1)
            opened.action_assign()
            # somebody else opening it does not count
            opened.with_user(self.picker_b)._mark_responsible_started()
            self.assertFalse(opened.responsible_start_date)
            opened.with_user(self.picker_a)._mark_responsible_started()
            self.assertTrue(opened.responsible_start_date)
        with freeze_time("2026-12-21 15:00:00"):
            self._cron()
        self.assertEqual(opened.user_id, self.picker_a)
        # a new responsible starts from scratch
        with freeze_time("2026-12-21 15:00:00"):
            opened.user_id = self.picker_b
            self.assertFalse(opened.responsible_start_date)
            opened.move_line_ids.picked = True
        with freeze_time("2026-12-21 16:59:00"):
            self._cron()
        self.assertEqual(opened.user_id, self.picker_b)

    def test_23_release_when_other_user_finishes(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            stuck, _ = self._create_chain(1)
            working, _ = self._create_chain(1)
            queued, _ = self._create_chain(1)
            (stuck | working | queued).action_assign()
        self.assertEqual(stuck.user_id, self.picker_a)
        self.assertEqual(working.user_id, self.picker_b)
        with freeze_time("2026-12-21 10:00:00"):
            # nobody is free: A keeps it, still can start it
            self._cron()
            self.assertEqual(stuck.user_id, self.picker_a)
            self._validate(working)
        # B continues with the oldest one and A gets the next of the queue
        self.assertEqual(stuck.user_id, self.picker_b)
        self.assertEqual(queued.user_id, self.picker_a)

    def test_24_release_respects_manual_choice(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
        with freeze_time("2026-12-21 10:00:00"):
            self._cron()
            self.assertEqual(pick.user_id, self.picker_b)
            pick.user_id = self.picker_a
            pick.action_assign()
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)

    def test_25_release_disabled_by_default(self):
        self._setup_release()
        self.pick_type.responsible_release_minutes = 0
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
        with freeze_time("2026-12-22 16:00:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)

    def test_26_time_starts_when_ready(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.user_id = self.picker_a
        with freeze_time("2026-12-21 14:00:00"):
            pick.action_assign()
        with freeze_time("2026-12-21 14:10:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)
        with freeze_time("2026-12-21 14:41:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_b)

    def test_27_transfers_before_the_feature_start_counting(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
            pick.responsible_assign_date = False
        with freeze_time("2026-12-21 14:00:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_a)
        with freeze_time("2026-12-21 14:41:00"):
            self._cron()
        self.assertEqual(pick.user_id, self.picker_b)

    def test_28_notify_started_once(self):
        self._setup_release()
        self.pick_type.write(
            {
                "responsible_notify_minutes": 60,
                "responsible_notify_user_id": self.packer_d.id,
            }
        )
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
            pick.with_user(self.picker_a)._mark_responsible_started()
        with freeze_time("2026-12-21 09:50:00"):
            self._cron()
        self.assertFalse(pick.activity_ids)
        with freeze_time("2026-12-21 10:01:00"):
            self._cron()
            self.assertEqual(pick.activity_ids.user_id, self.packer_d)
            pick.activity_ids.action_feedback()
            self._cron()
            self.assertFalse(pick.activity_ids)
        # a new responsible is notified again, and finishing clears it
        with freeze_time("2026-12-21 13:00:00"):
            pick.user_id = self.picker_b
            pick.with_user(self.picker_b)._mark_responsible_started()
        with freeze_time("2026-12-21 14:01:00"):
            self._cron()
            self.assertEqual(len(pick.activity_ids), 1)
            self._validate(pick)
        self.assertFalse(pick.activity_ids)

    def test_29_absent_user_returns_unstarted(self):
        self.pick_type.responsible_assign_max_pending = 1
        self.picker_b.picking_assign_available = False
        pick, _ = self._create_chain(1)
        queued, _ = self._create_chain(1)
        (pick | queued).action_assign()
        self.assertEqual(pick.user_id, self.picker_a)
        self.assertFalse(queued.user_id)
        # nobody left: back to the queue
        self.picker_a.picking_assign_available = False
        self.assertFalse(pick.user_id)
        self.picker_b.picking_assign_available = True
        self.assertEqual(pick.user_id, self.picker_b)
        # started ones stay with their user, also when somebody else is free
        pick.with_user(self.picker_b)._mark_responsible_started()
        self.picker_b.picking_assign_available = False
        self.picker_a.picking_assign_available = True
        self.assertEqual(pick.user_id, self.picker_b)
        self.assertEqual(queued.user_id, self.picker_a)

    def test_30_absent_user_without_limit(self):
        picks = [self._create_chain(1)[0] for _ in range(4)]
        for pick in picks:
            pick.action_assign()
        packs = [pick.next_picking_id for pick in picks]
        self.assertIn(self.picker_a, [p.user_id for p in picks])
        self.assertIn(self.packer_c, [p.user_id for p in packs])
        (self.picker_a | self.packer_c).picking_assign_available = False
        self.assertEqual({p.user_id for p in picks}, {self.picker_b})
        self.assertEqual({p.user_id for p in packs}, {self.packer_d})

    def test_31_opening_manual_type_writes_nothing(self):
        pick, _ = self._create_chain(1)
        pick.action_assign()
        pick.user_id = self.picker_a
        self.pick_type.responsible_assign_mode = "manual"
        pick.with_user(self.picker_a)._mark_responsible_started()
        self.assertFalse(pick.responsible_start_date)
        self.pick_type.responsible_assign_mode = "ready"
        pick.with_user(self.picker_a)._mark_responsible_started()
        self.assertTrue(pick.responsible_start_date)

    def _setup_urgent_queued(self):
        """A did not start ``stuck``, B works and an urgent transfer waits. A
        worked more today, so B gets the urgent one when they finish."""
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            before, _ = self._create_chain(3)
            before.action_assign()
            self.assertEqual(before.user_id, self.picker_a)
            self._validate(before)
            stuck, working, urgent = (self._create_chain(1)[0] for _i in range(3))
            stuck.user_id = self.picker_a
            working.user_id = self.picker_b
            urgent.priority = "1"
            (stuck | working | urgent).action_assign()
        self.assertEqual(stuck.user_id, self.picker_a)
        self.assertEqual(working.user_id, self.picker_b)
        self.assertNotIn(urgent.user_id, self.picker_a | self.picker_b)
        return stuck, working, urgent

    def test_32_released_goes_back_when_nobody_takes_it(self):
        stuck, working, urgent = self._setup_urgent_queued()
        with freeze_time("2026-12-21 10:00:00"):
            self._validate(working)
            self.assertEqual(urgent.user_id, self.picker_b)
            # A is free: the transfer does not wait for B without responsible
            self.assertEqual(stuck.user_id, self.picker_a)
            self.assertEqual(stuck.responsible_assign_date, fields.Datetime.now())
        self.assertFalse(stuck.responsible_released_user_id)

    def test_33_released_waits_for_who_is_finishing(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            stuck, _ = self._create_chain(1)
            working, _ = self._create_chain(1)
            (stuck | working).action_assign()
        picking_class = type(self.env["stock.picking"])
        write = picking_class.write
        handed_out = []

        def write_and_hand_out(records, vals):
            # an automation that hands out the queue on every change
            res = write(records, vals)
            if vals.get("user_id") is False and records == stuck and not handed_out:
                handed_out.append(True)
                records._auto_assign_responsible()
            return res

        with (
            freeze_time("2026-12-21 10:00:00"),
            patch.object(picking_class, "write", write_and_hand_out),
        ):
            self._validate(working)
        self.assertTrue(handed_out)
        self.assertEqual(stuck.user_id, self.picker_b)

    def test_34_partially_reserved_is_not_released(self):
        self._setup_release()
        self.env["stock.quant"]._update_available_quantity(
            self.products[1], self.stock_location, -1000
        )
        with freeze_time("2026-12-21 09:00:00"):
            partial = self._create_picking(self.pick_type, 2)
            partial.user_id = self.picker_a
            partial.action_assign()
        self.assertEqual(partial.state, "assigned")
        self.assertFalse(partial._is_fully_reserved())
        with freeze_time("2026-12-21 10:00:00"):
            self._cron()
        self.assertEqual(partial.user_id, self.picker_a)

    def test_35_write_same_responsible_keeps_the_time(self):
        self._setup_release()
        with freeze_time("2026-12-21 09:00:00"):
            pick, _ = self._create_chain(1)
            pick.action_assign()
        since = pick.responsible_assign_date
        for value in (self.picker_a, self.picker_a.id):
            with freeze_time("2026-12-21 09:30:00"), warnings.catch_warnings():
                warnings.simplefilter("error")
                pick.write({"user_id": value})
            self.assertEqual(pick.responsible_assign_date, since)
        with freeze_time("2026-12-21 09:30:00"):
            pick.write({"user_id": self.env["res.users"]})
        self.assertFalse(pick.user_id)
        self.assertFalse(pick.responsible_assign_date)

    def test_36_reassign_skips_the_opened_ones(self):
        self._setup_release()
        pick, _ = self._create_chain(1)
        pick.action_assign()
        pick.with_user(self.picker_a)._mark_responsible_started()
        self.assertFalse(pick.is_in_progress)
        with self.assertRaises(UserError):
            pick.action_auto_assign_responsible()
        self.assertEqual(pick.user_id, self.picker_a)
