from core.models import DataSource
from dcim.models import DeviceType, Manufacturer
from django import forms
from django.utils.text import capfirst, format_lazy
from django.utils.translation import gettext_lazy as _
from extras.models import SavedFilter
from netbox.context import current_request
from netbox.forms import (
    NetBoxModelFilterSetForm,
    NetBoxModelForm,
    NetBoxModelImportForm,
)
from netbox.forms.mixins import ChangelogMessageMixin, SavedFiltersMixin
from utilities.forms import FilterForm
from utilities.forms.fields import (
    CSVModelChoiceField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
    TagFilterField,
)
from utilities.forms.fields.dynamic import DynamicModelChoiceMixin
from utilities.forms.rendering import FieldSet

from . import datasource_import
from .models import Association, DeviceView, VisualDefinition
from .utils import normalize_grid_template_area


class RestrictedFilterFormMixin:
    """Restrict each object choice of a filter form to the objects that the user can view."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # NetBox builds a filter form from the query alone, so the user comes from the request.
        request = current_request.get()
        if request is None:
            raise RuntimeError("A filter form needs the current request.")
        for field in self.fields.values():
            # NetBox decides which saved filters a user can apply.
            if (
                isinstance(field, DynamicModelChoiceMixin)
                and field.queryset.model is not SavedFilter
            ):
                field.queryset = field.queryset.restrict(request.user, "view")
                # A filter modifier widget renders the selection from the choices of its inner widget.
                inner = getattr(field.widget, "original_widget", None)
                if inner is not None:
                    inner.choices = field.choices


class SanitizeGridTemplateAreaMixin:
    """Normalize the whitespace of grid_template_area before validation."""

    def clean_grid_template_area(self):
        value = self.cleaned_data.get("grid_template_area", "")
        if not value:
            return value
        return normalize_grid_template_area(value)


class DeviceViewForm(SanitizeGridTemplateAreaMixin, NetBoxModelForm):
    class Meta:
        model = DeviceView
        fields = ("device_type", "grid_template_area", "yaml_layout", "render_mode")


class DeviceViewImportForm(SanitizeGridTemplateAreaMixin, NetBoxModelImportForm):
    device_type = CSVModelChoiceField(
        queryset=DeviceType.objects.all(),
        to_field_name="model",
        help_text=_("Device Model Name"),
    )

    class Meta:
        model = DeviceView
        fields = ("device_type", "grid_template_area", "yaml_layout", "render_mode")


class DeviceViewFilterForm(RestrictedFilterFormMixin, NetBoxModelFilterSetForm):
    model = DeviceView
    fieldsets = (
        FieldSet("q", "filter_id", "tag"),
        FieldSet("manufacturer_id", "device_type_id", name=_("Hardware")),
    )
    manufacturer_id = DynamicModelMultipleChoiceField(
        queryset=Manufacturer.objects.all(), required=False, label=_("Manufacturer")
    )
    device_type_id = DynamicModelMultipleChoiceField(
        queryset=DeviceType.objects.all(),
        required=False,
        query_params={"manufacturer_id": "$manufacturer_id"},
        label=_("Device type"),
        context={"parent": "manufacturer"},
    )
    tag = TagFilterField(model)


class DataSourceImportSourceForm(forms.Form):
    source = forms.ModelChoiceField(
        queryset=None,
        label=_("Data Source"),
        help_text=_("Only synchronized Data Sources are listed."),
    )
    prefix = forms.CharField(
        required=False,
        initial="examples/",
        label=_("Directory prefix"),
        help_text=_("Path relative to the source root. Leave empty for the root."),
    )
    q = forms.CharField(required=False, label=_("Search paths"))

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source"].queryset = datasource_import.importable_sources(user)

    def clean_prefix(self):
        return datasource_import.normalize_prefix(self.cleaned_data["prefix"])


class DataSourceImportTargetForm(forms.Form):
    """One device type selector and one Replace choice for each selected DataFile."""

    def __init__(self, *args, user, datafiles, catalog_rows=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.datafiles = list(datafiles)
        for datafile in self.datafiles:
            self.fields[self.field_name(datafile.pk)] = DynamicModelChoiceField(
                queryset=datasource_import.permitted_device_types(user),
                label=_("Device type"),
            )
            self.fields[self.replace_name(datafile.pk)] = forms.BooleanField(
                required=False, label=_("Replace an existing device view")
            )
        for row in catalog_rows:
            if row.is_selectable:
                self.initial[self.field_name(row.datafile.pk)] = row.suggestion.pk

    @staticmethod
    def field_name(datafile_id):
        return f"device_type_{datafile_id}"

    @staticmethod
    def replace_name(datafile_id):
        return f"replace_{datafile_id}"

    def rows(self):
        return [
            (
                datafile,
                self[self.field_name(datafile.pk)],
                self[self.replace_name(datafile.pk)],
            )
            for datafile in self.datafiles
        ]

    def selections(self):
        return [
            datasource_import.Selection(
                datafile_id=datafile.pk,
                device_type_id=self.cleaned_data[self.field_name(datafile.pk)].pk,
                replace=self.cleaned_data[self.replace_name(datafile.pk)],
            )
            for datafile in self.datafiles
        ]


class ArtworkBundleImportForm(forms.Form):
    bundle = forms.FileField(
        label=_("Bundle"),
        help_text=_("A .zip file with one directory per visual definition."),
    )


class SourceChoiceField(forms.ModelChoiceField):
    def to_python(self, value):
        try:
            return super().to_python(value)
        except OverflowError:
            # The JSON number 1e309 is an infinite float, which has no integer value.
            raise forms.ValidationError(
                self.error_messages["invalid_choice"], code="invalid_choice"
            ) from None


class ArtworkSourceImportForm(forms.Form):
    data_source = SourceChoiceField(
        queryset=None,
        label=_("Data Source"),
        help_text=_("Only enabled Data Sources are listed."),
    )
    prefix = forms.CharField(
        required=False,
        label=_("Directory prefix"),
        help_text=_(
            "Path relative to the source root. Every file below it must belong to a"
            " definition directory."
        ),
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["data_source"].queryset = DataSource.objects.restrict(
            user, "view"
        ).filter(enabled=True)

    def clean_prefix(self):
        return datasource_import.normalize_prefix(self.cleaned_data["prefix"])


class VisualDefinitionForm(ChangelogMessageMixin, forms.ModelForm):
    key_owner = DynamicModelChoiceField(
        queryset=DataSource.objects.all(),
        required=False,
        label=_("Key owner"),
        help_text=format_lazy(
            _(
                "The only source that can import revisions of this key. Leave empty for"
                " the {}."
            ),
            VisualDefinition.OFFLINE_UPLOADS,
        ),
    )

    class Meta:
        model = VisualDefinition
        fields = ("key_owner",)


class ActivateRevisionForm(forms.Form):
    device_type = DynamicModelChoiceField(
        queryset=DeviceType.objects.all(),
        label=_("Device type"),
        help_text=_("The Device View of every device of this type shows the revision."),
        # Types of two manufacturers can have the same model name.
        context={"parent": "manufacturer"},
    )

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["device_type"].queryset = DeviceType.objects.restrict(user, "view")


class AssociationFilterForm(RestrictedFilterFormMixin, SavedFiltersMixin, FilterForm):
    model = Association
    fieldsets = (FieldSet("q", "filter_id"), FieldSet("device_type_id"))
    device_type_id = DynamicModelMultipleChoiceField(
        queryset=DeviceType.objects.all(),
        required=False,
        label=_("Device type"),
        context={"parent": "manufacturer"},
    )


class VisualDefinitionFilterForm(
    RestrictedFilterFormMixin, SavedFiltersMixin, FilterForm
):
    model = VisualDefinition
    fieldsets = (FieldSet("q", "filter_id"), FieldSet("key_owner_id"))
    key_owner_id = DynamicModelMultipleChoiceField(
        queryset=DataSource.objects.all(),
        required=False,
        null_option=capfirst(VisualDefinition.OFFLINE_UPLOADS),
        label=_("Key owner"),
    )
