"""Activation and concurrent writers: each thread has its own PostgreSQL connection and transaction.

A writer that runs first makes the activation wait for its locks and then ask
for a new review. A writer that comes during the activation waits for the
locks of the activation and applies after it. No activation applies a stale
review.
"""

import io
import shutil
import tempfile
import threading
import time

from core.models import ObjectChange, ObjectType
from dcim.models import (
    Device,
    DeviceRole,
    DeviceType,
    Interface,
    Manufacturer,
    Module,
    ModuleBay,
    ModuleType,
    PowerPort,
    RearPort,
    Site,
)
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import (
    OperationalError,
    connection,
    connections,
    transaction,
)
from django.db.models import ProtectedError
from django.db.models.signals import post_save
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from users.models import User

from netbox_device_view.artwork import overrides, pins, review
from netbox_device_view.artwork.importing import import_bundle
from netbox_device_view.artwork.type_lock import lock_bulk_writes, lock_key, lock_types
from netbox_device_view.models import (
    SCOPE_TYPE_CHANGED,
    Association,
    BindingOverride,
    DefinitionRevision,
    InstancePin,
    RevisionFile,
    VisualDefinition,
    active_revisions,
)

from .artwork_samples import MODULE_FILES, bundle, definition
from .permissions import grant
from .test_artwork_activation import NEWER, REVIEW_AGAIN, review_url, token_of
from .test_artwork_device_view import FILES, FRONT_SVG, MANIFEST

WAIT_SECONDS = 20
# The attempts of the deadlock test: PostgreSQL does not always stop the activation.
DEADLOCK_ATTEMPTS = 3
R1 = """\
  con-r1:
    face: front
    type: lc
    bindings:
      - {component: rearport, name: R1}
"""
assert R1 in MANIFEST
WITHOUT_R1 = {
    **FILES,
    "manifest.yaml": MANIFEST.replace(R1, ""),
    "front.svg": FRONT_SVG.replace('id="con-r1" ', ""),
}


def lock_table(model):
    """Lock the table of ``model`` against each read until the transaction ends."""
    with connection.cursor() as cursor:
        table = connection.ops.quote_name(model._meta.db_table)
        cursor.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")


def backend_pid():
    """Return the process ID of the backend of the connection of this thread."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        return cursor.fetchone()[0]


def blocking_pids(pid):
    """Return the process IDs of the backends that block a lock wait of the backend ``pid``."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_blocking_pids(%s)", [pid])
        return set(cursor.fetchone()[0])


