"""A change of a binding override reads the override again after the type lock and the scope lock."""

import threading

from core.models import ObjectChange, ObjectType
from dcim.models import Device, DeviceType
from django.conf import settings
from django.db import connection
from django.urls import reverse
from packaging.version import Version

from netbox_device_view.artwork.type_lock import _BULK_LOCK, _LOCK_CLASSES
from netbox_device_view.models import (
    OVERRIDE_CHANGED,
    SCOPE_BUSY,
    SCOPE_TYPE_CHANGED,
    Association,
    BindingOverride,
)

from .permissions import grant
from .test_artwork_import_concurrency import backend_pid, blocking_pids
from .test_binding_override_api import DETAIL as API_DETAIL
from .test_binding_override_api import LIST as API_LIST
from .test_binding_override_delete_locks import REPLACEMENT, OverrideLockTestCase
from .test_binding_override_pages import EDIT_URL, rows

EDITED = [{"component": "interface", "name": "eth3"}]
INVALID = [{"component": "bogus", "name": "eth3"}]
HIDDEN = {"device": ["Select a device that you can view."]}
# NetBox 4.7 reports the errors of a bulk update per object; NetBox 4.5 and 4.6 stop at the first error.
BULK_ERRORS_PER_OBJECT = Version(settings.RELEASE.version) >= Version("4.7")
# NetBox 4.7.4 reports a row that goes between its check of the ids and its read of the rows.
NETBOX_REPORTS_MISSING_ROWS = Version(settings.RELEASE.version) >= Version("4.7.4")


class OverrideUpdateTestCase(OverrideLockTestCase):
    can_view_scope = True

    def setUp(self):
        super().setUp()
        grant(
            self.user,
            BindingOverride,
            "change",
            constraints={"device__status": "active"},
        )
        # The edit page shows an override only when the user can view its scope.
        if self.can_view_scope:
            grant(self.user, Device, "view")

    def page_edit(self):
        client = self.browser()
        return lambda: client.post(
            reverse(EDIT_URL, args=[self.override.pk]),
            rows(("interface", "eth3"), initial=len(REPLACEMENT)),
        )

    def api_patch(self, **data):
        client = self.api()
        return lambda: client.patch(
            reverse(API_DETAIL, args=[self.override.pk]),
            {"changelog_message": "Checked", **data},
            format="json",
        )

    def api_put(self):
        client = self.api()
        return lambda: client.put(
            reverse(API_DETAIL, args=[self.override.pk]),
            {"device": self.device.pk, "connector_key": "con-eth1"},
            format="json",
        )

    def api_bulk_patch(self, **data):
        client = self.api()
        return lambda: client.patch(
            reverse(API_LIST),
            [{"id": self.override.pk, "changelog_message": "Checked", **data}],
            format="json",
        )

    def other_override(self):
        """Return a second override, on a second device of the same type."""
        return BindingOverride.objects.create(
            device=Device.objects.create(
                name="sw2",
                device_type=self.device_type,
                site=self.site,
                role=self.role,
                status="active",
            ),
            definition=self.revision.definition,
            connector_key="con-eth1",
            bindings=REPLACEMENT,
        )

    def api_bulk_patch_of(self, *overrides):
        client = self.api()
        return lambda: client.patch(
            reverse(API_LIST),
            [{"id": o.pk, "bindings": EDITED} for o in overrides],
            format="json",
        )

    def stored_bindings(self):
        return BindingOverride.objects.get(pk=self.override.pk).bindings

    def recorded_changes(self):
        return ObjectChange.objects.filter(
            changed_object_type=ObjectType.objects.get_for_model(BindingOverride),
            action="update",
        )


