from collections.abc import Mapping
from contextlib import contextmanager

from dcim.models import Device
from django.core.exceptions import ValidationError
from django.db import router, transaction
from django.http import Http404
from netbox.api.authentication import TokenPermissions
from netbox.api.serializers import BulkOperationSerializer
from netbox.api.viewsets import NetBoxModelViewSet
from rest_framework import serializers, status
from rest_framework.exceptions import MethodNotAllowed
from rest_framework.fields import get_error_detail
from rest_framework.generics import RetrieveAPIView
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView
from utilities.exceptions import AbortRequest

from .. import models
from ..artwork import importing, overrides
from ..artwork.errors import ArtworkError, Issue
from ..artwork.type_lock import lock_bulk_writes
from ..filtersets import (
    BindingOverrideFilterSet,
    DefinitionRevisionFilterSet,
    DeviceViewFilterSet,
    VisualDefinitionFilterSet,
)
from ..forms import ArtworkSourceImportForm
from .device_artwork import compose_device_artwork
from .rendered_layout import compose_rendered_layout
from .serializers import (
    BindingOverrideSerializer,
    DefinitionRevisionSerializer,
    DeviceViewSerializer,
    VisualDefinitionSerializer,
)


class DeviceViewViewSet(NetBoxModelViewSet):
    queryset = models.DeviceView.objects.prefetch_related("tags")
    serializer_class = DeviceViewSerializer
    filterset_class = DeviceViewFilterSet


class DeviceCompositionView(RetrieveAPIView):
    """Return ``compose(device, user)`` for a device that the user can view; others give 404."""

    queryset = Device.objects.all()
    compose = None

    def get_queryset(self):
        return super().get_queryset().restrict(self.request.user, "view")

    def get(self, request, *args, **kwargs):
        return Response(self.compose(self.get_object(), request.user))


class DeviceRenderedLayoutView(DeviceCompositionView):
    """
    GET /api/plugins/device_view/devices/<pk>/rendered-layout/

    Read-only, versioned JSON composition of a device's rendered layout —
    SVG structure plus hotspot geometry and connection state, keyed by
    NetBox object — for API clients that can't (or shouldn't) reimplement
    this plugin's YAML/SVG rendering pipeline. See
    netbox_device_view.api.rendered_layout for the composition logic and
    docs/rendered-layout-api.md for the response schema.

    Uses the same permission/authentication stack as the rest of the
    plugin's API (DRF's default TokenPermissions, configured globally by
    NetBox): a 403 for users without ``dcim.view_device`` at all, a normal
    404 for a device that doesn't exist *or* is outside the requesting
    user's object-level permission scope (``get_queryset`` applies
    ``.restrict()`` — the same object-level filtering NetBoxModelViewSet
    uses — so an out-of-scope device is indistinguishable from a missing
    one, matching NetBox's own API behaviour elsewhere).

    No serializer_class: the response is a composed dict, not a model
    representation, so it's returned directly rather than forced through
    ModelSerializer machinery that doesn't fit its shape.
    """

    compose = staticmethod(compose_rendered_layout)


class DeviceArtworkView(DeviceCompositionView):
    """
    GET /api/plugins/device_view/devices/<pk>/artwork/

    The artwork, layout panels or reason of each member that the user can view;
    see docs/artwork-api.md. Device access is as for the rendered-layout API.
    """

    compose = staticmethod(compose_device_artwork)


REVISIONS = models.DefinitionRevision.objects.select_related(
    "definition"
).prefetch_related("files__blob", "imports__data_source")


class DefinitionRevisionViewSet(NetBoxModelViewSet):
    """Read and delete definition revisions; a stored revision cannot be changed."""

    queryset = REVISIONS
    serializer_class = DefinitionRevisionSerializer
    filterset_class = DefinitionRevisionFilterSet
    http_method_names = ("get", "delete", "head", "options")

    def bulk_destroy(self, request, *args, **kwargs):
        raise MethodNotAllowed(request.method)


def _by_id(update_data):
    # NetBox 4.5 and 4.6 key update_data by the raw id of the request, and look it up by the integer.
    serializer = BulkOperationSerializer(
        data=[{"id": pk} for pk in update_data], many=True
    )
    serializer.is_valid(raise_exception=True)
    ids = [o["id"] for o in serializer.validated_data]
    return dict(zip(ids, update_data.values(), strict=True))


