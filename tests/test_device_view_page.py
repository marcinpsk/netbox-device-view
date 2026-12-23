"""The page of a DeviceView."""

from dcim.models import (
    ConsolePortTemplate,
    InterfaceTemplate,
    RearPortTemplate,
)
from django.urls import reverse
from lxml import html

from netbox_device_view.models import DeviceView, RenderMode

from .browser import browser_page
from .test_component_resolver import ResolverTestBase


class DeviceViewPageTests(ResolverTestBase):
    """The page of a DeviceView shows the DeviceView, not a device."""

    def setUp(self):
        super().setUp()
        InterfaceTemplate.objects.create(
            device_type=self.device_type, name="Gi1", type="1000base-t"
        )
        self.device_view = DeviceView.objects.get()
        self.client.force_login(self.user)

    def page(self):
        response = self.client.get(self.device_view.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_the_page_has_no_device_actions(self):
        content = self.page()
        self.assertNotIn("Add Components", content)
        self.assertNotIn(f"?device={self.device_view.pk}&", content)
        self.assertNotIn(reverse("dcim:device_list") + "?site_id=", content)

    def test_the_page_shows_the_settings_and_the_source(self):
        content = self.page()
        self.assertIn(self.device_type.get_absolute_url(), content)
        self.assertIn(
            f"{reverse('dcim:device_list')}?device_type_id={self.device_type.pk}",
            content,
        )
        self.assertIn(self.device_view.get_render_mode_display(), content)
        self.assertIn("key: gi-1", content)

    def preview(self):
        [preview] = html.fromstring(self.page()).find_class("dv-preview")
        # No port of the preview takes a click or the keyboard focus.
        self.assertEqual(preview.xpath(".//a | .//*[@tabindex='0']"), [])
        return preview

    def test_the_preview_of_a_yaml_layout_shows_the_keys_without_a_template(self):
        for mode in RenderMode.values:
            with self.subTest(mode=mode):
                DeviceView.objects.update(render_mode=mode)
                states = {
                    port.get("data-stylename"): port.get("data-connection-state")
                    for port in self.preview().xpath(".//*[@data-stylename]")
                }
                self.assertEqual(states["gi-1"], "enabled")
                self.assertIsNone(states["port-1"])

    def test_a_css_layout_without_component_templates_has_no_preview(self):
        InterfaceTemplate.objects.all().delete()
        DeviceView.objects.update(yaml_layout="")
        self.assertIn("no component templates", self.preview().text_content())

    def test_the_preview_puts_the_ports_of_a_patch_panel_on_their_faces(self):
        RearPortTemplate.objects.create(
            device_type=self.device_type, name="Port 1", type="8p8c", positions=1
        )
        ConsolePortTemplate.objects.create(device_type=self.device_type, name="Console")
        DeviceView.objects.update(
            yaml_layout="",
            grid_template_area='.deviceview.area{grid-template-areas:"gi-1";}'
            '.deviceview.area.dRear{grid-template-areas:"port-1";}',
        )
        self.assertIn(".deviceview.area.dRear", self.page())
        grids = self.preview().find_class("deviceview")
        self.assertEqual(
            [
                (grid.get("class"), [cell.get("title") for cell in grid])
                for grid in grids
            ],
            [
                ("deviceview area", ["Gi1", "Console"]),
                ("deviceview area dRear", ["Port 1"]),
            ],
        )

    def test_the_css_of_a_layout_cannot_close_the_style_element(self):
        DeviceView.objects.update(
            yaml_layout="",
            grid_template_area='.deviceview.area{grid-template-areas:"gi-1";}'
            "</style><script>window.injected = 1</script>",
        )
        tab = self.client.get(
            reverse("dcim:device_deviceview", args=[self.device.pk])
        ).content.decode()
        for name, content in (("page", self.page()), ("tab", tab)):
            with self.subTest(name), browser_page(content) as page:
                self.assertIn(".deviceview.area{", content)
                self.assertIsNone(page.evaluate("window.injected ?? null"))

    def test_a_wide_preview_scrolls_in_its_card_on_a_narrow_page(self):
        DeviceView.objects.update(yaml_layout="")
        with browser_page(self.page()) as page:
            page.set_viewport_size({"width": 500, "height": 800})
            [overflow, scrolls] = page.locator(".dv-preview").evaluate(
                "el => { el.scrollLeft = 50; return ["
                "el.scrollWidth - el.clientWidth, el.scrollLeft]; }"
            )
        self.assertGreater(overflow, 0)
        self.assertEqual(scrolls, 50)

    def test_the_label_of_a_missing_key_has_an_outline_in_a_contrasting_colour(self):
        with browser_page(self.page()) as page:
            style = page.locator(
                "[data-stylename='port-1'] .dv-port-label"
            ).first.evaluate(
                "el => { const s = getComputedStyle(el);"
                " return [s.fill, s.stroke, s.paintOrder]; }"
            )
        self.assertEqual(style, ["rgb(73, 80, 87)", "rgb(255, 255, 255)", "stroke"])

    def test_the_page_shows_the_error_of_a_layout_that_does_not_parse(self):
        DeviceView.objects.update(yaml_layout="version: [")
        self.assertIn("its YAML layout does not parse", self.page())
