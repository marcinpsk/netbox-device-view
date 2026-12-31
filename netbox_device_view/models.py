from core.models import ObjectChange
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from netbox.models import ChangeLoggedModel, NetBoxModel

from .artwork.manifest import DEVICE_KIND, FACES, MODULE_KIND
from .artwork.manifest import SCHEMA as MANIFEST_SCHEMA
from .layout.parser import LayoutParseError, parse

# NetBox Branching copies str() of a branch object to a column of this size without a cut.
MAX_REPR = ObjectChange._meta.get_field("object_repr").max_length


def bounded_repr(text: str) -> str:
    """Return ``text`` cut to MAX_REPR code points, with an ellipsis when it is cut."""
    # The column counts code points, so a combining mark counts as one.
    return text if len(text) <= MAX_REPR else text[: MAX_REPR - 1] + "…"


class RenderMode(models.TextChoices):
    CSS = "css", "CSS Grid (deprecated)"
    SVG = "svg", "SVG (default)"


class DeviceView(NetBoxModel):
    device_type = models.OneToOneField(
        to="dcim.DeviceType",
        on_delete=models.PROTECT,
        related_name="+",
    )

    grid_template_area = models.TextField(
        blank=True,
        default="",
        help_text=(
            "Legacy CSS layout (deprecated). Leave this field empty when you use a "
            "YAML layout."
        ),
    )

    yaml_layout = models.TextField(
        blank=True,
        default="",
        help_text=(
            "YAML-based layout definition. When provided, this takes precedence over "
            "the legacy CSS grid_template_area field for rendering. "
            "See the documentation for the schema reference."
        ),
    )

    render_mode = models.CharField(
        max_length=10,
        choices=RenderMode.choices,
        default=RenderMode.SVG,
        help_text=(
            "Rendering engine to use for this device view. "
            "'SVG' draws the YAML layout; a device view without a YAML layout shows its CSS layout. "
            "'CSS Grid' is deprecated and will be removed in a future major version."
        ),
    )

    class Meta:
        ordering = ("device_type",)

    def __str__(self):
        return bounded_repr(f"{self.device_type.manufacturer} {self.device_type.model}")

    def clean_fields(self, exclude=None):
        # A field-level check, so full_clean(exclude=["yaml_layout"]) skips the parse.
        errors = {}
        try:
            super().clean_fields(exclude=exclude)
        except ValidationError as exc:
            errors = exc.update_error_dict(errors)
        if "yaml_layout" not in (exclude or ()) and self.has_yaml_layout:
            try:
                parse(self.yaml_layout, strict=True)
            except LayoutParseError as exc:
                errors.setdefault("yaml_layout", []).append(str(exc))
        if (
            "grid_template_area" not in (exclude or ())
            and not self.has_yaml_layout
            and not (self.grid_template_area or "").strip()
        ):
            errors.setdefault("grid_template_area", []).append(
                "Enter a YAML layout or a CSS layout."
            )
        if errors:
            raise ValidationError(errors)

    def get_render_mode_color(self):
        return {"css": "secondary", "svg": "info"}.get(self.render_mode, "secondary")

    @property
    def has_yaml_layout(self):
        """Return True if a YAML layout is defined for this device view."""
        return bool(self.yaml_layout and self.yaml_layout.strip())

    @property
    def use_svg(self):
        """Return True when SVG rendering is selected AND a YAML layout is available."""
        return self.render_mode == RenderMode.SVG and self.has_yaml_layout


class ImmutableModelError(TypeError):
    """An attempt to change a stored artwork record."""


class ImmutableMixin:
    """Refuse every save of a stored row; artwork records are written once."""

    def save(self, *args, **kwargs):
        if (
            not self._state.adding
            or kwargs.get("force_update")
            or kwargs.get("update_fields") is not None
        ):
            raise ImmutableModelError(
                f"A stored {self._meta.verbose_name} cannot be changed."
            )
        # A new record with the primary key of a stored row fails instead of updating it.
        kwargs["force_insert"] = True
        super().save(*args, **kwargs)