class VisualDefinitionViewSet(NetBoxModelViewSet):
    """Read definitions and transfer their keys; an import creates a definition."""

    queryset = models.VisualDefinition.objects.select_related("key_owner")
    serializer_class = VisualDefinitionSerializer
    filterset_class = VisualDefinitionFilterSet
    http_method_names = ("get", "put", "patch", "head", "options")

    def update(self, request, *args, **kwargs):
        with transaction.atomic(using=router.db_for_write(models.VisualDefinition)):
            return super().update(request, *args, **kwargs)

    def get_object_with_snapshot(self):
        # Coerce as the later lookup does; its get_object_or_404 cannot catch a ValueError here.
        try:
            pk = models.VisualDefinition._meta.pk.to_python(
                self.kwargs[self.lookup_field]
            )
        except ValidationError:
            raise Http404 from None
        models.VisualDefinition.lock([pk])
        return super().get_object_with_snapshot()

    def perform_bulk_update(self, objects, update_data, partial):
        update_data = _by_id(update_data)
        with transaction.atomic(using=router.db_for_write(models.VisualDefinition)):
            models.VisualDefinition.lock(update_data)
            return super().perform_bulk_update(objects, update_data, partial)


class _ErrorResponse(Exception):
    """An error response of a write, raised so that BindingOverride.writing() rolls back."""

    def __init__(self, response):
        super().__init__(response.status_code)
        self.response = response


# NetBox 4.7.4 and later lock the rows of an update, and report a row that goes before that lock.
NETBOX_LOCKS_ROWS = hasattr(NetBoxModelViewSet, "lock_objects")


