"""The import actions and pages have one look."""

from core.models import DataSource
from django.test import TestCase
from django.urls import reverse
from lxml import html
from users.models import User

PLUGIN = "plugins:netbox_device_view:"


class ImportPageTests(TestCase):
    """The two Data Source imports have the same buttons and form."""

    def setUp(self):
        self.client.force_login(
            User.objects.create_user(username="admin", is_superuser=True)
        )
        DataSource.objects.create(name="Library", type="local", source_url="/tmp/none")

    def test_each_import_action_has_the_look_of_the_netbox_import(self):
        for list_name, imports in (
            ("deviceview", {"deviceview_datasource_import": "mdi-database-import"}),
            (
                "definitionrevision",
                {
                    "definitionrevision_import": "mdi-upload",
                    "definitionrevision_source_import": "mdi-database-import",
                },
            ),
        ):
            content = self.client.get(reverse(f"{PLUGIN}{list_name}_list")).content
            buttons = html.fromstring(content).xpath(
                "//*[contains(@class, 'btn-list')]//a[contains(@class, 'btn-cyan')]"
            )
            found = {b.get("href"): b.find("i").get("class").split() for b in buttons}
            for name, icon in imports.items():
                with self.subTest(name=name):
                    self.assertIn(icon, found[reverse(PLUGIN + name)])

    def test_each_import_page_ends_with_cancel_and_the_action(self):
        for name, back, action in (
            ("deviceview_datasource_import", "deviceview", "Show layout files"),
            ("definitionrevision_import", "definitionrevision", "Import"),
            ("definitionrevision_source_import", "definitionrevision", "Import"),
        ):
            with self.subTest(name=name):
                tree = html.fromstring(self.client.get(reverse(PLUGIN + name)).content)
                bar = tree.xpath("//form//div[contains(@class, 'text-end')]")[-1]
                cancel = bar.find("a")
                self.assertEqual(cancel.text_content().strip(), "Cancel")
                self.assertEqual(cancel.get("href"), reverse(f"{PLUGIN}{back}_list"))
                self.assertEqual(
                    bar.findall("button")[-1].text_content().strip(), action
                )
                self.assertTrue(tree.xpath("//div[contains(@class, 'col-lg-8')]"))
