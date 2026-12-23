from django.utils.translation import gettext_lazy as _
from netbox.choices import ButtonColorChoices
from netbox.plugins import PluginMenu, PluginMenuButton, PluginMenuItem

from .artwork.importing import PERMISSION


def _item(model, text, buttons=()):
    """Return the menu item of the list of ``model``, for a user who can view the model."""
    return PluginMenuItem(
        link=f"plugins:netbox_device_view:{model}_list",
        link_text=text,
        permissions=[f"netbox_device_view.view_{model}"],
        buttons=buttons,
    )


def _button(model, view, title, icon, color=None):
    return PluginMenuButton(
        link=f"plugins:netbox_device_view:{model}_{view}",
        title=title,
        icon_class=f"mdi {icon}",
        color=color,
        permissions=[f"netbox_device_view.add_{model}"],
    )


def _add_button(model):
    return _button(model, "add", _("Add"), "mdi-plus-thick", ButtonColorChoices.GREEN)


menu = PluginMenu(
    label=_("Device Views"),
    icon_class="mdi mdi-view-grid-outline",
    groups=(
        (
            _("Layouts"),
            (
                _item(
                    "deviceview",
                    _("Device Views"),
                    [
                        _add_button("deviceview"),
                        _button("deviceview", "import", _("Import"), "mdi-upload"),
                        _button(
                            "deviceview",
                            "datasource_import",
                            _("Import from Data Source"),
                            "mdi-database-import",
                        ),
                    ],
                ),
            ),
        ),
        (
            _("Artwork"),
            (
                _item("visualdefinition", _("Visual Definitions")),
                _item("definitionrevision", _("Definition Revisions")),
                _item("association", _("Artwork Associations")),
                _item(
                    "bindingoverride",
                    _("Binding Overrides"),
                    [_add_button("bindingoverride")],
                ),
                _item("instancepin", _("Instance Pins"), [_add_button("instancepin")]),
                # Its own item: an importer without the view permission does not see the revisions.
                PluginMenuItem(
                    link="plugins:netbox_device_view:definitionrevision_import",
                    link_text=_("Import Artwork"),
                    permissions=[PERMISSION],
                ),
            ),
        ),
    ),
)