class ConcurrentActivationTestCase(TransactionTestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media)
        media_override = override_settings(MEDIA_ROOT=media)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.admin = User.objects.create_user(username="admin", is_superuser=True)
        self.revision, self.newer = map(self.import_files, (FILES, NEWER))
        self.site = Site.objects.create(name="Site", slug="site")
        self.role = DeviceRole.objects.create(name="Role", slug="role")
        self.device_type = DeviceType.objects.create(
            manufacturer=Manufacturer.objects.create(name="ACME", slug="acme"),
            model="SW-24",
            slug="sw-24",
        )
        self.device = self.make_device("sw1")
        self.eth1 = Interface.objects.create(
            device=self.device, name="eth1", type="1000base-t"
        )
        self.spare = RearPort.objects.create(
            device=self.device, name="spare", type="lc"
        )
        PowerPort.objects.create(device=self.device, name="PSU1")
        self.bay = ModuleBay.objects.create(
            device=self.device, name="Network Module", position="1"
        )
        self.association = Association.objects.create(
            device_type=self.device_type, revision=self.revision
        )
        self.url = review_url((self.newer, self.device_type))
        self.clients = [Client(), Client()]
        for client in self.clients:
            client.force_login(self.admin)
        self.paused = threading.Event()
        self.release = threading.Event()
        self.workers = []
        self.addCleanup(self.stop_workers)

    def import_files(self, files, directory="ACME/SW-24"):
        [imported] = import_bundle(
            self.admin, "more.zip", io.BytesIO(bundle(definition(directory, files)))
        )
        return imported.revision

    def module_association(self):
        """Install a module in the device, with an association of its type: a type of the dependency set."""
        module_type = ModuleType.objects.create(
            manufacturer=self.device_type.manufacturer, model="NM-2X"
        )
        Module.objects.create(
            device=self.device, module_bay=self.bay, module_type=module_type
        )
        return Association.objects.create(
            module_type=module_type,
            revision=self.import_files(MODULE_FILES, "ACME/NM-2X"),
        )

    def pinned_device(self):
        device = self.make_device("sw2")
        InstancePin.objects.create(device=device, revision=self.revision)
        return device

    def make_device(self, name):
        return Device.objects.create(
            name=name, device_type=self.device_type, site=self.site, role=self.role
        )

    def token(self):
        token = token_of(self.clients[0].get(self.url))
        self.assertTrue(token)
        return token

    def start(self, name, target):
        """Run ``target`` in a thread with its own connection; return the thread and its results.

        The results hold the backend process ID of the thread as "pid".
        """
        results = {}

        def run():
            try:
                with connection.cursor() as cursor:
                    # A worker that waits for a lock longer than a test waits fails.
                    cursor.execute(
                        "SELECT set_config('lock_timeout', %s, false)",
                        [f"{WAIT_SECONDS}s"],
                    )
                results["pid"] = backend_pid()
                results["value"] = target()
            except Exception as exc:  # noqa: BLE001  (the test checks the outcome)
                results["error"] = exc
            finally:
                connections.close_all()

        thread = threading.Thread(target=run, name=name)
        thread.start()
        self.workers.append(thread)
        return thread, results

    def stop_workers(self):
        """Release the paused workers, then wait for each worker to end."""
        self.release.set()
        for thread in self.workers:
            thread.join(WAIT_SECONDS)
        stuck = [thread.name for thread in self.workers if thread.is_alive()]
        if stuck:
            raise AssertionError(f"These workers did not end: {stuck}")

    def activate_in_thread(self, token, client=None, name="activate"):
        client = client or self.clients[0]
        return self.start(name, lambda: client.post(self.url, {"token": token}))

    def wait_for_a_waiter(self, worker, blocker):
        """Wait until the backend ``blocker`` blocks a lock wait of ``worker`` (a thread and its results)."""
        thread, results = worker
        deadline = time.monotonic() + WAIT_SECONDS
        while "pid" not in results or blocker not in blocking_pids(results["pid"]):
            self.assertTrue(thread.is_alive(), "the thread did not wait")
            self.assertLess(
                time.monotonic(), deadline, "the thread did not wait for the blocker"
            )
            time.sleep(0.05)

    def finish(self, thread, results):
        thread.join(WAIT_SECONDS)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", results)
        return results["value"]

    def pause_activation(self, name="activate", sender=Association):
        """Hold the transaction of the named thread open after it writes a row of ``sender``."""

        def pause(sender, **kwargs):
            if threading.current_thread().name == name:
                self.paused.set()
                self.release.wait(WAIT_SECONDS)

        post_save.connect(pause, sender=sender, weak=False)
        self.addCleanup(post_save.disconnect, pause, sender=sender)

    def assertUnchanged(self):
        self.association.refresh_from_db()
        self.assertEqual(self.association.revision, self.revision)

    def assertActivated(self):
        self.association.refresh_from_db()
        self.assertEqual(self.association.revision, self.newer)