class VisualDefinition(ChangeLoggedModel):
    """The stable definition key that all revisions of one definition share."""

    # The source that a null key_owner stands for.
    OFFLINE_UPLOADS = _("offline uploads")

    key = models.CharField(
        max_length=MANIFEST_SCHEMA["properties"]["key"]["maxLength"], unique=True
    )
    kind = models.CharField(
        max_length=10,
        choices=[
            (kind, kind.title())
            for kind in MANIFEST_SCHEMA["properties"]["kind"]["enum"]
        ],
    )
    # The only source that can import the key; null means the offline uploads.
    key_owner = models.ForeignKey(
        to="core.DataSource",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ("key",)

    def __str__(self):
        return self.key

    def get_absolute_url(self):
        return reverse("plugins:netbox_device_view:visualdefinition", args=[self.pk])

    @classmethod
    def lock(cls, pks) -> None:
        """Wait for concurrent changes of the definitions; a later query reads their result."""
        # NetBox restricts a queryset with a pk IN subquery, which a lock wait does not read again.
        list(cls.objects.select_for_update().filter(pk__in=pks).values_list("pk"))


class DefinitionRevision(ImmutableMixin, ChangeLoggedModel):
    """An immutable edition of a visual definition, identified by its content digest."""

    definition = models.ForeignKey(
        to=VisualDefinition, on_delete=models.PROTECT, related_name="revisions"
    )
    digest = models.CharField(max_length=64, unique=True)
    manifest = models.JSONField()

    class Meta:
        ordering = ("definition", "-created", "pk")
        verbose_name = "definition revision"

    def __str__(self):
        return f"{self.definition.key} @ {self.digest[:12]}"

    def get_absolute_url(self):
        return reverse("plugins:netbox_device_view:definitionrevision", args=[self.pk])

    def delete(self, using=None, keep_parents=False):
        using = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            # Lock first: the collector then sees the import record of a reimport that held the row.
            list(
                type(self)
                .objects.using(using)
                .select_for_update()
                .filter(pk=self.pk)
                .values_list("pk")
            )
            return super().delete(using=using, keep_parents=keep_parents)

    @property
    def face_names(self):
        """The faces of the revision in physical order; JSON storage does not keep key order."""
        return [face for face in FACES if face in self.manifest["faces"]]


class Association(ChangeLoggedModel):
    """The explicit link of one device type or module type to its active definition revision."""

    device_type = models.OneToOneField(
        to="dcim.DeviceType",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    module_type = models.OneToOneField(
        to="dcim.ModuleType",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    revision = models.ForeignKey(
        to=DefinitionRevision, on_delete=models.PROTECT, related_name="associations"
    )

    class Meta:
        ordering = ("pk",)
        verbose_name = "artwork association"
        constraints = (
            models.CheckConstraint(
                condition=models.Q(device_type__isnull=False, module_type__isnull=True)
                | models.Q(device_type__isnull=True, module_type__isnull=False),
                name="%(app_label)s_association_one_type",
            ),
        )

    def __str__(self):
        # The type comes first: it identifies the association.
        return bounded_repr(f"{self.hardware_type.full_name} → {self.revision}")

    def get_absolute_url(self):
        return reverse("plugins:netbox_device_view:association", args=[self.pk])

    @property
    def hardware_type(self):
        return self.device_type or self.module_type

    @property
    def kind(self):
        """The definition kind that the hardware type needs."""
        return DEVICE_KIND if self.device_type_id is not None else MODULE_KIND

    def clean(self):
        super().clean()
        if self.revision_id is None:
            return
        if self.revision.definition.kind != self.kind:
            raise ValidationError(
                {
                    "revision": _(
                        "The revision is a {revision} definition. A {kind} type needs a {kind} definition."
                    ).format(revision=self.revision.definition.kind, kind=self.kind)
                }
            )


class ArtworkBlob(ImmutableMixin, models.Model):
    """One content-addressed file in media storage."""

    digest = models.CharField(max_length=64, primary_key=True)
    size = models.PositiveIntegerField()
    extension = models.CharField(max_length=8)
    created = models.DateTimeField(auto_now_add=True)

    ROOT = "artwork"

    @property
    def name(self):
        return f"{self.ROOT}/{self.digest[:2]}/{self.digest}.{self.extension}"


class RevisionFile(ImmutableMixin, models.Model):
    """A file of a revision: its path in the definition directory and its blob."""

    revision = models.ForeignKey(
        to=DefinitionRevision, on_delete=models.CASCADE, related_name="files"
    )
    path = models.CharField(max_length=255)
    blob = models.ForeignKey(to=ArtworkBlob, on_delete=models.PROTECT, related_name="+")

    class Meta:
        ordering = ("revision", "path")
        constraints = (
            models.UniqueConstraint(
                fields=("revision", "path"),
                name="%(app_label)s_revisionfile_unique_path",
            ),
        )


class RevisionImport(ImmutableMixin, models.Model):
    """Provenance: one import of a revision. It is not part of the revision identity."""

    revision = models.ForeignKey(
        to=DefinitionRevision, on_delete=models.CASCADE, related_name="imports"
    )
    created = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
    )
    user_name = models.CharField(max_length=150)
    # The bundle file name, or the name of the Data Source at import time.
    source_name = models.CharField(max_length=255)
    data_source = models.ForeignKey(
        to="core.DataSource",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    last_synced = models.DateTimeField(null=True, blank=True)
    path = models.CharField(max_length=255)

    class Meta:
        ordering = ("revision", "-created", "pk")


class SourceSyncRun(models.Model):
    """The latest guarded sync of a Data Source; capture needs it finished."""

    source = models.OneToOneField(
        to="core.DataSource", on_delete=models.CASCADE, related_name="+"
    )
    started = models.DateTimeField()
    finished = models.DateTimeField(null=True, blank=True)