class UpdateAfterLockTests(OverrideUpdateTestCase):
    """A writer changes the override or the device while the change waits for the type lock."""

    def assert_keeps_the_bindings_of_the_other_writer(self, request):
        response = self.write_while_locked(request, self.change_the_bindings)

        self.assertEqual(response.status_code, 200, response.content[:800])
        self.assertEqual(self.stored_bindings(), [])
        # NetBox records no change when the snapshot equals the saved row.
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_patch_keeps_the_bindings_of_another_writer(self):
        self.assert_keeps_the_bindings_of_the_other_writer(self.api_patch())

    def test_an_api_put_without_bindings_keeps_the_bindings_of_another_writer(self):
        self.assert_keeps_the_bindings_of_the_other_writer(self.api_put())

    def test_an_api_bulk_patch_keeps_the_bindings_of_another_writer(self):
        self.assert_keeps_the_bindings_of_the_other_writer(self.api_bulk_patch())

    def assert_records_the_current_bindings(self, request, status_code):
        response = self.write_while_locked(request, self.change_the_bindings)

        self.assertEqual(response.status_code, status_code, response.content[:800])
        self.assertEqual(self.stored_bindings(), EDITED)
        [change] = self.recorded_changes()
        self.assertEqual(change.prechange_data["bindings"], [])
        self.assertEqual(change.postchange_data["bindings"], EDITED)

    def test_an_api_patch_records_the_current_bindings(self):
        self.assert_records_the_current_bindings(self.api_patch(bindings=EDITED), 200)

    def test_an_api_bulk_patch_records_the_current_bindings(self):
        self.assert_records_the_current_bindings(
            self.api_bulk_patch(bindings=EDITED), 200
        )

    def test_a_page_edit_records_the_current_bindings(self):
        self.assert_records_the_current_bindings(self.page_edit(), 302)

    def assert_shows_the_submitted_form(self, response, message):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="eth3"')
        self.assertContains(response, str(message))
        self.assertEqual(self.stored_bindings(), REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def test_a_page_edit_shows_the_form_again_when_the_device_type_changes(self):
        response = self.write_while_locked(
            self.page_edit(), self.change_the_device_type
        )

        self.assert_shows_the_submitted_form(response, SCOPE_TYPE_CHANGED)

    def test_a_page_edit_shows_the_form_again_when_the_device_is_busy(self):
        with self.busy(self.device):
            response = self.page_edit()()

        self.assert_shows_the_submitted_form(response, SCOPE_BUSY)

    def assert_stops_when_the_device_type_changes(self, request, bulk=False):
        response = self.write_while_locked(request, self.change_the_device_type)

        self.assertEqual(response.status_code, 400)
        if bulk and BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                response.json()["errors"],
                [
                    {
                        "id": self.override.pk,
                        "errors": {"__all__": [str(SCOPE_TYPE_CHANGED)]},
                    }
                ],
            )
        else:
            self.assertEqual(response.json(), {"detail": str(SCOPE_TYPE_CHANGED)})
        self.assertEqual(self.stored_bindings(), REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(self.api_patch())

    def test_an_api_bulk_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(self.api_bulk_patch(), bulk=True)

    def delete_the_override(self):
        BindingOverride.objects.filter(pk=self.override.pk).delete()

    def assert_keeps(self, other):
        self.assertEqual(BindingOverride.objects.get(pk=other.pk).bindings, REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_bulk_patch_stops_when_an_override_is_deleted(self):
        other = self.other_override()

        response = self.write_while_locked(
            self.api_bulk_patch_of(self.override, other), self.delete_the_override
        )

        # The validation of the deleted override reports it before perform_update can.
        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                [error["id"] for error in response.json()["errors"]],
                [self.override.pk],
            )
        self.assert_keeps(other)

    def test_an_api_bulk_patch_stops_when_an_override_is_deleted_before_the_locks(
        self,
    ):
        other = self.other_override()
        bulk_locked = False

        def delete_at_the_first_read(execute, sql, params, many, context):
            nonlocal bulk_locked
            if "pg_advisory_xact_lock" in sql and list(params) == list(_BULK_LOCK):
                bulk_locked = True
            # NetBox 4.7 reads only the ids before this read; the first full read follows.
            elif (
                bulk_locked
                and sql.startswith("SELECT")
                and '"netbox_device_view_bindingoverride"."bindings"' in sql
            ):
                bulk_locked = False
                thread = threading.Thread(target=self.commit_in_another_connection)
                thread.start()
                thread.join(30)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(delete_at_the_first_read):
            response = self.api_bulk_patch_of(self.override, other)()

        self.assertFalse(BindingOverride.objects.filter(pk=self.override.pk).exists())
        if NETBOX_REPORTS_MISSING_ROWS:
            body = response.json()
            self.assertEqual(response.status_code, 400)
            self.assertEqual(body["detail"], "1 of 2 objects could not be updated.")
            self.assertEqual(
                [error["id"] for error in body["errors"]], [self.override.pk]
            )
        else:
            self.assertEqual(response.status_code, 400, response.content[:800])
            self.assertEqual(response.json(), {"detail": str(OVERRIDE_CHANGED)})
        self.assert_keeps(other)

    def commit_in_another_connection(self):
        try:
            self.delete_the_override()
        finally:
            connection.close()


class DeviceDeletionTests(OverrideUpdateTestCase):
    """A deletion of the scope removes the override first, then the scope, without the type lock."""

    def setUp(self):
        super().setUp()
        self.scope = self.device

    def assert_rejects_during_the_deletion(self, request, status_code):
        removed, finished = threading.Event(), threading.Event()
        errors = []
        self.pids["request"] = backend_pid()

        def wait_for_the_request(execute, sql, params, many, context):
            if sql.startswith(f'DELETE FROM "{self.scope._meta.db_table}"'):
                removed.set()
                # Go on when the request ends or waits for this transaction.
                while not finished.wait(0.05) and self.pids[
                    "deletion"
                ] not in blocking_pids(self.pids["request"]):
                    pass
            return execute(sql, params, many, context)

        def delete_the_scope():
            try:
                self.pids["deletion"] = backend_pid()
                with connection.execute_wrapper(wait_for_the_request):
                    type(self.scope).objects.get(pk=self.scope.pk).delete()
            except Exception as exc:  # noqa: BLE001  (the test checks the outcome)
                errors.append(exc)
            finally:
                removed.set()
                connection.close()

        self.set_lock_timeout("'20s'")
        self.addCleanup(self.set_lock_timeout, "DEFAULT")
        thread = threading.Thread(target=delete_the_scope)
        thread.start()
        try:
            self.assertTrue(removed.wait(20), "the deletion did not reach the scope")
            response = request()
        finally:
            finished.set()
            thread.join(30)

        self.assertEqual(errors, [])
        self.assertContains(response, str(SCOPE_BUSY), status_code=status_code)
        self.assertFalse(type(self.scope).objects.filter(pk=self.scope.pk).exists())
        self.assertFalse(BindingOverride.objects.filter(pk=self.override.pk).exists())

    def test_an_api_patch_is_rejected(self):
        self.assert_rejects_during_the_deletion(self.api_patch(bindings=EDITED), 400)

    def test_an_api_bulk_patch_is_rejected(self):
        self.assert_rejects_during_the_deletion(
            self.api_bulk_patch(bindings=EDITED), 400
        )

    def test_a_page_edit_is_rejected(self):
        self.assert_rejects_during_the_deletion(self.page_edit(), 200)

    def test_an_api_delete_is_rejected(self):
        client = self.api()
        self.assert_rejects_during_the_deletion(
            lambda: client.delete(reverse(API_DETAIL, args=[self.override.pk])), 400
        )


class DeviceTypeDeletionTests(DeviceDeletionTests):
    """The override belongs to a device type that no device uses."""

    def setUp(self):
        super().setUp()
        self.scope = self.other_type
        # An override of a type is valid only with an active artwork for the type.
        Association.objects.create(device_type=self.other_type, revision=self.revision)
        self.override = BindingOverride.objects.create(
            device_type=self.other_type,
            definition=self.revision.definition,
            connector_key="con-eth1",
            bindings=REPLACEMENT,
        )
        grant(self.user, BindingOverride, "view", "change", "delete")
        grant(self.user, DeviceType, "view")


class BulkErrorTests(OverrideUpdateTestCase):
    """A bulk update reports the error of each override, in the shape of the NetBox version."""

    can_view_scope = False

    def setUp(self):
        super().setUp()
        self.other = self.other_override()
        # The user can view the device of the other override only.
        grant(self.user, Device, "view", constraints={"name": "sw2"})

    def bulk_patch(self, *entries):
        return self.api().patch(reverse(API_LIST), list(entries), format="json")

    def assert_wrote_nothing(self):
        for override in (self.override, self.other):
            self.assertEqual(
                BindingOverride.objects.get(pk=override.pk).bindings, REPLACEMENT
            )
        self.assertFalse(self.recorded_changes().exists())

    def test_a_batch_reports_a_hidden_scope_and_an_invalid_override(self):
        response = self.bulk_patch(
            {"id": self.override.pk, "bindings": EDITED},
            {"id": self.other.pk, "bindings": INVALID},
        )

        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            body = response.json()
            self.assertEqual(body["detail"], "2 of 2 objects could not be updated.")
            errors = {error["id"]: error["errors"] for error in body["errors"]}
            self.assertEqual(errors.keys(), {self.override.pk, self.other.pk})
            self.assertEqual(errors[self.override.pk], HIDDEN)
            self.assertIn("bindings", errors[self.other.pk])
        self.assert_wrote_nothing()

    def test_a_batch_reports_a_busy_scope_with_its_id(self):
        grant(self.user, Device, "view")
        with self.busy(self.device):
            response = self.bulk_patch(
                {"id": self.override.pk, "bindings": EDITED},
                {"id": self.other.pk, "bindings": EDITED},
            )

        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                response.json(),
                {
                    "detail": "1 of 2 objects could not be updated.",
                    "errors": [
                        {
                            "id": self.override.pk,
                            "errors": {"__all__": [str(SCOPE_BUSY)]},
                        }
                    ],
                },
            )
        else:
            self.assertEqual(response.json(), {"detail": str(SCOPE_BUSY)})
        self.assert_wrote_nothing()

    def test_a_batch_accepts_an_id_with_a_decimal_point(self):
        response = self.bulk_patch({"id": f"{self.other.pk}.0", "bindings": EDITED})

        self.assertEqual(response.status_code, 200, response.content[:800])
        [updated] = response.json()
        self.assertEqual(updated["bindings"], EDITED)


