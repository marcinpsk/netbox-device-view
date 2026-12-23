"""A change of an instance pin reads the pin again after the type lock and the scope lock."""

import io

from core.models import ObjectChange, ObjectType
from dcim.models import Device
from django.urls import reverse
from users.models import User

from netbox_device_view.artwork.importing import import_bundle
from netbox_device_view.models import (
    SCOPE_TYPE_CHANGED,
    DefinitionRevision,
    InstancePin,
)

from .artwork_samples import bundle, definition
from .permissions import grant
from .test_artwork_device_view import FILES
from .test_binding_override_delete_locks import OverrideLockTestCase
from .test_binding_override_update_locks import BULK_ERRORS_PER_OBJECT
from .test_instance_pin_api import DETAIL as API_DETAIL
from .test_instance_pin_api import LIST as API_LIST
from .test_instance_pin_pages import EDIT_URL, _constrained_pin_read


class PinUpdateTestCase(OverrideLockTestCase):
    """The pin of the device has revision P; another writer changes it to Q; the request asks for R."""

    can_view_scope = True

    def setUp(self):
        super().setUp()
        self.p = self.revision
        self.q = self.import_variant("q")
        self.r = self.import_variant("r")
        self.pin = InstancePin.objects.create(device=self.device, revision=self.p)
        grant(
            self.user,
            InstancePin,
            "view",
            "change",
            constraints={"device__status": "active"},
        )
        grant(self.user, DefinitionRevision, "view")
        # The edit page shows a pin only when the user can view its device.
        if self.can_view_scope:
            grant(self.user, Device, "view")

    def import_variant(self, mark):
        """Import another revision of the definition of P."""
        front = FILES["front.svg"].replace("</svg>", f"<!-- {mark} --></svg>")
        files = {**FILES, "front.svg": front}
        [imported] = import_bundle(
            User.objects.get(username="admin"),
            f"{mark}.zip",
            io.BytesIO(bundle(definition("ACME/SW-24", files))),
        )
        return imported.revision

    def change_the_revision(self):
        InstancePin.objects.filter(pk=self.pin.pk).update(revision=self.q)

    def page_edit(self):
        client = self.browser()
        return lambda: client.post(
            reverse(EDIT_URL, args=[self.pin.pk]), {"device_revision": self.r.pk}
        )

    def api_patch(self, **data):
        client = self.api()
        return lambda: client.patch(
            reverse(API_DETAIL, args=[self.pin.pk]),
            {"changelog_message": "Checked", **data},
            format="json",
        )

    def api_bulk_patch(self, **data):
        client = self.api()
        return lambda: client.patch(
            reverse(API_LIST),
            [{"id": self.pin.pk, "changelog_message": "Checked", **data}],
            format="json",
        )

    def stored_revision(self):
        return InstancePin.objects.get(pk=self.pin.pk).revision

    def recorded_changes(self):
        return ObjectChange.objects.filter(
            changed_object_type=ObjectType.objects.get_for_model(InstancePin),
            action="update",
        )


class UpdateAfterLockTests(PinUpdateTestCase):
    """Another writer changes the pin or the device while the change waits for the type lock."""

    def assert_keeps_the_revision_of_the_other_writer(self, request):
        response = self.write_while_locked(request, self.change_the_revision)

        self.assertEqual(response.status_code, 200, response.content[:800])
        self.assertEqual(self.stored_revision(), self.q)
        # NetBox records no change when the snapshot equals the saved row.
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_patch_keeps_the_revision_of_another_writer(self):
        self.assert_keeps_the_revision_of_the_other_writer(self.api_patch())

    def test_an_api_bulk_patch_keeps_the_revision_of_another_writer(self):
        self.assert_keeps_the_revision_of_the_other_writer(self.api_bulk_patch())

    def assert_records_the_current_revision(self, request, status_code):
        response = self.write_while_locked(request, self.change_the_revision)

        self.assertEqual(response.status_code, status_code, response.content[:800])
        self.assertEqual(self.stored_revision(), self.r)
        [change] = self.recorded_changes()
        self.assertEqual(
            (change.prechange_data["revision"], change.postchange_data["revision"]),
            (self.q.pk, self.r.pk),
        )

    def test_an_api_patch_records_the_current_revision(self):
        self.assert_records_the_current_revision(
            self.api_patch(revision=self.r.pk), 200
        )

    def test_an_api_bulk_patch_records_the_current_revision(self):
        self.assert_records_the_current_revision(
            self.api_bulk_patch(revision=self.r.pk), 200
        )

    def test_a_page_edit_records_the_current_revision(self):
        self.assert_records_the_current_revision(self.page_edit(), 302)

    def test_a_page_edit_shows_the_form_again_when_the_device_type_changes(self):
        response = self.write_while_locked(
            self.page_edit(), self.change_the_device_type
        )

        self.assertContains(response, str(SCOPE_TYPE_CHANGED))
        self.assertEqual(self.stored_revision(), self.p)
        self.assertFalse(self.recorded_changes().exists())

    def assert_stops_when_the_device_type_changes(self, request, bulk=False):
        response = self.write_while_locked(request, self.change_the_device_type)

        self.assertEqual(response.status_code, 400)
        if bulk and BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                response.json()["errors"],
                [
                    {
                        "id": self.pin.pk,
                        "errors": {"__all__": [str(SCOPE_TYPE_CHANGED)]},
                    }
                ],
            )
        else:
            self.assertEqual(response.json(), {"detail": str(SCOPE_TYPE_CHANGED)})
        self.assertEqual(self.stored_revision(), self.p)
        self.assertFalse(self.recorded_changes().exists())

    def test_an_api_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(
            self.api_patch(revision=self.r.pk)
        )

    def test_an_api_bulk_patch_stops_when_the_device_type_changes(self):
        self.assert_stops_when_the_device_type_changes(
            self.api_bulk_patch(revision=self.r.pk), bulk=True
        )

    def test_an_api_bulk_patch_stops_when_a_pin_is_deleted(self):
        other = InstancePin.objects.create(
            device=Device.objects.create(
                name="sw2",
                device_type=self.device_type,
                site=self.site,
                role=self.role,
                status="active",
            ),
            revision=self.p,
        )
        client = self.api()

        response = self.write_while_locked(
            lambda: client.patch(
                reverse(API_LIST),
                [{"id": pk, "revision": self.r.pk} for pk in (self.pin.pk, other.pk)],
                format="json",
            ),
            lambda: InstancePin.objects.filter(pk=self.pin.pk).delete(),
        )

        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                [error["id"] for error in response.json()["errors"]], [self.pin.pk]
            )
        # A pin request must not report an override.
        self.assertNotIn("override", response.content.decode().lower())
        self.assertEqual(InstancePin.objects.get(pk=other.pk).revision, self.p)
        self.assertFalse(self.recorded_changes().exists())


