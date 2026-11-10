import functools
import operator
from contextlib import contextmanager
from dataclasses import dataclass

from core.models import ObjectChange
from core.signals import clear_events
from django.conf import settings
from django.contrib.postgres.expressions import ArraySubquery
from django.core.exceptions import EmptyResultSet, ValidationError
from django.db import (
    DEFAULT_DB_ALIAS,
    OperationalError,
    connections,
    models,
    router,
    transaction,
)
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from netbox.models import ChangeLoggedModel, NetBoxModel
from utilities.exceptions import AbortRequest

from .artwork.manifest import (
    DEVICE_KIND,
    FACES,
    MAX_CONNECTOR_KEY_LENGTH,
    MODULE_KIND,
    binding_issues,
)
from .artwork.manifest import SCHEMA as MANIFEST_SCHEMA
from .artwork.type_lock import lock_types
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

    @classmethod
    def lock_scopes(cls, rows, using):
        """Take the type lock of each association; return the types."""
        hardware_types = [row.hardware_type for row in rows]
        lock_types(hardware_types, using)
        return hardware_types

    def delete(self, *args, **kwargs):
        # An activation holds the lock of each type of its dependency set until it commits.
        with write_transaction(type(self)) as using:
            self.lock_scopes([self], using)
            return super().delete(*args, **kwargs)


@dataclass(frozen=True)
class Scope:
    """One scope field of an override: the definition kind that it needs and the type that it depends on."""

    field: str
    definition_kind: str
    # The type field of an association: the scope is that type, or an instance of it.
    type_field: str
    instance: bool
    # NetBox names an installed module by its bay and type only.
    names_device: bool = False

    @property
    def model(self):
        return BindingOverride._meta.get_field(self.field).related_model

    def label(self, scope) -> str:
        if not self.instance:
            return scope.full_name
        return f"{scope.device} {scope}" if self.names_device else str(scope)

    def id_of(self, obj):
        """Return the id that ``obj`` (an association, an override, a device or a module) has in this field."""
        return getattr(obj, f"{self.field}_id")

    def among(self, values) -> models.Q:
        """Return the filter of the rows whose field of this scope is one of ``values``."""
        return models.Q(**{f"{self.field}__in": values})


SCOPES = {
    scope.field: scope
    for scope in (
        Scope("device_type", DEVICE_KIND, "device_type", instance=False),
        Scope("module_type", MODULE_KIND, "module_type", instance=False),
        Scope("device", DEVICE_KIND, "device_type", instance=True),
        Scope("module", MODULE_KIND, "module_type", instance=True, names_device=True),
    )
}
SCOPE_FIELDS = tuple(SCOPES)
# The type scope that each definition kind needs: its field is also the field of an association.
TYPE_SCOPES = {
    spec.definition_kind: spec for spec in SCOPES.values() if not spec.instance
}


def type_scope(hardware_type) -> Scope:
    """Return the scope of a device type or a module type."""
    return next(
        spec for spec in TYPE_SCOPES.values() if isinstance(hardware_type, spec.model)
    )


def instance_scope(model) -> Scope:
    """Return the instance scope of a part model (a device or module) or of its type model."""
    return next(
        spec
        for spec in SCOPES.values()
        if spec.instance and model in (spec.model, SCOPES[spec.type_field].model)
    )


INSTANCE_FIELDS = tuple(field for field, spec in SCOPES.items() if spec.instance)


# The objects that the label and the type lock of an override read.
OVERRIDE_RELATIONS = (
    "device_type__manufacturer",
    "module_type__manufacturer",
    "device__device_type",
    "module__device",
    "module__module_bay",
    "module__module_type",
    "definition",
)
# The objects that the label and the type lock of a pin read.
PIN_RELATIONS = (
    "device__device_type",
    "module__device",
    "module__module_bay",
    "module__module_type",
    "revision__definition",
)
ONE_SCOPE = _(
    "Select one scope: a device type, a module type, a device or an installed module."
)


@contextmanager
def write_transaction(model):
    """Open one transaction on main and on the connection of ``model``; yield the alias of that connection."""
    # NetBox Branching routes the model to the branch and its ChangeDiff rows to main.
    try:
        with (
            transaction.atomic(using=DEFAULT_DB_ALIAS),
            transaction.atomic(using=router.db_for_write(model)),
        ):
            yield router.db_for_write(model)
    except Exception:
        # The events of a write that rolls back must not reach event rules.
        clear_events.send(sender=model)
        raise