class LockOrderTests(OverrideUpdateTestCase):
    """The constrained read that gives the snapshot comes after the scope lock."""

    def statements(self, request):
        """Send ``request`` and return its response and the SQL and parameters of its queries."""
        statements = []

        def record(execute, sql, params, many, context):
            statements.append((sql, list(params or ())))
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record):
            response = request()
        return response, statements

    def assert_reads_the_override_after_the_locks(self, request, bulk=False):
        response, statements = self.statements(request)

        self.assertLess(response.status_code, 400, response.content[:800])
        type_key = [_LOCK_CLASSES[DeviceType], self.device_type.pk]
        markers = {
            "type lock": lambda sql, params: "pg_advisory_xact_lock" in sql
            and params == type_key,
            "scope lock": lambda sql, params: 'FROM "dcim_device"' in sql
            and "FOR NO KEY UPDATE" in sql,
            "constrained read": lambda sql, params: sql.startswith("SELECT")
            and 'FROM "netbox_device_view_bindingoverride"' in sql
            and '"status" = %s' in sql,
            "update": lambda sql, params: sql.startswith(
                'UPDATE "netbox_device_view_bindingoverride"'
            ),
        }
        if bulk:
            markers = {
                "bulk lock": lambda sql, params: "pg_advisory_xact_lock" in sql
                and params == list(_BULK_LOCK),
                **markers,
            }
        first = {
            name: next(
                (
                    i
                    for i, (sql, params) in enumerate(statements)
                    if matches(sql, params)
                ),
                None,
            )
            for name, matches in markers.items()
        }
        self.assertIsNotNone(first["scope lock"], "no scope lock")
        # The snapshot read is the first constrained read after the scope lock.
        first["constrained read"] = next(
            (
                i
                for i, (sql, params) in enumerate(statements)
                if i > first["scope lock"] and markers["constrained read"](sql, params)
            ),
            None,
        )
        self.assertNotIn(None, first.values(), first)
        self.assertEqual(sorted(first, key=first.get), list(markers), first)

    def test_a_page_edit_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.page_edit())

    def test_an_api_patch_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.api_patch())

    def test_an_api_bulk_patch_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.api_bulk_patch(), bulk=True)

    def test_an_api_bulk_patch_reads_each_override_after_its_locks(self):
        other = self.other_override()
        response, statements = self.statements(
            self.api_bulk_patch_of(self.override, other)
        )

        self.assertLess(response.status_code, 400, response.content[:800])
        type_key = [_LOCK_CLASSES[DeviceType], self.device_type.pk]

        def first(matches, after=-1):
            return next(
                i
                for i, (sql, params) in enumerate(statements)
                if i > after and matches(sql, params)
            )

        bulk = first(
            lambda sql, params: "pg_advisory_xact_lock" in sql
            and params == list(_BULK_LOCK)
        )
        for override in (self.override, other):
            scope = first(
                lambda sql, params, device=override.device: 'FROM "dcim_device"' in sql
                and "FOR NO KEY UPDATE" in sql
                and params == [device.pk]
            )
            # The type lock of this row is the last type lock before its scope lock.
            type_lock = max(
                i
                for i, (sql, params) in enumerate(statements[:scope])
                if "pg_advisory_xact_lock" in sql and params == type_key
            )
            read = first(
                lambda sql, params: sql.startswith("SELECT")
                and 'FROM "netbox_device_view_bindingoverride"' in sql
                and '"status" = %s' in sql,
                after=scope,
            )
            update = first(
                lambda sql, params, pk=override.pk: sql.startswith(
                    'UPDATE "netbox_device_view_bindingoverride"'
                )
                and params[-1] == pk
            )
            self.assertTrue(
                bulk < type_lock < scope < read < update,
                (override.pk, bulk, type_lock, scope, read, update),
            )


