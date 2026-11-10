"""The assembly navigation lists the drawn modules of a device; a focus view draws a module with artwork in its own coordinates."""

import copy
import io
import re
from collections import Counter

import lxml.html
from dcim.models import Device, Interface, Module, ModuleBay, VirtualChassis
from django.conf import settings
from django.test import override_settings
from django.urls import reverse
from lxml import etree
from rest_framework.test import APIClient
from users.constants import TOKEN_PREFIX
from users.models import Token, User

from netbox_device_view.artwork.errors import ArtworkError
from netbox_device_view.artwork.importing import import_bundle
from netbox_device_view.details import details_id

from .artwork_samples import bundle, definition
from .browser import browser_page
from .module_samples import CHASSIS_MANIFEST, CHASSIS_SVG, Inventory
from .permissions import grant
from .test_api_artwork import API_URL
from .test_artwork_device_view import SVG_NS, faces, ids, links, references
from .test_module_composition import (
    LOOP_SVG,
    CompositionTestCase,
    art,
    clip_rect,
    install_loop_chain,
)

G = f"{{{SVG_NS}}}g"
VIEWS = "//*[contains(concat(' ', @class, ' '), ' dv-artwork-view ')]"


def focus_faces(content):
    """Return (view, parsed face) of each focus view of a page, in page order."""
    return [
        (view, etree.fromstring(markup))
        for view, markup in re.findall(
            r'<div class="dv-artwork-viewport" data-dv-view="(f\d+)"[^>]*>(.*?)</div>',
            content,
            re.DOTALL,
        )
    ]


def focus_face(content, view):
    """Return the one focus face of ``view`` on a page with one device."""
    [face] = [face for name, face in focus_faces(content) if name == view]
    return face


def text(element):
    return " ".join(element.text_content().split())


def tree(items):
    """Return [(label, children)] of the items of an assembly list."""
    return [
        (
            text(item.xpath("./*[@data-dv-focus or self::a][1]")[0]),
            tree(item.xpath("./ul/li")),
        )
        for item in items
    ]


class AssemblyTestCase(CompositionTestCase):
    def page(self):
        return lxml.html.fromstring(self.tab())

    def nav(self, page):
        [nav] = page.xpath("//nav[contains(@class, 'dv-artwork-nav')]")
        return nav

    def overview(self):
        return f"dv-o-d{self.device.pk}"

    def view(self, n, *modules):
        return f"dv-f{n}-d{self.device.pk}" + "".join(f"-m{m.pk}" for m in modules)


