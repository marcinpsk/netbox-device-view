"""Artwork import from a synchronized native Data Source, through the UI and the API."""

import hashlib
import io
import shutil
import tempfile
import uuid
from pathlib import Path

import django_rq
from core.choices import DataSourceStatusChoices
from core.models import DataFile, DataSource
from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import ProtectedError
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from users.models import User

from netbox_device_view.artwork import capture
from netbox_device_view.artwork.bundle import read_bundle
from netbox_device_view.artwork.limits import MAX_MEMBERS, MAX_SVG_BYTES
from netbox_device_view.artwork.storage import read_blob
from netbox_device_view.models import (
    DefinitionRevision,
    RevisionImport,
    SourceSyncRun,
    VisualDefinition,
)
from netbox_device_view.views import ArtworkSourceImportView

from .artwork_samples import DEVICE_FILES, FRONT_SVG, bundle, definition
from .permissions import grant
from .test_artwork_import import (
    API_LIST,
    DEVICE_DIR,
    SOURCE_IMPORT_URL,
    ArtworkTestCase,
    expected_digest,
    newer,
)

API_SOURCE_IMPORT = "plugins-api:netbox_device_view-api:artwork_source_import"


def private_sync_queue(test):
    """Send Data Source sync jobs to a private RQ queue that the test removes."""
    name = f"netbox_device_view-test-{uuid.uuid4().hex}"
    test.enterContext(
        override_settings(
            RQ_QUEUES={**settings.RQ_QUEUES, name: settings.RQ_QUEUES["default"]},
            QUEUE_MAPPINGS={"datasource": name},
        )
    )
    queue = django_rq.get_queue(name)
    test.addCleanup(queue.delete, delete_jobs=True)
    return queue