class WriterFirstTests(ConcurrentActivationTestCase):
    """The writer holds its transaction open; the activation waits, then asks for a new review."""

    def activation_after(self, change):
        token = self.token()
        with transaction.atomic():
            change()
            activation = self.activate_in_thread(token)
            self.wait_for_a_waiter(activation, backend_pid())
        response = self.finish(*activation)
        self.assertContains(response, REVIEW_AGAIN, status_code=409)
        self.assertUnchanged()

    def test_a_new_device_of_the_type(self):
        self.activation_after(lambda: self.make_device("sw9"))

        self.assertTrue(Device.objects.filter(name="sw9").exists())

    def test_a_component_rename(self):
        self.activation_after(
            lambda: Interface.objects.filter(pk=self.eth1.pk).update(name="eth5")
        )

    def test_a_rename_of_an_unbound_component_into_a_binding_lookup(self):
        self.activation_after(
            lambda: RearPort.objects.filter(pk=self.spare.pk).update(name="R1")
        )

    def test_a_module_bay_position_change(self):
        self.activation_after(
            lambda: ModuleBay.objects.filter(pk=self.bay.pk).update(position="2")
        )

    def test_a_pin_change(self):
        self.activation_after(
            lambda: pins.save(
                self.admin, InstancePin(device=self.device, revision=self.revision)
            )
        )

        self.assertTrue(InstancePin.objects.exists())

    def test_an_association_delete_of_a_dependency_type(self):
        association = self.module_association()

        self.activation_after(association.delete)

        self.assertFalse(Association.objects.filter(pk=association.pk).exists())

    def test_a_rename_of_a_pinned_device(self):
        device = self.pinned_device()

        self.activation_after(
            lambda: Device.objects.filter(pk=device.pk).update(name="sw2-renamed")
        )

    def test_a_delete_of_the_candidate_revision(self):
        self.activation_after(self.newer.delete)

    def test_an_override_change(self):
        self.activation_after(
            lambda: overrides.save(
                self.admin,
                BindingOverride(
                    device_type=self.device_type, connector_key="con-psu", bindings=[]
                ),
            )
        )


class ActivationFirstTests(ConcurrentActivationTestCase):
    """The activation holds its locks; the writer waits and applies after the activation."""

    def writer_during_activation(self, change):
        """Run ``change`` while the activation holds its locks; return what the writer raised, or None."""
        self.pause_activation()
        activation = self.activate_in_thread(self.token())
        self.assertTrue(self.paused.wait(WAIT_SECONDS))

        def write():
            with transaction.atomic():
                change()

        thread, results = self.start("writer", write)
        self.wait_for_a_waiter((thread, results), activation[1]["pid"])
        # The writer waits while the activation holds its locks.
        self.assertTrue(thread.is_alive())
        self.release.set()

        self.assertEqual(self.finish(*activation).status_code, 302)
        thread.join(WAIT_SECONDS)
        self.assertFalse(thread.is_alive())
        self.assertActivated()
        return results.get("error")

    def test_a_new_device_of_the_type_waits(self):
        self.assertIsNone(
            self.writer_during_activation(lambda: self.make_device("sw9"))
        )

        self.assertTrue(Device.objects.filter(name="sw9").exists())

    def test_a_rename_of_an_unbound_component_into_a_binding_lookup_waits(self):
        # con-r1 of the candidate looks up the rear port R1, which does not exist yet.
        self.assertIsNone(
            self.writer_during_activation(
                lambda: RearPort.objects.filter(pk=self.spare.pk).update(name="R1")
            )
        )

        self.assertEqual(RearPort.objects.get(pk=self.spare.pk).name, "R1")

    def test_a_module_bay_position_change_waits(self):
        self.assertIsNone(
            self.writer_during_activation(
                lambda: ModuleBay.objects.filter(pk=self.bay.pk).update(position="2")
            )
        )

    def test_a_pin_change_waits(self):
        self.assertIsNone(
            self.writer_during_activation(
                lambda: pins.save(
                    self.admin, InstancePin(device=self.device, revision=self.revision)
                )
            )
        )

        self.assertTrue(InstancePin.objects.filter(device=self.device).exists())

    def test_an_association_delete_of_a_dependency_type_waits(self):
        association = self.module_association()

        self.assertIsNone(self.writer_during_activation(association.delete))

        self.assertFalse(Association.objects.filter(pk=association.pk).exists())

    def test_a_rename_of_a_pinned_device_waits(self):
        device = self.pinned_device()

        self.assertIsNone(
            self.writer_during_activation(
                lambda: Device.objects.filter(pk=device.pk).update(name="sw2-renamed")
            )
        )

    def test_a_rename_of_the_bay_of_a_pinned_module_waits(self):
        module_type = ModuleType.objects.create(
            manufacturer=self.device_type.manufacturer, model="NM-2X"
        )
        module_revision = self.import_files(MODULE_FILES, "ACME/NM-2X")
        # The review names the pinned module of a device that the selection does not affect.
        sw9 = Device.objects.create(
            name="sw9",
            device_type=DeviceType.objects.create(
                manufacturer=self.device_type.manufacturer, model="SW-9", slug="sw-9"
            ),
            site=self.site,
            role=self.role,
        )
        bay = ModuleBay.objects.create(device=sw9, name="visible-slot", position="1")
        InstancePin.objects.create(
            module=Module.objects.create(
                device=sw9, module_bay=bay, module_type=module_type
            ),
            revision=module_revision,
        )
        self.url = review_url(
            (self.newer, self.device_type), (module_revision, module_type)
        )

        self.assertIsNone(
            self.writer_during_activation(
                lambda: ModuleBay.objects.filter(pk=bay.pk).update(name="hidden-slot")
            )
        )

    def test_an_override_writer_waits_and_checks_the_new_revision(self):
        # The candidate has no con-r1; its binding finds no component, so nothing blocks.
        self.newer = self.import_files(WITHOUT_R1)
        self.url = review_url((self.newer, self.device_type))

        error = self.writer_during_activation(
            lambda: overrides.save(
                self.admin,
                BindingOverride(
                    device_type=self.device_type, connector_key="con-r1", bindings=[]
                ),
            )
        )

        self.assertIsInstance(error, ValidationError)
        self.assertIn("has no connector con-r1", str(error))
        self.assertFalse(BindingOverride.objects.exists())


