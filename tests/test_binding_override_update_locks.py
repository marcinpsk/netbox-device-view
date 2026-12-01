"""A change of a binding override reads the override again after the type lock and the scope lock."""

from core.models import ObjectChange, ObjectType
from dcim.models import Device
from django.contrib.messages import get_messages
from django.db import connection
from django.urls import reverse

from netbox_device_view.models import SCOPE_TYPE_CHANGED, BindingOverride

from .permissions import grant
from .test_binding_override_api import DETAIL as API_DETAIL
from .test_binding_override_api import LIST as API_LIST
from .test_binding_override_delete_locks import REPLACEMENT, OverrideLockTestCase
from .test_binding_override_pages import EDIT_URL, rows

EDITED = [{"component": "interface", "name": "eth3"}]


class OverrideUpdateTestCase(OverrideLockTestCase):
    def setUp(self):
        super().setUp()
        grant(
            self.user,
            BindingOverride,
            "change",
            constraints={"device__status": "active"},
        )
        # The edit page shows an override only when the user can view its scope.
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


class LockOrderTests(OverrideUpdateTestCase):
    """The constrained read that gives the snapshot comes after the scope lock."""

    def statements(self, request):
        """Send ``request`` and return its response and the SQL of its queries."""
        statements = []

        def record(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record):
            response = request()
        return response, statements

    def assert_reads_the_override_after_the_locks(self, request):
        response, statements = self.statements(request)

        self.assertLess(response.status_code, 400, response.content[:800])
        markers = {
            "type lock": ("pg_advisory_xact_lock",),
            "scope lock": ('FROM "dcim_device"', "FOR NO KEY UPDATE"),
            "update": ('UPDATE "netbox_device_view_bindingoverride"',),
        }
        first = {
            name: next(
                i
                for i, sql in enumerate(statements)
                if all(marker in sql for marker in parts)
            )
            for name, parts in markers.items()
        }
        constrained_reads = [
            i
            for i, sql in enumerate(statements)
            if sql.startswith("SELECT")
            and 'FROM "netbox_device_view_bindingoverride"' in sql
            and '"status" = %s' in sql
        ]
        self.assertLess(first["type lock"], first["scope lock"])
        self.assertTrue(
            any(first["scope lock"] < i < first["update"] for i in constrained_reads),
            "no constrained read of the override between the scope lock and the update",
        )

    def test_a_page_edit_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.page_edit())

    def test_an_api_patch_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.api_patch())

    def test_an_api_bulk_patch_reads_the_override_after_the_locks(self):
        self.assert_reads_the_override_after_the_locks(self.api_bulk_patch())


class HiddenScopeTests(OverrideLockTestCase):
    """The user can change the override but cannot view its device."""

    def setUp(self):
        super().setUp()
        grant(
            self.user,
            BindingOverride,
            "change",
            constraints={"device__status": "active"},
        )

    def test_a_page_edit_of_a_hidden_scope_is_not_found_before_any_lock(self):
        client = self.browser()
        statements = []

        def record(execute, sql, params, many, context):
            statements.append(sql)
            return execute(sql, params, many, context)

        with self.busy(self.device), connection.execute_wrapper(record):
            response = client.post(
                reverse(EDIT_URL, args=[self.override.pk]),
                rows(("interface", "eth3"), initial=len(REPLACEMENT)),
            )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            [sql for sql in statements if "pg_advisory_xact_lock" in sql],
            "the request took a type lock",
        )
        self.assertEqual(
            BindingOverride.objects.get(pk=self.override.pk).bindings, REPLACEMENT
        )