class SourceTestCase(ArtworkTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.write(definition(DEVICE_DIR, DEVICE_FILES))
        self.source = self.create_source("Artwork", self.root)
        grant(self.user, DefinitionRevision, "add", "view")
        grant(self.user, DataSource, "view")
        grant(self.user, DataFile, "view")

    def create_source(self, name, root):
        return DataSource.objects.create(
            name=name, type="local", source_url=f"file://{root}", enabled=True
        )

    def write(self, entries, root=None):
        for path, content in entries.items():
            target = (root or self.root) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

    def sync(self, source=None):
        source = source or self.source
        source.sync()
        source.refresh_from_db()
        return source

    def import_source(self, source=None, prefix="", follow=True):
        source = source or self.source
        return self.client.post(
            reverse(SOURCE_IMPORT_URL),
            {"data_source": source.pk, "prefix": prefix},
            follow=follow,
        )


class SourceImportTests(SourceTestCase):
    def test_import_from_a_synced_source_creates_a_candidate_revision(self):
        self.sync()

        response = self.import_source(prefix="artwork/")

        self.assertContains(response, "Imported")
        revision = DefinitionRevision.objects.get()
        self.assertEqual(revision.digest, expected_digest(DEVICE_FILES))
        self.assertEqual(revision.definition.key, "acme/sw-24")
        self.assertEqual(revision.definition.key_owner, self.source)
        event = RevisionImport.objects.get()
        self.assertEqual(event.data_source, self.source)
        self.assertEqual(event.source_name, "Artwork")
        self.assertEqual(event.path, DEVICE_DIR)
        self.assertEqual(event.last_synced, self.source.last_synced)
        self.assertEqual(event.user, self.user)
        self.assertEqual(self.source.status, DataSourceStatusChoices.COMPLETED)
        self.assertFalse(VisualDefinition.objects.filter(key_owner=None).exists())

    def test_an_import_redirects_to_a_receipt_that_a_reload_does_not_repeat(self):
        self.sync()
        response = self.import_source(prefix="artwork/", follow=False)
        self.assertEqual(response.status_code, 302)
        receipt = response["Location"]
        revision = DefinitionRevision.objects.get()
        for _reload in range(2):
            page = self.client.get(receipt)
            self.assertEqual(page.context["source"], self.source)
            self.assertEqual(page.context["form"]["prefix"].value(), "artwork/")
            self.assertContains(page, revision.get_absolute_url())
        self.assertEqual(RevisionImport.objects.count(), 1)
        self.assertNotContains(
            self.client.get(reverse(SOURCE_IMPORT_URL)), "Imported revisions"
        )

    def test_a_sync_changes_no_revision(self):
        self.sync()
        self.assertFalse(DefinitionRevision.objects.exists())
        self.import_source()
        revision = DefinitionRevision.objects.get()
        files = list(revision.files.values_list("path", "blob"))

        self.write({f"{DEVICE_DIR}/front.svg": FRONT_SVG.replace("#333", "#222")})
        self.sync()

        self.assertEqual(list(DefinitionRevision.objects.all()), [revision])
        self.assertEqual(list(revision.files.values_list("path", "blob")), files)
        self.assertEqual(RevisionImport.objects.count(), 1)

    def test_the_same_files_give_the_same_revision_as_an_offline_bundle(self):
        entries = definition(DEVICE_DIR, DEVICE_FILES)
        [offline] = read_bundle(io.BytesIO(bundle(entries)))
        self.sync()

        self.import_source()

        revision = DefinitionRevision.objects.get()
        self.assertEqual(revision.digest, offline.digest)
        self.assertEqual(revision.manifest, offline.manifest.data)
        self.assertEqual(
            {f.path: read_blob(f.blob) for f in revision.files.select_related("blob")},
            {path: content.encode() for path, content in DEVICE_FILES.items()},
        )

    def test_a_missing_dependency_fails_before_import(self):
        (self.root / DEVICE_DIR / "rear.svg").unlink()
        self.sync()

        response = self.import_source()

        self.assertContains(
            response,
            f"{DEVICE_DIR}/rear.svg: missing: the manifest names this file.",
            status_code=400,
        )
        self.assertFalse(DefinitionRevision.objects.exists())
        self.assertFalse(VisualDefinition.objects.exists())

    def test_a_file_that_changed_during_the_sync_fails_before_import(self):
        self.sync()
        # refresh_from_disk() reads the file twice: once for the hash, once for the data.
        DataFile.objects.filter(path=f"{DEVICE_DIR}/front.svg").update(
            data=FRONT_SVG.replace("#333", "#222").encode()
        )

        response = self.import_source()

        self.assertContains(
            response, f"{DEVICE_DIR}/front.svg: {capture.CHANGED_FILE}", status_code=400
        )
        self.assertFalse(DefinitionRevision.objects.exists())

    def test_an_import_that_finds_a_torn_file_lets_the_next_sync_read_it_again(self):
        # The hash matches the file on disk, so NetBox's own sync skips the row.
        torn = {
            "data": {"data": FRONT_SVG.replace("#333", "#222").encode()},
            "size": {"size": len(FRONT_SVG.encode()) + 1},
        }
        for name, fields in torn.items():
            with self.subTest(name):
                self.sync()
                hashes = dict(DataFile.objects.values_list("path", "hash"))
                DataFile.objects.filter(path=f"{DEVICE_DIR}/front.svg").update(**fields)
                self.assertContains(
                    self.import_source(),
                    f"{DEVICE_DIR}/front.svg: {capture.CHANGED_FILE}",
                    status_code=400,
                )
                self.assertEqual(
                    dict(DataFile.objects.values_list("path", "hash")),
                    {**hashes, f"{DEVICE_DIR}/front.svg": ""},
                )

                self.sync()

                self.import_source()
                self.assertTrue(DefinitionRevision.objects.exists())
                stored = DataFile.objects.get(path=f"{DEVICE_DIR}/front.svg")
                self.assertEqual(bytes(stored.data), FRONT_SVG.encode())
                DefinitionRevision.objects.all().delete()

    def test_a_sync_does_not_read_a_torn_file_again_that_no_import_found(self):
        large = f"{DEVICE_DIR}/large.svg"
        self.write({large: "x" * (MAX_SVG_BYTES + 1)})
        self.sync()
        torn = {
            f"{DEVICE_DIR}/front.svg": FRONT_SVG.replace("#333", "#222").encode(),
            large: b"y" * (MAX_SVG_BYTES + 1),
        }
        for path, data in torn.items():
            DataFile.objects.filter(path=path).update(data=data)

        self.sync()

        self.assertEqual(
            {path: bytes(DataFile.objects.get(path=path).data) for path in torn}, torn
        )

    def test_a_sync_leaves_consistent_files_alone(self):
        self.sync()
        before = dict(DataFile.objects.values_list("path", "last_updated"))

        self.sync()

        self.assertEqual(
            dict(DataFile.objects.values_list("path", "last_updated")), before
        )

    def test_a_sync_in_progress_or_a_failed_sync_blocks_the_import(self):
        self.sync()
        for status in (
            DataSourceStatusChoices.SYNCING,
            DataSourceStatusChoices.FAILED,
            DataSourceStatusChoices.QUEUED,
        ):
            with self.subTest(status=status):
                DataSource.objects.filter(pk=self.source.pk).update(status=status)
                response = self.import_source()
                self.assertContains(response, f"status is {status}.", status_code=400)
        self.assertFalse(DefinitionRevision.objects.exists())

    def test_an_unfinished_guarded_sync_blocks_the_import(self):
        self.sync()
        # A worker that stopped after pre_sync leaves its run unfinished.
        SourceSyncRun.objects.filter(source=self.source).update(finished=None)

        response = self.import_source()

        self.assertContains(response, capture.SYNC_RUNNING, status_code=400)
        self.assertFalse(DefinitionRevision.objects.exists())

    def test_a_source_synced_before_the_plugin_needs_one_guarded_sync(self):
        self.sync()
        SourceSyncRun.objects.all().delete()

        response = self.import_source()
        self.assertContains(response, capture.NO_GUARDED_SYNC, status_code=400)

        self.sync()
        self.assertContains(self.import_source(), "Imported")

    def test_files_outside_a_definition_directory_fail_the_import(self):
        self.write({"README.md": "Artwork\n"})
        self.sync()

        response = self.import_source()

        self.assertContains(
            response, "README.md: not inside a definition directory.", status_code=400
        )
        self.assertContains(self.import_source(prefix="artwork/"), "Imported")

    def test_an_oversized_file_fails_the_import(self):
        self.write({f"{DEVICE_DIR}/front.svg": "x" * (MAX_SVG_BYTES + 1)})
        self.sync()

        response = self.import_source()

        self.assertContains(
            response, f"larger than {MAX_SVG_BYTES} bytes.", status_code=400
        )

    def test_a_file_larger_than_its_recorded_size_is_not_read(self):
        self.sync()
        DataFile.objects.filter(path=f"{DEVICE_DIR}/front.svg").update(
            data=b"x" * (MAX_SVG_BYTES + 1)
        )

        response = self.import_source()

        self.assertContains(
            response,
            f"{DEVICE_DIR}/front.svg: larger than {MAX_SVG_BYTES} bytes.",
            status_code=400,
        )

    def test_the_page_shows_the_source_state_and_a_check_for_updates_button(self):
        queue = private_sync_queue(self)
        grant(self.user, DataSource, "sync")
        page = self.client.get(
            reverse(SOURCE_IMPORT_URL), {"data_source": self.source.pk}
        )
        self.assertContains(page, "None since the plugin was installed")
        sync_url = reverse("core:datasource_sync", kwargs={"pk": self.source.pk})
        self.assertContains(page, f'action="{sync_url}?return_url=')

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(page.context["sync_url"])

        self.assertRedirects(
            response,
            f"{reverse(SOURCE_IMPORT_URL)}?data_source={self.source.pk}&prefix=",
            fetch_redirect_response=False,
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, DataSourceStatusChoices.QUEUED)
        self.assertEqual(queue.count, 1)

    def test_show_data_source_shows_the_source_without_an_import(self):
        grant(self.user, DataSource, "sync")
        self.assertContains(
            self.client.get(reverse(SOURCE_IMPORT_URL)), 'name="_select"'
        )

        response = self.client.post(
            reverse(SOURCE_IMPORT_URL),
            {"data_source": self.source.pk, "prefix": "artwork/", "_select": ""},
        )

        page_url = f"{reverse(SOURCE_IMPORT_URL)}?data_source={self.source.pk}&prefix=artwork%2F"
        self.assertRedirects(response, page_url, fetch_redirect_response=False)
        self.assertFalse(RevisionImport.objects.exists())
        page = self.client.get(response.url)
        self.assertContains(page, "None since the plugin was installed")
        self.assertContains(page, "mdi-sync")
        self.assertContains(page, 'value="artwork/"')

    def test_check_for_updates_follows_the_sync_permission_constraints(self):
        grant(self.user, DataSource, "sync", constraints={"name": "Other"})
        page = self.client.get(
            reverse(SOURCE_IMPORT_URL), {"data_source": self.source.pk}
        )
        self.assertNotContains(page, "mdi-sync")

    def test_check_for_updates_needs_the_native_sync_permission(self):
        page = self.client.get(
            reverse(SOURCE_IMPORT_URL), {"data_source": self.source.pk}
        )
        self.assertNotContains(page, "mdi-sync")
        self.assertEqual(self.client.post(page.context["sync_url"]).status_code, 403)

    def test_the_sync_return_url_does_not_use_the_request_path(self):
        grant(self.user, DataSource, "sync")
        # The resolver does not route a path such as "//host/", so call the view directly.
        request = RequestFactory().get(
            reverse(SOURCE_IMPORT_URL),
            {"data_source": self.source.pk},
            PATH_INFO="//evil.example/",
        )
        request.user = self.user
        response = ArtworkSourceImportView.as_view()(request)

        sync_url = reverse("core:datasource_sync", kwargs={"pk": self.source.pk})
        back = f"{reverse(SOURCE_IMPORT_URL)}?data_source={self.source.pk}&prefix="
        self.assertContains(
            response, f'action="{sync_url}?{urlencode({"return_url": back})}"'
        )

    def test_the_receipt_redirect_does_not_use_the_request_path(self):
        self.sync()
        request = RequestFactory().post(
            reverse(SOURCE_IMPORT_URL),
            {"data_source": self.source.pk, "prefix": ""},
            PATH_INFO="//evil.example/",
        )
        request.user, request.session = self.user, SessionStore()
        response = ArtworkSourceImportView.as_view()(request)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response["Location"].startswith(f"{reverse(SOURCE_IMPORT_URL)}?"),
            response["Location"],
        )

    def test_the_revision_page_shows_source_provenance_without_a_commit(self):
        self.sync()
        self.import_source()
        revision = DefinitionRevision.objects.get()

        page = self.client.get(revision.get_absolute_url())

        self.assertContains(
            page, f'<a href="{self.source.get_absolute_url()}">Artwork</a>'
        )
        self.assertContains(page, DEVICE_DIR)
        self.assertContains(page, "Key owner")
        self.assertNotContains(page, "ommit")