class BindingOverrideViewSet(NetBoxModelViewSet):
    """Each write runs in BindingOverride.writing() and takes the locks of the override writer."""

    queryset = models.BindingOverride.objects.select_related(*models.OVERRIDE_RELATIONS)
    serializer_class = BindingOverrideSerializer
    filterset_class = BindingOverrideFilterSet

    def _write(self, handler, request, *args, **kwargs):
        try:
            with models.BindingOverride.writing() as using:
                if isinstance(request.data, list) and not self._queues_job(request):
                    lock_bulk_writes(using)
                response = handler(request, *args, **kwargs)
                # A failed bulk write leaves ChangeDiff rows on main, and NetBox 4.5 its events.
                if response.status_code >= status.HTTP_400_BAD_REQUEST:
                    raise _ErrorResponse(response)
        except _ErrorResponse as rejected:
            return rejected.response
        return response

    def _queues_job(self, request):
        """Return True when NetBox only queues a background job for this request; the job writes."""
        # NetBox 4.7 adds background API writes; the job runs the request again without the flag.
        background_requested = getattr(self, "_background_requested", None)
        return background_requested is not None and background_requested(request)

    def create(self, request, *args, **kwargs):
        return self._write(super().create, request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        return self._write(super().update, request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        return self._write(super().destroy, request, *args, **kwargs)

    def bulk_update(self, request, *args, **kwargs):
        return self._write(super().bulk_update, request, *args, **kwargs)

    def bulk_destroy(self, request, *args, **kwargs):
        return self._write(super().bulk_destroy, request, *args, **kwargs)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # The message for each row of a bulk update that perform_update must not write.
        self._refused = {}

    def read_row(self):
        """Return the row of the URL; an update first rejects a scope that the user cannot view."""
        row = super().get_object_with_snapshot()
        if self.action != "destroy":
            try:
                overrides.check_scope(self.request.user, row.scope_field, row.scope)
            except ValidationError as exc:
                raise serializers.ValidationError(get_error_detail(exc)) from exc
        return row

    def get_object_with_snapshot(self):
        # The read after the locks gives the constraints, the writer and the change record the current row.
        return self.queryset.model.read_locked(self.read_row)

    @contextmanager
    def lock_objects(self, queryset):
        """Take no row lock: the type lock comes first in each writer, and it puts the writers in order."""
        yield

    def perform_bulk_update(self, objects, update_data, partial):
        update_data = self._by_id(update_data)
        selected = list(objects)
        if not NETBOX_LOCKS_ROWS and {row.pk for row in selected} != set(update_data):
            raise AbortRequest(models.OVERRIDE_CHANGED)
        return super().perform_bulk_update(
            self._locked_rows(objects, selected), update_data, partial
        )

    @staticmethod
    def _by_id(update_data):
        # NetBox 4.5 and 4.6 key update_data by the raw id of the request, and look it up by the integer.
        serializer = BulkOperationSerializer(
            data=[{"id": pk} for pk in update_data], many=True
        )
        serializer.is_valid(raise_exception=True)
        ids = [o["id"] for o in serializer.validated_data]
        return dict(zip(ids, update_data.values(), strict=True))

    def _locked_rows(self, objects, selected):
        """Yield each row after its locks, read again; remember why a row must not be written."""
        # NetBox snapshots each row after it takes it from this iterator, so it snapshots the locked row.
        model = self.queryset.model
        using = router.db_for_write(model)
        for row in selected:
            refusal, current = self._lock_row(objects, row, using)
            if refusal is None:
                yield current
            else:
                # The stale row keeps the scope that the request saw, so the refusal reaches perform_update.
                self._refused[row.pk] = refusal
                yield row

    def _lock_row(self, objects, row, using):
        """Return (None, the row read again after its locks), or (the message of the refusal, None)."""
        try:
            # A hidden scope gets no lock, so a busy scope stays hidden.
            overrides.check_scope(self.request.user, row.scope_field, row.scope)
        except ValidationError as exc:
            return " ".join(exc.messages), None
        try:
            # A failed lock rolls back to the savepoint, and the other rows continue.
            with transaction.atomic(using=using):
                [locked] = self.queryset.model.lock_scopes([row], using)
        except AbortRequest as exc:
            return exc.message, None
        current = objects.filter(pk=row.pk).first()
        if current is None:
            return models.OVERRIDE_CHANGED, None
        if current.hardware_type != locked:
            return models.SCOPE_TYPE_CHANGED, None
        return None, current

    def perform_update(self, serializer):
        if (refusal := self._refused.get(serializer.instance.pk)) is not None:
            raise AbortRequest(refusal)
        super().perform_update(serializer)

    def get_bulk_destroy_queryset(self):
        # NetBox reads the locked overrides again with the delete constraints.
        serializer = BulkOperationSerializer(data=self.request.data, many=True)
        serializer.is_valid(raise_exception=True)
        # Read through the delete constraints: a busy scope must not tell apart an id that the caller cannot delete.
        selected = list(
            self.get_queryset().filter(
                pk__in=[o["id"] for o in serializer.validated_data]
            )
        )
        models.BindingOverride.lock_scopes(
            selected, router.db_for_write(models.BindingOverride)
        )
        return (
            super().get_bulk_destroy_queryset().filter(pk__in=[o.pk for o in selected])
        )


def _error_response(exc: ArtworkError):
    return Response(
        {"errors": [vars(issue) for issue in exc.issues]},
        status=status.HTTP_400_BAD_REQUEST,
    )


def _import_response(request, results):
    visible = {
        revision.pk: revision
        for revision in REVISIONS.restrict(request.user, "view").filter(
            pk__in=[result.revision.pk for result in results]
        )
    }
    context = {"request": request}
    body = {
        "revisions": [
            {
                "created": result.created,
                # Without view permission, a known revision shows no earlier provenance.
                "revision": (
                    DefinitionRevisionSerializer(
                        visible[result.revision.pk], context=context
                    ).data
                    if result.revision.pk in visible
                    else {
                        "key": result.revision.definition.key,
                        "digest": result.revision.digest,
                    }
                ),
            }
            for result in results
        ]
    }
    created = any(result.created for result in results)
    return Response(
        body, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
    )


class ArtworkBundleUploadView(APIView):
    """
    POST /api/plugins/device_view/artwork-bundles/ (multipart, field "bundle")

    Import an offline bundle with the same validation and import code as the UI.
    """

    parser_classes = (MultiPartParser,)
    # TokenPermissions maps POST to the add permission of the queryset model.
    permission_classes = (TokenPermissions,)
    queryset = models.DefinitionRevision.objects.all()

    def post(self, request):
        upload = request.FILES.get("bundle")
        try:
            if upload is None:
                raise ArtworkError(
                    [Issue("bundle", None, "Upload a .zip file as bundle.")]
                )
            results = importing.import_bundle(request.user, upload.name, upload)
        except ArtworkError as exc:
            return _error_response(exc)
        return _import_response(request, results)


class ArtworkSourceImportView(APIView):
    """
    POST /api/plugins/device_view/artwork-source-imports/ {"data_source": <id>, "prefix": "<dir>/"}

    Import the definitions below a prefix of a synchronized Data Source, like the UI.
    """

    permission_classes = (TokenPermissions,)
    queryset = models.DefinitionRevision.objects.all()

    def post(self, request):
        if not isinstance(request.data, Mapping):
            return Response(
                {"non_field_errors": ["Send a JSON object."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        form = ArtworkSourceImportForm(request.data, user=request.user)
        if not form.is_valid():
            return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            results = importing.import_from_source(
                request.user,
                form.cleaned_data["data_source"],
                form.cleaned_data["prefix"],
            )
        except ArtworkError as exc:
            return _error_response(exc)
        return _import_response(request, results)