class ConcurrentActivationTests(ConcurrentActivationTestCase):
    def test_a_pin_delete_while_the_activation_waits_leaves_the_device_locked(self):
        # The active revision binds con-r1 to the rear port R1, which does not exist; the candidate drops con-r1.
        self.newer = self.import_files(WITHOUT_R1)
        self.url = review_url((self.newer, self.device_type))
        token = self.token()
        pin = InstancePin.objects.create(device=self.device, revision=self.revision)
        self.pause_activation()
        with transaction.atomic():
            # A bulk writer deletes the pin: the device is affected again when the activation runs.
            lock_bulk_writes("default")
            pin.delete()
            activation = self.activate_in_thread(token)
            self.wait_for_a_waiter(activation, backend_pid())
        self.assertTrue(self.paused.wait(WAIT_SECONDS))
        # A rename after the inspection would make con-r1 resolve, so its removal would block.
        rename = self.start(
            "writer",
            lambda: RearPort.objects.filter(pk=self.spare.pk).update(name="R1"),
        )
        self.wait_for_a_waiter(rename, activation[1]["pid"])
        self.release.set()

        self.assertEqual(self.finish(*activation).status_code, 302)
        self.finish(*rename)
        self.assertActivated()

    def test_an_activation_queues_behind_a_bulk_writer_without_a_deadlock(self):
        module_type = self.module_association().module_type
        # The dependency set of the activation holds both types.
        first, later = sorted((self.device_type, module_type), key=lock_key)
        token = self.token()
        with transaction.atomic():
            # A bulk writer of pins or overrides holds the bulk lock and the type lock of its first row.
            lock_bulk_writes("default")
            lock_types([later], "default")
            activation = self.activate_in_thread(token)
            self.wait_for_a_waiter(activation, backend_pid())
            # Its next row needs the other type lock, which the activation must not hold.
            lock_types([first], "default")

        self.assertEqual(self.finish(*activation).status_code, 302)
        self.assertActivated()

    def test_an_activation_queues_behind_a_repair_import_without_a_deadlock(self):
        token = self.token()
        default_storage.delete(self.newer.files.get(path="front.svg").blob.name)
        with transaction.atomic():
            # The import holds the digest locks of its files and waits here, before it locks its revision.
            VisualDefinition.objects.select_for_update().get(
                pk=self.newer.definition_id
            )
            repair = self.start("import", lambda: self.import_files(NEWER))
            self.wait_for_a_waiter(repair, backend_pid())
            activation = self.activate_in_thread(token)
            self.wait_for_a_waiter(activation, repair[1]["pid"])

        self.assertEqual(self.finish(*repair), self.newer)
        # The activation composes again with the repaired file.
        self.assertEqual(self.finish(*activation).status_code, 302)
        self.assertActivated()

    def test_two_activations_of_one_association_cannot_both_apply(self):
        first_token, second_token = self.token(), self.token()
        self.pause_activation("first")
        first = self.activate_in_thread(first_token, name="first")
        self.assertTrue(self.paused.wait(WAIT_SECONDS))
        second = self.activate_in_thread(second_token, self.clients[1], "second")
        self.wait_for_a_waiter(second, first[1]["pid"])
        self.release.set()

        self.assertEqual(self.finish(*first).status_code, 302)
        self.assertContains(self.finish(*second), REVIEW_AGAIN, status_code=409)
        self.assertActivated()

    def test_a_deadlock_with_a_netbox_writer_asks_to_review_again(self):
        for _attempt in range(DEADLOCK_ATTEMPTS):
            Association.objects.filter(pk=self.association.pk).update(
                revision=self.revision
            )
            token = self.token()
            try:
                with transaction.atomic():
                    # The activation locks the device, then waits for this component.
                    Interface.objects.filter(pk=self.eth1.pk).update(
                        description="writer"
                    )
                    activation = self.activate_in_thread(token)
                    self.wait_for_a_waiter(activation, backend_pid())
                    # PostgreSQL usually stops the transaction that waited first: the activation.
                    Device.objects.filter(pk=self.device.pk).update(
                        description="writer"
                    )
                break
            except OperationalError as exc:
                # A writer later than deadlock_timeout is the one that PostgreSQL stops.
                if getattr(exc.__cause__, "sqlstate", None) != review.DEADLOCK:
                    raise
                self.assertEqual(self.finish(*activation).status_code, 302)
        else:
            self.skipTest("PostgreSQL stopped the writer in each attempt.")

        self.assertContains(
            self.finish(*activation), review.CONCURRENT, status_code=409
        )
        self.assertUnchanged()
        self.device.refresh_from_db()
        self.assertEqual(self.device.description, "writer")