class DeviceDeletionTests(PinUpdateTestCase):
    """A deletion of the device removes the pin first, then the device, without the type lock."""

    def setUp(self):
        super().setUp()
        grant(
            self.user,
            InstancePin,
            "delete",
            constraints={"device__status": "active"},
        )
        self.scope, self.row = self.device, self.pin

    def test_an_api_patch_is_rejected(self):
        self.assert_rejects_during_the_deletion(self.api_patch(revision=self.r.pk), 400)

    def test_an_api_bulk_patch_is_rejected(self):
        self.assert_rejects_during_the_deletion(
            self.api_bulk_patch(revision=self.r.pk), 400
        )

    def test_a_page_edit_is_rejected(self):
        self.assert_rejects_during_the_deletion(self.page_edit(), 200)

    def test_an_api_delete_is_rejected(self):
        client = self.api()
        self.assert_rejects_during_the_deletion(
            lambda: client.delete(reverse(API_DETAIL, args=[self.pin.pk])), 400
        )


class LockOrderTests(PinUpdateTestCase):
    """The constrained read that gives the snapshot comes after the scope lock."""

    def assert_reads_the_pin_after_the_locks(self, request):
        response, statements = self.statements(request)

        self.assertLess(response.status_code, 400, response.content[:800])
        markers = {
            "type lock": ("pg_advisory_xact_lock",),
            "scope lock": ('FROM "dcim_device"', "FOR NO KEY UPDATE"),
            "update": ('UPDATE "netbox_device_view_instancepin"',),
        }
        first = {
            name: next(
                i
                for i, sql in enumerate(statements)
                if all(marker in sql for marker in parts)
            )
            for name, parts in markers.items()
        }
        self.assertLess(first["type lock"], first["scope lock"])
        self.assertTrue(
            any(
                _constrained_pin_read(sql)
                for sql in statements[first["scope lock"] + 1 : first["update"]]
            ),
            "no constrained read of the pin between the scope lock and the update",
        )

    def test_a_page_edit_reads_the_pin_after_the_locks(self):
        self.assert_reads_the_pin_after_the_locks(self.page_edit())

    def test_an_api_patch_reads_the_pin_after_the_locks(self):
        self.assert_reads_the_pin_after_the_locks(self.api_patch(revision=self.r.pk))

    def test_an_api_bulk_patch_reads_the_pin_after_the_locks(self):
        self.assert_reads_the_pin_after_the_locks(
            self.api_bulk_patch(revision=self.r.pk)
        )


class HiddenScopeTests(PinUpdateTestCase):
    """The user can change the pin but cannot view its device, and the device is busy."""

    can_view_scope = False

    def send_while_busy(self, request):
        """Send ``request`` while another connection holds the device; return the response and its SQL."""
        with self.busy(self.device):
            return self.statements(request)

    def assert_took_no_type_or_scope_lock(self, statements, bulk_locks=0):
        # A bulk write takes the bulk lock first; it is not a type lock.
        self.assertEqual(
            len([sql for sql in statements if "pg_advisory_xact_lock" in sql]),
            bulk_locks,
            "the request took a type lock",
        )
        self.assertFalse([sql for sql in statements if "FOR NO KEY UPDATE" in sql])
        self.assertEqual(self.stored_revision(), self.p)

    def test_a_page_edit_of_a_hidden_device_is_not_found_before_any_lock(self):
        response, statements = self.send_while_busy(self.page_edit())

        self.assertEqual(response.status_code, 404)
        self.assert_took_no_type_or_scope_lock(statements)

    def assert_rejects_the_device_before_any_lock(self, request, bulk_locks=0):
        response, statements = self.send_while_busy(request)

        self.assertEqual(
            (response.status_code, response.json()),
            (400, {"device": ["Select a device that you can view."]}),
        )
        self.assert_took_no_type_or_scope_lock(statements, bulk_locks)

    def test_an_api_patch_of_a_hidden_device_is_rejected_before_any_lock(self):
        self.assert_rejects_the_device_before_any_lock(
            self.api_patch(revision=self.r.pk)
        )

    def test_an_api_bulk_patch_of_a_hidden_device_is_rejected_before_any_lock(self):
        response, statements = self.send_while_busy(
            self.api_bulk_patch(revision=self.r.pk)
        )

        error = {"device": ["Select a device that you can view."]}
        self.assertEqual(response.status_code, 400, response.content[:800])
        if BULK_ERRORS_PER_OBJECT:
            self.assertEqual(
                response.json()["errors"], [{"id": self.pin.pk, "errors": error}]
            )
        else:
            self.assertEqual(response.json(), error)
        self.assert_took_no_type_or_scope_lock(statements, bulk_locks=1)