class ActiveArtworkTests(SourceTestCase):
    def test_an_import_of_a_newer_revision_leaves_the_active_artwork_unchanged(self):
        self.sync()
        self.import_source()
        association, drawn = self.activate_first_import()

        self.write(definition(DEVICE_DIR, newer("#222")))
        self.sync()
        ui = self.import_source()

        self.assertContains(ui, "Imported")
        self.assertEqual(DefinitionRevision.objects.count(), 2)
        self.assert_unchanged(association, drawn)

        self.write(definition(DEVICE_DIR, newer("#444")))
        self.sync()
        api = self.api().post(
            reverse(API_SOURCE_IMPORT), {"data_source": self.source.pk}, format="json"
        )

        self.assertEqual(api.status_code, 201, api.content)
        self.assertEqual(DefinitionRevision.objects.count(), 3)
        self.assert_unchanged(association, drawn)


class SourceIdTests(SourceTestCase):
    def test_a_source_id_with_a_non_decimal_digit_is_a_form_error(self):
        url = reverse(SOURCE_IMPORT_URL)
        self.assertEqual(
            self.client.get(url, {"data_source": "\u00b2"}).status_code, 200
        )

        response = self.client.post(url, {"data_source": "\u00b2", "prefix": ""})

        self.assertEqual(response.status_code, 400)
        self.assertIn("data_source", response.context["form"].errors)