class PinRevisionTests(ConcurrentActivationTestCase):
    """A pin write holds the row of its revision until it commits, as an activation holds a candidate."""

    def pin_in_thread(self, revision):
        data = {"device": self.device.pk, "revision": revision}
        return self.start(
            "pin",
            lambda: self.clients[0].post(
                reverse("plugins-api:netbox_device_view-api:instancepin-list"),
                data,
                content_type="application/json",
            ),
        )

    def test_a_pin_write_that_waits_for_a_delete_of_its_revision_is_rejected(self):
        revision = self.newer.pk
        with transaction.atomic():
            self.newer.delete()
            pin = self.pin_in_thread(revision)
            self.wait_for_a_waiter(pin, backend_pid())

        response = self.finish(*pin)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("The revision does not exist any more.", str(response.json()))
        self.assertFalse(InstancePin.objects.exists())

    def test_a_delete_of_the_revision_waits_for_a_pin_write(self):
        revision = self.newer.pk
        self.pause_activation("pin", InstancePin)
        pin = self.pin_in_thread(revision)
        self.assertTrue(self.paused.wait(WAIT_SECONDS))
        delete = self.start("delete", self.newer.delete)
        self.wait_for_a_waiter(delete, pin[1]["pid"])
        self.release.set()

        self.assertEqual(self.finish(*pin).status_code, 201)
        delete[0].join(WAIT_SECONDS)
        self.assertFalse(delete[0].is_alive())
        # The delete locks the revision first, so its collector sees the committed pin.
        self.assertIsInstance(delete[1].get("error"), ProtectedError)
        self.assertIn("InstancePin.revision", str(delete[1]["error"]))
        self.assertEqual(InstancePin.objects.get().revision_id, revision)
        self.assertTrue(DefinitionRevision.objects.filter(pk=revision).exists())


