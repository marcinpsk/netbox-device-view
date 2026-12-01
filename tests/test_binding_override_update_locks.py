"""A change of a binding override reads the override again after the type lock and the scope lock."""

import threading

from core.models import ObjectChange, ObjectType
from dcim.models import Device, DeviceType
from django.contrib.messages import get_messages
from django.db import connection
from django.urls import reverse

from netbox_device_view.api.views import BULK_ERRORS_PER_OBJECT
from netbox_device_view.artwork.type_lock import _BULK_LOCK, _LOCK_CLASSES
from netbox_device_view.models import (
    OVERRIDE_CHANGED,
    SCOPE_TYPE_CHANGED,
    BindingOverride,
)

from .permissions import grant
from .test_binding_override_api import DETAIL as API_DETAIL
from .test_binding_override_api import LIST as API_LIST
from .test_binding_override_delete_locks import REPLACEMENT, OverrideLockTestCase
from .test_binding_override_pages import EDIT_URL, rows

EDITED = [{"component": "interface", "name": "eth3"}]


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

    def test_a_page_edit_stops_when_the_device_type_changes(self):
        response = self.write_while_locked(
            self.page_edit(), self.change_the_device_type
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            [str(SCOPE_TYPE_CHANGED)],
        )
        self.assertEqual(self.stored_bindings(), REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def assert_stops_when_the_device_type_changes(self, request):
        response = self.write_while_locked(request, self.change_the_device_type)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"detail": str(SCOPE_TYPE_CHANGED)})
        self.assertEqual(self.stored_bindings(), REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(self.api_patch())

    def test_an_api_bulk_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(self.api_bulk_patch())

    def delete_the_override(self):
        BindingOverride.objects.filter(pk=self.override.pk).delete()

    def assert_stops_and_keeps(self, response, other):
        self.assertEqual(response.status_code, 400, response.content[:800])
        self.assertEqual(response.json(), {"detail": str(OVERRIDE_CHANGED)})
        self.assertEqual(BindingOverride.objects.get(pk=other.pk).bindings, REPLACEMENT)
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_bulk_patch_stops_when_an_override_is_deleted(self):
        other = self.other_override()

        response = self.write_while_locked(
            self.api_bulk_patch_of(self.override, other), self.delete_the_override
        )

        self.assert_stops_and_keeps(response, other)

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
        self.assert_stops_and_keeps(response, other)

    def commit_in_another_connection(self):
        try:
            self.delete_the_override()
        finally:
            connection.close()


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