class OwnershipTests(SourceTestCase):
    def setUp(self):
        super().setUp()
        self.other_root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.other_root)
        self.write(definition(DEVICE_DIR, DEVICE_FILES), root=self.other_root)
        self.other = self.create_source("Fork", self.other_root)

    def test_the_first_source_owns_the_key(self):
        self.sync()
        self.import_source()
        self.sync(self.other)

        response = self.import_source(self.other)

        self.assertContains(
            response,
            "The key acme/sw-24 belongs to the Data Source Artwork.",
            status_code=400,
        )
        self.assertEqual(RevisionImport.objects.count(), 1)

    def test_an_offline_upload_cannot_add_to_a_source_key(self):
        self.sync()
        self.import_source()

        response = self.upload(bundle(definition(DEVICE_DIR, DEVICE_FILES)))

        self.assertContains(
            response,
            "The key acme/sw-24 belongs to the Data Source Artwork.",
            status_code=400,
        )

    def test_offline_imports_do_not_name_an_owner_the_importer_cannot_view(self):
        self.source.name = "Restricted source owner"
        self.source.save()
        self.sync()
        self.import_source()
        self.user = User.objects.create_user(username="offline-importer")
        grant(self.user, DefinitionRevision, "add", "view")
        self.client.force_login(self.user)
        ui = self.upload()
        api = self.api().post(
            reverse("plugins-api:netbox_device_view-api:artwork_bundle_upload"),
            {"bundle": SimpleUploadedFile("offline.zip", bundle())},
            format="multipart",
        )
        for endpoint, response in (("UI", ui), ("API", api)):
            with self.subTest(endpoint):
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.source.name in response.content.decode())
                self.assertIn("another Data Source", response.content.decode())

    def test_a_source_cannot_add_to_an_offline_key(self):
        self.upload()
        self.sync()

        response = self.import_source()

        self.assertContains(
            response,
            "The key acme/sw-24 belongs to the offline uploads.",
            status_code=400,
        )
        self.assertEqual(VisualDefinition.objects.get().key_owner, None)

    def test_a_source_that_owns_revisions_cannot_be_deleted(self):
        self.sync()
        self.import_source()
        with self.assertRaises(ProtectedError):
            self.source.delete()

        DefinitionRevision.objects.get().delete()
        self.source.delete()

        self.assertFalse(VisualDefinition.objects.exists())