class CandidateDeleteTests(ConcurrentActivationTestCase):
    """A delete of the candidate after the review reads it and before the review reads its files."""

    def test_the_review_shows_a_deleted_candidate_as_damaged(self):
        with transaction.atomic():
            # The review waits at its first read of revision files: the active revision.
            lock_table(RevisionFile)
            page = self.start("review", lambda: self.clients[0].get(self.url))
            self.wait_for_a_waiter(page, backend_pid())
            self.newer.delete()

        response = self.finish(*page)
        self.assertContains(response, review.DAMAGED_CANDIDATE)
        # The permission check reads the revision after the composition.
        self.assertContains(response, review.NOT_VIEWABLE)
        self.assertIsNone(token_of(response))
        self.assertUnchanged()


class ActiveRevisionSnapshotTests(ConcurrentActivationTestCase):
    def test_the_pin_and_the_association_come_from_one_snapshot(self):
        pinned = self.import_files(WITHOUT_R1)
        with transaction.atomic():
            # A read of the associations waits; a read of the pins does not.
            lock_table(Association)
            read = self.start("read", lambda: active_revisions([self.device]))
            self.wait_for_a_waiter(read, backend_pid())
            InstancePin.objects.create(device=self.device, revision=pinned)
            Association.objects.filter(pk=self.association.pk).update(
                revision=self.newer
            )

        # The newer revision was never the revision of the pinned device.
        self.assertEqual(self.finish(*read), {self.device.pk: pinned})


class DeleteAfterTypeLockTests(ConcurrentActivationTestCase):
    """A delete waits for the writer that holds the type lock, then reads the row again."""

    def delete_during_write(self, row, url_name, constraints=None, change=None):
        """Delete ``row`` on its page while a writer changes it to the newer revision, or runs ``change``; return the response."""
        user = User.objects.create_user(username="deleter")
        grant(user, type(row), "delete", constraints=constraints)
        client = Client()
        client.force_login(user)
        url = reverse(f"plugins:netbox_device_view:{url_name}", args=[row.pk])
        with transaction.atomic():
            # An activation or a pin writer holds the type lock while it changes the row.
            lock_types([self.device_type], "default")
            if change is None:
                type(row).objects.filter(pk=row.pk).update(revision=self.newer)
            delete = self.start("delete", lambda: client.post(url, {"confirm": True}))
            self.wait_for_a_waiter(delete, backend_pid())
            if change is not None:
                change()
        return self.finish(*delete)

    def deletes(self, model):
        return ObjectChange.objects.filter(
            changed_object_type=ObjectType.objects.get_for_model(model),
            action="delete",
        )

    def test_a_delete_permission_of_the_old_revision_keeps_the_activated_association(
        self,
    ):
        response = self.delete_during_write(
            self.association, "association_delete", {"revision": self.revision.pk}
        )

        self.assertEqual(response.status_code, 404)
        self.assertActivated()
        self.assertFalse(self.deletes(Association).exists())

    def test_the_change_record_of_an_association_delete_holds_the_activated_row(self):
        response = self.delete_during_write(self.association, "association_delete")

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Association.objects.exists())
        [change] = self.deletes(Association)
        self.assertEqual(change.prechange_data["revision"], self.newer.pk)

    def test_a_delete_permission_of_the_old_revision_keeps_the_changed_pin(self):
        pin = InstancePin.objects.create(device=self.device, revision=self.revision)

        response = self.delete_during_write(
            pin, "instancepin_delete", {"revision": self.revision.pk}
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(InstancePin.objects.get().revision, self.newer)
        self.assertFalse(self.deletes(InstancePin).exists())

    def test_a_pin_delete_after_a_type_change_of_the_device_is_rejected(self):
        pin = InstancePin.objects.create(device=self.device, revision=self.revision)
        other = DeviceType.objects.create(
            manufacturer=self.device_type.manufacturer, model="SW-48", slug="sw-48"
        )

        def change_type():
            # The lock of the former type does not cover the writers of the pin any more.
            Device.objects.filter(pk=self.device.pk).update(device_type=other)

        response = self.delete_during_write(
            pin, "instancepin_delete", change=change_type
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            [str(SCOPE_TYPE_CHANGED)],
        )
        self.assertTrue(InstancePin.objects.filter(pk=pin.pk).exists())
        self.assertFalse(self.deletes(InstancePin).exists())