class HiddenScopeTests(OverrideUpdateTestCase):
    """The user can change the override but cannot view its device, and the device is busy."""

    can_view_scope = False

    def send_while_busy(self, request):
        """Send ``request`` while another connection holds the device; return the response and its SQL."""
        statements = []

        def record(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        with self.busy(self.device), connection.execute_wrapper(record):
            response = request()
        return response, statements

    def assert_took_no_type_or_scope_lock(self, statements, bulk_locks=0):
        # A bulk write takes the bulk lock first; it is not a type lock.
        self.assertEqual(
            len([sql for sql in statements if "pg_advisory_xact_lock" in sql]),
            bulk_locks,
            "the request took a type lock",
        )
        self.assertFalse([sql for sql in statements if "FOR NO KEY UPDATE" in sql])
        self.assertEqual(self.stored_bindings(), REPLACEMENT)

    def test_a_page_edit_of_a_hidden_scope_is_not_found_before_any_lock(self):
        response, statements = self.send_while_busy(self.page_edit())

        self.assertEqual(response.status_code, 404)
        self.assert_took_no_type_or_scope_lock(statements)

    def assert_rejects_the_scope_before_any_lock(self, request):
        response, statements = self.send_while_busy(request)

        self.assertEqual(
            (response.status_code, response.json()),
            (400, {"device": ["Select a device that you can view."]}),
        )
        self.assert_took_no_type_or_scope_lock(statements)

    def test_an_api_patch_of_a_hidden_scope_is_rejected_before_any_lock(self):
        self.assert_rejects_the_scope_before_any_lock(self.api_patch(bindings=EDITED))

    def test_an_api_bulk_patch_reports_each_hidden_scope_before_any_lock(self):
        other = self.other_override()

        response, statements = self.send_while_busy(
            self.api_bulk_patch_of(self.override, other)
        )

        error = {"device": ["Select a device that you can view."]}
        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            body = response.json()
            self.assertEqual(body["detail"], "2 of 2 objects could not be updated.")
            self.assertCountEqual(
                body["errors"],
                [{"id": o.pk, "errors": error} for o in (self.override, other)],
            )
        else:
            self.assertEqual(response.json(), error)
        self.assert_took_no_type_or_scope_lock(statements, bulk_locks=1)
        self.assertEqual(BindingOverride.objects.get(pk=other.pk).bindings, REPLACEMENT)