class NavigationTests(AssemblyTestCase):
    def test_returning_to_overview_restores_focus_without_changing_its_scroll(self):
        with browser_page(self.tab()) as page:
            overview = page.locator(f'[id="{self.overview()}"]')
            viewport = overview.locator(".dv-artwork-viewport").first
            connector = overview.locator("[data-dv-details]").first
            for _ in range(3):
                overview.locator('[data-dv-zoom="in"]').first.click()
            connector.focus()
            saved = viewport.evaluate(
                "el => { el.scrollLeft = el.scrollWidth; return el.scrollLeft; }"
            )
            self.assertGreater(saved, 0)
            page.locator(
                f'.dv-artwork-nav button[data-dv-focus="{self.view(2, self.inventory.nm1)}"]'
            ).click()
            page.keyboard.press("Escape")
            self.assertTrue(connector.evaluate("el => el === document.activeElement"))
            self.assertAlmostEqual(
                viewport.evaluate("el => el.scrollLeft"), saved, delta=1
            )

    def test_import_rejects_a_module_bay_repeated_across_faces(self):
        manifest = (
            CHASSIS_MANIFEST.replace(
                "  front: {file: front.svg}",
                "  front: {file: front.svg}\n  rear: {file: rear.svg}",
            )
            + "\n  bay-rear-nm1: {face: rear, module_bay: NM 1}\n"
        )
        rear = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 440 44">'
            '<rect id="bay-rear-nm1" x="200" y="7" width="100" height="30"/>'
            "</svg>"
        )
        files = {"manifest.yaml": manifest, "front.svg": CHASSIS_SVG, "rear.svg": rear}
        with self.assertRaises(ArtworkError) as caught:
            import_bundle(
                self.admin, "two-faces.zip", io.BytesIO(bundle(definition("CH", files)))
            )
        self.assertIn(
            "The module bay NM 1 is also mapped by bay-nm1.", str(caught.exception)
        )

    def test_the_navigation_nests_the_drawn_modules_under_the_chassis(self):
        nav = self.nav(self.page())
        self.assertEqual(
            tree(nav.xpath("./ul/li")),
            [
                (
                    "ch1",
                    [
                        ("ACME FAN-1 in FAN", []),
                        ("ACME NM-2X in NM 1", [("ACME SFP-10G in Slot 1", [])]),
                        ("ACME NM-2X in NM 2", []),
                        ("ACME PSU-1 in PSU", []),
                    ],
                )
            ],
        )
        self.assertEqual(nav.get("aria-label"), "Assembly of ch1")

    def test_each_drawn_module_has_a_focus_control_and_a_record_link(
        self,
    ):
        inventory = self.inventory
        nav = self.nav(self.page())
        controls = nav.xpath(".//button[@data-dv-focus]")
        self.assertEqual(
            [(text(b), b.get("data-dv-focus")) for b in controls],
            [
                ("ch1", self.overview()),
                ("ACME FAN-1 in FAN", self.view(1, inventory.fan)),
                ("ACME NM-2X in NM 1", self.view(2, inventory.nm1)),
                ("ACME SFP-10G in Slot 1", self.view(3, inventory.nm1, inventory.sfp)),
                ("ACME NM-2X in NM 2", self.view(4, inventory.nm2)),
                ("ACME PSU-1 in PSU", self.view(5, inventory.psu)),
            ],
        )
        # The chassis is the current view; each control names the view it shows.
        self.assertEqual(
            [b.get("aria-current") for b in controls], ["true", *[None] * 5]
        )
        self.assertEqual(
            [b.get("aria-controls") for b in controls],
            [b.get("data-dv-focus") for b in controls],
        )
        records = {
            a.get("href"): a.get("aria-label") or text(a) for a in nav.xpath(".//a")
        }
        self.assertEqual(
            records,
            {
                inventory.fan.get_absolute_url(): "Open ACME FAN-1 in FAN",
                inventory.nm1.get_absolute_url(): "Open ACME NM-2X in NM 1",
                inventory.sfp.get_absolute_url(): "Open ACME SFP-10G in Slot 1",
                inventory.nm2.get_absolute_url(): "Open ACME NM-2X in NM 2",
                inventory.psu.get_absolute_url(): "Open ACME PSU-1 in PSU",
            },
        )

    def test_the_overview_shows_and_each_focus_view_is_hidden(self):
        page = self.page()
        views = page.xpath(VIEWS)
        self.assertEqual(
            [(v.get("id"), v.get("hidden")) for v in views],
            [
                (self.overview(), None),
                (self.view(1, self.inventory.fan), ""),
                (self.view(2, self.inventory.nm1), ""),
                (self.view(3, self.inventory.nm1, self.inventory.sfp), ""),
                (self.view(4, self.inventory.nm2), ""),
                (self.view(5, self.inventory.psu), ""),
            ],
        )

    def test_a_module_that_the_user_cannot_view_has_no_item_and_no_focus_view(self):
        inventory = self.inventory
        user = User.objects.create_user(username="partial")
        for model in (Device, Interface, ModuleBay):
            grant(user, model, "view")
        grant(
            user,
            Module,
            "view",
            constraints={"id__in": [inventory.nm1.pk, inventory.psu.pk]},
        )
        self.client.force_login(user)
        page = self.page()
        self.assertEqual(
            tree(self.nav(page).xpath("./ul/li")),
            [("ch1", [("ACME NM-2X in NM 1", []), ("ACME PSU-1 in PSU", [])])],
        )
        self.assertEqual(
            [v.get("id") for v in page.xpath(VIEWS)],
            [
                self.overview(),
                self.view(1, inventory.nm1),
                self.view(2, inventory.psu),
            ],
        )

    def test_a_module_in_a_parent_without_a_focus_view_has_no_focus_view(self):
        outer, middle, inner = install_loop_chain(self, 3)
        # The far edge of the middle bay overflows on the device face only.
        self.store_face(
            "acme/ch-4",
            "front.svg",
            CHASSIS_SVG.replace('id="bay-spare" x="70"', 'id="bay-spare" x="8.2e307"'),
        )
        self.store_face(
            "acme/loop",
            "installed.svg",
            LOOP_SVG.replace('id="bay-sub" width="8"', 'id="bay-sub" width="1e308"'),
        )
        content = self.tab()
        self.assertIsNotNone(self.group(faces(content)[0], outer, middle, inner))
        page = lxml.html.fromstring(content)
        self.assertEqual(page.xpath(VIEWS)[-1].get("id"), self.view(6, outer))
        nav = self.nav(page)
        self.assertEqual(
            [
                (text(b), b.get("data-dv-focus"))
                for b in nav.xpath(".//button[@data-dv-focus]")
                if "LOOP" in text(b)
            ],
            [("ACME LOOP in Spare", self.view(6, outer))],
        )
        self.assertEqual(
            [text(note) for note in nav.xpath(".//*[@class='dv-artwork-nav-note']")],
            ["no focus view", "no focus view"],
        )

    def test_the_device_page_panel_has_the_navigation_and_the_focus_views(self):
        config = copy.deepcopy(settings.PLUGINS_CONFIG)
        config["netbox_device_view"]["show_on_device_tab"] = True
        with override_settings(PLUGINS_CONFIG=config):
            content = self.client.get(self.device.get_absolute_url()).content.decode()
        page = lxml.html.fromstring(content)
        self.assertEqual(len(tree(self.nav(page).xpath("./ul/li/ul/li"))), 4)
        self.assertEqual(len(focus_faces(content)), 5)

    def test_a_device_without_drawn_modules_has_no_navigation(self):
        Module.objects.filter(device=self.device).delete()
        page = self.page()
        self.assertEqual(page.xpath("//nav[contains(@class, 'dv-artwork-nav')]"), [])
        self.assertEqual(page.xpath(VIEWS), [])
        self.assertEqual(len(faces(self.tab())), 1)


