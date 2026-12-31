"""The Device View tab draws each installed module in the bay of its parent, bound to the components of that module."""

import copy
import io
import re
import shutil
import tempfile

from dcim.models import (
    Cable,
    Device,
    Interface,
    Module,
    ModuleBay,
    ModuleBayTemplate,
    PowerPort,
    PowerPortTemplate,
)
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from lxml import etree
from users.models import ObjectPermission, User

from netbox_device_view.artwork import review
from netbox_device_view.artwork.importing import import_bundle
from netbox_device_view.artwork.render import MAX_MODULE_DEPTH
from netbox_device_view.artwork.storage import store_blob
from netbox_device_view.details import details_id
from netbox_device_view.models import Association, DeviceView, RenderMode

from .activation import activate
from .artwork_samples import bundle, definition
from .module_samples import (
    CHASSIS_MANIFEST,
    CHASSIS_SVG,
    NM_MANIFEST,
    NM_SVG,
    PSU_SVG,
    Inventory,
    manifest,
)
from .permissions import grant
from .test_api_artwork import LAYOUT_URL, device_members
from .test_api_rendered_layout import SVG_YAML
from .test_artwork_activation import review_url
from .test_artwork_device_view import (
    GRID,
    SVG_NS,
    TAB_URL,
    faces,
    ids,
    links,
    references,
)

G = f"{{{SVG_NS}}}g"


