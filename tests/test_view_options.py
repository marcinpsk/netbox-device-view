"""One options bar and one panel frame for artwork and layouts."""

from dcim.models import (
    Interface,
)
from django.conf import settings
from django.test import override_settings
from lxml import html

from netbox_device_view.models import DeviceView, RenderMode

from .browser import browser_page
from .test_artwork_device_view import ArtworkTestCase
from .test_component_resolver import ResolverTestBase


def options(content):
    """Return the option inputs of the page: {input name or marker: input}."""
    return {
        node.get("name") or "details": node
        for node in html.fromstring(content).xpath(
            "//*[contains(@class, 'dv-options')]//input[@role='switch']"
        )
    }


class ViewOptionTests(ArtworkTestCase):
    """One bar above the panels holds every option of the view."""

    def test_artwork_has_one_details_switch_and_no_cable_colors(self):
        self.activate()
        content = self.tab()
        self.assertEqual(set(options(content)), {"details"})
        self.assertEqual(content.count("data-dv-details-mode"), 1)

    def test_one_switch_opens_the_details_on_every_face(self):
        self.activate()
        with browser_page(self.tab()) as page:
            page.get_by_role("switch", name="Show details on click").check()
            for connector in page.locator("svg [data-dv-details]").all():
                connector.dispatch_event("click")
                self.assertTrue(
                    page.locator("dialog.dv-details").evaluate("d => d.open")
                )
                page.locator("[data-dv-details-close]").click()
            page.get_by_role("switch", name="Show details on click").uncheck()
            self.assertEqual(page.locator(".dv-details-on").count(), 0)


class LayoutOptionTests(ResolverTestBase):
    def setUp(self):
        super().setUp()
        Interface.objects.create(device=self.device, name="Gi1", type="1000base-t")
        self.client.force_login(self.user)

    def test_a_layout_has_both_options_above_the_panels(self):
        content = self._tab(cable_colors="on")
        found = options(content)
        self.assertEqual(set(found), {"details", "cable_colors"})
        self.assertIsNotNone(found["cable_colors"].get("checked"))
        self.assertLess(content.index("dv-options"), content.index("dv-panel"))
        self.assertIsNone(options(self._tab())["cable_colors"].get("checked"))

    def test_the_device_page_panel_has_the_same_options(self):
        plugins = settings.PLUGINS_CONFIG
        config = {
            **plugins,
            "netbox_device_view": {
                **plugins["netbox_device_view"],
                "show_on_device_tab": True,
            },
        }
        with override_settings(PLUGINS_CONFIG=config):
            response = self.client.get(
                self.device.get_absolute_url(), {"cable_colors": "on"}
            )
        found = options(response.content.decode())
        self.assertEqual(set(found), {"details", "cable_colors"})
        self.assertIsNotNone(found["cable_colors"].get("checked"))
        self.assertContains(response, 'class="card-header">Device View sw1<')

    def test_a_layout_has_the_frame_of_the_artwork(self):
        for mode in (RenderMode.SVG, RenderMode.CSS):
            with self.subTest(mode=mode):
                DeviceView.objects.update(render_mode=mode)
                panels = html.fromstring(self._tab()).find_class("dv-panel")
                self.assertEqual(
                    [p.find_class("dv-panel-title")[0].text_content() for p in panels],
                    ["Layout"],
                )

    def test_a_narrow_page_does_not_cut_the_rows_of_a_css_layout(self):
        DeviceView.objects.update(render_mode=RenderMode.CSS)
        with browser_page(self._tab()) as page:
            page.set_viewport_size({"width": 500, "height": 800})
            sizes = page.locator(".deviceview").evaluate(
                "el => [el.scrollHeight, el.offsetHeight, el.offsetHeight - el.clientHeight,"
                " document.querySelector('.dv-panel-body').scrollWidth >"
                " document.querySelector('.dv-panel-body').clientWidth]"
            )
        # Only the two borders reduce the height, and the panel body scrolls.
        self.assertLessEqual(sizes[2], 2)
        self.assertTrue(sizes[3])