class FocusViewTests(AssemblyTestCase):
    def test_a_focus_view_draws_the_module_and_its_parts_in_its_own_coordinates(self):
        inventory = self.inventory
        nm1 = focus_face(self.tab(), "f2")
        self.assertEqual(nm1.get("viewBox"), "0 0 100 30")
        self.assertIn(f"{self.view(2, inventory.nm1)}-installed-con-p1", ids(nm1))
        # The transceiver sits in the bay of the network module, not of the chassis.
        [sfp] = nm1.findall(
            f".//{G}[@id='{self.view(2, inventory.nm1, inventory.sfp)}']"
        )
        self.assertEqual(clip_rect(nm1, sfp), ("40", "10", "14", "10"))
        self.assertEqual(art(sfp).get("transform"), "matrix(1 0 0 1 40 10)")
        self.assertIn(
            f"{self.view(2, inventory.nm1, inventory.sfp)}-installed-con-port",
            ids(sfp),
        )

    def test_a_turned_module_shows_unturned_in_its_focus_view(self):
        overview_psu = self.group(self.front(), self.inventory.psu)
        self.assertNotEqual(art(overview_psu).get("transform"), "matrix(1 0 0 1 0 0)")
        psu = focus_face(self.tab(), "f5")
        self.assertEqual(psu.get("viewBox"), "0 0 40 30")
        self.assertIsNone(psu.get("transform"))
        self.assertEqual(psu.findall(f"{G}[@transform]"), [])

    def test_the_ids_of_the_page_are_unique_and_each_reference_stays_in_its_view(self):
        content = self.tab()
        drawn = [*faces(content), *(face for _, face in focus_faces(content))]
        counts = Counter(ident for face in drawn for ident in ids(face))
        self.assertEqual([i for i, n in counts.items() if n > 1], [])
        for face in drawn:
            self.assertLessEqual(set(references(face)), set(ids(face)))

    def test_connectors_and_modules_in_a_focus_view_open_their_records(self):
        inventory = self.inventory
        nm1 = focus_face(self.tab(), "f2")
        found = links(nm1)
        port = inventory.interface(inventory.nm1, "TenGigabitEthernet1/1/1")
        self.assertEqual(
            found[f"{self.view(2, inventory.nm1)}-installed-con-p1"].get("href"),
            port.get_absolute_url(),
        )
        bodies = [
            a.get("href")
            for a in nm1.iter(f"{{{SVG_NS}}}a")
            if "dv-artwork-module-body" in a.get("class", "")
        ]
        self.assertEqual(bodies, [inventory.sfp.get_absolute_url()])

    def test_a_focus_connector_has_its_own_details(self):
        inventory = self.inventory
        content = self.tab()
        nm1 = focus_face(content, "f2")
        prefix = f"{self.view(2, inventory.nm1)}-installed-"
        wrapper = links(nm1)[f"{prefix}con-p1"]
        ident = details_id(prefix, "con-p1")
        self.assertEqual(wrapper.get("data-dv-details"), ident)
        [template] = lxml.html.fromstring(content).xpath(f"//template[@id='{ident}']")
        self.assertEqual(
            template.get("data-title"), "Connector P1 · ACME NM-2X in NM 1"
        )

    def test_a_focus_view_has_a_breadcrumb_back_to_each_parent(self):
        inventory = self.inventory
        page = self.page()
        [sfp] = page.xpath(f"//*[@id='{self.view(3, inventory.nm1, inventory.sfp)}']")
        self.assertEqual(sfp.get("data-dv-parent"), self.view(2, inventory.nm1))
        [crumbs] = sfp.xpath(".//ol[contains(@class, 'breadcrumb')]")
        self.assertEqual(
            [
                (text(li), li.xpath("./button/@data-dv-focus"), li.get("aria-current"))
                for li in crumbs.xpath("./li")
            ],
            [
                ("ch1", [self.overview()], None),
                ("ACME NM-2X in NM 1", [self.view(2, inventory.nm1)], None),
                ("ACME SFP-10G in Slot 1", [], "page"),
            ],
        )
        # Escape returns to the parent, the last button of the breadcrumb.
        self.assertEqual(crumbs.xpath(".//button/@aria-keyshortcuts"), ["Escape"])
        [nm1] = page.xpath(f"//*[@id='{self.view(2, inventory.nm1)}']")
        self.assertEqual(nm1.get("data-dv-parent"), self.overview())

    def test_the_artwork_api_has_no_focus_views(self):
        token = Token.objects.create(user=self.user)
        api = APIClient()
        api.credentials(
            HTTP_AUTHORIZATION=f"Bearer {TOKEN_PREFIX}{token.key}.{token.token}"
        )
        response = api.get(reverse(API_URL, kwargs={"pk": self.device.pk}))
        self.assertEqual(response.status_code, 200)
        [member] = response.json()["members"]
        [face] = member["artwork"]["faces"]
        drawn = ids(etree.fromstring(face["svg"]))
        self.assertTrue(drawn)
        self.assertEqual(
            [i for i in drawn if not i.startswith(f"dv-a-d{self.device.pk}-")], []
        )