def read_locked(model, read):
    """Lock the scope of the row that read() returns with ``model.lock_scopes``, then return the row of a second read()."""
    [locked] = model.lock_scopes([read()], router.db_for_write(model))
    row = read()
    if row.hardware_type != locked:
        raise AbortRequest(SCOPE_TYPE_CHANGED)
    return row


def share_rows(queryset, using) -> set[int]:
    """Lock the rows of a plain ``queryset`` FOR SHARE on ``using``, in primary key order; return their primary keys."""
    query = queryset.using(using).order_by("pk").values_list("pk").query
    try:
        # Django has no FOR SHARE.
        sql, params = query.get_compiler(using=using).as_sql()
    except EmptyResultSet:
        return set()
    with connections[using].cursor() as cursor:
        cursor.execute(f"{sql} FOR SHARE", params)
        return {pk for (pk,) in cursor.fetchall()}


def type_key(obj) -> tuple[str, int]:
    """Return (type field, type pk) of a device type or a module type, or of the type that ``obj`` names.

    ``obj`` can also be a device, an installed module or an association. A
    selection of active_revisions() uses this key.
    """
    for spec in TYPE_SCOPES.values():
        if isinstance(obj, spec.model):
            return (spec.field, obj.pk)
    if isinstance(obj, Association):
        spec = TYPE_SCOPES[obj.kind]
    else:
        spec = SCOPES[instance_scope(type(obj)).type_field]
    return (spec.field, spec.id_of(obj))


# NetBox marks the message of an AbortRequest safe, so these hold no object names.
SCOPE_BUSY = _("Another change of the scope runs at the same time. Try again.")
SCOPE_TYPE_CHANGED = _("The type of the scope changed. Try again.")
ROW_CHANGED = _(
    "An object that the request names is gone or changed. Check the request and try again."
)


def _only_scope(field, fields=SCOPE_FIELDS):
    return models.Q(**{f"{name}__isnull": name != field for name in fields})


class ScopedRow:
    """A row with one scope field of ``scope_fields``; each writer holds the lock of the scope's type."""

    scope_fields: tuple[str, ...]

    @property
    def scope_field(self) -> str | None:
        """Return the name of the one scope field that is set, or None."""
        names = [n for n in self.scope_fields if getattr(self, f"{n}_id") is not None]
        return names[0] if len(names) == 1 else None

    @property
    def scope(self):
        return getattr(self, self.scope_field)

    @property
    def scope_label(self) -> str:
        return SCOPES[self.scope_field].label(self.scope)

    @property
    def hardware_type(self):
        """Return the device type or module type that the row depends on."""
        spec = SCOPES[self.scope_field]
        return getattr(self.scope, spec.type_field) if spec.instance else self.scope

    @property
    def definition_kind(self):
        """Return the kind of definition that the scope needs."""
        return SCOPES[self.scope_field].definition_kind

    def _check_unchanged(self, fields, message):
        """Raise ValidationError with ``message`` when one of ``fields`` differs from the stored row."""
        stored = type(self).objects.filter(pk=self.pk).values(*fields).first()
        if stored is None:
            raise ValidationError(
                _("The {name} does not exist any more.").format(
                    name=self._meta.verbose_name
                )
            )
        if any(getattr(self, n) != stored[n] for n in fields):
            raise ValidationError(message)

    @contextmanager
    def locked(self):
        """Hold the lock of the scope's type in a write_transaction()."""
        with write_transaction(type(self)) as using:
            self.lock_scopes([self], using)
            yield

    @classmethod
    def lock_scopes(cls, rows, using):
        """Take the type locks of the rows, then lock each device or installed module; return the types."""
        hardware_types = [row.hardware_type for row in rows]
        lock_types(hardware_types, using)
        for row, hardware_type in zip(rows, hardware_types, strict=True):
            row._lock_scope(hardware_type)
        return hardware_types

    def lock_references(self):
        """Lock the rows that a saved row refers to, after the lock of the scope."""

    def _lock_scope(self, hardware_type):
        """Lock the device or installed module of the scope, then this row; check that the scope keeps the locked type."""
        spec = SCOPES[self.scope_field]
        scope = self.scope
        current = [hardware_type.pk]
        # Without a wait: a writer with a stale type would hold that type lock while it waits.
        try:
            if spec.instance:
                current = list(
                    type(scope)
                    .objects.select_for_update(nowait=True, no_key=True, of=("self",))
                    .filter(pk=scope.pk)
                    .order_by()
                    .values_list(f"{spec.type_field}_id", flat=True)
                )
            # A deletion of the scope removes this row before the scope, and takes no type lock.
            list(
                type(self)
                .objects.select_for_update(nowait=True, of=("self",))
                .filter(pk=self.pk)
                .order_by()
                .values_list("pk")
            )
        except OperationalError as exc:
            raise AbortRequest(SCOPE_BUSY) from exc
        if current != [hardware_type.pk]:
            raise AbortRequest(SCOPE_TYPE_CHANGED)

    def delete(self, *args, **kwargs):
        with self.locked():
            return super().delete(*args, **kwargs)