class SourcePermissionTests(SourceTestCase):
    def test_hidden_files_block_the_import(self):
        self.user = User.objects.create_user(username="limited")
        self.client.force_login(self.user)
        grant(self.user, DefinitionRevision, "add")
        grant(self.user, DataSource, "view")
        grant(self.user, DataFile, "view", constraints={"path__endswith": ".yaml"})
        self.sync()

        response = self.import_source()

        self.assertContains(
            response, capture.UNAVAILABLE_FILES.format(prefix="/"), status_code=400
        )
        self.assertFalse(DefinitionRevision.objects.exists())

    def limited_to_yaml_files(self):
        self.user = User.objects.create_user(username="limited")
        grant(self.user, DefinitionRevision, "add")
        grant(self.user, DataSource, "view")
        grant(self.user, DataFile, "view", constraints={"path__endswith": ".yaml"})

    def api_import(self, prefix):
        return self.api().post(
            reverse(API_SOURCE_IMPORT),
            {"data_source": self.source.pk, "prefix": prefix},
            format="json",
        )

    def test_a_hidden_file_and_an_empty_prefix_give_the_same_response(self):
        self.limited_to_yaml_files()
        self.sync()
        prefix = DEVICE_DIR

        hidden = self.api_import(prefix)
        DataFile.objects.filter(path__startswith=prefix).delete()
        empty = self.api_import(prefix)

        self.assertEqual(hidden.status_code, 400)
        self.assertEqual(
            (hidden.status_code, hidden.json()), (empty.status_code, empty.json())
        )

    def test_an_empty_prefix_reports_the_source_state_like_a_hidden_file(self):
        self.limited_to_yaml_files()
        self.sync()
        SourceSyncRun.objects.filter(source=self.source).update(finished=None)

        for prefix in (DEVICE_DIR, "nothing/"):
            with self.subTest(prefix=prefix):
                response = self.api_import(prefix)
                self.assertEqual(response.status_code, 400)
                [error] = response.json()["errors"]
                self.assertEqual(error["message"], capture.SYNC_RUNNING)

    def test_a_hidden_file_beyond_the_limits_gives_the_unavailable_files_message(self):
        self.limited_to_yaml_files()
        self.sync()
        now = timezone.now()
        files = [(f"bulk/{n:05}.yaml", b"x") for n in range(MAX_MEMBERS)]
        # Sorted last, so it is not one of the rows that the capture reads.
        files.append(("bulk/zz.svg", b"x"))
        DataFile.objects.bulk_create(
            DataFile(
                source=self.source,
                path=path,
                last_updated=now,
                size=len(data),
                hash=hashlib.sha256(data).hexdigest(),
                data=data,
            )
            for path, data in files
        )

        response = self.api_import("bulk/")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["errors"],
            [
                {
                    "path": capture.SOURCE,
                    "line": None,
                    "message": capture.UNAVAILABLE_FILES.format(prefix="bulk/"),
                }
            ],
        )

    def test_the_query_reads_no_bytes_of_an_import_that_the_state_rejects(self):
        def payloads():
            return [
                row["payload"] for row in capture._files(self.user, self.source, "")
            ]

        self.sync()
        self.assertNotIn(None, payloads())
        runs = SourceSyncRun.objects.filter(source=self.source)
        finished = runs.first().finished
        runs.update(finished=None)
        self.assertEqual(set(payloads()), {None})
        runs.update(finished=finished)
        sources = DataSource.objects.filter(pk=self.source.pk)
        sources.update(status=DataSourceStatusChoices.FAILED)
        self.assertEqual(set(payloads()), {None})
        sources.update(status=DataSourceStatusChoices.COMPLETED)
        runs.delete()
        self.assertEqual(set(payloads()), {None})
        self.sync()
        self.assertNotIn(None, payloads())
        self.limited_to_yaml_files()
        self.assertEqual(set(payloads()), {None})

    def test_a_source_the_user_cannot_view_is_not_offered(self):
        self.user = User.objects.create_user(username="limited")
        self.client.force_login(self.user)
        grant(self.user, DefinitionRevision, "add")
        grant(self.user, DataFile, "view")
        self.sync()

        response = self.import_source()

        self.assertEqual(response.status_code, 400)
        self.assertIn("data_source", response.context["form"].errors)
        self.assertFalse(DefinitionRevision.objects.exists())

    def test_the_import_needs_the_add_permission(self):
        self.user = User.objects.create_user(username="viewer")
        self.client.force_login(self.user)
        grant(self.user, DataSource, "view")
        grant(self.user, DataFile, "view")
        self.sync()

        self.assertEqual(self.import_source().status_code, 403)