class VirtualChassisTests(AssemblyTestCase):
    def setUp(self):
        super().setUp()
        chassis = VirtualChassis.objects.create(name="stack")
        self.other = Inventory(self.admin, name="ch2", activate=False)
        for position, device in enumerate((self.device, self.other.device), 1):
            Device.objects.filter(pk=device.pk).update(
                virtual_chassis=chassis, vc_position=position
            )
        grant(self.user, VirtualChassis, "view")

    def test_each_member_has_its_own_navigation_and_focus_views(self):
        content = self.tab()
        page = lxml.html.fromstring(content)
        navs = page.xpath("//nav[contains(@class, 'dv-artwork-nav')]")
        self.assertEqual(
            [nav.get("aria-label") for nav in navs],
            ["Assembly of ch1", "Assembly of ch2"],
        )
        for nav in navs:
            [part] = nav.xpath("ancestor::section[@data-dv-assembly]")
            # Each control shows a view of its own member.
            self.assertLessEqual(
                set(nav.xpath(".//button/@data-dv-focus")),
                set(
                    part.xpath(".//*[@data-dv-parent or @class='dv-artwork-view']/@id")
                ),
            )
        other = self.other.device.pk
        self.assertIn(
            f"dv-f2-d{other}-m{self.other.nm1.pk}",
            [v.get("id") for v in page.xpath(VIEWS)],
        )
        drawn = [*faces(content), *(face for _, face in focus_faces(content))]
        counts = Counter(ident for face in drawn for ident in ids(face))
        self.assertEqual([i for i, n in counts.items() if n > 1], [])
