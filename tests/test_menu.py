"""The plugin menu: its groups, and what each user sees."""

from django.test import TestCase
from django.urls import reverse
from lxml import html
from users.models import User

from netbox_device_view.models import DefinitionRevision, DeviceView

from .permissions import grant

PLUGIN = "plugins:netbox_device_view:"


MENU = "Device Views"


def menu_groups(content):
    """Return {group label: [(item text, [button titles])]} of the plugin menu."""
    tree = html.fromstring(content)
    menus = tree.xpath(
        f"//li[contains(@class, 'dropdown')][normalize-space(*[1])='{MENU}']"
    )
    if not menus:
        return {}
    groups, label = {}, None
    for node in menus[0].iter("div"):
        classes = (node.get("class") or "").split()
        if "text-uppercase" in classes:
            label = node.text_content().strip()
            groups[label] = []
        elif "dropdown-item" in classes:
            groups[label].append(
                (
                    node.find("a").text_content().strip(),
                    [button.get("title") for button in node.xpath("./div/a")],
                )
            )
    return groups


class MenuTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="user")
        self.client.force_login(self.user)

    def groups(self):
        return menu_groups(self.client.get(reverse("home")).content.decode())

    def test_the_menu_groups_the_layouts_and_the_artwork(self):
        self.client.force_login(
            User.objects.create_user(username="admin", is_superuser=True)
        )
        self.assertEqual(
            self.groups(),
            {
                "Layouts": [
                    ("Device Views", ["Add", "Import", "Import from Data Source"])
                ],
                "Artwork": [
                    ("Visual Definitions", []),
                    ("Definition Revisions", []),
                    ("Artwork Associations", []),
                    ("Binding Overrides", ["Add"]),
                    ("Instance Pins", ["Add"]),
                    ("Import Artwork", []),
                ],
            },
        )

    def test_a_viewer_of_device_views_sees_no_add_or_import_button(self):
        grant(self.user, DeviceView, "view")
        self.assertEqual(self.groups(), {"Layouts": [("Device Views", [])]})

    def test_an_importer_without_view_reaches_both_artwork_imports(self):
        grant(self.user, DefinitionRevision, "add")
        self.assertEqual(self.groups(), {"Artwork": [("Import Artwork", [])]})
        bundle = reverse(f"{PLUGIN}definitionrevision_import")
        source = reverse(f"{PLUGIN}definitionrevision_source_import")
        self.assertContains(self.client.get(reverse("home")), f'href="{bundle}"')
        for current, other in ((bundle, source), (source, bundle)):
            tree = html.fromstring(self.client.get(current).content)
            tabs = {
                link.get("href"): "active" in link.get("class").split()
                for link in tree.xpath("//ul[contains(@class, 'nav-tabs')]//a")
            }
            self.assertEqual(tabs, {current: True, other: False})

    def test_one_menu_item_matches_each_import_page(self):
        # NetBox highlights every item whose URL is in the address of the page.
        items = [
            reverse(f"{PLUGIN}{name}_list")
            for name in ("deviceview", "visualdefinition", "definitionrevision")
        ] + [reverse(f"{PLUGIN}definitionrevision_import")]
        for name in ("definitionrevision_import", "definitionrevision_source_import"):
            page = reverse(f"{PLUGIN}{name}")
            self.assertEqual([url for url in items if url in page], items[-1:])