class SourceApiTests(SourceTestCase):
    def test_api_import_creates_the_revision_with_source_provenance(self):
        self.sync()

        response = self.api().post(
            reverse(API_SOURCE_IMPORT),
            {"data_source": self.source.pk, "prefix": "artwork"},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.content)
        [result] = response.json()["revisions"]
        self.assertTrue(result["created"])
        [event] = result["revision"]["imports"]
        self.assertEqual(event["source_name"], "Artwork")
        self.assertEqual(event["data_source"]["id"], self.source.pk)
        self.assertEqual(event["path"], DEVICE_DIR)
        self.assertIsNotNone(event["last_synced"])

    def test_the_revision_list_reads_the_data_sources_of_all_imports_at_once(self):
        self.sync()
        self.import_source()
        revision = DefinitionRevision.objects.get()
        api = self.api()
        # The first request also reads what NetBox caches for later requests.
        api.get(reverse(API_LIST))
        with CaptureQueriesContext(connection) as one_import:
            self.assertEqual(api.get(reverse(API_LIST)).status_code, 200)
        for name in ("Second", "Third"):
            RevisionImport.objects.create(
                revision=revision,
                user_name="admin",
                source_name=name,
                data_source=self.create_source(name, self.root),
                path=DEVICE_DIR,
            )

        with CaptureQueriesContext(connection) as three_imports:
            response = api.get(reverse(API_LIST))

        [listed] = response.json()["results"]
        self.assertEqual(
            sorted(event["data_source"]["name"] for event in listed["imports"]),
            ["Artwork", "Second", "Third"],
        )
        self.assertEqual(len(three_imports), len(one_import))

    def test_a_body_that_is_not_an_object_is_a_bad_request(self):
        response = self.api().post(reverse(API_SOURCE_IMPORT), [1], format="json")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(DefinitionRevision.objects.exists())

    def test_a_source_id_beyond_the_float_range_is_a_field_error(self):
        # A JSON encoder can write Infinity, so send the raw text.
        for value in ("1e309", "-1e309"):
            with self.subTest(value=value):
                response = self.api().post(
                    reverse(API_SOURCE_IMPORT),
                    f'{{"data_source": {value}}}',
                    content_type="application/json",
                )

                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("data_source", response.json())

    def test_a_prefix_that_is_not_valid_unicode_is_a_field_error(self):
        response = self.api().post(
            reverse(API_SOURCE_IMPORT),
            f'{{"data_source": {self.source.pk}, "prefix": "\\ud800"}}',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("prefix", response.json())

    def test_ui_and_api_report_the_same_errors(self):
        (self.root / DEVICE_DIR / "rear.svg").unlink()
        self.sync()

        ui = self.import_source()
        api = self.api().post(
            reverse(API_SOURCE_IMPORT), {"data_source": self.source.pk}, format="json"
        )

        self.assertEqual(api.status_code, 400)
        messages = [f"{e['path']}: {e['message']}" for e in api.json()["errors"]]
        self.assertEqual(messages, [str(issue) for issue in ui.context["issues"]])