class BindingOverride(ScopedRow, ChangeLoggedModel):
    """A local replacement of the bindings of one connector key, for one scope and definition key."""

    scope_fields = SCOPE_FIELDS

    device_type = models.ForeignKey(
        to="dcim.DeviceType",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    module_type = models.ForeignKey(
        to="dcim.ModuleType",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    device = models.ForeignKey(
        to="dcim.Device",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    module = models.ForeignKey(
        to="dcim.Module",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("installed module"),
    )
    # clean() sets it from the active association of the scope's type.
    definition = models.ForeignKey(
        to=VisualDefinition,
        on_delete=models.PROTECT,
        blank=True,
        related_name="binding_overrides",
    )
    connector_key = models.CharField(max_length=MAX_CONNECTOR_KEY_LENGTH)
    # The replacement binding list, with the schema of the bindings of a manifest connector.
    bindings = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ("definition_id", "connector_key", "pk")
        verbose_name = "binding override"
        constraints = (
            models.CheckConstraint(
                condition=functools.reduce(
                    operator.or_, (_only_scope(field) for field in SCOPE_FIELDS)
                ),
                name="%(app_label)s_bindingoverride_one_scope",
                violation_error_message=ONE_SCOPE,
            ),
            *(
                models.UniqueConstraint(
                    fields=(field, "definition", "connector_key"),
                    condition=models.Q(**{f"{field}__isnull": False}),
                    name=f"%(app_label)s_bindingoverride_unique_{field}",
                    violation_error_message=_(
                        "This scope already has an override of this connector."
                    ),
                )
                for field in SCOPE_FIELDS
            ),
        )

    def __str__(self):
        # The scope comes first: it identifies the override.
        return bounded_repr(f"{self.scope_label} · {self.connector_key}")

    def get_absolute_url(self):
        return reverse("plugins:netbox_device_view:bindingoverride", args=[self.pk])

    def clean(self):
        super().clean()
        # The check constraint reports a missing or a second scope.
        if self.scope_field is None:
            return
        issues = binding_issues(self.bindings, self.definition_kind)
        if issues:
            raise ValidationError({"bindings": issues})
        if not self._state.adding:
            # An override is its scope, definition key and connector key; only its bindings change.
            self._check_unchanged(
                (*(f"{n}_id" for n in SCOPE_FIELDS), "definition_id", "connector_key"),
                _(
                    "The scope and the connector of an override cannot change. Add a"
                    " new override instead."
                ),
            )
        hardware_type = self.hardware_type
        spec = SCOPES[self.scope_field]
        if spec.instance:
            # An instance shows its pin before the association of its type.
            revision = active_revisions([self.scope]).get(self.scope.pk)
        else:
            association = (
                Association.objects.filter(**{spec.field: hardware_type})
                .select_related("revision__definition")
                .first()
            )
            revision = None if association is None else association.revision
        if revision is None:
            raise ValidationError(
                {
                    self.scope_field: _(
                        "{type} has no active artwork. Activate a revision for it first."
                    ).format(type=hardware_type.full_name)
                }
            )
        if self._state.adding:
            self.definition = revision.definition
        elif revision.definition_id != self.definition_id:
            raise ValidationError(
                _("The active artwork of {scope} is {active}, not {key}.").format(
                    scope=self.scope_label,
                    active=revision.definition.key,
                    key=self.definition.key,
                )
            )
        if self.connector_key not in revision.manifest["connectors"]:
            raise ValidationError(
                {
                    "connector_key": _(
                        "The active revision of {key} has no connector {connector}."
                    ).format(key=revision.definition.key, connector=self.connector_key)
                }
            )


ONE_INSTANCE = _("Select one device or one installed module.")


class InstancePin(ScopedRow, ChangeLoggedModel):
    """The definition revision that one device or installed module shows instead of the active revision of its type."""

    scope_fields = INSTANCE_FIELDS

    device = models.OneToOneField(
        to="dcim.Device",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    module = models.OneToOneField(
        to="dcim.Module",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("installed module"),
    )
    revision = models.ForeignKey(
        to=DefinitionRevision, on_delete=models.PROTECT, related_name="pins"
    )

    class Meta:
        ordering = ("pk",)
        verbose_name = "instance pin"
        constraints = (
            models.CheckConstraint(
                condition=functools.reduce(
                    operator.or_,
                    (_only_scope(field, INSTANCE_FIELDS) for field in INSTANCE_FIELDS),
                ),
                name="%(app_label)s_instancepin_one_instance",
                violation_error_message=ONE_INSTANCE,
            ),
        )

    def __str__(self):
        # The instance comes first: it identifies the pin.
        return bounded_repr(f"{self.scope_label} → {self.revision}")

    def get_absolute_url(self):
        return reverse("plugins:netbox_device_view:instancepin", args=[self.pk])

    def lock_references(self):
        if self.revision_id is None:
            return
        # The catalogue is on main; FOR SHARE keeps the revision from a delete until the commit.
        revisions = DefinitionRevision.objects.filter(pk=self.revision_id)
        if not share_rows(revisions, router.db_for_write(DefinitionRevision)):
            raise ValidationError(
                {"revision": _("The revision does not exist any more.")}
            )

    def clean(self):
        super().clean()
        # The check constraint reports a missing or a second instance.
        if self.scope_field is None:
            return
        if not self._state.adding:
            # The type lock of a write covers one instance, so a pin keeps its instance.
            self._check_unchanged(
                [f"{n}_id" for n in INSTANCE_FIELDS],
                _(
                    "The device or the installed module of a pin cannot change. Add a"
                    " new pin instead."
                ),
            )
        if self.revision_id is None:
            return
        kind = self.revision.definition.kind
        if kind != self.definition_kind:
            raise ValidationError(
                {
                    "revision": _(
                        "The revision is a {revision} definition. The {instance} needs a"
                        " {kind} definition."
                    ).format(
                        revision=kind,
                        instance=self._meta.get_field(self.scope_field).verbose_name,
                        kind=self.definition_kind,
                    )
                }
            )


def active_revisions(parts, selection=None) -> dict[int, DefinitionRevision]:
    """Return {pk: revision} for the devices or the installed modules ``parts`` that have one.

    The pin of a part comes first, then the revision that ``selection``
    ({type_key(): revision}) gives its type, then the active revision of its
    type.
    """
    if not parts:
        return {}
    spec = instance_scope(type(parts[0]))
    type_spec = SCOPES[spec.type_field]
    # Rendering needs no permission on the pin, the association or the revision.
    pins = InstancePin.objects.filter(spec.among([part.pk for part in parts]))
    links = Association.objects.filter(
        type_spec.among({type_spec.id_of(part) for part in parts})
    )
    # One query on the connection of pins reads the pins and the associations in one snapshot.
    revisions = (
        DefinitionRevision.objects.using(router.db_for_read(InstancePin))
        .filter(
            models.Q(pk__in=pins.values("revision"))
            | models.Q(pk__in=links.values("revision"))
        )
        .annotate(
            pinned_parts=ArraySubquery(
                pins.filter(revision=models.OuterRef("pk")).values(f"{spec.field}_id")
            ),
            active_types=ArraySubquery(
                links.filter(revision=models.OuterRef("pk")).values(
                    f"{type_spec.field}_id"
                )
            ),
        )
        .select_related("definition")
    )
    pinned, active = {}, {}
    for revision in revisions:
        pinned.update(dict.fromkeys(revision.pinned_parts, revision))
        active.update(dict.fromkeys(revision.active_types, revision))
    selected = selection or {}
    revisions = {
        part.pk: pinned.get(part.pk)
        or selected.get(type_key(part))
        or active.get(type_spec.id_of(part))
        for part in parts
    }
    return {pk: revision for pk, revision in revisions.items() if revision}


def newest_revisions(definition_ids, user) -> dict[int, DefinitionRevision]:
    """Return {definition pk: its newest revision}, without the manifest, with ``viewable`` for ``user``."""
    return {
        revision.definition_id: revision
        for revision in DefinitionRevision.objects.filter(definition__in=definition_ids)
        .annotate(
            viewable=models.Exists(
                DefinitionRevision.objects.restrict(user, "view").filter(
                    pk=models.OuterRef("pk")
                )
            )
        )
        .order_by("definition_id", "-created", "pk")
        .distinct("definition_id")
        .only("pk", "definition_id")
    }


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