class CompositionTestCase(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.admin = User.objects.create_user(username="admin", is_superuser=True)
        self.inventory = Inventory(self.admin)
        self.device = self.inventory.device
        self.user = User.objects.create_user(username="viewer")
        for model in (Device, Interface, PowerPort, Cable, Module, ModuleBay):
            grant(self.user, model, "view")
        self.client.force_login(self.user)

    def tab(self):
        response = self.client.get(reverse(TAB_URL, kwargs={"pk": self.device.pk}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def front(self):
        [front] = faces(self.tab())
        return front

    def part_id(self, *modules):
        return f"dv-o-d{self.device.pk}" + "".join(f"-m{m.pk}" for m in modules)

    def group(self, face, *modules):
        """Return the group of the module occurrence at the end of the placement path ``modules``."""
        found = face.findall(f".//{G}[@id='{self.part_id(*modules)}']")
        return found[0] if found else None

    def store_face(self, key, path, svg):
        """Store ``svg`` for ``path`` of the revision of ``key`` without the import validator."""
        self.inventory.revisions[key].files.filter(path=path).update(
            blob=store_blob(svg.encode(), "svg")
        )


def clip_rect(face, group):
    """Return the x, y, width and height of the clip rect of a module group."""
    clip_id = re.fullmatch(r"url\(#(.+)\)", group.get("clip-path"))[1]
    [rect] = face.find(f".//*[@id='{clip_id}']")
    return tuple(rect.get(name) for name in ("x", "y", "width", "height"))


def art(group):
    """Return the group that holds the placed child face."""
    return group.find(f"{G}[@transform]")


def warnings(content):
    """Return the text of each item of the warning lists of a page."""
    return [
        " ".join(re.sub(r"<[^>]+>", " ", item).split())
        for listing in re.findall(
            r'<ul class="dv-artwork-warnings[^"]*"[^>]*>(.*?)</ul>', content, re.DOTALL
        )
        for item in re.findall(r"<li>(.*?)</li>", listing, re.DOTALL)
    ]


class PlacementTests(CompositionTestCase):
    def test_an_installed_module_shows_at_the_position_of_its_bay(self):
        front = self.front()
        group = self.group(front, self.inventory.nm1)
        self.assertEqual(clip_rect(front, group), ("200", "7", "100", "30"))
        self.assertEqual(art(group).get("transform"), "matrix(1 0 0 1 200 7)")
        # The module draws over the bay rect of the chassis.
        self.assertEqual(
            group.getprevious().get("id"), f"dv-o-d{self.device.pk}-front-bay-nm1"
        )
        self.assertIn(
            f"{self.part_id(self.inventory.nm1)}-installed-con-p1", ids(group)
        )

    def test_a_module_face_keeps_its_own_viewport(self):
        # Percentage lengths resolve against the nearest viewport: the module face, not the chassis.
        self.store_face(
            "acme/nm-2x",
            "installed.svg",
            NM_SVG.replace('viewBox="0 0 100 30"', 'viewBox="5 7 100 30"').replace(
                '<rect id="con-p1" x="10"', '<rect id="con-p1" x="10%"'
            ),
        )
        group = self.group(self.front(), self.inventory.nm1)
        # The viewport maps the viewBox origin (5, 7) to the bay origin.
        self.assertEqual(art(group).get("transform"), "matrix(1 0 0 1 200 7)")
        [connector] = group.findall(
            f".//*[@id='{self.part_id(self.inventory.nm1)}-installed-con-p1']"
        )
        viewport = next(connector.iterancestors(f"{{{SVG_NS}}}svg"))
        self.assertEqual(
            {
                name: viewport.get(name)
                for name in ("viewBox", "x", "y", "width", "height")
            },
            {
                "viewBox": "5 7 100 30",
                "x": "0",
                "y": "0",
                "width": "100",
                "height": "30",
            },
        )
        self.assertEqual(viewport.getparent(), art(group))
        self.assertEqual(connector.get("x"), "10%")

    def test_a_module_does_not_take_the_presentation_attributes_of_the_chassis(self):
        self.store_face(
            "acme/ch-4",
            "front.svg",
            CHASSIS_SVG.replace(
                '<rect id="bay-nm1" x="200" y="7" width="100" height="30" fill="#111"/>',
                '<g fill="none" stroke-dasharray="2" opacity="0.5">'
                '<rect id="bay-nm1" x="200" y="7" width="100" height="30"/></g>',
            ),
        )
        front = self.front()
        group = self.group(front, self.inventory.nm1)
        # Outside the groups of the bay: their opacity and clip do not reach the module.
        self.assertIs(group.getparent(), front)
        self.assertEqual(
            {name: group.get(name) for name in ("fill", "stroke", "stroke-dasharray")},
            {"fill": "black", "stroke": "none", "stroke-dasharray": "none"},
        )

    def test_a_rotated_bay_turns_the_module(self):
        group = self.group(self.front(), self.inventory.psu)
        # The 40 x 30 face turns by 90 degrees into the 30 x 40 bay at (120, 2).
        self.assertEqual(art(group).get("transform"), "matrix(0 1 -1 0 150 2)")

    def test_a_transceiver_in_a_bay_of_a_module_shows_at_that_bay_inside_the_module(
        self,
    ):
        front = self.front()
        nm1 = self.group(front, self.inventory.nm1)
        sfp = self.group(front, self.inventory.nm1, self.inventory.sfp)
        self.assertIn(sfp, art(nm1).iter())
        # The bay is in the coordinates of the module face.
        self.assertEqual(clip_rect(front, sfp), ("40", "10", "14", "10"))
        self.assertEqual(art(sfp).get("transform"), "matrix(1 0 0 1 40 10)")
        self.assertIsNone(self.group(front, self.inventory.nm2, self.inventory.sfp))

    def test_an_empty_bay_shows_that_no_module_is_recorded(self):
        front = self.front()
        spare = front.find(f".//*[@id='dv-o-d{self.device.pk}-front-bay-spare']")
        # Only the mark follows the spare bay, the last element of the face.
        mark = spare.getnext()
        self.assertEqual(
            mark.get("id"), f"dv-o-d{self.device.pk}-front--not-recorded-bay-spare"
        )
        self.assertEqual(mark.get("class"), "dv-artwork-not-recorded")
        self.assertIsNone(mark.getnext())
        rect = mark.find(f"{{{SVG_NS}}}rect")
        self.assertEqual(
            tuple(rect.get(name) for name in ("x", "y", "width", "height")),
            ("70", "4", "20", "36"),
        )
        self.assertEqual(mark.find(f"{{{SVG_NS}}}text").text, "not recorded")
        modules = [
            g
            for g in front.iter(G)
            if re.fullmatch(r"dv-o-d\d+(-m\d+)+", g.get("id", ""))
        ]
        self.assertEqual(len(modules), 5)


class IdentityTests(CompositionTestCase):
    def test_the_connectors_of_a_module_bind_to_the_components_of_that_module(self):
        inventory = self.inventory
        found = links(self.front())
        for path, name in (
            ((inventory.nm1,), "TenGigabitEthernet1/1/1"),
            ((inventory.nm2,), "TenGigabitEthernet1/2/1"),
            ((inventory.nm1, inventory.sfp), "Port 7"),
        ):
            module = path[-1]
            key = "con-port" if module == inventory.sfp else "con-p1"
            self.assertEqual(
                found[f"{self.part_id(*path)}-installed-{key}"].get("href"),
                inventory.interface(module, name).get_absolute_url(),
            )
        self.assertEqual(
            found[f"{self.part_id(inventory.psu)}-installed-con-inlet"].get("href"),
            PowerPort.objects.get(module=inventory.psu).get_absolute_url(),
        )

    def test_two_bays_with_the_same_module_type_share_no_id_state_or_link(self):
        inventory = self.inventory
        peer = Inventory(self.admin, name="ch2", activate=False)
        Cable(
            a_terminations=[
                inventory.interface(inventory.nm1, "TenGigabitEthernet1/1/1")
            ],
            b_terminations=[peer.eth1],
        ).save()
        front = self.front()
        every_id = ids(front)
        self.assertEqual(len(every_id), len(set(every_id)))
        self.assertLessEqual(set(references(front)), set(every_id))
        wrappers = {
            path[-1]: self.group(front, *path).find(
                f".//*[@data-dv-details='{details_id(self.part_id(*path) + '-installed-', 'con-p1')}']"
            )
            for path in ((inventory.nm1,), (inventory.nm2,))
        }
        self.assertIn(
            "dv-artwork-cable-connected", wrappers[inventory.nm1].get("class")
        )
        self.assertNotIn("dv-artwork-cable", wrappers[inventory.nm2].get("class"))
        self.assertNotEqual(
            wrappers[inventory.nm1].get("href"), wrappers[inventory.nm2].get("href")
        )


class LinkTests(CompositionTestCase):
    def test_a_click_on_the_module_body_opens_the_module(self):
        front = self.front()
        for path in (
            (self.inventory.nm1,),
            (self.inventory.nm2,),
            (self.inventory.nm1, self.inventory.sfp),
        ):
            group = self.group(front, *path)
            [body] = group.findall(f"{{{SVG_NS}}}a[@class='dv-artwork-module-body']")
            self.assertEqual(body.get("href"), path[-1].get_absolute_url())
            # The artwork lets a click through to the body, except on a connector.
            self.assertEqual(art(group).get("class"), "dv-artwork-module-art")

    def test_a_module_body_shows_a_focus_ring_over_its_artwork_in_its_bay(self):
        front = self.front()
        for path in (
            (self.inventory.nm1,),
            (self.inventory.nm1, self.inventory.sfp),
            (self.inventory.fan,),
        ):
            group = self.group(front, *path)
            [body] = group.findall(f"{{{SVG_NS}}}a")
            # The ring comes after the artwork, so the artwork does not cover it.
            ring = group[-1]
            self.assertEqual(
                ring.get("class"), "dv-artwork-focus-ring dv-artwork-focus-frame"
            )
            self.assertLess(list(group).index(body), len(group) - 1)
            self.assertEqual(ring.get("pointer-events"), "none")
            self.assertEqual(ring.get("aria-hidden"), "true")
            # The stroke is inside the bay, so the clip of the group keeps it.
            half = float(ring.get("stroke-width")) / 2
            x, y, width, height = map(float, clip_rect(front, group))
            for name, value in zip(
                ("x", "y", "width", "height"),
                (x + half, y + half, width - 2 * half, height - 2 * half),
                strict=True,
            ):
                self.assertAlmostEqual(float(ring.get(name)), value, places=6)

    def test_the_focus_ring_of_a_module_in_a_narrow_bay_has_an_area(self):
        self.store_face(
            "acme/ch-4",
            "front.svg",
            CHASSIS_SVG.replace('x="320" y="7" width="100"', 'x="320" y="7" width="1"'),
        )
        ring = self.group(self.front(), self.inventory.nm2)[-1]
        width, height, stroke = (
            float(ring.get(name)) for name in ("width", "height", "stroke-width")
        )
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        # The stroke stays inside the bay.
        self.assertAlmostEqual(width + stroke, 1, places=6)

    def test_a_module_without_artwork_is_a_schematic_with_its_name_and_link(self):
        group = self.group(self.front(), self.inventory.fan)
        [body] = group.findall(f"{{{SVG_NS}}}a")
        self.assertEqual(
            body.get("class"), "dv-artwork-module-body dv-artwork-schematic"
        )
        self.assertEqual(body.get("href"), self.inventory.fan.get_absolute_url())
        rect = body.find(f"{{{SVG_NS}}}rect")
        self.assertEqual(
            tuple(rect.get(name) for name in ("x", "y", "width", "height")),
            ("40", "4", "20", "36"),
        )
        self.assertEqual(body.find(f"{{{SVG_NS}}}text").text, "FAN-1")
        self.assertEqual(
            body.find(f"{{{SVG_NS}}}title").text, "Module ACME FAN-1 in FAN"
        )

    def test_a_schematic_drops_the_characters_that_xml_does_not_allow(self):
        # NetBox accepts these characters in a model name; lxml refuses them.
        type(self.inventory.fan.module_type).objects.filter(
            pk=self.inventory.fan.module_type_id
        ).update(model="FAN\ufffe\uffff\x01-1")
        [body] = self.group(self.front(), self.inventory.fan).findall(f"{{{SVG_NS}}}a")
        self.assertEqual(body.find(f"{{{SVG_NS}}}text").text, "FAN-1")
        self.assertEqual(
            body.find(f"{{{SVG_NS}}}title").text, "Module ACME FAN-1 in FAN"
        )

    def test_the_details_of_a_module_connector_show_its_component_and_module(self):
        content = self.tab()
        ident = details_id(f"{self.part_id(self.inventory.nm2)}-installed-", "con-p1")
        template = re.search(
            rf'<template id="{ident}" data-title="([^"]*)">(.*?)</template>',
            content,
            re.DOTALL,
        )
        self.assertEqual(template[1], "Connector P1 · ACME NM-2X in NM 2")
        interface = self.inventory.interface(
            self.inventory.nm2, "TenGigabitEthernet1/2/1"
        )
        self.assertIn(f'href="{interface.get_absolute_url()}"', template[2])
        # The entry names the component that NetBox gives the module, not the template.
        self.assertIn("Interface TenGigabitEthernet1/2/1</a>", template[2])
        self.assertIn(f'href="{self.inventory.nm2.get_absolute_url()}"', template[2])


class VisibilityTests(CompositionTestCase):
    def test_a_module_that_the_user_cannot_view_is_not_drawn(self):
        ObjectPermission.objects.filter(name__startswith="dcim.module ").update(
            constraints={"module_type__model": "NM-2X"}
        )
        front = self.front()
        self.assertIsNotNone(self.group(front, self.inventory.nm1))
        self.assertIsNone(self.group(front, self.inventory.psu))

    def test_a_module_in_a_bay_that_the_user_cannot_view_is_not_drawn(self):
        ObjectPermission.objects.filter(name__startswith="dcim.modulebay").update(
            constraints={"name": "NM 2"}
        )
        front = self.front()
        self.assertIsNotNone(self.group(front, self.inventory.nm2))
        self.assertIsNone(self.group(front, self.inventory.nm1))
        self.assertIsNone(self.group(front, self.inventory.psu))


class LayoutParentTests(CompositionTestCase):
    """Module artwork is drawn only under artwork or schematic parents (#37)."""

    def setUp(self):
        super().setUp()
        Association.objects.filter(device_type=self.inventory.device_type).delete()
        grant(self.user, DeviceView, "view")

    def test_a_device_with_a_layout_shows_the_layout_without_module_artwork(self):
        self.assertTrue(
            Association.objects.filter(module_type=self.inventory.nm_type).exists()
        )
        for mode, drawn in (
            (RenderMode.SVG, 'class="dv-svg"'),
            (RenderMode.CSS, 'class="deviceview area'),
        ):
            with self.subTest(mode):
                DeviceView.objects.update_or_create(
                    device_type=self.inventory.device_type,
                    defaults={
                        "yaml_layout": SVG_YAML,
                        "grid_template_area": GRID,
                        "render_mode": mode,
                    },
                )
                content = self.tab()
                self.assertEqual(faces(content), [])
                self.assertNotIn(f"-d{self.device.pk}-m", content)
                self.assertIn(drawn, content)

                [member] = device_members(self, self.device, self.user)
                self.assertEqual(
                    (member["representation"], member["artwork"]), ("layout", None)
                )
                response = self.client.get(
                    reverse(LAYOUT_URL, kwargs={"pk": self.device.pk})
                )
                self.assertTrue(member["panels"])
                self.assertEqual(member["panels"], response.json()["panels"])


class WarningTests(CompositionTestCase):
    def test_a_size_mismatch_is_a_warning_and_the_module_shows(self):
        self.store_face(
            "acme/ch-4",
            "front.svg",
            CHASSIS_SVG.replace(
                'x="320" y="7" width="100"', 'x="320" y="7" width="110"'
            ),
        )
        content = self.tab()
        self.assertEqual(
            warnings(content),
            [
                (
                    "ACME NM-2X in NM 2: the artwork is 100 × 30 mm, but the bay"
                    " bay-nm2 is 110 × 30 mm."
                )
            ],
        )
        self.assertIsNotNone(art(self.group(faces(content)[0], self.inventory.nm2)))

    def test_a_placement_that_is_not_finite_is_a_warning_and_draws_nothing(self):
        self.store_face(
            "acme/ch-4", "front.svg", CHASSIS_SVG.replace('x="320"', 'x="1e999"')
        )
        content = self.tab()
        self.assertEqual(
            warnings(content),
            [
                (
                    "ACME NM-2X in NM 2: the bay bay-nm2 has a position or size that"
                    " is not a finite number, so the module is not drawn."
                )
            ],
        )
        front = faces(content)[0]
        self.assertIsNone(self.group(front, self.inventory.nm2))
        self.assertIsNotNone(self.group(front, self.inventory.nm1))
        self.assertNotIn("inf", etree.tostring(front, encoding="unicode"))

    def test_a_finite_bay_with_a_placement_that_is_not_finite_shows_a_schematic(
        self,
    ):
        # The right edge x + width overflows to infinity.
        self.store_face(
            "acme/ch-4",
            "front.svg",
            CHASSIS_SVG.replace(
                'x="320" y="7" width="100"', 'x="1.6e308" y="7" width="1e308"'
            ),
        )
        content = self.tab()
        self.assertEqual(
            warnings(content),
            [
                (
                    "ACME NM-2X in NM 2: the placement in bay bay-nm2 is not a finite"
                    " number, so the module shows as a schematic."
                )
            ],
        )
        front = faces(content)[0]
        [body] = self.group(front, self.inventory.nm2).findall(f"{{{SVG_NS}}}a")
        self.assertEqual(
            body.get("class"), "dv-artwork-module-body dv-artwork-schematic"
        )
        self.assertEqual(body.get("href"), self.inventory.nm2.get_absolute_url())
        self.assertNotIn("inf", etree.tostring(front, encoding="unicode"))

    def test_damaged_module_artwork_is_a_schematic_with_a_warning(self):
        revision = self.inventory.revisions["acme/nm-2x"]
        blob = revision.files.get(path="installed.svg").blob
        path = settings.MEDIA_ROOT + "/" + blob.name
        with open(path, "w") as file:
            file.write(NM_SVG.replace("#555", "#666"))
        with self.assertLogs("netbox_device_view.artwork.render", "WARNING"):
            content = self.tab()
        front = faces(content)[0]
        for module in (self.inventory.nm1, self.inventory.nm2):
            body = self.group(front, module).find(f"{{{SVG_NS}}}a")
            self.assertEqual(
                body.get("class"), "dv-artwork-module-body dv-artwork-schematic"
            )
        self.assertEqual(
            [warning.split(":")[0] for warning in warnings(content)],
            ["ACME NM-2X in NM 1", "ACME NM-2X in NM 2"],
        )
        self.assertIn("a stored file", warnings(content)[0])


class DevicePagePanelTests(CompositionTestCase):
    def test_the_device_page_panel_shows_the_modules(self):
        config = copy.deepcopy(settings.PLUGINS_CONFIG)
        config["netbox_device_view"]["show_on_device_tab"] = True
        with override_settings(PLUGINS_CONFIG=config):
            content = self.client.get(self.device.get_absolute_url()).content.decode()
        self.assertIsNotNone(self.group(faces(content)[0], self.inventory.nm1))


class QueryTests(CompositionTestCase):
    def test_one_more_module_of_a_drawn_type_adds_no_query(self):
        self.tab()
        with CaptureQueriesContext(connection) as before:
            self.tab()
        self.inventory.install(
            ModuleBay.objects.get(device=self.device, name="Spare"),
            self.inventory.nm_type,
        )
        with CaptureQueriesContext(connection) as after:
            content = self.tab()
        [front] = faces(content)
        self.assertEqual(len(front.findall(".//*[@class='dv-artwork-module-art']")), 5)
        self.assertEqual(len(after), len(before))


def activate_alias_revision(test):
    """Activate a network module revision whose bays bay-alias and bay-slot both name Slot 1 in NM 1."""
    # The import compares the names before {module} resolves, so it cannot see this.
    bay = '  bay-slot: {face: installed, module_bay: "Slot {module}"}'
    files = {
        "manifest.yaml": NM_MANIFEST.replace(
            bay, f'  bay-alias: {{face: installed, module_bay: "Slot 1"}}\n{bay}'
        ),
        "installed.svg": NM_SVG.replace(
            '<rect id="bay-slot"',
            '<rect id="bay-alias" x="60" y="10" width="14" height="10"/>\n'
            '  <rect id="bay-slot"',
        ),
    }
    [imported] = import_bundle(
        test.admin, "alias.zip", io.BytesIO(bundle(definition("NM", files)))
    )
    activate(test.admin, (imported.revision, test.inventory.nm_type))


def activate_unresolved_bay_revision(test):
    """Activate a network module revision with two more bays whose {module} tokens do not fit the depth of a network module."""
    bay = '  bay-slot: {face: installed, module_bay: "Slot {module}"}'
    files = {
        "manifest.yaml": NM_MANIFEST.replace(
            bay,
            bay
            + '\n  bay-two: {face: installed, module_bay: "Slot {module}/{module}"}'
            + '\n  bay-three: {face: installed, module_bay: "{module}/{module}/{module}"}',
        ),
        "installed.svg": NM_SVG.replace(
            '<rect id="bay-slot"',
            '<rect id="bay-two" x="60" y="10" width="14" height="10"/>\n'
            '  <rect id="bay-three" x="76" y="10" width="14" height="10"/>\n'
            '  <rect id="bay-slot"',
        ),
    }
    [imported] = import_bundle(
        test.admin, "unresolved.zip", io.BytesIO(bundle(definition("NM", files)))
    )
    activate(test.admin, (imported.revision, test.inventory.nm_type))


class DuplicateBayTests(CompositionTestCase):
    def test_two_bays_that_resolve_to_one_module_bay_draw_the_module_once(self):
        activate_alias_revision(self)
        content = self.tab()
        front = faces(content)[0]
        every_id = ids(front)
        self.assertEqual(len(every_id), len(set(every_id)))
        path = (self.inventory.nm1, self.inventory.sfp)
        [sfp] = front.findall(f".//{G}[@id='{self.part_id(*path)}']")
        self.assertEqual(clip_rect(front, sfp), ("60", "10", "14", "10"))
        self.assertIn(
            "ACME SFP-10G in Slot 1: the bays bay-alias and bay-slot map to the module"
            " bay Slot 1, so the module shows only in bay-alias.",
            warnings(content),
        )


LOOP_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8">'
    '<rect id="bay-sub" width="8" height="8"/></svg>'
)


def install_loop_chain(test, length):
    """Install ``length`` LOOP modules in the Spare bay, each in the bay Sub of the one before; return them outermost first."""
    loop = Inventory.module_type(test.inventory.nm_type.manufacturer, "LOOP")
    ModuleBayTemplate.objects.create(module_type=loop, name="Sub", position="1")
    files = {
        "manifest.yaml": manifest(
            "acme/loop",
            "module",
            "  installed: {file: installed.svg}\n",
            bays="  bay-sub: {face: installed, module_bay: Sub}",
        ),
        "installed.svg": LOOP_SVG,
    }
    [imported] = import_bundle(
        test.admin, "loop.zip", io.BytesIO(bundle(definition("LOOP", files)))
    )
    activate(test.admin, (imported.revision, loop))
    test.inventory.revisions["acme/loop"] = imported.revision
    chain = []
    bay = ModuleBay.objects.get(device=test.device, name="Spare")
    for _level in range(length):
        chain.append(test.inventory.install(bay, loop))
        bay = ModuleBay.objects.get(module=chain[-1], name="Sub")
    return chain


class UnresolvedBayTests(CompositionTestCase):
    def test_a_bay_whose_module_tokens_do_not_fit_the_depth_is_not_drawn(self):
        activate_unresolved_bay_revision(self)
        content = self.tab()
        front = faces(content)[0]
        self.assertEqual(
            [i for i in ids(front) if "--not-recorded-" in i],
            [
                f"{self.part_id(self.inventory.nm2)}-installed--not-recorded-bay-slot",
                f"{self.part_id()}-front--not-recorded-bay-spare",
            ],
        )
        self.assertIsNotNone(self.group(front, self.inventory.nm1, self.inventory.sfp))
        self.assertEqual(warnings(content), [])


class DepthTests(CompositionTestCase):
    def test_a_module_deeper_than_the_limit_shows_as_a_schematic_with_a_warning(
        self,
    ):
        chain = install_loop_chain(self, MAX_MODULE_DEPTH + 1)

        content = self.tab()

        front = faces(content)[0]
        self.assertIsNotNone(art(self.group(front, *chain[:-1])))
        deepest = self.group(front, *chain)
        self.assertEqual(
            deepest.find(f"{{{SVG_NS}}}a").get("class"),
            "dv-artwork-module-body dv-artwork-schematic",
        )
        self.assertIn(
            f"ACME LOOP in Sub: the module is more than {MAX_MODULE_DEPTH} modules"
            " deep, so it shows as a schematic, and the modules in it do not show.",
            warnings(content),
        )


DEEP_MANIFEST = manifest(
    "acme/deep",
    "module",
    "  installed: {file: installed.svg}\n",
    "  con-power: {face: installed, type: c14, bindings: [{component: powerport, name: Deep power}]}",
)
DEEP_SVG = PSU_SVG.replace("con-inlet", "con-power")


class DeepModuleReviewTests(CompositionTestCase):
    """A DEEP module below the depth limit, at the end of a chain of LOOP modules."""

    def setUp(self):
        super().setUp()
        chain = install_loop_chain(self, MAX_MODULE_DEPTH)
        self.deep_type = Inventory.module_type(
            self.inventory.nm_type.manufacturer, "DEEP"
        )
        PowerPortTemplate.objects.create(module_type=self.deep_type, name="Deep power")
        self.inventory.install(
            ModuleBay.objects.get(module=chain[-1], name="Sub"), self.deep_type
        )
        self.active = self.deep_revision("#777")
        activate(self.admin, (self.active, self.deep_type))
        self.client.force_login(self.admin)

    def import_revision(self, directory, files):
        [imported] = import_bundle(
            self.admin, "more.zip", io.BytesIO(bundle(definition(directory, files)))
        )
        return imported.revision

    def deep_revision(self, colour):
        return self.import_revision(
            "ACME/DEEP",
            {
                "manifest.yaml": DEEP_MANIFEST,
                "installed.svg": DEEP_SVG.replace("#777", colour),
            },
        )

    def damage(self, revision):
        default_storage.delete(revision.files.get(path="installed.svg").blob.name)

    def reviewed(self, revision, hardware_type):
        response = self.client.get(review_url((revision, hardware_type)))
        self.assertEqual(response.status_code, 200)
        return response.context["review"]

    def blockers(self, revision, hardware_type):
        return [
            (b.part, b.reason) for b in self.reviewed(revision, hardware_type).blockers
        ]

    def test_a_change_to_a_damaged_revision_blocks_below_the_depth_limit(self):
        candidate = self.deep_revision("#888")
        self.damage(candidate)

        self.assertEqual(
            self.blockers(candidate, self.deep_type),
            [("ACME DEEP in Sub", review.DAMAGED_CANDIDATE)],
        )

    def test_a_healthy_revision_below_the_depth_limit_stays_a_schematic(self):
        candidate = self.deep_revision("#888")

        reviewed = self.reviewed(candidate, self.deep_type)

        self.assertEqual(reviewed.blockers, ())
        self.assertTrue(reviewed.token)
        activate(self.admin, (candidate, self.deep_type))
        shown = warnings(self.tab())
        self.assertIn(
            f"ACME DEEP in Sub: the module is more than {MAX_MODULE_DEPTH} modules"
            " deep, so it shows as a schematic, and the modules in it do not show.",
            shown,
        )
        self.assertFalse([w for w in shown if "a stored file" in w])

    def test_an_unchanged_damaged_revision_below_the_depth_limit_does_not_block(self):
        self.damage(self.active)
        chassis = self.import_revision(
            "ACME/CH-4",
            {
                "manifest.yaml": CHASSIS_MANIFEST,
                "front.svg": CHASSIS_SVG.replace("#333", "#444"),
            },
        )

        self.assertEqual(self.blockers(chassis, self.inventory.device_type), [])

    def test_a_damaged_active_revision_below_the_depth_limit_loses_no_binding(self):
        self.damage(self.active)

        self.assertEqual(self.blockers(self.deep_revision("#888"), self.deep_type), [])
